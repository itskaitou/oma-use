#!/usr/bin/env python3
"""High-signal desktop push notifications for background workspace Skydive runs.

Fires ONLY for the three moments that need the user's attention when work happens on an
unfocused workspace (never play-by-play noise, never when the user is already looking at
that workspace):
  1. done       — agent finished its task on an unfocused workspace
  2. approval   — agent paused at a --stop-before boundary or SafetyGuard gate
  3. look       — agent hit a human check, needs eyes on something, or contained a dialog

Uses Omarchy's native `omarchy-notification-send` (with clickable --action / --exec to jump
straight to the workspace) when installed, falling back cleanly to `notify-send`.
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
from typing import Any, Callable

_APPROVAL_STATUSES = frozenset({"stopped_at_boundary", "blocked_safety", "awaiting_approval", "needs_approval"})
_LOOK_STATUSES = frozenset({"human_check", "needs_human", "cannot"})

_KIND_META: dict[str, dict[str, Any]] = {
    "done": {"glyph": "󰄬", "urgency": "normal", "sticky": False},
    "approval": {"glyph": "󰦝", "urgency": "normal", "sticky": True},
    "look": {"glyph": "󰈈", "urgency": "normal", "sticky": True},
}


def _clean_line(text: str, limit: int = 180) -> str:
    s = " ".join(str(text or "").split()).strip()
    if len(s) > limit:
        return s[: limit - 1].rstrip() + "…"
    return s


def active_visible_workspaces(live_state: dict[str, Any] | None = None) -> set[int]:
    """Return the set of currently visible workspace IDs across active monitors."""
    out: set[int] = set()
    if isinstance(live_state, dict):
        for m in live_state.get("monitors") or []:
            if not isinstance(m, dict) or m.get("disabled"):
                continue
            aw = m.get("activeWorkspace") if m.get("activeWorkspace") is not None else m.get("active_workspace")
            if isinstance(aw, dict):
                aw = aw.get("id")
            if aw is not None:
                try:
                    ws = int(aw)
                    if ws > 0:
                        out.add(ws)
                except (TypeError, ValueError):
                    pass
    if out:
        return out
    try:
        raw = subprocess.check_output(["hyprctl", "monitors", "-j"], text=True, timeout=0.6)
        for m in json.loads(raw):
            if not isinstance(m, dict) or m.get("disabled"):
                continue
            aw = (m.get("activeWorkspace") or {}).get("id")
            if aw is not None and int(aw) > 0:
                out.add(int(aw))
    except Exception:
        pass
    return out


def is_workspace_visible(workspace: int | None, live_state: dict[str, Any] | None = None) -> bool:
    if workspace is None:
        return False
    try:
        ws = int(workspace)
    except (TypeError, ValueError):
        return False
    if ws <= 0:
        return False
    return ws in active_visible_workspaces(live_state)


def classify_receipt_notification(receipt: dict[str, Any]) -> dict[str, Any] | None:
    """Map a Supervisor Receipt to a high-signal notification spec, or None if it should stay silent."""
    if not isinstance(receipt, dict):
        return None
    status = str(receipt.get("status") or "").strip().lower()
    agent = _clean_line(str(receipt.get("agent_id") or "Agent"), 32) or "Agent"
    ws_list = receipt.get("workspaces") or []
    ws = receipt.get("workspace")
    if ws is None and isinstance(ws_list, list) and ws_list:
        ws = ws_list[0]
    try:
        ws_int = int(ws) if ws is not None else None
    except (TypeError, ValueError):
        ws_int = None
    ws_tag = f"Workspace {ws_int}" if ws_int else "Background"

    if status == "done" and receipt.get("ok"):
        summary = _clean_line(str(receipt.get("summary") or "Task completed."), 160)
        return {
            "kind": "done",
            "workspace": ws_int,
            "headline": f"{agent} done · {ws_tag}",
            "body": summary,
            **_KIND_META["done"],
        }

    if status in _APPROVAL_STATUSES:
        boundary = _clean_line(str(receipt.get("stopped_before") or receipt.get("target_label") or ""), 80)
        reason = _clean_line(str(receipt.get("reason") or receipt.get("error") or ""), 150)
        body = f"Paused before {boundary}" if boundary else (reason or "Approval needed before continuing.")
        return {
            "kind": "approval",
            "workspace": ws_int,
            "headline": f"{agent} needs approval · {ws_tag}",
            "body": body,
            **_KIND_META["approval"],
        }

    if status in _LOOK_STATUSES:
        detail = _clean_line(str(receipt.get("reason") or receipt.get("error") or receipt.get("summary") or "Needs your eyes."), 160)
        return {
            "kind": "look",
            "workspace": ws_int,
            "headline": f"Take a look · {ws_tag}",
            "body": detail,
            **_KIND_META["look"],
        }

    # Silent for user preemption, lease_busy, intermediate/internal errors, etc.
    return None


def _oma_use_bin() -> str:
    """The oma-use this file belongs to, by full path: the click runs later, in the shell's environment, not ours."""
    here = os.path.dirname(os.path.abspath(__file__))
    for candidate in (os.path.join(here, "..", "bin", "oma-use"), os.path.join(here, "..", "..", "bin", "oma-use")):
        if os.access(candidate, os.X_OK):
            return os.path.normpath(candidate)
    return shutil.which("oma-use") or "oma-use"


