#!/usr/bin/env python3
"""Short-term memory of the last few spoken requests, including the ones that were stopped or replaced.

It lets "no, the other one" or "do that again" refer to what the assistant just did. It lives in memory only and
holds what was asked, how it ended and the last action's target: never typed text, field values or page text.

Remembering cancelled requests together with finished ones is an idea from localdive (Apache-2.0,
session/duplex.py). This is an independent implementation.
"""
from __future__ import annotations

import collections
import dataclasses
import os
import sys
import threading
import time
from typing import Any

_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

from oma_use_world import scrub, url_path  # noqa: E402

MAX_TURNS = 6
MAX_AGE_S = 600.0  # what was done ten minutes ago is not what "the other one" is about
PROMPT_TOKENS = 60
_KEYS = frozenset({"return", "enter", "escape", "esc", "tab", "backspace", "space", "down", "up", "left", "right", "alt+left", "alt+right",
                   "pageup", "pagedown", "home", "end", "delete"})


@dataclasses.dataclass(eq=False)
class Turn:
    utterance: str
    goal: str
    kind: str  # task, step, replace or queue
    status: str = "running"  # then done, stopped, replaced, failed, blocked or not possible there
    last_action: str = ""
    page_title: str = ""
    url_path: str = ""
    at: float = 0.0


def _clean(text: Any, limit: int) -> str:
    out = scrub(text).replace('"', "'")
    return out if len(out) <= limit else out[: limit - 1].rstrip() + "…"


def _tokens(text: str) -> float:
    """A cautious estimate: Latin letters share tokens, digits, signs and emoji do not."""
    def weigh(c: str) -> float:
        if c.isalpha():
            return (0.5 if c.isupper() else 0.22) if c.isascii() else 0.75
        return 0.12 if c == " " else 1.0 if c.isascii() else 2.5

    return sum(map(weigh, text))


def describe_action(info: dict[str, Any]) -> str:
    """One action in a few words. Typed text and unnamed keys are left out."""
    kind, label = str(info.get("kind") or ""), _clean(info.get("label"), 40)
    named = f' "{label}"' if label else ""
    if kind in ("click", "scroll_click", "double_click", "right_click"):
        at = f" at ({int(info['x'])},{int(info['y'])})" if info.get("x") is not None and info.get("y") is not None else ""
        return {"double_click": "double-", "right_click": "right-"}.get(kind, "") + f"clicked{named}{at}"
    if kind in ("click_type", "type"):
        return f"typed into{named or ' a field'}"
    if kind == "select":
        return f"chose in{named or ' a list'}"
    if kind == "key":
        key = str(info.get("key") or "").strip().lower()
        return f"pressed {key}" if key in _KEYS else "pressed a key"
    if kind == "scroll":
        return "scrolled up" if str(info.get("direction") or "").lower() == "up" else "scrolled down"
    return {"navigate": "opened another page", "back": "went back", "switch_tab": "switched tab", "drag": "dragged"}.get(kind, "")


class TurnMemory:
    def __init__(self, size: int = MAX_TURNS) -> None:
        self._turns: collections.deque[Turn] = collections.deque(maxlen=size)
        self._lock = threading.Lock()

    def start(self, utterance: str, goal: str, kind: str, title: str = "", url: str = "") -> Turn:
        turn = Turn(_clean(utterance, 160), _clean(goal, 160), kind, page_title=_clean(title, 60),
                    url_path=url_path(url) if url else "", at=time.monotonic())
        with self._lock:
            self._turns.append(turn)
        return turn

    def acted(self, turn: Turn, info: dict[str, Any]) -> None:
        """Note an action that went out. A run may still report its last one after it was stopped."""
        done = describe_action(info)
        with self._lock:
            turn.last_action = done or turn.last_action
            turn.page_title = _clean(info.get("title"), 60) or turn.page_title
            turn.url_path = url_path(str(info["url"])) if info.get("url") else turn.url_path
            turn.at = time.monotonic()

    def end(self, turn: Turn | None, status: str) -> None:
        """The first ending counts: a stopped run that winds down is still a stopped run."""
        with self._lock:
            if turn is not None and turn.status == "running":
                turn.status, turn.at = status, time.monotonic()

    def recent(self, skip: Turn | None = None) -> list[Turn]:
        """Oldest first, as copies."""
        now = time.monotonic()
        with self._lock:
            return [dataclasses.replace(t) for t in self._turns if t is not skip and now - t.at <= MAX_AGE_S]

    def context_lines(self) -> list[str]:
        """For the utterance router: one line for each request that is over, oldest first."""
        return [
            f'"{t.goal or t.utterance}": {t.status}' + (f", last action: {t.last_action}" if t.last_action else "")
            + (f', on "{t.page_title}"' if t.page_title else "") + (f" {t.url_path}" if t.url_path else "")
            for t in self.recent() if t.status != "running"
        ]

    def prompt_line(self, skip: Turn | None = None) -> str:
        """For the browser loop: at most PROMPT_TOKENS, so older requests drop out first."""
        head, parts = "Recent turns (over, do not redo): ", []
        for t in reversed(self.recent(skip)):
            action = t.last_action if not parts else t.last_action.split(" at (")[0]  # only the newest needs the spot
            for limit in (60, 24, 10):  # a long request is shortened before it is left out
                part = f'"{_clean(t.goal or t.utterance, limit)}" {t.status}' + (f", {action}" if action else "")
                if _tokens(head + "; ".join([part, *parts])) <= PROMPT_TOKENS:
                    parts.insert(0, part)
                    break
            else:
                break
        return head + "; ".join(parts) if parts else ""
