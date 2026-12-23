#!/usr/bin/env python3
"""Native Hyprland tiled per-slot viewer for `oma-use swarm --tile`.

Spawns one lightweight, frameless, zero-chrome GTK4 + Cairo window per active swarm slot
so Hyprland itself tiles each live isolated desktop directly with the user's real theme,
gaps, borders, corner radius, and top bar.

MIT License.
"""
from __future__ import annotations

import argparse
import json
import math
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time

_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

from oma_use_telemetry import (  # noqa: E402
    append_slot_log,
    log_event,
    read_slot_log_tail,
    slot_log_path,
)
from oma_used_factory import (  # noqa: E402
    DEFAULT_MAX_SLOTS,
    bg_swaymsg,
    compute_grid,
    load_swarm_config,
    parse_slot_range,
    _load_oma_used,
)
from oma_used_wayland import ShmFrameReader  # noqa: E402


def _hex_to_rgb(hex_col: str) -> tuple[float, float, float]:
    h = str(hex_col or "#38bdf8").lstrip("#")
    if len(h) != 6:
        return (0.22, 0.74, 0.97)
    return (int(h[0:2], 16) / 255.0, int(h[2:4], 16) / 255.0, int(h[4:6], 16) / 255.0)


def _load_frame_surface(path: str):
    import cairo
    from PIL import Image
    with Image.open(path) as im:
        rgba = im.convert("RGBA")
        w, h = rgba.size
        r, g, b, a = rgba.split()
        bgra = bytearray(Image.merge("RGBA", (b, g, r, a)).tobytes())
    return cairo.ImageSurface.create_for_data(bgra, cairo.FORMAT_ARGB32, w, h, w * 4), w, h


def _frame_is_non_blank(buf: bytearray | bytes, w: int, h: int, stride: int) -> bool:
    """Fast <0.2ms pixel-variance check rejecting uniform dark Sway voids or blank blue Chromium splash frames."""
    if w < 16 or h < 16 or stride < w * 4 or len(buf) < stride * h:
        return False
    buckets: set[tuple[int, int, int]] = set()
    for gy in range(6):
        py = int((gy + 0.5) * h / 6.0)
        row_off = py * stride
        for gx in range(6):
            px = int((gx + 0.5) * w / 6.0)
            off = row_off + px * 4
            if off + 2 < len(buf):
                buckets.add((buf[off] >> 4, buf[off + 1] >> 4, buf[off + 2] >> 4))
                if len(buckets) >= 3:
                    return True
    return False


def slot_app_id(slot_id: str, slot_num: int | None = None, base_app_id: str = "dev.omause.slot") -> str:
    """Return a clean GLib/D-Bus-valid Wayland app_id (`dev.omause.slot<N>`) for Hyprland rules & hover routing.

    Note: GLib `g_application_id_is_valid()` forbids dot-separated segments starting with a digit
    (e.g. `dev.omause.slot.1` is rejected and falls back to `python3`), so digits attach directly (`dev.omause.slot1`).
    """
    num = slot_num
    if num is None:
        m = re.search(r"(\d+)$", str(slot_id or ""))
        if m:
            num = int(m.group(1))
    prefix = (base_app_id or "dev.omause.slot").strip().rstrip(".")
    if prefix == "dev.omause.tile":
        prefix = "dev.omause.slot"
    if num is not None and num > 0:
        return f"{prefix}{num}"
    safe = re.sub(r"[^a-zA-Z0-9_]+", "_", str(slot_id or "1")).strip("_") or "1"
    return f"{prefix}_{safe}"


