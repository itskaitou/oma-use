#!/usr/bin/env python3
"""The page content of hidden browsers for `oma-use bg tree`, `read`, `click --name` and the runner, only while asked for.

A Chromium that keeps an accessibility tree of every page (--force-renderer-accessibility) needs 15 to 20 % more memory
and processor time, also when nobody reads it. So `oma-use bg run` starts browsers without. Whoever reads the tree wakes
it here first: Chromium's own page chrome://accessibility can switch it on while the browser runs, over the debugging
port, in a target that has no tab. It stays on as long as that target, which goes with our connection.

Zero third-party dependencies. MIT License.
"""
from __future__ import annotations

import base64
import json
import os
import re
import socket
import struct
import time
from typing import Any

LIVE_PORT = 9222  # by custom the browser on the desktop; never driven from here
AX_PAGE = "chrome://accessibility/"
AX_FLAGS = ("native", "web", "text", "extendedProperties")
WAKE_TIMEOUT_S = 8.0  # it takes 0.04; this is for a machine that has to fetch the browser back into memory
PAGE_HAS_CONTENT = "document.visibilityState==='visible'&&(document.readyState!=='complete'||!!document.body&&!!document.body.innerText.trim())"
IDLE_S = 30.0  # a resident reader lets go after this long without a question


def http_json(port: int, path: str, timeout: float = 0.6) -> Any:
    """GET from a browser's loopback port. Plain sockets: urllib costs every helper that imports it 4 MB."""
    with socket.create_connection(("127.0.0.1", port), timeout=timeout) as s:
        s.sendall(f"GET {path} HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\nConnection: close\r\n\r\n".encode("ascii"))
        with s.makefile("rb") as fh:
            if b" 200" not in fh.readline():
                raise OSError("no answer from the browser")
            size = -1
            while (line := fh.readline().strip()):
                if line.lower().startswith(b"content-length:"):
                    size = int(line.split(b":", 1)[1])
            return json.loads(fh.read(size).decode("utf-8", errors="replace"))


def profile_port(profile: str, timeout: float = 0.6) -> int:
    """The debugging port of the browser running on this profile, or 0. A file left by one that is gone does not count."""
    try:
        with open(os.path.join(profile, "DevToolsActivePort"), encoding="ascii") as fh:
            port, path = fh.read().split()[:2]
        if int(port) == LIVE_PORT:
            return 0
        said = str(http_json(int(port), "/json/version", timeout).get("webSocketDebuggerUrl") or "")
        return int(port) if path.startswith("/devtools/browser/") and said.endswith(path) else 0
    except (OSError, ValueError, AttributeError):
        return 0


def _link(path: str) -> str:
    try:
        return os.readlink(path)
    except OSError:
        return ""


def listens(pid: int, port: int) -> bool:
    """Whether this process itself holds the loopback port."""
    try:
        with open("/proc/net/tcp", encoding="ascii") as fh:
            held = {f"socket:[{r[9]}]" for r in map(str.split, fh) if r[3] == "0A" and r[1] == f"0100007F:{port:04X}"}
        fds = f"/proc/{pid}/fd"
        return bool(held) and any(_link(os.path.join(fds, fd)) in held for fd in os.listdir(fds))
    except OSError:
        return False


def browser_args(pid: Any) -> list[str]:
    try:
        with open(f"/proc/{int(pid)}/cmdline", "rb") as fh:
            line = fh.read().decode("utf-8", errors="replace").rstrip("\0 ")
    except (OSError, TypeError, ValueError):
        return []
    # Chromium writes its arguments over again as one line with spaces between them
    return line.split("\0") if "\0" in line else re.split(r" (?=--|\w+:)", line)


def process_port(pid: Any, args: list[str] | None = None, timeout: float = 0.6) -> int:
    """The debugging port of the browser process that owns a window, or 0."""
    args = browser_args(pid) if args is None else args

    def value(flag: str) -> str:
        return next((a.split("=", 1)[1] for a in reversed(args) if a.startswith(flag + "=")), "")
    asked = value("--remote-debugging-port")
    if asked.isdigit() and int(asked) not in (0, LIVE_PORT):
        return int(asked) if listens(int(pid), int(asked)) else 0
    return profile_port(value("--user-data-dir"), timeout) if asked == "0" and value("--user-data-dir") else 0


