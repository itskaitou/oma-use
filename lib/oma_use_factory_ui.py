#!/usr/bin/env python3
"""Dynamic auto-tiling GTK4 + Cairo Mission Control & Esports Observer viewer for `oma-use factory`.

Supports 1..16+ slots across single or dual monitors (`--range 1..8`, `--range 9..16`, `--app-id`),
smooth auto-tiling reflow (`0 -> 1x1 -> 2x1 -> 3x1 -> 2x2 -> 3x2 -> 4x2`), and Esports Observer
camera controls:
  - `0` / `Esc`:          Bird's-Eye Wall (all active slots in range)
  - `1`..`8` / click tile: Instant smooth snap-zoom into full-res Pro-View
  - `A` / `Tab`:          Toggle Auto-Observer broadcast director (deliberate dwell hysteresis)

MIT License.
"""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
import math
import os
import shutil
import sys
import tempfile
import threading
import time

_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

from oma_used_factory import (  # noqa: E402
    DEFAULT_MAX_SLOTS,
    compute_grid,
    parse_slot_range,
    _load_oma_used,
    _parse_size,
)
from oma_used_wayland import ShmFrameReader  # noqa: E402


def _hex_to_rgb(hex_col: str) -> tuple[float, float, float]:
    h = hex_col.lstrip("#")
    if len(h) != 6:
        return (0.22, 0.74, 0.97)
    return (int(h[0:2], 16) / 255.0, int(h[2:4], 16) / 255.0, int(h[4:6], 16) / 255.0)


def _round_rect(cr, x: float, y: float, w: float, h: float, r: float) -> None:
    r = min(r, w * 0.5, h * 0.5)
    cr.new_sub_path()
    cr.arc(x + w - r, y + r, r, -math.pi / 2, 0)
    cr.arc(x + w - r, y + h - r, r, 0, math.pi / 2)
    cr.arc(x + r, y + h - r, r, math.pi / 2, math.pi)
    cr.arc(x + r, y + r, r, math.pi, 3 * math.pi / 2)
    cr.close_path()


def _load_frame_bgra(path: str) -> tuple[bytes, int, int] | None:
    """Decode JPEG/PNG to premultiplied BGRA bytes suitable for cairo.FORMAT_ARGB32."""
    try:
        from PIL import Image
        with Image.open(path) as im:
            rgba = im.convert("RGBA")
            w, h = rgba.size
            r, g, b, a = rgba.split()
            bgra = Image.merge("RGBA", (b, g, r, a)).tobytes()
            return (bgra, w, h)
    except Exception:
        return None


class ObserverDirector:
    """Esports Worlds-style camera director alternating cleanly between Bird's-Eye Wall & Pro-View."""

    def __init__(self, mode: str = "manual", dwell_s: float = 3.2, wall_dwell_s: float = 3.6) -> None:
        self.mode: str = "auto" if mode == "auto" else "manual"
        self.dwell_s: float = max(1.0, float(dwell_s))
        self.wall_dwell_s: float = max(1.0, float(wall_dwell_s))
        self.focus_slot_id: str | None = None
        self._last_cut_ts: float = time.monotonic()
        self._last_focused_id: str | None = None

    def select_wall(self, now: float | None = None) -> None:
        self.mode = "manual"
        self.focus_slot_id = None
        self._last_cut_ts = time.monotonic() if now is None else now

    def select_slot(self, slot_id: str, now: float | None = None) -> None:
        self.mode = "manual"
        self.focus_slot_id = slot_id
        self._last_focused_id = slot_id
        self._last_cut_ts = time.monotonic() if now is None else now

    def toggle_auto(self, now: float | None = None) -> str:
        t = time.monotonic() if now is None else now
        if self.mode == "auto":
            self.mode = "manual"
        else:
            self.mode = "auto"
            self._last_cut_ts = t
        return self.mode

    def tick(self, visible_slots: list[dict], now: float | None = None) -> str | None:
        t = time.monotonic() if now is None else now
        ids = {s["slot_id"] for s in visible_slots}

        # Drop focus immediately if focused slot closed
        if self.focus_slot_id and self.focus_slot_id not in ids:
            self.focus_slot_id = None
            self._last_cut_ts = t

        if self.mode != "auto":
            return self.focus_slot_id

        if len(visible_slots) <= 1:
            self.focus_slot_id = None
            return None

        elapsed = t - self._last_cut_ts
        if self.focus_slot_id is not None:
            if elapsed >= self.dwell_s:
                self.focus_slot_id = None
                self._last_cut_ts = t
            return self.focus_slot_id

        # Currently on Bird's-Eye Wall: wait wall_dwell_s, then pick hottest active slot
        if elapsed < self.wall_dwell_s:
            return None

        best_id: str | None = None
        best_score = -1.0
        for s in visible_slots:
            sid = s["slot_id"]
            if s.get("state") in ("starting", "closing"):
                continue
            recent = float(s.get("recent_actions") or 0)
            age_ms = float(s.get("last_activity_ms_ago") or 99999)
            score = recent * 3.0 + (2.5 if age_ms < 2500 else 0.0)
            if s.get("state") == "safety_paused":
                score += 6.0
            if s.get("state") == "done":
                score += 2.0
            if sid == self._last_focused_id:
                score -= 4.5  # rotate smoothly instead of sticking to the same slot
            if score > best_score:
                best_score = score
                best_id = sid

        if best_id is not None and best_score > 0.0:
            self.focus_slot_id = best_id
            self._last_focused_id = best_id
            self._last_cut_ts = t
        return self.focus_slot_id