def run_slot_window(
    slot_id: str,
    target: str,
    color_hex: str = "#38bdf8",
    app_id: str = "dev.omause.slot",
    fps: int = 60,
    sock_path: str | None = None,
    slot_num: int | None = None,
) -> int:
    """Run one frameless, zero-chrome 60fps SHM GTK4 window mirroring a single isolated `oma-use bg` desktop."""
    import cairo
    import gi
    gi.require_version("Gtk", "4.0")
    from gi.repository import Gio, GLib, Gtk

    rgb = _hex_to_rgb(color_hex)
    fps = max(12, min(120, int(fps)))
    used = _load_oma_used()
    resolved_app_id = app_id if re.search(r"[a-zA-Z_]\d+$", app_id or "") else slot_app_id(slot_id, slot_num=slot_num, base_app_id=app_id)

    state_lock = threading.Lock()
    state: dict = {
        "surface": None,
        "buf": None,
        "w": 960,
        "h": 540,
        "non_blank": False,
        "cursor": None,
        "ripples": [],
        "safety_paused": False,
        "voice_focused": False,
        "voice_locked": False,
        "slot_state": "starting",
        "step": 0,
        "elapsed_ms": 0.0,
        "elapsed_poll_ts": time.monotonic(),
    }
    stop_ev = threading.Event()
    tmpdir = tempfile.mkdtemp(prefix=f"oma-tile-{slot_id}-")

    def poll_loop() -> None:
        frame_a = os.path.join(tmpdir, "a.jpg")
        frame_b = os.path.join(tmpdir, "b.jpg")
        use_a = True
        period = 1.0 / float(fps)
        shm_reader: ShmFrameReader | None = None
        last_shm_try = 0.0
        last_meta_poll = 0.0
        try:
            while not stop_ev.is_set():
                t0 = time.monotonic()
                try:
                    # 1. Attach to 60fps zero-copy raw SHM ring (fast retry every 0.25s while booting/recycling)
                    if shm_reader is not None and not os.path.exists(shm_reader.path):
                        try:
                            shm_reader.close()
                        except Exception:
                            pass
                        shm_reader = None
                    if shm_reader is None and (t0 - last_shm_try) >= 0.25:
                        last_shm_try = t0
                        s_res = used.rpc_call(
                            "capture.shm_start",
                            {"target": target, "fps": fps},
                            sock_path=sock_path,
                            auto_start=False,
                            timeout=2.0,
                        )
                        if s_res.get("ok") and s_res.get("shm_path") and os.path.isfile(s_res["shm_path"]):
                            try:
                                shm_reader = ShmFrameReader(s_res["shm_path"])
                                log_event(
                                    "swarm.slot.tile",
                                    slot_id=slot_id,
                                    app_id=resolved_app_id,
                                    pid=os.getpid(),
                                    event_kind="shm_attached",
                                    shm_fps=fps,
                                )
                            except Exception as exc:
                                shm_reader = None
                                log_event(
                                    "swarm.slot.tile",
                                    slot_id=slot_id,
                                    app_id=resolved_app_id,
                                    pid=os.getpid(),
                                    event_kind="shm_error",
                                    error=str(exc)[:160],
                                )

                    if shm_reader is not None:
                        got = shm_reader.read_frame_if_new()
                        if got is not None:
                            hdr, buf = got
                            surf = cairo.ImageSurface.create_for_data(
                                buf, cairo.FORMAT_RGB24, hdr["width"], hdr["height"], hdr["stride"]
                            )
                            is_nb = True if state["non_blank"] else _frame_is_non_blank(buf, hdr["width"], hdr["height"], hdr["stride"])
                            with state_lock:
                                state["buf"] = buf
                                state["surface"] = surf
                                state["w"] = hdr["width"]
                                state["h"] = hdr["height"]
                                if is_nb:
                                    state["non_blank"] = True
                                if hdr["cursor_x"] >= 0 and hdr["cursor_y"] >= 0:
                                    state["cursor"] = {"x": hdr["cursor_x"], "y": hdr["cursor_y"]}
                        else:
                            hdr = shm_reader.read_header()
                            if hdr is not None and hdr["cursor_x"] >= 0 and hdr["cursor_y"] >= 0:
                                with state_lock:
                                    state["cursor"] = {"x": hdr["cursor_x"], "y": hdr["cursor_y"]}
                    else:
                        # Fallback JPEG capture only when SHM unavailable
                        out_p = frame_a if use_a else frame_b
                        use_a = not use_a
                        cap = used.rpc_call(
                            "capture",
                            {"target": target, "out_path": out_p, "jpeg_quality": 80, "force": True},
                            sock_path=sock_path,
                            auto_start=False,
                            timeout=3.0,
                        )
                        if cap.get("ok") and os.path.isfile(out_p):
                            surf, sw, sh = _load_frame_surface(out_p)
                            with state_lock:
                                state["surface"] = surf
                                state["w"] = sw
                                state["h"] = sh

                    # 2. Fast metadata poll (~25 Hz) so click ripples & clicked-link pills render on the exact frame of each click
                    if (t0 - last_meta_poll) >= 0.04:
                        last_meta_poll = t0
                        st = used.rpc_call("swarm.status", {}, sock_path=sock_path, auto_start=False, timeout=1.5)
                        slot_meta = next((s for s in (st.get("slots") or []) if s.get("slot_id") == slot_id), None)
                        if slot_meta:
                            with state_lock:
                                if shm_reader is None:
                                    state["cursor"] = slot_meta.get("cursor")
                                state["ripples"] = slot_meta.get("ripples") or []
                                state["safety_paused"] = slot_meta.get("state") == "safety_paused"
                                state["voice_focused"] = bool(slot_meta.get("voice_focused"))
                                state["voice_locked"] = bool(slot_meta.get("voice_locked"))
                                state["slot_state"] = str(slot_meta.get("state") or "running")
                                state["step"] = int(slot_meta.get("step") or 0)
                                state["elapsed_ms"] = float(slot_meta.get("elapsed_ms") or 0.0)
                                state["elapsed_poll_ts"] = time.monotonic()
                except Exception:
                    if shm_reader is not None:
                        shm_reader.close()
                        shm_reader = None
                dt = time.monotonic() - t0
                if dt < period:
                    stop_ev.wait(period - dt)
        finally:
            if shm_reader is not None:
                shm_reader.close()

    app = Gtk.Application(application_id=resolved_app_id, flags=Gio.ApplicationFlags.NON_UNIQUE)

    def on_activate(gtk_app):
        win = Gtk.ApplicationWindow(application=gtk_app)
        win.set_title(f"oma-use-{slot_id}")
        win.set_decorated(False)
        win.set_default_size(840, 520)

        area = Gtk.DrawingArea()
        area.set_hexpand(True)
        area.set_vexpand(True)

        def on_draw(_area, cr: cairo.Context, width: int, height: int) -> None:
            cr.set_source_rgb(0.04, 0.06, 0.10)
            cr.paint()
            with state_lock:
                surf = state["surface"]
                sw, sh = state["w"], state["h"]
                cur = state["cursor"]
                ripples = list(state["ripples"])
                sg = bool(state["safety_paused"])
                vf = bool(state["voice_focused"])
                vl = bool(state["voice_locked"])
                s_state = str(state["slot_state"] or "running")
                s_step = int(state["step"] or 0)
                s_ems = float(state["elapsed_ms"] or 0.0)
                s_pts = float(state["elapsed_poll_ts"] or 0.0)
            if surf is not None and sw > 0 and sh > 0:
                cr.save()
                if abs(width - sw) <= 2 and abs(height - sh) <= 2:
                    cr.set_source_surface(surf, 0, 0)
                    cr.get_source().set_filter(cairo.FILTER_NEAREST)
                else:
                    cr.scale(width / float(sw), height / float(sh))
                    cr.set_source_surface(surf, 0, 0)
                    cr.get_source().set_filter(cairo.FILTER_BILINEAR)
                cr.paint()
                cr.restore()
            sx = width / float(max(1, sw))
            sy = height / float(max(1, sh))
            r, g, b = (0.98, 0.30, 0.36) if sg else rgb
            for rp in ripples:
                age_ms = float(rp.get("age_ms") or 0.0)
                if 0.0 <= age_ms <= 600.0:
                    p = age_ms / 600.0
                    ease = 1.0 - (1.0 - p) ** 2
                    rx = float(rp.get("x", 0)) * sx
                    ry = float(rp.get("y", 0)) * sy
                    alpha = max(0.0, 0.92 * (1.0 - p))
                    cr.set_source_rgba(r, g, b, alpha * 0.22)
                    cr.arc(rx, ry, 6.0 + 18.0 * ease, 0, 2 * math.pi)
                    cr.fill()
                    cr.set_source_rgba(r, g, b, alpha)
                    cr.set_line_width(2.8)
                    cr.arc(rx, ry, 8.0 + 32.0 * ease, 0, 2 * math.pi)
                    cr.stroke()
            if isinstance(cur, dict) and (cur.get("x") or cur.get("y")):
                cx = float(cur.get("x", 0)) * sx
                cy = float(cur.get("y", 0)) * sy
                cr.save()
                cr.translate(cx, cy)
                cr.move_to(0, 0)
                cr.line_to(0, 17)
                cr.line_to(4.5, 13.2)
                cr.line_to(8.2, 20.5)
                cr.line_to(11.0, 19.0)
                cr.line_to(7.4, 11.8)
                cr.line_to(13.0, 11.8)
                cr.close_path()
                cr.set_source_rgb(r, g, b)
                cr.fill_preserve()
                cr.set_source_rgb(0.05, 0.07, 0.11)
                cr.set_line_width(1.5)
                cr.stroke()
                cr.restore()
            # Subtle zero-clutter pointer-aware voice focus border + pulse dot
            if vf:
                pulse = 0.65 + 0.35 * math.sin(time.monotonic() * (9.0 if vl else 4.5))
                vr, vg, vb = (0.24, 0.90, 0.62) if vl else (0.24, 0.78, 0.96)
                cr.set_source_rgba(vr, vg, vb, 0.92 * pulse)
                cr.set_line_width(3.0 if vl else 2.2)
                cr.rectangle(1.5, 1.5, max(1.0, width - 3.0), max(1.0, height - 3.0))
                cr.stroke()
                cr.set_source_rgba(vr, vg, vb, 0.96)
                cr.arc(14.0, 14.0, 4.5 if vl else 3.5, 0, 2 * math.pi)
                cr.fill()
            # Compact upper-right telemetry pill: live timer + step counter
            live_ms = s_ems
            if s_state in ("starting", "running") and s_pts > 0.0:
                live_ms = max(0.0, s_ems + (time.monotonic() - s_pts) * 1000.0)
            secs = live_ms / 1000.0
            if secs >= 60.0:
                t_str = f"{int(secs // 60)}:{secs % 60:04.1f}"
            else:
                t_str = f"{secs:.1f}s"
            st_lbl = f"{s_step} step" if s_step == 1 else f"{s_step} steps"
            if s_state == "done":
                pill_txt = f"✓ {st_lbl} · {t_str}"
                dot_rgb = (0.29, 0.87, 0.50)
            elif s_state == "failed":
                pill_txt = f"✕ {st_lbl} · {t_str}"
                dot_rgb = (0.97, 0.44, 0.44)
            elif s_state == "safety_paused":
                pill_txt = f"⚠ {st_lbl} · {t_str}"
                dot_rgb = (0.98, 0.75, 0.14)
            else:
                pill_txt = f"{st_lbl} · {t_str}"
                dot_rgb = rgb
            cr.save()
            cr.select_font_face("JetBrains Mono", cairo.FONT_SLANT_NORMAL, cairo.FONT_WEIGHT_BOLD)
            cr.set_font_size(13.0)
            ext = cr.text_extents(pill_txt)
            pad_x, pad_y, dot_w = 11.0, 7.0, 13.0
            pw = ext.width + pad_x * 2 + dot_w
            ph = 28.0
            px = max(10.0, width - pw - 14.0)
            py = 14.0
            rad = ph / 2.0
            cr.new_sub_path()
            cr.arc(px + pw - rad, py + rad, rad, -math.pi / 2, math.pi / 2)
            cr.arc(px + rad, py + rad, rad, math.pi / 2, 3 * math.pi / 2)
            cr.close_path()
            cr.set_source_rgba(0.06, 0.08, 0.13, 0.84)
            cr.fill_preserve()
            cr.set_source_rgba(dot_rgb[0], dot_rgb[1], dot_rgb[2], 0.55)
            cr.set_line_width(1.2)
            cr.stroke()
            # Status dot
            dot_a = (0.65 + 0.35 * math.sin(time.monotonic() * 5.0)) if s_state in ("starting", "running") else 0.95
            cr.set_source_rgba(dot_rgb[0], dot_rgb[1], dot_rgb[2], dot_a)
            cr.arc(px + pad_x + 3.5, py + ph / 2.0, 3.8, 0, 2 * math.pi)
            cr.fill()
            # Label text
            cr.set_source_rgba(0.95, 0.97, 1.0, 0.96)
            cr.move_to(px + pad_x + dot_w, py + ph / 2.0 + ext.height / 2.0 - 0.5)
            cr.show_text(pill_txt)
            cr.restore()

        area.set_draw_func(on_draw)
        win.set_child(area)
        win.connect("close-request", lambda *_: (stop_ev.set(), False)[1])

        poll_th = threading.Thread(target=poll_loop, daemon=True)
        poll_th.start()

        # Defer win.present() until first non-blank SHM frame arrives (max 3.2s fallback) so blank dark/blue shells never flash!
        presented = [False]
        present_deadline = time.monotonic() + 3.2

        def _maybe_present() -> bool:
            if stop_ev.is_set() or presented[0]:
                return False
            with state_lock:
                ready_now = bool(state["non_blank"]) or (state["surface"] is not None and time.monotonic() >= present_deadline)
            if ready_now or time.monotonic() >= present_deadline:
                presented[0] = True
                win.present()
                return False
            return True

        GLib.timeout_add(20, _maybe_present)
        GLib.timeout_add(max(16, int(1000 / max(15, fps))), lambda: (area.queue_draw() if presented[0] else None, not stop_ev.is_set())[1])

        def _graceful_quit() -> bool:
            stop_ev.set()
            try:
                win.close()
            except Exception:
                pass
            app.quit()
            return GLib.SOURCE_REMOVE

        for sig_num in (signal.SIGTERM, signal.SIGINT):
            try:
                GLib.unix_signal_add(GLib.PRIORITY_HIGH, sig_num, _graceful_quit)
            except Exception:
                pass

    app.connect("activate", on_activate)
    try:
        return app.run([])
    finally:
        stop_ev.set()
        with state_lock:
            state["surface"] = None
            state["buf"] = None
        for fn in ("a.jpg", "b.jpg"):
            try:
                os.remove(os.path.join(tmpdir, fn))
            except OSError:
                pass
        try:
            os.rmdir(tmpdir)
        except OSError:
            pass


