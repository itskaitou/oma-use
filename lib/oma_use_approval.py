#!/usr/bin/env python3
"""Approval gate between a paused live run and the person at the machine.

A run that SafetyGuard stops opens one pending gate and waits. Only `decide()` answers it, and it has three
callers: the `oma-use voice approve|deny` CLI (bar button or a real terminal), speech heard by the mic, and a phone paired
with `oma-use remote`.
Nothing here is reachable from the VLM action space or the browser page.

Files live in $XDG_RUNTIME_DIR/oma-use/gates (0700): <id>.json while pending, <id>.decision once answered.
Zero third-party dependencies. MIT License.
"""
from __future__ import annotations

import json
import os
import re
import secrets
import stat
import threading
import time
from typing import Any

GATE_TIMEOUT_S = 120.0
DECISIONS = ("once", "always", "deny")
_GATE_ID_RE = re.compile(r"^[0-9a-f]{16}$")
_POLL_S = 0.05

_APPROVE_PHRASES = frozenset({
    "approve", "approve it", "approve once", "approved", "allow", "allow it", "allow once", "continue",
})
_DENY_PHRASES = frozenset({
    "deny", "deny it", "denied", "reject", "reject it", "dont allow", "do not allow", "dont approve", "do not approve",
    "dont continue", "do not continue",
})

# Set by coding-agent harnesses in every command they run
_AGENT_ENV = ("OMA_THREAD_ID", "CLAUDECODE", "CLAUDE_CODE_SESSION_ID", "CODEX_THREAD_ID", "CODEX_SANDBOX", "GEMINI_CLI")
_WRAPPER_COMMS = frozenset({"bash", "sh", "dash", "zsh", "env", "python3", "python", "oma-use"})
_SHELL_COMMS = frozenset({"quickshell", "qs"})


def gates_dir() -> str:
    base = os.environ.get("XDG_RUNTIME_DIR") or f"/tmp/oma-use-{os.getuid()}"
    d = os.environ.get("OMA_USE_GATES_DIR") or os.path.join(base, "oma-use", "gates")  # the override is for tests
    os.makedirs(d, mode=0o700, exist_ok=True)
    st = os.lstat(d)
    if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.getuid():
        raise PermissionError(f"{d} is not a directory owned by this user")
    os.chmod(d, 0o700)
    return d


def _write_private(path: str, data: dict[str, Any]) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump(data, fh)


def _read(path: str) -> dict[str, Any] | None:
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


def _unlink(path: str) -> None:
    try:
        os.unlink(path)
    except OSError:
        pass


class ApprovalGate:
    """One pending question. The waiting run owns it and must close() it."""

    def __init__(self, category: str, domain: str = "", can_always: bool = False, timeout_s: float = GATE_TIMEOUT_S, **shown: str) -> None:
        """shown: what else helps a person decide, such as origin ("bg:SESSION" for a hidden session), action and label."""
        self.gate_id = secrets.token_hex(8)
        self.timeout_s = float(timeout_s)
        self._deadline = time.monotonic() + self.timeout_s
        base = os.path.join(gates_dir(), self.gate_id)
        self._pending, self._decision = base + ".json", base + ".decision"
        _write_private(self._pending, {
            **shown,
            "gate_id": self.gate_id, "category": category, "domain": domain, "can_always": bool(can_always),
            "pid": os.getpid(), "opened": time.monotonic(), "expires": self._deadline,
        })

    def wait(self, cancel_event: threading.Event | None = None) -> str:
        """Return once, always, deny, timeout or cancel."""
        cancel = cancel_event or threading.Event()
        while True:
            if cancel.is_set():
                return "cancel"
            got = _read(self._decision)
            if got is not None:
                d = str(got.get("decision") or "")
                return d if d in DECISIONS else "deny"
            left = self._deadline - time.monotonic()
            if left <= 0:
                return "timeout"
            cancel.wait(min(_POLL_S, left))

    def close(self) -> None:
        _unlink(self._pending)
        _unlink(self._decision)


