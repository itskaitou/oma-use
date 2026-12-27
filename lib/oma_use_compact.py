#!/usr/bin/env python3
"""Compact action wire format (`«action!args»`) and token-by-token streaming parser.

Cuts per-step decode tokens roughly 3-5x compared with JSON tool wrappers (e.g.
`«click!512,340»` instead of `{"note":"","action":"click","x":512,"y":340,"why":"..."}`)
and emits typed text chunks incrementally as tokens arrive from SSE streams, so
long `type` / `click_type` actions execute live while the model is still decoding.

Zero third-party dependencies. MIT License.
"""
from __future__ import annotations

import re
from typing import Any

# Aliases accepted so compact prompts and RIL-style replies both normalize cleanly
_ACTION_ALIASES = {
    "double": "double_click",
    "doubleclick": "double_click",
    "right": "right_click",
    "rightclick": "right_click",
    "press": "key",
    "pause": "wait",
    "fail": "cannot",
    "refuse": "cannot",
    "answer": "done",
}

_KNOWN_ACTIONS = frozenset({
    "click", "double_click", "right_click", "scroll_click", "click_type", "type",
    "select", "scroll", "read_text", "zoom", "key", "drag", "back", "navigate",
    "switch_tab", "wait", "need_vision", "done", "cannot", "note",
})

COMPACT_CDP_SYSTEM_PROMPT = """You control one live browser tab to carry out the user's goal. Each turn you get the page (a picture, its controls, your last steps with what they really did, your notes) and reply with ONLY one compact command inside «...»:
«click!X,Y»
«scroll_click!ID»   a control listed under Offscreen
«click_type!X,Y,"text"»   clicks the field and replaces its text; add ,submit to press Return
«select!ID,"option"»   picks a choice of a [list] (or «select!X,Y,"option"»). If the wanted choice is not there, never pick another: use «cannot!"..."»
«scroll!down,5»   up|down and notches 1..12; add ,X,Y for an inner panel; «scroll!down,end» goes all the way; «scroll!"Reviews"» jumps to a listed heading
«read_text!»   reads ~3500 chars from here down (again goes on); «read_text!"Ingredients"» starts at that heading
«zoom!X,Y»   full-size crop on next turn for small print or prices
«key!Escape»
«back!»
«navigate!"https://..."»
«switch_tab!N»
«wait!2»
«done!"the full answer"»
«cannot!"what is missing"»
You forget a page once you scroll or leave it; only your notes stay. When there is a new fact on screen that the goal asks about or sets a condition on (item, rating, price, time, date...), prefix the command with note!"..." and >:
«note!"Oak Cabin: 4.7 stars, $120, 2 beds">scroll!down,5»
Rules:
- Output ONLY the «...» command. No prose, no markdown fences.
- x and y run from 0 to 1000 across the picture. Take them from UI when listed there.
- Do exactly what was asked and no more. A single-step request is done after one step that worked.
- Before done, check every part of the goal against your notes and what you see. Copy names and numbers exactly as shown; never add a detail you did not read.
- If the goal asks for information, done must contain all of it, under 120 words. Otherwise say what is now on screen.
- If something tried did not help or hit another control, try something different. If it cannot be done here, use cannot.
- Never answer a "prove you are human" check."""

COMPACT_TEXT_ONLY_PROMPT = """You carry out one step of the user's goal in a live browser tab without seeing it; when the goal asks for several, do only the next one. You get its text, the controls in view (UI, with x,y) and those further down (Offscreen). Reply with ONLY one compact command inside «...»:
When the goal means exactly one listed control, put that control's exact listed name last in quotes:
«click!X,Y,"Archive"»
«click_type!X,Y,"text",submit,"City"»   omit ,submit when Return should not be pressed
«select!ID,"option","Colour"»
«scroll_click!ID,"Imprint"»
When the goal is to scroll, go back, press a key or go to an address or tab:
«scroll!down»   add ,little or ,lot or ,end, or ,X,Y for a Scrollables panel; or «scroll!"Reviews"» for a listed heading
«key!Escape»
«back!»
«navigate!"https://..."»
«switch_tab!N»
In every other case (described by colour/icon/shape/corner, not clearly listed, or ambiguous):
«need_vision!»
Output ONLY the «...» command. Never guess, and never scroll to look for something."""

