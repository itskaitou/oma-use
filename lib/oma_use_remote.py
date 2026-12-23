#!/usr/bin/env python3
"""`oma-use remote`: watch, steer and approve hidden sessions from a phone, over HTTP and Server-Sent Events.

It listens on loopback, or on this machine's Tailscale address, and every /api/ request needs a 256-bit token. Whoever
holds the token can start runs in hidden sessions and answer their approval questions, so it is kept in a 0600 file and
is only ever printed by `oma-use remote token` and `oma-use remote url`. It never reaches the visible desktop.
Zero third-party dependencies. MIT License.
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import hmac
import http.server
import ipaddress
import json
import os
import queue
import re
import secrets
import shutil
import signal
import socket
import socketserver
import stat
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
import urllib.request
from typing import Any, Callable

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, _HERE)
import oma_use_approval as approval  # noqa: E402
import oma_use_bg_cdp as bg_cdp  # noqa: E402
from oma_use_cdp_live import CdpPageClient  # noqa: E402
from oma_use_runner import _load_oma_used, run_goal  # noqa: E402
from oma_use_telemetry import log_event  # noqa: E402

PORT = 8789
START_PAGE = "https://duckduckgo.com/"  # where a swarm job without an address starts, too
BROWSERS = ("chromium", "chromium-browser", "brave", "brave-browser", "google-chrome", "google-chrome-stable")
ASK_TIMEOUT_S = 300.0  # a phone may be in a pocket
BODY_MAX = 64 * 1024
GOAL_MAX = 4000
STREAMS_MAX = 16
HEARTBEAT_S = 15.0
FRAME_EVERY_S = 0.4  # a session is captured no more often than this, however many ask
_SESSION = re.compile(r"[a-zA-Z0-9_-]{1,32}")
_GATE = re.compile(r"[0-9a-f]{16}")
_TAILNET = (ipaddress.ip_network("100.64.0.0/10"), ipaddress.ip_network("fd7a:115c:a1e0::/48"))


class ApiError(Exception):
    def __init__(self, code: int, text: str) -> None:
        super().__init__(text)
        self.code = code


# ---------- Token and address ----------

def _state_dir() -> str:
    d = os.path.join(os.environ.get("XDG_STATE_HOME") or os.path.expanduser("~/.local/state"), "oma-use")
    os.makedirs(d, exist_ok=True)
    return d


def token_path() -> str:
    return os.path.join(_state_dir(), "remote-token")


def read_token() -> str:
    """The token, or "" when there is none that can be trusted: not ours, a link, or readable by others."""
    try:
        fd = os.open(token_path(), os.O_RDONLY | os.O_NOFOLLOW)
    except OSError:
        return ""
    with os.fdopen(fd, encoding="ascii", errors="replace") as fh:
        st = os.fstat(fh.fileno())
        text = fh.read(200).strip()
    ok = stat.S_ISREG(st.st_mode) and st.st_uid == os.getuid() and not st.st_mode & 0o077 and re.fullmatch(r"[0-9a-f]{64}", text)
    return text if ok else ""


def make_token(rotate: bool = False) -> str:
    """The token, made when there is none. One that others could read is replaced."""
    old = "" if rotate else read_token()
    if old:
        return old
    new = secrets.token_hex(32)
    fd, tmp = tempfile.mkstemp(dir=_state_dir(), prefix=".remote-token-")  # 0600
    with os.fdopen(fd, "w", encoding="ascii") as fh:
        fh.write(new + "\n")
    os.replace(tmp, token_path())
    return new


def tailscale_ip() -> str:
    try:
        out = subprocess.run(["tailscale", "ip", "-4"], capture_output=True, text=True, timeout=5).stdout
    except (OSError, subprocess.SubprocessError):
        return ""
    for line in out.split():
        try:
            if ipaddress.ip_address(line) in _TAILNET[0]:
                return line
        except ValueError:
            continue
    return ""


def bind_address(asked: str, allow_lan: bool = False) -> str:
    """The address to listen on. Anything that a network other than the tailnet can reach needs allow_lan."""
    if asked == "tailscale":
        ip = tailscale_ip()
        if not ip:
            raise ValueError("no Tailscale IPv4 address here (is Tailscale up?)")
        return ip
    try:
        addr = ipaddress.ip_address("127.0.0.1" if asked == "localhost" else asked)
    except ValueError:
        raise ValueError(f"--bind takes 'tailscale' or an IP address, not {asked!r}") from None
    ours = addr.is_loopback or addr.version == 6 and addr in _TAILNET[1] or addr.version == 4 and addr in _TAILNET[0] and str(addr) == tailscale_ip()
    if not ours and not allow_lan:
        raise ValueError(f"{addr} can be reached from outside your tailnet, over plain HTTP. Use --bind tailscale, or add --allow-lan if you mean it")
    return str(addr)


# ---------- Sessions ----------

class Run:
    def __init__(self, goal: str) -> None:
        self.id = secrets.token_hex(6)
        self.goal = goal
        self.cancel = threading.Event()
        self.done = threading.Event()
        self.why = "stopped"  # what a cancelled run ends as
        self.step = 0
        self.gate = ""  # how the last question was answered


class Session:
    def __init__(self, name: str) -> None:
        self.name = name
        self.lock = threading.Lock()  # which run is the current one
        self.life = threading.Lock()  # held by the one run, or the close, that is using the display
        self.run: Run | None = None
        self.goal = self.phase = self.status = self.answer = self.url = self.title = ""
        self.updated = time.time()
        self.frame_lock = threading.Lock()
        self.frame: tuple[float, tuple[int, int], bytes] = (float("-inf"), (0, 0), b"")


class Bridge:
    """What the HTTP side does, without any HTTP."""

    def __init__(self, rpc_fn: Callable[..., dict[str, Any]] | None = None, sock_path: str | None = None, ask_timeout_s: float = ASK_TIMEOUT_S,
                 run_fn: Callable[..., dict[str, Any]] = run_goal) -> None:
        self._sock, self._run_fn, self._ask_timeout = sock_path, run_fn, ask_timeout_s
        self._used = None if rpc_fn else _load_oma_used()
        self._rpc = rpc_fn or (lambda method, params=None: self._used.rpc_call(method, params=params, sock_path=sock_path, auto_start=True))
        self._sessions: dict[str, Session] = {}
        self._lock = threading.Lock()
        self._streams: list[queue.Queue] = []
        self._seq = 0
        self._up: tuple[float, dict[str, dict[str, Any]]] = (float("-inf"), {})
        self._up_lock = threading.Lock()
        self._gate_lock = threading.Lock()
        self._gates: dict[str, dict[str, Any]] = {}  # those told about as pending
        self._answers: dict[str, str] = {}
        self._own_gates: set[str] = set()  # asked by our own runs, which say themselves how it ended
        self._kick, self.closed = threading.Event(), threading.Event()
        self._tmp = tempfile.mkdtemp(prefix="oma-use-remote-")
        self._watcher = threading.Thread(target=self._watch_gates, name="oma-remote-gates", daemon=True)
        self._watcher.start()

    def shutdown(self) -> None:
        self.closed.set()
        self._kick.set()
        runs = [s.run for s in list(self._sessions.values()) if s.run]
        for r in runs:
            r.cancel.set()
        for r in runs:
            r.done.wait(5)
        self._watcher.join(2)
        shutil.rmtree(self._tmp, ignore_errors=True)

    # ---- events ----
    def subscribe(self) -> queue.Queue:
        q: queue.Queue = queue.Queue(maxsize=256)
        with self._lock:
            if len(self._streams) >= STREAMS_MAX:
                raise ApiError(503, "too many open event streams")
            self._streams.append(q)
        return q

    def unsubscribe(self, q: queue.Queue) -> None:
        with self._lock:
            if q in self._streams:
                self._streams.remove(q)

    def tell(self, kind: str, **data: Any) -> None:
        with self._lock:
            self._seq += 1
            for q in list(self._streams):
                try:
                    q.put_nowait((self._seq, kind, data))
                except queue.Full:  # it reads too slowly; it will connect again and get everything afresh
                    self._streams.remove(q)
                    while not q.empty():
                        q.get_nowait()
                    q.put_nowait(None)

    # ---- hidden displays ----
    def _bg(self, *args: str, timeout: float = 30.0) -> subprocess.CompletedProcess:
        exe = os.path.join(_HERE, "..", "bin", "oma-use-bg")
        exe = exe if os.path.isfile(exe) else os.path.join(_HERE, "..", "..", "bin", "oma-use-bg")
        return subprocess.run([exe if os.path.isfile(exe) else "oma-use-bg", *args], capture_output=True, text=True, timeout=timeout, stdin=subprocess.DEVNULL)

    def up(self, fresh: bool = False) -> dict[str, dict[str, Any]]:
        """The hidden displays that are running, by name; looked up at most every 2 seconds."""
        with self._up_lock:
            if fresh or time.monotonic() - self._up[0] > 2.0:
                try:
                    rows = json.loads(self._bg("sessions", "--json", timeout=10).stdout or "[]")
                except (OSError, ValueError, subprocess.SubprocessError):
                    rows = []
                self._up = (time.monotonic(), {str(r["session"]): r for r in rows if _SESSION.fullmatch(str(r.get("session")))})
            return self._up[1]

    def _session(self, name: str, make: bool = False) -> Session:
        with self._lock:
            s = self._sessions.get(name)
        if s is None:
            if not make and name not in self.up() and name not in self.up(fresh=True):
                raise ApiError(404, "no such session")
            with self._lock:
                s = self._sessions.setdefault(name, Session(name))
        return s

    @staticmethod
    def _not_swarm(name: str) -> None:
        if name.startswith("factory-slot-"):
            raise ApiError(409, "that session belongs to the swarm: use 'oma-use swarm'")

    # ---- gates ----
    def gates(self) -> list[dict[str, Any]]:
        now, out = time.monotonic(), []
        for g in approval.pending_gates():
            origin = str(g.get("origin") or "live")
            out.append({"gate_id": g["gate_id"], "session": origin[3:] if origin.startswith("bg:") else "", "origin": origin, "category": g.get("category"),
                        "domain": g.get("domain") or "", "action": g.get("action") or "", "label": g.get("label") or "", "can_always": bool(g.get("can_always")),
                        "expires_in_s": max(0, round(float(g.get("expires") or 0) - now))})
        return out

    def decide(self, gate_id: str, decision: Any) -> dict[str, Any]:
        if decision not in approval.DECISIONS:
            raise ApiError(400, "decision must be once, always or deny")
        with self._gate_lock:
            res = approval.decide(decision, gate_id)
            if res["ok"]:
                self._answers[gate_id] = decision
        log_event("remote.gate", gate_id=gate_id, answer=decision, ok=res["ok"], error=res.get("error"))
        self._kick.set()
        if not res["ok"]:
            raise ApiError(400 if "always allowed" in res["error"] else 409 if "already" in res["error"] else 404, res["error"])
        return {"ok": True, "gate_id": gate_id, "decision": decision}

    def _watch_gates(self) -> None:
        """Tell about questions of every hidden session, also those of runs that were started somewhere else."""
        while not self.closed.is_set():
            self._kick.wait(0.5)
            self._kick.clear()
            told = []
            with self._gate_lock:
                try:
                    now = {g["gate_id"]: g for g in self.gates()}
                except OSError:
                    continue
                for gid, g in now.items():
                    if gid not in self._gates:
                        self._gates[gid] = g
                        told.append(("gate.pending", g))
                for gid in [x for x in self._gates if x not in now]:
                    if gid in self._own_gates and gid not in self._answers:
                        continue  # in a moment
                    g = self._gates.pop(gid)
                    self._own_gates.discard(gid)
                    told.append(("gate.resolved", {**g, "expires_in_s": 0, "answer": self._answers.pop(gid, "")}))
            for kind, g in told:
                self.tell(kind, session=g["session"], gate=g)

    # ---- what callers see ----
    def view(self, name: str, up: dict[str, Any], gates: list[dict[str, Any]]) -> dict[str, Any]:
        s, disp = self._sessions.get(name), up.get(name)
        run = s.run if s else None
        return {"session": name, "up": disp is not None, "running": bool(run and not run.done.is_set()), "run_id": run.id if run else "", "step": run.step if run else 0,
                "goal": s.goal if s else "", "phase": s.phase if s else "", "status": s.status if s and s.status else "idle", "answer": s.answer if s else "",
                "last_url": s.url if s else "", "last_title": s.title if s else "", "pending_gate": next((g for g in gates if g["session"] == name), None),
                "updated_at": round(s.updated, 3) if s else 0}

    def sessions(self) -> list[dict[str, Any]]:
        up, gates = self.up(), self.gates()
        with self._lock:
            names = sorted({*up, *self._sessions})
        return [self.view(n, up, gates) for n in names]

    def health(self) -> dict[str, Any]:
        return {"ok": True, "version": os.environ.get("OMA_USE_VERSION") or "0", "sessions_active": len(self.up()), "pending_gates": len(self.gates())}

    # ---- runs ----
    def _now(self, s: Session, run: Run, kind: str = "", **new: Any) -> None:
        """Take over what a run says about itself, unless another one has replaced it."""
        with s.lock:
            if s.run is run:
                changed = any(getattr(s, k) != v for k, v in new.items())
                for k, v in new.items():
                    setattr(s, k, v)
                s.updated = time.time()
                if not changed and not kind:
                    return
            elif not kind:
                return
            data = {"goal": run.goal, "phase": s.phase, "last_url": s.url, "last_title": s.title, **{{"url": "last_url", "title": "last_title"}.get(k, k): v for k, v in new.items()}}
        self.tell(kind or "run.phase", session=s.name, run_id=run.id, step=run.step, **data)

    def run(self, name: str, body: dict[str, Any]) -> dict[str, Any]:
        self._not_swarm(name)
        goal, url = body.get("goal"), body.get("url") or ""
        ask, replace = body.get("ask", True), body.get("replace", True)
        if not isinstance(goal, str) or not goal.strip() or len(goal) > GOAL_MAX:
            raise ApiError(400, f"goal must be text of 1 to {GOAL_MAX} characters")
        if not isinstance(url, str) or url and not re.fullmatch(r"https?://[^\s/?#][^\s\x00-\x1f]{0,2000}", url, re.I):
            raise ApiError(400, "url must start with http:// or https://")
        if not isinstance(ask, bool) or not isinstance(replace, bool):
            raise ApiError(400, "ask and replace must be true or false")
        s, run = self._session(name, make=True), Run(goal.strip())
        with s.lock:
            if self.closed.is_set():
                raise ApiError(503, "shutting down")
            old = s.run
            if old and not old.done.is_set():
                if not replace:
                    raise ApiError(409, "a run is active; stop it, or send replace: true")
                old.why = "replaced"
                old.cancel.set()
            s.run, s.goal, s.phase, s.status, s.answer, s.updated = run, run.goal, "starting", "running", "", time.time()
        threading.Thread(target=self._work, args=(s, run, url, ask), name=f"oma-remote-{name}", daemon=True).start()
        return {"ok": True, "session": name, "run_id": run.id, "replaced": bool(old and old.cancel.is_set() and not old.done.is_set())}

    def _work(self, s: Session, run: Run, url: str, ask: bool) -> None:
        res: dict[str, Any] = {"status": "error"}
        with s.life:
            try:
                self._now(s, run, "run.start", phase="starting", status="running")
                log_event("remote.run", action="start", target=f"bg:{s.name}", run_id=run.id)
                self._ready(s, run, url)
                if not run.cancel.is_set():
                    res = self._run_fn(
                        run.goal, session=s.name, rpc_fn=self._rpc, cancel_event=run.cancel, approval_fn=self._asker(s, run) if ask else None,
                        on_phase=lambda p: self._now(s, run, phase=p), on_step=lambda i: self._stepped(s, run, i))
            except Exception as exc:
                res = {"status": "error", "error": f"{type(exc).__name__}: {exc}"[:300]}
            finally:
                status = run.why if run.cancel.is_set() and res.get("status") != "done" else str(res.get("status") or "error")
                said = res.get("summary") or res.get("reason") or res.get("error") or ""
                if status in ("stopped", "replaced"):
                    said = ""
                elif status == "blocked_safety" and run.gate in ("deny", "timeout"):
                    said = "You said no, so I stopped there." if run.gate == "deny" else "Nobody answered in time, so I stopped there."
                elif status == "done":
                    said = said or "Done."
                run.done.set()
                more = {"url": str(res["url"])} if res.get("url") else {}
                self._now(s, run, "run.end", phase="", status=status, answer=str(said)[:4000], **more)
                log_event("remote.run", action="end", target=f"bg:{s.name}", run_id=run.id, status=status)

    def _stepped(self, s: Session, run: Run, info: dict[str, Any]) -> None:
        a = info.get("action") or {}
        run.step += 1
        page = {"url": str(a["url"]), "title": str(a.get("title") or "")} if a.get("url") and info.get("subtier") == "cdp" else {}
        self._now(s, run, "run.phase", phase="acting", **page)

    def _asker(self, s: Session, run: Run) -> Callable[[dict[str, Any]], str]:
        gid = ""

        def waiting(info: dict[str, Any] | None) -> None:
            nonlocal gid
            if info:
                gid = info["gate_id"]
                with self._gate_lock:
                    self._own_gates.add(gid)
                self._now(s, run, phase="waiting")
            self._kick.set()
        gate = bg_cdp.gate_approval(s.name, run.cancel, self._ask_timeout, waiting)

        def ask(info: dict[str, Any]) -> str:
            run.gate = gate(info)
            with self._gate_lock:
                if gid in self._own_gates:
                    self._answers[gid] = run.gate
            self._kick.set()
            if run.gate in ("once", "always"):
                self._now(s, run, phase="acting")
            return run.gate
        return ask

    def _ready(self, s: Session, run: Run, url: str) -> None:
        """A display that is up, with a page in it: the one asked for, else what is there, else a search page."""
        if self._bg("--session", s.name, "status").returncode != 0:
            got = self._bg("--session", s.name, "start", timeout=40)
            if got.returncode != 0:
                raise RuntimeError(f"the hidden display did not start: {got.stderr.strip()[-200:]}")
            self.up(fresh=True)
        state = self._rpc("state", {"target": f"bg:{s.name}"})
        if run.cancel.is_set() or not url and state.get("windows"):
            return
        tab = bg_cdp.find_bg_tab(state) if url else None
        if tab:
            page = CdpPageClient(tab["ws_url"])
            try:
                page.connect()
                page.dispatch_navigate(url)
                self._loaded(page, run)
            finally:
                page.close()
            return
        exe = next((b for b in BROWSERS if shutil.which(b)), "")
        if not exe:
            raise RuntimeError("no Chromium-family browser is installed")
        got = self._bg("--session", s.name, "run", "--wait", "--", exe, url or START_PAGE)
        end = time.monotonic() + 8.0
        while not (tab := bg_cdp.find_bg_tab(self._rpc("state", {"target": f"bg:{s.name}"}))):
            if run.cancel.wait(0.1):
                return
            if time.monotonic() > end:
                raise RuntimeError(f"the browser did not open: {got.stderr.strip()[-200:]}")
        page = CdpPageClient(tab["ws_url"])
        try:
            page.connect()
            self._loaded(page, run)
        finally:
            page.close()

    @staticmethod
    def _loaded(page: Any, run: Run, longest: float = 10.0) -> None:
        end = time.monotonic() + longest
        while time.monotonic() < end and not run.cancel.wait(0.1):
            now = page.load_state()
            if now and not now[1] and now[0] != "about:blank":
                return

    def stop(self, name: str, wait_s: float = 5.0) -> dict[str, Any]:
        self._not_swarm(name)
        s = self._session(name)
        with s.lock:
            run = s.run
            active = bool(run and not run.done.is_set())
            if active:
                run.cancel.set()
        if active:
            run.done.wait(wait_s)
        return {"ok": True, "session": name, "stopped": active, "ended": not active or run.done.is_set()}

    def close(self, name: str) -> dict[str, Any]:
        self.stop(name)
        s = self._session(name)
        held = s.life.acquire(timeout=15)  # else the display goes away under a run that does not end
        try:
            got = self._bg("--session", name, "stop", timeout=60)
            if got.returncode != 0:
                raise ApiError(500, "the hidden display did not stop")
        finally:
            if held:
                s.life.release()
        with self._lock:
            if s.run is None or s.run.done.is_set():
                self._sessions.pop(name, None)
        self.up(fresh=True)
        self.tell("session.closed", session=name)
        return {"ok": True, "session": name, "closed": True}

    def frame(self, name: str, width: int, quality: int) -> bytes:
        s, size = self._session(name), (width, quality)
        with s.frame_lock:  # those who wait here get the picture the first one took
            at, had, jpeg = s.frame
            if jpeg and had == size and time.monotonic() - at < FRAME_EVERY_S:
                return jpeg
            if name not in self.up():
                raise ApiError(404, "that session is not running")
            path = os.path.join(self._tmp, f"{name}.jpg")
            got = self._rpc("capture", {"target": f"bg:{name}", "out_path": path, "scale_width": width, "jpeg_quality": quality, "force": True})
            try:
                with open(path, "rb") as fh:
                    jpeg = fh.read()
                os.unlink(path)
            except OSError:
                jpeg = b""
            if not got.get("ok") or not jpeg.startswith(b"\xff\xd8"):
                raise ApiError(503, "no picture right now")
            s.frame = (time.monotonic(), size, jpeg)
            return jpeg


# ---------- HTTP ----------

_MANIFEST = json.dumps({"name": "oma-use remote", "short_name": "oma-use", "start_url": "/", "display": "standalone", "background_color": "#101216",
                        "theme_color": "#101216", "icons": [{"src": "/icon.svg", "sizes": "any", "type": "image/svg+xml"}]})
_ICON = ('<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64"><path fill="#101216" d="M0 0h64v64H0z"/>'
         '<path fill="none" stroke="#9ece6a" stroke-width="5" d="M13 15h38v26H13zM23 51h18"/><path fill="#e6e8ee" d="M27 22v13l4-3 4 6 3-2-4-6 5-1z"/></svg>')


def _page() -> tuple[bytes, str]:
    """The page, and the policy that lets its own script and style run and nothing else."""
    with open(os.path.join(_HERE, "oma_use_remote.html"), encoding="utf-8") as fh:
        text = fh.read()

    def digest(tag: str) -> str:
        inner = re.search(rf"<{tag}>(.*?)</{tag}>", text, re.S)
        return "'sha256-" + base64.b64encode(hashlib.sha256((inner.group(1) if inner else "").encode()).digest()).decode() + "'"
    return text.encode(), (f"default-src 'none'; script-src {digest('script')}; style-src {digest('style')}; connect-src 'self'; img-src 'self' blob:; "
                           "manifest-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'")


class Handler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    timeout = 30  # for a request to arrive, and for a connection that says nothing
    server: "Server"

    def version_string(self) -> str:
        return "oma-use"

    def log_message(self, *a: Any) -> None:
        """Nothing: an address can hold the token."""

    def _send(self, code: int, body: bytes, kind: str = "application/json", **more: str) -> None:
        self.send_response(code)
        for k, v in {"Content-Type": kind, "Content-Length": str(len(body)), "Cache-Control": "no-store", "X-Content-Type-Options": "nosniff",
                     "Referrer-Policy": "no-referrer", "X-Frame-Options": "DENY", **{k.replace("_", "-"): v for k, v in more.items()}}.items():
            self.send_header(k, v)
        if self.close_connection:
            self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(body)

    def _json(self, data: Any, code: int = 200, **more: str) -> None:
        self._send(code, json.dumps(data).encode(), **more)

    def _allowed(self, query: dict[str, list[str]], in_address: bool) -> bool:
        """in_address: this route is used by <img> and EventSource, which cannot send a header."""
        kind, _, said = (self.headers.get("Authorization") or "").partition(" ")
        if kind.lower() != "bearer":
            said = (query.get("token") or [""])[0] if in_address else ""
        token = read_token()  # read every time, so a rotated token counts at once
        return hmac.compare_digest(said.strip().encode("utf-8", "replace"), token.encode()) and bool(token)

    def do_GET(self) -> None:
        self._answer("GET")

    def do_POST(self) -> None:
        self._answer("POST")

    def _answer(self, method: str) -> None:
        try:
            self._route(method)
        except ApiError as exc:
            self._json({"ok": False, "error": str(exc)}, exc.code)
        except (BrokenPipeError, ConnectionError, TimeoutError):
            self.close_connection = True
        except Exception as exc:
            log_event("remote.error", error=f"{type(exc).__name__}: {exc}"[:200])
            self.close_connection = True
            try:
                self._json({"ok": False, "error": "internal error"}, 500)
            except OSError:
                pass

    def _route(self, method: str) -> None:
        path, _, raw = self.path.partition("?")
        if not path.startswith("/api/"):
            if method != "GET":
                self.close_connection = True
                raise ApiError(405, "not here")
            if path == "/":
                body, policy = _page()
                return self._send(200, body, "text/html; charset=utf-8", Content_Security_Policy=policy)
            if path == "/manifest.webmanifest":
                return self._send(200, _MANIFEST.encode(), "application/manifest+json")
            if path == "/icon.svg":
                return self._send(200, _ICON.encode(), "image/svg+xml")
            raise ApiError(404, "not found")

        query = urllib.parse.parse_qs(raw, errors="replace")
        parts = [urllib.parse.unquote(p) for p in path.split("/")[2:]]
        in_address = method == "GET" and (parts == ["events"] or len(parts) == 3 and parts[2] == "frame.jpg")
        if not self._allowed(query, in_address):
            self.close_connection = True  # its body, if any, is not read
            return self._json({"ok": False, "error": "the token is missing or wrong"}, 401, WWW_Authenticate="Bearer")
        body = self._body() if method == "POST" else {}
        b = self.server.bridge
        if method == "GET" and parts == ["health"]:
            return self._json(b.health())
        if method == "GET" and parts == ["sessions"]:
            return self._json({"ok": True, "sessions": b.sessions()})
        if method == "GET" and parts == ["gates"]:
            return self._json({"ok": True, "gates": b.gates()})
        if method == "GET" and parts == ["events"]:
            return self._events()
        if method == "POST" and len(parts) == 3 and parts[0] == "gates" and parts[2] == "decide":
            if not _GATE.fullmatch(parts[1]):
                raise ApiError(400, "that is no gate ID")
            return self._json(b.decide(parts[1], body.get("decision")))
        if len(parts) >= 2 and parts[0] == "sessions":
            name, what = parts[1], parts[2:]
            if not _SESSION.fullmatch(name):
                raise ApiError(400, "a session name has 1 to 32 of a-z, A-Z, 0-9, _ and -")
            if method == "GET" and what == ["frame.jpg"]:
                return self._frame(name, query)
            if method == "POST" and what == ["run"]:
                return self._json(b.run(name, body), 202)
            if method == "POST" and what == ["stop"]:
                return self._json(b.stop(name))
            if method == "POST" and what == ["close"]:
                b._not_swarm(name)
                return self._json(b.close(name))
        raise ApiError(404, "not found")

    def _body(self) -> dict[str, Any]:
        try:
            size = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            size = -1
        if not 0 <= size <= BODY_MAX or self.headers.get("Transfer-Encoding"):
            self.close_connection = True
            raise ApiError(413, f"a body needs a Content-Length of at most {BODY_MAX}")
        raw = self.rfile.read(size)
        try:
            data = json.loads(raw) if raw.strip() else {}
        except (ValueError, RecursionError):
            data = None
        if not isinstance(data, dict):
            raise ApiError(400, "the body must be a JSON object")
        return data

    def _frame(self, name: str, query: dict[str, list[str]]) -> None:
        def number(key: str, usual: int, low: int, high: int) -> int:
            said = (query.get(key) or [""])[0]
            return min(high, max(low, int(said))) if re.fullmatch(r"[0-9]{1,5}", said) else usual
        jpeg = self.server.bridge.frame(name, number("w", 960, 160, 1920), number("q", 65, 20, 90))
        tag = f'"{hashlib.sha256(jpeg).hexdigest()[:24]}"'
        if self.headers.get("If-None-Match") == tag:  # nothing moved: spare the connection
            return self._send(304, b"", "image/jpeg", ETag=tag)
        self._send(200, jpeg, "image/jpeg", ETag=tag)

    def _events(self) -> None:
        b, self.close_connection = self.server.bridge, True
        token, q = read_token(), b.subscribe()
        try:
            self.send_response(200)
            for k, v in (("Content-Type", "text/event-stream"), ("Cache-Control", "no-store"), ("X-Accel-Buffering", "no"), ("Referrer-Policy", "no-referrer"), ("Connection", "close")):
                self.send_header(k, v)
            self.end_headers()
            self._event(0, "hello", {"sessions": b.sessions(), "gates": b.gates(), "heartbeat_s": HEARTBEAT_S})
            beat = time.monotonic() + HEARTBEAT_S
            while not b.closed.is_set():
                try:
                    got = q.get(timeout=1.0)
                except queue.Empty:
                    if read_token() != token:
                        return
                    if time.monotonic() >= beat:
                        self.wfile.write(b": still here\n\n")
                        beat = time.monotonic() + HEARTBEAT_S
                    continue
                if got is None or read_token() != token:
                    return
                self._event(*got)
        finally:
            b.unsubscribe(q)

    def _event(self, seq: int, kind: str, data: dict[str, Any]) -> None:
        self.wfile.write(f"id: {seq}\nevent: {kind}\ndata: {json.dumps({'type': kind, 'at': round(time.time(), 3), **data})}\n\n".encode())


class Server(http.server.ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, host: str, port: int, bridge: Bridge) -> None:
        self.bridge = bridge
        self.address_family = socket.AF_INET6 if ":" in host else socket.AF_INET
        super().__init__((host, port), Handler)

    def server_bind(self) -> None:  # without HTTPServer's reverse DNS lookup
        socketserver.TCPServer.server_bind(self)
        self.server_name, self.server_port = str(self.server_address[0]), int(self.server_address[1])

    def handle_error(self, request: Any, client_address: Any) -> None:
        """A phone that went away is no error."""


# ---------- Command line ----------

def _where_path() -> str:
    return os.path.join(_state_dir(), "remote.json")


def running() -> dict[str, Any] | None:
    """host, port and health of the server that runs now."""
    try:
        with open(_where_path(), encoding="utf-8") as fh:
            at = json.load(fh)
        req = urllib.request.Request(f"{address(at['host'], at['port'])}/api/health", headers={"Authorization": f"Bearer {read_token()}"})
        with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(req, timeout=5) as resp:
            return {**at, "health": json.load(resp)}
    except (OSError, ValueError, KeyError, TypeError):
        return None


def address(host: str, port: int) -> str:
    return f"http://{f'[{host}]' if ':' in host else host}:{port}"


def serve(host: str, port: int, sock_path: str | None = None, ask_timeout_s: float = ASK_TIMEOUT_S) -> int:
    make_token()
    bridge = Bridge(sock_path=sock_path, ask_timeout_s=ask_timeout_s)
    try:
        srv = Server(host, port, bridge)
    except OSError as exc:
        bridge.shutdown()
        print(f"oma-use remote: cannot listen on {address(host, port)}: {exc.strerror}", file=sys.stderr)
        return 1
    with open(_where_path(), "w", encoding="utf-8") as fh:
        json.dump({"host": host, "port": srv.server_port, "pid": os.getpid()}, fh)

    def end(*_: Any) -> None:
        raise KeyboardInterrupt
    signal.signal(signal.SIGTERM, end)
    print(f"oma-use remote: listening on {address(host, srv.server_port)}\n  Pair a phone with the link that 'oma-use remote url' prints.", flush=True)
    log_event("remote.serve", action="start", port=srv.server_port)
    try:
        srv.serve_forever(poll_interval=0.2)
    except KeyboardInterrupt:
        pass
    finally:
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        bridge.shutdown()
        srv.server_close()
        try:
            os.unlink(_where_path())
        except OSError:
            pass
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="oma-use remote", description="Watch, steer and approve hidden sessions from a phone")
    sub = ap.add_subparsers(dest="cmd")
    p = sub.add_parser("serve", help="Run the server (default)")
    p.add_argument("--bind", default="127.0.0.1", metavar="ADDR", help="'tailscale' for this machine's Tailscale address, or an IP address (default 127.0.0.1)")
    p.add_argument("--port", type=int, default=PORT)
    p.add_argument("--allow-lan", action="store_true", help="Also accept an address that other networks can reach. Traffic there is plain HTTP, token included")
    p.add_argument("--ask-timeout", type=float, default=ASK_TIMEOUT_S, metavar="SEC", help=f"How long a question waits before it counts as denied (default {ASK_TIMEOUT_S:.0f})")
    p.add_argument("--socket", default=None, help="Custom oma-used socket path")
    p = sub.add_parser("token", help="Print the access token")
    p.add_argument("--rotate", action="store_true", help="Make a new one first; paired phones have to pair again")
    p = sub.add_parser("url", help="Print a link that opens the page and pairs the phone. It holds the token")
    p.add_argument("--bind", default="", metavar="ADDR", help="For another address than the one the server listens on")
    p.add_argument("--port", type=int, default=0)
    p = sub.add_parser("status", help="Is the server running, and what waits?")
    p.add_argument("-j", "--json", action="store_true")
    args = ap.parse_args((sys.argv[1:] if argv is None else argv) or ["serve"])
    try:
        if args.cmd == "serve":
            return serve(bind_address(args.bind, args.allow_lan), args.port, args.socket, args.ask_timeout)
        if args.cmd == "token":
            print(make_token(args.rotate))
            return 0
        now = running()
        if args.cmd == "url":
            host = bind_address(args.bind, True) if args.bind else (now or {}).get("host") or "127.0.0.1"
            print(f"{address(host, args.port or (now or {}).get('port') or PORT)}/#token={make_token()}")
            if now is None:
                print("The server is not running: start it with 'oma-use remote serve'", file=sys.stderr)
            return 0
    except ValueError as exc:
        print(f"oma-use remote: {exc}", file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps({"running": now is not None, **(now or {})}))
    elif now:
        print(f"UP  {address(now['host'], now['port'])}  sessions:{now['health']['sessions_active']}  waiting:{now['health']['pending_gates']}")
    else:
        print("DOWN")
    return 0 if now else 1


if __name__ == "__main__":
    raise SystemExit(main())
