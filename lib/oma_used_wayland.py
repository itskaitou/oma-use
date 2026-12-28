#!/usr/bin/env python3
"""Native Wayland wire-protocol engine for oma-used (zero third-party runtime deps).

Implements:
1. Persistent `zwlr_virtual_pointer_v1` + `zwp_virtual_keyboard_v1` input over a single
   long-lived Wayland socket (zero per-click / per-key subprocess spawn, tracks all held
   buttons/keys/modifiers for <1ms release_all() on preemption).
2. Change-gated dirty-frame capture ring using `ext_image_copy_capture_v1` (with
   `zwlr_screencopy_manager_v1` and `grim` fallbacks), strict DPMS-safe non-blocking
   timeouts, memfd/mmap shared buffers, and <1ms strided thumbnail frame-diffing.
"""
from __future__ import annotations

import collections
from dataclasses import dataclass, field
import fcntl
import mmap
import os
import select
import shutil
import socket
import struct
import subprocess
import tempfile
import threading
import time
import zlib

# Linux evdev button codes
BTN_CODES = {
    "left": 0x110,
    "right": 0x111,
    "middle": 0x112,
}

# Standard wl_shm formats
WL_SHM_FORMAT_ARGB8888 = 0
WL_SHM_FORMAT_XRGB8888 = 1
DRM_FORMAT_ABGR8888 = 0x34324241  # 'AB24'
DRM_FORMAT_XBGR8888 = 0x34324258  # 'XB24'

# XKB modifier bitmasks matching our minimal US keymap
MOD_SHIFT = 1 << 0
MOD_CAPS = 1 << 1
MOD_CTRL = 1 << 2
MOD_ALT = 1 << 3
MOD_SUPER = 1 << 6

MOD_NAME_MAP = {
    "shift": (MOD_SHIFT, 42),
    "lshift": (MOD_SHIFT, 42),
    "shift_l": (MOD_SHIFT, 42),
    "rshift": (MOD_SHIFT, 54),
    "shift_r": (MOD_SHIFT, 54),
    "ctrl": (MOD_CTRL, 29),
    "control": (MOD_CTRL, 29),
    "lctrl": (MOD_CTRL, 29),
    "control_l": (MOD_CTRL, 29),
    "rctrl": (MOD_CTRL, 97),
    "control_r": (MOD_CTRL, 97),
    "alt": (MOD_ALT, 56),
    "mod1": (MOD_ALT, 56),
    "lalt": (MOD_ALT, 56),
    "alt_l": (MOD_ALT, 56),
    "ralt": (MOD_ALT, 100),
    "alt_r": (MOD_ALT, 100),
    "super": (MOD_SUPER, 125),
    "super_l": (MOD_SUPER, 125),
    "super_r": (MOD_SUPER, 126),
    "meta": (MOD_SUPER, 125),
    "meta_l": (MOD_SUPER, 125),
    "meta_r": (MOD_SUPER, 126),
    "mod4": (MOD_SUPER, 125),
    "win": (MOD_SUPER, 125),
    "cmd": (MOD_SUPER, 125),
}

# Evdev keycodes (XKB keycode = evdev + 8)
SPECIAL_KEYS = {
    "esc": 1, "escape": 1,
    "backspace": 14, "bs": 14,
    "tab": 15,
    "return": 28, "enter": 28, "kp_enter": 96,
    "space": 57,
    "f1": 59, "f2": 60, "f3": 61, "f4": 62, "f5": 63, "f6": 64,
    "f7": 65, "f8": 66, "f9": 67, "f10": 68, "f11": 87, "f12": 88,
    "home": 102, "up": 103, "pageup": 104, "page_up": 104, "prior": 104,
    "left": 105, "right": 106, "end": 107, "down": 108,
    "pagedown": 109, "page_down": 109, "next": 109,
    "insert": 110, "delete": 111, "del": 111,
}

# ASCII character -> (evdev_keycode, needs_shift)
ASCII_KEYMAP: dict[str, tuple[int, bool]] = {
    "1": (2, False), "!": (2, True),
    "2": (3, False), "@": (3, True),
    "3": (4, False), "#": (4, True),
    "4": (5, False), "$": (5, True),
    "5": (6, False), "%": (6, True),
    "6": (7, False), "^": (7, True),
    "7": (8, False), "&": (8, True),
    "8": (9, False), "*": (9, True),
    "9": (10, False), "(": (10, True),
    "0": (11, False), ")": (11, True),
    "-": (12, False), "_": (12, True),
    "=": (13, False), "+": (13, True),
    "\t": (15, False),
    "q": (16, False), "Q": (16, True),
    "w": (17, False), "W": (17, True),
    "e": (18, False), "E": (18, True),
    "r": (19, False), "R": (19, True),
    "t": (20, False), "T": (20, True),
    "y": (21, False), "Y": (21, True),
    "u": (22, False), "U": (22, True),
    "i": (23, False), "I": (23, True),
    "o": (24, False), "O": (24, True),
    "p": (25, False), "P": (25, True),
    "[": (26, False), "{": (26, True),
    "]": (27, False), "}": (27, True),
    "\n": (28, False), "\r": (28, False),
    "a": (30, False), "A": (30, True),
    "s": (31, False), "S": (31, True),
    "d": (32, False), "D": (32, True),
    "f": (33, False), "F": (33, True),
    "g": (34, False), "G": (34, True),
    "h": (35, False), "H": (35, True),
    "j": (36, False), "J": (36, True),
    "k": (37, False), "K": (37, True),
    "l": (38, False), "L": (38, True),
    ";": (39, False), ":": (39, True),
    "'": (40, False), '"': (40, True),
    "`": (41, False), "~": (41, True),
    "\\": (43, False), "|": (43, True),
    "z": (44, False), "Z": (44, True),
    "x": (45, False), "X": (45, True),
    "c": (46, False), "C": (46, True),
    "v": (47, False), "V": (47, True),
    "b": (48, False), "B": (48, True),
    "n": (49, False), "N": (49, True),
    "m": (50, False), "M": (50, True),
    ",": (51, False), "<": (51, True),
    ".": (52, False), ">": (52, True),
    "/": (53, False), "?": (53, True),
    " ": (57, False),
}

# Self-contained minimal US XKB v1 keymap (zero external keymap files required)
_MINIMAL_US_XKB = r"""xkb_keymap {
xkb_keycodes "evdev" {
    minimum = 8;
    maximum = 255;
    <ESC>  = 9;
    <AE01> = 10; <AE02> = 11; <AE03> = 12; <AE04> = 13; <AE05> = 14;
    <AE06> = 15; <AE07> = 16; <AE08> = 17; <AE09> = 18; <AE10> = 19;
    <AE11> = 20; <AE12> = 21; <BKSP> = 22;
    <TAB>  = 23;
    <AD01> = 24; <AD02> = 25; <AD03> = 26; <AD04> = 27; <AD05> = 28;
    <AD06> = 29; <AD07> = 30; <AD08> = 31; <AD09> = 32; <AD10> = 33;
    <AD11> = 34; <AD12> = 35; <RTRN> = 36;
    <LCTL> = 37;
    <AC01> = 38; <AC02> = 39; <AC03> = 40; <AC04> = 41; <AC05> = 42;
    <AC06> = 43; <AC07> = 44; <AC08> = 45; <AC09> = 46; <AC10> = 47;
    <AC11> = 48; <TLDE> = 49; <LFSH> = 50; <BKSL> = 51;
    <AB01> = 52; <AB02> = 53; <AB03> = 54; <AB04> = 55; <AB05> = 56;
    <AB06> = 57; <AB07> = 58; <AB08> = 59; <AB09> = 60; <AB10> = 61;
    <RTSH> = 62; <LALT> = 64; <SPCE> = 65; <CAPS> = 66;
    <FK01> = 67; <FK02> = 68; <FK03> = 69; <FK04> = 70; <FK05> = 71;
    <FK06> = 72; <FK07> = 73; <FK08> = 74; <FK09> = 75; <FK10> = 76;
    <FK11> = 95; <FK12> = 96; <KPEN> = 104; <RCTL> = 105;
    <HOME> = 110; <UP>   = 111; <PGUP> = 112; <LEFT> = 113; <RGHT> = 114;
    <END>  = 115; <DOWN> = 116; <PGDN> = 117; <INS>  = 118; <DELE> = 119;
    <LWIN> = 133;
};
xkb_types "complete" {
    virtual_modifiers NumLock,Alt,LevelThree,Super;
    type "ONE_LEVEL" { modifiers= none; };
    type "TWO_LEVEL" { modifiers= Shift; map[Shift]= Level2; };
    type "ALPHABETIC" {
        modifiers= Shift+Lock;
        map[Shift]= Level2;
        map[Lock]= Level2;
    };
};
xkb_compatibility "basic" {
    virtual_modifiers NumLock,Alt,LevelThree,Super;
    interpret Shift_L { action= SetMods(modifiers=Shift); };
    interpret Shift_R { action= SetMods(modifiers=Shift); };
    interpret Control_L { action= SetMods(modifiers=Control); };
    interpret Control_R { action= SetMods(modifiers=Control); };
    interpret Alt_L { action= SetMods(modifiers=Mod1); };
    interpret Super_L { action= SetMods(modifiers=Mod4); };
    interpret Caps_Lock { action= LockMods(modifiers=Lock); };
};
xkb_symbols "us" {
    key <ESC>  { [ Escape ] };
    key <AE01> { [ 1, exclam ] };
    key <AE02> { [ 2, at ] };
    key <AE03> { [ 3, numbersign ] };
    key <AE04> { [ 4, dollar ] };
    key <AE05> { [ 5, percent ] };
    key <AE06> { [ 6, asciicircum ] };
    key <AE07> { [ 7, ampersand ] };
    key <AE08> { [ 8, asterisk ] };
    key <AE09> { [ 9, parenleft ] };
    key <AE10> { [ 0, parenright ] };
    key <AE11> { [ minus, underscore ] };
    key <AE12> { [ equal, plus ] };
    key <BKSP> { [ BackSpace ] };
    key <TAB>  { [ Tab, ISO_Left_Tab ] };
    key <AD01> { [ q, Q ] }; key <AD02> { [ w, W ] }; key <AD03> { [ e, E ] };
    key <AD04> { [ r, R ] }; key <AD05> { [ t, T ] }; key <AD06> { [ y, Y ] };
    key <AD07> { [ u, U ] }; key <AD08> { [ i, I ] }; key <AD09> { [ o, O ] };
    key <AD10> { [ p, P ] }; key <AD11> { [ bracketleft, braceleft ] };
    key <AD12> { [ bracketright, braceright ] }; key <RTRN> { [ Return ] };
    key <LCTL> { [ Control_L ] };
    key <AC01> { [ a, A ] }; key <AC02> { [ s, S ] }; key <AC03> { [ d, D ] };
    key <AC04> { [ f, F ] }; key <AC05> { [ g, G ] }; key <AC06> { [ h, H ] };
    key <AC07> { [ j, J ] }; key <AC08> { [ k, K ] }; key <AC09> { [ l, L ] };
    key <AC10> { [ semicolon, colon ] }; key <AC11> { [ apostrophe, quotedbl ] };
    key <TLDE> { [ grave, asciitilde ] }; key <LFSH> { [ Shift_L ] };
    key <BKSL> { [ backslash, bar ] };
    key <AB01> { [ z, Z ] }; key <AB02> { [ x, X ] }; key <AB03> { [ c, C ] };
    key <AB04> { [ v, V ] }; key <AB05> { [ b, B ] }; key <AB06> { [ n, N ] };
    key <AB07> { [ m, M ] }; key <AB08> { [ comma, less ] };
    key <AB09> { [ period, greater ] }; key <AB10> { [ slash, question ] };
    key <RTSH> { [ Shift_R ] }; key <LALT> { [ Alt_L ] }; key <SPCE> { [ space ] };
    key <CAPS> { [ Caps_Lock ] };
    key <FK01> { [ F1 ] }; key <FK02> { [ F2 ] }; key <FK03> { [ F3 ] };
    key <FK04> { [ F4 ] }; key <FK05> { [ F5 ] }; key <FK06> { [ F6 ] };
    key <FK07> { [ F7 ] }; key <FK08> { [ F8 ] }; key <FK09> { [ F9 ] };
    key <FK10> { [ F10 ] }; key <FK11> { [ F11 ] }; key <FK12> { [ F12 ] };
    key <KPEN> { [ KP_Enter ] }; key <RCTL> { [ Control_R ] };
    key <HOME> { [ Home ] }; key <UP> { [ Up ] }; key <PGUP> { [ Prior ] };
    key <LEFT> { [ Left ] }; key <RGHT> { [ Right ] }; key <END> { [ End ] };
    key <DOWN> { [ Down ] }; key <PGDN> { [ Next ] }; key <INS> { [ Insert ] };
    key <DELE> { [ Delete ] }; key <LWIN> { [ Super_L ] };
    modifier_map Shift { <LFSH>, <RTSH> };
    modifier_map Lock { <CAPS> };
    modifier_map Control { <LCTL>, <RCTL> };
    modifier_map Mod1 { <LALT> };
    modifier_map Mod4 { <LWIN> };
};
};
"""


