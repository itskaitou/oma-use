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

MAX_COMPACT_BATCH = 6  # commands of one reply that are carried out at most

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

COMPACT_CDP_SYSTEM_PROMPT = """You control one live browser tab to carry out the user's goal. Each turn you get the page (a picture, its controls, your last steps with what they really did, your notes) and reply with ONLY one compact command inside «...» (only to fill in a form, a chain of them: see Rules):
«click!X,Y»
«scroll_click!ID»   a control listed under Offscreen
«click_type!X,Y,"text",submit»   clicks the field, replaces its text and presses Return: only for a search box that is the one field to fill in. NEVER ,submit in a form with several fields: fill them all, then press the form's own button
«select!ID,"option"»   picks a choice of a [list] (or «select!X,Y,"option"»). If the wanted choice is not there, never pick another: use «cannot!"..."»
«scroll!down,5»   up|down and notches 1..12; add ,X,Y for an inner panel; «scroll!down,end» goes all the way; «scroll!"Reviews"» jumps to a listed heading
«read_text!»   the exact page text from here down, ~3500 chars (again goes on): for code, commands, tables or long details; «read_text!"Ingredients"» starts at that heading
«zoom!X,Y»   that part at full size on your next turn: for small print, code, flags, prices or digits you cannot read for sure
«key!Escape»
«back!»
«navigate!"https://..."»
«switch_tab!N»
«wait!2»
«done!"the full answer"»
«cannot!"what is missing"»
You forget a page once you scroll or leave it; only your notes stay. So whenever the screen shows a new fact the goal asks about or sets a condition on (item, rating, price, year, date...), ALWAYS put note!"..."> before the command, whatever it is (scroll, click, click_type, navigate...), and above all before you scroll, search or leave the page. Facts for the answer only, never where things are on the screen or what you will do next:
«note!"Oak Cabin: 4.7 stars, $120, 2 beds">scroll!down,5»
«note!"Oak Cabin: built 1967">click_type!400,50,"Pine Lodge",submit»
Rules:
- Output ONLY the «...» command. No prose, no markdown fences. Always end it with », never with >: a > only follows a note.
- To fill in several fields, lists, checkboxes or radios that are all clearly visible now, chain up to 6 commands in one reply, each in its own «...»: «click_type!300,200,"Ann"»«click_type!300,260,"Oslo"»«click!120,330»
- NEVER chain anything after an action that navigates, switches tabs, scrolls, submits or changes the view. If a chain stopped early, your last steps say after which action: go on from there.
- Inside quoted text, write a double quote as \\" and a new line as \\n: "the \\"10x\\" plan".
- x and y run from 0 to 1000 across the picture. Take them from UI when listed there, as plain numbers without parentheses: «click!500,300».
- Do exactly what was asked and no more. A single-step request is done after one step that worked.
- Before a final submit or action button, and before done, verify every field and condition the goal asks for. If one was skipped, go to it first: «scroll_click!ID» for a control under Offscreen, or scroll back.
- Before done, check every part of the goal against your notes and what you see. Copy names, numbers and code exactly as shown, never guess at blurry characters (zoom or read_text first), and never add a detail you did not read.
- If the goal asks for information, done must contain all of it, under 120 words. Otherwise say what is now on screen.
- When the goal depends on something that has not happened yet (a status change, alert, countdown, incoming message, price or metric reaching a value, a slot opening), use «wait!3» to «wait!10» to watch the page: it ends early when something changes. Do not click unrelated controls, scroll a panel that is at its edge, or give up with cannot instead.
- When a click or scroll says NO_CHANGE twice in a row (say, a tab that is already active, or the end of a live feed), stop repeating it: look at what is already shown, try a different control, or wait.
- Controls tagged [disabled] cannot be clicked: stop trying to click them. A disabled Save button, for example, usually means the changes are already saved or a required field is missing.
- On time-sensitive goals, verify the exact condition asked for (say, a last or current value and not a quote, or open and not closed) before acting. When a required cleanup or follow-up action is visible, carry it out immediately, before re-checking history or extra tabs.
- If something tried did not help or hit another control, try something different. If it cannot be done here, use cannot.
- Never answer a "prove you are human" check."""

