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
    _cdp_base_urls,
    _glide_overlay_cursor,
    _matches_stop_before,
    _no_focus_steal,
    find_live_cdp_tab,
    list_live_cdp_tabs,
)
from oma_use_runner import SafetyGuard, _load_oma_used, load_safety_policy  # noqa: E402
from oma_used_skydive import WorkspaceContainmentGuard, discover_hyprland_signature, parse_workspaces  # noqa: E402


_SPECIAL_KEYS: dict[str, tuple[str, str, int]] = {
    "return": ("Enter", "Enter", 13),
    "enter": ("Enter", "Enter", 13),
    "escape": ("Escape", "Escape", 27),
    "esc": ("Escape", "Escape", 27),
    "tab": ("Tab", "Tab", 9),
    "backspace": ("Backspace", "Backspace", 8),
    "delete": ("Delete", "Delete", 46),
    "space": (" ", "Space", 32),
    "up": ("ArrowUp", "ArrowUp", 38),
    "arrowup": ("ArrowUp", "ArrowUp", 38),
    "down": ("ArrowDown", "ArrowDown", 40),
    "arrowdown": ("ArrowDown", "ArrowDown", 40),
    "left": ("ArrowLeft", "ArrowLeft", 37),
    "arrowleft": ("ArrowLeft", "ArrowLeft", 37),
    "right": ("ArrowRight", "ArrowRight", 39),
    "arrowright": ("ArrowRight", "ArrowRight", 39),
    "home": ("Home", "Home", 36),
    "end": ("End", "End", 35),
    "pageup": ("PageUp", "PageUp", 33),
    "pagedown": ("PageDown", "PageDown", 34),
}


def _dispatch_cdp_key_combo(cdp: Any, combo: str) -> None:
    """Send a keyboard shortcut or key press zero-seat over CDP Input.dispatchKeyEvent."""
    parts = [p.strip() for p in str(combo or "").split("+") if p.strip()]
    if not parts:
        raise ValueError("empty key combo")
    mods = 0
    for mod in parts[:-1]:
        ml = mod.lower()
        if ml in ("alt", "option"):
            mods |= 1
        elif ml in ("ctrl", "control"):
            mods |= 2
        elif ml in ("meta", "super", "cmd", "command", "logo"):
            mods |= 4
        elif ml == "shift":
            mods |= 8
        else:
            raise ValueError(f"unknown modifier: {mod}")
    raw_key = parts[-1]
    kl = raw_key.lower()
    if kl in _SPECIAL_KEYS:
        key, code, vk = _SPECIAL_KEYS[kl]
        text = "\r" if key == "Enter" else (" " if key == " " else "")
    elif len(raw_key) == 1 and raw_key.isalpha():
        upper = raw_key.upper()
        key = upper if (mods & 8) else raw_key.lower()
        code = f"Key{upper}"
        vk = ord(upper)
        text = "" if (mods & (1 | 2 | 4)) else key
    elif len(raw_key) == 1 and raw_key.isdigit():
        key = raw_key
        code = f"Digit{raw_key}"
        vk = ord(raw_key)
        text = "" if (mods & (1 | 2 | 4)) else key
    else:
        key = raw_key
        code = raw_key
        vk = ord(raw_key.upper()) if len(raw_key) == 1 else 0
        text = "" if (mods & (1 | 2 | 4)) else (raw_key if len(raw_key) == 1 else "")

    down: dict[str, Any] = {
        "type": "rawKeyDown" if (mods & (1 | 2 | 4)) or not text else "keyDown",
        "key": key,
        "code": code,
        "windowsVirtualKeyCode": vk,
        "nativeVirtualKeyCode": vk,
        "modifiers": mods,
    }
    if text:
        down["text"] = text
        down["unmodifiedText"] = text
    cdp.call("Input.dispatchKeyEvent", down, timeout=1.5)
    cdp.call(
        "Input.dispatchKeyEvent",
        {
            "type": "keyUp",
            "key": key,
            "code": code,
            "windowsVirtualKeyCode": vk,
            "nativeVirtualKeyCode": vk,
            "modifiers": mods,
        },
        timeout=1.5,
    )