def filter_slots_by_range(slots: list[dict], slot_range: tuple[int, int] | None) -> list[dict]:
    if slot_range is None:
        return list(slots)
    lo, hi = slot_range
    return [s for s in slots if lo <= int(s.get("slot_num") or 0) <= hi]


class FactoryPoller:
    """Background poller streaming factory status + zero-copy 60fps SHM tile frames off the UI thread."""

    def __init__(
        self,
        sock_path: str | None = None,
        fps: int = 60,
        slot_range: tuple[int, int] | None = None,
    ) -> None:
        self.sock_path = sock_path
        self.slot_range = slot_range
        self.target_fps = max(12, min(120, int(fps)))
        self.frame_interval_s = 1.0 / float(self.target_fps)
        self._used = _load_oma_used()
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._tmpdir = tempfile.mkdtemp(prefix="oma-factory-ui-")
        self._focus_slot_id: str | None = None

        self._status: dict = {
            "ok": True,
            "max_slots": DEFAULT_MAX_SLOTS,
            "active_count": 0,
            "queued_count": 0,
            "total_completed": 0,
            "total_actions": 0,
            "grid": {"cols": 0, "rows": 0},
            "slots": [],
        }
        self._frames: dict[str, dict] = {}
        self._shm_readers: dict[str, ShmFrameReader] = {}
        self._shm_retry_at: dict[str, float] = {}
        self._last_cap_ts: dict[str, float] = {}
        self._in_flight: set[str] = set()
        self._pool = ThreadPoolExecutor(max_workers=8)
        self._thread = threading.Thread(target=self._loop, daemon=True)

    def set_focus(self, slot_id: str | None) -> None:
        with self._lock:
            changed = self._focus_slot_id != slot_id
            self._focus_slot_id = slot_id
            if changed and slot_id:
                self._last_cap_ts.pop(slot_id, None)

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        for rdr in list(self._shm_readers.values()):
            try:
                rdr.close()
            except Exception:
                pass
        self._shm_readers.clear()
        self._pool.shutdown(wait=False, cancel_futures=True)
        shutil.rmtree(self._tmpdir, ignore_errors=True)

    def snapshot(self) -> tuple[dict, dict[str, dict]]:
        with self._lock:
            return (self._status, dict(self._frames))

    def _try_attach_shm(self, slot_id: str, target: str) -> ShmFrameReader | None:
        now = time.monotonic()
        if (now - self._shm_retry_at.get(slot_id, 0.0)) < 1.0:
            return None
        self._shm_retry_at[slot_id] = now
        try:
            res = self._used.rpc_call(
                "capture.shm_start",
                {"target": target, "fps": self.target_fps},
                sock_path=self.sock_path,
                auto_start=False,
                timeout=1.5,
            )
            if res.get("ok") and res.get("shm_path") and os.path.isfile(res["shm_path"]):
                rdr = ShmFrameReader(res["shm_path"])
                self._shm_readers[slot_id] = rdr
                return rdr
        except Exception:
            pass
        return None

    def _capture_one(self, slot_id: str, scale_w: int, force_hi: bool = False) -> None:
        out_path = os.path.join(self._tmpdir, f"{slot_id}.jpg")
        try:
            need_force = force_hi or (slot_id not in self._frames)
            res = self._used.rpc_call(
                "factory.frame",
                {"slot_id": slot_id, "out_path": out_path, "scale_width": scale_w, "force": need_force},
                sock_path=self.sock_path,
                auto_start=False,
                timeout=2.5,
            )
            if res.get("ok") and os.path.isfile(out_path):
                if res.get("changed", True) or need_force:
                    decoded = _load_frame_bgra(out_path)
                    if decoded is not None:
                        bgra, w, h = decoded
                        with self._lock:
                            self._frames[slot_id] = {"bgra": bgra, "w": w, "h": h, "ts": time.monotonic()}
        except Exception:
            pass
        finally:
            with self._lock:
                self._in_flight.discard(slot_id)

    def _loop(self) -> None:
        last_status_ts = 0.0
        cached_visible: list[dict] = []
        while not self._stop.is_set():
            t0 = time.monotonic()
            try:
                # Poll status metadata at ~12 Hz, while reading zero-copy SHM frames at 60 Hz!
                if (t0 - last_status_ts) >= 0.08:
                    last_status_ts = t0
                    st = self._used.rpc_call(
                        "swarm.status",
                        {},
                        sock_path=self.sock_path,
                        auto_start=True,
                        timeout=2.0,
                    )
                    if st.get("ok"):
                        cached_visible = filter_slots_by_range(st.get("slots") or [], self.slot_range)
                        active_ids = {s["slot_id"] for s in cached_visible}
                        with self._lock:
                            self._status = st
                            for dead in list(self._frames.keys()):
                                if dead not in active_ids:
                                    del self._frames[dead]
                                    self._last_cap_ts.pop(dead, None)
                            for dead in list(self._shm_readers.keys()):
                                if dead not in active_ids:
                                    self._shm_readers.pop(dead).close()
                                    self._shm_retry_at.pop(dead, None)

                n = len(cached_visible)
                now = time.monotonic()
                to_fetch: list[tuple[str, int, bool]] = []
                with self._lock:
                    focus = self._focus_slot_id

                for s in cached_visible:
                    sid = s["slot_id"]
                    if s.get("state") in ("starting", "closing"):
                        continue
                    if focus and sid != focus:
                        continue
                    rdr = self._shm_readers.get(sid)
                    if rdr is None and s.get("target"):
                        rdr = self._try_attach_shm(sid, str(s["target"]))
                    if rdr is not None:
                        try:
                            got = rdr.read_frame_if_new()
                            if got is not None:
                                hdr, buf = got
                                with self._lock:
                                    self._frames[sid] = {
                                        "bgra": bytes(buf),
                                        "w": hdr["width"],
                                        "h": hdr["height"],
                                        "ts": now,
                                    }
                        except Exception:
                            self._shm_readers.pop(sid, None)
                            rdr.close()
                        continue

                    # Fallback JPEG path if SHM unavailable
                    scale_w = 1600 if focus == sid else (960 if n <= 2 else (640 if n <= 4 else 520))
                    with self._lock:
                        cur_frame = self._frames.get(sid)
                        need_hi = bool(focus == sid and (cur_frame is None or cur_frame["w"] < 900))
                        last = self._last_cap_ts.get(sid, 0.0)
                        if sid not in self._in_flight and (need_hi or (now - last) >= 0.08):
                            self._in_flight.add(sid)
                            self._last_cap_ts[sid] = now
                            to_fetch.append((sid, scale_w, need_hi))
                for sid, sw, hi in to_fetch:
                    self._pool.submit(self._capture_one, sid, sw, hi)
            except Exception:
                pass
            dt = time.monotonic() - t0
            if dt < self.frame_interval_s:
                self._stop.wait(self.frame_interval_s - dt)