def wl_string(s: str) -> bytes:
    raw = s.encode("utf-8") + b"\x00"
    pad = (4 - (len(raw) % 4)) % 4
    return struct.pack("<I", len(raw)) + raw + (b"\x00" * pad)


def wl_msg(obj_id: int, opcode: int, payload: bytes = b"") -> bytes:
    size = 8 + len(payload)
    return struct.pack("<II", obj_id, (size << 16) | opcode) + payload


def wl_fixed(val: float) -> int:
    return int(round(val * 256.0))


def wl_now_ms() -> int:
    return int(time.monotonic() * 1000) & 0xFFFFFFFF


def wl_send_with_fd(sock: socket.socket, msg: bytes, fd: int) -> None:
    sock.sendmsg([msg], [(socket.SOL_SOCKET, socket.SCM_RIGHTS, struct.pack("i", fd))])


def wl_parse_messages(buf: bytes) -> tuple[list[tuple[int, int, bytes]], bytes]:
    """Parse complete Wayland wire messages; return (messages, trailing_incomplete_bytes)."""
    msgs = []
    pos = 0
    n = len(buf)
    while pos + 8 <= n:
        obj_id, word = struct.unpack_from("<II", buf, pos)
        size = word >> 16
        op = word & 0xFFFF
        if size < 8 or pos + size > n:
            break
        msgs.append((obj_id, op, buf[pos + 8 : pos + size]))
        pos += size
    return msgs, buf[pos:]


def wl_parse_globals(buf: bytes) -> list[tuple[int, str, int]]:
    out = []
    msgs, _ = wl_parse_messages(buf)
    for obj_id, op, payload in msgs:
        if obj_id == 2 and op == 0 and len(payload) >= 8:
            name, slen = struct.unpack_from("<II", payload, 0)
            if 1 <= slen <= len(payload) - 8:
                iface = payload[8 : 8 + slen - 1].decode("utf-8", "ignore")
                pad = (4 - (slen % 4)) % 4
                ver_off = 8 + slen + pad
                if ver_off + 4 <= len(payload):
                    ver = struct.unpack_from("<I", payload, ver_off)[0]
                    out.append((name, iface, ver))
    return out


def resolve_wayland_socket(runtime_dir: str, wayland_display: str) -> str:
    if not wayland_display:
        raise RuntimeError("WAYLAND_DISPLAY is not set")
    if os.path.isabs(wayland_display):
        return wayland_display
    if not runtime_dir:
        raise RuntimeError("XDG_RUNTIME_DIR is not set")
    return os.path.join(runtime_dir, wayland_display)


def cubic_ease_out_path(x0: int, y0: int, x1: int, y1: int, steps: int = 6) -> list[tuple[int, int]]:
    """Generate a 60fps cubic ease-out interpolation path from (x0, y0) to (x1, y1)."""
    dx = int(x1) - int(x0)
    dy = int(y1) - int(y0)
    n = max(1, int(steps))
    if n <= 1 or (dx * dx + dy * dy) < 64:
        return [(int(x1), int(y1))]
    pts: list[tuple[int, int]] = []
    for i in range(1, n + 1):
        t = i / float(n)
        ease = 1.0 - (1.0 - t) ** 3
        px = int(round(x0 + dx * ease))
        py = int(round(y0 + dy * ease))
        if not pts or pts[-1] != (px, py):
            pts.append((px, py))
    if not pts or pts[-1] != (int(x1), int(y1)):
        pts.append((int(x1), int(y1)))
    return pts


# ---------- Zero-copy double-buffered 60fps raw SHM frame ring ----------

SHM_MAGIC = b"OMASHM01"
SHM_HEADER_STRUCT = struct.Struct("<8sQIIIIIIIQiiI")  # 64 bytes exact
SHM_HEADER_SIZE = SHM_HEADER_STRUCT.size  # 64
SHM_CURSOR_STRUCT = struct.Struct("<ii")
SHM_CURSOR_OFFSET = 52  # byte offset of (cursor_x, cursor_y) inside header


class ShmFrameWriter:
    """Double-buffered raw BGRA/RGBX file-backed mmap frame ring for locked 60fps viewers."""

    def __init__(self, path: str, width: int, height: int, stride: int, shm_format: int) -> None:
        self.path = path
        self.width = int(width)
        self.height = int(height)
        self.stride = int(stride)
        self.shm_format = int(shm_format)
        self.slot_bytes = self.stride * self.height
        self.total_bytes = SHM_HEADER_SIZE + self.slot_bytes * 2
        self._lock = threading.Lock()
        self._seq = 0
        self._active_idx = 0
        self._cursor_x = -1
        self._cursor_y = -1
        self._flags = 0

        os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
        self._fd = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
        os.ftruncate(self._fd, self.total_bytes)
        self._mm = mmap.mmap(self._fd, self.total_bytes, mmap.MAP_SHARED, mmap.PROT_READ | mmap.PROT_WRITE)
        self._write_header_locked(int(time.time() * 1000))

    def _write_header_locked(self, ts_ms: int) -> None:
        SHM_HEADER_STRUCT.pack_into(
            self._mm,
            0,
            SHM_MAGIC,
            self._seq,
            self._active_idx,
            self.width,
            self.height,
            self.stride,
            self.shm_format,
            self.slot_bytes,
            self._flags,
            int(ts_ms),
            self._cursor_x,
            self._cursor_y,
            0,
        )

    def write_frame(self, raw: bytes | bytearray | memoryview, ts_ms: int | None = None) -> int:
        """Write raw pixel buffer into inactive slot, then atomically flip active_idx & increment seq."""
        with self._lock:
            if self._mm is None:
                return self._seq
            next_idx = 1 - self._active_idx
            off = SHM_HEADER_SIZE + next_idx * self.slot_bytes
            n = min(len(raw), self.slot_bytes)
            self._mm[off : off + n] = raw[:n]
            self._active_idx = next_idx
            self._seq += 1
            self._write_header_locked(int(time.time() * 1000) if ts_ms is None else int(ts_ms))
            return self._seq

    def watched(self) -> bool:
        """Whether anybody still has the frames open."""
        try:
            fcntl.flock(self._fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            fcntl.flock(self._fd, fcntl.LOCK_UN)
        except OSError:
            return True
        # Nobody took the lock, but a viewer of another make may read the file without one
        want, me = os.path.realpath(self.path), str(os.getpid())
        for pid in filter(str.isdigit, os.listdir("/proc")):
            if pid == me:
                continue
            try:
                with open(f"/proc/{pid}/maps", encoding="utf-8", errors="replace") as fh:
                    if want in fh.read():
                        return True
            except OSError:
                continue
        return False

    def update_cursor(self, x: int, y: int) -> None:
        """Update live 60fps cursor coordinates in-place (<0.01 ms, zero pixel copy)."""
        with self._lock:
            if self._mm is None:
                return
            self._cursor_x = int(x)
            self._cursor_y = int(y)
            SHM_CURSOR_STRUCT.pack_into(self._mm, SHM_CURSOR_OFFSET, self._cursor_x, self._cursor_y)

    def update_flags(self, flags: int) -> None:
        with self._lock:
            if self._mm is None:
                return
            self._flags = int(flags)
            self._write_header_locked(int(time.time() * 1000))

    def close(self, unlink: bool = False) -> None:
        with self._lock:
            if self._mm is not None:
                try:
                    self._mm.close()
                except Exception:
                    pass
                self._mm = None
            if self._fd >= 0:
                try:
                    os.close(self._fd)
                except OSError:
                    pass
                self._fd = -1
        if unlink and os.path.exists(self.path):
            try:
                os.unlink(self.path)
            except OSError:
                pass


class ShmFrameReader:
    """Zero-copy read-only mmap reader for 60fps GTK4/Cairo viewers (<0.2ms per frame)."""

    def __init__(self, path: str) -> None:
        self.path = path
        self._fd = -1
        self._mm: mmap.mmap | None = None
        self._size = 0
        self._ino = 0
        self._last_seq = 0
        self._open_map()

    def _open_map(self) -> None:
        if self._mm is not None:
            try:
                self._mm.close()
            except Exception:
                pass
            self._mm = None
        if self._fd >= 0:
            try:
                os.close(self._fd)
            except OSError:
                pass
            self._fd = -1
        fd = os.open(self.path, os.O_RDONLY)
        st = os.fstat(fd)
        if st.st_size < SHM_HEADER_SIZE:
            os.close(fd)
            raise ValueError(f"SHM file too small: {self.path}")
        try:
            fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)  # tells the writer that somebody looks; gone with this process
        except OSError:
            pass
        self._fd = fd
        self._size = st.st_size
        self._ino = st.st_ino
        self._mm = mmap.mmap(self._fd, self._size, mmap.MAP_SHARED, mmap.PROT_READ)

    def _maybe_remap(self) -> None:
        try:
            st = os.stat(self.path)
        except OSError:
            return
        if st.st_size >= SHM_HEADER_SIZE and (st.st_size != self._size or st.st_ino != self._ino):
            self._open_map()
            self._last_seq = 0

    def read_header(self) -> dict | None:
        if self._mm is None:
            return None
        self._maybe_remap()
        magic, seq, active_idx, w, h, stride, fmt, slot_bytes, flags, ts_ms, cx, cy, _ = SHM_HEADER_STRUCT.unpack_from(self._mm, 0)
        if magic != SHM_MAGIC or w <= 0 or h <= 0 or slot_bytes <= 0:
            return None
        return {
            "seq": seq,
            "active_idx": active_idx,
            "width": w,
            "height": h,
            "stride": stride,
            "shm_format": fmt,
            "slot_bytes": slot_bytes,
            "flags": flags,
            "ts_ms": ts_ms,
            "cursor_x": cx,
            "cursor_y": cy,
        }

    def read_frame_if_new(self) -> tuple[dict, bytearray] | None:
        """Return (header, bgra_bytearray) only if seq advanced, else None (<0.01ms idle check)."""
        hdr = self.read_header()
        if hdr is None or hdr["seq"] == 0 or hdr["seq"] == self._last_seq:
            return None
        return self._read_frame_from_header(hdr)

    def read_frame_once(self) -> tuple[dict, bytearray] | None:
        """Read the current published SHM frame immediately regardless of prior seq (<0.3ms)."""
        hdr = self.read_header()
        if hdr is None or hdr["seq"] == 0:
            return None
        return self._read_frame_from_header(hdr)

    def _read_frame_from_header(self, hdr: dict) -> tuple[dict, bytearray] | None:
        off = SHM_HEADER_SIZE + (hdr["active_idx"] & 1) * hdr["slot_bytes"]
        end = off + hdr["slot_bytes"]
        if end > self._size:
            self._maybe_remap()
            if end > self._size:
                return None
        with memoryview(self._mm) as whole, whole[off:end] as part:
            buf = bytearray(part)  # the reader's own: a viewer draws from it while the next frame comes
        self._last_seq = hdr["seq"]
        # If format is RGBX/ABGR8888 (R,G,B,X), swap R and B for Cairo FORMAT_RGB24 (BGRX)
        if hdr["shm_format"] in (DRM_FORMAT_XBGR8888, DRM_FORMAT_ABGR8888):
            buf[0::4], buf[2::4] = buf[2::4], buf[0::4]
        return hdr, buf

    def close(self) -> None:
        if self._mm is not None:
            try:
                self._mm.close()
            except Exception:
                pass
            self._mm = None
        if self._fd >= 0:
            try:
                os.close(self._fd)
            except OSError:
                pass
            self._fd = -1


