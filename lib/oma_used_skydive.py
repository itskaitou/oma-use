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


class LeaseConflictError(RuntimeError):
    """Raised when an agent attempts to lease a workspace already held by another agent."""

    def __init__(self, holder: str, workspaces: list[int]) -> None:
        self.holder = str(holder)
        self.workspaces = sorted({int(w) for w in workspaces})
        ws_txt = ",".join(str(w) for w in self.workspaces)
        super().__init__(f"workspace(s) [{ws_txt}] already leased by '{self.holder}'")

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": False,
            "error": "lease.busy",
            "holder": self.holder,
            "workspaces": list(self.workspaces),
            "reason": str(self),
        }


def parse_workspaces(raw: Any) -> tuple[int, ...]:
    """Parse workspace spec (int, '8', '6,8', 'workspace:8', 'workspaces:6,8', or iterable) into unique ordered ints."""
    if raw is None or raw == "":
        return ()
    items: list[Any]
    if isinstance(raw, (list, tuple, set)):
        items = list(raw)
    elif isinstance(raw, int):
        items = [raw]
    else:
        txt = str(raw).strip()
        if ":" in txt:
            head, tail = txt.split(":", 1)
            if head.strip().lower() in ("ws", "workspace", "workspaces"):
                txt = tail.strip()
        items = [p.strip() for p in txt.replace(" ", ",").split(",") if p.strip()]
    out: list[int] = []
    seen: set[int] = set()
    for item in items:
        try:
            ws = int(item)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"invalid workspace id '{item}'") from exc
        if ws <= 0:
            raise ValueError(f"workspace id must be positive, got {ws}")
        if ws not in seen:
            seen.add(ws)
            out.append(ws)
    return tuple(out)


@dataclasses.dataclass
class ScopeLease:
    agent_id: str
    scope: str  # bg | half | split | window | monitor | box | full | workspace | workspaces | unfocused
    label: str
    color: str = "cyan"
    monitor: str = ""
    half_side: str = ""  # left | right
    window_query: str = ""
    explicit_box: list[int] | None = None
    bg_session: str = "default"
    workspaces: tuple[int, ...] = ()
    allow_seat_borrow: bool = False
    ttl_s: float = 0.0
    updated_at: float = dataclasses.field(default_factory=time.time)
    _expires_mono: float = 0.0

    @property
    def is_live(self) -> bool:
        return self.scope != "bg"

    @property
    def is_workspace_scoped(self) -> bool:
        return self.scope in ("workspace", "workspaces", "unfocused")

    def to_dict(self, resolved_box: list[int] | None = None) -> dict[str, Any]:
        return {
            "agent_id": self.agent_id,
            "scope": self.scope,
            "is_live": self.is_live,
            "is_workspace_scoped": self.is_workspace_scoped,
            "label": self.label,
            "color": self.color,
            "monitor": self.monitor,
            "half_side": self.half_side,
            "window_query": self.window_query,
            "box": resolved_box if resolved_box is not None else self.explicit_box,
            "bg_session": self.bg_session,
            "workspaces": list(self.workspaces),
            "allow_seat_borrow": self.allow_seat_borrow,
            "ttl_s": self.ttl_s,
            "updated_at": round(self.updated_at, 3),
        }


def _logical_mon_box(m: dict[str, Any]) -> list[int]:
    scale = float(m.get("scale") or 1.0)
    if scale <= 0:
        scale = 1.0
    w = max(1, int(round(int(m.get("width", 1920)) / scale)))
    h = max(1, int(round(int(m.get("height", 1080)) / scale)))
    return [int(m.get("x", 0)), int(m.get("y", 0)), w, h]


