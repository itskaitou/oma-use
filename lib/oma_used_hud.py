#!/usr/bin/env python3
"""Optional click-through zwlr_layer_shell HUD & on-screen annotation layer for oma-use.

Renders:
- Animated tap-ripples and "Here" Spotlight halos during opt-in `--live --hud` runs.
- Ephemeral, click-through on-screen annotations (`oma-use annotate`): crisp highlight
  boxes, directional pointers, and 1-line floating callout notes that auto-fade by TTL
  with zero focus theft and zero cursor hijack.

Strictly OFF by default for tap-ripples in background (`oma-use bg`) mode.
"""
from __future__ import annotations

import argparse
import ctypes
import functools
import importlib.machinery
import importlib.util
import json
import math
import os
import re
import subprocess
import sys
import threading
import time
import uuid

_COLOR_PRESETS: dict[str, tuple[float, float, float]] = {
    "cyan": (0.24, 0.78, 0.96),
    "blue": (0.35, 0.62, 0.98),
    "amber": (0.98, 0.76, 0.20),
    "yellow": (0.98, 0.82, 0.24),
    "red": (0.96, 0.34, 0.38),
    "green": (0.26, 0.86, 0.56),
    "violet": (0.72, 0.54, 0.98),
    "white": (0.95, 0.96, 0.98),
}

_CURSOR_PALETTE: tuple[str, ...] = ("cyan", "violet", "amber", "green", "blue", "red")
VALID_CURSOR_ACTIONS = frozenset({"move", "point", "click", "drag", "type", "hide"})


def pick_cursor_color(agent_id: str, color: str | None = None) -> str:
    """Return explicit color or deterministic palette preset for agent_id."""
    if color and str(color).strip():
        return str(color).strip()
    h = sum((i + 1) * ord(ch) for i, ch in enumerate(agent_id or "agent"))
    return _CURSOR_PALETTE[h % len(_CURSOR_PALETTE)]


def workspace_visible_on_monitor(
    item_workspace: int | None,
    monitor_active_workspace: int | None,
) -> bool:
    """Return True if an overlay tagged with item_workspace should render on a monitor showing monitor_active_workspace."""
    if item_workspace is None:
        return True
    if monitor_active_workspace is None:
        return False
    try:
        return int(item_workspace) == int(monitor_active_workspace)
    except (TypeError, ValueError):
        return False


def _liftoff_open_flag_path() -> str:
    state_home = os.environ.get("XDG_STATE_HOME") or os.path.expanduser("~/.local/state")
    return os.path.join(state_home, "omarchy", "liftoff-open")


def is_liftoff_open(max_stale_s: float = 300.0) -> bool:
    """Fast stat-only check for whether the Liftoff workspace overview is currently open."""
    path = _liftoff_open_flag_path()
    try:
        st = os.stat(path)
        if st.st_size == 0:
            return False
        if max_stale_s > 0 and (time.time() - st.st_mtime) > max_stale_s:
            return False
        return True
    except OSError:
        return False


def _coerce_workspace(raw: object) -> int | None:
    if raw is None or raw == "":
        return None
    try:
        ws = int(raw)
        return ws if ws > 0 else None
    except (TypeError, ValueError):
        return None


def project_to_monitor(gx: float, gy: float, mon_rect: tuple[int, int, int, int]) -> tuple[float, float, bool]:
    """Translate global desktop (gx, gy) into monitor-local (lx, ly) and whether it lies within the monitor."""
    mx, my, mw, mh = mon_rect
    lx = gx - mx
    ly = gy - my
    inside = (0 <= lx <= mw) and (0 <= ly <= mh)
    return (lx, ly, inside)


def parse_color_rgb(color: str | None) -> tuple[float, float, float]:
    """Parse preset color name or #RRGGBB hex string to normalized (r, g, b) floats."""
    raw = (color or "cyan").strip().lower()
    if raw in _COLOR_PRESETS:
        return _COLOR_PRESETS[raw]
    m = re.fullmatch(r"#?([0-9a-f]{6})", raw)
    if m:
        hx = m.group(1)
        return (
            int(hx[0:2], 16) / 255.0,
            int(hx[2:4], 16) / 255.0,
            int(hx[4:6], 16) / 255.0,
        )
    return _COLOR_PRESETS["cyan"]


def parse_box(raw: object) -> list[int] | None:
    """Parse box from [x,y,w,h] list/tuple or 'x,y,w,h' string."""
    if raw is None or raw == "":
        return None
    if isinstance(raw, (list, tuple)) and len(raw) == 4:
        x, y, w, h = (int(float(v)) for v in raw)
    elif isinstance(raw, str):
        parts = [p.strip() for p in re.split(r"[\s,x]+", raw.strip()) if p.strip()]
        if len(parts) != 4:
            raise ValueError(f"invalid box '{raw}' (expected x,y,w,h)")
        x, y, w, h = (int(float(p)) for p in parts)
    else:
        raise ValueError(f"invalid box '{raw}' (expected x,y,w,h)")
    if w <= 0 or h <= 0:
        raise ValueError("box width and height must be positive")
    return [x, y, w, h]


def parse_point(raw: object) -> list[int] | None:
    """Parse point from [x,y] list/tuple or 'x,y' string."""
    if raw is None or raw == "":
        return None
    if isinstance(raw, (list, tuple)) and len(raw) == 2:
        return [int(float(raw[0])), int(float(raw[1]))]
    if isinstance(raw, str):
        parts = [p.strip() for p in re.split(r"[\s,]+", raw.strip()) if p.strip()]
        if len(parts) != 2:
            raise ValueError(f"invalid point '{raw}' (expected x,y)")
        return [int(float(parts[0])), int(float(parts[1]))]
    raise ValueError(f"invalid point '{raw}' (expected x,y)")