def build_grid_arrange_spec(addrs: list[str]) -> str:
    """Build a balanced row-major `oma-use arrange` column/row spec (`a/e | b/f | c/g | d/h`) for N windows."""
    return build_layout_arrange_spec(addrs, mode="grid")


def build_layout_arrange_spec(addrs: list[str], mode: str = "grid", primary_idx: int = 0) -> str:
    """Build a 1-frame atomic `oma-use arrange` layout expression (`grid`, `cols`, `rows`, `left_main`)."""
    clean = [str(a).strip() for a in addrs if str(a).strip()]
    n = len(clean)
    if n == 0:
        return ""
    if n == 1:
        return clean[0]
    m = (mode or "grid").strip().lower()
    if m in ("cols", "columns"):
        return " | ".join(clean)
    if m in ("rows", "stack"):
        return "/".join(clean)
    if m in ("left_main", "left-main", "master"):
        idx = max(0, min(n - 1, int(primary_idx)))
        primary = clean[idx]
        rest = [a for i, a in enumerate(clean) if i != idx]
        if len(rest) == 1:
            return f"{primary} | {rest[0]}"
        return f"{primary} | " + "/".join(rest)
    cols, _rows = compute_grid(n)
    cols = max(1, min(cols, n))
    buckets: list[list[str]] = [[] for _ in range(cols)]
    for idx, addr in enumerate(clean):
        buckets[idx % cols].append(addr)
    return " | ".join("/".join(col) for col in buckets if col)