class _Socket:
    """As much of a WebSocket client as three small calls need."""

    def __init__(self, port: int, path: str, timeout: float) -> None:
        self.sock = socket.create_connection(("127.0.0.1", port), timeout=timeout)
        try:
            key = base64.b64encode(os.urandom(16)).decode("ascii")
            self.sock.sendall((f"GET {path} HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
                               f"Sec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n").encode("ascii"))
            self.fh = self.sock.makefile("rb")
            if b" 101 " not in self.fh.readline():
                raise OSError("the browser refused the connection")
            while self.fh.readline().strip():
                pass
        except BaseException:
            self.close()
            raise
        self._id = 0

    def call(self, method: str, params: dict[str, Any] | None = None, session: str = "") -> dict[str, Any]:
        self._id += 1
        msg: dict[str, Any] = {"id": self._id, "method": method, "params": params or {}}
        if session:
            msg["sessionId"] = session
        data, mask = json.dumps(msg).encode("utf-8"), os.urandom(4)
        head = bytes([0x81, 0x80 | len(data)]) if len(data) < 126 else b"\x81\xfe" + struct.pack(">H", len(data))
        self.sock.sendall(head + mask + bytes(b ^ mask[i & 3] for i, b in enumerate(data)))
        while True:
            two = self.fh.read(2)
            if len(two) < 2:
                raise OSError("the browser closed the connection")
            size = two[1] & 127
            if size > 125:
                size = struct.unpack(">H", self.fh.read(2))[0] if size == 126 else struct.unpack(">Q", self.fh.read(8))[0]
            body = self.fh.read(size)
            if two[0] & 15 != 1:
                continue  # a ping; the connection is too short-lived or too quiet for the answer to matter
            got = json.loads(body.decode("utf-8", errors="replace"))
            if got.get("id") == self._id:
                if "error" in got:
                    raise OSError(str(got["error"].get("message") or "browser error"))
                return got.get("result") or {}

    def close(self) -> None:
        for x in (getattr(self, "fh", None), self.sock):
            try:
                if x is not None:
                    x.close()
            except OSError:
                pass

    def gone(self) -> bool:
        """The browser hung up."""
        try:
            self.sock.setblocking(False)
            try:
                return self.sock.recv(1, socket.MSG_PEEK) == b""
            finally:
                self.sock.settimeout(WAKE_TIMEOUT_S)
        except BlockingIOError:
            return False
        except OSError:
            return True


def switch_on(port: int, timeout: float = WAKE_TIMEOUT_S) -> _Socket:
    """Switch a browser's accessibility tree on. It is off again once the returned connection is closed."""
    path = "/" + str(http_json(port, "/json/version", timeout)["webSocketDebuggerUrl"]).split("/", 3)[3]
    ws = _Socket(port, path, timeout)
    try:
        tid = ws.call("Target.createTarget", {"url": AX_PAGE, "hidden": True, "background": True})["targetId"]
        sid = ws.call("Target.attachToTarget", {"targetId": tid, "flatten": True})["sessionId"]
        js = ("(()=>{if(document.readyState!=='complete'||!location.href.startsWith('" + AX_PAGE + "')||!document.getElementById('native')"
              "||typeof chrome.send!=='function')return false;"
              + "".join(f"chrome.send('setGlobalFlag',[{{flagName:'{f}',enabled:true}}]);" for f in AX_FLAGS) + "return true})()")
        end = time.monotonic() + timeout
        while ws.call("Runtime.evaluate", {"expression": js}, sid).get("result", {}).get("value") is not True:
            if time.monotonic() > end:
                raise OSError("this browser has no switch for its accessibility tree")
            time.sleep(0.02)
        return ws
    except BaseException:
        ws.close()
        raise


class Waker:
    """Keeps the browsers of one hidden display readable for as long as its owner reads."""

    def __init__(self) -> None:
        self._on: dict[int, _Socket] = {}
        self._cannot: set[int] = set()
        self.used = 0.0

    def wake(self, pids: list[int]) -> list[int]:
        """Switch on what is off; returns the browsers whose tree is only now being built."""
        self.used = time.monotonic()
        for pid in [p for p, ws in self._on.items() if ws.gone()]:
            self._on.pop(pid).close()
        fresh = []
        for pid in pids:
            if pid in self._on or pid in self._cannot:
                continue
            args = browser_args(pid)
            if any(a.startswith("--force-renderer-accessibility") for a in args):
                continue
            if not any(a.startswith("--remote-debugging-port=") for a in args):
                continue  # not a Chromium, or one that nobody can ask
            try:
                port = process_port(pid, args, WAKE_TIMEOUT_S)
                if port:
                    self._on[pid] = switch_on(port)
                    fresh.append(pid)
            except TimeoutError:
                continue  # busy, not unable: the next question tries again
            except (OSError, ValueError, KeyError, IndexError, AttributeError):
                if os.path.exists(f"/proc/{pid}"):
                    self._cannot.add(pid)
        return fresh

    def pages_to_come(self, pids: list[int]) -> bool:
        """Whether a page in view has something on it, so that its tree is only late. Waits for a renderer that is busy."""
        for ws in filter(None, map(self._on.get, pids)):
            try:
                for t in ws.call("Target.getTargets").get("targetInfos") or []:
                    if t.get("type") != "page" or str(t.get("url") or "").startswith(AX_PAGE):
                        continue
                    sid = ws.call("Target.attachToTarget", {"targetId": t["targetId"], "flatten": True})["sessionId"]
                    got = ws.call("Runtime.evaluate", {"expression": PAGE_HAS_CONTENT}, sid)
                    ws.call("Target.detachFromTarget", {"sessionId": sid})
                    if got.get("result", {}).get("value") is True:
                        return True
            except TimeoutError:
                return True
            except (OSError, ValueError, KeyError):
                continue
        return False

    @property
    def awake(self) -> bool:
        return bool(self._on)

    def unreadable(self, pids: list[int]) -> bool:
        return any(p in self._cannot for p in pids)

    def rest(self) -> None:
        for ws in self._on.values():
            ws.close()
        self._on.clear()
        self._cannot.clear()
