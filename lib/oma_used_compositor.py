#!/usr/bin/env python3
"""Persistent Hyprland (.socket.sock/.socket2.sock) & Sway (i3-ipc) compositor clients,
DisplayFrameFence validation, and <15ms live hardware preemption for oma-used.
"""
from __future__ import annotations

from dataclasses import dataclass
import glob
import json
import os
import select
import socket
import struct
import threading
import time

I3_MAGIC = b"i3-ipc"
I3_RUN_COMMAND = 0
I3_SUBSCRIBE = 2
I3_GET_OUTPUTS = 3
I3_GET_TREE = 4

HYPR_BUMP_EVENTS = {
    "activewindow",
    "activewindowv2",
    "openwindow",
    "closewindow",
    "movewindow",
    "movewindowv2",
    "workspace",
    "workspacev2",
    "focusedmon",
    "focusedmonv2",
    "monitoradded",
    "monitorremoved",
    "fullscreen",
    "changefloatingmode",
    "windowtitle",
    "windowtitlev2",
    "moveintogroup",
    "moveoutofgroup",
}


@dataclass(frozen=True)
class DisplayFrameFence:
    """Monotonic fence guarding mutating actions against stale focus/window state."""

    display_id: str
    generation: int
    ts_ms: int

    def to_dict(self) -> dict:
        return {
            "display_id": self.display_id,
            "generation": self.generation,
            "ts_ms": self.ts_ms,
        }

    @classmethod
    def from_dict(cls, raw: dict | None) -> "DisplayFrameFence | None":
        if not isinstance(raw, dict):
            return None
        try:
            return cls(
                display_id=str(raw.get("display_id", "")),
                generation=int(raw.get("generation", -1)),
                ts_ms=int(raw.get("ts_ms", 0)),
            )
        except (TypeError, ValueError):
            return None


def logical_size(mon: dict) -> tuple[int, int]:
    """A monitor's size in the units of window positions, not in pixels."""
    scale = float(mon.get("scale") or 1.0)
    w, h = round(int(mon.get("width", 1920)) / scale), round(int(mon.get("height", 1080)) / scale)
    return (h, w) if int(mon.get("transform") or 0) % 2 else (w, h)


def validate_fence(
    current: DisplayFrameFence,
    expected: DisplayFrameFence | dict | None,
    max_age_ms: int | None = None,
    now_ms: int | None = None,
) -> tuple[bool, str]:
    """Validate an incoming action's fence against current compositor fence."""
    if expected is None:
        return True, "ok"
    exp = expected if isinstance(expected, DisplayFrameFence) else DisplayFrameFence.from_dict(expected)
    if exp is None:
        return False, "fence.invalid"
    if exp.display_id and exp.display_id != current.display_id:
        return False, f"fence.stale:display_mismatch:{exp.display_id}!={current.display_id}"
    if exp.generation != current.generation:
        return False, f"fence.stale:generation_mismatch:{exp.generation}!={current.generation}"
    if max_age_ms is not None and exp.ts_ms > 0:
        ts = int(time.time() * 1000) if now_ms is None else now_ms
        if ts - exp.ts_ms > max_age_ms:
            return False, f"fence.stale:expired:{ts - exp.ts_ms}ms>{max_age_ms}ms"
    return True, "ok"


def discover_hyprland_sockets(runtime_dir: str = "", signature: str = "") -> tuple[str, str]:
    rt = runtime_dir or os.environ.get("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}")
    sig = signature or os.environ.get("HYPRLAND_INSTANCE_SIGNATURE", "")
    if not sig:
        candidates = sorted(glob.glob(os.path.join(rt, "hypr", "*")), key=os.path.getmtime, reverse=True)
        for cand in candidates:
            s1 = os.path.join(cand, ".socket.sock")
            if os.path.exists(s1):
                sig = os.path.basename(cand)
                break
    if not sig:
        return "", ""
    base = os.path.join(rt, "hypr", sig)
    return os.path.join(base, ".socket.sock"), os.path.join(base, ".socket2.sock")


def hypr_socket_request(sock_path: str, command: str, timeout: float = 1.0) -> str:
    """Direct AF_UNIX Hyprland .socket.sock request (<1ms, zero hyprctl spawn)."""
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(timeout)
    try:
        s.connect(sock_path)
        s.sendall(command.encode("utf-8"))
        chunks: list[bytes] = []
        while True:
            data = s.recv(65536)
            if not data:
                break
            chunks.append(data)
        return b"".join(chunks).decode("utf-8", "replace")
    finally:
        s.close()