COMPACT_NATIVE_SYSTEM_PROMPT = """You control one Linux app window to carry out the user's goal. Each turn you get a picture of the window, what is known about it, your last steps with what they really did, and your notes. Reply with ONLY one compact command inside «...»:
«click!X,Y,"Save"»   the quoted label is the control's name as written there (omit if unnamed)
«double_click!X,Y,"Photos"»
«right_click!X,Y,"notes.txt"»
«type!"text",enter»   types where the cursor is; omit ,enter if Return should not be pressed. To click a field first: «type!X,Y,"text",enter» (add clear before "text" to replace existing text)
«key!ctrl+f»
«scroll!down,5,X,Y»   up|down, notches 1..15 (X,Y optional)
«drag!X1,Y1,X2,Y2»
«wait!1»
«done!"the full answer, or what is now on screen"»
«cannot!"what is missing"»
What you scrolled past or closed is forgotten; only your notes stay. Prefix with note!"..."> when there is a new fact to keep:
«note!"Invoice #42: $180">click!120,340,"Downloads"»
Rules:
- Output ONLY the «...» command. No prose, no markdown fences.
- x and y run from 0 to 1000 across the picture, at the middle of what you mean. Take them from UI when listed there.
- Do exactly what was asked and no more.
- In a terminal, type the command with ,enter and read its output before done.
- Never type a password, PIN or code, and never press anything in a password or permission prompt: use cannot.
- If the goal cannot be done in this app, use cannot and say why."""


def _num(raw: str) -> int | float | None:
    s = raw.strip()
    if not s:
        return None
    try:
        v = float(s)
    except ValueError:
        return None
    if v != v or abs(v) > 1e6:
        return None
    return int(v) if re.fullmatch(r"-?\d+", s) else v


def _unescape_char(buf: str, c: str) -> tuple[str | None, str, bool]:
    """Incremental string unescape inside double quotes.

    Returns (emitted_char_or_None, next_escape_buf, closed_quote).
    """
    if not buf:
        if c == "\\":
            return None, "\\", False
        if c == '"':
            return None, "", True
        return c, "", False
    nxt = buf + c
    if len(nxt) == 2:
        if c in ("n", "t", "r"):
            return {"n": "\n", "t": "\t", "r": "\r"}[c], "", False
        if c == "u":
            return None, nxt, False
        return c, "", False
    if len(nxt) == 6:
        try:
            return chr(int(nxt[2:], 16)), "", False
        except ValueError:
            return "", "", False
    return None, nxt, False