COMPACT_TEXT_ONLY_PROMPT = """You carry out one step of the user's goal in a live browser tab without seeing it; when the goal asks for several, do only the next one. You get its text, the controls in view (UI, with x,y) and those further down (Offscreen). Reply with ONLY one compact command inside «...»:
When the goal means exactly one listed control, always end with that control's name in quotes, exactly as listed. Without the name the command is refused:
«click!X,Y,"Archive"»
«click_type!X,Y,"text",submit,"City"»   the text, then the name of the [in] field; omit ,submit when Return should not be pressed
«select!ID,"option","Colour"»   the choice, then the name of the [list]: what it says now is after =, its choices in {}
«scroll_click!ID,"Imprint"»   a control under Offscreen
When the goal is to scroll, go back, press a key or go to an address or tab:
«scroll!down»   or up; add ,little or ,lot only when the goal says so, ,end only for all the way, ,X,Y only for a panel under Scrollables
«scroll!"Reviews"»   straight to a heading listed under Headings off the picture
«key!Escape»
«back!»
«navigate!"https://..."»
«switch_tab!N»
In every other case (described by colour/icon/shape/corner, not clearly listed, or ambiguous):
«need_vision!»
Output ONLY the «...» command. Never guess, and never scroll to look for something."""

COMPACT_NATIVE_SYSTEM_PROMPT = """You control one Linux app window to carry out the user's goal. Each turn you get a picture of the window, what is known about it, your last steps with what they really did, and your notes. Reply with ONLY one compact command inside «...»:
«click!"Save",X,Y»   the quoted label is the control's name as written there (omit if unnamed)
«double_click!"Photos",X,Y»
«right_click!"notes.txt",X,Y»
«type!"text",enter»   types where the cursor is; omit ,enter if Return should not be pressed. To click a field first: «type!X,Y,"text",enter» (add clear before "text" to replace existing text)
«key!ctrl+f»
«scroll!down,5,X,Y»   up|down, notches 1..15 (X,Y optional)
«drag!X1,Y1,X2,Y2»
«wait!1»
«done!"the full answer, or what is now on screen"»
«cannot!"what is missing"»
What you scrolled past or closed is forgotten; only your notes stay. When there is a new fact to keep, ALWAYS put note!"..."> before the command, whatever it is. Facts for the answer only, never where things are on the screen or what you will do next:
«note!"Invoice #42: $180">click!"Downloads",120,340»
Rules:
- Output ONLY the «...» command. No prose, no markdown fences. Always end it with », never with >: a > only follows a note.
- Inside quoted text, write a double quote as \\" and a new line as \\n: "the \\"10x\\" plan".
- x and y run from 0 to 1000 across the picture, at the middle of what you mean. Take them from UI when listed there.
- Do exactly what was asked and no more.
- In a terminal, type the command with ,enter and read its output before done.
- If something you tried did not help, or hit something else than you meant, try something different.
- Before done, check every part of the goal against the picture and your notes. Copy names and numbers exactly as shown.
- Never type a password, PIN or code, and never press anything in a password or permission prompt: use cannot.
- If the goal cannot be done in this app, use cannot and say why."""


def _num(raw: str) -> int | float | None:
    s = raw.strip().removeprefix("(").removesuffix(")").strip()  # half of an "(x,y)" copied from the UI list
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


_NO_RETURN = ("noenter", "nosubmit", "false")  # false: borrowed from the "enter":false of JSON
_FLAGS = ("submit", "enter", "return", "clear", "noclear", "keep", *_NO_RETURN)
_SCROLL_WORDS = ("up", "down", "end", "to_end", "bottom", "top", "little", "lot")
_TAKES_NUMBERS = frozenset({"click", "double_click", "right_click", "scroll_click", "select", "scroll"})
_TAKES_NAME = frozenset({"click_type", "type", "select"})  # a control's quoted name may follow the quoted text
_NO_ARGS = frozenset({"back", "read_text", "scroll", "wait", "need_vision"})  # complete without any
_LEAD_NOTE = 'note!"'  # how a reply starts whose first `«` was left out
_STRAY_ENDS_MAX = 4  # this many `»` or `>` after a `»` may be a sloppy end of the command; typing must not wait for more
_NAME_MAX = 120  # a longer quoted run after `",` is prose, and typing must not wait for it
_QUOTED_NAME = re.compile(r'"(?:\\.|[^"\\\n])*"')
_NUMBER_SO_FAR = re.compile(r"\(?\s*-?\d*\.?\d*\s*\)?")


def _command_follows(buf: str) -> bool | None:
    """Whether `buf` starts with the name of a known command and its `!`. None: more is needed to tell."""
    word, bang, _ = buf.partition("!")
    word = word.strip().lower()
    names = (*_KNOWN_ACTIONS, *_ACTION_ALIASES)
    if bang:
        return word in names
    return None if any(n.startswith(word) for n in names) else False