class HyprlandStateClient:
    """Persistent Hyprland .socket.sock + .socket2.sock state cache & dispatcher."""

    def __init__(self, display_id: str = "live", sock1: str = "", sock2: str = "") -> None:
        self.display_id = display_id
        d1, d2 = discover_hyprland_sockets()
        self.sock1 = sock1 or d1
        self.sock2 = sock2 or d2
        self._lock = threading.RLock()
        self._stop = threading.Event()
        self._generation = 1
        self._last_event = "init"
        self._last_refresh_ms = 0
        self._dirty = True
        self._cache: dict = {}
        self._event_callbacks: list = []
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        if not self.sock1 or not os.path.exists(self.sock1):
            return
        self.refresh(force=True)
        if self.sock2 and os.path.exists(self.sock2) and self._thread is None:
            self._thread = threading.Thread(target=self._event_loop, name="oma-used-hypr-ev", daemon=True)
            self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    def add_event_callback(self, cb) -> None:
        with self._lock:
            self._event_callbacks.append(cb)

    def _bump(self, reason: str) -> None:
        with self._lock:
            self._generation += 1
            self._last_event = reason
            self._dirty = True
            cbs = list(self._event_callbacks)
        for cb in cbs:
            try:
                cb(reason, self.fence())
            except Exception:
                pass

    def _event_loop(self) -> None:
        while not self._stop.is_set():
            s = None
            try:
                s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                s.connect(self.sock2)
                s.setblocking(False)
                buf = b""
                while not self._stop.is_set():
                    r, _, _ = select.select([s], [], [], 0.25)
                    if not r:
                        continue
                    chunk = s.recv(16384)
                    if not chunk:
                        break
                    buf += chunk
                    while b"\n" in buf:
                        line, buf = buf.split(b"\n", 1)
                        text = line.decode("utf-8", "ignore").strip()
                        ev_name = text.split(">>", 1)[0]
                        if ev_name in HYPR_BUMP_EVENTS:
                            self._bump(ev_name)
                            try:
                                self.refresh(force=True)
                            except Exception:
                                pass
            except Exception:
                self._stop.wait(0.5)
            finally:
                if s is not None:
                    try:
                        s.close()
                    except OSError:
                        pass

    def fence(self) -> DisplayFrameFence:
        with self._lock:
            return DisplayFrameFence(
                display_id=self.display_id,
                generation=self._generation,
                ts_ms=int(time.time() * 1000),
            )

    def _query_json(self, cmd: str, default):
        try:
            raw = hypr_socket_request(self.sock1, cmd, timeout=0.6)
            return json.loads(raw)
        except Exception:
            return default

    def refresh(self, force: bool = False) -> dict:
        with self._lock:
            if not force and not self._dirty and self._cache:
                return self._cache
        if not self.sock1 or not os.path.exists(self.sock1):
            return {"compositor": "hyprland", "connected": False, "monitors": [], "windows": []}

        t0 = time.monotonic()
        monitors = self._query_json("j/monitors", [])
        clients = self._query_json("j/clients", [])
        active_ws = self._query_json("j/activeworkspace", {})
        active_win = self._query_json("j/activewindow", {})
        cursor = self._query_json("j/cursorpos", {"x": 0, "y": 0})
        layout_obj = self._query_json("j/getoption general:layout", {"str": "dwindle"})
        layout = layout_obj.get("str", "dwindle") if isinstance(layout_obj, dict) else "dwindle"
        layers = self._query_json("j/layers", {})
        elapsed_ms = round((time.monotonic() - t0) * 1000.0, 3)

        mon_out = []
        for m in monitors if isinstance(monitors, list) else []:
            mon_out.append({
                "name": m.get("name", ""),
                "x": int(m.get("x", 0)),
                "y": int(m.get("y", 0)),
                "width": int(m.get("width", 1920)),
                "height": int(m.get("height", 1080)),
                "scale": float(m.get("scale", 1.0) or 1.0),
                "transform": int(m.get("transform", 0) or 0),
                "focused": bool(m.get("focused", False)),
                "dpmsStatus": bool(m.get("dpmsStatus", True)),
                "activeWorkspace": (m.get("activeWorkspace") or {}).get("id"),
            })

        active_addr = active_win.get("address") if isinstance(active_win, dict) else None
        wins_out = []
        for c in clients if isinstance(clients, list) else []:
            at = c.get("at") or [0, 0]
            sz = c.get("size") or [0, 0]
            ws = c.get("workspace") or {}
            wins_out.append({
                "address": c.get("address", ""),
                "id": c.get("address", ""),
                "pid": int(c.get("pid", 0) or 0),
                "class": c.get("class", ""),
                "app_id": c.get("class", ""),
                "title": c.get("title", ""),
                "workspace": ws.get("id"),
                "workspaceName": ws.get("name", ""),
                "monitor": c.get("monitor"),
                "floating": bool(c.get("floating", False)),
                "fullscreen": bool(c.get("fullscreen", 0)),
                "focused": bool(active_addr and c.get("address") == active_addr),
                "rect": [int(at[0]), int(at[1]), int(sz[0]), int(sz[1])],
            })

        snap = {
            "compositor": "hyprland",
            "connected": True,
            "monitors": mon_out,
            "activeWorkspace": {
                "id": active_ws.get("id") if isinstance(active_ws, dict) else None,
                "name": active_ws.get("name", "") if isinstance(active_ws, dict) else "",
                "monitor": active_ws.get("monitor", "") if isinstance(active_ws, dict) else "",
                "windows": active_ws.get("windows", 0) if isinstance(active_ws, dict) else 0,
            },
            "activeWindow": active_addr,
            "cursor": cursor if isinstance(cursor, dict) else {"x": 0, "y": 0},
            "layout": layout,
            "layers": sorted({
                str(ly.get("namespace") or "")
                for mon in (layers.values() if isinstance(layers, dict) else [])
                for level, on in ((mon or {}).get("levels") or {}).items() if str(level) in ("2", "3")
                for ly in on or []
            }),  # what lies over the windows: bars, menus, lock and sign-in prompts
            "windows": wins_out,
            "refresh_ms": elapsed_ms,
        }
        with self._lock:
            self._cache = snap
            self._dirty = False
            self._last_refresh_ms = int(time.time() * 1000)
        return snap

    def state(self, fresh: bool = False) -> dict:
        t0 = time.monotonic()
        with self._lock:
            use_cache = (not fresh) and (not self._dirty) and bool(self._cache)
            snap = dict(self._cache) if use_cache else None
        if snap is None:
            snap = dict(self.refresh(force=True))
        snap["fence"] = self.fence().to_dict()
        snap["last_event"] = self._last_event
        snap["cached"] = use_cache
        snap["latency_ms"] = round((time.monotonic() - t0) * 1000.0, 3)
        return snap

    def cursor_pos(self) -> tuple[int, int]:
        c = self._query_json("j/cursorpos", None)
        if isinstance(c, dict) and "x" in c and "y" in c:
            return int(c["x"]), int(c["y"])
        return 0, 0

    def dpms_on(self, monitor: str = "") -> bool:
        st = self.state(fresh=False)
        mons = st.get("monitors") or []
        if not mons:
            return True
        if monitor:
            for m in mons:
                if m.get("name") == monitor:
                    return bool(m.get("dpmsStatus", True))
        focused = next((m for m in mons if m.get("focused")), mons[0])
        return bool(focused.get("dpmsStatus", True))

    def display_size(self, monitor: str = "") -> tuple[int, int]:
        st = self.state(fresh=False)
        mons = st.get("monitors") or []
        if not mons:
            return 1920, 1080
        if monitor:
            for m in mons:
                if m.get("name") == monitor:
                    return int(m.get("width", 1920)), int(m.get("height", 1080))
        focused = next((m for m in mons if m.get("focused")), mons[0])
        return int(focused.get("width", 1920)), int(focused.get("height", 1080))

    def desktop_bounds(self, monitor: str = "", logical: bool = False) -> tuple[int, int, int, int, int, int]:
        """Return (x0, y0, total_w, total_h, mon_x, mon_y) across enabled monitors.

        logical counts as Hyprland places windows and the cursor: a monitor is its pixels divided by its scale, turned if it is rotated."""
        st = self.state(fresh=False)
        mons = [m for m in (st.get("monitors") or []) if isinstance(m, dict) and not m.get("disabled")]
        if not mons:
            return 0, 0, 1920, 1080, 0, 0
        if logical:
            mons = [{**m, "width": w, "height": h} for m in mons for w, h in [logical_size(m)]]
        x0 = min(int(m.get("x", 0)) for m in mons)
        y0 = min(int(m.get("y", 0)) for m in mons)
        x1 = max(int(m.get("x", 0)) + int(m.get("width", 1920)) for m in mons)
        y1 = max(int(m.get("y", 0)) + int(m.get("height", 1080)) for m in mons)
        target_m = None
        if monitor:
            target_m = next((m for m in mons if m.get("name") == monitor), None)
        if target_m is None:
            target_m = next((m for m in mons if m.get("focused")), mons[0])
        return x0, y0, max(1, x1 - x0), max(1, y1 - y0), int(target_m.get("x", 0)), int(target_m.get("y", 0))

    def focused_monitor_name(self) -> str:
        st = self.state(fresh=False)
        mons = [m for m in (st.get("monitors") or []) if isinstance(m, dict) and not m.get("disabled")]
        if not mons:
            return ""
        focused = next((m for m in mons if m.get("focused")), mons[0])
        return str(focused.get("name") or "")

    def dispatch(self, commands: list[str]) -> dict:
        t0 = time.monotonic()
        if not commands:
            return {"ok": True, "reply": "", "latency_ms": 0.0}
        if len(commands) == 1:
            cmd = commands[0]
            if not cmd.startswith(("dispatch ", "keyword ", "[[BATCH]]")):
                cmd = "dispatch " + cmd
            reply = hypr_socket_request(self.sock1, cmd, timeout=1.0)
        else:
            joined = " ; ".join(c if c.startswith(("dispatch ", "keyword ")) else f"dispatch {c}" for c in commands)
            reply = hypr_socket_request(self.sock1, "[[BATCH]]" + joined, timeout=1.0)
        self._bump("dispatch")
        ok = "ok" in reply.lower() or reply.strip() == ""
        return {
            "ok": ok,
            "reply": reply.strip(),
            "latency_ms": round((time.monotonic() - t0) * 1000.0, 3),
            "fence": self.fence().to_dict(),
        }