def shm_frame_signature(buf: bytearray | bytes | memoryview, width: int, height: int, stride: int, cols: int = 16, rows: int = 12) -> bytes:
    """Fast <0.1ms 16x12 RGB grid fingerprint of a BGRA/BGRX SHM frame for frame-diff settle detection."""
    if not buf or width <= 0 or height <= 0 or stride <= 0:
        return b""
    n_bytes = len(buf)
    out = bytearray(cols * rows * 3)
    idx = 0
    for r in range(rows):
        y = min(height - 1, int((r + 0.5) * height / rows))
        row_off = y * stride
        for c in range(cols):
            x = min(width - 1, int((c + 0.5) * width / cols))
            off = row_off + x * 4
            if off + 2 < n_bytes:
                out[idx] = buf[off]
                out[idx + 1] = buf[off + 1]
                out[idx + 2] = buf[off + 2]
            idx += 3
    return bytes(out)


def frame_sig_diff(sig_a: bytes, sig_b: bytes) -> float:
    """Mean normalized channel delta (0.0..1.0) between two equal-length SHM frame signatures."""
    if not sig_a or not sig_b or len(sig_a) != len(sig_b):
        return 1.0
    total = 0
    for a, b in zip(sig_a, sig_b):
        d = a - b
        total += -d if d < 0 else d
    return total / (255.0 * len(sig_a))


def read_shm_signature(shm_path: str) -> bytes:
    """Read one current SHM frame signature in <0.4ms, or return b'' if unavailable."""
    if not shm_path or not os.path.isfile(shm_path):
        return b""
    reader = ShmFrameReader(shm_path)
    try:
        got = reader.read_frame_once()
        if got is None:
            return b""
        hdr, buf = got
        return shm_frame_signature(buf, int(hdr["width"]), int(hdr["height"]), int(hdr["stride"]))
    except Exception:
        return b""
    finally:
        reader.close()


def capture_shm_jpeg(shm_path: str, out_path: str, max_width: int = 448, quality: int = 72) -> bool:
    """Encode the current zero-copy SHM ring frame directly to a compact JPEG (~3ms, zero IPC/lock wait)."""
    if not shm_path or not out_path or not os.path.isfile(shm_path):
        return False
    reader = ShmFrameReader(shm_path)
    try:
        got = reader.read_frame_once()
        if got is None:
            return False
        hdr, buf = got
        w, h, stride = int(hdr["width"]), int(hdr["height"]), int(hdr["stride"])
        if w <= 0 or h <= 0 or len(buf) < h * stride:
            return False
        from PIL import Image
        im = Image.frombuffer("RGB", (w, h), buf, "raw", "BGRX", stride, 1)
        if im.mode != "RGB":  # some Pillow versions keep RGBX as it is
            im = im.convert("RGB")
        if max_width > 0 and w > max_width:
            nh = max(28, int(round(h * (max_width / float(w)))))
            im = im.resize((max_width, nh), Image.Resampling.BILINEAR)
        im.save(out_path, format="JPEG", quality=max(40, min(92, int(quality))))
        return True
    except Exception:
        return False
    finally:
        reader.close()


def wait_shm_settle(
    shm_path: str,
    baseline_sig: bytes | None = None,
    quiet_ms: float = 120.0,
    max_wait_s: float = 1.5,
    no_change_timeout_s: float = 0.36,
    poll_ms: float = 25.0,
    change_threshold: float = 0.004,
    settle_threshold: float = 0.0025,
    cancel_event: threading.Event | None = None,
) -> dict:
    """Wait via zero-copy SHM ring until the viewport paints and settles (~120ms quiet, capped at max_wait_s).

    Returns immediately when no SHM file exists (short fallback sleep) or early if no paint begins within
    `no_change_timeout_s`, eliminating fixed 0.8-1.5s pauses between actions.
    """
    t0 = time.monotonic()
    if not shm_path or not os.path.isfile(shm_path):
        fallback_s = min(0.08, max(0.0, max_wait_s))
        if cancel_event is not None:
            cancel_event.wait(timeout=fallback_s)
        else:
            time.sleep(fallback_s)
        return {
            "settled": True,
            "changed": True,
            "shm": False,
            "waited_ms": round((time.monotonic() - t0) * 1000.0, 2),
            "sig": b"",
            "max_delta": 0.0,
        }

    reader = ShmFrameReader(shm_path)
    try:
        base = baseline_sig or b""
        prev = base
        if not base:
            got0 = reader.read_frame_once()
            if got0 is not None:
                hdr0, buf0 = got0
                base = shm_frame_signature(buf0, int(hdr0["width"]), int(hdr0["height"]), int(hdr0["stride"]))
                prev = base
        saw_change = False
        max_delta = 0.0
        last_change_t = t0
        deadline = t0 + max(0.05, float(max_wait_s))
        no_change_deadline = t0 + max(0.08, min(float(max_wait_s), float(no_change_timeout_s)))
        poll_s = max(0.01, float(poll_ms) / 1000.0)
        quiet_s = max(0.03, float(quiet_ms) / 1000.0)

        while True:
            now = time.monotonic()
            if cancel_event is not None and cancel_event.is_set():
                return {
                    "settled": False,
                    "cancelled": True,
                    "changed": saw_change,
                    "shm": True,
                    "waited_ms": round((now - t0) * 1000.0, 2),
                    "sig": prev,
                    "max_delta": round(max_delta, 5),
                }
            got = reader.read_frame_if_new()
            if got is not None:
                hdr, buf = got
                cur = shm_frame_signature(buf, int(hdr["width"]), int(hdr["height"]), int(hdr["stride"]))
                if cur:
                    if not base:
                        base = cur
                        prev = cur
                    else:
                        d_base = frame_sig_diff(base, cur)
                        d_prev = frame_sig_diff(prev, cur)
                        if d_base > max_delta:
                            max_delta = d_base
                        if d_base >= change_threshold:
                            if not saw_change or d_prev >= settle_threshold:
                                saw_change = True
                                last_change_t = now
                        prev = cur
            if saw_change and (now - last_change_t) >= quiet_s:
                return {
                    "settled": True,
                    "changed": True,
                    "shm": True,
                    "waited_ms": round((now - t0) * 1000.0, 2),
                    "sig": prev,
                    "max_delta": round(max_delta, 5),
                }
            if not saw_change and now >= no_change_deadline:
                return {
                    "settled": True,
                    "changed": False,
                    "shm": True,
                    "waited_ms": round((now - t0) * 1000.0, 2),
                    "sig": prev,
                    "max_delta": round(max_delta, 5),
                }
            if now >= deadline:
                return {
                    "settled": False,
                    "changed": saw_change,
                    "shm": True,
                    "waited_ms": round((now - t0) * 1000.0, 2),
                    "sig": prev,
                    "max_delta": round(max_delta, 5),
                }
            if cancel_event is not None:
                if cancel_event.wait(timeout=poll_s):
                    continue
            else:
                time.sleep(poll_s)
    finally:
        reader.close()


def _create_memfd(name: str, data: bytes | None = None, size: int = 0) -> int:
    fd = os.memfd_create(name, os.MFD_CLOEXEC)
    if data is not None:
        os.write(fd, data)
        os.lseek(fd, 0, os.SEEK_SET)
    elif size > 0:
        os.ftruncate(fd, size)
    return fd


def resolve_shm_path(target: str, sock_path: str | None = None) -> str:
    """Resolve the deterministic zero-copy SHM ring path for a daemon target."""
    if sock_path:
        base_dir = os.path.dirname(os.path.abspath(sock_path))
    else:
        rt = os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}"
        base_dir = os.path.join(rt, "oma-use")
    safe = "".join(c if c.isalnum() or c in "-_" else "_" for c in str(target or ""))
    return os.path.join(base_dir, "shm", f"{safe}.shm")


