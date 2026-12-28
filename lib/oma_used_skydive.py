#!/usr/bin/env python3
"""Unified Skydive Control Plane: Spatial Scopes, Serialized Live Seat Arbiter, and Zero-Seat Lane Router.

Enables 1 co-pilot or N swarming agents to work cleanly across:
  - `bg` (hidden isolated `oma-use bg` / FactorySlot seats — default)
  - `half` / `split` / `window:<addr>` / `monitor:<name>` (hard spatial bbox fence + subtle 1px HUD border)
  - `full` (full live desktop)

Execution always prefers parallel zero-seat lanes (`bg` -> Brave CDP -> DBus MPRIS -> Coloring Book `:5889` REST)
while animating N named cursors on the Skydive Cursor Stage. Native desktop clicks serialize through the
LiveSeatArbiter with 500ms human-activity preemption (`input.nack`) and instant cursor + TUI focus restore.
"""
from __future__ import annotations

import dataclasses
import json
import os
import subprocess
import threading
import time
from typing import Any, Callable


@dataclasses.dataclass
class ScopeLease:
    agent_id: str
    scope: str  # bg | half | split | window | monitor | box | full
    label: str
    color: str = "cyan"
    monitor: str = ""
    half_side: str = ""  # left | right
    window_query: str = ""
    explicit_box: list[int] | None = None
    bg_session: str = "default"
    updated_at: float = dataclasses.field(default_factory=time.time)

    @property
    def is_live(self) -> bool:
        return self.scope != "bg"

    def to_dict(self, resolved_box: list[int] | None = None) -> dict[str, Any]:
        return {
            "agent_id": self.agent_id,
            "scope": self.scope,
            "is_live": self.is_live,
            "label": self.label,
            "color": self.color,
            "monitor": self.monitor,
            "half_side": self.half_side,
            "window_query": self.window_query,
            "box": resolved_box if resolved_box is not None else self.explicit_box,
            "bg_session": self.bg_session,
            "updated_at": round(self.updated_at, 3),
        }