# ---------- Sway binary i3-ipc client (for oma-use bg) ----------

def sway_ipc_send(sock: socket.socket, msg_type: int, payload: bytes = b"") -> tuple[int, bytes]:
    sock.sendall(I3_MAGIC + struct.pack("<II", len(payload), msg_type) + payload)
    hdr = b""
    while len(hdr) < 14:
        chunk = sock.recv(14 - len(hdr))
        if not chunk:
            raise OSError("Sway IPC closed")
        hdr += chunk
    if hdr[:6] != I3_MAGIC:
        raise OSError("Invalid Sway IPC magic")
    length, rtype = struct.unpack("<II", hdr[6:14])
    body = bytearray()
    while len(body) < length:
        chunk = sock.recv(min(65536, length - len(body)))
        if not chunk:
            raise OSError("Sway IPC truncated")
        body.extend(chunk)
    return rtype, bytes(body)


def sway_ipc_request(swaysock: str, msg_type: int, payload: bytes = b"", timeout: float = 1.0):
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(timeout)
    try:
        s.connect(swaysock)
        _, body = sway_ipc_send(s, msg_type, payload)
        return json.loads(body.decode("utf-8"))
    finally:
        s.close()


class SwayStateClient:
    """Persistent Sway binary i3-ipc state cache + SUBSCRIBE event listener for oma-use bg."""

    def __init__(self, display_id: str, swaysock: str) -> None:
        self.display_id = display_id
        self.swaysock = swaysock
        self._lock = threading.RLock()
        self._stop = threading.Event()
        self._generation = 1
        self._last_event = "init"
        self._dirty = True
        self._cache: dict = {}
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        if not self.swaysock or not os.path.exists(self.swaysock):
            return
        self.refresh(force=True)
        if self._thread is None:
            self._thread = threading.Thread(target=self._event_loop, name=f"oma-used-sway-{self.display_id}", daemon=True)
            self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    def _bump(self, reason: str) -> None:
        with self._lock:
            self._generation += 1
            self._last_event = reason
            self._dirty = True

    def _event_loop(self) -> None:
        while not self._stop.is_set():
            s = None
            try:
                s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                s.connect(self.swaysock)
                s.settimeout(1.0)
                sway_ipc_send(s, I3_SUBSCRIBE, json.dumps(["window", "workspace", "output"]).encode("utf-8"))
                s.setblocking(False)
                while not self._stop.is_set():
                    r, _, _ = select.select([s], [], [], 0.25)
                    if not r:
                        continue
                    s.setblocking(True)
                    s.settimeout(0.5)
                    hdr = b""
                    while len(hdr) < 14:
                        c = s.recv(14 - len(hdr))
                        if not c:
                            raise OSError("eof")
                        hdr += c
                    length, rtype = struct.unpack("<II", hdr[6:14])
                    body = bytearray()
                    while len(body) < length:
                        c = s.recv(min(65536, length - len(body)))
                        if not c:
                            raise OSError("eof")
                        body.extend(c)
                    s.setblocking(False)
                    ev = "sway_event"
                    try:
                        doc = json.loads(body.decode("utf-8"))
                        ev = f"{rtype & 0x7FFFFFFF}:{doc.get('change', '')}"
                    except Exception:
                        pass
                    self._bump(ev)
                    try:
                        self.refresh(force=True)
                    except Exception:
                        pass
            except Exception:
                self._stop.wait(0.5)
            finally:
                if s is not None:
                    try:
                        s.close()
                    except OSError:
                        pass

    def fence(self) -> DisplayFrameFence:
        with self._lock:
            return DisplayFrameFence(
                display_id=self.display_id,
                generation=self._generation,
                ts_ms=int(time.time() * 1000),
            )

    def refresh(self, force: bool = False) -> dict:
        with self._lock:
            if not force and not self._dirty and self._cache:
                return self._cache
        if not self.swaysock or not os.path.exists(self.swaysock):
            return {"compositor": "sway", "connected": False, "monitors": [], "windows": []}

        t0 = time.monotonic()
        outputs = sway_ipc_request(self.swaysock, I3_GET_OUTPUTS)
        tree = sway_ipc_request(self.swaysock, I3_GET_TREE)
        elapsed_ms = round((time.monotonic() - t0) * 1000.0, 3)

        mons = []
        for o in outputs if isinstance(outputs, list) else []:
            r = o.get("rect") or {}
            mons.append({
                "name": o.get("name", ""),
                "x": int(r.get("x", 0)),
                "y": int(r.get("y", 0)),
                "width": int(r.get("width", 1920)),
                "height": int(r.get("height", 1080)),
                "scale": float(o.get("scale", 1.0) or 1.0),
                "focused": bool(o.get("focused", False)),
                "dpmsStatus": bool(o.get("dpms", True)),
                "activeWorkspace": o.get("current_workspace"),
            })

        wins = []
        active_win = None

        def walk(node, ws_name=""):
            nonlocal active_win
            if node.get("type") == "workspace":
                ws_name = node.get("name", "")
            if node.get("type") in ("con", "floating_con") and node.get("pid"):
                r = node.get("rect") or {}
                focused = bool(node.get("focused"))
                wid = node.get("id")
                if focused:
                    active_win = str(wid)
                wins.append({
                    "id": wid,
                    "address": str(wid),
                    "pid": int(node.get("pid") or 0),
                    "app_id": node.get("app_id") or (node.get("window_properties") or {}).get("class") or "",
                    "class": node.get("app_id") or (node.get("window_properties") or {}).get("class") or "",
                    "title": node.get("name") or "",
                    "workspace": ws_name,
                    "floating": node.get("type") == "floating_con",
                    "fullscreen": bool(node.get("fullscreen_mode", 0)),
                    "focused": focused,
                    "rect": [int(r.get("x", 0)), int(r.get("y", 0)), int(r.get("width", 0)), int(r.get("height", 0))],
                })
            for ch in (node.get("nodes") or []) + (node.get("floating_nodes") or []):
                walk(ch, ws_name)

        if isinstance(tree, dict):
            walk(tree)

        snap = {
            "compositor": "sway",
            "connected": True,
            "monitors": mons,
            "activeWindow": active_win,
            "windows": wins,
            "refresh_ms": elapsed_ms,
        }
        with self._lock:
            self._cache = snap
            self._dirty = False
        return snap

    def state(self, fresh: bool = False) -> dict:
        t0 = time.monotonic()
        with self._lock:
            use_cache = (not fresh) and (not self._dirty) and bool(self._cache)
            snap = dict(self._cache) if use_cache else None
        if snap is None:
            snap = dict(self.refresh(force=True))
        snap["fence"] = self.fence().to_dict()
        snap["last_event"] = self._last_event
        snap["cached"] = use_cache
        snap["latency_ms"] = round((time.monotonic() - t0) * 1000.0, 3)
        return snap

    def dpms_on(self, monitor: str = "") -> bool:
        st = self.state(fresh=False)
        mons = st.get("monitors") or []
        if not mons:
            return True
        if monitor:
            for m in mons:
                if m.get("name") == monitor:
                    return bool(m.get("dpmsStatus", True))
        return bool(mons[0].get("dpmsStatus", True))

    def display_size(self, monitor: str = "") -> tuple[int, int]:
        st = self.state(fresh=False)
        mons = st.get("monitors") or []
        if not mons:
            return 1920, 1080
        if monitor:
            for m in mons:
                if m.get("name") == monitor:
                    return int(m.get("width", 1920)), int(m.get("height", 1080))
        return int(mons[0].get("width", 1920)), int(mons[0].get("height", 1080))

    def dispatch(self, commands: list[str]) -> dict:
        t0 = time.monotonic()
        if not commands:
            return {"ok": True, "reply": [], "latency_ms": 0.0}
        joined = "; ".join(commands)
        res = sway_ipc_request(self.swaysock, I3_RUN_COMMAND, joined.encode("utf-8"))
        self._bump("dispatch")
        ok = isinstance(res, list) and all(item.get("success", False) for item in res)
        return {
            "ok": ok,
            "reply": res,
            "latency_ms": round((time.monotonic() - t0) * 1000.0, 3),
            "fence": self.fence().to_dict(),
        }