class AnnotationStore:
    """Thread-safe TTL-pruned registry of active on-screen annotations."""

    def __init__(self, max_items: int = 24) -> None:
        self._lock = threading.Lock()
        self._max_items = max(1, int(max_items))
        self._items: dict[str, dict] = {}

    def _prune_locked(self, now_mono: float) -> None:
        expired = [k for k, v in self._items.items() if now_mono >= v["_expires_mono"]]
        for k in expired:
            self._items.pop(k, None)

    def show(
        self,
        text: str = "",
        box: object = None,
        point: object = None,
        color: str = "cyan",
        ttl: float = 5.0,
        ann_id: str = "",
        workspace: int | None = None,
    ) -> dict:
        clean_text = " ".join(str(text or "").split())[:NOTE_MAX]
        parsed_box = parse_box(box)
        parsed_point = parse_point(point)
        if not clean_text and parsed_box is None and parsed_point is None:
            raise ValueError("annotation requires at least --text, --box, or --point")
        clean_ttl = max(0.5, min(120.0, float(ttl if ttl is not None else 5.0)))
        clean_color = (color or "cyan").strip().lower()
        aid = (ann_id or "").strip() or f"ann-{uuid.uuid4().hex[:8]}"
        clean_ws = _coerce_workspace(workspace)
        now_mono = time.monotonic()
        now_wall = time.time()
        entry = {
            "id": aid,
            "text": clean_text,
            "box": parsed_box,
            "point": parsed_point,
            "color": clean_color,
            "ttl": round(clean_ttl, 3),
            "workspace": clean_ws,
            "created_at": round(now_wall, 3),
            "expires_at": round(now_wall + clean_ttl, 3),
            "_created_mono": now_mono,
            "_expires_mono": now_mono + clean_ttl,
        }
        with self._lock:
            self._prune_locked(now_mono)
            self._items[aid] = entry
            while len(self._items) > self._max_items:
                oldest = min(self._items.values(), key=lambda e: e["_created_mono"])
                self._items.pop(oldest["id"], None)
        return self._public(entry, now_mono)

    def clear(self, ann_id: str | None = None) -> int:
        with self._lock:
            self._prune_locked(time.monotonic())
            if ann_id:
                return 1 if self._items.pop(str(ann_id).strip(), None) is not None else 0
            count = len(self._items)
            self._items.clear()
            return count

    def list(self) -> list[dict]:
        now_mono = time.monotonic()
        with self._lock:
            self._prune_locked(now_mono)
            ordered = sorted(self._items.values(), key=lambda e: e["_created_mono"])
            return [self._public(e, now_mono) for e in ordered]

    @staticmethod
    def _public(entry: dict, now_mono: float) -> dict:
        out = {
            "id": entry["id"],
            "text": entry["text"],
            "box": entry["box"],
            "point": entry["point"],
            "color": entry["color"],
            "ttl": entry["ttl"],
            "created_at": entry["created_at"],
            "expires_at": entry["expires_at"],
            "remaining_s": round(max(0.0, entry["_expires_mono"] - now_mono), 3),
        }
        if entry.get("workspace") is not None:
            out["workspace"] = entry["workspace"]
        if entry.get("window"):
            out["window"] = entry["window"]
        if entry.get("wx") is not None:
            out["wx"] = entry["wx"]
        if entry.get("wy") is not None:
            out["wy"] = entry["wy"]
        if entry.get("seq") is not None:
            out["seq"] = entry["seq"]
        return out


class CursorStore:
    """Thread-safe TTL-pruned registry of N named multiplayer agent cursors."""

    def __init__(self, max_cursors: int = 32) -> None:
        self._lock = threading.Lock()
        self._max_cursors = max(1, int(max_cursors))
        self._cursors: dict[str, dict] = {}

    def _prune_locked(self, now_mono: float) -> None:
        expired = [k for k, v in self._cursors.items() if now_mono >= v["_expires_mono"]]
        for k in expired:
            self._cursors.pop(k, None)

    def update(
        self,
        agent_id: str,
        x: int | float,
        y: int | float,
        label: str | None = None,
        color: str | None = None,
        action: str = "move",
        ttl_ms: float = 8000.0,
        workspace: int | None = None,
        window: str | None = None,
        wx: int | float | None = None,
        wy: int | float | None = None,
        now_mono: float | None = None,
    ) -> dict:
        aid = str(agent_id or "").strip()[:64]
        if not aid:
            raise ValueError("agent_id is required")
        act = str(action or "move").strip().lower()
        if act not in VALID_CURSOR_ACTIONS:
            raise ValueError(f"invalid cursor action '{act}' (expected one of {sorted(VALID_CURSOR_ACTIONS)})")
        if act == "hide":
            self.hide(aid)
            return {"agent_id": aid, "hidden": True}
        ttl_s = max(0.3, min(120.0, float(ttl_ms) / 1000.0))
        now_m = time.monotonic() if now_mono is None else float(now_mono)
        now_w = time.time()
        clean_ws = _coerce_workspace(workspace)
        clean_win = str(window or "").strip().lower()
        if clean_win.startswith("0x"):
            clean_win = clean_win[2:]
        with self._lock:
            self._prune_locked(now_m)
            prev = self._cursors.get(aid)
            lbl = str(label).strip()[:40] if (label is not None and str(label).strip()) else (prev["label"] if prev else aid)
            col = pick_cursor_color(aid, color or (prev["color"] if prev else None))
            seq = (int(prev.get("seq", 0)) + 1) if prev else 1
            entry = {
                "agent_id": aid,
                "label": lbl,
                "color": col,
                "x": int(round(float(x))),
                "y": int(round(float(y))),
                "action": act,
                "ttl_ms": int(round(ttl_s * 1000.0)),
                "workspace": clean_ws,
                "window": clean_win,
                "wx": int(round(float(wx))) if wx is not None else None,
                "wy": int(round(float(wy))) if wy is not None else None,
                "seq": seq,
                "updated_at": round(now_w, 3),
                "_expires_mono": now_m + ttl_s,
            }
            self._cursors[aid] = entry
            if len(self._cursors) > self._max_cursors:
                oldest = min(self._cursors.items(), key=lambda kv: kv[1]["_expires_mono"])[0]
                self._cursors.pop(oldest, None)
            return self._public(entry, now_m)

    def hide(self, agent_id: str | None = None) -> int:
        with self._lock:
            if agent_id:
                return 1 if self._cursors.pop(str(agent_id).strip(), None) is not None else 0
            n = len(self._cursors)
            self._cursors.clear()
            return n

    def list(self, now_mono: float | None = None) -> list[dict]:
        now_m = time.monotonic() if now_mono is None else float(now_mono)
        with self._lock:
            self._prune_locked(now_m)
            items = sorted(self._cursors.values(), key=lambda c: c["agent_id"])
            return [self._public(c, now_m) for c in items]

    @staticmethod
    def _public(entry: dict, now_mono: float) -> dict:
        out = {
            "agent_id": entry["agent_id"],
            "label": entry["label"],
            "color": entry["color"],
            "x": entry["x"],
            "y": entry["y"],
            "action": entry["action"],
            "ttl_ms": entry["ttl_ms"],
            "updated_at": entry["updated_at"],
            "remaining_ms": int(round(max(0.0, entry["_expires_mono"] - now_mono) * 1000.0)),
        }
        if entry.get("workspace") is not None:
            out["workspace"] = entry["workspace"]
        if entry.get("window"):
            out["window"] = entry["window"]
        if entry.get("wx") is not None:
            out["wx"] = entry["wx"]
        if entry.get("wy") is not None:
            out["wy"] = entry["wy"]
        if entry.get("seq") is not None:
            out["seq"] = entry["seq"]
        return out