def build_notification_cmd(
    headline: str,
    body: str = "",
    *,
    kind: str = "look",
    workspace: int | None = None,
    glyph: str = "",
    urgency: str = "",
    sticky: bool | None = None,
    omarchy_bin: str | None = None,
    notify_send_bin: str | None = None,
) -> list[str]:
    """Build argv for native Omarchy notification (or notify-send fallback)."""
    meta = _KIND_META.get(kind, _KIND_META["look"])
    eff_glyph = glyph or str(meta["glyph"])
    eff_urgency = urgency or str(meta["urgency"])
    eff_sticky = bool(meta["sticky"]) if sticky is None else bool(sticky)
    hl = _clean_line(headline, 120) or "Agent update"
    desc = _clean_line(body, 220)

    om_bin = omarchy_bin if omarchy_bin is not None else shutil.which("omarchy-notification-send")
    if om_bin:
        cmd: list[str] = [om_bin, "-g", eff_glyph, "-u", eff_urgency]
        if eff_sticky:
            cmd.append("--sticky")
        cmd.append(hl)
        if desc:
            cmd.append(desc)
        if workspace is not None and int(workspace) > 0:
            ws_s = str(int(workspace))
            # Card click automatically runs the first --action in Omarchy notifications.
            # oma-use knows both of Hyprland's dispatch languages; a bare `hyprctl dispatch workspace N` is refused
            # by a Lua config, and a click has nowhere to show that.
            cmd.extend(["--action", f"Open WS {ws_s}", _oma_use_bin(), "workspace", "focus", ws_s])
        return cmd

    ns_bin = notify_send_bin if notify_send_bin is not None else shutil.which("notify-send")
    if ns_bin:
        cmd = [ns_bin, "-a", "oma-use", "-u", eff_urgency, hl]
        if desc:
            cmd.append(desc)
        return cmd
    return []


def _live_notify_allowed() -> bool:
    if os.environ.get("OMA_USE_NO_LIVE_LAUNCH") == "1":
        return os.environ.get("OMA_ALLOW_LIVE_DISPLAY") == "1" or os.environ.get("OMA_USE_ALLOW_LIVE_RUN") == "1"
    return True


