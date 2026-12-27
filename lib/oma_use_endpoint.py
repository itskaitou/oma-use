#!/usr/bin/env python3
"""Model servers that sleep when nobody uses them: wake one ahead of time, and know what to ask until it is up.

A server behind socket activation loads its model at the first connection, which can take many seconds, or answers 503 when
there is no room for it. wake() asks for its model list in the background; until that is answered, callers with another
server to go to use that one, so nobody waits for a model to load.
"""

from __future__ import annotations

import http.client
import os
import threading
import time
import urllib.parse
from typing import Any, NamedTuple

FRESH_S = 300.0  # it answered this recently: asked directly
GRACE_S = 0.6  # how long after wake() a server that is up may take to say so
RETRY_S = 20.0  # it refused or failed: left alone this long
WAKE_S = 120.0  # longest wait for a model to load


class Server(NamedTuple):
    url: str
    model: str
    key: str = ""


class _State:
    def __init__(self) -> None:
        self.ok_at = self.down_until = self.asked_at = float("-inf")
        self.asking: threading.Event | None = None  # set once the question in flight is answered


_LOCK = threading.Lock()
_STATES: dict[str, _State] = {}


def _state(url: str) -> _State:
    return _STATES.setdefault(url.rstrip("/"), _State())


def answered(url: str) -> None:
    with _LOCK:
        s = _state(url)
        s.ok_at, s.down_until = time.monotonic(), float("-inf")


def failed(url: str) -> None:
    with _LOCK:
        s = _state(url)
        s.ok_at, s.down_until = float("-inf"), time.monotonic() + RETRY_S


def _probe(server: Server, done: threading.Event) -> None:
    good = False
    try:
        u = urllib.parse.urlparse(server.url)
        make = http.client.HTTPSConnection if u.scheme == "https" else http.client.HTTPConnection
        conn = make(u.hostname or "127.0.0.1", u.port, timeout=WAKE_S)
        try:
            path = u.path.rstrip("/").removesuffix("/chat/completions")
            conn.request("GET", (path if path.endswith("/v1") else path + "/v1") + "/models", headers={"Authorization": f"Bearer {server.key}"} if server.key else {})
            resp = conn.getresponse()
            resp.read()
            good = resp.status not in (502, 503, 504)  # one without a model list is up all the same
        finally:
            conn.close()
    except (OSError, http.client.HTTPException, ValueError):
        pass
    (answered if good else failed)(server.url)
    with _LOCK:
        _state(server.url).asking = None
    done.set()


def wake(server: Server) -> None:
    """Get a sleeping server going, in the background. Costs nothing when it answered a moment ago."""
    if not server.url:
        return
    with _LOCK:
        s, now = _state(server.url), time.monotonic()
        if s.asking is not None or now - s.ok_at < FRESH_S or now < s.down_until:
            return
        s.asking, s.asked_at = threading.Event(), now
        done = s.asking
    threading.Thread(target=_probe, args=(server, done), name="oma-use-wake", daemon=True).start()


def is_up(server: Server) -> bool:
    """Whether it can be asked now. Wakes it when that is not known, and gives a server that is up the time to say so."""
    wake(server)
    with _LOCK:
        s = _state(server.url)
        done, left = s.asking, s.asked_at + GRACE_S - time.monotonic()
    if done is not None and left > 0:
        done.wait(left)
    with _LOCK:
        return time.monotonic() - s.ok_at < FRESH_S


def live_fallback(cfg: Any, url: str) -> Server | None:
    """Who answers while the live model's own server ([vlm] live_vision_url) is asleep: the fast vision server, else the main one."""
    own = (getattr(cfg, "live_vision_url", "") or "").rstrip("/")
    if not own or url.rstrip("/") != own or (os.environ.get("OMA_USE_LIVE_VLM_URL") or "").strip():  # one that was asked for by hand is not swapped
        return None
    for u, m, k in ((cfg.fast_vision_url, cfg.fast_vision_model, cfg.fast_vision_api_key), (cfg.base_url, cfg.model, cfg.api_key)):
        if u and m and u.rstrip("/") != own:
            return Server(u.rstrip("/"), m, k or cfg.api_key or "")
    return None