def smooth_scroll_ticks(notches: int, ticks: int | None = None) -> list[tuple[float, int]]:
    """Return ease-out cubic micro-tick `(delta_px, delta_discrete)` pairs totaling `15.0 * notches` px."""
    count = abs(int(notches))
    if count <= 0:
        return []
    step = 1 if notches > 0 else -1
    n_ticks = max(6, min(10, count * 2)) if ticks is None else max(1, int(ticks))
    total_px = 15.0 * count * step
    emitted_px = 0.0
    emitted_disc = 0
    out: list[tuple[float, int]] = []
    for i in range(1, n_ticks + 1):
        frac = i / float(n_ticks)
        eased = 1.0 - (1.0 - frac) ** 3
        target_px = total_px * eased
        delta_px = target_px - emitted_px
        emitted_px = target_px
        target_disc = int(round(count * eased))
        delta_disc = target_disc - emitted_disc
        emitted_disc = target_disc
        out.append((delta_px, step * delta_disc if delta_disc > 0 else 0))
    return out


_CACHED_SYSTEM_XKB: bytes | None = None


def _resolve_xkb_keymap_bytes() -> bytes:
    """Return a full, Xwayland-safe US XKB v1 keymap (cached once per process).

    Pushing the stripped `_MINIMAL_US_XKB` onto a live compositor with Xwayland
    attached can crash Xwayland's XKB parser (`SIGSEGV`). Using `xkbcli` +
    `xkbcomp -xkb` produces a complete `<=255`-keycode keymap that Xwayland
    accepts cleanly, with `_MINIMAL_US_XKB` kept as a zero-dep fallback.
    """
    global _CACHED_SYSTEM_XKB
    if _CACHED_SYSTEM_XKB is not None:
        return _CACHED_SYSTEM_XKB
    try:
        if shutil.which("xkbcli") and shutil.which("xkbcomp"):
            raw = subprocess.check_output(
                ["xkbcli", "compile-keymap", "--layout", "us"],
                stderr=subprocess.DEVNULL,
                timeout=3.0,
            )
            cp = subprocess.run(
                ["xkbcomp", "-xkb", "-", "-"],
                input=raw,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                timeout=3.0,
                check=False,
            )
            if cp.returncode == 0 and len(cp.stdout) > 4096 and b"xkb_keymap" in cp.stdout[:64]:
                _CACHED_SYSTEM_XKB = cp.stdout + b"\x00"
                return _CACHED_SYSTEM_XKB
    except Exception:
        pass
    _CACHED_SYSTEM_XKB = _MINIMAL_US_XKB.encode("utf-8") + b"\x00"
    return _CACHED_SYSTEM_XKB