def _cdp_base_from_ws(ws_url: str) -> str:
    import urllib.parse
    try:
        u = urllib.parse.urlparse(str(ws_url or ""))
        if u.hostname and u.port:
            host = f"[{u.hostname}]" if ":" in u.hostname else u.hostname
            return f"http://{host}:{u.port}"
    except Exception:
        pass
    bases = _cdp_base_urls()
    return bases[0] if bases else "http://127.0.0.1:9222"


def _browser_ws_url(base_url: str) -> str:
    import urllib.request
    try:
        with urllib.request.urlopen(f"{base_url.rstrip('/')}/json/version", timeout=0.6) as resp:
            info = json.loads(resp.read().decode("utf-8", errors="replace"))
        if isinstance(info, dict) and info.get("webSocketDebuggerUrl"):
            return str(info["webSocketDebuggerUrl"])
    except Exception:
        pass
    return ""


def _list_tabs_from_base(base_url: str) -> list[dict[str, Any]]:
    import urllib.request
    try:
        with urllib.request.urlopen(f"{base_url.rstrip('/')}/json/list", timeout=0.6) as resp:
            raw = json.loads(resp.read().decode("utf-8", errors="replace"))
        if isinstance(raw, list):
            return [t for t in raw if isinstance(t, dict) and t.get("type") == "page" and t.get("webSocketDebuggerUrl")]
    except Exception:
        pass
    return list_live_cdp_tabs()


