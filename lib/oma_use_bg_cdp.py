#!/usr/bin/env python3
"""Browser runs inside a hidden `oma-use bg` session: which browser and tab are meant, and the run itself.

Every Chromium-family browser that `oma-use bg run` starts gets --remote-debugging-port=0: the kernel picks a free
loopback port, and the browser writes it to DevToolsActivePort in its profile, which lies in the session's own state
directory. The browser is found through the process that owns the window in front, and has to prove that it is the one
that wrote the file, so a run never reaches another session's browser or the one on the person's desktop.

The run is the same loop that live voice mode uses (oma_use_cdp_live), without anything that belongs to the desktop.
Zero third-party dependencies. MIT License.
"""
from __future__ import annotations

import json
import os
import re
import threading
import time
import urllib.request
from typing import Any, Callable

import oma_use_approval as approval
from oma_use_cdp_live import _front_tabs, _is_browser_window, _tab_visibility, run_live_cdp_goal
from oma_use_telemetry import log_event

LIVE_PORT = 9222  # by custom the browser on the desktop; never driven from here
BG_MAX_STEPS = 24
UNLIMITED_STEPS = 120  # what a swarm job without a cap gets


def session_state_dir(session: str = "default") -> str:
    """Where bin/oma-use-bg keeps the files of a session."""
    base = os.environ.get("OMA_USE_BG_STATE_DIR") or os.path.join(
        os.environ.get("XDG_STATE_HOME") or os.path.expanduser("~/.local/state"), "oma-use", "bg")
    base = re.sub(r"/sessions/[\w.-]+$", "", base.rstrip("/"))
    return base if session == "default" else os.path.join(base, "sessions", session)