def _event_to_action(name: str, args: list[tuple[str, bool]]) -> dict[str, Any] | None:
    """Convert one parsed compact event (name, [(val, was_quoted), ...]) into an oma-use action dict."""
    kind = _ACTION_ALIASES.get(name.strip().lower(), name.strip().lower())
    if kind not in _KNOWN_ACTIONS:
        return None

    if kind == "note":
        return {"action": "note", "note": args[0][0] if args else ""}

    if kind in ("click", "double_click", "right_click"):
        out: dict[str, Any] = {"action": kind}
        nums: list[int | float] = []
        for val, quoted in args:
            if not quoted and len(nums) < 2 and (n := _num(val)) is not None:
                nums.append(n)
            elif val.strip():
                out.setdefault("control", val.strip())
        if len(nums) >= 2:
            out["x"], out["y"] = nums[0], nums[1]
        elif args:
            out["_bad_xy"] = True
        return out

    if kind == "scroll_click":
        out = {"action": "scroll_click"}
        for val, quoted in args:
            if not quoted and "id" not in out:
                digits = re.sub(r"\D", "", val)
                if digits:
                    out["id"] = int(digits)
                    continue
            if val.strip():
                out.setdefault("control", val.strip())
        return out

    if kind in ("click_type", "type"):
        out = {"action": kind}
        nums = []
        saw_text = False
        for val, quoted in args:
            low = val.strip().lower()
            if not saw_text:
                if quoted:
                    out["text"] = val
                    saw_text = True
                elif len(nums) < 2 and (n := _num(val)) is not None:
                    nums.append(n)
                elif low == "clear":
                    out["clear"] = True
                elif low in ("noclear", "keep"):
                    out["clear"] = False
                elif low in ("submit", "enter", "return"):
                    out["submit" if kind == "click_type" else "enter"] = True
                elif val.strip():
                    out["text"] = val
                    saw_text = True
            else:
                if not quoted and low in ("submit", "enter", "return"):
                    out["submit" if kind == "click_type" else "enter"] = True
                elif not quoted and low == "clear":
                    out["clear"] = True
                elif not quoted and low in ("noclear", "keep"):
                    out["clear"] = False
                elif val.strip():
                    out.setdefault("control", val.strip())
        if len(nums) >= 2:
            out["x"], out["y"] = nums[0], nums[1]
        elif len(nums) == 1:
            out["_bad_xy"] = True
        return out

    if kind == "select":
        out = {"action": "select"}
        nums = []
        texts: list[str] = []
        for val, quoted in args:
            if not quoted and not texts and len(nums) < 2 and (n := _num(val)) is not None:
                nums.append(n)
            else:
                texts.append(val)
        if len(nums) == 1:
            out["id"] = int(nums[0])
        elif len(nums) >= 2:
            out["x"], out["y"] = nums[0], nums[1]
        if texts:
            out["option"] = texts[0]
            out["text"] = texts[0]
        if len(texts) >= 2 and texts[1].strip():
            out["control"] = texts[1].strip()
        return out

    if kind == "scroll":
        out = {"action": "scroll"}
        if len(args) == 1 and args[0][1]:
            out["to"] = args[0][0]
            return out
        nums = []
        for val, quoted in args:
            low = val.strip().lower()
            if quoted and "to" not in out and "direction" not in out:
                out["to"] = val
            elif not quoted and low in ("up", "down"):
                out["direction"] = low
            elif not quoted and low in ("end", "to_end", "bottom", "top"):
                out["to_end"] = True
                if low == "top":
                    out.setdefault("direction", "up")
                elif low == "bottom":
                    out.setdefault("direction", "down")
            elif not quoted and low in ("little", "lot"):
                out["by"] = low
            elif not quoted and (n := _num(val)) is not None:
                nums.append(n)
        if "to" not in out:
            out.setdefault("direction", "down")
        if len(nums) == 1:
            n = nums[0]
            if n < 0 and "direction" not in out:
                out["direction"] = "up"
            out["notches"] = max(1, abs(int(n)))
            out["amount"] = out["notches"]
        elif len(nums) == 2:
            out["x"], out["y"] = nums[0], nums[1]
        elif len(nums) >= 3:
            out["notches"] = max(1, abs(int(nums[0])))
            out["amount"] = out["notches"]
            out["x"], out["y"] = nums[1], nums[2]
        return out

    if kind == "read_text":
        out = {"action": "read_text"}
        if args and args[0][0].strip():
            out["to"] = args[0][0]
        return out

    if kind == "zoom":
        out = {"action": "zoom"}
        nums = [n for val, quoted in args if not quoted and (n := _num(val)) is not None]
        if len(nums) >= 2:
            out["x"], out["y"] = nums[0], nums[1]
        else:
            out["_bad_xy"] = True
        return out

    if kind == "key":
        combo = "+".join(val.strip() for val, _ in args if val.strip())
        return {"action": "key", "combo": combo, "name": combo}

    if kind == "drag":
        out = {"action": "drag"}
        nums = [n for val, quoted in args if not quoted and (n := _num(val)) is not None]
        if len(nums) >= 4:
            out["x1"], out["y1"], out["x2"], out["y2"] = nums[:4]
        else:
            out["_bad_xy"] = True
        return out

    if kind == "back":
        return {"action": "back"}

    if kind == "navigate":
        return {"action": "navigate", "url": args[0][0].strip() if args else ""}

    if kind == "switch_tab":
        out = {"action": "switch_tab"}
        for val, _ in args:
            if (n := _num(val)) is not None:
                out["tab"] = int(n)
                break
        return out

    if kind == "wait":
        secs: int | float = 1.5
        for val, _ in args:
            if (n := _num(val)) is not None:
                secs = n
                break
        return {"action": "wait", "seconds": secs}

    if kind == "need_vision":
        return {"action": "need_vision", "why": args[0][0] if args else ""}

    if kind == "done":
        msg = args[0][0] if args else ""
        return {"action": "done", "summary": msg, "answer": msg}

    if kind == "cannot":
        msg = args[0][0] if args else ""
        return {"action": "cannot", "why": msg, "reason": msg}

    return None


