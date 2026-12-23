#!/usr/bin/env python3
"""What did they just say? One small text-only model call turns an utterance into a routing decision.

Kinds: stop, ignore (not a request), wait (cut off mid-sentence), pace (slower, faster, normal), replace
(correct or change the running request), queue (do this afterwards), step (one interface action, count times)
and task (reach a result, however many actions that takes).

Clear stops and bare pace words are decided here without the model, so they never wait for it. When the model
cannot be reached, understand() returns None and the caller falls back to its own rules.

The idea of one fast text call in place of phrase rules comes from paraglide (MIT/Apache-2.0), and the split
between one press and an outcome from Doppio (MIT). This is an independent implementation.
"""
from __future__ import annotations

import dataclasses
import http.client
import json
import os
import re
import sys
import threading
import time
import urllib.parse
from typing import Any, Callable

_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

from oma_use_runner import extract_json_object, load_vlm_config  # noqa: E402

KINDS = ("stop", "ignore", "wait", "pace", "replace", "queue", "step", "task")
PACES = ("slower", "faster", "normal")
PACE_LEVELS_MS = (0, 600, 1200, 2000, 2500)
MAX_PACE_MS = PACE_LEVELS_MS[-1]
MAX_COUNT = 20
TIMEOUT_S = 2.5
COOLDOWN_S = 20.0  # after a failed call, do not make every utterance wait for the timeout again

SYSTEM_PROMPT = """You route what someone says to a browser assistant that acts on the page they are looking at.
The words come from speech-to-text: expect filler, repeats, misheard words and sentences cut off in the middle.
Reply with one JSON object and nothing else:
{"kind":K,"count":N,"pace":P,"scope":S,"goal":G}

K is exactly one of:
stop - they want the assistant to stop or hold on, however messily they say it ("whoa, hang on, wait")
ignore - no request in it: filler, a lead-in, thanks, talking to someone else ("okay so", "alright", "um now")
wait - a request that breaks off before saying what they want ("can you find me", "search for")
pace - only about speed ("slower", "you went too fast", "slowly", "normal speed")
replace - corrects, refines or changes the running or last request ("no, the other one", "not flats, just houses")
queue - extra work for after the running request ("and then open the cart", "after that, sort by price")
step - one interface action, or that same action a stated number of times ("next", "go back twice", "zoom in again", "open the first one", "close that panel")
task - a result to reach that may take several or an unknown number of actions ("go to the last slide", "go to the first photo", "back to the start", "look through the photos", "keep scrolling", "find a cheap flight")

count: how many times for step (1 unless a number is said), else 0.
pace: "slower", "faster" or "normal" when the new words ask for that speed, also inside another request ("now slowly go right"), else "".
scope: "all" when they say to stop everything, else "".
goal: for replace, queue, step and task, the full instruction in plain words. Remove filler and speed words. Fill in what "it", "that one" or a refinement refers to from the context, and keep every detail they gave: a refinement keeps the earlier conditions it does not change. Never add details nobody said. Otherwise "".

Rules:
- Filler in front changes nothing: "okay, so next" is step 1, not ignore or wait.
- first, last, end, until, keep, all, through and "look for" name a result: task. Only "open" or "click" the first or top one is a single click: step.
- Two different actions in one request ("scroll up and open that one") are a task.
- A complete new action ("zoom in", "next", "go back") is a step even while something is running, not replace.
- "Go to the first" or "go to the last" of a series can take many presses: always task, never step.
- "again" and "one more" ask for the last action one more time: step 1, never wait.
- pace is only about how fast. Too far, too much or the wrong way is about the result: replace.
- Stopping or closing something on the page ("stop the video", "close this tab") is a step, not stop.
- wait is only for a sentence with its ending missing. A short but complete phrase is not wait.
- "the other one" or "not that one" means a different one than its last action or the last request clicked: name in goal what it is and which one it is not.
- "do that again" repeats the last request, even one that was stopped.
- Context marked unfinished is the start of a sentence: if the new words continue it, join both into one task."""

_STOP_WORDS = frozenset({"stop", "halt", "cancel", "abort", "pause", "freeze", "quit"})
_STOP_FILLER = frozenset({
    "it", "that", "this", "now", "please", "just", "ok", "okay", "no", "wait", "oh", "hey", "alright", "right", "there",
    "whoa", "yeah", "um", "uh", "so", "and",
})
_FOLLOW_UP = re.compile(
    r"^(?:(?:okay|ok|so|um|uh)[\s,]+)*(?:and\s+)?(?:then|after that|afterwards|(?:when|once|after)\s+(?:you(?:'re| are)|that's|that is|it's|it is)\s+(?:done|finished))\b[\s,]*(?:then\s+)?", re.I)