def compute_tile_sway_resolution(win_w: int, win_h: int, max_w: int = 3840, max_h: int = 2160) -> tuple[int, int]:
    """Return an even-integer Sway output resolution matching the tile's exact aspect ratio (zero letterbox bars)."""
    w = max(320, int(win_w or 844))
    h = max(240, int(win_h or 688))
    if w > max_w or h > max_h:
        scale = min(float(max_w) / float(w), float(max_h) / float(h))
        w = max(320, int(round(w * scale)))
        h = max(240, int(round(h * scale)))
    # Keep dimensions even for Wayland SHM / video encoders
    w = max(320, w - (w % 2))
    h = max(240, h - (h % 2))
    return w, h


class NativeTileManager:
    """Watches `oma-used` swarm slots and spawns/reaps one real frameless window per active slot."""

    def __init__(
        self,
        max_slots: int | None = None,
        slot_range: tuple[int, int] | None = None,
        app_id: str = "dev.omause.slot",
        fps: int = 60,
        sock_path: str | None = None,
        spawn_fn=None,
        rpc_fn=None,
        auto_arrange: bool = True,
    ) -> None:
        cfg = load_swarm_config()
        self.max_slots = max_slots if max_slots is not None else cfg.max_slots
        self.slot_range = slot_range
        self.app_id = app_id or cfg.tile_app_id
        self.fps = max(12, min(120, int(fps or cfg.tile_fps)))
        self.sock_path = sock_path
        self._custom_spawn = spawn_fn is not None
        self._spawn_fn = spawn_fn or self._default_spawn
        self._rpc_fn = rpc_fn
        self._auto_arrange = bool(auto_arrange) and (not self._custom_spawn)
        self._children: dict[str, object] = {}
        self._child_meta: dict[str, dict] = {}
        self._last_arranged_key: tuple[int, tuple[str, ...]] | None = None
        self._last_arrange_try: float = 0.0
        self._last_synced_res: dict[str, tuple[int, int]] = {}
        self._dismissed_jobs: dict[str, str] = {}
        self._wave_start_ts: float = 0.0
        self._stop = threading.Event()

    def _default_spawn(self, slot: dict) -> subprocess.Popen:
        sid = str(slot["slot_id"])
        resolved_aid = slot_app_id(
            sid,
            slot_num=int(slot["slot_num"]) if slot.get("slot_num") is not None else None,
            base_app_id=str(self.app_id),
        )
        cmd = [
            sys.executable,
            os.path.abspath(__file__),
            "--slot-window",
            "--slot-id", sid,
            "--target", str(slot["target"]),
            "--color", str(slot.get("color") or "#38bdf8"),
            "--app-id", resolved_aid,
            "--fps", str(self.fps),
        ]
        if self.sock_path:
            cmd.extend(["--socket", str(self.sock_path)])
        log_p = slot_log_path(sid)
        append_slot_log(sid, f"spawning tile viewer app_id={resolved_aid} fps={self.fps}")
        log_fh = open(log_p, "a", encoding="utf-8")
        try:
            proc = subprocess.Popen(cmd, stdout=log_fh, stderr=log_fh)
        finally:
            log_fh.close()
        self._child_meta[sid] = {
            "app_id": resolved_aid,
            "pid": proc.pid,
            "session": str(slot.get("session") or f"factory-{sid}"),
        }
        log_event("swarm.slot.tile", slot_id=sid, app_id=resolved_aid, pid=proc.pid, event_kind="spawned", shm_fps=self.fps)
        return proc

    def _in_range(self, slot_num: int) -> bool:
        if self.slot_range is None:
            return True
        return self.slot_range[0] <= slot_num <= self.slot_range[1]

    def _sync_slot_resolutions(
        self,
        clients: list[dict],
        visible_ws: set[int] | None = None,
        arranged_ws: set[int] | None = None,
    ) -> None:
        """Dynamically match each visible tile's bg Sway HEADLESS-1 output resolution to its real Hyprland tile size."""
        aid_to_sid = {
            str(meta.get("app_id") or ""): (sid, str(meta.get("session") or f"factory-{sid}"))
            for sid, meta in self._child_meta.items()
            if meta.get("app_id")
        }
        # Count slot tiles per workspace so we never sync temporary un-arranged Fibonacci spiral sizes (e.g. 205x160).
        ws_counts: dict[int, int] = {}
        for c in clients:
            if not isinstance(c, dict) or c.get("floating"):
                continue
            cls = str(c.get("class") or c.get("initialClass") or "")
            if cls in aid_to_sid:
                ws_id = int((c.get("workspace") or {}).get("id") or 0)
                if ws_id > 0:
                    ws_counts[ws_id] = ws_counts.get(ws_id, 0) + 1
        for c in clients:
            if not isinstance(c, dict) or c.get("floating"):
                continue
            cls = str(c.get("class") or c.get("initialClass") or "")
            info = aid_to_sid.get(cls)
            if not info:
                continue
            ws_id = int((c.get("workspace") or {}).get("id") or 0)
            if visible_ws is not None and ws_id not in visible_ws:
                continue
            if arranged_ws is not None and ws_counts.get(ws_id, 0) >= 2 and ws_id not in arranged_ws:
                continue
            sid, session = info
            sz = c.get("size") or [0, 0]
            if len(sz) < 2 or int(sz[0]) < 200 or int(sz[1]) < 160:
                continue
            tw, th = compute_tile_sway_resolution(int(sz[0]), int(sz[1]))
            prev = self._last_synced_res.get(sid)
            if prev is not None and abs(prev[0] - tw) <= 4 and abs(prev[1] - th) <= 4:
                continue
            ok, _out = bg_swaymsg(session, f"output HEADLESS-1 resolution {tw}x{th}@60Hz", timeout=3.0)
            if ok:
                self._last_synced_res[sid] = (tw, th)
                log_event(
                    "swarm.slot.tile",
                    slot_id=sid,
                    app_id=cls,
                    event_kind="resolution_synced",
                    size=f"{tw}x{th}",
                    tile_size=f"{int(sz[0])}x{int(sz[1])}",
                )

    def _maybe_reflow_hyprland_grid(self) -> None:
        """Snap native tiled slot windows into a balanced 1-frame grid when visible (never steals focus) & sync Sway res."""
        if not self._auto_arrange or not self._children:
            return
        if not os.environ.get("HYPRLAND_INSTANCE_SIGNATURE") or not shutil.which("hyprctl"):
            return
        now = time.monotonic()
        # Tight 50ms arrange responsiveness while new tiles are mapping (eliminates Fibonacci spiral flash!), 0.5s steady-state.
        arranged_count = len(self._last_arranged_key[1]) if self._last_arranged_key else 0
        min_gap = 0.05 if arranged_count != len(self._children) else 0.5
        if (now - self._last_arrange_try) < min_gap:
            return
        self._last_arrange_try = now
        try:
            mons = json.loads(subprocess.check_output(["hyprctl", "monitors", "-j"], text=True, timeout=2.0))
            clients = json.loads(subprocess.check_output(["hyprctl", "clients", "-j"], text=True, timeout=2.0))
        except Exception:
            return
        visible_ws = {
            int((m.get("activeWorkspace") or {}).get("id") or 0)
            for m in (mons or [])
            if isinstance(m, dict)
        }
        prefix = (self.app_id or "dev.omause.slot").strip().rstrip(".")
        by_ws: dict[int, list[tuple[int, str]]] = {}
        for c in (clients or []):
            if not isinstance(c, dict) or c.get("floating"):
                continue
            cls = str(c.get("class") or c.get("initialClass") or "")
            if not cls.startswith(prefix):
                continue
            ws_id = int((c.get("workspace") or {}).get("id") or 0)
            addr = str(c.get("address") or "")
            if ws_id <= 0 or not addr or ws_id not in visible_ws:
                continue
            m_num = re.search(r"(\d+)$", cls)
            order = int(m_num.group(1)) if m_num else 999
            by_ws.setdefault(ws_id, []).append((order, addr))

        arranged_any = False
        arrange_py = os.path.join(_HERE, "oma-use-arrange.py")
        if os.path.isfile(arrange_py):
            for ws_id, pairs in by_ws.items():
                if len(pairs) < 2:
                    continue
                pairs.sort(key=lambda t: (t[0], t[1]))
                addrs = tuple(a for _, a in pairs)
                key = (ws_id, addrs)
                if key == self._last_arranged_key:
                    continue
                spec = build_grid_arrange_spec(list(addrs))
                if not spec:
                    continue
                try:
                    cp = subprocess.run(
                        [sys.executable, arrange_py, "arrange", "-w", str(ws_id), spec],
                        capture_output=True,
                        text=True,
                        timeout=5.0,
                        check=False,
                    )
                    if cp.returncode == 0:
                        self._last_arranged_key = key
                        arranged_any = True
                        log_event("swarm.slot.tile", event_kind="grid_arranged", workspace=ws_id, tiles=len(addrs), spec=spec)
                    else:
                        # Mark key attempted so we don't spam-retry every 600ms if compositor rejects a split
                        self._last_arranged_key = key
                        log_event("swarm.slot.tile", event_kind="grid_arrange_error", workspace=ws_id, error=(cp.stderr or cp.stdout)[:160])
                except Exception as exc:
                    log_event("swarm.slot.tile", event_kind="grid_arrange_error", workspace=ws_id, error=str(exc)[:160])

        # Refresh updated client sizes after arrange and sync Sway HEADLESS-1 resolution ONLY on visible arranged WS!
        if arranged_any:
            try:
                clients = json.loads(subprocess.check_output(["hyprctl", "clients", "-j"], text=True, timeout=2.0))
            except Exception:
                pass
        arranged_ws = {self._last_arranged_key[0]} if self._last_arranged_key else set()
        self._sync_slot_resolutions(clients or [], visible_ws=visible_ws, arranged_ws=arranged_ws)

    def sync_once(self, slots: list[dict]) -> dict:
        """Spawn viewers for newly active slots and reap viewers for closed slots."""
        wanted: dict[str, dict] = {}
        for s in slots:
            if s.get("state") in ("starting", "running", "safety_paused", "done", "failed"):
                if self._in_range(int(s.get("slot_num") or 0)):
                    sid_k = str(s["slot_id"])
                    job_k = str(s.get("job_id") or "")
                    if self._dismissed_jobs.get(sid_k) == job_k and job_k:
                        continue
                    self._dismissed_jobs.pop(sid_k, None)
                    wanted[sid_k] = s

        spawned: list[str] = []
        reaped: list[str] = []

        # Reap closed or crashed children
        for sid in list(self._children.keys()):
            proc = self._children[sid]
            rc = proc.poll() if hasattr(proc, "poll") else None
            exited = rc is not None
            if sid not in wanted or exited:
                meta = self._child_meta.pop(sid, {})
                if exited and sid in wanted:
                    tail = read_slot_log_tail(sid, lines=6)
                    log_event(
                        "swarm.slot.tile",
                        slot_id=sid,
                        app_id=meta.get("app_id"),
                        pid=meta.get("pid"),
                        event_kind="exited",
                        exit_code=rc,
                        error=tail[-200:] if rc != 0 and tail else (f"exit_code={rc}" if rc != 0 else None),
                    )
                    # Clean exit (rc == 0) means the user closed the tile window — dismiss & stop slot
                    # instead of zombie-respawning it on the next poll tick!
                    if rc == 0 and not self._custom_spawn:
                        self._dismissed_jobs[sid] = str(wanted[sid].get("job_id") or "")
                        wanted.pop(sid, None)
                        try:
                            rpc = self._rpc_fn or (lambda m, p: daemon_rpc(m, p, sock_path=self.sock_path))
                            rpc("swarm.stop", {"slot_id": sid})
                        except Exception:
                            pass
                if hasattr(proc, "terminate") and not exited:
                    try:
                        proc.terminate()
                        proc.wait(timeout=1.5)
                    except Exception:
                        try:
                            proc.kill()
                        except Exception:
                            pass
                    log_event(
                        "swarm.slot.tile",
                        slot_id=sid,
                        app_id=meta.get("app_id"),
                        pid=meta.get("pid"),
                        event_kind="reaped",
                    )
                del self._children[sid]
                self._last_synced_res.pop(sid, None)
                reaped.append(sid)

        # Coordinated batch readiness (live Hyprland only): wait for newly booting slots to finish initial app launch
        # (up to 3.5s wave cap) so all tiles spawn together with real rendered apps instead of trickling into a spiral!
        if not self._custom_spawn and wanted:
            if not self._children:
                not_ready = [s for s in wanted.values() if s.get("ready") is False and int(s.get("elapsed_ms") or 0) < 4500]
                if not_ready:
                    if self._wave_start_ts <= 0.0:
                        self._wave_start_ts = time.monotonic()
                    if (time.monotonic() - self._wave_start_ts) < 3.5:
                        return {"spawned": [], "reaped": reaped, "active_windows": sorted(self._children.keys())}
                self._wave_start_ts = 0.0
        else:
            self._wave_start_ts = 0.0

        # Spawn missing windows
        for sid, s in sorted(wanted.items(), key=lambda kv: int(kv[1].get("slot_num") or 0)):
            if sid not in self._children:
                if not self._custom_spawn and s.get("ready") is False and int(s.get("elapsed_ms") or 0) < 4500:
                    continue
                self._children[sid] = self._spawn_fn(s)
                spawned.append(sid)

        if len(self._children) < 2:
            self._last_arranged_key = None
        if self._children:
            self._maybe_reflow_hyprland_grid()

        return {"spawned": spawned, "reaped": reaped, "active_windows": sorted(self._children.keys())}

    def shutdown(self) -> None:
        self._stop.set()
        for sid in list(self._children.keys()):
            proc = self._children.pop(sid)
            if hasattr(proc, "terminate"):
                try:
                    proc.terminate()
                    proc.wait(timeout=1.5)
                except Exception:
                    try:
                        proc.kill()
                    except Exception:
                        pass

    def run_forever(self, poll_s: float = 0.25) -> int:
        used = _load_oma_used()
        rpc = self._rpc_fn or (lambda m, p=None: used.rpc_call(m, params=p or {}, sock_path=self.sock_path, auto_start=True))
        if self.max_slots is not None:
            rpc("swarm.configure", {"max_slots": int(self.max_slots)})

        def _sig(_signum, _frame):
            self._stop.set()

        signal.signal(signal.SIGINT, _sig)
        signal.signal(signal.SIGTERM, _sig)
        try:
            while not self._stop.is_set():
                try:
                    st = rpc("swarm.status", {})
                    self.sync_once(st.get("slots") or [])
                except Exception:
                    pass
                arranged_count = len(self._last_arranged_key[1]) if self._last_arranged_key else 0
                fast_poll = bool(self._children) and arranged_count != len(self._children)
                self._stop.wait(0.05 if fast_poll else poll_s)
        finally:
            self.shutdown()
        return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="oma-use swarm --tile", description="Native Hyprland per-slot tiled viewer")
    ap.add_argument("--slot-window", action="store_true", help=argparse.SUPPRESS)
    ap.add_argument("--slot-id", default="slot-1")
    ap.add_argument("--target", default="bg:factory-slot-1")
    ap.add_argument("--color", default="#38bdf8")
    ap.add_argument("--max-slots", type=int, default=None)
    ap.add_argument("--range", dest="slot_range", default="")
    ap.add_argument("--app-id", default="")
    ap.add_argument("--fps", type=int, default=14)
    ap.add_argument("--socket", default=None)
    args = ap.parse_args(argv)

    if args.slot_window:
        return run_slot_window(
            slot_id=args.slot_id,
            target=args.target,
            color_hex=args.color,
            app_id=args.app_id or "dev.omause.tile",
            fps=args.fps,
            sock_path=args.socket,
        )

    mgr = NativeTileManager(
        max_slots=args.max_slots,
        slot_range=parse_slot_range(args.slot_range) if args.slot_range else None,
        app_id=args.app_id or load_swarm_config().tile_app_id,
        fps=args.fps,
        sock_path=args.socket,
    )
    return mgr.run_forever()


if __name__ == "__main__":
    raise SystemExit(main())