class CompactStreamReader:
    """Streaming parser for `«...»` compact commands.

    Feeds incremental token deltas and emits:
      - ("type_start", prefix_dict) as soon as `«type!...` or `«click_type!x,y,"` opens
        its text quote, carrying coordinates/clear flags known so far
      - ("text", chunk) for each unescaped character run inside a live type/click_type string
      - ("type_end", "") when the closing quote of the typed string arrives
      - ("event", action_dict) when each command ends at `>` or `»`

    Ignores `<think>...</think>` blocks even when split across token boundaries.
    """

    def __init__(self) -> None:
        self._state = "outside"  # outside | think | name | args | quoted | typed | after
        self._think_buf = ""
        self._name = ""
        self._args: list[tuple[str, bool]] = []
        self._word = ""
        self._escape = ""
        self._typed_full: list[str] = []
        self._typed_run: list[str] = []
        self._type_started = False
        self._events: list[dict[str, Any]] = []
        self._out: list[tuple[str, Any]] = []

    def feed(self, chunk: str) -> list[tuple[str, Any]]:
        self._out = []
        for c in chunk:
            self._take(c)
        if self._typed_run:
            self._out.append(("text", "".join(self._typed_run)))
            self._typed_run.clear()
        return self._out

    def _flush_word(self) -> None:
        w = self._word.strip()
        self._word = ""
        if w:
            self._args.append((w, False))

    def _finish_event(self) -> None:
        if self._state == "args":
            self._flush_word()
        act = _event_to_action(self._name, self._args) if self._name.strip() else None
        if act is not None:
            self._events.append(act)
            self._out.append(("event", act))
        self._name = ""
        self._args = []
        self._word = ""
        self._escape = ""
        self._typed_full = []
        self._typed_run = []
        self._type_started = False

    def _type_prefix(self) -> dict[str, Any]:
        """Build the known prefix dict when a type/click_type string begins streaming."""
        kind = _ACTION_ALIASES.get(self._name.strip().lower(), self._name.strip().lower())
        out: dict[str, Any] = {"action": kind}
        nums: list[int | float] = []
        for val, quoted in self._args:
            low = val.strip().lower()
            if not quoted and len(nums) < 2 and (n := _num(val)) is not None:
                nums.append(n)
            elif not quoted and low == "clear":
                out["clear"] = True
            elif not quoted and low in ("noclear", "keep"):
                out["clear"] = False
        if len(nums) >= 2:
            out["x"], out["y"] = nums[0], nums[1]
        elif len(nums) == 1:
            out["_bad_xy"] = True
        return out

    def _take(self, c: str) -> None:
        st = self._state
        if st == "outside":
            if c == "«":
                self._think_buf = ""
                self._state = "name"
                return
            self._think_buf = (self._think_buf + c)[-8:]
            if self._think_buf.lower().endswith("<think>"):
                self._think_buf = ""
                self._state = "think"
            return

        if st == "think":
            self._think_buf = (self._think_buf + c)[-9:]
            if self._think_buf.lower().endswith("</think>"):
                self._think_buf = ""
                self._state = "outside"
            return

        if st == "name":
            if c == "!":
                self._name = self._name.strip()
                self._state = "args"
            elif c == "»":
                self._name = ""
                self._state = "outside"
            elif c.isalpha() or c == "_" or c.isspace():
                self._name += c
            else:
                self._name = ""
                self._state = "outside"
            return

        if st == "args":
            if c == '"':
                self._flush_word()
                kind = _ACTION_ALIASES.get(self._name.strip().lower(), self._name.strip().lower())
                # Stream the first quoted string of `type` or `click_type` live
                if kind in ("type", "click_type") and not self._type_started:
                    self._type_started = True
                    self._typed_full = []
                    self._typed_run = []
                    self._escape = ""
                    self._out.append(("type_start", self._type_prefix()))
                    self._state = "typed"
                else:
                    self._word = ""
                    self._escape = ""
                    self._state = "quoted"
            elif c == ",":
                self._flush_word()
            elif c == ">":
                self._finish_event()
                self._state = "name"
            elif c == "»":
                self._finish_event()
                self._state = "outside"
            else:
                self._word += c
            return

        if st == "quoted":
            ch, self._escape, done = _unescape_char(self._escape, c)
            if ch:
                self._word += ch
            if done:
                self._args.append((self._word, True))
                self._word = ""
                self._state = "args"
            return

        if st == "typed":
            ch, self._escape, done = _unescape_char(self._escape, c)
            if ch:
                self._typed_full.append(ch)
                self._typed_run.append(ch)
            if done:
                if self._typed_run:
                    self._out.append(("text", "".join(self._typed_run)))
                    self._typed_run.clear()
                self._args.append(("".join(self._typed_full), True))
                self._out.append(("type_end", ""))
                self._state = "args"
            return

    def result(self) -> dict[str, Any] | None:
        """Combine parsed events (attaching any `note` prefix to the primary action)."""
        if not self._events:
            return None
        note = ""
        primary: dict[str, Any] | None = None
        for ev in self._events:
            if ev.get("action") == "note":
                if ev.get("note"):
                    note = (note + "; " + ev["note"]).strip("; ") if note else str(ev["note"])
            elif primary is None:
                primary = dict(ev)
        if primary is None:
            return None
        if note and not primary.get("note"):
            primary["note"] = note
        return primary


def parse_compact_action(txt: str) -> dict[str, Any] | None:
    """Parse a complete compact `«...»` (or `<<...>>` fallback) reply into an action dict."""
    if not txt:
        return None
    clean = re.sub(r"<think>.*?</think>", "", txt, flags=re.S | re.I).strip()
    if "«" not in clean and "<<" in clean and ">>" in clean:
        clean = clean.replace("<<", "«").replace(">>", "»")
    if "«" not in clean:
        return None
    reader = CompactStreamReader()
    reader.feed(clean)
    return reader.result()