_PACE_WORDS = {
    "slower": "slower", "slow down": "slower", "slowly": "slower", "more slowly": "slower", "go slower": "slower", "too fast": "slower",
    "faster": "faster", "speed up": "faster", "go faster": "faster", "quicker": "faster", "too slow": "faster",
    "normal speed": "normal", "normal pace": "normal", "regular speed": "normal", "back to normal speed": "normal",
}
_PACE_FILLER = frozenset({"okay", "ok", "please", "no", "now", "a", "bit", "little", "even", "much", "very", "way", "still", "dude", "that's", "thats"})


@dataclasses.dataclass(frozen=True)
class Understood:
    kind: str
    goal: str = ""
    count: int = 0
    pace: str = ""
    scope: str = ""
    source: str = "model"  # or "instant", or "rule" when there was no answer
    ms: float = 0.0


def _words(text: str) -> list[str]:
    return re.sub(r"[^a-z0-9'\s]+", " ", (text or "").lower().replace("’", "'")).split()


def only_stop(text: str) -> bool:
    """True when the whole utterance is stop words and filler, repeated any number of times."""
    words = _words(text)
    return any(w in _STOP_WORDS for w in words) and all(w in _STOP_WORDS or w in _STOP_FILLER for w in words)


def only_pace(text: str) -> str:
    """slower, faster or normal when the whole utterance is just that, else an empty string."""
    left = _words(text)
    found: set[str] = set()
    while left:
        for size in (4, 3, 2, 1):
            hit = _PACE_WORDS.get(" ".join(left[:size])) if len(left) >= size else None
            if hit:
                found.add(hit)
                left = left[size:]
                break
        else:
            if left[0] not in _PACE_FILLER:
                return ""
            left = left[1:]
    return found.pop() if len(found) == 1 else ""


def instant(text: str) -> Understood | None:
    """The few decisions that must not wait for a model."""
    if only_stop(text):
        return Understood("stop", source="instant")
    pace = only_pace(text)
    return Understood("pace", pace=pace, source="instant") if pace else None


def follow_up(text: str) -> Understood | None:
    """Without a model: "and then ..." or "after that ..." adds to the running request instead of replacing it."""
    rest = _FOLLOW_UP.sub("", " ".join((text or "").split()))
    return Understood("queue", goal=rest, source="rule") if rest and rest != " ".join((text or "").split()) else None


def next_pace_ms(current: int, pace: str, default: int = 0) -> int:
    if pace == "slower":
        return next((v for v in PACE_LEVELS_MS if v > current), MAX_PACE_MS)
    if pace == "faster":
        return next((v for v in reversed(PACE_LEVELS_MS) if v < current), 0)
    return max(0, min(MAX_PACE_MS, int(default))) if pace == "normal" else current


def parse(reply: str, text: str) -> Understood | None:
    """Read the model's reply; None when it is not a usable decision."""
    obj = extract_json_object(reply or "")
    if not isinstance(obj, dict):
        return None
    kind = str(obj.get("kind") or "").strip().lower()
    pace = str(obj.get("pace") or "").strip().lower()
    pace = pace if pace in PACES else ""
    if kind not in KINDS or (kind == "pace" and not pace):
        return None
    goal = " ".join(str(obj.get("goal") or "").split())[:600] if kind in ("replace", "queue", "step", "task") else ""
    if not goal and kind in ("replace", "queue", "step", "task"):
        goal = " ".join((text or "").split())
    count = 0
    if kind == "step":
        try:
            count = max(1, min(MAX_COUNT, int(obj.get("count") or 1)))
        except (TypeError, ValueError):
            count = 1
    scope = "all" if kind == "stop" and str(obj.get("scope") or "").strip().lower() == "all" else ""
    return Understood(kind, goal=goal, count=count, pace=pace, scope=scope)