def _pid_alive(pid: Any) -> bool:
    try:
        os.kill(int(pid), 0)
        return True
    except (OSError, TypeError, ValueError):
        return False


def pending_gates() -> list[dict[str, Any]]:
    """Unanswered, unexpired gates of live processes. Leftovers of dead ones are removed."""
    out = []
    d = gates_dir()
    for name in sorted(os.listdir(d)):
        gid, ext = os.path.splitext(name)
        if ext != ".json" or not _GATE_ID_RE.match(gid):
            continue
        g = _read(os.path.join(d, name))
        if g is None or not _pid_alive(g.get("pid")):
            if g is not None:
                _unlink(os.path.join(d, name))
                _unlink(os.path.join(d, gid + ".decision"))
            continue
        if float(g.get("expires") or 0) > time.monotonic() and not os.path.exists(os.path.join(d, gid + ".decision")):
            out.append(g)
    return out


def decide(decision: str, gate_id: str = "") -> dict[str, Any]:
    """Answer a pending gate. The first answer wins; an unknown, stale or answered gate is an error."""
    if decision not in DECISIONS:
        return {"ok": False, "error": f"unknown decision {decision!r}"}
    gates = pending_gates()
    if gate_id:
        gates = [g for g in gates if g.get("gate_id") == gate_id]
    if not gates:
        return {"ok": False, "error": "nothing is waiting for approval" if not gate_id else "that request is no longer waiting"}
    if len(gates) > 1:
        return {"ok": False, "error": "more than one request is waiting; pass --gate ID"}
    g = gates[0]
    if decision == "always" and not g.get("can_always"):
        return {"ok": False, "error": f"'{g.get('category')}' cannot be always allowed here; approve once or deny"}
    path = os.path.join(gates_dir(), f"{g['gate_id']}.decision")
    tmp = f"{path}.{os.getpid()}.{secrets.token_hex(4)}"
    _write_private(tmp, {"decision": decision})
    try:
        os.link(tmp, path)  # atomic, and fails if someone answered first
    except FileExistsError:
        return {"ok": False, "error": "that request was already answered"}
    finally:
        _unlink(tmp)
    return {"ok": True, "decision": decision, "gate_id": g["gate_id"], "category": g.get("category"), "domain": g.get("domain")}


def spoken_decision(text: str) -> str:
    """'once', 'deny' or '' for a whole utterance. Only exact short phrases count, never part of a sentence."""
    norm = " ".join(re.sub(r"[^a-z\s]", "", (text or "").lower()).split())
    return "once" if norm in _APPROVE_PHRASES else ("deny" if norm in _DENY_PHRASES else "")


def _proc_parent(pid: int) -> tuple[str, int]:
    with open(f"/proc/{pid}/stat", encoding="utf-8", errors="replace") as fh:
        raw = fh.read()
    comm = raw[raw.index("(") + 1:raw.rindex(")")]
    return comm, int(raw[raw.rindex(")") + 2:].split()[1])


def person_at_machine() -> tuple[bool, str]:
    """Was this command started by the desktop bar or typed in a terminal, rather than run by an agent?

    This keeps agents from approving their own actions by accident or habit. It is not a security boundary:
    a hostile process running as the same user could still fake a terminal or write the decision file.
    """
    pid = os.getppid()
    try:
        for _ in range(8):
            comm, parent = _proc_parent(pid)
            if comm in _SHELL_COMMS:
                return True, "bar"
            if comm not in _WRAPPER_COMMS:
                break
            pid = parent
    except (OSError, ValueError, IndexError):
        pass
    marker = next((k for k in _AGENT_ENV if k in os.environ), "")
    if marker:
        return False, "an agent session cannot do this; use the bar, your voice or your own terminal"
    try:
        if os.isatty(0):
            return True, "terminal"
    except OSError:
        pass
    return False, "this needs the bar, your voice or a real terminal"