class FenceOverlayStore:
    """Thread-safe registry of active spatial-scope perimeter fences rendered on the HUD."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._fences: dict[str, dict] = {}

    def set(self, fence_id: str, box: list[int], label: str = "", color: str = "cyan", workspace: int | None = None) -> dict:
        fid = str(fence_id or "default").strip()[:64]
        parsed = parse_box(box)
        if not parsed:
            raise ValueError("fence box [x,y,w,h] is required")
        entry: dict = {"id": fid, "box": parsed, "label": str(label or fid)[:48], "color": str(color or "cyan")}
        clean_ws = _coerce_workspace(workspace)
        if clean_ws is not None:
            entry["workspace"] = clean_ws
        with self._lock:
            self._fences[fid] = entry
        return dict(entry)

    def clear(self, fence_id: str | None = None) -> int:
        with self._lock:
            if fence_id:
                return 1 if self._fences.pop(str(fence_id).strip(), None) is not None else 0
            n = len(self._fences)
            self._fences.clear()
            return n

    def list(self) -> list[dict]:
        with self._lock:
            return [dict(v) for v in self._fences.values()]


def layer_shell_available() -> bool:
    """Return True when GTK4 and libgtk4-layer-shell are importable/loadable."""
    try:
        ctypes.CDLL("libgtk4-layer-shell.so")
        import gi

        gi.require_version("Gtk", "4.0")
        from gi.repository import Gtk  # noqa: F401

        return True
    except Exception:
        return False


class HudController:
    """Spawns and feeds the optional click-through layer-shell HUD & annotation subprocess."""

    def __init__(self, enabled: bool = False, env: dict[str, str] | None = None) -> None:
        self.enabled = bool(enabled)
        self._env = dict(env or {})
        self._lock = threading.Lock()
        self._proc: subprocess.Popen | None = None

    def _ensure_proc(self, force_enable: bool = False) -> subprocess.Popen | None:
        if not self.enabled and not force_enable:
            return None
        if self._proc is not None and self._proc.poll() is None:
            return self._proc
        if not layer_shell_available():
            if not force_enable:
                self.enabled = False
            return None
        run_env = dict(os.environ, **self._env)
        run_env["LD_PRELOAD"] = (
            "libgtk4-layer-shell.so:" + run_env["LD_PRELOAD"]
            if run_env.get("LD_PRELOAD")
            else "libgtk4-layer-shell.so"
        )
        try:
            self._proc = subprocess.Popen(
                [sys.executable, os.path.abspath(__file__)],
                stdin=subprocess.PIPE,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                env=run_env,
                text=True,
                bufsize=1,
            )
            return self._proc
        except Exception:
            if not force_enable:
                self.enabled = False
            return None

    def show_ripple(self, x: int, y: int, label: str = "") -> bool:
        return self._send({"kind": "ripple", "x": int(x), "y": int(y), "label": label})

    def show_spotlight(self, x: int, y: int, w: int = 120, h: int = 44, label: str = "Here") -> bool:
        return self._send({"kind": "spotlight", "x": int(x), "y": int(y), "w": int(w), "h": int(h), "label": label})

    def show_annotation(
        self,
        ann: dict,
        force_enable: bool = True,
    ) -> bool:
        payload = {
            "kind": "annotate",
            "id": str(ann.get("id") or ""),
            "text": str(ann.get("text") or ""),
            "box": ann.get("box"),
            "point": ann.get("point"),
            "color": str(ann.get("color") or "cyan"),
            "ttl": float(ann.get("ttl") or 5.0),
            "workspace": _coerce_workspace(ann.get("workspace")),
        }
        return self._send(payload, force_enable=force_enable)

    def clear_annotation(self, ann_id: str | None = None) -> bool:
        if self._proc is None or self._proc.poll() is not None:
            return False
        if ann_id:
            return self._send({"kind": "annotate_clear", "id": str(ann_id)}, force_enable=True)
        return self._send({"kind": "annotate_clear"}, force_enable=True)

    def update_cursor(self, cursor: dict, force_enable: bool = True) -> bool:
        payload = {
            "kind": "cursor",
            "agent_id": str(cursor.get("agent_id") or ""),
            "label": str(cursor.get("label") or cursor.get("agent_id") or ""),
            "color": str(cursor.get("color") or "cyan"),
            "x": int(cursor.get("x", 0)),
            "y": int(cursor.get("y", 0)),
            "action": str(cursor.get("action") or "move"),
            "ttl_ms": int(cursor.get("ttl_ms") or 8000),
            "workspace": _coerce_workspace(cursor.get("workspace")),
        }
        return self._send(payload, force_enable=force_enable)

    def hide_cursor(self, agent_id: str | None = None) -> bool:
        if self._proc is None or self._proc.poll() is not None:
            return False
        payload: dict = {"kind": "cursor_hide"}
        if agent_id:
            payload["agent_id"] = str(agent_id)
        return self._send(payload, force_enable=True)

    def show_fence(
        self,
        fence_id: str,
        box: list[int],
        label: str = "",
        color: str = "cyan",
        workspace: int | None = None,
    ) -> bool:
        return self._send(
            {
                "kind": "fence",
                "id": str(fence_id),
                "box": list(box),
                "label": str(label),
                "color": str(color),
                "workspace": _coerce_workspace(workspace),
            },
            force_enable=True,
        )

    def set_active_workspaces(self, ws_by_monitor: dict[str, int]) -> bool:
        if self._proc is None or self._proc.poll() is not None:
            return False
        clean = {str(k): int(v) for k, v in (ws_by_monitor or {}).items() if _coerce_workspace(v) is not None}
        return self._send({"kind": "active_workspaces", "monitors": clean}, force_enable=True)

    def clear_fence(self, fence_id: str | None = None) -> bool:
        if self._proc is None or self._proc.poll() is not None:
            return False
        payload: dict = {"kind": "fence_clear"}
        if fence_id:
            payload["id"] = str(fence_id)
        return self._send(payload, force_enable=True)

    def clear(self) -> bool:
        if self._proc is None or self._proc.poll() is not None:
            return False
        return self._send({"kind": "clear"}, force_enable=True)

    def _send(self, payload: dict, force_enable: bool = False) -> bool:
        if not self.enabled and not force_enable:
            return False
        with self._lock:
            proc = self._ensure_proc(force_enable=force_enable)
            if proc is None or proc.stdin is None:
                return False
            try:
                proc.stdin.write(json.dumps(payload) + "\n")
                proc.stdin.flush()
                return True
            except Exception:
                self._close_locked()
                return False

    def close(self) -> None:
        with self._lock:
            self._close_locked()

    def _close_locked(self) -> None:
        """Tear down the HUD subprocess; caller must already hold self._lock."""
        if self._proc is not None:
            try:
                self._proc.terminate()
                self._proc.wait(timeout=0.5)
            except Exception:
                try:
                    self._proc.kill()
                except Exception:
                    pass
            self._proc = None


NOTE_MAX = 1000       # characters of a note on screen
NOTE_WIDTH = 900.0    # a longer note goes on over more lines
NOTE_LINE_H = 20.0


def note_layout(text: str, width_of, canvas_w: float) -> tuple[list[str], float, float]:
    """A note's lines and the size of its box; width_of(text) measures one line. A word too long for a line is cut up."""
    around = 42.0  # 14 on each side and the dot
    room = max(80.0, min(NOTE_WIDTH, canvas_w - 40.0) - around)
    lines, line = [], ""
    for word in text.split():
        if line and width_of(f"{line} {word}") <= room:
            line = f"{line} {word}"
            continue
        if line:
            lines.append(line)
        while width_of(word) > room:
            cut = next((n for n in range(len(word) - 1, 1, -1) if width_of(word[:n]) <= room), 1)
            lines.append(word[:cut])
            word = word[cut:]
        line = word
    lines.append(line)
    return lines, max(80.0, max(width_of(t) for t in lines) + around), 32.0 + (len(lines) - 1) * NOTE_LINE_H


def _text_layout(ctx, text: str, size: float):
    """One line of bold text. Pango finds another font for a sign ours lacks (✓ ▶ ↻); cairo's show_text draws a box."""
    import gi
    gi.require_version("Pango", "1.0")
    from gi.repository import Pango

    layout = Pango.Layout.new(ctx)
    font = Pango.FontDescription.from_string("sans-serif bold")
    font.set_absolute_size(size * Pango.SCALE)
    layout.set_font_description(font)
    layout.set_single_paragraph_mode(True)
    layout.set_text(text, -1)
    return layout


