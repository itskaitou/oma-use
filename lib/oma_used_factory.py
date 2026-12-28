#!/usr/bin/env python3
"""Dynamic 1..8 slot Computer Use Factory orchestrator & CLI for oma-use.

Multiplexes up to 8 concurrent isolated `oma-use bg` Wayland desktops (`bg:factory-slot-1..8`),
each with its own headless Sway compositor, virtual pointer, virtual keyboard, clipboard,
and AT-SPI2 bus — orchestrated through ONE resident `oma-used` AF_UNIX daemon.

Zero external dependencies (Python stdlib only). MIT License.
"""
from __future__ import annotations

import argparse
import base64
import collections
from dataclasses import dataclass, field
import json
import os
import shlex
import socket
import struct
import subprocess
import sys
import threading
import time
import urllib.parse
import uuid

_HERE = os.path.dirname(os.path.abspath(__file__))
_BIN_DIR = os.path.abspath(os.path.join(_HERE, "..", "bin"))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

from oma_use_bg_ax import http_json  # noqa: E402
from oma_use_telemetry import (  # noqa: E402
    append_slot_log,
    events_log_path,
    follow_events,
    format_event_line,
    log_event,
    read_events,
    serve_swarm_http,
    snap_swarm,
    update_bar_status,
)

MAX_FACTORY_SLOTS = 32
DEFAULT_MAX_SLOTS = 8
DEFAULT_SLOT_SIZE = "960x540"

SLOT_MB = 450          # one hidden display with a browser
SLOT_PEAK_MB = 900     # and where the graphics driver keeps much for each browser; held back until /proc/meminfo shows the real cost
MEMORY_KEEP_MB = 1500  # what stays free for the person's own work
SLOT_WARMUP_S = 25.0  # a slot younger than this has not taken its memory yet, so /proc/meminfo does not show it


def memory_available_mb() -> int | None:
    """What programs can still get without swapping; None if the kernel does not say."""
    try:
        with open(os.environ.get("OMA_USE_MEMINFO") or "/proc/meminfo", encoding="ascii", errors="replace") as fh:
            for line in fh:
                if line.startswith("MemAvailable:"):
                    return int(line.split()[1]) // 1024
    except (OSError, ValueError, IndexError):
        pass
    return None


def _ws_send_text(sock: socket.socket, text: str) -> None:
    """Send one masked RFC-6455 client text frame over a raw socket (stdlib only)."""
    payload = text.encode("utf-8")
    mask = os.urandom(4)
    hdr = bytearray([0x81])
    n = len(payload)
    if n < 126:
        hdr.append(0x80 | n)
    elif n < 65536:
        hdr.append(0x80 | 126)
        hdr.extend(struct.pack("!H", n))
    else:
        hdr.append(0x80 | 127)
        hdr.extend(struct.pack("!Q", n))
    hdr.extend(mask)
    masked = bytes(b ^ mask[i & 3] for i, b in enumerate(payload))
    sock.sendall(bytes(hdr) + masked)


def _cdp_navigate(port: int, url: str, timeout: float = 1.8) -> bool:
    """Navigate an existing isolated bg: Chromium tab in place via loopback CDP Page.navigate (<30ms)."""
    if not port or not url:
        return False
    try:
        targets = http_json(int(port), "/json", timeout=min(timeout, 1.0))
    except Exception:
        return False
    page_targets = [
        item for item in (targets or [])
        if isinstance(item, dict) and item.get("type") == "page" and item.get("webSocketDebuggerUrl")
    ]
    if not page_targets:
        return False
    # Close any stray target="_blank" popup tabs so Sway never shows two Chromium windows side-by-side!
    for extra in page_targets[1:]:
        tid = str(extra.get("id") or "")
        if tid:
            try:
                http_json(int(port), f"/json/close/{tid}", timeout=0.3)  # answers in words, not JSON
            except Exception:
                pass
    ws_url = str(page_targets[0]["webSocketDebuggerUrl"])
    parsed = urllib.parse.urlparse(ws_url)
    host = parsed.hostname or "127.0.0.1"
    if host not in ("127.0.0.1", "localhost", "::1"):
        return False
    ws_port = parsed.port or int(port)
    path = parsed.path or "/"
    if parsed.query:
        path += "?" + parsed.query
    sock = None
    try:
        sock = socket.create_connection((host, ws_port), timeout=timeout)
        sock.settimeout(timeout)
        key = base64.b64encode(os.urandom(16)).decode("ascii")
        req = (
            f"GET {path} HTTP/1.1\r\n"
            f"Host: {host}:{ws_port}\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\n"
            "Sec-WebSocket-Version: 13\r\n\r\n"
        )
        sock.sendall(req.encode("ascii"))
        hdr_buf = b""
        while b"\r\n\r\n" not in hdr_buf and len(hdr_buf) < 8192:
            chunk = sock.recv(1024)
            if not chunk:
                return False
            hdr_buf += chunk
        if b" 101 " not in hdr_buf.split(b"\r\n", 1)[0]:
            return False
        # Clear any `beforeunload` handler & dismiss any JS dialog before AND right after Page.navigate (e.g. Desmos addEventListener)!
        _ws_send_text(sock, json.dumps({"id": 1, "method": "Page.enable"}))
        _ws_send_text(sock, json.dumps({
            "id": 2,
            "method": "Runtime.evaluate",
            "params": {"expression": "window.onbeforeunload = null; true;"},
        }))
        _ws_send_text(sock, json.dumps({"id": 3, "method": "Page.handleJavaScriptDialog", "params": {"accept": True}}))
        _ws_send_text(sock, json.dumps({"id": 4, "method": "Page.navigate", "params": {"url": url}}))
        # Read frames briefly; auto-accept any Page.javascriptDialogOpening triggered by addEventListener("beforeunload")!
        sock.settimeout(min(timeout, 0.25))
        got_any = False
        for _ in range(6):
            try:
                ack = sock.recv(4096)
                if not ack:
                    break
                got_any = True
                if b"javascriptDialogOpening" in ack:
                    _ws_send_text(sock, json.dumps({"id": 5, "method": "Page.handleJavaScriptDialog", "params": {"accept": True}}))
                    continue
                if b'"id":4' in ack or b'"frameId"' in ack:
                    return True
            except socket.timeout:
                break
        return got_any
    except Exception:
        return False
    finally:
        if sock is not None:
            try:
                sock.close()
            except Exception:
                pass


@dataclass
class SwarmConfig:
    max_slots: int = DEFAULT_MAX_SLOTS
    default_size: str = DEFAULT_SLOT_SIZE
    tile_fps: int = 60
    tile_app_id: str = "dev.omause.slot"


def _default_config_path() -> str:
    env_p = os.environ.get("OMA_USE_CONFIG", "").strip()
    if env_p:
        return os.path.expanduser(env_p)
    xdg = os.environ.get("XDG_CONFIG_HOME", "").strip() or os.path.expanduser("~/.config")
    return os.path.join(xdg, "oma-use", "config.toml")


def load_swarm_config(config_path: str | None = None) -> SwarmConfig:
    """Load `[swarm]` concurrency threshold & tile settings from config.toml (safe cap 1..32)."""
    path = config_path or _default_config_path()
    max_slots = DEFAULT_MAX_SLOTS
    default_size = DEFAULT_SLOT_SIZE
    tile_fps = 60
    tile_app_id = "dev.omause.slot"

    if os.path.isfile(path):
        try:
            import tomllib
            with open(path, "rb") as fh:
                data = tomllib.load(fh)
            sec = data.get("swarm") if isinstance(data.get("swarm"), dict) else {}
            if not sec and isinstance(data.get("factory"), dict):
                sec = data["factory"]
            if sec.get("max_slots") is not None:
                max_slots = int(sec["max_slots"])
            if sec.get("default_size"):
                default_size = str(sec["default_size"])
            if sec.get("tile_fps") is not None:
                tile_fps = int(sec["tile_fps"])
            if sec.get("tile_app_id"):
                tile_app_id = str(sec["tile_app_id"])
        except Exception:
            pass

    env_max = os.environ.get("OMA_USE_SWARM_MAX_SLOTS", "").strip()
    if env_max:
        try:
            max_slots = int(env_max)
        except ValueError:
            pass

    return SwarmConfig(
        max_slots=max(1, min(MAX_FACTORY_SLOTS, max_slots)),
        default_size=default_size,
        tile_fps=max(4, min(120, tile_fps)),
        tile_app_id=tile_app_id,
    )


def _bg_swaysock(session: str) -> str:
    base_state = os.environ.get("OMA_USE_BG_STATE_DIR") or os.path.join(
        os.environ.get("XDG_STATE_HOME") or os.path.expanduser("~/.local/state"),
        "oma-use",
        "bg",
    )
    env_file = (
        os.path.join(base_state, "env")
        if session == "default"
        else os.path.join(base_state, "sessions", session, "env")
    )
    if os.path.isfile(env_file):
        try:
            with open(env_file, "r", encoding="utf-8", errors="replace") as fh:
                for line in fh:
                    if line.startswith("BG_SWAYSOCK="):
                        val = line.split("=", 1)[1].strip().strip("'\"")
                        if val and os.path.exists(val):
                            return val
        except OSError:
            pass
    return ""