def context_text(ctx: dict[str, Any]) -> str:
    """The situation in a few lines. Page text and field values are never part of it."""
    def _clip(key: str, n: int) -> str:
        return " ".join(str(ctx.get(key) or "").split())[:n]

    running, goal, last = bool(ctx.get("running")), _clip("active_goal", 300), _clip("last_goal", 300)
    lines = [f"Running now: {goal or 'a request'}" if running else "Running now: nothing"]
    if running and ctx.get("active_action"):
        lines.append(f"Its last action: {_clip('active_action', 120)}")
    if last and not (running and last == goal):
        lines.append(f"Last request{' (stopped)' if ctx.get('last_stopped') else ''}: {last}")
    if ctx.get("turns"):
        lines.append("Requests that are over, oldest first:")
        lines += [f"- {' '.join(str(t).split())[:330]}" for t in list(ctx["turns"])[-6:]]
    if ctx.get("last_utterance"):
        lines.append(f"They said before: {_clip('last_utterance', 200)}")
    if ctx.get("unfinished"):
        lines.append(f"Unfinished, said just now: {_clip('unfinished', 200)}")
    if ctx.get("pace_ms"):
        lines.append(f"Pause between actions: {int(ctx['pace_ms'])} ms")
    if ctx.get("page_title"):
        lines.append(f"Page: {_clip('page_title', 90)}")
    return "\n".join(lines)


class Understander:
    """Keeps one connection to the model. Calling it returns None when the model gave no usable answer."""

    def __init__(self, base_url: str, model: str, api_key: str = "", timeout_s: float = TIMEOUT_S,
                 post: Callable[[dict[str, Any]], str] | None = None) -> None:
        self.base_url, self.model, self.api_key = base_url.strip().rstrip("/"), model.strip(), api_key.strip()
        self.timeout_s = float(timeout_s)
        self._post = post or self._http_post
        self._conn: http.client.HTTPConnection | None = None
        self._lock = threading.Lock()
        self._down_until = 0.0
        self._deadline = 0.0
        self.last_error = ""

    @classmethod
    def from_config(cls) -> "Understander | None":
        cfg = load_vlm_config()
        url = cfg.live_vision_url or cfg.fast_vision_url or cfg.base_url
        model = cfg.live_vision_model or cfg.fast_vision_model or cfg.model
        return cls(url, model, cfg.fast_vision_api_key or cfg.api_key) if url and model else None

    def _http_post(self, body: dict[str, Any]) -> str:
        u = urllib.parse.urlparse(self.base_url)
        path = u.path.rstrip("/")
        path += "/chat/completions" if path.endswith("/v1") else "/v1/chat/completions"
        headers = {"Content-Type": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        payload = json.dumps(body).encode("utf-8")
        deadline = self._deadline
        for attempt in (0, 1):
            fresh = self._conn is None
            left = max(0.05, deadline - time.monotonic())
            if self._conn is None:
                make = http.client.HTTPSConnection if u.scheme == "https" else http.client.HTTPConnection
                self._conn = make(u.hostname or "127.0.0.1", u.port, timeout=left)
            elif self._conn.sock is not None:
                self._conn.sock.settimeout(left)
            try:
                self._conn.request("POST", path, body=payload, headers=headers)
                resp = self._conn.getresponse()
                data = resp.read()
                if resp.status >= 400:
                    raise RuntimeError(f"HTTP {resp.status}")
                return str(json.loads(data)["choices"][0]["message"].get("content") or "")
            except Exception as exc:
                self._conn.close()
                self._conn = None
                # An idle kept-alive connection may have been closed by the server: try once on a new one
                if fresh or attempt or isinstance(exc, (TimeoutError, RuntimeError)):
                    raise
        raise RuntimeError("unreachable")

    def __call__(self, text: str, ctx: dict[str, Any]) -> Understood | None:
        with self._lock:
            t0 = time.monotonic()
            if t0 < self._down_until:
                return None
            body = {
                "model": self.model, "temperature": 0.0, "max_tokens": 200,
                "chat_template_kwargs": {"enable_thinking": False},
                "messages": [
                    {"role": "system", "content": SYSTEM_PROMPT},
                    {"role": "user", "content": f"{context_text(ctx)}\nNew words: {' '.join((text or '').split())[:800]}"},
                ],
            }
            self._deadline = t0 + self.timeout_s
            try:
                reply = self._post(body)
                got = parse(reply, text)
                if got is None and time.monotonic() - t0 < self.timeout_s / 2:
                    # Now and then a model opens with a heading and writes an essay (about 1 in 150 with several clients
                    # at once). Ask once more and hold it to JSON; not the first time, where that made decisions worse.
                    try:
                        reply = self._post({**body, "response_format": {"type": "json_object"}})
                    except RuntimeError:  # refused by a server without JSON mode
                        reply = self._post(body)
                    got = parse(reply, text)
                self.last_error = "" if got else f"unusable reply: {reply!r}"[:300]
            except Exception as exc:
                self.last_error = f"{type(exc).__name__}: {exc}"[:160]
                self._down_until = time.monotonic() + COOLDOWN_S
                return None
            return dataclasses.replace(got, ms=round((time.monotonic() - t0) * 1000.0, 1)) if got else None