# ---------- Instant <15ms Hardware Preemption (live mode ONLY, never bg) ----------

# Linux struct input_event on 64-bit: timeval(qq) + type(H) + code(H) + value(i) = 24 bytes
_INPUT_EVENT_FMT = "qqHHi"
_INPUT_EVENT_SIZE = struct.calcsize(_INPUT_EVENT_FMT)
_EV_KEY = 0x01
_EV_REL = 0x02
_KEY_ESC = 1


class HardwarePreemptor:
    """Detects physical user input or double-Esc on live runs in <15ms.

    NEVER armed in bg mode so live user input never interferes with hidden bg agents.
    Combines:
      1. Readable non-virtual /dev/input/event* devices (evdev key/mouse + double-Esc <=400ms).
      2. Live Hyprland cursor-drift polling (8ms cadence) when armed.
      3. Direct programmatic trigger (double-Esc IPC / signal).
    """

    def __init__(
        self,
        on_preempt,
        cursor_probe=None,
        double_esc_window_s: float = 0.40,
        poll_interval_s: float = 0.008,
        cursor_drift_px: int = 96,
    ) -> None:
        self._on_preempt = on_preempt
        self._cursor_probe = cursor_probe
        self._double_esc_window_s = double_esc_window_s
        self._poll_interval_s = poll_interval_s
        self._cursor_drift_px = cursor_drift_px
        self._lock = threading.RLock()
        self._armed = False
        self._preempted = False
        self._stop = threading.Event()
        self._expected_cursor: tuple[int, int] | None = None
        self._suppress_until = 0.0
        self._last_esc_t = 0.0
        self._fds: list[int] = []
        self._thread: threading.Thread | None = None

    def arm(self) -> None:
        old = self._thread
        if old is not None and self._stop.is_set() or self._preempted:
            self._stop.set()
            if old is not None and old is not threading.current_thread():
                old.join(timeout=0.2)  # one that is about to end must not be taken for a running watch
        with self._lock:
            self._armed = True
            self._preempted = False
            self._last_esc_t = 0.0
            # Brief grace window so natural cursor settle right after clicking/speaking
            # never self-preempts a brand-new live command.
            self._suppress_until = max(self._suppress_until, time.monotonic() + 1.2)
            self._expected_cursor = None
            if self._thread is None or not self._thread.is_alive():
                self._stop.clear()
                self._open_evdev_fds()
                self._thread = threading.Thread(target=self._watch_loop, name="oma-used-preempt", daemon=True)
                self._thread.start()

    def disarm(self) -> None:
        with self._lock:
            self._armed = False
            self._preempted = False
            self._stop.set()
            self._close_evdev_fds()

    def is_preempted(self) -> bool:
        with self._lock:
            return self._preempted

    def note_synthetic_input(self, cursor_xy: tuple[int, int] | None = None, hold_ms: float = 60.0) -> None:
        """Tell the detector about our own synthetic cursor move so we don't self-preempt."""
        with self._lock:
            if cursor_xy is not None:
                self._expected_cursor = cursor_xy
            self._suppress_until = max(self._suppress_until, time.monotonic() + hold_ms / 1000.0)

    def feed_key_event(self, keycode: int, pressed: bool, now: float | None = None) -> bool:
        """Process a physical key press (used by evdev watcher and unit tests)."""
        wall_t0 = time.monotonic()
        ts = wall_t0 if now is None else now
        with self._lock:
            if not self._armed or self._preempted:
                return False
            if ts < self._suppress_until:
                return False
            if pressed:
                if keycode == _KEY_ESC:
                    if ts - self._last_esc_t <= self._double_esc_window_s:
                        self._last_esc_t = 0.0
                        self._fire("double_esc", wall_t0)
                        return True
                    self._last_esc_t = ts
                    return False
                self._fire(f"physical_key:{keycode}", wall_t0)
                return True
        return False

    def feed_mouse_event(self, dx: int = 0, dy: int = 0, button: int = 0, now: float | None = None) -> bool:
        wall_t0 = time.monotonic()
        ts = wall_t0 if now is None else now
        with self._lock:
            if not self._armed or self._preempted:
                return False
            if ts < self._suppress_until:
                return False
            if button or abs(dx) >= 3 or abs(dy) >= 3:
                self._fire("physical_pointer", wall_t0)
                return True
        return False

    def trigger(self, reason: str = "manual_preempt") -> dict:
        return self._fire(reason, time.monotonic())

    def _fire(self, reason: str, event_ts: float) -> dict:
        with self._lock:
            self._preempted = True
            self._armed = False
        latency_ms = round(max(0.0, (time.monotonic() - event_ts) * 1000.0), 3)
        ev = {
            "event": "input.nack",
            "reason": reason,
            "latency_ms": latency_ms,
            "ts_ms": int(time.time() * 1000),
        }
        try:
            self._on_preempt(ev)
        except Exception:
            pass
        return ev

    def _open_evdev_fds(self) -> None:
        self._close_evdev_fds()
        for path in sorted(glob.glob("/dev/input/event*")):
            if not os.access(path, os.R_OK):
                continue
            # Skip virtual devices if sysfs name reveals virtual pointer/keyboard
            name_path = f"/sys/class/input/{os.path.basename(path)}/device/name"
            try:
                dev_name = open(name_path, "r", encoding="utf-8", errors="ignore").read().strip().lower()
                if "virtual" in dev_name or "ydotool" in dev_name:
                    continue
            except OSError:
                pass
            try:
                fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
                self._fds.append(fd)
            except OSError:
                pass

    def _close_evdev_fds(self) -> None:
        for fd in self._fds:
            try:
                os.close(fd)
            except OSError:
                pass
        self._fds.clear()

    def _watch_loop(self) -> None:
        while not self._stop.is_set():
            with self._lock:
                armed = self._armed
                fds = list(self._fds)
            if not armed:
                break
            if fds:
                try:
                    r, _, _ = select.select(fds, [], [], self._poll_interval_s)
                except OSError:
                    r = []
                for fd in r:
                    try:
                        raw = os.read(fd, _INPUT_EVENT_SIZE * 16)
                    except OSError:
                        continue
                    for off in range(0, len(raw) - _INPUT_EVENT_SIZE + 1, _INPUT_EVENT_SIZE):
                        _s, _us, etype, code, val = struct.unpack_from(_INPUT_EVENT_FMT, raw, off)
                        if etype == _EV_KEY and val == 1:
                            if self.feed_key_event(code, True):
                                return
                        elif etype == _EV_REL and abs(val) >= 3:
                            if self.feed_mouse_event(dx=val, dy=0):
                                return
            else:
                self._stop.wait(self._poll_interval_s)

            # Hyprland live cursor-drift fallback when evdev permissions aren't granted
            if self._cursor_probe:
                now = time.monotonic()
                with self._lock:
                    if not self._armed or now < self._suppress_until:
                        continue
                    expected = self._expected_cursor
                try:
                    cur = self._cursor_probe()
                except Exception:
                    continue
                if expected is not None and cur is not None:
                    if abs(cur[0] - expected[0]) >= self._cursor_drift_px or abs(cur[1] - expected[1]) >= self._cursor_drift_px:
                        self._fire("physical_pointer_drift", now)
                        return
                with self._lock:
                    if self._expected_cursor is None:
                        self._expected_cursor = cur