def resolve_scope_box(lease: ScopeLease, state: dict[str, Any] | None) -> list[int] | None:
    """Resolve a ScopeLease into its current global desktop bounding box [x, y, w, h], or None for bg."""
    if not lease.is_live:
        return None
    if lease.scope == "box" and lease.explicit_box and len(lease.explicit_box) == 4:
        return [int(v) for v in lease.explicit_box]

    st = state or {}
    monitors = [m for m in (st.get("monitors") or []) if isinstance(m, dict) and not m.get("disabled")]
    windows = [w for w in (st.get("windows") or []) if isinstance(w, dict)]

    if lease.scope in ("workspace", "workspaces") and lease.workspaces:
        primary_ws = lease.workspaces[0]
        for m in monitors:
            aw = m.get("activeWorkspace") if m.get("activeWorkspace") is not None else m.get("active_workspace")
            if isinstance(aw, dict):
                aw = aw.get("id")
            if aw == primary_ws:
                return _logical_mon_box(m)
        for w in windows:
            wws = w.get("workspace")
            if isinstance(wws, dict):
                wws = wws.get("id")
            if wws == primary_ws:
                wmon = w.get("monitor")
                for m in monitors:
                    if m.get("id") == wmon or m.get("name") == wmon:
                        return _logical_mon_box(m)
        if monitors:
            return _logical_mon_box(monitors[0])
        return lease.explicit_box

    if lease.scope == "unfocused":
        ordered_u = sorted(monitors, key=lambda m: (int(m.get("x", 0)), int(m.get("y", 0)), str(m.get("name", ""))))
        if ordered_u:
            x0 = min(int(m.get("x", 0)) for m in ordered_u)
            y0 = min(int(m.get("y", 0)) for m in ordered_u)
            x1 = max(int(m.get("x", 0)) + int(m.get("width", 1920)) for m in ordered_u)
            y1 = max(int(m.get("y", 0)) + int(m.get("height", 1080)) for m in ordered_u)
            return [x0, y0, max(1, x1 - x0), max(1, y1 - y0)]
        return lease.explicit_box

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
    """Manages per-agent ScopeLeases (bg | half | split | window | monitor | box | full | workspace | workspaces | unfocused)."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._leases: dict[str, ScopeLease] = {}

    def _prune_locked(self, now_mono: float | None = None) -> int:
        now = time.monotonic() if now_mono is None else float(now_mono)
        expired = [aid for aid, l in self._leases.items() if l._expires_mono > 0 and now >= l._expires_mono]
        for aid in expired:
            self._leases.pop(aid, None)
        return len(expired)

    def prune_expired(self, now_mono: float | None = None) -> int:
        with self._lock:
            return self._prune_locked(now_mono)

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
        workspaces: Any = None,
        allow_seat_borrow: bool = False,
        ttl_s: float = 0.0,
        now_mono: float | None = None,
        state: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        aid = str(agent_id or "default").strip()[:64]
        raw = str(scope_spec or "bg").strip()
        low = raw.lower()

        scope = "bg"
        half_side = ""
        mon = str(monitor or "").strip()
        win_q = ""
        ws_tuple: tuple[int, ...] = parse_workspaces(workspaces) if workspaces is not None else ()
        exp_box = [int(v) for v in box] if (isinstance(box, list) and len(box) == 4) else None
        lbl = label.strip() if label else ""

        if low in ("bg", "background", "hidden") and not ws_tuple:
            scope = "bg"
            lbl = lbl or "Background"
        elif low.startswith(("workspace:", "workspaces:", "ws:")) or (ws_tuple and low in ("bg", "workspace", "workspaces", "live", "")):
            if not ws_tuple:
                ws_tuple = parse_workspaces(raw)
            if not ws_tuple:
                raise ValueError(f"scope '{raw}' requires at least one workspace id")
            scope = "workspace" if len(ws_tuple) == 1 else "workspaces"
            lbl = lbl or (f"WS {ws_tuple[0]}" if len(ws_tuple) == 1 else "WS " + ",".join(str(w) for w in ws_tuple))
        elif low in ("unfocused", "unfocused_live"):
            scope = "unfocused"
            lbl = lbl or "Unfocused Live"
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
            raise ValueError(
                f"unknown scope '{raw}' (use bg, workspace:<N>, workspaces:<N,M>, unfocused, half, half:right, monitor:left|right, window:<name>, box, or full)"
            )

        clean_ttl = max(0.0, float(ttl_s or 0.0))
        now_m = time.monotonic() if now_mono is None else float(now_mono)
        expires_m = (now_m + clean_ttl) if clean_ttl > 0 else 0.0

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
            workspaces=ws_tuple,
            allow_seat_borrow=bool(allow_seat_borrow),
            ttl_s=clean_ttl,
            _expires_mono=expires_m,
        )
        with self._lock:
            self._prune_locked(now_m)
            if ws_tuple:
                want = set(ws_tuple)
                for other_id, other in self._leases.items():
                    if other_id == aid or not other.workspaces:
                        continue
                    overlap = want.intersection(other.workspaces)
                    if overlap:
                        raise LeaseConflictError(other_id, sorted(overlap))
            self._leases[aid] = lease
        rbox = resolve_scope_box(lease, state)
        return lease.to_dict(resolved_box=rbox)

    def get(self, agent_id: str, now_mono: float | None = None) -> ScopeLease | None:
        with self._lock:
            self._prune_locked(now_mono)
            return self._leases.get(str(agent_id or "default").strip())

    def renew(self, agent_id: str, ttl_s: float | None = None, now_mono: float | None = None) -> bool:
        now_m = time.monotonic() if now_mono is None else float(now_mono)
        with self._lock:
            self._prune_locked(now_m)
            lease = self._leases.get(str(agent_id or "default").strip())
            if lease is None:
                return False
            eff_ttl = lease.ttl_s if ttl_s is None else max(0.0, float(ttl_s))
            lease.ttl_s = eff_ttl
            lease.updated_at = time.time()
            lease._expires_mono = (now_m + eff_ttl) if eff_ttl > 0 else 0.0
            return True

    def owner_of_workspace(self, workspace_id: int, now_mono: float | None = None) -> str | None:
        ws = int(workspace_id)
        with self._lock:
            self._prune_locked(now_mono)
            for aid, l in self._leases.items():
                if ws in l.workspaces:
                    return aid
            return None

    def active_workspaces(self, now_mono: float | None = None) -> dict[int, str]:
        with self._lock:
            self._prune_locked(now_mono)
            out: dict[int, str] = {}
            for aid, l in self._leases.items():
                for ws in l.workspaces:
                    out[ws] = aid
            return out

    def clear(self, agent_id: str | None = None) -> int:
        with self._lock:
            if agent_id:
                return 1 if self._leases.pop(str(agent_id).strip(), None) is not None else 0
            n = len(self._leases)
            self._leases.clear()
            return n

    def list(self, state: dict[str, Any] | None = None, now_mono: float | None = None) -> list[dict[str, Any]]:
        with self._lock:
            self._prune_locked(now_mono)
            leases = list(self._leases.values())
        return [l.to_dict(resolved_box=resolve_scope_box(l, state)) for l in leases]

    def validate_point(
        self,
        agent_id: str,
        x: int | float,
        y: int | float,
        state: dict[str, Any] | None = None,
        *,
        workspace: int | None = None,
    ) -> tuple[bool, str, list[int] | None]:
        lease = self.get(agent_id)
        if lease is None:
            # No explicit scope registered -> default allow only when caller explicitly targets live
            return (True, "ok", None)
        if not lease.is_live:
            return (False, "scope.bg_only:agent_restricted_to_bg", None)
        if lease.scope in ("workspace", "workspaces"):
            if workspace is not None and int(workspace) not in lease.workspaces:
                return (
                    False,
                    f"scope.workspace_denied:workspace {int(workspace)} not in leased {list(lease.workspaces)}",
                    None,
                )
            box = resolve_scope_box(lease, state)
            if box is not None and not point_in_box(x, y, box):
                return (False, f"fence.out_of_bounds:({int(x)},{int(y)}) outside {box}", box)
            return (True, "ok", box)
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
    """Deterministic zero-seat-first lane router: bg -> mpris -> coloring_book -> cdp -> atspi -> oma_seat -> live_seat."""
    kind = str(params.get("kind") or "").strip().lower()
    if kind == "media" or params.get("media_cmd"):
        return "mpris"
    if kind == "coloring_book" or params.get("coloring_book"):
        return "coloring_book"
    if kind == "browser_cdp" or params.get("cdp"):
        return "cdp"
    if kind == "atspi" or params.get("atspi"):
        return "atspi"
    if kind == "oma_seat" or params.get("oma_seat"):
        return "oma_seat"
    if str(params.get("target") or "").startswith("bg:") or (lease is not None and not lease.is_live):
        return "bg"
    if lease is not None and lease.is_workspace_scoped:
        if not lease.allow_seat_borrow and not bool(params.get("allow_seat_borrow")):
            return "workspace_denied_seat"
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


_AUTH_OR_PICKER_RE = __import__("re").compile(
    r"polkit|policykit|pinentry|keyring|askpass|1password|bitwarden|keepass|"
    r"xdg-desktop-portal|file\s*picker|filechooser|open\s+files?|save\s+(as|file)|choose\s+files?|"
    r"select\s+(a\s+)?files?|wants\s+to\s+(save|open)|zenity|kdialog|"
    r"sign\s+in|log\s+in|oauth|authorize\s+application|two-?factor|2fa",
    __import__("re").I,
)

_CONTAINABLE_POPUP_RE = __import__("re").compile(
    r"xdg-desktop-portal|mode=picker|files?\s*picker|folder\s*picker|filechooser|"
    r"open\s+(a\s+)?(files?|folder|directory)|save\s+(as|file)|"
    r"choose\s+(a\s+)?(files?|folder|directory)|select\s+(a\s+)?(files?|folder|directory)|"
    r"wants\s+to\s+(save|open)|zenity|kdialog|print\s+preview",
    __import__("re").I,
)

_TERMINAL_CLASS_RE = __import__("re").compile(
    r"^(?:foot|alacritty|kitty|wezterm|ghostty|gnome-terminal|konsole|xterm|urxvt|st)$",
    __import__("re").I,
)


def discover_hyprland_signature() -> str:
    """Return HYPRLAND_INSTANCE_SIGNATURE from env or live $XDG_RUNTIME_DIR/hypr/*/.socket2.sock."""
    sig = str(os.environ.get("HYPRLAND_INSTANCE_SIGNATURE") or "").strip()
    if sig:
        return sig
    rt = os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}"
    hypr_dir = os.path.join(rt, "hypr")
    if not os.path.isdir(hypr_dir):
        return ""
    candidates: list[tuple[float, str]] = []
    try:
        for entry in os.listdir(hypr_dir):
            cand = os.path.join(hypr_dir, entry, ".socket2.sock")
            if os.path.exists(cand):
                try:
                    mtime = os.path.getmtime(cand)
                except OSError:
                    mtime = 0.0
                candidates.append((mtime, entry))
    except OSError:
        return ""
    if not candidates:
        return ""
    candidates.sort(key=lambda item: (item[0], item[1]), reverse=True)
    return candidates[0][1]


def _legacy_to_lua_dispatch(cmd: str) -> str | None:
    """Translate legacy Hyprland dispatchers used by containment to Hyprland 0.57+ Lua hl.dsp.* calls."""
    s = str(cmd or "").strip()
    if s.startswith("movetoworkspacesilent "):
        rest = s[len("movetoworkspacesilent "):].strip()
        if "," in rest:
            ws, target = rest.split(",", 1)
            ws = ws.strip().replace("\\", "\\\\").replace('"', '\\"')
            target = target.strip().replace("\\", "\\\\").replace('"', '\\"')
            return f'hl.dsp.window.move({{ workspace = "{ws}", follow = false, window = "{target}" }})'
    elif s.startswith("focuswindow "):
        target = s[len("focuswindow "):].strip().replace("\\", "\\\\").replace('"', '\\"')
        return f'hl.dsp.focus({{ window = "{target}" }})'
    return None


def build_silent_launch_cmd(workspace: int, command: str) -> list[str]:
    """Build a Hyprland command that opens an app silently on a leased workspace without stealing focus."""
    ws = int(workspace)
    if ws <= 0:
        raise ValueError(f"workspace must be positive, got {ws}")
    cmd = str(command or "").strip()
    if not cmd:
        raise ValueError("command is required")
    return ["hyprctl", "dispatch", "exec", f"[workspace {ws} silent] {cmd}"]


def build_silent_move_cmd(window_address: str, workspace: int) -> list[str]:
    """Build a Hyprland command that pins a leaked child window back onto a leased workspace silently."""
    ws = int(workspace)
    addr = str(window_address or "").strip()
    if ws <= 0 or not addr:
        raise ValueError("positive workspace and non-empty window address are required")
    return ["hyprctl", "dispatch", "movetoworkspacesilent", f"{ws},address:{addr}"]


def classify_spawned_window(
    win: dict[str, Any],
    *,
    leased_workspaces: set[int],
    leased_pids: set[int],
) -> str:
    """Classify a newly opened window for workspace hygiene: 'ignore' | 'pin_to_leased_workspace' | 'pause_for_user'."""
    if not isinstance(win, dict):
        return "ignore"
    pid = win.get("pid")
    cls = str(win.get("class") or win.get("app_id") or "")
    title = str(win.get("title") or "")
    ws = win.get("workspace")
    if isinstance(ws, dict):
        ws = ws.get("id")
    try:
        ws_id = int(ws) if ws is not None else None
    except (TypeError, ValueError):
        ws_id = None

    is_leased_pid = pid is not None and int(pid) in leased_pids
    is_dialog = bool(_AUTH_OR_PICKER_RE.search(f"{cls} {title}"))

    if is_dialog and (is_leased_pid or ws_id in leased_workspaces):
        return "pause_for_user"
    if not is_leased_pid:
        return "ignore"
    if ws_id is not None and ws_id in leased_workspaces:
        return "ignore"
    return "pin_to_leased_workspace"


class WindowYieldMonitor:
    """Per-window human-yield detector for zero-seat workspace Skydive runs.

    Yields ONLY when the user actively interacts with the exact target window (moves their physical cursor
    into the target window while its workspace is visible, or newly focuses the target window).
    Activity in any other workspace or sibling pane on the same workspace NEVER interrupts the agent.
    """

    def __init__(
        self,
        target_window_addr: str,
        target_workspace: int | None,
        state_fn: Callable[[], dict[str, Any] | None],
        *,
        initial_state: dict[str, Any] | None = None,
        move_threshold_px: int = 12,
    ) -> None:
        self.target_window_addr = str(target_window_addr or "").strip().lower()
        self.target_workspace = int(target_workspace) if target_workspace is not None else None
        self._state_fn = state_fn
        self._move_px = max(1, int(move_threshold_px))
        self._last_cursor: tuple[int, int] | None = None
        self._was_focused = False
        self._init_from_state(initial_state)

    @staticmethod
    def _extract_cursor(st: dict[str, Any] | None) -> tuple[int, int] | None:
        cur = (st or {}).get("cursor")
        if isinstance(cur, dict) and cur.get("x") is not None and cur.get("y") is not None:
            return (int(cur["x"]), int(cur["y"]))
        return None

    def _find_target(self, st: dict[str, Any] | None) -> dict[str, Any] | None:
        if not self.target_window_addr or not isinstance(st, dict):
            return None
        for w in st.get("windows") or []:
            if isinstance(w, dict) and str(w.get("address") or "").strip().lower() == self.target_window_addr:
                return w
        return None

    @staticmethod
    def _active_workspaces(st: dict[str, Any] | None) -> set[int]:
        out: set[int] = set()
        for m in (st or {}).get("monitors") or []:
            if isinstance(m, dict) and not m.get("disabled"):
                aw = m.get("activeWorkspace") if m.get("activeWorkspace") is not None else m.get("active_workspace")
                if isinstance(aw, dict):
                    aw = aw.get("id")
                if aw is not None:
                    try:
                        out.add(int(aw))
                    except (TypeError, ValueError):
                        pass
        return out

    @staticmethod
    def _window_box(w: dict[str, Any]) -> list[int] | None:
        at = w.get("at")
        sz = w.get("size")
        if isinstance(at, list) and len(at) == 2 and isinstance(sz, list) and len(sz) == 2:
            return [int(at[0]), int(at[1]), max(1, int(sz[0])), max(1, int(sz[1]))]
        if all(k in w for k in ("x", "y", "width", "height")):
            return [int(w["x"]), int(w["y"]), max(1, int(w["width"])), max(1, int(w["height"]))]
        return None

    def _init_from_state(self, st: dict[str, Any] | None) -> None:
        self._last_cursor = self._extract_cursor(st)
        tw = self._find_target(st)
        self._was_focused = bool(tw and tw.get("focused"))

    def should_yield(self) -> bool:
        if not self.target_window_addr:
            return False
        # Never false-yield while the Liftoff workspace overview is open over the screen.
        try:
            from oma_used_hud import is_liftoff_open
            if is_liftoff_open():
                return False
        except Exception:
            pass
        st = self._state_fn()
        if not isinstance(st, dict):
            return False
        tw = self._find_target(st)
        if tw is None:
            return False
        now_focused = bool(tw.get("focused"))
        # 1. User newly switched focus into the exact target window
        if now_focused and not self._was_focused:
            return True
        if not now_focused:
            self._was_focused = False

        # 2. User actively moved their physical pointer into the target window while its workspace is visible
        cur = self._extract_cursor(st)
        prev = self._last_cursor
        if cur is not None:
            self._last_cursor = cur
        if cur is None or prev is None:
            return False
        moved = abs(cur[0] - prev[0]) >= self._move_px or abs(cur[1] - prev[1]) >= self._move_px
        if not moved:
            return False
        tw_ws = tw.get("workspace")
        if isinstance(tw_ws, dict):
            tw_ws = tw_ws.get("id")
        eff_ws = int(tw_ws) if tw_ws is not None else self.target_workspace
        active_ws = self._active_workspaces(st)
        if eff_ws is not None and active_ws and eff_ws not in active_ws:
            return False
        box = self._window_box(tw)
        if box is not None and point_in_box(cur[0], cur[1], box):
            return True
        return False


class WorkspaceContainmentGuard:
    """Real-time Hyprland socket2 containment guard for workspace-scoped Skydive runs.

    Watches `openwindow>>`, `windowtitlev2>>`, and `activewindowv2>>` events while a workspace
    lease is active. If a browser download Save dialog, xdg-desktop-portal file picker, or child
    window of a leased process opens on a DIFFERENT workspace (e.g. the user's active workspace),
    this guard immediately moves it silently onto the leased workspace and restores the user's
    previously focused window.
    """

    def __init__(
        self,
        leased_workspaces: set[int] | tuple[int, ...] | list[int],
        *,
        target_workspace: int | None = None,
        leased_pids: set[int] | None = None,
        initial_state: dict[str, Any] | None = None,
        socket2_path: str | None = None,
        dispatch_fn: Callable[[list[str]], Any] | None = None,
        lookup_pid_fn: Callable[[str], int | None] | None = None,
    ) -> None:
        self.leased_workspaces: set[int] = {int(w) for w in leased_workspaces if int(w) > 0}
        self.target_workspace: int = int(target_workspace) if target_workspace is not None else (
            min(self.leased_workspaces) if self.leased_workspaces else 1
        )
        self.leased_pids: set[int] = {int(p) for p in (leased_pids or set()) if int(p) > 0}
        self.leased_classes: set[str] = set()
        self._socket2_path = socket2_path
        self._dispatch_fn = dispatch_fn
        self._lookup_pid_fn = lookup_pid_fn
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._known_addrs: set[str] = set()
        self._recent_windows: dict[str, dict[str, Any]] = {}
        self._contained_addrs: set[str] = set()
        self._contained_events: list[dict[str, Any]] = []
        self._last_human_active: str = ""
        self._init_from_state(initial_state)

    @staticmethod
    def _norm_addr(addr: str) -> str:
        s = str(addr or "").strip().lower()
        if not s:
            return ""
        return s if s.startswith("0x") else f"0x{s}"

    def _init_from_state(self, st: dict[str, Any] | None) -> None:
        if not isinstance(st, dict):
            return
        non_leased_classes: set[str] = set()
        for w in st.get("windows") or []:
            if not isinstance(w, dict):
                continue
            addr = self._norm_addr(str(w.get("address") or ""))
            if addr:
                self._known_addrs.add(addr)
            ws = w.get("workspace")
            if isinstance(ws, dict):
                ws = ws.get("id")
            try:
                ws_id = int(ws) if ws is not None else None
            except (TypeError, ValueError):
                ws_id = None
            cls = str(w.get("class") or w.get("app_id") or "").strip().lower()
            if ws_id in self.leased_workspaces:
                if w.get("pid"):
                    try:
                        self.leased_pids.add(int(w["pid"]))
                    except (TypeError, ValueError):
                        pass
                if cls and not _TERMINAL_CLASS_RE.match(cls):
                    self.leased_classes.add(cls)
            elif cls:
                non_leased_classes.add(cls)
            if w.get("focused") and addr and (ws_id not in self.leased_workspaces):
                self._last_human_active = addr
        self.leased_classes -= non_leased_classes
        aw = st.get("active_window")
        if isinstance(aw, dict) and aw.get("address"):
            aw_addr = self._norm_addr(str(aw["address"]))
            if aw_addr and not self._last_human_active:
                self._last_human_active = aw_addr

    @property
    def contained_windows(self) -> list[dict[str, Any]]:
        with self._lock:
            return [dict(e) for e in self._contained_events]

    def _hypr_env(self) -> dict[str, str]:
        env = dict(os.environ)
        if not env.get("HYPRLAND_INSTANCE_SIGNATURE"):
            sig = discover_hyprland_signature()
            if sig:
                env["HYPRLAND_INSTANCE_SIGNATURE"] = sig
        return env

    def _resolve_socket2_path(self) -> str:
        if self._socket2_path:
            return self._socket2_path
        rt = os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}"
        sig = discover_hyprland_signature()
        if not sig:
            return ""
        return os.path.join(rt, "hypr", sig, ".socket2.sock")

    def _default_lookup_pid(self, addr: str) -> int | None:
        try:
            out = subprocess.check_output(["hyprctl", "clients", "-j"], text=True, timeout=0.6, env=self._hypr_env())
            for cl in json.loads(out):
                if self._norm_addr(str(cl.get("address") or "")) == addr:
                    return int(cl.get("pid") or 0) or None
        except Exception:
            pass
        return None

    def _default_dispatch(self, batch_cmds: list[str]) -> None:
        if not batch_cmds:
            return
        env = self._hypr_env()
        lua_cmds = [_legacy_to_lua_dispatch(c) for c in batch_cmds]
        if all(lc is not None for lc in lua_cmds):
            try:
                if len(lua_cmds) == 1:
                    proc = subprocess.run(
                        ["hyprctl", "dispatch", str(lua_cmds[0])],
                        capture_output=True,
                        text=True,
                        timeout=0.8,
                        env=env,
                    )
                else:
                    batch = " ; ".join(f"dispatch {c}" for c in lua_cmds)
                    proc = subprocess.run(
                        ["hyprctl", "--batch", batch],
                        capture_output=True,
                        text=True,
                        timeout=0.8,
                        env=env,
                    )
                out = (proc.stdout or "") + (proc.stderr or "")
                if proc.returncode == 0 and "error:" not in out.lower() and "unknown request" not in out.lower():
                    return
            except Exception:
                pass
        try:
            if len(batch_cmds) == 1:
                subprocess.run(["hyprctl", "dispatch", *batch_cmds[0].split(" ", 1)], capture_output=True, timeout=0.8, env=env)
            else:
                batch = " ; ".join(f"dispatch {c}" for c in batch_cmds)
                subprocess.run(["hyprctl", "--batch", batch], capture_output=True, timeout=0.8, env=env)
        except Exception:
            pass

    def _contain_window(self, addr: str, ws_id: int | None, cls: str, title: str, reason: str) -> None:
        with self._lock:
            if addr in self._contained_addrs:
                return
            self._contained_addrs.add(addr)
            restore_addr = self._last_human_active if (self._last_human_active and self._last_human_active != addr) else ""
        cmds = [f"movetoworkspacesilent {self.target_workspace},address:{addr}"]
        if restore_addr:
            cmds.append(f"focuswindow address:{restore_addr}")
        disp = self._dispatch_fn or self._default_dispatch
        try:
            disp(cmds)
        except Exception:
            pass
        rec = {
            "address": addr,
            "class": cls,
            "title": title[:120],
            "from_workspace": ws_id,
            "to_workspace": self.target_workspace,
            "restored_focus": restore_addr,
            "reason": reason,
            "ts": round(time.time(), 3),
        }
        with self._lock:
            self._contained_events.append(rec)

    def handle_event_line(self, line: str) -> dict[str, Any] | None:
        """Process one Hyprland socket2 event line (public for deterministic unit testing)."""
        if ">>" not in line:
            return None
        ev, payload = line.split(">>", 1)
        now = time.monotonic()

        if ev == "activewindowv2":
            addr = self._norm_addr(payload.strip())
            if addr:
                with self._lock:
                    if addr not in self._recent_windows and addr not in self._contained_addrs:
                        self._last_human_active = addr
            return None

        if ev == "openwindow":
            parts = payload.split(",", 3)
            if len(parts) < 4:
                return None
            addr = self._norm_addr(parts[0])
            try:
                ws_id = int(parts[1].strip())
            except ValueError:
                ws_id = None
            cls = parts[2].strip()
            title = parts[3].strip()
            with self._lock:
                if not addr or addr in self._known_addrs:
                    return None
                if ws_id is not None and ws_id in self.leased_workspaces:
                    self._known_addrs.add(addr)
                    return None
                self._recent_windows[addr] = {"ws": ws_id, "class": cls, "title": title, "ts": now}
            reason = self._match_containment(addr, cls, title)
            if reason:
                self._contain_window(addr, ws_id, cls, title, reason)
                return self.contained_windows[-1]
            return None

        if ev == "windowtitlev2":
            parts = payload.split(",", 1)
            if len(parts) < 2:
                return None
            addr = self._norm_addr(parts[0])
            title = parts[1].strip()
            with self._lock:
                info = self._recent_windows.get(addr)
                if not info or addr in self._contained_addrs:
                    return None
                if now - info["ts"] > 4.0:
                    self._recent_windows.pop(addr, None)
                    return None
                info["title"] = title
                ws_id = info["ws"]
                cls = info["class"]
            reason = self._match_containment(addr, cls, title)
            if reason:
                self._contain_window(addr, ws_id, cls, title, reason)
                return self.contained_windows[-1]
            return None

        if ev == "closewindow":
            addr = self._norm_addr(payload.strip())
            with self._lock:
                self._recent_windows.pop(addr, None)
            return None

        return None

    def _match_containment(self, addr: str, cls: str, title: str) -> str:
        text = f"{cls} {title}"
        if _CONTAINABLE_POPUP_RE.search(text):
            return "portal_or_dialog_popup"
        if self.leased_pids:
            lookup = self._lookup_pid_fn or self._default_lookup_pid
            pid = lookup(addr)
            if pid is not None and pid in self.leased_pids:
                return f"leased_pid:{pid}"
        if cls and cls.strip().lower() in self.leased_classes:
            return f"leased_class:{cls.strip()}"
        return ""

    def start(self) -> bool:
        s2_path = self._resolve_socket2_path()
        if not s2_path or not os.path.exists(s2_path):
            return False
        self._stop.clear()
        # Real session only: have Hyprland open these processes' windows on the leased workspace in the first place. The
        # loop below then only sees what that missed (a portal, a process it did not know).
        place = None
        if self.leased_pids and self._dispatch_fn is None and self._socket2_path is None:
            try:
                import oma_use_place as place
            except ImportError:
                place = None
        placing = f"contain-{os.getpid()}-{id(self):x}"

        def _place() -> float:
            # Short and renewed, so a run that is killed leaves nothing behind.
            if place is not None:
                place.expect(placing, str(self.target_workspace), self.leased_pids, 8, once=False)
            return time.monotonic() + 4

        renew = _place()

        def _loop() -> None:
            nonlocal renew
            import socket as _sock
            s = None
            try:
                s = _sock.socket(_sock.AF_UNIX, _sock.SOCK_STREAM)
                s.connect(s2_path)
                s.settimeout(0.25)
                buf = ""
                while not self._stop.is_set():
                    if place is not None and time.monotonic() > renew:
                        renew = _place()
                    try:
                        chunk = s.recv(4096)
                        if not chunk:
                            break
                        buf += chunk.decode("utf-8", errors="replace")
                        while "\n" in buf:
                            line, buf = buf.split("\n", 1)
                            self.handle_event_line(line)
                    except _sock.timeout:
                        continue
            except Exception:
                pass
            finally:
                if place is not None:
                    place.forget(placing)
                if s is not None:
                    try:
                        s.close()
                    except Exception:
                        pass

        self._thread = threading.Thread(target=_loop, name="oma-ws-contain", daemon=True)
        self._thread.start()
        return True

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=0.8)
        self._thread = None