@functools.lru_cache(maxsize=4096)  # a long note is measured again on every frame
def text_width(text: str, size: float) -> float:
    import gi
    gi.require_version("Pango", "1.0")
    gi.require_version("PangoCairo", "1.0")
    from gi.repository import Pango, PangoCairo

    ctx = PangoCairo.FontMap.get_default().create_context()
    return _text_layout(ctx, text, size).get_size()[0] / Pango.SCALE


def draw_text(cr, text: str, x: float, y: float, size: float) -> None:
    """Draw one line in the current colour, its baseline starting at x, y."""
    import gi
    gi.require_version("PangoCairo", "1.0")
    from gi.repository import PangoCairo

    layout = _text_layout(PangoCairo.create_context(cr), text, size)
    cr.move_to(x, y)
    PangoCairo.show_layout_line(cr, layout.get_line_readonly(0))
    cr.new_path()


def _rounded_rect(cr, x: float, y: float, w: float, h: float, r: float) -> None:
    r = min(r, w * 0.5, h * 0.5)
    cr.new_sub_path()
    cr.arc(x + w - r, y + r, r, -math.pi * 0.5, 0)
    cr.arc(x + w - r, y + h - r, r, 0, math.pi * 0.5)
    cr.arc(x + r, y + h - r, r, math.pi * 0.5, math.pi)
    cr.arc(x + r, y + r, r, math.pi, math.pi * 1.5)
    cr.close_path()


def _draw_arrow(cr, x1: float, y1: float, x2: float, y2: float, rgb: tuple[float, float, float], alpha: float) -> None:
    dx = x2 - x1
    dy = y2 - y1
    dist = math.hypot(dx, dy)
    if dist < 4.0:
        return
    ux, uy = dx / dist, dy / dist
    cr.set_source_rgba(rgb[0], rgb[1], rgb[2], 0.92 * alpha)
    cr.set_line_width(2.4)
    cr.move_to(x1, y1)
    cr.line_to(x2 - ux * 6.0, y2 - uy * 6.0)
    cr.stroke()

    head_len = 11.0
    head_w = 5.5
    px, py = -uy, ux
    tip_x, tip_y = x2, y2
    left_x = x2 - ux * head_len + px * head_w
    left_y = y2 - uy * head_len + py * head_w
    right_x = x2 - ux * head_len - px * head_w
    right_y = y2 - uy * head_len - py * head_w
    cr.move_to(tip_x, tip_y)
    cr.line_to(left_x, left_y)
    cr.line_to(right_x, right_y)
    cr.close_path()
    cr.fill()


def _query_hypr_monitor_info() -> tuple[dict[str, tuple[int, int, int, int]], dict[str, int]]:
    """Map Hyprland connector name -> (global rect, active workspace id)."""
    rects: dict[str, tuple[int, int, int, int]] = {}
    active_ws: dict[str, int] = {}
    try:
        r = subprocess.run(["hyprctl", "monitors", "-j"], capture_output=True, text=True, timeout=1.0)
        if r.returncode == 0 and r.stdout.strip():
            for m in json.loads(r.stdout):
                if isinstance(m, dict) and not m.get("disabled") and m.get("name"):
                    name = str(m["name"])
                    rects[name] = (int(m.get("x", 0)), int(m.get("y", 0)), int(m.get("width", 1920)), int(m.get("height", 1080)))
                    aw = m.get("activeWorkspace")
                    if isinstance(aw, dict):
                        aw = aw.get("id")
                    ws_id = _coerce_workspace(aw)
                    if ws_id is not None:
                        active_ws[name] = ws_id
    except Exception:
        pass
    return rects, active_ws


def _query_hypr_monitor_rects() -> dict[str, tuple[int, int, int, int]]:
    """Map Hyprland connector name (e.g. 'HDMI-A-1') -> global (x, y, w, h) rect."""
    rects, _ = _query_hypr_monitor_info()
    return rects