def _open_tab_in_same_window(
    anchor_tab: dict[str, Any],
    url: str,
    *,
    cdp_client: Any = None,
    browser_client: Any = None,
    list_tabs_fn: Callable[[], list[dict[str, Any]]] | None = None,
    connect_tab_fn: Callable[[str], Any] | None = None,
) -> dict[str, Any]:
    """Open a new tab STRICTLY inside anchor_tab's browser window without touching other workspaces or stealing focus.

    Never uses Target.createTarget (which Chromium routes to the last-focused browser window on any workspace).
    Instead uses Runtime.evaluate(window.open('about:blank', '_blank'), userGesture=True) on the leased workspace's
    own anchor tab, verifies Browser.getWindowForTarget(new_tab) == Browser.getWindowForTarget(anchor), and then
    calls Page.navigate(url) on the new tab.
    """
    clean_url = str(url or "").strip()
    if not clean_url or not clean_url.startswith(("http://", "https://", "file://")):
        return {"ok": False, "status": "error", "error": "url must start with http://, https://, or file://"}

    base_url = _cdp_base_from_ws(str(anchor_tab.get("ws_url") or ""))
    tabs_fn = list_tabs_fn or (lambda: _list_tabs_from_base(base_url))
    anchor_id = str(anchor_tab.get("id") or str(anchor_tab.get("ws_url") or "").rsplit("/", 1)[-1])

    own_bc = browser_client is None
    bc = browser_client
    if bc is None:
        bws = _browser_ws_url(base_url)
        if bws:
            bc = CdpPageClient(bws)
            bc.connect()

    anchor_win_id = None
    if bc is not None and anchor_id:
        try:
            anchor_win_id = (bc.call("Browser.getWindowForTarget", {"targetId": anchor_id}, timeout=1.5) or {}).get("windowId")
        except Exception:
            anchor_win_id = None

    before_ids = {str(t.get("id") or "") for t in tabs_fn()}

    own_anchor = cdp_client is None
    ac = cdp_client or CdpPageClient(anchor_tab["ws_url"])
    if own_anchor:
        ac.connect()
    try:
        ac.call(
            "Runtime.evaluate",
            {"expression": "Boolean(window.open('about:blank', '_blank'))", "userGesture": True, "returnByValue": True},
            timeout=2.0,
        )
    finally:
        if own_anchor:
            ac.close()

    new_tab = None
    deadline = time.monotonic() + 2.5
    while time.monotonic() < deadline:
        now_tabs = tabs_fn()
        added = [t for t in now_tabs if str(t.get("id") or "") not in before_ids]
        if added:
            new_tab = added[0]
            break
        time.sleep(0.05)

    if new_tab is None:
        if own_bc and bc is not None:
            bc.close()
        return {"ok": False, "status": "error", "error": "new tab did not appear in leased workspace browser window"}

    new_id = str(new_tab.get("id") or "")
    new_win_id = None
    if bc is not None and new_id:
        try:
            new_win_id = (bc.call("Browser.getWindowForTarget", {"targetId": new_id}, timeout=1.5) or {}).get("windowId")
        except Exception:
            new_win_id = None

    if anchor_win_id is not None and new_win_id is not None and new_win_id != anchor_win_id:
        # Hard containment guard: never leave a tab stranded on another workspace's browser window!
        try:
            bc.call("Target.closeTarget", {"targetId": new_id}, timeout=1.5)
        except Exception:
            pass
        if own_bc and bc is not None:
            bc.close()
        return {
            "ok": False,
            "status": "wrong_window_aborted",
            "error": f"new tab opened in window {new_win_id} instead of leased workspace window {anchor_win_id}; closed immediately",
        }

    nc = connect_tab_fn(new_tab["webSocketDebuggerUrl"]) if connect_tab_fn else CdpPageClient(new_tab["webSocketDebuggerUrl"])
    if connect_tab_fn is None:
        nc.connect()
    try:
        nc.call("Page.navigate", {"url": clean_url}, timeout=4.0)
    finally:
        if connect_tab_fn is None:
            nc.close()
        if own_bc and bc is not None:
            bc.close()

    return {
        "ok": True,
        "status": "done",
        "lane": "workspace_cdp",
        "action": "open-tab",
        "url": clean_url,
        "tab_id": new_id,
        "window_id": new_win_id if new_win_id is not None else anchor_win_id,
        "same_window": True,
    }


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
    url: str = "",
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
                "reason": f"No CDP browser tab or app window found on workspace(s) {list(ws_tuple)}. An Electron app can be "
                          f"driven here only if it was started with a debugging port: oma-use launch --workspace {ws_tuple[0]} --cdp <app>",
            }

        target_ws = tab.get("workspace") or ws_tuple[0]
        win_rect = tab.get("window_rect")
        own_cdp = cdp_client is None
        live_allowed = (
            os.environ.get("OMA_USE_NO_LIVE_LAUNCH") != "1"
            or os.environ.get("OMA_ALLOW_LIVE_DISPLAY") == "1"
            or os.environ.get("OMA_USE_ALLOW_LIVE_RUN") == "1"
        )
        hypr_sig = os.environ.get("HYPRLAND_INSTANCE_SIGNATURE") or ""
        if own_cdp and live_allowed and not hypr_sig:
            hypr_sig = discover_hyprland_signature()
            if hypr_sig:
                os.environ["HYPRLAND_INSTANCE_SIGNATURE"] = hypr_sig
        guard_focus = own_cdp and bool(hypr_sig) and live_allowed
        containment_guard: WorkspaceContainmentGuard | None = None
        if guard_focus and action in ("click", "type", "key", "open-tab", "navigate"):
            try:
                containment_guard = WorkspaceContainmentGuard(
                    set(ws_tuple),
                    target_workspace=int(target_ws),
                    initial_state=live_st if isinstance(live_st, dict) else None,
                )
                if not containment_guard.start():
                    containment_guard = None
            except Exception:
                containment_guard = None

        def _finish_contained(out_dict: dict[str, Any], settle_s: float = 0.0) -> dict[str, Any]:
            if containment_guard is not None:
                if settle_s > 0:
                    time.sleep(settle_s)
                try:
                    containment_guard.stop()
                except Exception:
                    pass
                cw = containment_guard.contained_windows
                if cw:
                    out_dict["contained_windows"] = cw
            return out_dict

        if action == "open-tab":
            target_url = str(url or text or name or "").strip()
            with _no_focus_steal(guard_focus, settle_s=0.3):
                out = _open_tab_in_same_window(tab, target_url, cdp_client=cdp_client)
            out.setdefault("workspace", target_ws)
            out["total_ms"] = round((time.monotonic() - t0) * 1000.0, 1)
            return _finish_contained(out)

        if action == "navigate":
            target_url = str(url or text or name or "").strip()
            if not target_url or not target_url.startswith(("http://", "https://", "file://")):
                return _finish_contained({"ok": False, "status": "error", "error": "url must start with http://, https://, or file://", "workspace": target_ws})
            cdp = cdp_client or CdpPageClient(tab["ws_url"])
            if own_cdp:
                cdp.connect()
            try:
                with _no_focus_steal(guard_focus, settle_s=0.25):
                    cdp.call("Page.navigate", {"url": target_url}, timeout=4.0)
                return _finish_contained({
                    "ok": True,
                    "status": "done",
                    "lane": "workspace_cdp",
                    "action": "navigate",
                    "workspace": target_ws,
                    "url": target_url,
                    "total_ms": round((time.monotonic() - t0) * 1000.0, 1),
                })
            finally:
                if own_cdp:
                    cdp.close()

        cdp = cdp_client or CdpPageClient(tab["ws_url"])
        if own_cdp:
            cdp.connect()
        try:
          with _no_focus_steal(guard_focus, settle_s=0.1 if action in ("click", "type") else 0.0):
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
                    window_addr=str((tab.get("window") or {}).get("address") or ""),
                    win_origin=(wx, wy),
                )

            if action == "click":
                if name and target_el is None and x is None:
                    return {"ok": False, "status": "target_not_found", "error": f"control {name!r} not found", "workspace": target_ws}
                cdp.dispatch_click(tx, ty)
            elif action == "type":
                if name and target_el is None and x is None:
                    return {"ok": False, "status": "target_not_found", "error": f"control {name!r} not found", "workspace": target_ws}
                if name or x is not None or y is not None:
                    cdp.dispatch_click(tx, ty)
                # Zero-clipboard text insertion via CDP Input.insertText
                cdp.call("Input.insertText", {"text": str(text)}, timeout=1.5)
                if enter:
                    cdp.call("Input.dispatchKeyEvent", {"type": "keyDown", "key": "Enter", "code": "Enter", "windowsVirtualKeyCode": 13}, timeout=1.0)
                    cdp.call("Input.dispatchKeyEvent", {"type": "keyUp", "key": "Enter", "code": "Enter", "windowsVirtualKeyCode": 13}, timeout=1.0)
            elif action == "key":
                combo = str(name or text or "").strip()
                if not combo:
                    return {"ok": False, "status": "error", "error": "key combo is required (e.g. ctrl+k, Return, Escape)", "workspace": target_ws}
                _dispatch_cdp_key_combo(cdp, combo)
            elif action == "scroll":
                cdp.dispatch_wheel(tx, ty, float(notches) * 120.0)
            else:
                return {"ok": False, "status": "error", "error": f"unknown workspace action '{action}'"}

            return _finish_contained({
                "ok": True,
                "status": "done",
                "lane": "workspace_cdp",
                "action": action,
                "workspace": target_ws,
                "label": label,
                "x": round(tx, 1),
                "y": round(ty, 1),
                "total_ms": round((time.monotonic() - t0) * 1000.0, 1),
            }, settle_s=0.35 if action in ("click", "key") else 0.0)
        finally:
            if containment_guard is not None:
                try:
                    containment_guard.stop()
                except Exception:
                    pass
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
    ap.add_argument("action", choices=["read", "tree", "click", "type", "key", "scroll", "open-tab", "navigate"])
    ap.add_argument("target_arg", nargs="?", default="", help="Optional positional URL (for open-tab / navigate) or control name")
    ap.add_argument("--url", default="", help="URL for open-tab or navigate (http://, https://, file://)")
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

    eff_url = args.url or (args.target_arg if args.action in ("open-tab", "navigate") else "")
    eff_name = args.name or (args.target_arg if args.action not in ("open-tab", "navigate") else "")
    res = execute_ws_action(
        args.action,
        workspaces=args.workspaces,
        name=eff_name,
        text=args.text,
        url=eff_url,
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
