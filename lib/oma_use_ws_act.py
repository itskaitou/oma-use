#!/usr/bin/env python3
"""Zero-seat deterministic 1-shot workspace verbs (`oma-use --workspace N read|click|type|scroll`).

Never moves the physical mouse (`seat0`), never steals compositor focus, and never touches the system clipboard.
Routes through zero-seat CDP for browser tabs on the leased workspace(s) and paints the workspace-filtered Skydive cursor.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from typing import Any, Callable

_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

from oma_use_cdp_live import (  # noqa: E402
    CdpPageClient,
    _glide_overlay_cursor,
    _matches_stop_before,
    find_live_cdp_tab,
)
from oma_use_runner import SafetyGuard, _load_oma_used, load_safety_policy  # noqa: E402
from oma_used_skydive import parse_workspaces  # noqa: E402


def _find_control(page: dict[str, Any], name: str) -> dict[str, Any] | None:
    needle = " ".join(str(name or "").split()).casefold()
    if not needle:
        return None
    visible = page.get("visible") or []
    exact = [el for el in visible if " ".join(str(el.get("name") or "").split()).casefold() == needle]
    if exact:
        return exact[0]
    partial = [el for el in visible if needle in " ".join(str(el.get("name") or "").split()).casefold()]
    return partial[0] if partial else None


def execute_ws_action(
    action: str,
    *,
    workspaces: list[int] | tuple[int, ...] | set[int] | str | int,
    name: str = "",
    text: str = "",
    x: float | None = None,
    y: float | None = None,
    notches: int = 5,
    enter: bool = False,
    stop_before: str = "",
    agent_id: str = "",
    rpc_fn: Callable[[str, dict[str, Any]], dict[str, Any]] | None = None,
    tabs: list[dict[str, Any]] | None = None,
    cdp_client: Any = None,
    sock_path: str | None = None,
) -> dict[str, Any]:
    t0 = time.monotonic()
    ws_tuple = parse_workspaces(workspaces)
    if not ws_tuple:
        return {"ok": False, "status": "error", "error": "at least one workspace id is required"}
    aid = str(agent_id or f"oma-ws-act-{os.getpid()}").strip()
    if rpc_fn is None:
        used = _load_oma_used()
        rpc_fn = lambda m, p=None: used.rpc_call(m, params=p, sock_path=sock_path, auto_start=True)

    live_st = rpc_fn("state", {"target": "live", "fresh": True})
    ws_spec = f"workspace:{ws_tuple[0]}" if len(ws_tuple) == 1 else "workspaces:" + ",".join(str(w) for w in ws_tuple)
    lease_res = rpc_fn("scope.set", {
        "agent_id": aid,
        "scope": ws_spec,
        "workspaces": list(ws_tuple),
        "ttl_s": 60.0,
        "state": live_st if isinstance(live_st, dict) else None,
    })
    if isinstance(lease_res, dict) and not lease_res.get("ok") and lease_res.get("error") == "lease.busy":
        return {"ok": False, "status": "lease_busy", "holder": lease_res.get("holder"), "workspaces": lease_res.get("workspaces")}

    try:
        tab = find_live_cdp_tab(
            name or action,
            live_state=live_st if isinstance(live_st, dict) else None,
            tabs=tabs,
            workspaces=set(ws_tuple),
            allow_active_fallback=True,
        )
        if tab is None:
            return {
                "ok": False,
                "status": "no_zero_seat_target",
                "workspaces": list(ws_tuple),
                "reason": f"No CDP browser tab found on workspace(s) {list(ws_tuple)}",
            }

        target_ws = tab.get("workspace") or ws_tuple[0]
        win_rect = tab.get("window_rect")
        own_cdp = cdp_client is None
        cdp = cdp_client or CdpPageClient(tab["ws_url"])
        if own_cdp:
            cdp.connect()
        try:
            if hasattr(cdp, "set_focus_emulation"):
                cdp.set_focus_emulation(True)
            pm = cdp.page_map()
            vw = max(1, int(pm.get("vw") or 1280))
            vh = max(1, int(pm.get("vh") or 800))

            if action in ("read", "tree"):
                return {
                    "ok": True,
                    "status": "done",
                    "lane": "workspace_cdp",
                    "workspace": target_ws,
                    "url": pm.get("url") or tab.get("url"),
                    "title": pm.get("title") or tab.get("title"),
                    "visible": pm.get("visible") or [],
                    "text": pm.get("text") or "",
                    "total_ms": round((time.monotonic() - t0) * 1000.0, 1),
                }

            target_el = _find_control(pm, name) if name else None
            tx = float(target_el["x"]) if (target_el and x is None) else (float(x) if x is not None else vw / 2.0)
            ty = float(target_el["y"]) if (target_el and y is None) else (float(y) if y is not None else vh / 2.0)
            label = str((target_el or {}).get("name") or name or "")

            if stop_before and action in ("click", "type"):
                hit = _matches_stop_before(stop_before, [label, name])
                if hit:
                    return {
                        "ok": True,
                        "status": "stopped_at_boundary",
                        "lane": "workspace_cdp",
                        "workspace": target_ws,
                        "stopped_before": stop_before,
                        "target_label": hit,
                        "total_ms": round((time.monotonic() - t0) * 1000.0, 1),
                    }

            if action in ("click", "type"):
                guard = SafetyGuard(policy=load_safety_policy())
                v = guard.check(
                    {"action": action, "name": label, "text": text},
                    target_element=target_el,
                    window_title=str(pm.get("title") or ""),
                    window_url=str(pm.get("url") or ""),
                )
                if not v.allowed:
                    return {"ok": False, "status": "blocked_safety", "category": v.category, "reason": v.reason, "workspace": target_ws}

            if win_rect:
                wx, wy, ww, wh = win_rect
                top = float(pm.get("chromeTop") or 88.0)
                _glide_overlay_cursor(
                    rpc_fn,
                    aid,
                    None,
                    (wx + tx / vw * ww, wy + top + ty / vh * max(1.0, wh - top)),
                    action="click" if action == "click" else ("type" if action == "type" else "move"),
                    label=aid,
                    workspace=target_ws,
                )

            if action == "click":
                if name and target_el is None and x is None:
                    return {"ok": False, "status": "target_not_found", "error": f"control {name!r} not found", "workspace": target_ws}
                cdp.dispatch_click(tx, ty)
            elif action == "type":
                if name and target_el is None and x is None:
                    return {"ok": False, "status": "target_not_found", "error": f"control {name!r} not found", "workspace": target_ws}
                cdp.dispatch_click(tx, ty)
                # Zero-clipboard text insertion via CDP Input.insertText
                cdp.call("Input.insertText", {"text": str(text)}, timeout=1.5)
                if enter:
                    cdp.call("Input.dispatchKeyEvent", {"type": "keyDown", "key": "Enter", "code": "Enter", "windowsVirtualKeyCode": 13}, timeout=1.0)
                    cdp.call("Input.dispatchKeyEvent", {"type": "keyUp", "key": "Enter", "code": "Enter", "windowsVirtualKeyCode": 13}, timeout=1.0)
            elif action == "scroll":
                cdp.dispatch_wheel(tx, ty, float(notches) * 120.0)
            else:
                return {"ok": False, "status": "error", "error": f"unknown workspace action '{action}'"}

            return {
                "ok": True,
                "status": "done",
                "lane": "workspace_cdp",
                "action": action,
                "workspace": target_ws,
                "label": label,
                "x": round(tx, 1),
                "y": round(ty, 1),
                "total_ms": round((time.monotonic() - t0) * 1000.0, 1),
            }
        finally:
            if hasattr(cdp, "set_focus_emulation"):
                try:
                    cdp.set_focus_emulation(False)
                except Exception:
                    pass
            try:
                rpc_fn("cursor.hide", {"agent_id": aid})
            except Exception:
                pass
            if own_cdp:
                cdp.close()
    finally:
        try:
            rpc_fn("scope.clear", {"agent_id": aid})
        except Exception:
            pass


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="oma-use ws-act", description="Zero-seat 1-shot actions on leased live workspace(s)")
    ap.add_argument("-w", "--workspaces", "--workspace", dest="workspaces", required=True, help="Workspace id(s), e.g. 8 or 6,8")
    ap.add_argument("action", choices=["read", "tree", "click", "type", "scroll"])
    ap.add_argument("--name", default="", help="Accessible control name to target")
    ap.add_argument("--text", default="", help="Text to insert (for type; zero clipboard)")
    ap.add_argument("--enter", action="store_true", help="Press Enter after typing")
    ap.add_argument("--x", type=float, default=None)
    ap.add_argument("--y", type=float, default=None)
    ap.add_argument("--notches", type=int, default=5, help="Scroll notches (+down / -up)")
    ap.add_argument("--stop-before", dest="stop_before", default="", help="Stop cleanly before matching control")
    ap.add_argument("--agent-id", dest="agent_id", default="")
    ap.add_argument("--socket", default=None)
    ap.add_argument("-j", "--json", action="store_true")
    args = ap.parse_args(argv)

    res = execute_ws_action(
        args.action,
        workspaces=args.workspaces,
        name=args.name,
        text=args.text,
        x=args.x,
        y=args.y,
        notches=args.notches,
        enter=args.enter,
        stop_before=args.stop_before,
        agent_id=args.agent_id,
        sock_path=args.socket,
    )
    if args.json or args.action in ("read", "tree"):
        print(json.dumps(res, indent=2))
    else:
        if res.get("ok"):
            print(f"oma-use ws-act [ws:{res.get('workspace')}] {res.get('status')} ({res.get('total_ms')}ms)")
        else:
            print(f"oma-use ws-act [{res.get('status')}]: {res.get('reason') or res.get('error')}", file=sys.stderr)
    return 0 if res.get("ok") else (5 if res.get("status") == "lease_busy" else 1)


if __name__ == "__main__":
    raise SystemExit(main())