def _resolve_cursor_pack_dir() -> str:
    """Resolve optional local PNG cursor sprite pack directory from env, config.toml, or ~/.config/oma-use/cursors/active."""
    cfg_root = os.path.join(os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config"), "oma-use")
    cursors_root = os.path.join(cfg_root, "cursors")
    spec = (os.environ.get("OMA_USE_CURSOR_PACK") or "").strip()
    if not spec:
        cfg_file = os.path.join(cfg_root, "config.toml")
        if os.path.isfile(cfg_file):
            try:
                with open(cfg_file, encoding="utf-8", errors="replace") as fh:
                    for raw in fh:
                        line = raw.split("#", 1)[0].strip()
                        m = re.match(r'^cursor_pack\s*=\s*["\']([^"\']*)["\']$', line)
                        if m:
                            spec = m.group(1).strip()
                            break
            except OSError:
                pass
    if spec.lower() in ("vector", "default", "none", "off"):
        return ""
    if spec:
        cand = os.path.expanduser(spec) if (os.path.isabs(spec) or spec.startswith("~")) else os.path.join(cursors_root, spec)
        if os.path.isdir(cand) and os.path.isfile(os.path.join(cand, "pack.json")):
            return cand
        return ""
    active_dir = os.path.join(cursors_root, "active")
    if os.path.isdir(active_dir) and os.path.isfile(os.path.join(active_dir, "pack.json")):
        return os.path.realpath(active_dir)
    return ""


class _CursorSpritePack:
    """Optional local PNG sprite pack loader for Skydive HUD cursors (pure pycairo, zero external deps)."""

    def __init__(self) -> None:
        self._dir: str = ""
        self._mtime: float = 0.0
        self._last_check: float = 0.0
        self._meta: dict = {}
        self._surfaces: dict[str, object] = {}

    def _maybe_reload(self, now: float) -> None:
        if now - self._last_check < 2.0:
            return
        self._last_check = now
        pack_dir = _resolve_cursor_pack_dir()
        if not pack_dir:
            if self._dir:
                self._dir = ""
                self._mtime = 0.0
                self._meta = {}
                self._surfaces.clear()
            return
        manifest = os.path.join(pack_dir, "pack.json")
        try:
            mt = os.path.getmtime(manifest)
        except OSError:
            return
        if pack_dir == self._dir and mt == self._mtime:
            return
        try:
            with open(manifest, encoding="utf-8") as fh:
                meta = json.load(fh)
            if not isinstance(meta, dict):
                return
        except Exception:
            return
        self._dir = pack_dir
        self._mtime = mt
        self._meta = meta
        self._surfaces.clear()

    def _load_surface(self, rel_name: str):
        if not rel_name or not self._dir:
            return None
        if rel_name in self._surfaces:
            return self._surfaces[rel_name]
        safe = os.path.realpath(os.path.join(self._dir, rel_name))
        if not safe.startswith(os.path.realpath(self._dir) + os.sep) or not os.path.isfile(safe):
            self._surfaces[rel_name] = None
            return None
        try:
            import cairo
            surf = cairo.ImageSurface.create_from_png(safe)
            self._surfaces[rel_name] = surf
            return surf
        except Exception:
            self._surfaces[rel_name] = None
            return None

    def get(self, color: str, action: str, agent_id: str, now: float):
        """Return (cairo.ImageSurface, hotspot_x, hotspot_y, scale) or None to use vector fallback."""
        self._maybe_reload(now)
        if not self._meta:
            return None
        col = str(color or "cyan").strip().lower()
        act = str(action or "move").strip().lower()
        colors = self._meta.get("colors") if isinstance(self._meta.get("colors"), dict) else {}
        entry = colors.get(col)
        fname = ""
        if isinstance(entry, str):
            fname = entry
        elif isinstance(entry, dict):
            fname = str(entry.get(act) or entry.get("idle") or "")
        if not fname:
            slots = self._meta.get("slots") if isinstance(self._meta.get("slots"), list) else []
            if slots:
                idx = sum((i + 1) * ord(ch) for i, ch in enumerate(agent_id or "agent")) % len(slots)
                fname = str(slots[idx] or "")
        if not fname:
            fname = str(self._meta.get("default") or "")
        surf = self._load_surface(fname)
        if surf is None:
            return None
        hs = self._meta.get("hotspot")
        hx = float(hs[0]) if isinstance(hs, (list, tuple)) and len(hs) >= 2 else 0.0
        hy = float(hs[1]) if isinstance(hs, (list, tuple)) and len(hs) >= 2 else 0.0
        scale = float(self._meta.get("scale") or 1.0)
        return (surf, hx, hy, max(0.2, min(4.0, scale)))


_SPRITE_PACK = _CursorSpritePack()


def _draw_cursor(
    cr,
    x: float,
    y: float,
    label: str,
    rgb: tuple[float, float, float],
    action: str,
    alpha: float,
    now: float,
    *,
    color_name: str = "cyan",
    agent_id: str = "",
) -> None:
    """Render a local PNG sprite cursor (if configured) or crisp vector cursor + colored name pill."""
    # Point action: pulsing halo around cursor tip
    if action == "point":
        pulse = 0.5 + 0.5 * math.sin(now * 8.0)
        cr.new_sub_path()
        cr.set_source_rgba(rgb[0], rgb[1], rgb[2], (0.20 + 0.25 * pulse) * alpha)
        cr.arc(x, y, 16.0 + 6.0 * pulse, 0, 2 * math.pi)
        cr.fill()
        cr.new_sub_path()
        cr.set_source_rgba(rgb[0], rgb[1], rgb[2], 0.90 * alpha)
        cr.set_line_width(2.0)
        cr.arc(x, y, 14.0 + 5.0 * pulse, 0, 2 * math.pi)
        cr.stroke()

    sprite = _SPRITE_PACK.get(color_name, action, agent_id or label, now)
    pill_dx, pill_dy = 15.0, 18.0
    if sprite is not None:
        surf, hx, hy, scale = sprite
        eff_scale = scale * (0.90 if action == "click" else 1.0)
        sw = surf.get_width() * eff_scale
        sh = surf.get_height() * eff_scale
        cr.save()
        cr.translate(x - hx * eff_scale, y - hy * eff_scale)
        cr.scale(eff_scale, eff_scale)
        cr.set_source_surface(surf, 0, 0)
        cr.paint_with_alpha(alpha)
        cr.restore()
        pill_dx = max(16.0, sw - hx * eff_scale + 4.0)
        pill_dy = max(14.0, sh - hy * eff_scale - 14.0)
    else:
        # Drop shadow
        cr.save()
        cr.translate(x + 1.5, y + 2.0)
        cr.move_to(0, 0)
        cr.line_to(0, 20)
        cr.line_to(5.5, 15.2)
        cr.line_to(9.5, 23)
        cr.line_to(12.2, 21.7)
        cr.line_to(8.3, 14.0)
        cr.line_to(14.5, 14.0)
        cr.close_path()
        cr.set_source_rgba(0.0, 0.0, 0.0, 0.35 * alpha)
        cr.fill()
        cr.restore()

        # Main arrow
        cr.save()
        cr.translate(x, y)
        cr.move_to(0, 0)
        cr.line_to(0, 20)
        cr.line_to(5.5, 15.2)
        cr.line_to(9.5, 23)
        cr.line_to(12.2, 21.7)
        cr.line_to(8.3, 14.0)
        cr.line_to(14.5, 14.0)
        cr.close_path()
        cr.set_source_rgba(rgb[0], rgb[1], rgb[2], 0.96 * alpha)
        cr.fill_preserve()
        cr.set_source_rgba(1.0, 1.0, 1.0, 0.96 * alpha)
        cr.set_line_width(1.6)
        cr.stroke()
        cr.restore()

    # Name pill tag
    tag = f"{label} · typing" if action == "type" else (f"{label} · drag" if action == "drag" else label)
    if tag:
        px = x + pill_dx
        py = y + pill_dy
        pw = max(32.0, text_width(tag, 11.5) + 14.0)
        ph = 20.0
        _rounded_rect(cr, px, py, pw, ph, 6.0)
        cr.set_source_rgba(rgb[0], rgb[1], rgb[2], 0.94 * alpha)
        cr.fill_preserve()
        cr.set_source_rgba(0.05, 0.07, 0.10, 0.45 * alpha)
        cr.set_line_width(1.0)
        cr.stroke()
        # High-contrast label text
        luma = 0.299 * rgb[0] + 0.587 * rgb[1] + 0.114 * rgb[2]
        if luma > 0.62:
            cr.set_source_rgba(0.05, 0.07, 0.10, 0.98 * alpha)
        else:
            cr.set_source_rgba(0.98, 0.99, 1.0, 0.98 * alpha)
        draw_text(cr, tag, px + 7.0, py + 14.0, 11.5)


def _run_hud_process() -> int:
    import cairo
    import fcntl
    import gi

    # Enforce single-instance HUD process so multiple overlay surfaces never stack
    _lock_dir = os.path.join(os.environ.get("XDG_STATE_HOME") or os.path.expanduser("~/.local/state"), "oma-use")
    os.makedirs(_lock_dir, exist_ok=True)
    _lock_fh = open(os.path.join(_lock_dir, "hud.lock"), "a+", encoding="utf-8")
    try:
        fcntl.flock(_lock_fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        _lock_fh.close()
        return 0

    gi.require_version("Gtk", "4.0")
    gi.require_version("Gdk", "4.0")
    from gi.repository import Gdk, Gio, GLib, Gtk

    use_gi_ls = False
    LayerShell = None
    ls = None
    try:
        gi.require_version("Gtk4LayerShell", "1.0")
        from gi.repository import Gtk4LayerShell as LayerShell  # type: ignore
        use_gi_ls = True
    except Exception:
        ls = ctypes.CDLL("libgtk4-layer-shell.so")
        ls.gtk_layer_init_for_window.argtypes = [ctypes.c_void_p]
        ls.gtk_layer_set_layer.argtypes = [ctypes.c_void_p, ctypes.c_int]
        ls.gtk_layer_set_keyboard_mode.argtypes = [ctypes.c_void_p, ctypes.c_int]
        ls.gtk_layer_set_anchor.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_bool]
        ls.gtk_layer_set_exclusive_zone.argtypes = [ctypes.c_void_p, ctypes.c_int]
        ls.gtk_layer_set_namespace.argtypes = [ctypes.c_void_p, ctypes.c_char_p]
        ls.gtk_layer_set_monitor.argtypes = [ctypes.c_void_p, ctypes.c_void_p]

    LAYER_OVERLAY = 3
    KEYBOARD_MODE_NONE = 0

    def _gptr(obj: Any) -> int:
        cap = obj.__gpointer__
        if isinstance(cap, int):
            return cap
        ctypes.pythonapi.PyCapsule_GetPointer.restype = ctypes.c_void_p
        ctypes.pythonapi.PyCapsule_GetPointer.argtypes = [ctypes.py_object, ctypes.c_char_p]
        return int(ctypes.pythonapi.PyCapsule_GetPointer(cap, None))

    effects: list[dict] = []
    annotations: dict[str, dict] = {}
    cursors: dict[str, dict] = {}
    fences: dict[str, dict] = {}
    effects_lock = threading.Lock()
    last_tick_t = [time.monotonic()]

    app = Gtk.Application(
        application_id="dev.oma_use.hud",
        flags=Gio.ApplicationFlags.NON_UNIQUE,
    )

    def on_activate(gtk_app):
        disp = Gdk.Display.get_default()
        css = Gtk.CssProvider()
        css.load_from_data(b"window, window.background { background: transparent; }")
        if disp is not None:
            Gtk.StyleContext.add_provider_for_display(disp, css, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)

        hypr_rects, monitor_active_ws = _query_hypr_monitor_info()
        gdk_mons: list[tuple[Any, str, tuple[int, int, int, int]]] = []
        if disp is not None:
            mlist = disp.get_monitors()
            for i in range(mlist.get_n_items()):
                gm = mlist.get_item(i)
                conn = ""
                try:
                    conn = str(gm.get_connector() or "")
                except Exception:
                    pass
                if conn and conn in hypr_rects:
                    rect = hypr_rects[conn]
                else:
                    geo = gm.get_geometry()
                    rect = (int(geo.x), int(geo.y), int(geo.width), int(geo.height))
                gdk_mons.append((gm, conn or f"mon-{i}", rect))
        if not gdk_mons:
            gdk_mons.append((None, "default", (0, 0, 3440, 1440)))

        areas: list[Gtk.DrawingArea] = []

        def make_surface(gdk_mon: Any, mon_name: str, mon_rect: tuple[int, int, int, int]) -> None:
            mx, my, mw, mh = mon_rect
            win = Gtk.ApplicationWindow(application=gtk_app)
            win.set_decorated(False)
            win.set_can_focus(False)
            win.set_can_target(False)

            if use_gi_ls and LayerShell is not None:
                LayerShell.init_for_window(win)
                if gdk_mon is not None:
                    try:
                        LayerShell.set_monitor(win, gdk_mon)
                    except Exception:
                        pass
                LayerShell.set_namespace(win, "oma-use-hud")
                LayerShell.set_layer(win, LayerShell.Layer.OVERLAY)
                LayerShell.set_keyboard_mode(win, LayerShell.KeyboardMode.NONE)
                LayerShell.set_exclusive_zone(win, -1)
                for edge in (LayerShell.Edge.LEFT, LayerShell.Edge.RIGHT, LayerShell.Edge.TOP, LayerShell.Edge.BOTTOM):
                    LayerShell.set_anchor(win, edge, True)
            else:
                assert ls is not None
                win_ptr = _gptr(win)
                ls.gtk_layer_init_for_window(win_ptr)
                if gdk_mon is not None:
                    try:
                        ls.gtk_layer_set_monitor(win_ptr, _gptr(gdk_mon))
                    except Exception:
                        pass
                ls.gtk_layer_set_namespace(win_ptr, b"oma-use-hud")
                ls.gtk_layer_set_layer(win_ptr, LAYER_OVERLAY)
                ls.gtk_layer_set_keyboard_mode(win_ptr, KEYBOARD_MODE_NONE)
                ls.gtk_layer_set_exclusive_zone(win_ptr, -1)
                for edge in (0, 1, 2, 3):
                    ls.gtk_layer_set_anchor(win_ptr, edge, True)

            area = Gtk.DrawingArea()
            area.set_can_target(False)
            win.set_child(area)

            def draw_cb(_area, cr, canvas_w, canvas_h):
                now = time.monotonic()
                with effects_lock:
                    alive = [e for e in effects if now - e["t0"] < e["dur"]]
                    effects[:] = alive
                    for k in [k for k, a in annotations.items() if now >= a["expires"]]:
                        annotations.pop(k, None)
                    for k in [k for k, c in cursors.items() if now >= c["expires"]]:
                        cursors.pop(k, None)
                    mon_ws = monitor_active_ws.get(mon_name)
                    overview_open = is_liftoff_open()
                    active_anns = [
                        a for a in sorted(annotations.values(), key=lambda a: a["t0"])
                        if workspace_visible_on_monitor(a.get("workspace"), mon_ws)
                    ]
                    active_cursors = [] if overview_open else [
                        c for c in cursors.values()
                        if workspace_visible_on_monitor(c.get("workspace"), mon_ws)
                    ]
                    active_fences = [] if overview_open else [
                        fn for fn in fences.values()
                        if workspace_visible_on_monitor(fn.get("workspace"), mon_ws)
                    ]
                    alive = [] if overview_open else [
                        e for e in alive
                        if workspace_visible_on_monitor(e.get("workspace"), mon_ws)
                    ]

                # 0. Subtle 1px spatial fence perimeter borders
                for fn in active_fences:
                    bx, by, bw, bh = fn["box"]
                    lx, ly = bx - mx, by - my
                    if lx + bw < 0 or ly + bh < 0 or lx > canvas_w or ly > canvas_h:
                        continue
                    rgb = parse_color_rgb(fn.get("color"))
                    _rounded_rect(cr, lx + 1, ly + 1, max(4, bw - 2), max(4, bh - 2), 6.0)
                    cr.set_source_rgba(rgb[0], rgb[1], rgb[2], 0.04)
                    cr.fill_preserve()
                    cr.set_source_rgba(rgb[0], rgb[1], rgb[2], 0.55)
                    cr.set_line_width(1.25)
                    cr.stroke()
                    lbl = fn.get("label") or ""
                    if lbl:
                        _rounded_rect(cr, lx + 8, ly + 8, text_width(lbl, 11) + 12, 18, 4.0)
                        cr.set_source_rgba(0.06, 0.08, 0.12, 0.78)
                        cr.fill()
                        cr.set_source_rgba(rgb[0], rgb[1], rgb[2], 0.95)
                        draw_text(cr, lbl, lx + 14, ly + 21, 11)

                # 1. Transient tap-ripples & spotlights
                for ef in alive:
                    prog = min(1.0, max(0.0, (now - ef["t0"]) / ef["dur"]))
                    alpha = 1.0 - prog
                    rgb = parse_color_rgb(ef.get("color") or "cyan")
                    if ef["kind"] == "ripple":
                        lx, ly, inside = project_to_monitor(ef["x"], ef["y"], (mx, my, canvas_w, canvas_h))
                        if not inside:
                            continue
                        radius = 10.0 + 36.0 * math.sin(prog * math.pi * 0.5)
                        cr.new_sub_path()
                        cr.set_source_rgba(rgb[0], rgb[1], rgb[2], 0.85 * alpha)
                        cr.set_line_width(3.0)
                        cr.arc(lx, ly, radius, 0, 2 * math.pi)
                        cr.stroke()
                        cr.new_sub_path()
                        cr.set_source_rgba(rgb[0], rgb[1], rgb[2], 0.25 * alpha)
                        cr.arc(lx, ly, radius * 0.45, 0, 2 * math.pi)
                        cr.fill()
                    elif ef["kind"] == "spotlight":
                        lx, ly = ef["x"] - mx, ef["y"] - my
                        w, h = ef["w"], ef["h"]
                        if lx + w < 0 or ly + h < 0 or lx > canvas_w or ly > canvas_h:
                            continue
                        cr.set_source_rgba(0.98, 0.76, 0.20, 0.92 * alpha)
                        cr.set_line_width(3.0)
                        cr.rectangle(lx - 3, ly - 3, w + 6, h + 6)
                        cr.stroke()
                        lbl = ef.get("label") or "Here"
                        cr.set_source_rgba(0.08, 0.10, 0.14, 0.88 * alpha)
                        cr.rectangle(lx, max(4, ly - 24), max(46, text_width(lbl, 13) + 14), 20)
                        cr.fill()
                        cr.set_source_rgba(1.0, 1.0, 1.0, alpha)
                        draw_text(cr, lbl, lx + 7, max(18, ly - 10), 13)

                # 2. Ephemeral on-screen annotations
                banner_y = 44.0
                for ann in active_anns:
                    elapsed = max(0.0, now - ann["t0"])
                    rem = max(0.0, ann["expires"] - now)
                    fade_in = min(1.0, elapsed / 0.12)
                    fade_out = min(1.0, rem / 0.35)
                    alpha = min(fade_in, fade_out)
                    rgb = parse_color_rgb(ann.get("color"))
                    box = ann.get("box")
                    pt = ann.get("point")
                    text = ann.get("text") or ""

                    local_box = None
                    if box and len(box) == 4:
                        bx, by, bw, bh = box
                        lx, ly = bx - mx, by - my
                        if lx + bw >= 0 and ly + bh >= 0 and lx <= canvas_w and ly <= canvas_h:
                            local_box = (lx, ly, bw, bh)
                            _rounded_rect(cr, lx - 2, ly - 2, bw + 4, bh + 4, 8.0)
                            cr.set_source_rgba(rgb[0], rgb[1], rgb[2], 0.10 * alpha)
                            cr.fill_preserve()
                            cr.set_source_rgba(rgb[0], rgb[1], rgb[2], 0.94 * alpha)
                            cr.set_line_width(2.5)
                            cr.stroke()

                    local_pt = None
                    if pt and len(pt) == 2:
                        lx, ly, inside = project_to_monitor(pt[0], pt[1], (mx, my, canvas_w, canvas_h))
                        if inside:
                            local_pt = (lx, ly)
                            cr.new_sub_path()
                            cr.set_source_rgba(rgb[0], rgb[1], rgb[2], 0.28 * alpha)
                            cr.arc(lx, ly, 12.0, 0, 2 * math.pi)
                            cr.fill()
                            cr.new_sub_path()
                            cr.set_source_rgba(rgb[0], rgb[1], rgb[2], 0.96 * alpha)
                            cr.arc(lx, ly, 4.5, 0, 2 * math.pi)
                            cr.fill()

                    if text and (local_box or local_pt or (not box and not pt)):
                        lines, pill_w, pill_h = note_layout(text, lambda t: text_width(t, 14), canvas_w)
                        if local_box:
                            bx, by, bw, bh = local_box
                            pill_x = max(12.0, min(canvas_w - pill_w - 12.0, bx))
                            pill_y = by - pill_h - 10.0
                            if pill_y < 36.0:
                                pill_y = min(canvas_h - pill_h - 12.0, by + bh + 10.0)
                        elif local_pt:
                            px, py = local_pt
                            pill_x = max(12.0, min(canvas_w - pill_w - 12.0, px + 26.0))
                            pill_y = max(36.0, min(canvas_h - pill_h - 12.0, py - pill_h - 24.0))
                            ax1 = pill_x + 16.0 if pill_x >= px else pill_x + pill_w - 16.0
                            ay1 = pill_y + pill_h if pill_y < py else pill_y
                            _draw_arrow(cr, ax1, ay1, float(px), float(py), rgb, alpha)
                        else:
                            pill_x = max(12.0, (canvas_w - pill_w) * 0.5)
                            pill_y = banner_y
                            banner_y += pill_h + 8.0
                        _rounded_rect(cr, pill_x, pill_y, pill_w, pill_h, 9.0)
                        cr.set_source_rgba(0.06, 0.08, 0.12, 0.90 * alpha)
                        cr.fill_preserve()
                        cr.set_source_rgba(rgb[0], rgb[1], rgb[2], 0.90 * alpha)
                        cr.set_line_width(1.6)
                        cr.stroke()
                        cr.new_sub_path()
                        cr.set_source_rgba(rgb[0], rgb[1], rgb[2], 0.96 * alpha)
                        cr.arc(pill_x + 13.0, pill_y + 16.0, 4.0, 0, 2 * math.pi)
                        cr.fill()
                        cr.set_source_rgba(0.96, 0.97, 0.99, 0.98 * alpha)
                        for i, line in enumerate(lines):
                            draw_text(cr, line, pill_x + 24.0, pill_y + 21.0 + i * NOTE_LINE_H, 14)

                # 3. N Named Multiplayer Cursors (spring-interpolated)
                for cur in active_cursors:
                    lx, ly, inside = project_to_monitor(cur["cur_x"], cur["cur_y"], (mx, my, canvas_w, canvas_h))
                    if not inside:
                        continue
                    rem = max(0.0, cur["expires"] - now)
                    alpha = min(1.0, rem / 0.6)
                    rgb = parse_color_rgb(cur.get("color"))
                    _draw_cursor(
                        cr,
                        lx,
                        ly,
                        str(cur.get("label") or cur["agent_id"]),
                        rgb,
                        str(cur.get("action") or "move"),
                        alpha,
                        now,
                        color_name=str(cur.get("color") or "cyan"),
                        agent_id=str(cur.get("agent_id") or ""),
                    )

            area.set_draw_func(draw_cb)

            def clear_input_region(w, *_args):
                surf = w.get_surface()
                if surf is not None and hasattr(surf, "set_input_region"):
                    surf.set_input_region(cairo.Region())

            win.connect("realize", clear_input_region)
            win.connect("map", clear_input_region)
            win.connect("notify::default-width", clear_input_region)
            win.present()
            GLib.idle_add(lambda w=win: (clear_input_region(w), False)[1])
            GLib.timeout_add(250, lambda w=win: (clear_input_region(w), False)[1])
            areas.append(area)

        for gm, mon_name, rect in gdk_mons:
            make_surface(gm, mon_name, rect)

        def queue_all():
            for a in areas:
                a.queue_draw()
            return False

        def tick():
            now = time.monotonic()
            dt = max(0.001, min(0.1, now - last_tick_t[0]))
            last_tick_t[0] = now
            need_draw = False
            with effects_lock:
                if effects or annotations:
                    need_draw = True
                for c in cursors.values():
                    dx = c["x"] - c["cur_x"]
                    dy = c["y"] - c["cur_y"]
                    if abs(dx) > 0.4 or abs(dy) > 0.4:
                        k = min(1.0, dt * 20.0)
                        c["cur_x"] += dx * k
                        c["cur_y"] += dy * k
                        need_draw = True
                    else:
                        c["cur_x"] = float(c["x"])
                        c["cur_y"] = float(c["y"])
                    if c.get("action") == "point" or (c["expires"] - now) < 0.7:
                        need_draw = True
            if need_draw:
                for a in areas:
                    a.queue_draw()
            return True

        GLib.timeout_add(16, tick)

        def reader():
            for line in sys.stdin:
                line = line.strip()
                if not line:
                    continue
                try:
                    msg = json.loads(line)
                except Exception:
                    continue
                kind = msg.get("kind")
                now = time.monotonic()
                if kind == "clear":
                    with effects_lock:
                        effects.clear()
                        annotations.clear()
                        cursors.clear()
                        fences.clear()
                elif kind == "annotate_clear":
                    aid = msg.get("id")
                    with effects_lock:
                        if aid:
                            annotations.pop(str(aid), None)
                        else:
                            annotations.clear()
                elif kind == "annotate":
                    aid = str(msg.get("id") or f"ann-{int(now * 1000)}")
                    ttl = max(0.5, min(120.0, float(msg.get("ttl") or 5.0)))
                    msg["id"] = aid
                    msg["t0"] = now
                    msg["expires"] = now + ttl
                    with effects_lock:
                        annotations[aid] = msg
                elif kind == "cursor":
                    cid = str(msg.get("agent_id") or "")
                    if cid:
                        ttl_s = max(0.3, min(120.0, float(msg.get("ttl_ms") or 8000.0) / 1000.0))
                        tx = float(msg.get("x", 0))
                        ty = float(msg.get("y", 0))
                        cws = _coerce_workspace(msg.get("workspace"))
                        with effects_lock:
                            prev = cursors.get(cid)
                            cursors[cid] = {
                                "agent_id": cid,
                                "label": str(msg.get("label") or cid),
                                "color": str(msg.get("color") or "cyan"),
                                "x": tx,
                                "y": ty,
                                "cur_x": prev["cur_x"] if prev else tx,
                                "cur_y": prev["cur_y"] if prev else ty,
                                "action": str(msg.get("action") or "move"),
                                "workspace": cws,
                                "expires": now + ttl_s,
                            }
                            if msg.get("action") == "click":
                                effects.append({"kind": "ripple", "x": tx, "y": ty, "color": str(msg.get("color") or "cyan"), "workspace": cws, "t0": now, "dur": 0.45})
                elif kind == "cursor_hide":
                    cid = msg.get("agent_id")
                    with effects_lock:
                        if cid:
                            cursors.pop(str(cid), None)
                        else:
                            cursors.clear()
                elif kind == "fence":
                    fid = str(msg.get("id") or "default")
                    box = msg.get("box")
                    if box and len(box) == 4:
                        with effects_lock:
                            fences[fid] = {
                                "id": fid,
                                "box": box,
                                "label": str(msg.get("label") or ""),
                                "color": str(msg.get("color") or "cyan"),
                                "workspace": _coerce_workspace(msg.get("workspace")),
                            }
                elif kind == "fence_clear":
                    fid = msg.get("id")
                    with effects_lock:
                        if fid:
                            fences.pop(str(fid), None)
                        else:
                            fences.clear()
                elif kind == "active_workspaces":
                    mons = msg.get("monitors")
                    if isinstance(mons, dict):
                        with effects_lock:
                            for k, v in mons.items():
                                ws_id = _coerce_workspace(v)
                                if ws_id is not None:
                                    monitor_active_ws[str(k)] = ws_id
                elif kind in ("ripple", "spotlight"):
                    msg["t0"] = now
                    msg["dur"] = 0.45 if kind == "ripple" else 0.75
                    with effects_lock:
                        effects.append(msg)
                GLib.idle_add(queue_all)
            GLib.idle_add(gtk_app.quit)

        threading.Thread(target=reader, daemon=True).start()

    app.connect("activate", on_activate)
    return app.run([])


def _load_oma_used():
    here = os.path.dirname(os.path.abspath(__file__))
    candidates = [
        os.path.join(here, "..", "bin", "oma-used"),
        os.path.expanduser("~/.local/bin/oma-used"),
    ]
    for path in candidates:
        if os.path.isfile(path):
            loader = importlib.machinery.SourceFileLoader("oma_used_cli_mod", path)
            spec = importlib.util.spec_from_loader("oma_used_cli_mod", loader)
            if spec and spec.loader:
                mod = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(mod)
                return mod
    raise RuntimeError("unable to locate oma-used binary")


def annotate_main(argv: list[str] | None = None) -> int:
    """CLI entrypoint for `oma-use annotate`."""
    p = argparse.ArgumentParser(
        prog="oma-use annotate",
        description="Draw click-through highlight boxes, pointers, and ephemeral 1-line notes on screen.",
    )
    p.add_argument("positional_text", nargs="?", default="", help="Optional shorthand callout text")
    p.add_argument("--text", "-t", default="", help="1-line floating callout note text")
    p.add_argument("--box", default="", help="Highlight box x,y,w,h")
    p.add_argument("--point", default="", help="Directional pointer target x,y")
    p.add_argument("--color", default="cyan", help="Accent color: cyan|amber|red|green|violet|white|#RRGGBB")
    p.add_argument("--ttl", type=float, default=5.0, help="Auto-fade duration in seconds (default 5.0)")
    p.add_argument("--id", dest="ann_id", default="", help="Optional stable ID to replace an existing note in place")
    p.add_argument("--clear", action="store_true", help="Clear active annotation(s)")
    p.add_argument("--list", action="store_true", help="List currently active annotations")
    p.add_argument("--bg", action="store_true", help="Target hidden bg session instead of live display")
    p.add_argument("--live", action="store_true", help="Target live Wayland display (default)")
    p.add_argument("-S", "--session", default="", help="Named bg session (implies --bg)")
    p.add_argument("--socket", default=None, help="Custom oma-used socket path")
    p.add_argument("-j", "--json", action="store_true", help="Output JSON")
    args = p.parse_args(argv)

    use_bg = bool(args.bg or args.session) and not args.live
    target = f"bg:{args.session or 'default'}" if use_bg else "live"
    used = _load_oma_used()

    if args.list:
        res = used.rpc_call("annotate.list", {"target": target}, sock_path=args.socket, auto_start=True)
        if args.json:
            print(json.dumps(res, indent=2))
        else:
            anns = res.get("annotations") or []
            if not anns:
                print(f"No active annotations on {target}.")
            for a in anns:
                print(f"  [{a['id']}] {a.get('text') or '(shape)'}  ttl_rem={a.get('remaining_s')}s")
        return 0 if res.get("ok") else 1

    if args.clear:
        res = used.rpc_call(
            "annotate.clear",
            {"target": target, "id": args.ann_id or None},
            sock_path=args.socket,
            auto_start=True,
        )
        if args.json:
            print(json.dumps(res, indent=2))
        else:
            print(f"Cleared {res.get('cleared', 0)} annotation(s) on {target}.")
        return 0 if res.get("ok") else 1

    text = args.text or args.positional_text
    if not text and not args.box and not args.point:
        p.print_help(sys.stderr)
        return 1

    params: dict = {
        "target": target,
        "text": text,
        "color": args.color,
        "ttl": args.ttl,
    }
    if args.box:
        params["box"] = parse_box(args.box)
    if args.point:
        params["point"] = parse_point(args.point)
    if args.ann_id:
        params["id"] = args.ann_id

    res = used.rpc_call("annotate.show", params, sock_path=args.socket, auto_start=True)
    if args.json:
        print(json.dumps(res, indent=2))
    else:
        if res.get("ok"):
            ann = res.get("annotation") or {}
            print(f"Annotated {target} [{ann.get('id', '')}]: {ann.get('text') or '(shape)'} (ttl={ann.get('ttl')}s)")
        else:
            print(f"annotate failed: {res.get('error')}", file=sys.stderr)
    return 0 if res.get("ok") else 1


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "--cli":
        raise SystemExit(annotate_main(sys.argv[2:]))
    raise SystemExit(_run_hud_process())