def _get(url: str, timeout: float = 0.6) -> Any:
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))  # loopback only, whatever the proxy settings say
    with opener.open(url, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8", errors="replace"))


def profile_port(profile: str) -> int:
    """The debugging port of the browser running on this profile, or 0. A file left by one that is gone does not count."""
    try:
        with open(os.path.join(profile, "DevToolsActivePort"), encoding="ascii") as fh:
            port, path = fh.read().split()[:2]
        if int(port) == LIVE_PORT:
            return 0
        said = str(_get(f"http://127.0.0.1:{int(port)}/json/version").get("webSocketDebuggerUrl") or "")
        return int(port) if path.startswith("/devtools/browser/") and said.endswith(path) else 0
    except (OSError, ValueError, AttributeError):
        return 0


def session_port(session: str) -> int:
    return profile_port(os.path.join(session_state_dir(session), "chromium-profile"))


def _listens(pid: int, port: int) -> bool:
    """Whether this process itself holds the loopback port."""
    try:
        with open("/proc/net/tcp", encoding="ascii") as fh:
            held = {f"socket:[{r[9]}]" for r in map(str.split, fh) if r[3] == "0A" and r[1] == f"0100007F:{port:04X}"}
        fds = f"/proc/{pid}/fd"
        return bool(held) and any(_link(os.path.join(fds, fd)) in held for fd in os.listdir(fds))
    except OSError:
        return False


def _link(path: str) -> str:
    try:
        return os.readlink(path)
    except OSError:
        return ""


def process_port(pid: Any) -> int:
    """The debugging port of the browser process that owns a window, or 0."""
    try:
        with open(f"/proc/{int(pid)}/cmdline", "rb") as fh:
            line = fh.read().decode("utf-8", errors="replace").rstrip("\0 ")
    except (OSError, TypeError, ValueError):
        return 0

    # Chromium writes its arguments over again as one line with spaces between them
    args = line.split("\0") if "\0" in line else re.split(r" (?=--|\w+:)", line)

    def value(flag: str) -> str:
        return next((a.split("=", 1)[1] for a in reversed(args) if a.startswith(flag + "=")), "")
    asked = value("--remote-debugging-port")
    if asked.isdigit() and int(asked) not in (0, LIVE_PORT):
        return int(asked) if _listens(int(pid), int(asked)) else 0
    return profile_port(value("--user-data-dir")) if asked == "0" and value("--user-data-dir") else 0


def find_bg_tab(state: dict[str, Any] | None) -> dict[str, Any] | None:
    """The tab in front in the focused window, as run_live_cdp_goal wants it. None when that window is no browser we can drive."""
    wins = [w for w in ((state or {}).get("windows") or []) if isinstance(w, dict)]
    front = next((w for w in wins if w.get("focused")), wins[0] if len(wins) == 1 else None)
    if front is None or not _is_browser_window(front):
        return None
    port = process_port(front.get("pid"))
    if not port:
        return None
    try:
        listed = _get(f"http://127.0.0.1:{port}/json/list")
    except (OSError, ValueError):
        return None
    tabs = [t for t in listed if t.get("type") == "page" and t.get("webSocketDebuggerUrl")
            and not str(t.get("url") or "").startswith(("devtools://", "chrome-extension://"))]
    shown, _ = _front_tabs(tabs, [w for w in wins if w.get("pid") == front.get("pid")], _tab_visibility)
    tab = next((t for t, w in shown if w is front), None) or next((t for t, _ in shown), None) or next(iter(tabs), None)
    if tab is None:
        return None
    return {"tab": tab, "tabs": tabs, "ws_url": str(tab["webSocketDebuggerUrl"]), "url": str(tab.get("url") or ""),
            "title": str(tab.get("title") or ""), "window": None, "window_rect": None}


def gate_approval(session: str, cancel_event: threading.Event | None = None, timeout_s: float = approval.GATE_TIMEOUT_S,
                  on_wait: Callable[[dict[str, Any] | None], None] | None = None, origin: str = "") -> Callable[[dict[str, Any]], str]:
    """An approval_fn that opens a gate (oma_use_approval) and waits for a person's answer.

    Whoever shows the question lists approval.pending_gates() and answers with approval.decide(decision, gate_id).
    on_wait gets what is asked, with its gate_id, and None once it is over. origin is only given for one that is not a hidden session.
    """
    origin = origin or f"bg:{session}"

    def ask(info: dict[str, Any]) -> str:
        answer = "deny"
        try:
            gate = approval.ApprovalGate(str(info["category"]), str(info.get("domain") or ""), bool(info.get("can_always")), timeout_s=timeout_s,
                                         origin=origin, action=str(info.get("action") or ""), label=str(info.get("label") or "")[:80])
        except OSError as exc:
            log_event("bg.gate", action="unavailable", category=info["category"], error=str(exc)[:160])
            return answer
        try:
            log_event("bg.gate", action="open", gate_id=gate.gate_id, target=origin, category=info["category"], domain=info.get("domain"))
            if on_wait is not None:
                on_wait({**info, "gate_id": gate.gate_id})
            answer = gate.wait(cancel_event)
            return answer
        finally:
            gate.close()
            log_event("bg.gate", action="closed", gate_id=gate.gate_id, target=origin, answer=answer)
            if on_wait is not None:
                on_wait(None)
    return ask


def run_bg_cdp_goal(goal: str, tab: dict[str, Any], *, session: str, max_steps: int | None = None,
                    on_step: Callable[[dict[str, Any]], None] | None = None, **kw: Any) -> dict[str, Any]:
    """Drive a tab of a hidden session. The result has the keys that oma_use_runner.run_goal gives."""
    count, last = 0, time.monotonic()

    def acted(a: dict[str, Any]) -> None:
        nonlocal count, last
        count, was, last = count + 1, last, time.monotonic()
        if on_step is not None:
            at = [a["x"], a["y"]] if "x" in a and "y" in a else None  # 0 to 1000 of the page
            on_step({"step": count, "sub": 1, "tier": 1, "subtier": "cdp", "raw_action": a["kind"], "action": a, "target_xy": at,
                     "latency_ms": round((last - was) * 1000.0, 1), "ok": True})
    steps = BG_MAX_STEPS if max_steps is None else max_steps if max_steps > 0 else UNLIMITED_STEPS
    res = run_live_cdp_goal(goal, tab, isolated=True, max_steps=steps, on_action=acted, **kw)
    return {**res, "tier": 1, "subtier": "cdp", "target": f"bg:{session}"}