def bg_swaymsg(session: str, sway_cmd: str, timeout: float = 3.0) -> tuple[bool, str]:
    """Execute a fast direct Sway IPC command inside a hidden `oma-use bg` session (<3ms)."""
    sock = _bg_swaysock(session)
    if not sock:
        return False, "swaysock_not_found"
    try:
        cp = subprocess.run(
            ["swaymsg", "-s", sock, sway_cmd],
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
        return cp.returncode == 0, (cp.stdout or cp.stderr or "").strip()
    except Exception as exc:
        return False, str(exc)

# 16 high-contrast distinct slot colors for virtual cursors, ripples & tile headers
SLOT_PALETTE: tuple[str, ...] = (
    "#38bdf8",  # slot-1:  cyan
    "#4ade80",  # slot-2:  emerald
    "#fbbf24",  # slot-3:  amber
    "#c084fc",  # slot-4:  violet
    "#fb7185",  # slot-5:  rose
    "#fb923c",  # slot-6:  orange
    "#2dd4bf",  # slot-7:  teal
    "#818cf8",  # slot-8:  indigo
    "#22d3ee",  # slot-9:  aqua
    "#a3e635",  # slot-10: lime
    "#f472b6",  # slot-11: pink
    "#facc15",  # slot-12: gold
    "#60a5fa",  # slot-13: sky
    "#34d399",  # slot-14: mint
    "#e879f9",  # slot-15: fuchsia
    "#f87171",  # slot-16: coral
)


def compute_grid(n: int) -> tuple[int, int]:
    """Compute balanced (cols, rows) auto-tiling layout for 0..32 active slots."""
    if n <= 0:
        return (0, 0)
    if n == 1:
        return (1, 1)
    if n == 2:
        return (2, 1)
    if n == 3:
        return (3, 1)
    if n == 4:
        return (2, 2)
    if n <= 6:
        return (3, 2)
    if n <= 8:
        return (4, 2)
    if n <= 12:
        return (4, 3)
    if n <= 16:
        return (4, 4)
    return (6, 4)


def parse_slot_range(range_str: str | None) -> tuple[int, int] | None:
    """Parse inclusive slot range like '1..8' or '9-16' into (start, end)."""
    if not range_str:
        return None
    raw = str(range_str).strip()
    sep = ".." if ".." in raw else ("-" if "-" in raw else None)
    if not sep:
        n = max(1, min(MAX_FACTORY_SLOTS, int(raw)))
        return (n, n)
    a_s, b_s = raw.split(sep, 1)
    a = max(1, min(MAX_FACTORY_SLOTS, int(a_s.strip())))
    b = max(1, min(MAX_FACTORY_SLOTS, int(b_s.strip())))
    return (min(a, b), max(a, b))


def _parse_size(size_str: str) -> tuple[int, int]:
    try:
        w_s, h_s = size_str.lower().split("x", 1)
        w, h = max(320, int(w_s)), max(240, int(h_s))
        return w, h
    except Exception:
        return 960, 540


def _locate_bg_bin() -> str:
    for cand in (
        os.path.join(_BIN_DIR, "oma-use-bg"),
        os.path.expanduser("~/.local/bin/oma-use-bg"),
    ):
        if os.path.isfile(cand) and os.access(cand, os.X_OK):
            return cand
    return "oma-use-bg"


@dataclass
class FactoryJob:
    job_id: str
    goal: str
    name: str = ""
    allow: list[str] = field(default_factory=list)
    url: str = ""
    cmd: list[str] = field(default_factory=list)
    size: str = DEFAULT_SLOT_SIZE
    reap_delay_s: float = 1.4
    keep_open: bool = False
    max_steps: int = 0
    confirm_irreversible: bool = False
    force: bool = False  # start it also when memory is short
    ask: bool = False  # wait for a person when SafetyGuard stops an action, instead of ending the job
    mode: str = "run"  # "run" | "attach"
    session_override: str = ""
    preferred_slot: int | None = None
    submitted_at: float = field(default_factory=time.time)

    def to_dict(self) -> dict:
        return {
            "job_id": self.job_id,
            "name": self.name or self.goal[:36],
            "goal": self.goal,
            "allow": list(self.allow),
            "url": self.url,
            "size": self.size,
            "mode": self.mode,
            "submitted_at": self.submitted_at,
        }


@dataclass
class FactorySlot:
    slot_num: int
    slot_id: str
    session: str
    target: str
    job: FactoryJob
    color: str
    width: int
    height: int
    state: str = "starting"  # starting | running | safety_paused | done | failed | closing
    ready: bool = False      # True once bg compositor + initial app window are mapped
    warm: bool = False       # True once bg Sway compositor is alive for in-place warm reuse
    app_kind: str = ""       # "browser" | "native" | ""
    cdp_port: int = 0        # isolated loopback CDP port for <30ms in-place Chromium navigation
    recycle_count: int = 0
    step: int = 0
    step_label: str = "Booting isolated Wayland desktop..."
    actions_count: int = 0
    cursor_x: int = 0
    cursor_y: int = 0
    started_at: float = field(default_factory=time.monotonic)
    opened_at: float = field(default_factory=time.monotonic)  # not reset when the slot takes its next job
    wall_started_at: float = field(default_factory=time.time)
    finished_at: float | None = None
    safety_category: str = ""
    safety_reason: str = ""
    gate_id: str = ""  # the question that waits for a person (oma_use_approval)
    summary: str = ""
    error: str = ""
    ripples: list[dict] = field(default_factory=list)
    last_activity_at: float = field(default_factory=time.monotonic)
    recent_action_ts: list[float] = field(default_factory=list)
    _stop_event: threading.Event = field(default_factory=threading.Event, repr=False)
    _job_cancel_event: threading.Event = field(default_factory=threading.Event, repr=False)
    _wake_event: threading.Event = field(default_factory=threading.Event, repr=False)
    _done_event: threading.Event = field(default_factory=threading.Event, repr=False)
    _closed_event: threading.Event = field(default_factory=threading.Event, repr=False)
    _pending_job: FactoryJob | None = field(default=None, repr=False)
    _finalizing: bool = field(default=False, repr=False)
    _recycling: bool = field(default=False, repr=False)

    @property
    def elapsed_ms(self) -> int:
        end = self.finished_at if self.finished_at is not None else time.monotonic()
        return max(0, int(round((end - self.started_at) * 1000.0)))

    def prune_ripples(self, now: float | None = None) -> None:
        t = time.monotonic() if now is None else now
        self.ripples = [r for r in self.ripples if (t - r["ts"]) < 0.75]
        self.recent_action_ts = [ts for ts in self.recent_action_ts if (t - ts) < 3.0]

    def to_dict(self) -> dict:
        now = time.monotonic()
        self.prune_ripples(now)
        return {
            "slot_num": self.slot_num,
            "slot_id": self.slot_id,
            "job_id": self.job.job_id,
            "session": self.session,
            "target": self.target,
            "name": self.job.name or self.slot_id,
            "goal": self.job.goal,
            "allow": list(self.job.allow),
            "color": self.color,
            "width": self.width,
            "height": self.height,
            "state": self.state,
            "ready": self.ready,
            "warm": self.warm,
            "recycle_count": self.recycle_count,
            "step": self.step,
            "step_label": self.step_label,
            "actions_count": self.actions_count,
            "recent_actions": len(self.recent_action_ts),
            "last_activity_ms_ago": max(0, int(round((now - self.last_activity_at) * 1000.0))),
            "cursor": {"x": self.cursor_x, "y": self.cursor_y},
            "elapsed_ms": self.elapsed_ms,
            "safety_category": self.safety_category,
            "safety_reason": self.safety_reason,
            "gate_id": self.gate_id,
            "summary": self.summary,
            "error": self.error,
            "ripples": [
                {"x": r["x"], "y": r["y"], "label": str(r.get("label") or ""), "age_ms": int(round((now - r["ts"]) * 1000.0))}
                for r in self.ripples
            ],
        }


class FactoryManager:
    """Thread-safe 1..32 slot orchestrator hosted inside `oma-used` (default 16 slots)."""

    def __init__(
        self,
        max_slots: int | None = None,
        rpc_fn=None,
        close_ctx_fn=None,
        bg_bin: str | None = None,
        job_runner=None,
    ) -> None:
        self._lock = threading.RLock()
        eff_max = load_swarm_config().max_slots if max_slots is None else int(max_slots)
        self.max_slots = max(1, min(MAX_FACTORY_SLOTS, eff_max))
        self._rpc_fn = rpc_fn
        self._close_ctx_fn = close_ctx_fn
        self._bg_bin = bg_bin or _locate_bg_bin()
        self._job_runner = job_runner  # optional override for deterministic unit tests

        self._slots: dict[int, FactorySlot] = {}
        self._target_to_slot: dict[str, int] = {}
        self._queue: collections.deque[FactoryJob] = collections.deque()
        self._events: collections.deque[dict] = collections.deque(maxlen=1024)
        self._seq = 0
        self._total_actions = 0
        self._total_completed = 0
        self._total_submitted = 0
        self._total_recycles = 0
        self._history: collections.deque[dict] = collections.deque(maxlen=64)
        self._voice_focus_slot: str = ""
        self._voice_focus_locked: bool = False
        self._mem_fn = memory_available_mb if job_runner is None else (lambda: None)  # a stand-in runner opens no displays

    def _emit(self, event_type: str, slot: FactorySlot | None = None, **extra) -> dict:
        with self._lock:
            self._seq += 1
            ev = {
                "seq": self._seq,
                "event": event_type,
                "ts_ms": int(time.time() * 1000),
            }
            if slot is not None:
                ev["slot_id"] = slot.slot_id
                ev["slot_num"] = slot.slot_num
                ev["job_id"] = slot.job.job_id
                ev["target"] = slot.target
                ev["name"] = slot.job.name or slot.slot_id
                ev["color"] = slot.color
                ev["state"] = slot.state
            ev.update(extra)
            self._events.append(ev)
            if event_type in ("slot.opened", "slot.started", "slot.recycled", "slot.safety_paused", "slot.done", "slot.closed"):
                if self._job_runner is None or os.environ.get("OMA_USE_BAR_STATUS") == "1":
                    self._sync_bar_status_locked()
            return ev

    def _sync_bar_status_locked(self) -> None:
        tasks = []
        paused_slot = None
        for k in sorted(self._slots):
            s = self._slots[k]
            if s.state in ("starting", "running", "safety_paused"):
                title = (s.job.name or s.job.goal or s.slot_id).strip()[:56]
                tasks.append({
                    "id": s.slot_id,
                    "slotNum": s.slot_num,
                    "session": s.session,
                    "title": title,
                    "where": "workspace 8",
                    "state": s.state,
                })
                if s.state == "safety_paused" and paused_slot is None:
                    paused_slot = s
        update_bar_status("swarm", {
            "active": bool(tasks),
            "count": len(tasks),
            "tasks": tasks[:8],
        })
        if paused_slot is not None:
            title = (paused_slot.job.name or paused_slot.slot_id).strip()[:48]
            reason = (paused_slot.safety_reason or "Protected field. It will not act here without you.").strip()[:120]
            update_bar_status("safety", {
                "paused": True,
                "source": "swarm",
                "slotId": paused_slot.slot_id,
                "title": f"Paused on {title}",
                "detail": reason,
                "category": str(paused_slot.safety_category or "policy"),
            })
        else:
            update_bar_status("safety", {"paused": False, "slotId": "", "title": "", "detail": "", "category": ""})

    def configure(self, max_slots: int | None = None) -> dict:
        with self._lock:
            if max_slots is not None:
                self.max_slots = max(1, min(MAX_FACTORY_SLOTS, int(max_slots)))
            self._drain_queue_locked()
            free = self._mem_fn()
            fits = None if free is None else max(1, len(self._slots) + (free - MEMORY_KEEP_MB) // SLOT_MB)
            return {"ok": True, "max_slots": self.max_slots, "fits_in_memory": fits}

    def submit(
        self,
        goal: str,
        name: str = "",
        allow: list[str] | None = None,
        url: str = "",
        cmd: list[str] | None = None,
        size: str = "",
        reap_delay_s: float = 1.4,
        keep_open: bool = False,
        max_steps: int = 0,
        confirm_irreversible: bool = False,
        force: bool = False,
        ask: bool = False,
        mode: str = "run",
        session: str = "",
        slot_num: int | None = None,
        replace: bool = False,
    ) -> dict:
        clean_goal = str(goal or "").strip()
        if not clean_goal and mode == "run":
            return {"ok": False, "error": "empty_goal", "detail": "Provide a goal string for factory submit."}
        pref = int(slot_num) if slot_num is not None else None
        job = FactoryJob(
            job_id=f"job-{uuid.uuid4().hex[:8]}",
            goal=clean_goal or (name or "interactive-slot"),
            name=str(name or "").strip(),
            allow=[str(c).strip().lower() for c in (allow or []) if str(c).strip()],
            url=str(url or "").strip(),
            cmd=[str(x) for x in (cmd or []) if str(x)],
            size=str(size or load_swarm_config().default_size),
            reap_delay_s=max(0.0, float(reap_delay_s)),
            keep_open=bool(keep_open),
            max_steps=max(0, int(max_steps)),
            confirm_irreversible=bool(confirm_irreversible),
            force=bool(force),
            ask=bool(ask),
            mode="attach" if mode == "attach" else "run",
            session_override=str(session or "").strip(),
            preferred_slot=pref,
        )
        closing_to_wait: FactorySlot | None = None
        with self._lock:
            self._total_submitted += 1
            if replace and pref is not None and pref in self._slots:
                victim = self._slots[pref]
                if not victim._finalizing:
                    old_jid = victim.job.job_id
                    victim._pending_job = job
                    victim._job_cancel_event.set()
                    victim._wake_event.set()
                    append_slot_log(
                        victim.slot_id,
                        f"redirect_midflight {old_jid}->{job.job_id} name={job.name!r} url={job.url!r} cmd={job.cmd!r}",
                    )
                    return {
                        "ok": True,
                        "queued": False,
                        "redirected": True,
                        "preempted_job_id": old_jid,
                        "slot_id": victim.slot_id,
                        "slot_num": victim.slot_num,
                        "job_id": job.job_id,
                        "session": victim.session,
                        "target": victim.target,
                        "color": victim.color,
                        "active_count": len(self._slots),
                        "max_slots": self.max_slots,
                    }
            free_num = self._next_free_slot_locked(preferred=pref, job=job)
            if free_num is None:
                # Zero-flicker warm in-place reuse of any idle finished keep_open slot (0 tile respawns, 0 arrange!)
                reusable = [
                    s for s in self._slots.values()
                    if s.job.keep_open
                    and s.job.mode == "run"
                    and s.state in ("done", "failed", "safety_paused")
                    and not s.gate_id
                    and not s._finalizing
                    and s._pending_job is None
                ]
                if reusable and job.mode == "run":
                    reusable.sort(key=lambda s: s.finished_at or s.started_at)
                    victim = reusable[0]
                    self._recycle_slot_in_place_locked(victim, job, from_submit=True)
                    victim._wake_event.set()
                    return {
                        "ok": True,
                        "queued": False,
                        "recycled_in_place": True,
                        "slot_id": victim.slot_id,
                        "slot_num": victim.slot_num,
                        "job_id": job.job_id,
                        "session": victim.session,
                        "target": victim.target,
                        "color": victim.color,
                        "active_count": len(self._slots),
                        "max_slots": self.max_slots,
                    }
                in_flight_closing = [s for s in self._slots.values() if s._finalizing]
                if in_flight_closing:
                    in_flight_closing.sort(key=lambda s: s.finished_at or s.started_at)
                    closing_to_wait = in_flight_closing[0]
        if closing_to_wait is not None:
            closing_to_wait._closed_event.wait(timeout=18.0)

        with self._lock:
            free_num = self._next_free_slot_locked(preferred=pref, job=job)
            if free_num is None:
                short = len(self._slots) < self.max_slots  # a slot is free, memory is not
                self._queue.append(job)
                self._emit("slot.queued", job_id=job.job_id, name=job.name, queue_pos=len(self._queue))
                log_event(
                    "swarm.slot.state",
                    job_id=job.job_id,
                    name=job.name,
                    state="queued",
                    queue_pos=len(self._queue),
                )
                return {
                    "ok": True,
                    "queued": True,
                    "job_id": job.job_id,
                    "queue_position": len(self._queue),
                    "waiting_for": "memory" if short else "slot",
                    "active_count": len(self._slots),
                    "max_slots": self.max_slots,
                }
            slot = self._allocate_slot_locked(free_num, job)
            return {
                "ok": True,
                "queued": False,
                "slot_id": slot.slot_id,
                "slot_num": slot.slot_num,
                "job_id": job.job_id,
                "session": slot.session,
                "target": slot.target,
                "color": slot.color,
                "active_count": len(self._slots),
                "max_slots": self.max_slots,
            }

    def _fits_in_memory_locked(self) -> bool:
        """Whether one more slot leaves the desktop enough. The first one may always start, or nothing ever would."""
        own = [s for s in self._slots.values() if s.job.mode == "run"]
        free = self._mem_fn() if own else None
        if free is None:
            return True
        young = sum(time.monotonic() - s.opened_at < SLOT_WARMUP_S for s in own)
        return free - young * SLOT_PEAK_MB - SLOT_MB >= MEMORY_KEEP_MB

    def _next_free_slot_locked(self, preferred: int | None = None, job: FactoryJob | None = None) -> int | None:
        if len(self._slots) >= self.max_slots:
            return None
        if job is not None and job.mode == "run" and not job.force and not self._fits_in_memory_locked():
            return None
        if preferred is not None and 1 <= preferred <= self.max_slots and preferred not in self._slots:
            return preferred
        for n in range(1, self.max_slots + 1):
            if n not in self._slots:
                return n
        return None

    def _allocate_slot_locked(self, slot_num: int, job: FactoryJob) -> FactorySlot:
        slot_id = f"slot-{slot_num}"
        session = job.session_override or f"factory-{slot_id}"
        target = f"bg:{session}"
        w, h = _parse_size(job.size)
        color = SLOT_PALETTE[(slot_num - 1) % len(SLOT_PALETTE)]
        slot = FactorySlot(
            slot_num=slot_num,
            slot_id=slot_id,
            session=session,
            target=target,
            job=job,
            color=color,
            width=w,
            height=h,
            cursor_x=w // 2,
            cursor_y=h // 2,
        )
        self._slots[slot_num] = slot
        self._target_to_slot[target] = slot_num
        self._emit("slot.opened", slot, width=w, height=h, goal=job.goal)
        log_event(
            "swarm.slot.spawn",
            slot_id=slot_id,
            slot_num=slot_num,
            job_id=job.job_id,
            name=job.name or slot_id,
            url=job.url,
            cmd=job.cmd if job.cmd else None,
            goal=job.goal,
            size=f"{w}x{h}",
            keep_open=job.keep_open,
        )
        append_slot_log(slot_id, f"spawn job={job.job_id} name={job.name!r} url={job.url!r} cmd={job.cmd!r} goal={job.goal!r}")
        threading.Thread(target=self._run_slot_worker, args=(slot,), daemon=True).start()
        return slot

    def _bg_cmd(self, session: str, *args: str, timeout: float = 30.0, check: bool = True) -> subprocess.CompletedProcess:
        cmd = [self._bg_bin, "--session", session, *args]
        return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, check=check)

    def _recycle_slot_in_place_locked(self, slot: FactorySlot, next_job: FactoryJob, from_submit: bool = False) -> dict:
        """Transition an active warm slot to `next_job` in place — ZERO GTK4 tile close/reopen, ZERO arrange flash."""
        old_job = slot.job
        self._history.append({
            "slot_id": slot.slot_id,
            "job_id": old_job.job_id,
            "name": old_job.name or slot.slot_id,
            "actions_count": slot.actions_count,
            "elapsed_ms": slot.elapsed_ms,
            "safety_category": slot.safety_category,
            "summary": slot.summary,
            "error": slot.error,
        })
        slot.job = next_job
        slot.state = "running"
        slot.step = 0
        slot.actions_count = 0
        slot.summary = ""
        slot.error = ""
        slot.safety_category = ""
        slot.safety_reason = ""
        slot.step_label = (next_job.name or next_job.goal)[:48]
        slot.started_at = time.monotonic()
        slot.wall_started_at = time.time()
        slot.finished_at = None
        slot.last_activity_at = slot.started_at
        slot.recycle_count += 1
        slot._recycling = False
        if from_submit:
            slot._pending_job = next_job
        self._total_recycles += 1
        info = {
            "from_job": old_job.job_id,
            "to_job": next_job.job_id,
            "name": next_job.name or slot.slot_id,
            "url": next_job.url,
            "cmd": next_job.cmd if next_job.cmd else None,
            "recycle_count": slot.recycle_count,
        }
        self._emit("slot.recycled", slot, **info)
        log_event("swarm.slot.recycle", slot_id=slot.slot_id, slot_num=slot.slot_num, **info)
        append_slot_log(
            slot.slot_id,
            f"recycle_in_place #{slot.recycle_count} {old_job.job_id}->{next_job.job_id} name={next_job.name!r} url={next_job.url!r} cmd={next_job.cmd!r}",
        )
        return info

    def _ensure_bg_started(self, slot: FactorySlot, recycle: bool = False) -> str:
        from oma_used_wayland import read_shm_signature, resolve_shm_path, wait_shm_settle

        shm_path = resolve_shm_path(slot.target)
        base_sig = read_shm_signature(shm_path) if recycle else b""

        launch_url = slot.job.url
        if not launch_url and not slot.job.cmd and slot.job.mode == "run":
            launch_url = "https://duckduckgo.com/"

        # Fast Warm Path A: browser -> browser in-place CDP Page.navigate (<35ms, ZERO Sway/Chromium/tile restart!)
        if recycle and slot.warm and slot.app_kind == "browser" and launch_url and slot.cdp_port:
            if _cdp_navigate(slot.cdp_port, launch_url, timeout=0.8):
                wait_shm_settle(
                    shm_path,
                    baseline_sig=base_sig,
                    quiet_ms=30.0,
                    max_wait_s=0.35,
                    no_change_timeout_s=0.30,
                    cancel_event=slot._stop_event,
                )
                return "browser_cdp"

        # Ensure Sway compositor is running (cold boot only; warm slots keep the exact same Sway + SHM alive!)
        if not (recycle and slot.warm):
            st = self._bg_cmd(slot.session, "status", timeout=8.0, check=False)
            if st.returncode != 0:
                self._bg_cmd(slot.session, "start", "--size", f"{slot.width}x{slot.height}", timeout=25.0, check=True)
                bg_swaymsg(
                    slot.session,
                    "output * bg #111318 solid_color; gaps inner all set 0; gaps outer all set 0; default_border none; default_floating_border none",
                    timeout=4.0,
                )
            slot.warm = True
        else:
            # Fast Warm Path B: close ONLY the old app window(s) inside the SAME running Sway compositor!
            bg_swaymsg(slot.session, "[all] kill", timeout=3.0)
            slot._stop_event.wait(timeout=0.09)

        if launch_url:
            self._bg_cmd(
                slot.session, "run", "--wait", "--", "chromium",
                "--ozone-platform=wayland",
                f"--app={launch_url}",
                f"--window-size={slot.width},{slot.height}",
                "--force-device-scale-factor=1",
                "--disable-infobars",
                "--disable-extensions",
                "--disable-component-extensions-with-background-pages",
                "--disable-session-crashed-bubble",
                "--no-first-run",
                "--no-default-browser-check",
                timeout=25.0,
                check=True,
            )
            bg_swaymsg(slot.session, "gaps inner all set 0; gaps outer all set 0; [all] border none", timeout=3.0)
            slot.app_kind = "browser"
            slot.cdp_port = self._wait_cdp_port(slot)
            if recycle:
                wait_shm_settle(shm_path, baseline_sig=base_sig, quiet_ms=110.0, max_wait_s=1.2, no_change_timeout_s=0.45, cancel_event=slot._stop_event)
            else:
                slot._stop_event.wait(timeout=0.45)
                wait_shm_settle(shm_path, baseline_sig=base_sig, quiet_ms=140.0, max_wait_s=2.5, no_change_timeout_s=0.8, cancel_event=slot._stop_event)
        elif slot.job.cmd:
            self._bg_cmd(slot.session, "run", "--wait", "--", *slot.job.cmd, timeout=25.0, check=True)
            bg_swaymsg(slot.session, "gaps inner all set 0; gaps outer all set 0; [all] border none", timeout=3.0)
            slot.app_kind = "native"
            slot.cdp_port = 0
            if recycle:
                wait_shm_settle(shm_path, baseline_sig=base_sig, quiet_ms=40.0, max_wait_s=0.35, no_change_timeout_s=0.25, cancel_event=slot._stop_event)
            else:
                slot._stop_event.wait(timeout=0.25)
        return "sway_in_place" if recycle else "cold_boot"

    def _wait_cdp_port(self, slot: FactorySlot, timeout: float = 3.0) -> int:
        """The debugging port `oma-use bg run` gave the slot's browser; 0 if it does not answer in time."""
        from oma_use_bg_cdp import session_port
        end = time.monotonic() + timeout
        while not (port := session_port(slot.session)) and time.monotonic() < end and not slot._stop_event.wait(0.05):
            pass
        return port

    def _on_gate(self, slot: FactorySlot, info: dict | None) -> None:
        """A job waits for a person (info says for what), or goes on (None)."""
        with self._lock:
            if slot._finalizing:
                return
            slot.gate_id = str((info or {}).get("gate_id") or "")
            slot.safety_category = str((info or {}).get("category") or "")
            slot.safety_reason = f"Waiting for approval: {info['action']} '{info['label']}'" if info else ""
            slot.state = "safety_paused" if info else "running"
            slot.step_label = f"⚠ Approve {info['category']}?" if info else slot.job.goal[:48]
            slot.last_activity_at = time.monotonic()
            if info:
                self._emit("slot.safety_paused", slot, category=slot.safety_category, reason=slot.safety_reason, gate_id=slot.gate_id)
            else:
                self._emit("slot.step", slot, step=slot.step, label=slot.step_label)

    def _stop_bg_session(self, slot: FactorySlot) -> None:
        if self._close_ctx_fn is not None:
            try:
                self._close_ctx_fn(slot.target)
            except Exception:
                pass
        if self._job_runner is not None:
            return
        try:
            self._bg_cmd(slot.session, "stop", timeout=15.0, check=False)
        except Exception:
            pass
        # Second cleanup pass ensures any SHM stream opened by a viewer mid-teardown is unlinked cleanly.
        if self._close_ctx_fn is not None:
            try:
                self._close_ctx_fn(slot.target)
            except Exception:
                pass

    def _run_slot_worker(self, slot: FactorySlot) -> None:
        try:
            if slot.job.mode == "attach" and self._job_runner is None:
                self._ensure_bg_started(slot, recycle=False)
                with self._lock:
                    if not slot._stop_event.is_set():
                        slot.state = "running"
                        slot.ready = True
                        slot.step_label = "Active"
                self._emit("slot.step", slot, step=1, label="Active")
                slot._stop_event.wait()
                return

            first_job = True
            while not slot._stop_event.is_set():
                t_rec = time.monotonic()
                try:
                    if self._job_runner is not None:
                        with self._lock:
                            slot.state = "running"
                            slot.ready = True
                            slot.warm = True
                            slot.step_label = "Running..."
                        if not first_job:
                            log_event(
                                "swarm.slot.recycle_ready",
                                slot_id=slot.slot_id,
                                job_id=slot.job.job_id,
                                transition="mock_in_place",
                                recycle_ms=round((time.monotonic() - t_rec) * 1000.0, 2),
                            )
                        self._emit("slot.step", slot, step=1, label=slot.step_label)
                        res = self._job_runner(slot)
                        if slot._stop_event.is_set():
                            return
                        res_dict = res if isinstance(res, dict) else {"ok": True, "status": "done"}
                    else:
                        transition = self._ensure_bg_started(slot, recycle=not first_job)
                        if slot._stop_event.is_set():
                            return
                        if not first_job:
                            rec_ms = round((time.monotonic() - t_rec) * 1000.0, 2)
                            log_event(
                                "swarm.slot.recycle_ready",
                                slot_id=slot.slot_id,
                                job_id=slot.job.job_id,
                                name=slot.job.name or slot.slot_id,
                                transition=transition,
                                recycle_ms=rec_ms,
                            )
                            append_slot_log(slot.slot_id, f"recycle_ready transition={transition} recycle_ms={rec_ms}")
                        with self._lock:
                            slot.state = "running"
                            slot.ready = True
                            slot.step_label = slot.job.goal[:48]
                        self._emit("slot.step", slot, step=1, label=slot.step_label)
                        if first_job:
                            # Let the GTK4 tile viewer map on Hyprland and snap Sway to native 1:1 resolution before Step 1 fires.
                            slot._job_cancel_event.wait(timeout=1.35)
                            if slot._stop_event.is_set():
                                return
                            with self._lock:
                                slot.started_at = time.monotonic()

                        import oma_use_runner as runner

                        def _on_step(info: dict) -> None:
                            if slot._stop_event.is_set() or slot._finalizing:
                                return
                            if info.get("subtier") == "cdp":  # no input.* RPC tells about these
                                at = info.get("target_xy")
                                self.note_input(slot.target, "input.click" if at and info["raw_action"] != "scroll" else "input.move" if at else "input.cdp", {
                                    "label": str((info.get("action") or {}).get("label") or info["raw_action"]),
                                    **({"x": at[0] * slot.width // 1000, "y": at[1] * slot.height // 1000} if at else {}),
                                })
                            with self._lock:
                                slot.step = int(info.get("step") or slot.step)
                            log_event(
                                "swarm.slot.action",
                                slot_id=slot.slot_id,
                                job_id=slot.job.job_id,
                                step=info.get("step"),
                                sub=info.get("sub"),
                                subtier=info.get("subtier"),
                                raw_action=info.get("raw_action"),
                                target_xy=info.get("target_xy"),
                                latency_ms=info.get("latency_ms"),
                                ok=info.get("ok"),
                                error=info.get("error"),
                            )
                            append_slot_log(
                                slot.slot_id,
                                f"step={info.get('step')} subtier={info.get('subtier')} act={info.get('raw_action')} "
                                f"xy={info.get('target_xy')} ms={info.get('latency_ms')} ok={info.get('ok')} err={info.get('error') or ''}",
                            )

                        from oma_use_bg_cdp import gate_approval
                        res_dict = runner.run_goal(
                            goal=slot.job.goal,
                            mode="bg",
                            session=slot.session,
                            max_steps=slot.job.max_steps,
                            confirm_irreversible=slot.job.confirm_irreversible,
                            allow_categories=slot.job.allow,
                            rpc_fn=self._rpc_fn,
                            on_step=_on_step,
                            cancel_event=slot._job_cancel_event,
                            active_slots_fn=lambda: len(self._slots),
                            approval_fn=gate_approval(slot.session, slot._job_cancel_event, on_wait=lambda info: self._on_gate(slot, info)) if slot.job.ask else None,
                        )
                        if slot._stop_event.is_set():
                            return
                        with self._lock:
                            if slot._pending_job is not None:
                                nxt = slot._pending_job
                                slot._pending_job = None
                                slot._job_cancel_event.clear()
                                self._recycle_slot_in_place_locked(slot, nxt, from_submit=False)
                                first_job = False
                                continue
                except Exception as exc:
                    if slot._stop_event.is_set():
                        return
                    err_msg = f"{type(exc).__name__}: {exc}"
                    append_slot_log(slot.slot_id, f"EXCEPTION {err_msg}")
                    res_dict = {"ok": False, "status": "failed", "error": err_msg}

                should_continue = self._record_result_and_maybe_recycle(slot, res_dict)
                if not should_continue:
                    return
                first_job = False
        except Exception as exc:
            if not slot._stop_event.is_set():
                err_msg = f"{type(exc).__name__}: {exc}"
                append_slot_log(slot.slot_id, f"EXCEPTION {err_msg}")
                self._record_result_and_maybe_recycle(slot, {"ok": False, "status": "failed", "error": err_msg})
        finally:
            slot._done_event.set()

    def _pop_next_job_for_slot_locked(self, slot: FactorySlot) -> FactoryJob | None:
        """Prefer a queued job matching this warm slot's app kind (browser vs native) to avoid Chromium cold-boots."""
        if not self._queue:
            return None
        want_browser = slot.warm and slot.app_kind == "browser"
        want_native = slot.warm and slot.app_kind == "native"
        if want_browser or want_native:
            for idx, job in enumerate(self._queue):
                is_native = bool(job.cmd and not job.url)
                if (want_browser and not is_native) or (want_native and is_native):
                    del self._queue[idx]
                    return job
        return self._queue.popleft()

    def _record_result_and_maybe_recycle(self, slot: FactorySlot, res: dict) -> bool:
        """Record completion and either recycle this warm slot in place (return True) or finalize & close (False)."""
        status = str(res.get("status") or ("done" if res.get("ok") else "failed"))
        with self._lock:
            slot.finished_at = time.monotonic()
            if status == "blocked_safety":
                slot.state = "safety_paused"
                slot.safety_category = str(res.get("category") or "safety")
                slot.safety_reason = str(res.get("reason") or "Blocked by SafetyGuard")
                slot.step_label = f"⚠ SafetyGuard ({slot.safety_category})"
                self._emit(
                    "slot.safety_paused",
                    slot,
                    category=slot.safety_category,
                    reason=slot.safety_reason,
                )
            elif res.get("ok"):
                slot.state = "done"
                slot.summary = str(res.get("summary") or "Completed")
                slot.step_label = "✓ Done"
                self._total_completed += 1
                self._emit("slot.done", slot, ok=True, summary=slot.summary, elapsed_ms=slot.elapsed_ms)
            else:
                slot.state = "failed"
                slot.error = str(res.get("reason") or res.get("error") or status)
                slot.step_label = f"Failed ({status})"
                self._emit("slot.done", slot, ok=False, error=slot.error, elapsed_ms=slot.elapsed_ms)

        visited_path = [str(v) for v in (res.get("visited") or []) if str(v).strip()]
        log_event(
            "swarm.slot.state",
            slot_id=slot.slot_id,
            job_id=slot.job.job_id,
            state=slot.state,
            elapsed_ms=slot.elapsed_ms,
            steps_count=slot.step,
            actions_count=slot.actions_count,
            visited=visited_path or None,
            summary=slot.summary or None,
            safety_category=slot.safety_category or None,
            error=slot.error or slot.safety_reason or None,
        )
        append_slot_log(
            slot.slot_id,
            f"state={slot.state} steps={slot.step} elapsed_ms={slot.elapsed_ms} actions={slot.actions_count} "
            f"path={' -> '.join(visited_path)!r} summary={slot.summary!r} error={slot.error or slot.safety_reason!r}",
        )

        # Immediately pull next queued job INTO THIS EXACT WARM SLOT (0 GTK4 respawns, 0 arrange flash!)
        with self._lock:
            if not slot._stop_event.is_set() and self._queue:
                nxt = self._pop_next_job_for_slot_locked(slot)
                if nxt is not None:
                    self._recycle_slot_in_place_locked(slot, nxt, from_submit=False)
                    return True

        if slot.job.keep_open:
            # Stay warm & open showing live result until either stopped OR a new job arrives in place!
            slot._wake_event.clear()
            while not slot._stop_event.is_set():
                with self._lock:
                    if slot._pending_job is not None:
                        nxt = slot._pending_job
                        slot._pending_job = None
                        slot._job_cancel_event.clear()
                        if nxt is not slot.job:
                            self._recycle_slot_in_place_locked(slot, nxt, from_submit=False)
                        return True
                    if self._queue:
                        nxt = self._pop_next_job_for_slot_locked(slot)
                        if nxt is not None:
                            self._recycle_slot_in_place_locked(slot, nxt, from_submit=False)
                            return True
                slot._wake_event.wait(timeout=0.4)
                slot._wake_event.clear()
            self._finalize_and_close_slot(slot)
            return False

        delay = max(slot.job.reap_delay_s, 2.5) if slot.state == "safety_paused" else slot.job.reap_delay_s
        if delay > 0:
            slot._job_cancel_event.wait(timeout=delay)
        with self._lock:
            if not slot._stop_event.is_set() and slot._pending_job is not None:
                nxt = slot._pending_job
                slot._pending_job = None
                slot._job_cancel_event.clear()
                self._recycle_slot_in_place_locked(slot, nxt, from_submit=False)
                return True
            if not slot._stop_event.is_set() and self._queue:
                nxt = self._pop_next_job_for_slot_locked(slot)
                if nxt is not None:
                    self._recycle_slot_in_place_locked(slot, nxt, from_submit=False)
                    return True
        self._finalize_and_close_slot(slot)
        return False

    def _reap_after_delay(self, slot: FactorySlot, delay_s: float) -> None:
        if delay_s > 0:
            slot._stop_event.wait(timeout=delay_s)
        self._finalize_and_close_slot(slot)

    def _finalize_and_close_slot(self, slot: FactorySlot, drain: bool = True, preclaimed: bool = False) -> None:
        with self._lock:
            cur = self._slots.get(slot.slot_num)
            if cur is not slot or (slot._finalizing and not preclaimed):
                return
            slot._finalizing = True
            slot.state = "closing"
            self._history.append({
                "slot_id": slot.slot_id,
                "job_id": slot.job.job_id,
                "name": slot.job.name or slot.slot_id,
                "actions_count": slot.actions_count,
                "elapsed_ms": slot.elapsed_ms,
                "safety_category": slot.safety_category,
                "summary": slot.summary,
                "error": slot.error,
            })
        try:
            self._stop_bg_session(slot)
            with self._lock:
                if self._slots.get(slot.slot_num) is slot:
                    del self._slots[slot.slot_num]
                if self._target_to_slot.get(slot.target) == slot.slot_num:
                    del self._target_to_slot[slot.target]
                self._emit("slot.closed", slot)
                log_event("swarm.slot.state", slot_id=slot.slot_id, state="closed", elapsed_ms=slot.elapsed_ms)
                append_slot_log(slot.slot_id, f"closed elapsed_ms={slot.elapsed_ms}")
                if drain:
                    self._drain_queue_locked()
        finally:
            slot._closed_event.set()

    def _drain_queue_locked(self) -> None:
        while self._queue:
            free_num = self._next_free_slot_locked(job=self._queue[0])
            if free_num is None:
                break
            nxt = self._queue.popleft()
            self._allocate_slot_locked(free_num, nxt)

    def note_input(self, target: str, method: str, params: dict) -> None:
        """Called by OmaUsedServer whenever an input.* RPC runs on any target."""
        with self._lock:
            slot_num = self._target_to_slot.get(target)
            if slot_num is None:
                return
            slot = self._slots.get(slot_num)
            if slot is None:
                return
            slot.actions_count += 1
            self._total_actions += 1
            now = time.monotonic()
            slot.last_activity_at = now
            if method != "input.move":
                slot.recent_action_ts.append(now)
                slot.prune_ripples(now)

            if method in ("input.move", "input.click", "input.scroll"):
                if params.get("x") is not None and params.get("y") is not None:
                    slot.cursor_x = int(params["x"])
                    slot.cursor_y = int(params["y"])
                    self._emit("slot.cursor", slot, x=slot.cursor_x, y=slot.cursor_y)
            elif method == "input.drag":
                if params.get("x2") is not None and params.get("y2") is not None:
                    slot.cursor_x = int(params["x2"])
                    slot.cursor_y = int(params["y2"])
                    self._emit("slot.cursor", slot, x=slot.cursor_x, y=slot.cursor_y)

            if method == "input.click":
                slot.step += 1
                label = str(params.get("label") or "")
                slot.ripples.append({"x": slot.cursor_x, "y": slot.cursor_y, "label": label, "ts": now})
                slot.prune_ripples(now)
                if label:
                    slot.step_label = label
                self._emit("slot.ripple", slot, x=slot.cursor_x, y=slot.cursor_y, label=label)
            elif method == "input.type":
                slot.step += 1
                txt = str(params.get("text") or "")
                preview = txt if len(txt) <= 28 else (txt[:25] + "...")
                slot.step_label = f'type "{preview}"'
                self._emit("slot.step", slot, step=slot.step, label=slot.step_label)
            elif method == "input.key":
                slot.step += 1
                slot.step_label = f"key {params.get('combo', '')}"
                self._emit("slot.step", slot, step=slot.step, label=slot.step_label)

    def update_slot(
        self,
        slot_id: str,
        state: str | None = None,
        step_label: str | None = None,
        safety_category: str | None = None,
        safety_reason: str | None = None,
        reap_delay_s: float | None = None,
    ) -> dict:
        with self._lock:
            slot = self._find_slot_locked(slot_id)
            if slot is None:
                return {"ok": False, "error": "slot_not_found", "slot_id": slot_id}
            if step_label is not None:
                slot.step_label = str(step_label)
                slot.last_activity_at = time.monotonic()
            if safety_category is not None:
                slot.safety_category = str(safety_category)
            if safety_reason is not None:
                slot.safety_reason = str(safety_reason)
            if state is not None:
                slot.state = str(state)
                slot.last_activity_at = time.monotonic()
                if state == "safety_paused":
                    self._emit("slot.safety_paused", slot, category=slot.safety_category, reason=slot.safety_reason)
                elif state == "done":
                    slot.finished_at = time.monotonic()
                    self._total_completed += 1
                    self._emit("slot.done", slot, ok=True, elapsed_ms=slot.elapsed_ms)
                    delay = slot.job.reap_delay_s if reap_delay_s is None else max(0.0, float(reap_delay_s))
                    threading.Thread(target=self._reap_after_delay, args=(slot, delay), daemon=True).start()
                elif state == "failed":
                    slot.finished_at = time.monotonic()
                    self._emit("slot.done", slot, ok=False, error=slot.error)
                    delay = slot.job.reap_delay_s if reap_delay_s is None else max(0.0, float(reap_delay_s))
                    threading.Thread(target=self._reap_after_delay, args=(slot, delay), daemon=True).start()
                else:
                    self._emit("slot.step", slot, step=slot.step, label=slot.step_label)
            elif step_label is not None:
                self._emit("slot.step", slot, step=slot.step, label=slot.step_label)
            return {"ok": True, "slot": slot.to_dict()}

    def _find_slot_locked(self, ident: str) -> FactorySlot | None:
        q = str(ident or "").strip()
        for slot in self._slots.values():
            if q in (slot.slot_id, str(slot.slot_num), slot.session, slot.target, slot.job.job_id):
                return slot
        return None

    def stop(self, slot_id: str | None = None, stop_all: bool = False) -> dict:
        targets: list[FactorySlot] = []
        cleared_queue = 0
        with self._lock:
            if stop_all or slot_id in ("--all", "all", "*"):
                cleared_queue = len(self._queue)
                self._queue.clear()
                targets = list(self._slots.values())
            elif slot_id:
                hit = self._find_slot_locked(slot_id)
                if hit is None:
                    # Also check queued jobs by job_id
                    kept = collections.deque()
                    removed = False
                    for j in self._queue:
                        if j.job_id == slot_id:
                            removed = True
                        else:
                            kept.append(j)
                    self._queue = kept
                    if removed:
                        return {"ok": True, "removed_from_queue": slot_id}
                    return {"ok": False, "error": "slot_not_found", "slot_id": slot_id}
                targets = [hit]
            else:
                return {"ok": False, "error": "missing_slot_id"}

            for s in targets:
                s._stop_event.set()
                s._job_cancel_event.set()
                s._wake_event.set()

        # Reap all targeted slots concurrently so stopping 8 slots finishes fast
        threads = [threading.Thread(target=self._finalize_and_close_slot, args=(s,), daemon=True) for s in targets]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=18.0)
        for s in targets:
            s._closed_event.wait(timeout=18.0)

        return {
            "ok": True,
            "stopped": [s.slot_id for s in targets],
            "cleared_queue": cleared_queue,
            "active_count": len(self._slots),
        }

    def set_voice_focus(self, slot_id: str | None = None, locked: bool = False) -> dict:
        sid = str(slot_id or "").strip()
        with self._lock:
            self._voice_focus_slot = sid
            self._voice_focus_locked = bool(locked and sid)
            slot = self._find_slot_locked(sid) if sid else None
            if slot is not None:
                self._voice_focus_slot = slot.slot_id
            self._emit("slot.voice_focus", slot, voice_focus_slot=self._voice_focus_slot, locked=self._voice_focus_locked)
            return {
                "ok": True,
                "slot_id": self._voice_focus_slot,
                "locked": self._voice_focus_locked,
            }

    def status(self) -> dict:
        with self._lock:
            slots_sorted = []
            for k in sorted(self._slots):
                d = self._slots[k].to_dict()
                d["voice_focused"] = bool(self._voice_focus_slot and d["slot_id"] == self._voice_focus_slot)
                d["voice_locked"] = bool(d["voice_focused"] and self._voice_focus_locked)
                slots_sorted.append(d)
            cols, rows = compute_grid(len(slots_sorted))
            return {
                "ok": True,
                "max_slots": self.max_slots,
                "active_count": len(slots_sorted),
                "queued_count": len(self._queue),
                "total_submitted": self._total_submitted,
                "total_completed": self._total_completed,
                "total_actions": self._total_actions,
                "total_recycles": self._total_recycles,
                "grid": {"cols": cols, "rows": rows},
                "voice_focus": {
                    "slot_id": self._voice_focus_slot,
                    "locked": self._voice_focus_locked,
                },
                "slots": slots_sorted,
                "queue": [j.to_dict() for j in self._queue],
                "seq": self._seq,
            }

    def events(self, since_seq: int = 0) -> dict:
        with self._lock:
            evs = [e for e in self._events if e["seq"] > since_seq]
            return {"ok": True, "seq": self._seq, "events": evs}

    def tend(self, alive_fn) -> set[str]:
        """Close finished or attached slots whose display is gone; return the targets that are at work, waiting included."""
        busy: set[str] = set()
        gone: list[str] = []
        with self._lock:
            slots = list(self._slots.values())
        for s in slots:
            working = s.job.mode == "run" and s.state in ("starting", "running")
            if working or s.gate_id:
                busy.add(s.target)
            elif s.ready and not s._finalizing and self._job_runner is None:
                sock = _bg_swaysock(s.session)
                if not sock or not alive_fn(sock):
                    gone.append(s.slot_id)
        for slot_id in gone:
            self.stop(slot_id=slot_id)
        with self._lock:
            self._drain_queue_locked()  # memory can come free without a slot ending
        return busy

    def shutdown(self) -> None:
        self.stop(stop_all=True)


# ---------- CLI (`oma-use factory ...`) ----------

def _load_oma_used():
    import importlib.util
    from importlib.machinery import SourceFileLoader

    for cand in (
        os.path.join(_BIN_DIR, "oma-used"),
        os.path.expanduser("~/.local/bin/oma-used"),
    ):
        if os.path.isfile(cand):
            loader = SourceFileLoader("oma_used_factory_rpc", cand)
            spec = importlib.util.spec_from_loader("oma_used_factory_rpc", loader)
            assert spec is not None
            mod = importlib.util.module_from_spec(spec)
            loader.exec_module(mod)
            return mod
    raise RuntimeError("oma-use factory: unable to locate oma-used daemon")


def _print_status(st: dict) -> None:
    g = st.get("grid") or {}
    print(
        f"oma-use factory  ·  slots: {st.get('active_count', 0)}/{st.get('max_slots', 8)} "
        f"(grid {g.get('cols', 0)}x{g.get('rows', 0)})  ·  queued: {st.get('queued_count', 0)}  ·  "
        f"completed: {st.get('total_completed', 0)}  ·  actions: {st.get('total_actions', 0)}"
    )
    slots = st.get("slots") or []
    if not slots:
        print("  (idle — submit work with: oma-use factory submit \"<goal>\")")
        return
    for s in slots:
        cur = s.get("cursor") or {}
        print(
            f"  [{s['slot_id']}] {s['name']:<20} {s['state']:<13} "
            f"actions={s['actions_count']:<3} cursor=({cur.get('x',0):>4},{cur.get('y',0):>4}) "
            f"{s['elapsed_ms']:>6}ms  {s['step_label']}"
        )


def factory_main(argv: list[str] | None = None, prog: str = "oma-use swarm") -> int:
    raw = sys.argv[1:] if argv is None else list(argv)
    if raw and raw[0] == "--prog" and len(raw) >= 2:
        prog = raw[1]
        raw = raw[2:]

    cfg = load_swarm_config()

    # Handle `--tile` directly at top level (`oma-use swarm --tile [--max-slots N] [--range 1..8] ...`)
    if raw and "--tile" in raw and (raw[0].startswith("-") or raw[0] == "ui"):
        tile_args = [a for a in raw if a not in ("--tile", "ui")]
        tile_path = os.path.join(_HERE, "oma_use_tile_ui.py")
        os.execv(sys.executable, [sys.executable, tile_path, *tile_args])

    # Default with no subcommand (or UI flags) opens live GTK4 Mission Control window!
    if not raw or (raw[0].startswith("-") and raw[0] not in ("-h", "--help")):
        ui_path = os.path.join(_HERE, "oma_use_factory_ui.py")
        os.execv(sys.executable, [sys.executable, ui_path, *raw])

    ap = argparse.ArgumentParser(
        prog=prog,
        description="Dynamic multi-desktop Computer Use Swarm (configurable threshold 1..32, auto-queueing, native Hyprland --tile mode or Mission Control UI)",
    )
    sub = ap.add_subparsers(dest="cmd")

    p_ui = sub.add_parser("ui", help="Open the live Mission Control window (or pass --tile for native Hyprland per-slot tiling)")
    p_ui.add_argument("--tile", action="store_true", help="Spawn frameless per-slot windows so Hyprland tiles each desktop natively")
    p_ui.add_argument("--max-slots", type=int, default=cfg.max_slots)
    p_ui.add_argument("--range", dest="slot_range", default="", help="Inclusive slot range (e.g. 1..8 or 9..16)")
    p_ui.add_argument("--app-id", default="dev.omause.factory", help="GTK4 Wayland app_id")
    p_ui.add_argument("--monitor", default="", help="Optional monitor badge label")
    p_ui.add_argument("--observer", choices=("manual", "auto"), default="manual", help="Camera mode (manual or auto Observer)")
    p_ui.add_argument("--dwell", type=float, default=3.2, help="Auto-Observer dwell hysteresis in seconds")
    p_ui.add_argument("--fps", type=int, default=cfg.tile_fps)
    p_ui.add_argument("--geometry", default="1920x1080")
    p_ui.add_argument("--title", default="oma-use swarm — Mission Control")
    p_ui.add_argument("--socket", default=None)

    p_sub = sub.add_parser("submit", help="Submit a task to the swarm (allocates a slot up to threshold or queues cleanly)")
    p_sub.add_argument("goal", nargs="+", help="Goal or Tier-0 command chain")
    p_sub.add_argument("--name", default="", help="Short tile label")
    p_sub.add_argument("--max-slots", type=int, default=None, help="Optionally update active concurrency threshold (1..32) before submitting")
    p_sub.add_argument("--allow", action="append", default=[], help="Comma-separated safety categories (e.g. auth)")
    p_sub.add_argument("--url", default="", help="Optional initial URL to launch in isolated Chromium")
    p_sub.add_argument("--slot", type=int, default=None, help="Preferred slot number (1..32)")
    p_sub.add_argument("--size", default=cfg.default_size, help=f"Slot desktop resolution (default {cfg.default_size})")
    p_sub.add_argument("--reap-delay", type=float, default=1.4, help="Seconds to flash Done before reaping slot")
    p_sub.add_argument("--max-steps", type=int, default=0, help="Hard step cap (0 = unified progress/churn guard)")
    p_sub.add_argument("--confirm-irreversible", action="store_true")
    p_sub.add_argument("--force", action="store_true", help="Start it also when memory is short (otherwise it waits in the queue)")
    p_sub.add_argument("--ask", action="store_true", help="When SafetyGuard stops an action, wait up to 120 s for a person to approve or deny it")
    p_sub.add_argument("--wait", action="store_true", help="Wait until submitted job completes")
    p_sub.add_argument("--socket", default=None)
    p_sub.add_argument("-j", "--json", action="store_true")

    p_cfg = sub.add_parser("config", help="Show or update live swarm concurrency threshold (1..32)")
    p_cfg.add_argument("--max-slots", type=int, default=None, help="Set concurrency threshold (clamped 1..32)")
    p_cfg.add_argument("--socket", default=None)
    p_cfg.add_argument("-j", "--json", action="store_true")

    p_st = sub.add_parser("status", help="Show active slots, queue, and throughput metrics")
    p_st.add_argument("--socket", default=None)
    p_st.add_argument("-j", "--json", action="store_true")

    p_stop = sub.add_parser("stop", help="Stop one slot (e.g. slot-1) or --all")
    p_stop.add_argument("slot", nargs="?", default=None)
    p_stop.add_argument("--all", action="store_true", dest="stop_all")
    p_stop.add_argument("--socket", default=None)
    p_stop.add_argument("-j", "--json", action="store_true")

    p_logs = sub.add_parser("logs", help="View or stream structured flight-recorder telemetry (~/.local/state/oma-use/events.jsonl)")
    p_logs.add_argument("-f", "--follow", action="store_true", help="Follow live events continuously")
    p_logs.add_argument("--last", type=int, default=40, help="Number of recent events to print (default 40)")
    p_logs.add_argument("--event", dest="event_prefix", default="", help="Filter by event prefix (e.g. voice., swarm.plan, swarm.slot.)")
    p_logs.add_argument("--slot", dest="slot_id", default="", help="Filter by slot_id (e.g. slot-1)")
    p_logs.add_argument("-j", "--json", action="store_true", help="Emit raw JSONL records")

    p_snap = sub.add_parser("snap", help="Grab instant SHM screenshots from active swarm slots without switching workspaces")
    p_snap.add_argument("--slot", type=int, default=None, help="Capture a single slot number (e.g. --slot 1)")
    p_snap.add_argument("--all", action="store_true", dest="snap_all", help="Capture every active slot PNG")
    p_snap.add_argument("--grid", dest="grid_path", default="", help="Render a labeled composite grid PNG to this path")
    p_snap.add_argument("--out-dir", default="", help="Output directory for individual slot PNGs")
    p_snap.add_argument("--socket", default=None)
    p_snap.add_argument("-j", "--json", action="store_true")

    p_watch = sub.add_parser("watch", help="Serve a live loopback HTTP/MJPEG/SSE debug stream of active swarm tiles + flight recorder")
    p_watch.add_argument("--http", action="store_true", help="Start loopback HTTP server (/, /status.json, /events, /slot/<n>.jpg, /grid.jpg, /grid.mjpeg)")
    p_watch.add_argument("--host", default="127.0.0.1", help="Bind host (default loopback 127.0.0.1)")
    p_watch.add_argument("--port", type=int, default=8496, help="Bind port (default 8496)")
    p_watch.add_argument("--fps", type=float, default=8.0, help="MJPEG stream target FPS (default 8)")
    p_watch.add_argument("--socket", default=None)

    args = ap.parse_args(raw)
    if args.cmd == "logs":
        if args.follow:
            try:
                for ev in follow_events(last=args.last, event_prefix=args.event_prefix, slot_id=args.slot_id):
                    print(json.dumps(ev) if args.json else format_event_line(ev), flush=True)
            except KeyboardInterrupt:
                return 0
            return 0
        evs = read_events(last=args.last, event_prefix=args.event_prefix, slot_id=args.slot_id)
        if not evs and not args.json:
            print(f"(no telemetry events yet in {events_log_path()})")
            return 0
        for ev in evs:
            print(json.dumps(ev) if args.json else format_event_line(ev))
        return 0
    if args.cmd == "ui":
        if args.tile:
            tile_path = os.path.join(_HERE, "oma_use_tile_ui.py")
            t_args = ["--max-slots", str(args.max_slots), "--fps", str(args.fps)]
            if args.slot_range:
                t_args.extend(["--range", str(args.slot_range)])
            if args.app_id and args.app_id != "dev.omause.factory":
                t_args.extend(["--app-id", str(args.app_id)])
            if args.socket:
                t_args.extend(["--socket", args.socket])
            os.execv(sys.executable, [sys.executable, tile_path, *t_args])
        ui_path = os.path.join(_HERE, "oma_use_factory_ui.py")
        ui_args = [
            "--max-slots", str(args.max_slots),
            "--app-id", str(args.app_id),
            "--observer", str(args.observer),
            "--dwell", str(args.dwell),
            "--fps", str(args.fps),
            "--geometry", str(args.geometry),
            "--title", str(args.title),
        ]
        if args.slot_range:
            ui_args.extend(["--range", str(args.slot_range)])
        if args.monitor:
            ui_args.extend(["--monitor", str(args.monitor)])
        if args.socket:
            ui_args.extend(["--socket", args.socket])
        os.execv(sys.executable, [sys.executable, ui_path, *ui_args])

    used = _load_oma_used()
    sock = getattr(args, "socket", None)

    if args.cmd == "snap":
        rpc_fn = lambda m, p=None: used.rpc_call(m, params=p, sock_path=sock, auto_start=True)
        grid_p = args.grid_path
        if not args.slot and not args.snap_all and not grid_p:
            grid_p = os.path.join(os.path.dirname(events_log_path()), "last-grid.png")
        res = snap_swarm(
            rpc_fn=rpc_fn,
            slot_num=args.slot,
            snap_all=bool(args.snap_all),
            grid_path=grid_p,
            out_dir=args.out_dir,
        )
        if args.json:
            print(json.dumps(res, indent=2))
        else:
            if res.get("grid_path"):
                print(f"Grid: {res['grid_path']} (active={res.get('active_count', 0)}, queued={res.get('queued_count', 0)})")
            for item in res.get("snaps") or []:
                print(f"  [{item.get('slot_id')}] {item.get('source')} {item.get('ms')}ms {item.get('path') or '(no frame)'}")
        return 0 if res.get("ok") else 1

    if args.cmd == "watch":
        rpc_fn = lambda m, p=None: used.rpc_call(m, params=p, sock_path=sock, auto_start=True)
        srv, bound_port = serve_swarm_http(rpc_fn=rpc_fn, host=args.host, port=args.port, fps=args.fps)
        base = f"http://{args.host}:{bound_port}"
        print(f"oma-use swarm live stream: {base}/", flush=True)
        print(f"  status : {base}/status.json", flush=True)
        print(f"  events : {base}/events (SSE)", flush=True)
        print(f"  grid   : {base}/grid.jpg  |  {base}/grid.mjpeg", flush=True)
        print(f"  slots  : {base}/slot/<n>.jpg", flush=True)
        try:
            srv.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            if hasattr(srv, "_stop_event"):
                srv._stop_event.set()
            srv.server_close()
        return 0

    if args.cmd == "config":
        res = used.rpc_call("swarm.configure", {"max_slots": args.max_slots}, sock_path=sock, auto_start=True)
        if args.json:
            print(json.dumps(res, indent=2))
        else:
            print(f"Swarm max_slots={res.get('max_slots')} (cap={MAX_FACTORY_SLOTS})")
            if res.get("fits_in_memory") is not None and res["fits_in_memory"] < int(res.get("max_slots") or 0):
                print(f"Free memory is enough for about {res['fits_in_memory']} now; more jobs wait in the queue until some is free")
        return 0 if res.get("ok") else 1

    if args.cmd == "status":
        res = used.rpc_call("swarm.status", {}, sock_path=sock, auto_start=True)
        if args.json:
            print(json.dumps(res, indent=2))
        else:
            _print_status(res)
        return 0 if res.get("ok") else 1

    if args.cmd == "stop":
        if not args.stop_all and not args.slot:
            print(f"{prog} stop: specify <slot-id> or --all", file=sys.stderr)
            return 2
        res = used.rpc_call(
            "swarm.stop",
            {"slot_id": args.slot, "all": bool(args.stop_all)},
            sock_path=sock,
            auto_start=True,
        )
        if args.json:
            print(json.dumps(res, indent=2))
        else:
            print(f"Stopped slots: {', '.join(res.get('stopped') or []) or '(none)'} (active={res.get('active_count', 0)})")
        return 0 if res.get("ok") else 1

    if args.cmd == "submit":
        if args.max_slots is not None:
            used.rpc_call("swarm.configure", {"max_slots": args.max_slots}, sock_path=sock, auto_start=True)
        allow_list: list[str] = []
        for item in args.allow:
            for c in str(item).split(","):
                c = c.strip().lower()
                if c and c not in allow_list:
                    allow_list.append(c)
        goal_str = " ".join(args.goal).strip()
        res = used.rpc_call(
            "swarm.submit",
            {
                "goal": goal_str,
                "name": args.name,
                "allow": allow_list,
                "url": args.url,
                "size": args.size,
                "slot_num": args.slot,
                "reap_delay_s": args.reap_delay,
                "max_steps": args.max_steps,
                "confirm_irreversible": bool(args.confirm_irreversible),
                "force": bool(args.force),
                "ask": bool(args.ask),
            },
            sock_path=sock,
            auto_start=True,
        )
        if not res.get("ok"):
            print(json.dumps(res, indent=2) if args.json else f"submit failed: {res}", file=sys.stderr)
            return 1
        job_id = res.get("job_id")
        if args.wait and job_id:
            while True:
                st = used.rpc_call("factory.status", {}, sock_path=sock, auto_start=True)
                still_active = any(s.get("job_id") == job_id for s in (st.get("slots") or []))
                still_queued = any(q.get("job_id") == job_id for q in (st.get("queue") or []))
                if not still_active and not still_queued:
                    res["waited"] = True
                    res["final_status"] = st
                    break
                time.sleep(0.15)
        if args.json:
            print(json.dumps(res, indent=2))
        else:
            if res.get("queued"):
                why = "; waiting for free memory, --force starts it anyway" if res.get("waiting_for") == "memory" else ""
                print(f"Queued {job_id} (position {res.get('queue_position')}{why})")
            else:
                print(f"Dispatched {job_id} -> {res.get('slot_id')} ({res.get('target')})")
        return 0

    ap.print_help()
    return 0


if __name__ == "__main__":
    raise SystemExit(factory_main())