class WaylandVirtualInput:
    """Persistent Wayland virtual pointer + virtual keyboard over one AF_UNIX socket."""

    def __init__(self, sock_path: str, env: dict[str, str] | None = None) -> None:
        self.sock_path = sock_path
        self.env = dict(env or {})
        self._lock = threading.RLock()
        self._sock: socket.socket | None = None
        self._next_id = 4
        self._vp_id: int | None = None
        self._vk_id: int | None = None
        self._held_buttons: set[int] = set()
        self._held_keys: set[int] = set()
        self._held_mods: int = 0
        self._cursor_x: int | None = None
        self._cursor_y: int | None = None
        self._connected = False
        self.has_virtual_pointer = False
        self.has_virtual_keyboard = False

    def _alloc_id(self) -> int:
        oid = self._next_id
        self._next_id += 1
        return oid

    def _roundtrip(self, timeout: float = 0.4) -> None:
        assert self._sock is not None
        cb_id = self._alloc_id()
        self._sock.sendall(wl_msg(1, 0, struct.pack("<I", cb_id)))
        deadline = time.monotonic() + timeout
        buf = b""
        while time.monotonic() < deadline:
            rem = max(0.01, deadline - time.monotonic())
            r, _, _ = select.select([self._sock], [], [], rem)
            if not r:
                break
            chunk = self._sock.recv(8192)
            if not chunk:
                raise OSError("Wayland display disconnected")
            buf += chunk
            msgs, buf = wl_parse_messages(buf)
            for oid, op, _ in msgs:
                if oid == cb_id and op == 0:
                    return

    def connect(self) -> None:
        with self._lock:
            if self._connected and self._sock is not None:
                return
            self.close()
            s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            s.connect(self.sock_path)
            s.settimeout(1.5)
            # wl_display(1)::get_registry(1)->2, sync(0)->3
            s.sendall(wl_msg(1, 1, struct.pack("<I", 2)) + wl_msg(1, 0, struct.pack("<I", 3)))
            buf = b""
            done = False
            deadline = time.monotonic() + 1.5
            while not done and time.monotonic() < deadline:
                r, _, _ = select.select([s], [], [], max(0.02, deadline - time.monotonic()))
                if not r:
                    break
                chunk = s.recv(16384)
                if not chunk:
                    break
                buf += chunk
                msgs, _ = wl_parse_messages(buf)
                for oid, op, _ in msgs:
                    if oid == 3 and op == 0:
                        done = True
                        break
            globs = wl_parse_globals(buf)
            self._sock = s
            self._next_id = 4

            seat_g = next(((n, v) for n, i, v in globs if i == "wl_seat"), None)
            vp_g = next(((n, v) for n, i, v in globs if i == "zwlr_virtual_pointer_manager_v1"), None)
            vk_g = next(((n, v) for n, i, v in globs if i == "zwp_virtual_keyboard_manager_v1"), None)

            seat_id = 0
            if seat_g:
                seat_id = self._alloc_id()
                bind_seat = struct.pack("<I", seat_g[0]) + wl_string("wl_seat") + struct.pack("<II", min(seat_g[1], 7), seat_id)
                s.sendall(wl_msg(2, 0, bind_seat))

            if vp_g:
                mgr_id = self._alloc_id()
                vp_id = self._alloc_id()
                bind_vp = (
                    struct.pack("<I", vp_g[0])
                    + wl_string("zwlr_virtual_pointer_manager_v1")
                    + struct.pack("<II", min(vp_g[1], 2), mgr_id)
                )
                # create_virtual_pointer(seat=0, id=vp_id)
                s.sendall(wl_msg(2, 0, bind_vp) + wl_msg(mgr_id, 0, struct.pack("<II", 0, vp_id)))
                self._vp_id = vp_id
                self.has_virtual_pointer = True

            if vk_g and seat_id:
                mgr_id = self._alloc_id()
                vk_id = self._alloc_id()
                bind_vk = (
                    struct.pack("<I", vk_g[0])
                    + wl_string("zwp_virtual_keyboard_manager_v1")
                    + struct.pack("<II", min(vk_g[1], 1), mgr_id)
                )
                # create_virtual_keyboard(seat=seat_id, id=vk_id)
                s.sendall(wl_msg(2, 0, bind_vk) + wl_msg(mgr_id, 0, struct.pack("<II", seat_id, vk_id)))
                km_bytes = _resolve_xkb_keymap_bytes()
                fd = _create_memfd("oma-used-keymap", data=km_bytes)
                try:
                    # keymap(op=0): format=1 (XKB_V1), size=len (fd via SCM_RIGHTS)
                    wl_send_with_fd(s, wl_msg(vk_id, 0, struct.pack("<II", 1, len(km_bytes))), fd)
                finally:
                    os.close(fd)
                self._vk_id = vk_id
                self.has_virtual_keyboard = True

            self._roundtrip(timeout=0.5)
            self._connected = True

    def close(self) -> None:
        with self._lock:
            self._connected = False
            self._vp_id = None
            self._vk_id = None
            self._held_buttons.clear()
            self._held_keys.clear()
            self._held_mods = 0
            if self._sock is not None:
                try:
                    self._sock.close()
                except OSError:
                    pass
                self._sock = None

    def _ensure(self) -> None:
        if not self._connected or self._sock is None:
            self.connect()

    def _vp_motion_abs(self, x: int, y: int, width: int, height: int) -> bytes:
        assert self._vp_id is not None
        return wl_msg(self._vp_id, 1, struct.pack("<IIIII", wl_now_ms(), max(0, x), max(0, y), max(1, width), max(1, height)))

    def _vp_button(self, code: int, pressed: bool) -> bytes:
        assert self._vp_id is not None
        if pressed:
            self._held_buttons.add(code)
        else:
            self._held_buttons.discard(code)
        return wl_msg(self._vp_id, 2, struct.pack("<III", wl_now_ms(), code, 1 if pressed else 0))

    def _vp_frame(self) -> bytes:
        assert self._vp_id is not None
        return wl_msg(self._vp_id, 4)

    def _vk_key(self, code: int, pressed: bool) -> bytes:
        assert self._vk_id is not None
        if pressed:
            self._held_keys.add(code)
        else:
            self._held_keys.discard(code)
        return wl_msg(self._vk_id, 1, struct.pack("<III", wl_now_ms(), code, 1 if pressed else 0))

    def _vk_mods(self, depressed: int) -> bytes:
        assert self._vk_id is not None
        self._held_mods = depressed
        return wl_msg(self._vk_id, 2, struct.pack("<IIII", depressed, 0, 0, 0))

    def move(
        self,
        x: int,
        y: int,
        width: int,
        height: int,
        smooth: bool = False,
        duration_ms: float = 80.0,
        steps: int = 6,
        on_step=None,
        cancel_check=None,
    ) -> list[tuple[int, int]]:
        if smooth:
            return self.smooth_move(
                x, y, width, height,
                duration_ms=duration_ms,
                steps=steps,
                on_step=on_step,
                cancel_check=cancel_check,
            )
        with self._lock:
            self._ensure()
            if not self._vp_id:
                raise RuntimeError("zwlr_virtual_pointer_v1 unavailable")
            assert self._sock is not None
            self._sock.sendall(self._vp_motion_abs(x, y, width, height) + self._vp_frame())
            self._roundtrip()
            self._cursor_x, self._cursor_y = int(x), int(y)
        if on_step is not None:
            try:
                on_step(int(x), int(y))
            except Exception:
                pass
        return [(int(x), int(y))]

    def smooth_move(
        self,
        x: int,
        y: int,
        width: int,
        height: int,
        duration_ms: float = 80.0,
        steps: int = 6,
        on_step=None,
        cancel_check=None,
    ) -> list[tuple[int, int]]:
        """60fps cubic ease-out pointer glide (~70-90ms across 5-6 steps) so cursor motion is fluid."""
        tx, ty = int(x), int(y)
        with self._lock:
            self._ensure()
            if not self._vp_id:
                raise RuntimeError("zwlr_virtual_pointer_v1 unavailable")
            assert self._sock is not None
            sx = self._cursor_x
            sy = self._cursor_y
            if sx is None or sy is None:
                sx = max(0, min(width - 1, width // 2))
                sy = max(0, min(height - 1, height // 2))
            path = cubic_ease_out_path(sx, sy, tx, ty, steps=steps)
            step_sleep = max(0.0, (float(duration_ms) / 1000.0) / float(max(1, len(path))))
            visited: list[tuple[int, int]] = []
            for idx, (px, py) in enumerate(path):
                if cancel_check and cancel_check():
                    break
                self._sock.sendall(self._vp_motion_abs(px, py, width, height) + self._vp_frame())
                self._cursor_x, self._cursor_y = px, py
                visited.append((px, py))
                if on_step is not None:
                    try:
                        on_step(px, py)
                    except Exception:
                        pass
                if idx + 1 < len(path) and step_sleep > 0:
                    time.sleep(step_sleep)
            self._roundtrip()
            return visited

    def click(
        self,
        x: int,
        y: int,
        width: int,
        height: int,
        button: str = "left",
        double: bool = False,
        smooth: bool = False,
        duration_ms: float = 80.0,
        steps: int = 6,
        on_step=None,
        cancel_check=None,
    ) -> None:
        code = BTN_CODES.get(button, BTN_CODES["left"])
        with self._lock:
            self._ensure()
            if not self._vp_id:
                raise RuntimeError("zwlr_virtual_pointer_v1 unavailable")
            assert self._sock is not None
            if smooth:
                self.smooth_move(
                    x, y, width, height,
                    duration_ms=duration_ms,
                    steps=steps,
                    on_step=on_step,
                    cancel_check=cancel_check,
                )
                if cancel_check and cancel_check():
                    return
            else:
                self._sock.sendall(
                    self._vp_motion_abs(max(0, x - 1), y, width, height)
                    + self._vp_frame()
                    + self._vp_motion_abs(x, y, width, height)
                    + self._vp_frame()
                )
                self._roundtrip()
                self._cursor_x, self._cursor_y = int(x), int(y)
                if on_step is not None:
                    try:
                        on_step(int(x), int(y))
                    except Exception:
                        pass
            reps = 2 if double else 1
            for i in range(reps):
                self._sock.sendall(self._vp_button(code, True) + self._vp_frame())
                time.sleep(0.015)
                self._sock.sendall(self._vp_button(code, False) + self._vp_frame())
                self._roundtrip()
                if i + 1 < reps:
                    time.sleep(0.04)

    def scroll(
        self,
        notches: int,
        x: int | None = None,
        y: int | None = None,
        width: int = 1920,
        height: int = 1080,
        smooth: bool = True,
        duration_ms: float = 200.0,
        on_step=None,
        cancel_check=None,
    ) -> None:
        with self._lock:
            self._ensure()
            if not self._vp_id:
                raise RuntimeError("zwlr_virtual_pointer_v1 unavailable")
            assert self._sock is not None
            if x is not None and y is not None:
                need_move = (
                    self._cursor_x is None
                    or self._cursor_y is None
                    or abs(int(self._cursor_x) - int(x)) > 120
                    or abs(int(self._cursor_y) - int(y)) > 120
                )
                if smooth and need_move:
                    self.smooth_move(int(x), int(y), width, height, duration_ms=45.0, steps=4, on_step=on_step, cancel_check=cancel_check)
                    if cancel_check and cancel_check():
                        return
                elif need_move:
                    self._sock.sendall(self._vp_motion_abs(x, y, width, height) + self._vp_frame())
                    self._roundtrip()
                    self._cursor_x, self._cursor_y = int(x), int(y)
                    if on_step is not None:
                        try:
                            on_step(int(x), int(y))
                        except Exception:
                            pass
            count = abs(int(notches))
            if count <= 0:
                return
            step = 1 if notches > 0 else -1
            if not smooth or duration_ms <= 0:
                buf = bytearray()
                for _ in range(count):
                    t = wl_now_ms()
                    buf += wl_msg(self._vp_id, 5, struct.pack("<I", 0))
                    buf += wl_msg(self._vp_id, 7, struct.pack("<IIii", t, 0, wl_fixed(15.0 * step), step))
                    buf += self._vp_frame()
                self._sock.sendall(bytes(buf))
                self._roundtrip()
                return

            # Smooth ease-out micro-ticks so pages visibly scroll fluidly at 60fps
            schedule = smooth_scroll_ticks(notches, ticks=max(6, min(14, count * 2)))
            dur_s = max(0.09, min(0.40, float(duration_ms) / 1000.0))
            t_start = time.monotonic()
            n_ticks = len(schedule)
            for i, (delta_px, delta_disc) in enumerate(schedule, 1):
                if cancel_check and cancel_check():
                    break
                t_ms = wl_now_ms()
                pkt = bytearray()
                pkt += wl_msg(self._vp_id, 5, struct.pack("<I", 0))
                if delta_disc != 0:
                    pkt += wl_msg(self._vp_id, 7, struct.pack("<IIii", t_ms, 0, wl_fixed(delta_px), delta_disc))
                else:
                    # Smooth continuous axis micro-step (opcode 3 = axis in zwlr_virtual_pointer_v1)
                    pkt += wl_msg(self._vp_id, 3, struct.pack("<IIi", t_ms, 0, wl_fixed(delta_px)))
                pkt += self._vp_frame()
                self._sock.sendall(bytes(pkt))
                if i < n_ticks:
                    wait_s = (t_start + dur_s * (i / float(n_ticks))) - time.monotonic()
                    if wait_s > 0.002:
                        time.sleep(wait_s)
            self._roundtrip()

    def drag(
        self,
        x1: int,
        y1: int,
        x2: int,
        y2: int,
        width: int,
        height: int,
        steps: int = 10,
        button: str = "left",
        cancel_check=None,
    ) -> bool:
        code = BTN_CODES.get(button, BTN_CODES["left"])
        n = max(2, steps)
        with self._lock:
            self._ensure()
            if not self._vp_id:
                raise RuntimeError("zwlr_virtual_pointer_v1 unavailable")
            assert self._sock is not None
            self._sock.sendall(self._vp_motion_abs(x1, y1, width, height) + self._vp_frame())
            self._roundtrip()
            self._sock.sendall(self._vp_button(code, True) + self._vp_frame())
            self._roundtrip()
            try:
                for i in range(1, n + 1):
                    if cancel_check and cancel_check():
                        return False
                    xi = int(round(x1 + (x2 - x1) * (i / n)))
                    yi = int(round(y1 + (y2 - y1) * (i / n)))
                    self._sock.sendall(self._vp_motion_abs(xi, yi, width, height) + self._vp_frame())
                    time.sleep(0.012)
            finally:
                self._sock.sendall(self._vp_button(code, False) + self._vp_frame())
                self._roundtrip()
            return True

    def key(self, combo: str) -> None:
        """Send a key or chord like 'Return', 'ctrl+l', 'ctrl+shift+t' natively via zwp_virtual_keyboard_v1."""
        parts = [p.strip() for p in combo.split("+") if p.strip()]
        if not parts:
            return
        mods_mask = 0
        mod_codes: list[int] = []
        key_part = parts[-1]
        for mp in parts[:-1]:
            info = MOD_NAME_MAP.get(mp.lower())
            if info:
                mods_mask |= info[0]
                mod_codes.append(info[1])
        low = key_part.lower()
        code = SPECIAL_KEYS.get(low)
        if code is None and len(key_part) == 1 and key_part in ASCII_KEYMAP:
            code, needs_shift = ASCII_KEYMAP[key_part]
            if needs_shift and not (mods_mask & MOD_SHIFT):
                mods_mask |= MOD_SHIFT
                mod_codes.append(42)
        if code is None and low in MOD_NAME_MAP:
            code = MOD_NAME_MAP[low][1]

        with self._lock:
            self._ensure()
            if self._vk_id and code is not None:
                assert self._sock is not None
                buf = bytearray()
                for mc in mod_codes:
                    buf += self._vk_key(mc, True)
                if mods_mask:
                    buf += self._vk_mods(mods_mask)
                buf += self._vk_key(code, True)
                buf += self._vk_key(code, False)
                if mods_mask:
                    buf += self._vk_mods(0)
                for mc in reversed(mod_codes):
                    buf += self._vk_key(mc, False)
                self._sock.sendall(bytes(buf))
                self._roundtrip()
                return

        # Fallback to wtype for exotic keysyms
        if shutil.which("wtype"):
            cmd = ["wtype"]
            for mp in parts[:-1]:
                cmd += ["-M", mp.lower()]
            cmd += ["-k", key_part]
            for mp in reversed(parts[:-1]):
                cmd += ["-m", mp.lower()]
            run_env = dict(os.environ, **self.env)
            subprocess.run(cmd, env=run_env, check=False, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=3.0)

    def type_text(self, text: str, cancel_check=None, char_delay_ms: float = 0.0) -> bool:
        """Type text natively over persistent zwp_virtual_keyboard_v1 (<1ms ASCII, or smooth per-char stream), wtype fallback for non-ASCII."""
        if not text:
            return True
        delay_s = max(0.0, min(0.06, float(char_delay_ms or 0.0) / 1000.0))
        all_ascii = all(ch in ASCII_KEYMAP for ch in text)
        with self._lock:
            self._ensure()
            if self._vk_id and all_ascii:
                assert self._sock is not None
                # Stream 1 char at a time when char_delay_ms > 0 for visible 60fps typing; else 16-char bursts
                chunk_size = 1 if delay_s > 0.0 else 16
                cur_shift = False
                try:
                    for off in range(0, len(text), chunk_size):
                        if cancel_check and cancel_check():
                            return False
                        buf = bytearray()
                        for ch in text[off : off + chunk_size]:
                            code, need_shift = ASCII_KEYMAP[ch]
                            if need_shift != cur_shift:
                                buf += self._vk_key(42, need_shift)
                                buf += self._vk_mods(MOD_SHIFT if need_shift else 0)
                                cur_shift = need_shift
                            buf += self._vk_key(code, True)
                            buf += self._vk_key(code, False)
                        self._sock.sendall(bytes(buf))
                        self._roundtrip()
                        if delay_s > 0.0 and off + chunk_size < len(text):
                            time.sleep(delay_s)
                finally:
                    if cur_shift:
                        self._sock.sendall(self._vk_mods(0) + self._vk_key(42, False))
                        self._roundtrip()
                return True

        if shutil.which("wtype"):
            run_env = dict(os.environ, **self.env)
            subprocess.run(["wtype", "--", text], env=run_env, check=False, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5.0)
            return True
        raise RuntimeError("No virtual keyboard or wtype available for non-ASCII text")

    def release_all(self) -> dict:
        """Immediately release all held virtual buttons, keys, and modifiers (<1ms)."""
        t0 = time.monotonic()
        released_buttons: list[int] = []
        released_keys: list[int] = []
        released_mods = 0
        with self._lock:
            if not self._connected or self._sock is None:
                return {"released_buttons": [], "released_keys": [], "released_mods": 0, "latency_ms": 0.0}
            buf = bytearray()
            if self._vp_id and self._held_buttons:
                for b in list(self._held_buttons):
                    buf += self._vp_button(b, False)
                    released_buttons.append(b)
                buf += self._vp_frame()
            if self._vk_id:
                if self._held_mods:
                    released_mods = self._held_mods
                    buf += self._vk_mods(0)
                for k in list(self._held_keys):
                    buf += self._vk_key(k, False)
                    released_keys.append(k)
                # Always defensively clear common modifiers so no stuck state survives preemption
                if released_mods or released_keys:
                    for mc in (42, 54, 29, 97, 56, 125):
                        buf += wl_msg(self._vk_id, 1, struct.pack("<III", wl_now_ms(), mc, 0))
                    buf += wl_msg(self._vk_id, 2, struct.pack("<IIII", 0, 0, 0, 0))
            if buf:
                try:
                    self._sock.sendall(bytes(buf))
                    self._roundtrip(timeout=0.1)
                except OSError:
                    self.close()
        return {
            "released_buttons": released_buttons,
            "released_keys": released_keys,
            "released_mods": released_mods,
            "latency_ms": round((time.monotonic() - t0) * 1000.0, 3),
        }


# ---------- Fast <1ms thumbnail frame-diff & PNG encoding ----------

def compute_thumb_signature(
    buf: bytes | bytearray | memoryview,
    width: int,
    height: int,
    stride: int,
    bpp: int = 4,
    grid_w: int = 48,
    grid_h: int = 27,
) -> bytes:
    """Sub-millisecond strided luminance/RGB fingerprint directly from raw shm buffer."""
    raw = buf if isinstance(buf, (bytes, bytearray)) else bytes(buf)
    if width <= 0 or height <= 0 or stride < width * bpp or len(raw) < height * stride:
        return b""
    sx = max(1, width // grid_w)
    sy = max(1, height // grid_h)
    step = sx * bpp
    out = bytearray()
    for y in range(0, height, sy):
        row = y * stride
        row_end = row + width * bpp
        out.extend(raw[row : row_end : step])
        if bpp >= 3:
            out.extend(raw[row + 1 : row_end : step])
            out.extend(raw[row + 2 : row_end : step])
    return bytes(out)


def diff_signatures(sig_a: bytes, sig_b: bytes) -> float:
    """Normalized mean absolute difference in [0.0, 1.0]; <0.3ms for 48x27x3 signature."""
    if not sig_a or not sig_b or len(sig_a) != len(sig_b):
        return 1.0
    if sig_a == sig_b:
        return 0.0
    total = sum(abs(a - b) for a, b in zip(sig_a, sig_b))
    return total / (255.0 * len(sig_a))


def _encode_png_rows(rows, width: int, height: int) -> bytes:
    """Zero-dependency PNG encoder fallback when Pillow is absent. rows gives the RGB bytes of each line."""
    def chunk(tag: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(data, zlib.crc32(tag)) & 0xFFFFFFFF)

    squeeze, packed = zlib.compressobj(level=1), []
    for line in rows:
        packed.append(squeeze.compress(b"\0"))  # no filter
        packed.append(squeeze.compress(line))
    packed.append(squeeze.flush())
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0))
        + chunk(b"IDAT", b"".join(packed))
        + chunk(b"IEND", b"")
    )


def _encode_png_stdlib(rgb_bytes: bytes, width: int, height: int) -> bytes:
    mv, row = memoryview(rgb_bytes), width * 3
    return _encode_png_rows((mv[y * row : (y + 1) * row] for y in range(height)), width, height)


def save_raw_frame(
    raw: bytes,
    width: int,
    height: int,
    stride: int,
    shm_format: int,
    out_path: str,
    scale_width: int = 0,
    jpeg_quality: int = 80,
) -> dict:
    """Encode raw Wayland shm buffer (XRGB8888/ARGB8888/XBGR8888) to PNG or JPEG."""
    ext = os.path.splitext(out_path)[1].lower()
    os.makedirs(os.path.dirname(os.path.abspath(out_path)), exist_ok=True)
    try:
        from PIL import Image
        # Wayland little-endian XRGB8888 / ARGB8888 is BGRX in memory; XBGR8888 / ABGR8888 is RGBX.
        raw_mode = "RGBX" if shm_format in (DRM_FORMAT_XBGR8888, DRM_FORMAT_ABGR8888) else "BGRX"
        img = Image.frombuffer("RGB", (width, height), raw, "raw", raw_mode, stride, 1)
        if img.mode != "RGB":  # Pillow keeps RGBX as it is, and PNG cannot store that
            img = img.convert("RGB")
        if scale_width and img.width > scale_width:
            nh = max(1, int(round(img.height * (scale_width / img.width))))
            img = img.resize((scale_width, nh), Image.Resampling.BILINEAR)
        if ext in (".jpg", ".jpeg"):
            img.save(out_path, format="JPEG", quality=jpeg_quality)
        else:
            img.save(out_path, format="PNG", compress_level=1)
        return {"path": out_path, "width": img.width, "height": img.height, "bytes": os.path.getsize(out_path)}
    except Exception:
        # Pure stdlib BGRX -> RGB conversion, a row at a time so that no second whole picture is needed
        order = (0, 1, 2) if shm_format in (DRM_FORMAT_XBGR8888, DRM_FORMAT_ABGR8888) else (2, 1, 0)
        mv = memoryview(raw)

        def rows():
            line = bytearray(width * 3)
            for y in range(height):
                row = mv[y * stride : y * stride + width * 4]
                for to, c in enumerate(order):
                    line[to::3] = row[c::4]
                yield line
        png = _encode_png_rows(rows(), width, height)
        with open(out_path, "wb") as fh:
            fh.write(png)
        return {"path": out_path, "width": width, "height": height, "bytes": len(png)}


@dataclass
class RingFrame:
    seq: int
    ts_ms: int
    width: int
    height: int
    stride: int
    shm_format: int
    diff_score: float
    changed: bool
    backend: str
    capture_ms: float
    diff_ms: float
    damage: list[list[int]] = field(default_factory=list)
    signature: bytes = b""
    raw: bytes = b""
    path: str = ""


class WaylandCaptureRing:
    """Change-gated dirty-frame capture ring using ext_image_copy_capture_v1 / grim fallback.

    100% DPMS-safe: verifies output DPMS status before capturing and enforces strict
    non-blocking select() timeouts so asleep monitors return immediately instead of hanging.
    """

    def __init__(
        self,
        sock_path: str,
        env: dict[str, str] | None = None,
        max_frames: int = 1,
        diff_threshold: float = 0.002,
        timeout_s: float = 0.35,
    ) -> None:
        self.sock_path = sock_path
        self.env = dict(env or {})
        self.max_frames = max(1, max_frames)  # only the newest is ever read, and a 4K frame is 33 MB
        self.diff_threshold = diff_threshold
        self.timeout_s = timeout_s
        self._lock = threading.RLock()
        self._ring: collections.deque[RingFrame] = collections.deque(maxlen=self.max_frames)
        self._seq = 0
        self._last_sig = b""

        # Persistent ext_image_copy_capture_v1 connection state
        self._sock: socket.socket | None = None
        self._next_id = 4
        self._buf = b""
        self._shm_id: int | None = None
        self._src_mgr_id: int | None = None
        self._cap_mgr_id: int | None = None
        self._outputs: dict[int, int] = {}  # wl_output global name -> bound object id
        self._output_names: dict[int, str] = {}  # bound wl_output object id -> name
        self._session_id: int | None = None
        self._session_output_id: int | None = None
        self._session_w = 0
        self._session_h = 0
        self._session_fmt = WL_SHM_FORMAT_XRGB8888
        self._session_first_frame = True
        self._pool_fd: int | None = None
        self._pool_mm: mmap.mmap | None = None
        self._pool_id: int | None = None
        self._buffer_id: int | None = None
        self._buffer_size = 0
        self._ext_supported: bool | None = None

        # 60fps zero-copy SHM stream pump state
        self._shm_writer: ShmFrameWriter | None = None
        self._shm_path: str = ""
        self._shm_stop = threading.Event()
        self._shm_thread: threading.Thread | None = None
        self._shm_fps = 60
        self._shm_frames_published = 0
        self._shm_started_at = 0.0
        self._asked_at = 0.0
        self._watched_at = 0.0
        self._unwatched = 0

    def _alloc_id(self) -> int:
        oid = self._next_id
        self._next_id += 1
        return oid

    def close(self) -> None:
        self.stop_shm_stream(unlink=True)
        with self._lock:
            self._teardown_buffer()
            self._session_id = None
            self._session_output_id = None
            self._outputs.clear()
            self._output_names.clear()
            if self._sock is not None:
                try:
                    self._sock.close()
                except OSError:
                    pass
                self._sock = None
            self._buf = b""

    def _teardown_buffer(self) -> None:
        if self._pool_mm is not None:
            try:
                self._pool_mm.close()
            except Exception:
                pass
            self._pool_mm = None
        if self._pool_fd is not None:
            try:
                os.close(self._pool_fd)
            except OSError:
                pass
            self._pool_fd = None
        self._pool_id = None
        self._buffer_id = None
        self._buffer_size = 0

    def _recv_msgs(self, timeout_s: float) -> list[tuple[int, int, bytes]]:
        assert self._sock is not None
        r, _, _ = select.select([self._sock], [], [], max(0.005, timeout_s))
        if not r:
            return []
        chunk = self._sock.recv(65536)
        if not chunk:
            raise OSError("Wayland capture socket closed")
        self._buf += chunk
        msgs, self._buf = wl_parse_messages(self._buf)
        return msgs

    def _connect_ext(self) -> bool:
        if self._sock is not None and self._cap_mgr_id and self._src_mgr_id:
            return True
        self.close()
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.connect(self.sock_path)
        s.settimeout(self.timeout_s)
        s.sendall(wl_msg(1, 1, struct.pack("<I", 2)) + wl_msg(1, 0, struct.pack("<I", 3)))
        self._sock = s
        self._next_id = 4
        self._buf = b""

        globs: list[tuple[int, str, int]] = []
        done = False
        deadline = time.monotonic() + max(0.5, self.timeout_s)
        while not done and time.monotonic() < deadline:
            for oid, op, payload in self._recv_msgs(deadline - time.monotonic()):
                if oid == 2 and op == 0 and len(payload) >= 8:
                    name, slen = struct.unpack_from("<II", payload, 0)
                    if 1 <= slen <= len(payload) - 8:
                        iface = payload[8 : 8 + slen - 1].decode("utf-8", "ignore")
                        pad = (4 - (slen % 4)) % 4
                        if 8 + slen + pad + 4 <= len(payload):
                            ver = struct.unpack_from("<I", payload, 8 + slen + pad)[0]
                            globs.append((name, iface, ver))
                elif oid == 3 and op == 0:
                    done = True

        shm_g = next(((n, v) for n, i, v in globs if i == "wl_shm"), None)
        src_g = next(((n, v) for n, i, v in globs if i == "ext_output_image_capture_source_manager_v1"), None)
        cap_g = next(((n, v) for n, i, v in globs if i == "ext_image_copy_capture_manager_v1"), None)
        out_gs = [(n, v) for n, i, v in globs if i == "wl_output"]

        if not (shm_g and src_g and cap_g and out_gs):
            self._ext_supported = False
            self.close()
            return False

        self._shm_id = self._alloc_id()
        self._src_mgr_id = self._alloc_id()
        self._cap_mgr_id = self._alloc_id()
        pkt = bytearray()
        pkt += wl_msg(2, 0, struct.pack("<I", shm_g[0]) + wl_string("wl_shm") + struct.pack("<II", min(shm_g[1], 1), self._shm_id))
        pkt += wl_msg(2, 0, struct.pack("<I", src_g[0]) + wl_string("ext_output_image_capture_source_manager_v1") + struct.pack("<II", 1, self._src_mgr_id))
        pkt += wl_msg(2, 0, struct.pack("<I", cap_g[0]) + wl_string("ext_image_copy_capture_manager_v1") + struct.pack("<II", 1, self._cap_mgr_id))
        for oname, over in out_gs:
            oid = self._alloc_id()
            self._outputs[oname] = oid
            pkt += wl_msg(2, 0, struct.pack("<I", oname) + wl_string("wl_output") + struct.pack("<II", min(over, 4), oid))
        cb = self._alloc_id()
        pkt += wl_msg(1, 0, struct.pack("<I", cb))
        s.sendall(bytes(pkt))

        # Collect wl_output.name (op=4 on v4) until sync callback done
        deadline = time.monotonic() + max(0.5, self.timeout_s)
        sync_done = False
        while not sync_done and time.monotonic() < deadline:
            for oid, op, payload in self._recv_msgs(deadline - time.monotonic()):
                if oid in self._outputs.values() and op == 4 and len(payload) >= 4:
                    slen = struct.unpack_from("<I", payload, 0)[0]
                    if 1 <= slen <= len(payload) - 4:
                        self._output_names[oid] = payload[4 : 4 + slen - 1].decode("utf-8", "ignore")
                elif oid == cb and op == 0:
                    sync_done = True
        self._ext_supported = True
        return True

    def _pick_output_id(self, monitor: str = "") -> int:
        if monitor:
            for oid, name in self._output_names.items():
                if name == monitor:
                    return oid
        return next(iter(self._outputs.values()))

    def _ensure_session(self, output_id: int, force_new: bool = False) -> None:
        assert self._sock is not None and self._src_mgr_id and self._cap_mgr_id and self._shm_id
        if self._session_id is not None and self._session_output_id == output_id and not force_new:
            return
        if self._session_id is not None:
            try:
                self._sock.sendall(wl_msg(self._session_id, 1))  # destroy
            except OSError:
                pass
            self._session_id = None

        src_id = self._alloc_id()
        sess_id = self._alloc_id()
        # create_source(src_id, output_id) + create_session(sess_id, src_id, options=0)
        self._sock.sendall(
            wl_msg(self._src_mgr_id, 0, struct.pack("<II", src_id, output_id))
            + wl_msg(self._cap_mgr_id, 0, struct.pack("<III", sess_id, src_id, 0))
            + wl_msg(src_id, 0)  # source.destroy (session holds ref)
        )
        width = height = 0
        formats: list[int] = []
        done = False
        deadline = time.monotonic() + self.timeout_s
        while not done and time.monotonic() < deadline:
            for oid, op, payload in self._recv_msgs(deadline - time.monotonic()):
                if oid == sess_id:
                    if op == 0 and len(payload) >= 8:  # buffer_size
                        width, height = struct.unpack_from("<II", payload, 0)
                    elif op == 1 and len(payload) >= 4:  # shm_format
                        formats.append(struct.unpack_from("<I", payload, 0)[0])
                    elif op == 4:  # done
                        done = True
                    elif op == 5:  # stopped
                        raise RuntimeError("capture session stopped")
        if not done or width <= 0 or height <= 0:
            raise TimeoutError("capture session constraints timed out")

        chosen_fmt = WL_SHM_FORMAT_XRGB8888
        for pref in (WL_SHM_FORMAT_XRGB8888, WL_SHM_FORMAT_ARGB8888, DRM_FORMAT_XBGR8888, DRM_FORMAT_ABGR8888):
            if pref in formats:
                chosen_fmt = pref
                break
        elif_missing = formats[0] if formats and chosen_fmt not in formats else chosen_fmt
        chosen_fmt = elif_missing

        self._session_id = sess_id
        self._session_output_id = output_id
        self._session_w = width
        self._session_h = height
        self._session_fmt = chosen_fmt
        self._session_first_frame = True

        stride = width * 4
        need_size = stride * height
        if self._buffer_size != need_size or self._buffer_id is None:
            self._teardown_buffer()
            fd = _create_memfd("oma-used-cap", size=need_size)
            mm = mmap.mmap(fd, need_size, mmap.MAP_SHARED, mmap.PROT_READ | mmap.PROT_WRITE)
            pool_id = self._alloc_id()
            buf_id = self._alloc_id()
            # wl_shm::create_pool(pool_id, size) with fd
            wl_send_with_fd(self._sock, wl_msg(self._shm_id, 0, struct.pack("<Ii", pool_id, need_size)), fd)
            # wl_shm_pool::create_buffer(buf_id, offset=0, w, h, stride, fmt)
            self._sock.sendall(
                wl_msg(pool_id, 0, struct.pack("<IiiiiI", buf_id, 0, width, height, stride, chosen_fmt))
            )
            self._pool_fd = fd
            self._pool_mm = mm
            self._pool_id = pool_id
            self._buffer_id = buf_id
            self._buffer_size = need_size

    def _capture_ext_once(self, monitor: str = "", force_fresh: bool = False) -> tuple[bytes, int, int, int, int, list[list[int]], bool]:
        """Return (raw_bytes, w, h, stride, fmt, damage_rects, changed_by_compositor)."""
        if not self._connect_ext():
            raise RuntimeError("ext_image_copy_capture_v1 unsupported")
        assert self._sock is not None
        out_id = self._pick_output_id(monitor)
        # If caller explicitly forces a fresh immediate frame on an already-warm session,
        # recreating the session ensures the compositor delivers immediately without waiting for damage.
        self._ensure_session(out_id, force_new=force_fresh and not self._session_first_frame)
        assert self._session_id and self._buffer_id and self._pool_mm is not None

        frame_id = self._alloc_id()
        w, h = self._session_w, self._session_h
        stride = w * 4
        self._sock.sendall(
            wl_msg(self._session_id, 0, struct.pack("<I", frame_id))  # create_frame
            + wl_msg(frame_id, 1, struct.pack("<I", self._buffer_id))  # attach_buffer
            + wl_msg(frame_id, 2, struct.pack("<iiii", 0, 0, w, h))  # damage_buffer
            + wl_msg(frame_id, 3)  # capture
        )

        damage: list[list[int]] = []
        frame_wait = 0.028 if self._shm_writer is not None else 0.015
        wait_s = self.timeout_s if self._session_first_frame else min(self.timeout_s, frame_wait)
        deadline = time.monotonic() + wait_s
        ready = False
        failed_reason: int | None = None
        while time.monotonic() < deadline:
            for oid, op, payload in self._recv_msgs(deadline - time.monotonic()):
                if oid == frame_id:
                    if op == 1 and len(payload) >= 16:  # damage
                        damage.append(list(struct.unpack_from("<iiii", payload, 0)))
                    elif op == 3:  # ready
                        ready = True
                        break
                    elif op == 4 and len(payload) >= 4:  # failed
                        failed_reason = struct.unpack_from("<I", payload, 0)[0]
                        break
                elif oid == self._session_id and op == 5:  # stopped
                    failed_reason = 2
                    break
            if ready or failed_reason is not None:
                break

        try:
            self._sock.sendall(wl_msg(frame_id, 0))  # frame.destroy
        except OSError:
            pass

        if failed_reason is not None:
            self._session_id = None
            raise RuntimeError(f"ext capture failed (reason={failed_reason})")

        if not ready:
            if not self._session_first_frame and self._ring:
                # Compositor is change-gated and reported zero damage within wait window!
                last = self._ring[-1]
                return last.raw, last.width, last.height, last.stride, last.shm_format, [], False
            self.close()
            raise TimeoutError("ext capture timed out (output may be asleep/DPMS off)")

        self._session_first_frame = False
        raw = bytes(self._pool_mm[: self._buffer_size])
        return raw, w, h, stride, self._session_fmt, damage, True

    def _capture_grim_fallback(self, monitor: str = "") -> tuple[bytes, int, int, int, int]:
        grim = shutil.which("grim")
        if not grim:
            raise RuntimeError("grim unavailable for fallback capture")
        cmd = [grim, "-t", "ppm"]
        if monitor:
            cmd += ["-o", monitor]
        cmd.append("-")
        run_env = dict(os.environ, **self.env)
        proc = subprocess.run(cmd, env=run_env, capture_output=True, timeout=max(1.0, self.timeout_s * 3))
        if proc.returncode != 0 or not proc.stdout.startswith(b"P6"):
            raise RuntimeError("grim fallback failed")
        # Parse binary PPM header: P6 <w> <h> 255\n<rgb>
        data = proc.stdout
        idx = 2
        tokens: list[bytes] = []
        while len(tokens) < 3 and idx < len(data):
            while idx < len(data) and data[idx : idx + 1] in b" \t\r\n":
                idx += 1
            if data[idx : idx + 1] == b"#":
                nl = data.find(b"\n", idx)
                idx = nl + 1 if nl >= 0 else len(data)
                continue
            start = idx
            while idx < len(data) and data[idx : idx + 1] not in b" \t\r\n":
                idx += 1
            tokens.append(data[start:idx])
        idx += 1  # single whitespace after maxval
        w, h = int(tokens[0]), int(tokens[1])
        n_pix = w * h
        if len(data) - idx < n_pix * 3:
            raise RuntimeError("grim fallback sent half a picture")
        # Pack into XBGR8888 (RGBX) 4-byte stride for uniform downstream handling
        rgb = memoryview(data)[idx : idx + n_pix * 3]
        buf = bytearray(b"\xff") * (n_pix * 4)
        for c in range(3):
            buf[c::4] = rgb[c::3]
        return buf, w, h, w * 4, DRM_FORMAT_XBGR8888

    def capture_region(self, region: list[int], out_path: str, dpms_on: bool = True, max_width: int = 0, jpeg_quality: int = 78) -> dict:
        """A JPEG of [x, y, width, height] in window coordinates. grim does the scaling and turning of the monitors it lies on."""
        if not dpms_on:
            return {"ok": False, "error": "dpms_off", "dpms": False}
        x, y, w, h = region
        cmd = ["grim", "-t", "jpeg", "-q", str(jpeg_quality), "-g", f"{x},{y} {w}x{h}"]
        if max_width and w > max_width:
            cmd += ["-s", f"{max_width / w:.6f}"]
        elif max_width:
            cmd += ["-s", "1"]
        t0 = time.monotonic()
        try:
            proc = subprocess.run([*cmd, out_path], env={**os.environ, **self.env}, capture_output=True, text=True, timeout=3.0)
        except (OSError, subprocess.SubprocessError) as exc:
            return {"ok": False, "error": "capture_failed", "detail": type(exc).__name__}
        if proc.returncode != 0:
            return {"ok": False, "error": "capture_failed", "detail": proc.stderr.strip()[:160]}
        return {"ok": True, "region": [x, y, w, h], "path": out_path, "backend": "grim", "capture_ms": round((time.monotonic() - t0) * 1000.0, 3)}

    def capture(
        self,
        monitor: str = "",
        dpms_on: bool = True,
        force: bool = False,
        out_path: str = "",
        scale_width: int = 0,
        jpeg_quality: int = 78,
    ) -> dict:
        """Capture a frame (change-gated), update ring, optionally write PNG/JPEG."""
        if not dpms_on:
            return {"ok": False, "error": "dpms_off", "dpms": False, "changed": False}

        with self._lock:
            t0 = self._asked_at = time.monotonic()
            # Fast path: when 60fps SHM pump is actively streaming, reuse latest warm frame directly
            # without tearing down the persistent ext_image_copy_capture_v1 session!
            if self._shm_writer is not None and self._ring and self._ring[-1].raw:
                last = self._ring[-1]
                now_ms = int(time.time() * 1000)
                if (now_ms - last.ts_ms) < 250:
                    saved = None
                    if out_path:
                        saved = save_raw_frame(
                            last.raw, last.width, last.height, last.stride, last.shm_format, out_path,
                            scale_width=scale_width, jpeg_quality=jpeg_quality,
                        )
                    res = {
                        "ok": True,
                        "seq": last.seq,
                        "ts_ms": last.ts_ms,
                        "width": last.width,
                        "height": last.height,
                        "backend": "ext_shm_stream",
                        "changed": True,
                        "diff_score": 0.0,
                        "capture_ms": round((time.monotonic() - t0) * 1000.0, 3),
                        "diff_ms": 0.0,
                        "ring_len": len(self._ring),
                        "damage": last.damage,
                    }
                    if saved:
                        res.update(saved)
                    return res

            backend = "ext_image_copy_capture_v1"
            damage: list[list[int]] = []
            compositor_changed = True
            try:
                raw, w, h, stride, fmt, damage, compositor_changed = self._capture_ext_once(
                    monitor=monitor, force_fresh=force
                )
            except TimeoutError:
                if self._ring and self._ring[-1].raw and not force:
                    last = self._ring[-1]
                    raw, w, h, stride, fmt, compositor_changed = (
                        last.raw, last.width, last.height, last.stride, last.shm_format, False
                    )
                else:
                    try:
                        raw, w, h, stride, fmt = self._capture_grim_fallback(monitor=monitor)
                        backend = "grim_fallback"
                    except Exception as exc:
                        return {"ok": False, "error": "capture_timeout", "detail": str(exc)}
            except Exception:
                try:
                    raw, w, h, stride, fmt = self._capture_grim_fallback(monitor=monitor)
                    backend = "grim_fallback"
                except Exception as exc:
                    return {"ok": False, "error": "capture_failed", "detail": str(exc)}
            cap_ms = (time.monotonic() - t0) * 1000.0

            td0 = time.monotonic()
            sig = compute_thumb_signature(raw, w, h, stride, bpp=4)
            score = 0.0 if (not compositor_changed and self._last_sig) else diff_signatures(self._last_sig, sig)
            changed = force or (not self._last_sig) or (score >= self.diff_threshold)
            diff_ms = (time.monotonic() - td0) * 1000.0

            ts_ms = int(time.time() * 1000)
            if changed:
                self._seq += 1
                self._last_sig = sig
                frame = RingFrame(
                    seq=self._seq,
                    ts_ms=ts_ms,
                    width=w,
                    height=h,
                    stride=stride,
                    shm_format=fmt,
                    diff_score=round(score, 6),
                    changed=True,
                    backend=backend,
                    capture_ms=round(cap_ms, 3),
                    diff_ms=round(diff_ms, 3),
                    damage=damage,
                    signature=sig,
                    raw=raw,
                )
                self._ring.append(frame)
            else:
                frame = self._ring[-1]
                if not frame.raw:  # let go while nobody asked; the picture is still the same one
                    frame.raw = raw

            saved = None
            if out_path:
                saved = save_raw_frame(
                    frame.raw, frame.width, frame.height, frame.stride, frame.shm_format, out_path,
                    scale_width=scale_width, jpeg_quality=jpeg_quality,
                )
                frame.path = out_path

            res = {
                "ok": True,
                "seq": frame.seq,
                "ts_ms": ts_ms,
                "width": frame.width,
                "height": frame.height,
                "backend": backend,
                "changed": changed,
                "diff_score": round(score, 6),
                "capture_ms": round(cap_ms, 3),
                "diff_ms": round(diff_ms, 3),
                "ring_len": len(self._ring),
                "damage": damage,
            }
            if saved:
                res.update(saved)
            return res

    def start_shm_stream(self, shm_path: str, fps: int = 60, monitor: str = "") -> dict:
        """Start a 60fps zero-copy double-buffered SHM frame stream for smooth GTK4/Cairo viewers."""
        target_fps = max(15, min(120, int(fps)))
        with self._lock:
            if self._shm_thread is not None and self._shm_thread.is_alive() and self._shm_writer is not None:
                return {
                    "ok": True,
                    "shm_path": self._shm_path,
                    "width": self._shm_writer.width,
                    "height": self._shm_writer.height,
                    "stride": self._shm_writer.stride,
                    "shm_format": self._shm_writer.shm_format,
                    "fps": self._shm_fps,
                    "already_running": True,
                }
        # Capture 1 initial frame to establish exact dimensions and populate slot 0 immediately
        init_res = self.capture(monitor=monitor, dpms_on=True, force=True)
        if not init_res.get("ok"):
            return {"ok": False, "error": init_res.get("error") or "shm_init_capture_failed"}
        with self._lock:
            if not self._ring:
                return {"ok": False, "error": "shm_no_initial_frame"}
            first = self._ring[-1]
            writer = ShmFrameWriter(shm_path, first.width, first.height, first.stride, first.shm_format)
            writer.write_frame(first.raw, ts_ms=first.ts_ms)
            self._shm_writer = writer
            self._shm_path = shm_path
            self._shm_fps = target_fps
            self._shm_frames_published = 1
            self._shm_started_at = time.monotonic()
            self._shm_stop.clear()

            def _pump() -> None:
                min_period = 1.0 / float(max(target_fps, 60))
                while not self._shm_stop.is_set():
                    t0 = time.monotonic()
                    got_change = False
                    try:
                        with self._lock:
                            if self._shm_stop.is_set() or self._shm_writer is None:
                                break
                            # Keep ext_image_copy_capture_v1 session warm (zero recreate overhead!)
                            raw, w, h, stride, fmt, damage, changed = self._capture_ext_once(
                                monitor=monitor, force_fresh=False
                            )
                            got_change = bool(changed)
                            ts_ms = int(time.time() * 1000)
                            if (
                                w != self._shm_writer.width
                                or h != self._shm_writer.height
                                or stride != self._shm_writer.stride
                            ):
                                self._shm_writer.close(unlink=False)
                                self._shm_writer = ShmFrameWriter(shm_path, w, h, stride, fmt)
                            if changed or self._shm_frames_published <= 1:
                                self._shm_writer.write_frame(raw, ts_ms=ts_ms)
                                self._shm_frames_published += 1
                                self._seq += 1
                                self._ring.append(
                                    RingFrame(
                                        seq=self._seq,
                                        ts_ms=ts_ms,
                                        width=w,
                                        height=h,
                                        stride=stride,
                                        shm_format=fmt,
                                        diff_score=0.0,
                                        changed=True,
                                        backend="ext_shm_stream",
                                        capture_ms=round((time.monotonic() - t0) * 1000.0, 3),
                                        diff_ms=0.0,
                                        damage=damage,
                                        raw=raw,
                                    )
                                )
                    except Exception:
                        self._shm_stop.wait(0.03)
                        continue
                    # When compositor delivered a damage-paced frame, re-arm immediately (zero double-wait!).
                    if not got_change:
                        self._shm_stop.wait(0.004)
                    else:
                        dt = time.monotonic() - t0
                        if dt < min_period * 0.5:
                            self._shm_stop.wait(min_period * 0.5 - dt)

            t = threading.Thread(target=_pump, name=f"oma-shm-pump-{os.path.basename(shm_path)}", daemon=True)
            self._shm_thread = t
            t.start()
            return {
                "ok": True,
                "shm_path": shm_path,
                "width": writer.width,
                "height": writer.height,
                "stride": writer.stride,
                "shm_format": writer.shm_format,
                "fps": target_fps,
            }

    def update_shm_cursor(self, x: int, y: int) -> None:
        w = self._shm_writer
        if w is not None:
            w.update_cursor(x, y)

    def stop_shm_stream(self, unlink: bool = True) -> None:
        self._shm_stop.set()
        th = self._shm_thread
        if th is not None and th.is_alive() and th is not threading.current_thread():
            th.join(timeout=1.0)
        self._shm_thread = None
        with self._lock:
            if self._shm_writer is not None:
                self._shm_writer.close(unlink=unlink)
                self._shm_writer = None
            self._shm_path = ""

    def rest(self, idle_s: float = 20.0, unwatched_s: float = 30.0) -> bool:
        """Called every few seconds. Lets go of the pixels nobody asked for lately, and of a stream whose viewer died.

        The small signature stays, so the next capture still knows whether anything changed. True if memory came free."""
        now = time.monotonic()
        if self._shm_writer is not None:
            writer = self._shm_writer
            if now - self._shm_started_at < unwatched_s or now - self._watched_at < unwatched_s / 2:
                return False
            if writer.watched():
                self._watched_at, self._unwatched = now, 0
                return False
            self._watched_at = now
            self._unwatched += 1
            if self._unwatched < 2:  # once can be a viewer that is just opening it again
                return False
            self._unwatched = 0
            self.stop_shm_stream(unlink=True)
        with self._lock:
            if self._shm_writer is not None or now - self._asked_at < idle_s or not (self._pool_mm is not None or any(f.raw for f in self._ring)):
                return False
            for f in self._ring:
                f.raw = b""
        self.close()  # the capture session has a buffer of the same size
        return True

    def drop_frames(self) -> None:
        with self._lock:
            self._ring.clear()
            self._last_sig = b""

    @property
    def streaming(self) -> bool:
        """Whether a viewer has a live stream open."""
        return self._shm_writer is not None

    def ring_stats(self) -> dict:
        with self._lock:
            elapsed = max(0.001, time.monotonic() - self._shm_started_at) if self._shm_started_at else 0.0
            return {
                "seq": self._seq,
                "ring_len": len(self._ring),
                "max_frames": self.max_frames,
                "ext_supported": self._ext_supported,
                "shm_active": self._shm_writer is not None,
                "shm_path": self._shm_path,
                "shm_frames_published": self._shm_frames_published,
                "shm_avg_fps": round(self._shm_frames_published / elapsed, 1) if elapsed > 0 else 0.0,
                "latest": (
                    {
                        "seq": self._ring[-1].seq,
                        "ts_ms": self._ring[-1].ts_ms,
                        "width": self._ring[-1].width,
                        "height": self._ring[-1].height,
                        "diff_score": self._ring[-1].diff_score,
                        "backend": self._ring[-1].backend,
                    }
                    if self._ring
                    else None
                ),
            }