def send_notification(
    headline: str,
    body: str = "",
    *,
    kind: str = "look",
    workspace: int | None = None,
    always: bool = False,
    live_state: dict[str, Any] | None = None,
    sticky: bool | None = None,
    run_fn: Callable[[list[str]], Any] | None = None,
    omarchy_bin: str | None = None,
    notify_send_bin: str | None = None,
) -> dict[str, Any]:
    """Send a desktop push notification unless suppressed (visible workspace or headless test)."""
    if not always and not _live_notify_allowed():
        return {"ok": True, "sent": False, "reason": "live_suppressed"}
    if not always and workspace is not None and is_workspace_visible(workspace, live_state):
        return {"ok": True, "sent": False, "reason": "workspace_already_visible", "workspace": int(workspace)}

    cmd = build_notification_cmd(
        headline,
        body,
        kind=kind,
        workspace=workspace,
        sticky=sticky,
        omarchy_bin=omarchy_bin,
        notify_send_bin=notify_send_bin,
    )
    if not cmd:
        return {"ok": False, "sent": False, "reason": "no_notification_binary"}

    if run_fn is not None:
        run_fn(cmd)
        return {"ok": True, "sent": True, "kind": kind, "workspace": workspace, "cmd": cmd}
    if os.environ.get("OMA_USE_NO_NOTIFY") == "1":
        return {"ok": True, "sent": False, "reason": "notifications_off"}
    try:
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=3.0)
        return {
            "ok": res.returncode == 0,
            "sent": res.returncode == 0,
            "kind": kind,
            "workspace": workspace,
            "cmd": cmd,
            **({"error": (res.stderr or res.stdout).strip()[:160]} if res.returncode != 0 else {}),
        }
    except Exception as exc:
        return {"ok": False, "sent": False, "error": str(exc)[:160]}


def maybe_notify_workspace_receipt(
    receipt: dict[str, Any],
    *,
    enabled: bool = True,
    live_state: dict[str, Any] | None = None,
    always: bool = False,
    run_fn: Callable[[list[str]], Any] | None = None,
    omarchy_bin: str | None = None,
) -> dict[str, Any]:
    """Evaluate a Supervisor Receipt and send a native push notification only if high-signal & unfocused."""
    if not enabled:
        return {"ok": True, "sent": False, "reason": "disabled"}
    spec = classify_receipt_notification(receipt)
    if spec is None:
        return {"ok": True, "sent": False, "reason": "not_notifiable_status"}
    return send_notification(
        spec["headline"],
        spec["body"],
        kind=spec["kind"],
        workspace=spec.get("workspace"),
        always=always,
        live_state=live_state,
        sticky=spec.get("sticky"),
        run_fn=run_fn,
        omarchy_bin=omarchy_bin,
    )


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        prog="oma-use notify",
        description="Send a high-signal Omarchy push notification (done / approval / take-a-look) with 1-click workspace jump.",
    )
    ap.add_argument("headline", help="Short notification headline")
    ap.add_argument("body", nargs="?", default="", help="Optional description text")
    ap.add_argument("-w", "--workspace", type=int, default=None, help="Workspace ID (adds 1-click 'Open WS N' button & suppresses if already visible)")
    ap.add_argument("-k", "--kind", choices=["done", "approval", "look"], default="look", help="Notification style (default: look)")
    ap.add_argument("--always", action="store_true", help="Send even if the target workspace is currently visible")
    ap.add_argument("--sticky", action="store_true", help="Keep notification on screen until clicked or dismissed")
    ap.add_argument("--no-sticky", dest="no_sticky", action="store_true", help="Allow notification to auto-dismiss")
    ap.add_argument("-j", "--json", action="store_true")
    args = ap.parse_args(argv)

    sticky_opt: bool | None = True if args.sticky else (False if args.no_sticky else None)
    res = send_notification(
        args.headline,
        args.body,
        kind=args.kind,
        workspace=args.workspace,
        always=args.always,
        sticky=sticky_opt,
    )
    if args.json:
        print(json.dumps(res, indent=2))
    else:
        if res.get("sent"):
            print(f"Sent {args.kind} notification" + (f" (WS {args.workspace})" if args.workspace else ""))
        else:
            print(f"Notification skipped: {res.get('reason') or res.get('error')}")
    return 0 if res.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