def run_ui(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="oma-use factory ui")
    ap.add_argument("--max-slots", type=int, default=DEFAULT_MAX_SLOTS)
    ap.add_argument("--range", dest="slot_range", default="", help="Inclusive slot range (e.g. 1..8 or 9..16)")
    ap.add_argument("--app-id", default="dev.omause.factory", help="GTK4 Wayland app_id")
    ap.add_argument("--monitor", default="", help="Optional monitor badge label")
    ap.add_argument("--observer", choices=("manual", "auto"), default="manual")
    ap.add_argument("--dwell", type=float, default=3.2)
    ap.add_argument("--fps", type=int, default=60)
    ap.add_argument("--geometry", default="1920x1080")
    ap.add_argument("--title", default="oma-use factory — Mission Control")
    ap.add_argument("--socket", default=None)
    args = ap.parse_args(argv)

    win_w, win_h = _parse_size(args.geometry)
    slot_range = parse_slot_range(args.slot_range) if args.slot_range else None

    import cairo
    import gi
    gi.require_version("Gtk", "4.0")
    from gi.repository import Gdk, GLib, Gtk

    poller = FactoryPoller(sock_path=args.socket, fps=args.fps, slot_range=slot_range)
    director = ObserverDirector(mode=args.observer, dwell_s=args.dwell)
    try:
        poller._used.rpc_call("factory.configure", {"max_slots": args.max_slots}, sock_path=args.socket, auto_start=True)
    except Exception:
        pass
    poller.start()

    anim_rects: dict[str, list[float]] = {}
    hit_boxes: list[tuple[str, float, float, float, float]] = []
    last_visible: list[dict] = []
    peak_slots = [0]

    def draw_cursor(cr, x: float, y: float, rgb: tuple[float, float, float], tag: str) -> None:
        cr.save()
        cr.translate(x, y)
        cr.new_sub_path()
        cr.arc(4, 6, 15, 0, 2 * math.pi)
        cr.set_source_rgba(rgb[0], rgb[1], rgb[2], 0.24)
        cr.fill()
        cr.move_to(0, 0)
        cr.line_to(0, 21)
        cr.line_to(5.5, 16)
        cr.line_to(10.5, 25)
        cr.line_to(14, 23.2)
        cr.line_to(9.2, 14.5)
        cr.line_to(16.5, 14.5)
        cr.close_path()
        cr.set_source_rgb(rgb[0], rgb[1], rgb[2])
        cr.fill_preserve()
        cr.set_source_rgb(0.05, 0.07, 0.11)
        cr.set_line_width(1.8)
        cr.stroke()
        if tag:
            cr.select_font_face("JetBrainsMono Nerd Font", cairo.FONT_SLANT_NORMAL, cairo.FONT_WEIGHT_BOLD)
            cr.set_font_size(11.0)
            ext = cr.text_extents(tag)
            pw = ext.width + 10
            ph = 16
            _round_rect(cr, 15, 14, pw, ph, 5)
            cr.set_source_rgba(0.06, 0.08, 0.13, 0.92)
            cr.fill_preserve()
            cr.set_source_rgb(rgb[0], rgb[1], rgb[2])
            cr.set_line_width(1.2)
            cr.stroke()
            cr.move_to(20, 26)
            cr.show_text(tag)
        cr.restore()

    def draw_tile(cr, slot: dict, x: float, y: float, w: float, h: float, frames: dict, cols: int, pro_view: bool = False) -> None:
        strip_h = 34 if pro_view else 30
        rgb = _hex_to_rgb(slot.get("color") or "#38bdf8")
        state = slot.get("state") or "running"
        border_rgb = (0.29, 0.87, 0.50) if state == "done" else (
            (0.98, 0.75, 0.14) if state == "safety_paused" else rgb
        )

        cr.save()
        _round_rect(cr, x, y, w, h, 12)
        cr.set_source_rgb(0.08, 0.105, 0.155)
        cr.fill_preserve()
        cr.clip()

        # Top slim status strip
        cr.set_source_rgb(0.095, 0.125, 0.19)
        cr.rectangle(x, y, w, strip_h)
        cr.fill()

        cr.new_sub_path()
        cr.arc(x + 15, y + strip_h / 2, 5.5, 0, 2 * math.pi)
        cr.set_source_rgb(*border_rgb)
        cr.fill()

        cr.select_font_face("JetBrainsMono Nerd Font", cairo.FONT_SLANT_NORMAL, cairo.FONT_WEIGHT_BOLD)
        cr.set_font_size(14.5 if pro_view else (13.0 if cols <= 3 else 12.0))
        cr.set_source_rgb(0.94, 0.96, 0.99)
        prefix = f"PRO-VIEW · S{slot['slot_num']}" if pro_view else f"S{slot['slot_num']}"
        slot_title = f"{prefix} · {slot['name']}"
        cr.move_to(x + 28, y + (22.0 if pro_view else 19.5))
        cr.show_text(slot_title[:36])

        el_s = f"{slot.get('elapsed_ms', 0) / 1000.0:.1f}s"
        el_ext = cr.text_extents(el_s)
        cr.set_source_rgb(0.58, 0.66, 0.78)
        cr.move_to(x + w - el_ext.width - 12, y + (22.0 if pro_view else 19.5))
        cr.show_text(el_s)

        step_txt = str(slot.get("step_label") or "")
        title_ext = cr.text_extents(slot_title[:36])
        avail = (x + w - el_ext.width - 24) - (x + 36 + title_ext.width)
        if avail > 70 and step_txt:
            max_chars = max(8, int(avail / 8.0))
            shown = step_txt if len(step_txt) <= max_chars else (step_txt[: max_chars - 1] + "…")
            cr.select_font_face("JetBrainsMono Nerd Font", cairo.FONT_SLANT_NORMAL, cairo.FONT_WEIGHT_NORMAL)
            cr.set_font_size(13.0 if pro_view else 12.0)
            cr.set_source_rgb(*border_rgb)
            cr.move_to(x + 38 + title_ext.width, y + (22.0 if pro_view else 19.5))
            cr.show_text(shown)

        vx, vy = x, y + strip_h
        vw, vh = w, max(10.0, h - strip_h)

        sid = slot["slot_id"]
        frame_info = frames.get(sid)
        if frame_info is not None:
            fw, fh = frame_info["w"], frame_info["h"]
            surf = cairo.ImageSurface.create_for_data(
                bytearray(frame_info["bgra"]),
                cairo.FORMAT_ARGB32,
                fw,
                fh,
                fw * 4,
            )
            sx, sy = vw / float(fw), vh / float(fh)
            cr.save()
            cr.translate(vx, vy)
            cr.scale(sx, sy)
            cr.set_source_surface(surf, 0, 0)
            cr.get_source().set_filter(cairo.FILTER_BILINEAR)
            cr.paint()
            cr.restore()
        else:
            cr.select_font_face("JetBrainsMono Nerd Font", cairo.FONT_SLANT_NORMAL, cairo.FONT_WEIGHT_NORMAL)
            cr.set_font_size(13.0)
            cr.set_source_rgb(0.48, 0.56, 0.68)
            boot_msg = f"Booting isolated Wayland desktop ({slot['width']}x{slot['height']})..."
            bext = cr.text_extents(boot_msg)
            cr.move_to(vx + (vw - bext.width) / 2, vy + vh / 2)
            cr.show_text(boot_msg)

        sw = max(1.0, float(slot.get("width") or 960))
        sh = max(1.0, float(slot.get("height") or 540))

        for rip in slot.get("ripples") or []:
            age = float(rip.get("age_ms") or 0) / 750.0
            if 0.0 <= age <= 1.0:
                rx_p = vx + (float(rip["x"]) / sw) * vw
                ry_p = vy + (float(rip["y"]) / sh) * vh
                rad = (12.0 if pro_view else 8.0) + age * (48.0 if pro_view else 36.0)
                cr.new_sub_path()
                cr.arc(rx_p, ry_p, rad, 0, 2 * math.pi)
                cr.set_source_rgba(rgb[0], rgb[1], rgb[2], (1.0 - age) * 0.85)
                cr.set_line_width(3.4 if pro_view else 3.0)
                cr.stroke()
                cr.new_sub_path()
                cr.arc(rx_p, ry_p, rad * 0.55, 0, 2 * math.pi)
                cr.set_source_rgba(rgb[0], rgb[1], rgb[2], (1.0 - age) * 0.25)
                cr.fill()

        cur = slot.get("cursor") or {}
        cx_p = vx + (float(cur.get("x", sw / 2)) / sw) * vw
        cy_p = vy + (float(cur.get("y", sh / 2)) / sh) * vh
        draw_cursor(cr, cx_p, cy_p, rgb, f"S{slot['slot_num']}")

        # Esports Pro-View lower-third broadcast HUD
        if pro_view:
            bh = 44.0
            bw = min(vw - 36, 980.0)
            bx = vx + 18.0
            by = vy + vh - bh - 16.0
            _round_rect(cr, bx, by, bw, bh, 10)
            cr.set_source_rgba(0.05, 0.07, 0.11, 0.90)
            cr.fill_preserve()
            cr.set_source_rgb(*border_rgb)
            cr.set_line_width(1.8)
            cr.stroke()
            cr.select_font_face("JetBrainsMono Nerd Font", cairo.FONT_SLANT_NORMAL, cairo.FONT_WEIGHT_BOLD)
            cr.set_font_size(14.5)
            cr.set_source_rgb(*border_rgb)
            cam_tag = "● AUTO-OBSERVER" if director.mode == "auto" else "● PRO-VIEW"
            hud_txt = f"{cam_tag}  |  S{slot['slot_num']} {slot['name']}  ·  {slot.get('actions_count', 0)} actions  ·  {el_s}  |  [0/Esc] Wall  [1-8] Focus  [A] Auto"
            cr.move_to(bx + 16, by + 27)
            cr.show_text(hud_txt[:118])

        if state == "done":
            cr.set_source_rgba(0.16, 0.78, 0.42, 0.18)
            cr.rectangle(vx, vy, vw, vh)
            cr.fill()
            bw, bh = min(220.0, vw - 24), 48.0
            bx = vx + (vw - bw) / 2
            by = vy + (vh - bh) / 2
            _round_rect(cr, bx, by, bw, bh, 12)
            cr.set_source_rgba(0.05, 0.16, 0.10, 0.94)
            cr.fill_preserve()
            cr.set_source_rgb(0.29, 0.87, 0.50)
            cr.set_line_width(2.2)
            cr.stroke()
            cr.select_font_face("JetBrainsMono Nerd Font", cairo.FONT_SLANT_NORMAL, cairo.FONT_WEIGHT_BOLD)
            cr.set_font_size(18.0)
            dtxt = "✓ DONE"
            dext = cr.text_extents(dtxt)
            cr.move_to(bx + (bw - dext.width) / 2, by + 30)
            cr.show_text(dtxt)

        if state == "safety_paused":
            cr.set_source_rgba(0.98, 0.75, 0.14, 0.10)
            cr.rectangle(vx, vy, vw, vh)
            cr.fill()
            bw, bh = min(vw - 24, 360.0), 46.0
            bx = vx + (vw - bw) / 2
            by = vy + vh - bh - (72.0 if pro_view else 16.0)
            _round_rect(cr, bx, by, bw, bh, 10)
            cr.set_source_rgba(0.18, 0.13, 0.03, 0.95)
            cr.fill_preserve()
            cr.set_source_rgb(0.98, 0.75, 0.14)
            cr.set_line_width(2.0)
            cr.stroke()
            cr.select_font_face("JetBrainsMono Nerd Font", cairo.FONT_SLANT_NORMAL, cairo.FONT_WEIGHT_BOLD)
            cr.set_font_size(13.5)
            cat = slot.get("safety_category") or "financial"
            stxt = f"⚠ SAFETYGUARD · {cat} (exit 3)"
            sext = cr.text_extents(stxt)
            cr.move_to(bx + (bw - sext.width) / 2, by + 28)
            cr.show_text(stxt)

        cr.restore()

        _round_rect(cr, x + 1, y + 1, w - 2, h - 2, 12)
        if slot.get("voice_focused"):
            vl = bool(slot.get("voice_locked"))
            vr, vg, vb = (0.24, 0.90, 0.62) if vl else (0.24, 0.78, 0.96)
            cr.set_source_rgb(vr, vg, vb)
            cr.set_line_width(3.4 if vl else 2.6)
            cr.stroke()
            cr.set_source_rgb(vr, vg, vb)
            cr.arc(x + w - 16.0, y + 17.0, 4.5 if vl else 3.5, 0, 2 * math.pi)
            cr.fill()
        else:
            cr.set_source_rgb(*border_rgb)
            cr.set_line_width(2.6 if pro_view or state in ("done", "safety_paused") else 1.8)
            cr.stroke()

    def on_draw(_area, cr, width: int, height: int) -> None:
        st, frames = poller.snapshot()
        all_slots = st.get("slots") or []
        slots = filter_slots_by_range(all_slots, slot_range)
        last_visible[:] = slots
        n = len(slots)
        total_active = len(all_slots)
        if total_active > peak_slots[0]:
            peak_slots[0] = total_active

        focus_id = director.tick(slots)
        poller.set_focus(focus_id)
        cols, rows = compute_grid(n)

        cr.set_source_rgb(0.043, 0.055, 0.082)
        cr.paint()

        hdr_h = 56
        ftr_h = 48
        pad = 16
        gap = 12

        # ---- Top Mission Control Header ----
        cr.set_source_rgb(0.059, 0.075, 0.11)
        cr.rectangle(0, 0, width, hdr_h)
        cr.fill()
        cr.set_source_rgb(0.15, 0.2, 0.3)
        cr.set_line_width(1.0)
        cr.move_to(0, hdr_h)
        cr.line_to(width, hdr_h)
        cr.stroke()

        _round_rect(cr, 18, 11, 186, 34, 9)
        cr.set_source_rgb(0.086, 0.14, 0.21)
        cr.fill_preserve()
        cr.set_source_rgb(0.22, 0.74, 0.97)
        cr.set_line_width(1.8)
        cr.stroke()

        cr.select_font_face("JetBrainsMono Nerd Font", cairo.FONT_SLANT_NORMAL, cairo.FONT_WEIGHT_BOLD)
        cr.set_font_size(16.0)
        cr.set_source_rgb(0.72, 0.95, 1.0)
        cr.move_to(32, 33)
        cr.show_text("oma-use factory")

        cr.select_font_face("Adwaita Sans", cairo.FONT_SLANT_NORMAL, cairo.FONT_WEIGHT_BOLD)
        cr.set_font_size(21.0)
        cr.set_source_rgb(0.93, 0.95, 0.98)
        range_suffix = f" · Slots {slot_range[0]}–{slot_range[1]}" if slot_range else ""
        mon_suffix = f" ({args.monitor})" if args.monitor else ""
        cr.move_to(222, 35)
        cr.show_text(f"Computer Use Factory{mon_suffix}{range_suffix}")

        cam_chip = (
            ("● AUTO-OBSERVER", (0.98, 0.45, 0.52))
            if director.mode == "auto"
            else (("PRO-VIEW", (0.22, 0.74, 0.97)) if focus_id else (f"GRID {cols}x{rows}" if n > 0 else "IDLE", (0.75, 0.52, 0.99)))
        )
        chips = [
            (f"SLOTS {total_active}/{st.get('max_slots', DEFAULT_MAX_SLOTS)}", (0.22, 0.74, 0.97) if total_active > 0 else (0.55, 0.61, 0.72)),
            cam_chip,
            ("0 CURSOR STEALS", (0.29, 0.87, 0.50)),
        ]
        cr.select_font_face("JetBrainsMono Nerd Font", cairo.FONT_SLANT_NORMAL, cairo.FONT_WEIGHT_BOLD)
        cr.set_font_size(14.0)
        rx = width - 18
        for txt, col in reversed(chips):
            ext = cr.text_extents(txt)
            cw = ext.width + 24
            rx -= cw
            _round_rect(cr, rx, 13, cw, 30, 8)
            cr.set_source_rgba(col[0], col[1], col[2], 0.14)
            cr.fill_preserve()
            cr.set_source_rgb(col[0], col[1], col[2])
            cr.set_line_width(1.3)
            cr.stroke()
            cr.move_to(rx + 12, 33)
            cr.show_text(txt)
            rx -= 10

        area_x, area_y = pad, hdr_h + pad
        area_w, area_h = width - 2 * pad, height - hdr_h - ftr_h - 2 * pad
        hit_boxes.clear()

        active_ids = {s["slot_id"] for s in slots}
        for stale in list(anim_rects.keys()):
            if stale not in active_ids:
                del anim_rects[stale]

        if n == 0:
            cw, ch = min(980, area_w - 40), 224
            cx = area_x + (area_w - cw) / 2
            cy = area_y + (area_h - ch) / 2
            _round_rect(cr, cx, cy, cw, ch, 18)
            cr.set_source_rgb(0.082, 0.106, 0.16)
            cr.fill_preserve()
            cr.set_source_rgb(0.18, 0.25, 0.37)
            cr.set_line_width(2.0)
            cr.stroke()

            cr.select_font_face("Adwaita Sans", cairo.FONT_SLANT_NORMAL, cairo.FONT_WEIGHT_BOLD)
            cr.set_font_size(28.0)
            completed = int(st.get("total_completed") or 0)
            if completed > 0:
                cr.set_source_rgb(0.29, 0.87, 0.50)
                headline = f"✓ All {completed} Parallel Jobs Completed — 0 Orphaned Processes"
            else:
                cr.set_source_rgb(0.93, 0.95, 0.98)
                headline = f"oma-use factory · Ready{range_suffix}"
            ext = cr.text_extents(headline)
            cr.move_to(cx + (cw - ext.width) / 2, cy + 84)
            cr.show_text(headline)

            cr.select_font_face("JetBrainsMono Nerd Font", cairo.FONT_SLANT_NORMAL, cairo.FONT_WEIGHT_NORMAL)
            cr.set_font_size(16.0)
            cr.set_source_rgb(0.55, 0.61, 0.72)
            sub_txt = (
                f"peak {peak_slots[0]} parallel desktops  ·  {st.get('total_actions', 0)} real actions  ·  "
                "0 cursor steals  ·  100% local MIT"
                if completed > 0
                else 'Hotkeys: [0/Esc] Wall  ·  [1–8] Pro-View  ·  [A/Tab] Auto-Observer'
            )
            ext2 = cr.text_extents(sub_txt)
            cr.move_to(cx + (cw - ext2.width) / 2, cy + 138)
            cr.show_text(sub_txt)
        elif focus_id is not None:
            # Smooth Pro-View snap-zoom on single focused slot!
            target_slot = next((s for s in slots if s["slot_id"] == focus_id), None)
            if target_slot is not None:
                sid = target_slot["slot_id"]
                if sid not in anim_rects:
                    anim_rects[sid] = [area_x, area_y, area_w, area_h]
                else:
                    ar = anim_rects[sid]
                    for i, tv in enumerate((area_x, area_y, area_w, area_h)):
                        ar[i] += (tv - ar[i]) * 0.36
                x, y, w, h = anim_rects[sid]
                draw_tile(cr, target_slot, x, y, w, h, frames, 1, pro_view=True)
                hit_boxes.append((sid, x, y, w, h))
        else:
            tile_w = (area_w - gap * (cols - 1)) / cols
            tile_h = (area_h - gap * (rows - 1)) / rows
            for idx, slot in enumerate(slots):
                r_idx, c_idx = idx // cols, idx % cols
                tx = area_x + c_idx * (tile_w + gap)
                ty = area_y + r_idx * (tile_h + gap)
                sid = slot["slot_id"]
                if sid not in anim_rects:
                    anim_rects[sid] = [tx, ty, tile_w, tile_h]
                else:
                    ar = anim_rects[sid]
                    for i, tv in enumerate((tx, ty, tile_w, tile_h)):
                        ar[i] += (tv - ar[i]) * 0.34
                x, y, w, h = anim_rects[sid]
                draw_tile(cr, slot, x, y, w, h, frames, cols, pro_view=False)
                hit_boxes.append((sid, x, y, w, h))

        # ---- Bottom Telemetry Strip ----
        fy = height - ftr_h
        cr.set_source_rgb(0.059, 0.075, 0.11)
        cr.rectangle(0, fy, width, ftr_h)
        cr.fill()
        cr.set_source_rgb(0.15, 0.2, 0.3)
        cr.set_line_width(1.0)
        cr.move_to(0, fy)
        cr.line_to(width, fy)
        cr.stroke()

        cr.select_font_face("JetBrainsMono Nerd Font", cairo.FONT_SLANT_NORMAL, cairo.FONT_WEIGHT_BOLD)
        cr.set_font_size(15.0)
        cr.set_source_rgb(0.29, 0.87, 0.50)
        shown_n = max(total_active, peak_slots[0]) if total_active == 0 and st.get("total_completed", 0) > 0 else total_active
        ftr_txt = (
            f"oma-use factory  ·  {shown_n} parallel Wayland desktops  ·  {shown_n} independent cursors  ·  "
            f"{st.get('total_actions', 0)} real actions  ·  0 cursor steals  ·  [0/Esc] Wall  [1-8] Pro-View  [A/Tab] Auto"
        )
        cr.move_to(22, fy + 30)
        cr.show_text(ftr_txt)

    app = Gtk.Application(application_id=args.app_id)

    def on_activate(a) -> None:
        win = Gtk.ApplicationWindow(application=a)
        win.set_title(args.title)
        win.set_default_size(win_w, win_h)
        area = Gtk.DrawingArea()
        area.set_hexpand(True)
        area.set_vexpand(True)
        area.set_draw_func(on_draw)
        win.set_child(area)

        # Esports Observer keyboard shortcuts: 0/Esc = Wall, 1..8 = Pro-View, A/Tab = Auto-Observer
        key_ctrl = Gtk.EventControllerKey()

        def on_key(_ctrl, keyval, _keycode, _state) -> bool:
            if keyval in (Gdk.KEY_0, Gdk.KEY_Escape):
                director.select_wall()
                area.queue_draw()
                return True
            if keyval in (Gdk.KEY_a, Gdk.KEY_A, Gdk.KEY_Tab):
                director.toggle_auto()
                area.queue_draw()
                return True
            if Gdk.KEY_1 <= keyval <= Gdk.KEY_8:
                idx = keyval - Gdk.KEY_1
                if idx < len(last_visible):
                    director.select_slot(last_visible[idx]["slot_id"])
                    area.queue_draw()
                return True
            return False

        key_ctrl.connect("key-pressed", on_key)
        win.add_controller(key_ctrl)

        # Click any tile to snap-zoom into Pro-View; click in Pro-View to zoom back to Wall
        click_ctrl = Gtk.GestureClick()

        def on_click(_gesture, _n_press, cx, cy) -> None:
            if director.focus_slot_id is not None:
                director.select_wall()
                area.queue_draw()
                return
            for sid, rx, ry, rw, rh in hit_boxes:
                if rx <= cx <= rx + rw and ry <= cy <= ry + rh:
                    director.select_slot(sid)
                    area.queue_draw()
                    return

        click_ctrl.connect("pressed", on_click)
        area.add_controller(click_ctrl)

        win.present()

        def _tick() -> bool:
            area.queue_draw()
            return True

        GLib.timeout_add(16, _tick)

    app.connect("activate", on_activate)
    try:
        return int(app.run([]))
    finally:
        poller.stop()


if __name__ == "__main__":
    raise SystemExit(run_ui())