def resolve_scope_box(lease: ScopeLease, state: dict[str, Any] | None) -> list[int] | None:
    """Resolve a ScopeLease into its current global desktop bounding box [x, y, w, h], or None for bg."""
    if not lease.is_live:
        return None
    if lease.scope == "box" and lease.explicit_box and len(lease.explicit_box) == 4:
        return [int(v) for v in lease.explicit_box]

    st = state or {}
    monitors = [m for m in (st.get("monitors") or []) if isinstance(m, dict) and not m.get("disabled")]
    windows = [w for w in (st.get("windows") or []) if isinstance(w, dict)]

    if lease.scope == "window" and lease.window_query:
        q = lease.window_query.lower()
        for w in windows:
            addr = str(w.get("address") or "").lower()
            cls = str(w.get("class") or "").lower()
            title = str(w.get("title") or "").lower()
            if q == addr or q in cls or q in title:
                at = w.get("at")
                sz = w.get("size")
                if isinstance(at, list) and len(at) == 2 and isinstance(sz, list) and len(sz) == 2:
                    return [int(at[0]), int(at[1]), max(1, int(sz[0])), max(1, int(sz[1]))]
                if all(k in w for k in ("x", "y", "width", "height")):
                    return [int(w["x"]), int(w["y"]), max(1, int(w["width"])), max(1, int(w["height"]))]
        return lease.explicit_box

    ordered = sorted(monitors, key=lambda m: (int(m.get("x", 0)), int(m.get("y", 0)), str(m.get("name", ""))))
    if not ordered:
        return lease.explicit_box or [0, 0, 3440, 1440]

    if lease.scope == "full":
        x0 = min(int(m.get("x", 0)) for m in ordered)
        y0 = min(int(m.get("y", 0)) for m in ordered)
        x1 = max(int(m.get("x", 0)) + int(m.get("width", 1920)) for m in ordered)
        y1 = max(int(m.get("y", 0)) + int(m.get("height", 1080)) for m in ordered)
        return [x0, y0, max(1, x1 - x0), max(1, y1 - y0)]

    # Pick target monitor for `monitor` / `half` / `split`
    target_mon = None
    ml = (lease.monitor or "").strip().lower()
    if ml == "left":
        target_mon = ordered[0]
    elif ml == "right":
        target_mon = ordered[-1]
    elif ml:
        target_mon = next((m for m in ordered if str(m.get("name", "")).lower() == ml), None)
    if target_mon is None:
        # Default to non-focused monitor if 2+ monitors, else first
        focused = next((m for m in ordered if m.get("focused")), ordered[0])
        target_mon = next((m for m in ordered if m is not focused), focused) if len(ordered) >= 2 else ordered[0]

    mx, my = int(target_mon.get("x", 0)), int(target_mon.get("y", 0))
    mw, mh = int(target_mon.get("width", 1920)), int(target_mon.get("height", 1080))

    if lease.scope == "monitor":
        return [mx, my, mw, mh]

    if lease.scope in ("half", "split"):
        hw = max(1, mw // 2)
        if lease.half_side == "right":
            return [mx + hw, my, mw - hw, mh]
        return [mx, my, hw, mh]

    return [mx, my, mw, mh]


def point_in_box(x: int | float, y: int | float, box: list[int]) -> bool:
    bx, by, bw, bh = box
    return (bx <= x <= bx + bw) and (by <= y <= by + bh)


class ScopeManager:
    """Manages per-agent ScopeLeases (bg | half | split | window | monitor | box | full)."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._leases: dict[str, ScopeLease] = {}

    def parse_and_set(
        self,
        agent_id: str,
        scope_spec: str = "bg",
        *,
        monitor: str = "",
        box: list[int] | None = None,
        label: str = "",
        color: str = "cyan",
        bg_session: str = "default",
        state: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        aid = str(agent_id or "default").strip()[:64]
        raw = str(scope_spec or "bg").strip()
        low = raw.lower()

        scope = "bg"
        half_side = ""
        mon = str(monitor or "").strip()
        win_q = ""
        exp_box = [int(v) for v in box] if (isinstance(box, list) and len(box) == 4) else None
        lbl = label.strip() if label else ""

        if low in ("bg", "background", "hidden"):
            scope = "bg"
            lbl = lbl or "Background"
        elif low in ("full", "fullscreen", "desktop", "all"):
            scope = "full"
            lbl = lbl or "Full Screen"
        elif low in ("half", "split", "half:left", "split:left", "left-half"):
            scope = "half"
            half_side = "left"
            lbl = lbl or "Left Half"
        elif low in ("half:right", "split:right", "right-half"):
            scope = "half"
            half_side = "right"
            lbl = lbl or "Right Half"
        elif low.startswith("monitor:"):
            scope = "monitor"
            mon = raw.split(":", 1)[1].strip()
            lbl = lbl or f"Monitor {mon}"
        elif low in ("left", "right"):
            scope = "monitor"
            mon = low
            lbl = lbl or f"{low.title()} Monitor"
        elif low.startswith("window:"):
            scope = "window"
            win_q = raw.split(":", 1)[1].strip()
            lbl = lbl or f"Window {win_q[:20]}"
        elif low == "box" or exp_box is not None:
            if not exp_box:
                raise ValueError("scope 'box' requires box=[x,y,w,h]")
            scope = "box"
            lbl = lbl or "Custom Fence"
        else:
            raise ValueError(f"unknown scope '{raw}' (use bg, half, half:right, monitor:left|right, window:<name>, box, or full)")

        lease = ScopeLease(
            agent_id=aid,
            scope=scope,
            label=lbl,
            color=str(color or "cyan"),
            monitor=mon,
            half_side=half_side,
            window_query=win_q,
            explicit_box=exp_box,
            bg_session=str(bg_session or "default"),
        )
        with self._lock:
            self._leases[aid] = lease
        rbox = resolve_scope_box(lease, state)
        return lease.to_dict(resolved_box=rbox)

    def get(self, agent_id: str) -> ScopeLease | None:
        with self._lock:
            return self._leases.get(str(agent_id or "default").strip())

    def clear(self, agent_id: str | None = None) -> int:
        with self._lock:
            if agent_id:
                return 1 if self._leases.pop(str(agent_id).strip(), None) is not None else 0
            n = len(self._leases)
            self._leases.clear()
            return n

    def list(self, state: dict[str, Any] | None = None) -> list[dict[str, Any]]:
        with self._lock:
            leases = list(self._leases.values())
        return [l.to_dict(resolved_box=resolve_scope_box(l, state)) for l in leases]

    def validate_point(
        self,
        agent_id: str,
        x: int | float,
        y: int | float,
        state: dict[str, Any] | None = None,
    ) -> tuple[bool, str, list[int] | None]:
        lease = self.get(agent_id)
        if lease is None:
            # No explicit scope registered -> default allow only when caller explicitly targets live
            return (True, "ok", None)
        if not lease.is_live:
            return (False, "scope.bg_only:agent_restricted_to_bg", None)
        box = resolve_scope_box(lease, state)
        if box is None:
            return (False, f"fence.unresolved:{lease.scope}", None)
        if not point_in_box(x, y, box):
            return (False, f"fence.out_of_bounds:({int(x)},{int(y)}) outside {box}", box)
        return (True, "ok", box)


class LiveSeatArbiter:
    """Serializes live native clicks across N agents with 500ms human preemption + cursor/focus restore."""

    def __init__(self, scopes: ScopeManager, human_guard_ms: float = 500.0) -> None:
        self.scopes = scopes
        self.human_guard_ms = float(human_guard_ms)
        self._seat_lock = threading.Lock()
        self._human_lock = threading.Lock()
        self._last_human_ts = 0.0
        self._last_observed_cursor: tuple[int, int] | None = None
        self.tx_count = 0

    def record_human_activity(self, now_mono: float | None = None) -> None:
        ts = time.monotonic() if now_mono is None else float(now_mono)
        with self._human_lock:
            self._last_human_ts = max(self._last_human_ts, ts)

    def check_human_active(
        self,
        *,
        is_preempted_fn: Callable[[], bool] | None = None,
        cursor_probe_fn: Callable[[], tuple[int, int] | None] | None = None,
        now_mono: float | None = None,
    ) -> tuple[bool, str, int]:
        now = time.monotonic() if now_mono is None else float(now_mono)
        if is_preempted_fn is not None and is_preempted_fn():
            return (True, "hardware_preempt", int(self.human_guard_ms))

        # Check cursor drift against our last saved post-action position
        if cursor_probe_fn is not None:
            try:
                cur = cursor_probe_fn()
            except Exception:
                cur = None
            with self._human_lock:
                if cur is not None and self._last_observed_cursor is not None:
                    dx = abs(cur[0] - self._last_observed_cursor[0])
                    dy = abs(cur[1] - self._last_observed_cursor[1])
                    if dx >= 10 or dy >= 10:
                        self._last_human_ts = max(self._last_human_ts, now)
                if cur is not None:
                    self._last_observed_cursor = cur

        with self._human_lock:
            elapsed_ms = (now - self._last_human_ts) * 1000.0
            if self._last_human_ts > 0 and elapsed_ms < self.human_guard_ms:
                rem = max(1, int(round(self.human_guard_ms - elapsed_ms)))
                return (True, "human_active", rem)
        return (False, "ok", 0)

    def execute_click_tx(
        self,
        *,
        agent_id: str,
        x: int,
        y: int,
        action_fn: Callable[[], Any],
        state_fn: Callable[[], dict[str, Any]] | None = None,
        is_preempted_fn: Callable[[], bool] | None = None,
        cursor_probe_fn: Callable[[], tuple[int, int] | None] | None = None,
        active_window_fn: Callable[[], str] | None = None,
        restore_cursor_fn: Callable[[int, int], Any] | None = None,
        restore_focus_fn: Callable[[str], Any] | None = None,
        now_mono: float | None = None,
    ) -> dict[str, Any]:
        t0 = time.monotonic()
        with self._seat_lock:
            human_busy, h_reason, retry_ms = self.check_human_active(
                is_preempted_fn=is_preempted_fn,
                cursor_probe_fn=cursor_probe_fn,
                now_mono=now_mono,
            )
            if human_busy:
                return {
                    "ok": False,
                    "error": "input.nack",
                    "reason": h_reason,
                    "retry_after_ms": retry_ms,
                    "agent_id": agent_id,
                }

            st = state_fn() if state_fn is not None else {}
            ok_fence, f_reason, f_box = self.scopes.validate_point(agent_id, x, y, st)
            if not ok_fence:
                return {
                    "ok": False,
                    "error": "fence.out_of_bounds" if f_reason.startswith("fence.") else "scope.denied",
                    "reason": f_reason,
                    "fence_box": f_box,
                    "agent_id": agent_id,
                }

            prev_cursor = None
            if cursor_probe_fn is not None:
                try:
                    prev_cursor = cursor_probe_fn()
                except Exception:
                    prev_cursor = None
            prev_win = ""
            if active_window_fn is not None:
                try:
                    prev_win = str(active_window_fn() or "")
                except Exception:
                    prev_win = ""

            restored_cursor = False
            restored_focus = False
            try:
                result = action_fn()
            finally:
                if prev_cursor is not None and restore_cursor_fn is not None:
                    try:
                        restore_cursor_fn(prev_cursor[0], prev_cursor[1])
                        restored_cursor = True
                        with self._human_lock:
                            self._last_observed_cursor = prev_cursor
                    except Exception:
                        pass
                if prev_win and restore_focus_fn is not None:
                    try:
                        restore_focus_fn(prev_win)
                        restored_focus = True
                    except Exception:
                        pass

            self.tx_count += 1
            return {
                "ok": True,
                "lane": "live_seat",
                "agent_id": agent_id,
                "tx": self.tx_count,
                "restored_cursor": restored_cursor,
                "restored_focus": restored_focus,
                "fence_box": f_box,
                "duration_ms": round((time.monotonic() - t0) * 1000.0, 2),
                "result": result,
            }


def dispatch_mpris(cmd: str) -> dict[str, Any]:
    """Zero-seat media control via DBus MPRIS (no playerctl dependency, zero mouse clicks)."""
    method_map = {
        "play": "Play",
        "pause": "Pause",
        "toggle": "PlayPause",
        "play_pause": "PlayPause",
        "next": "Next",
        "prev": "Previous",
        "previous": "Previous",
    }
    dbus_method = method_map.get((cmd or "").strip().lower())
    if not dbus_method:
        return {"ok": False, "error": f"unknown media cmd '{cmd}' (use play|pause|toggle|next|prev)"}
    try:
        r = subprocess.run(["busctl", "--user", "--list", "list"], capture_output=True, text=True, timeout=1.0)
        players = [line.split()[0] for line in r.stdout.splitlines() if "org.mpris.MediaPlayer2." in line and line.split()]
        if not players:
            return {"ok": False, "error": "no active MPRIS media player found"}
        bus_name = players[0]
        call = subprocess.run(
            ["busctl", "--user", "call", bus_name, "/org/mpris/MediaPlayer2", "org.mpris.MediaPlayer2.Player", dbus_method],
            capture_output=True,
            text=True,
            timeout=1.5,
        )
        return {"ok": call.returncode == 0, "lane": "mpris", "player": bus_name, "method": dbus_method, "stderr": call.stderr.strip()}
    except Exception as exc:
        return {"ok": False, "lane": "mpris", "error": str(exc)}


def select_execution_lane(params: dict[str, Any], lease: ScopeLease | None) -> str:
    """Deterministic zero-seat-first lane router: bg -> mpris -> coloring_book -> cdp -> live_seat."""
    kind = str(params.get("kind") or "").strip().lower()
    if kind == "media" or params.get("media_cmd"):
        return "mpris"
    if kind == "coloring_book" or params.get("coloring_book"):
        return "coloring_book"
    if kind == "browser_cdp" or params.get("cdp"):
        return "cdp"
    if str(params.get("target") or "").startswith("bg:") or (lease is not None and not lease.is_live):
        return "bg"
    return "live_seat"


def post_coloring_book_cursor(
    agent_id: str,
    x: int | float,
    y: int | float,
    label: str = "",
    color: str = "cyan",
    action: str = "move",
    base_url: str = "http://127.0.0.1:5889",
) -> bool:
    """Push agent cursor to UI Coloring Book (:5889) multiplayer canvas overlay (best-effort)."""
    try:
        payload = json.dumps({
            "agent_id": agent_id,
            "label": label or agent_id,
            "color": color,
            "x": x,
            "y": y,
            "action": action,
        }).encode("utf-8")
        import urllib.request  # 4 MB, for a call few people make
        req = urllib.request.Request(
            f"{base_url.rstrip('/')}/api/cursors",
            data=payload,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=0.6) as resp:
            return 200 <= resp.status < 300
    except Exception:
        return False