def _mark_closes(buf: str) -> bool | None:
    """Whether the `»` that starts `buf` ends a string that lacks its closing quote: only stray `»` or `>` may come between it and
    the next command or the end of the reply. None: more is needed to tell."""
    rest = re.sub(r"^[»>\s]+", "", buf[1:])
    if rest:  # text that goes on makes the marks part of it; a new command does not
        return _command_follows(rest[1:]) if rest[0] == "«" else False
    return None if sum(c in "»>" for c in buf[1:]) <= _STRAY_ENDS_MAX else False


def _quote_closes(kind: str, buf: str) -> bool | None:
    """Whether the unescaped `"` that starts `buf` ends its string, judged by what follows it. None: more is needed to tell."""
    i = 1
    while True:
        while i < len(buf) and buf[i].isspace():
            i += 1
        if i == len(buf):
            return None
        if buf[i] in "»>":
            return True
        if buf[i] in ";«" and kind == "note":  # «note!"..."; scroll!down,4» or note!"..."«scroll!down,4»
            return _command_follows(buf[i + 1:])
        if buf[i] != ",":
            return False
        i += 1
        while i < len(buf) and buf[i].isspace():
            i += 1
        if buf[i:i + 1] == '"':
            if kind not in _TAKES_NAME:
                return False
            m = _QUOTED_NAME.match(buf, i)
            if not m:
                return None if len(buf) - i <= _NAME_MAX and "\n" not in buf[i:] else False
            i = m.end()
            continue
        end = next((j for j in range(i, len(buf)) if buf[j] in ",»>"), len(buf))
        word = buf[i:end].strip().lower()
        words = _FLAGS + (_SCROLL_WORDS if kind == "scroll" else ())
        number = kind in _TAKES_NUMBERS and _NUMBER_SO_FAR.fullmatch(word)
        if end == len(buf):
            return None if number or any(w.startswith(word) for w in words) else False
        if word and word not in words and not number:
            return False
        i = end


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
        any_quoted = any(quoted for _, quoted in args)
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
                elif low in _NO_RETURN and any_quoted:  # else it is the text itself, without its quotes
                    out["submit" if kind == "click_type" else "enter"] = False
                elif val.strip():
                    out["text"] = val
                    saw_text = True
            else:
                if not quoted and low in ("submit", "enter", "return"):
                    out["submit" if kind == "click_type" else "enter"] = True
                elif not quoted and low in _NO_RETURN:
                    out["submit" if kind == "click_type" else "enter"] = False
                elif not quoted and low == "clear":
                    out["clear"] = True
                elif not quoted and low in ("noclear", "keep"):
                    out["clear"] = False
                elif val.strip():
                    out.setdefault("control", val.strip())
        if len(nums) >= 2:
            out["x"], out["y"] = nums[0], nums[1]
        elif nums or kind == "click_type":
            out["_bad_xy"] = True
        return out

    if kind == "select":
        out = {"action": "select"}
        nums = []
        texts: list[str] = []
        for val, quoted in args:
            if not quoted and not texts and not nums and "id" not in out and re.fullmatch(r"\[\s*\d+\s*\]", val.strip()):
                out["id"] = int(val.strip().strip("[]"))  # as the UI list shows it: [1]
            elif not quoted and not texts and "id" not in out and len(nums) < 2 and (n := _num(val)) is not None:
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

    Models forget to escape quotes inside a string, so an unescaped `"` ends it only when the rest of the
    command follows (see _quote_closes). Until that is clear, it and what comes after it are held back.
    They also forget the `"` before a `»`: that ends the string when the next command opens right after it, or the reply ends.
    Stray `»` or `>` in between (`»>`) are dropped (see _mark_closes).
    And they forget the `«` after a note's `»`: the name of a command and its `!` right there open it too, as long as there is
    no action yet. Such a bare command may turn out to be prose ("Done! I clicked it"), and is then dropped (see _is_prose).
    A reply may also start with `note!"` without its `«`; no other command is taken that way.

    Ignores `<think>...</think>` blocks even when split across token boundaries.
    """

    def __init__(self) -> None:
        self._state = "outside"  # outside | think | name | args | quoted | typed
        self._think_buf = ""
        self._after_note: str | None = None  # what came after a note's `»` while it may still be the name of a command
        self._lead: str | None = ""  # how the reply starts, while that may still be a note without its `«`
        self._bare = False  # the command being read had no `«`
        self._name = ""
        self._args: list[tuple[str, bool]] = []
        self._word = ""
        self._escape = ""
        self._held = ""  # a `"` or `»` inside a string that may or may not end it, and what came after it
        self._typed_full: list[str] = []
        self._typed_run: list[str] = []
        self._type_started = False
        self._events: list[dict[str, Any]] = []
        self._chain: list[dict[str, Any]] = []  # the actions among them, up to the first command that could not be read
        self._chain_over = False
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
        act = _event_to_action(self._name, self._args) if self._name.strip() and not self._is_prose() else None
        if act is not None:
            self._events.append(act)
            self._out.append(("event", act))
            if act["action"] != "note" and not self._chain_over:
                self._chain.append(act)
        elif self._chain and self._name.strip():  # what was to be done in between is not known, so nothing after it is either
            self._chain_over = True
        self._bare = False
        self._name = ""
        self._args = []
        self._word = ""
        self._escape = ""
        self._typed_full = []
        self._typed_run = []
        self._type_started = False

    def _is_prose(self) -> bool:
        """Whether a command without its `«` has unquoted words that no command takes: "Done! I clicked it"."""
        return self._bare and _ACTION_ALIASES.get(self._name.lower(), self._name.lower()) != "key" and any(
            not quoted and _num(val.strip("[]")) is None and val.lower() not in _FLAGS + _SCROLL_WORDS for val, quoted in self._args)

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
        elif nums or kind == "click_type":
            out["_bad_xy"] = True
        return out

    def _add(self, text: str) -> None:
        """Add literal text to the string that is open."""
        if self._state == "typed":
            self._typed_full.append(text)
            self._typed_run.append(text)
        else:
            self._word += text

    def _close_string(self) -> None:
        if self._state == "typed":
            if self._typed_run:
                self._out.append(("text", "".join(self._typed_run)))
                self._typed_run.clear()
            self._args.append(("".join(self._typed_full), True))
            self._out.append(("type_end", ""))
        else:
            self._args.append((self._word, True))
            self._word = ""
        self._state = "args"

    def _release(self, closes: bool) -> None:
        """Settle the held `"` or `»`, then read what came after it as usual (it may hold the next candidate)."""
        held, self._held = self._held, ""
        if closes:
            self._close_string()
            if held[0] == "»":
                self._take("»")
        else:
            self._add(held[0])
        for c in held[1:]:
            self._take(c)

    def _take_in_string(self, c: str) -> None:
        if self._held:
            self._held += c
            if self._held[0] == '"':
                kind = _ACTION_ALIASES.get(self._name.lower(), self._name.lower())
                closes = _quote_closes(kind, self._held)
                if closes is not None:
                    self._release(closes)
            elif (closes := _mark_closes(self._held)) is not None:
                self._release(closes)
        elif not self._escape and c in '"»':
            self._held = c
        else:
            ch, self._escape, _ = _unescape_char(self._escape, c)
            if ch:
                self._add(ch)

    def _end_of_reply(self, truncated: bool = False) -> None:
        """Nothing more comes. Models sometimes leave out the last `»`, or the `"` before it: a reply that ended by itself is
        closed here. One that was cut off (`truncated`), or that stops inside a string, stays unfinished."""
        self._out = []
        while self._held:
            if truncated:
                self._release(False)
            elif self._held[0] == "»":
                self._release(_mark_closes(self._held) is None and "«" not in self._held)
            else:  # `"` or `",submit` closes the string; after `",` more was to come
                kind = _ACTION_ALIASES.get(self._name.lower(), self._name.lower())
                self._release(not self._held.rstrip().endswith(",") and _quote_closes(kind, self._held + "»") is True)
        if self._state == "args" and not truncated:
            self._flush_word()
            if self._args or _ACTION_ALIASES.get(self._name.lower(), self._name.lower()) in _NO_ARGS:
                self._finish_event()
                self._state = "outside"

    def _take(self, c: str) -> None:
        st = self._state
        if st == "outside":
            if self._lead is not None and (self._lead or not c.isspace()):
                self._lead = (self._lead + c).lower()
                if self._lead == _LEAD_NOTE:
                    self._lead, self._name, self._bare, self._state = None, "note", True, "args"
                    self._take(c)
                    return
                if not _LEAD_NOTE.startswith(self._lead):
                    self._lead = None
            if c == "«":
                self._think_buf = ""
                self._after_note = None
                self._state = "name"
                return
            if self._after_note is not None:
                self._after_note += c
                follows = _command_follows(self._after_note)
                if follows:
                    self._name = self._after_note[:-1].strip()
                    self._bare = True
                    self._think_buf = ""
                    self._state = "args"
                if follows is not None:
                    self._after_note = None
                if follows:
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
                self._lead = "" if not self._events else None
            return

        if st == "name":
            if c == "!":
                self._name = self._name.strip()
                self._state = "args"
            elif c == "»":
                self._chain_over = self._chain_over or bool(self._chain and self._name.strip())
                self._name = ""
                self._state = "outside"
            elif c.isalpha() or c == "_" or c.isspace():
                self._name += c
            else:
                self._chain_over = self._chain_over or bool(self._chain) and c not in ">«"
                self._name = ""
                self._state = "outside"
            return

        if st == "args":
            if c == '"':
                self._flush_word()
                if self._is_prose():  # before anything is typed live
                    self._finish_event()
                    self._state = "outside"
                    return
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
            elif c == ">" or (c == ";" and self._args and not self._word.strip() and self._name.lower() == "note"):
                self._finish_event()
                self._state = "name"
            elif c == "»":
                self._finish_event()
                self._state = "outside"
                if self._events and all(e["action"] == "note" for e in self._events):
                    self._after_note = ""
            elif c == "«" and (self._bare or self._name.lower() == "note" and self._args and not self._word.strip()):
                # the next command opens: this one lacked its `»` too, or was a word like "Wait!"
                self._flush_word()
                if not self._args:
                    self._name = ""
                self._finish_event()
                self._state = "name"
            else:
                self._word += c
            return

        self._take_in_string(c)  # quoted | typed

    def result(self, truncated: bool = False) -> dict[str, Any] | None:
        """Combine parsed events (attaching any `note` prefix to the primary action). Call it when the reply is over;
        `truncated` says that it hit the token limit, so a command without its `»` is not taken."""
        self._end_of_reply(truncated)
        if not self._events:
            return None
        note, primary = self._note_and_primary()
        if primary is None:
            return None
        if note and not primary.get("note"):
            primary["note"] = note
        return primary

    def results(self, truncated: bool = False) -> list[dict[str, Any]]:
        """Every action of a finished reply in order, the first as result() gives it. One that was cut off, or that comes after a
        command that could not be read, is left out, and so is all beyond MAX_COMPACT_BATCH."""
        first = self.result(truncated)
        return [first, *map(dict, self._chain[1:MAX_COMPACT_BATCH])] if first is not None else []

    def only_note(self, truncated: bool = False) -> str:
        """The note of a finished reply that has no action to go with it, else "". A note that was cut off does not count."""
        self._end_of_reply(truncated)
        note, primary = self._note_and_primary()
        return note if primary is None else ""

    def _note_and_primary(self) -> tuple[str, dict[str, Any] | None]:
        note = ""
        primary: dict[str, Any] | None = None
        for ev in self._events:
            if ev.get("action") == "note":
                if ev.get("note"):
                    note = (note + "; " + ev["note"]).strip("; ") if note else str(ev["note"])
            elif primary is None:
                primary = dict(ev)
        return note, primary


def _read_reply(txt: str) -> CompactStreamReader | None:
    """A reader that was fed the whole reply, or None when there is no compact command in it."""
    if not txt:
        return None
    clean = re.sub(r"<think>.*?</think>", "", txt, flags=re.S | re.I).strip()
    if "«" not in clean and "<<" in clean and ">>" in clean:
        clean = clean.replace("<<", "«").replace(">>", "»")
    if "«" not in clean and not clean.lower().startswith(_LEAD_NOTE):
        return None
    reader = CompactStreamReader()
    reader.feed(clean)
    return reader


def parse_compact_action(txt: str, truncated: bool = False) -> dict[str, Any] | None:
    """Parse a compact `«...»` (or `<<...>>` fallback) reply into an action dict. `truncated`: it hit the token limit."""
    reader = _read_reply(txt)
    return reader.result(truncated) if reader is not None else None


def parse_compact_actions(txt: str, truncated: bool = False) -> list[dict[str, Any]]:
    """All actions of a compact reply in order (`«click!1,2»«click!3,4»`), at most MAX_COMPACT_BATCH; [] when there is none.
    The first is what parse_compact_action() gives, with the reply's note."""
    reader = _read_reply(txt)
    return reader.results(truncated) if reader is not None else []


def extract_compact_note(txt: str, truncated: bool = False) -> str:
    """The note of a reply that is `«note!"..."»` or `«note!"...">` without any action, else ""."""
    reader = _read_reply(txt)
    return reader.only_note(truncated) if reader is not None else ""
