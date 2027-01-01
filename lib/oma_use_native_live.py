#!/usr/bin/env python3
"""Live control of a native Linux app when no web page is in front.

The same small loop as the browser lane (oma_use_cdp_live): look, ask for one action, do it, say plainly what happened.
A native app has no page to ask, so this one looks at a picture of the window, adds what AT-SPI2 knows when the app
offers it, and acts through oma-used's virtual pointer and keyboard.

Those share the person's own mouse and focus, so this lane gives way:
  - before every input: the stop flag, the focused window, the window's place and the mouse are checked again
  - a hand on the mouse or keyboard ends the run (before the first input it only waits for the hand to rest)
  - sign-in windows, keyrings and password managers are never looked at or typed into, nor is a terminal's password prompt

Zero third-party dependencies (Python stdlib, and PIL to see small changes and to mask fields). MIT License.
"""
from __future__ import annotations

import fcntl
import io
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import termios
import threading
import time
from typing import Any, Callable

_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

import oma_use_endpoint as endpoint  # noqa: E402
from oma_use_cdp_live import (  # noqa: E402
    ANSWER_MAX,
    NOT_DONE_MAX,
    STEPS_SHOWN,
    SHOW_HINT,
    LiveCuaVlmClient,
    NoAction,
    _append_live_log,
    _AUTO_CATEGORIES,
    _changed_lines,
    _describe_change,
    _End,
    _is_browser_window,
    _mask_secret_pixels,
    _matches_stop_before,
    _no_focus_steal,
    _resolve_live_vlm_endpoint,
    _screen_label_for_rect,
    _Stopped,
    partly_typed,
    _take_note,
    _try,
    _window_rect_from_state,
    _window_under_mouse,
    _window_workspace,
)
from oma_use_compact import COMPACT_NATIVE_SYSTEM_PROMPT  # noqa: E402
from oma_use_recorder import get_active_recorder  # noqa: E402
from oma_use_world import LiveWorld  # noqa: E402
from oma_use_runner import SafetyGuard, SafetyVerdict, load_safety_policy, load_vlm_config  # noqa: E402
from oma_use_telemetry import log_event  # noqa: E402
from oma_use_world import scrub_secrets  # noqa: E402

_RUN_LOCK = threading.Lock()  # one hand on the real mouse at a time

SYSTEM_PROMPT = """You control one Linux app window to carry out the user's goal. Each turn you get a picture of the window, what is known about it, your last steps with what they really did, and your notes. Reply with ONLY one JSON action object:
{"action":"click","control":"Save","x":X,"y":Y,"why":"short"}   control is the name or label of what you press, exactly as it is written there
{"action":"double_click","control":"Photos","x":X,"y":Y,"why":"short"}   opens a file or folder in most file managers
{"action":"right_click","control":"notes.txt","x":X,"y":Y,"why":"short"}   opens its menu
{"action":"type","text":"...","enter":true,"why":"short"}   types where the cursor is; enter presses Return after it. To type into another field add "control","x","y" to click it first, and "clear":true to replace its text
{"action":"key","name":"ctrl+f","why":"short"}   one key or a combination of ctrl, alt, shift with one
{"action":"scroll","direction":"down|up","x":X,"y":Y,"amount":5,"why":"short"}   over the list or panel at x,y; at most 15
{"action":"drag","x1":X,"y1":Y,"x2":X,"y2":Y,"why":"short"}
{"action":"wait","seconds":1,"why":"short"}
{"action":"done","answer":"the full answer, or what is now on screen"}
{"action":"cannot","reason":"what is missing"}
What you scrolled past or closed is forgotten; only your notes stay. So start every reply with "note": the facts now on screen that the goal asks about, or "" if there is nothing new:
{"note":"","action":"click","control":"Downloads","x":120,"y":340,"why":"open the folder"}
Rules:
- x and y run from 0 to 1000 across the picture, at the middle of what you mean. Take them from UI when it is listed there.
- Do exactly what was asked and no more. A request for one step is done after one step that worked.
- In a terminal, type the command with "enter":true. Read its output before you say done.
- If something you tried did nothing, or hit something else than you meant, try something different.
- Before done, check every part of the goal against the picture and your notes. Copy names and numbers exactly as shown.
- Never type a password, PIN or code, and never press anything in a password or permission prompt: use cannot.
- If the goal cannot be done in this app, use cannot and say why. Never press something else instead."""

EFFECT_S = 0.7  # for an action to show in the window
SLOW_EFFECT_S = 1.6  # a single asked-for action gets this long before it counts as without effect
HAND_PX = 24  # the mouse is this far from where we left it: a hand is on it
HAND_RESTS_S = 0.4
HAND_WAIT_S = 10.0
AX_WAIT_S = 0.8
UI_SHOWN = 70
TYPE_CHUNK = 24  # characters that go out between two looks at the stop flag
PICTURE_W = 1600
OCR_WAIT_S = 4.0

_BACKDROP = re.compile(r"background|wallpaper|bar$|dock|notif|osd|oma-use|panel$", re.I)
_TERMINAL = re.compile(r"foot|alacritty|kitty|ghostty|wezterm|konsole|xterm|tilix|ptyxis|terminal|^st(-256color)?$", re.I)
_FILE_APP = re.compile(r"nautilus|thunar|dolphin|pcmanfm|nemo|caja|\bfiles\b", re.I)
_CHAT_APP = re.compile(r"slack|discord|vesktop|signal|telegram|element|whatsapp|thunderbird|geary|evolution|teams|beeper|fractal", re.I)
_AUTH_APP = re.compile(r"polkit|policykit|pinentry|gcr-prompter|ksshaskpass|ssh-askpass|kwallet|seahorse|keyring|hyprlock|swaylock|gtklock|"
                       r"1password|bitwarden|keepass|enpass|proton-?pass|secrets", re.I)
_AUTH_LAYER = re.compile(r"polkit|policykit|auth|(?<![a-z])lock|(hypr|sway|gtk|screen)-?lock|password|keyring|pinentry|askpass", re.I)
_DRAWS_ITSELF = re.compile(r"^steam_app_|^steam_proton$|\.exe$|^(?:wine|gamescope)\b", re.I)
_WEB_APP = re.compile(r"^[a-z-]+-[^\s]+__[^\s]*-[^\s]+$", re.I)
_VAGUE_BUTTON = re.compile(r"^(ok|okay|yes|confirm|continue|accept|apply|proceed|allow|done|next|)$", re.I)
_AUTH_TITLE = re.compile(r"authentication (is )?(required|needed)|^authenticate\b|unlock (login )?keyring|enter (your )?(passphrase|pin|password)\b", re.I)
_PRIVILEGED = ("sudo", "su", "doas", "pkexec", "passwd", "run0", "login")
_MUXERS = ("tmux", "screen", "zellij")
_ALIASES = {
    "file manager": _FILE_APP, "files": _FILE_APP, "terminal": _TERMINAL, "settings": re.compile(r"settings|control-?center|pavucontrol|systemsettings", re.I),
    "calculator": re.compile(r"calc", re.I), "text editor": re.compile(r"text-?editor|gedit|kate|mousepad|omawrite", re.I),
}
_DULL_WORDS = frozenset({"org", "com", "net", "dev", "app", "gnome", "kde", "desktop", "linux", "window", "client", "github", "io", "code", "electron", "browser", "chrome", "chromium", "brave", "default"})
_NUMBERS = {w: i for i, w in enumerate("one two three four five six seven eight nine ten".split(), 1)}
_TO_WORKSPACE = re.compile(r"^(?:please\s+)?(?:switch|go|move|jump|change|take me)\s+(?:over\s+)?to\s+(?:the\s+)?(?:workspace|desktop)\s+(?:number\s+)?(\d{1,2}|" + "|".join(_NUMBERS) + r")$", re.I)
_CLOSE_WINDOW = re.compile(r"^(?:please\s+)?(?:close|quit|exit)\s+(?:this|the|that|the current)\s+(?:window|app|application)$", re.I)


class _HandOn(Exception):
    """The person is using the mouse or keyboard."""


class _LookAgain(Exception):
    """The window is not as it was in the picture any more, so nothing was done."""


# ---------- which window ----------

def _app(win: dict[str, Any]) -> str:
    return str(win.get("class") or win.get("app_id") or "")


def _app_name(win: dict[str, Any]) -> str:
    """The class, and for a web app its title, because the class only has the site."""
    return f"{_app(win)} {win.get('title')}" if _WEB_APP.match(_app(win)) else _app(win)


def _shows_pages(win: dict[str, Any]) -> bool:
    """A browser window. One that is a single web app, without tabs or an address bar (class chrome-<site>__-Default), is an app like any other."""
    return _is_browser_window(win) and not _WEB_APP.match(_app(win))


def is_auth_window(win: dict[str, Any]) -> bool:
    return bool(_AUTH_APP.search(_app(win)) or not _TERMINAL.search(_app(win)) and _AUTH_TITLE.search(str(win.get("title") or "")))


def _in_view(live_state: dict[str, Any]) -> list[dict[str, Any]]:
    """Windows on the workspaces that are shown, without those a full-screen window lies over."""
    shown = {m.get("activeWorkspace") for m in live_state.get("monitors") or [] if isinstance(m, dict)}
    wins = [w for w in live_state.get("windows") or [] if isinstance(w, dict) and _window_rect_from_state(w) and (w.get("focused") or _window_workspace(w) in shown)]
    full = {_window_workspace(w) for w in wins if w.get("fullscreen")}
    return [w for w in wins if w.get("fullscreen") or w.get("floating") or _window_workspace(w) not in full]


def _said(goal: str, win: dict[str, Any]) -> bool:
    """Whether the request names this window's app."""
    text = " ".join(re.sub(r"[^a-z0-9\s]", " ", goal.lower()).split())
    for word in re.split(r"[^a-z0-9]+", _app(win).lower()):
        if len(word) >= 4 and word not in _DULL_WORDS and re.search(rf"\b{re.escape(word)}\b", text):
            return True
    return any(rx.search(_app_name(win)) and re.search(rf"\b(?:in|on|from|inside|using|with|to|the)\s+(?:the\s+|my\s+)?{name}\b(?!\s+(?:tab|page|link|button|menu)\b)", text)
               for name, rx in _ALIASES.items())


def pick_window(
    goal: str, live_state: dict[str, Any] | None, pointer_target: dict[str, Any] | None = None, tab_match: dict[str, Any] | None = None, follow_up: bool = False,
) -> dict[str, Any] | None:
    """The native window a request is for, or None when it belongs to the browser or to nothing.

    tab_match is what the browser lane found. That lane never touches the mouse, so it keeps every request that may be
    its own: a browser window with the focus or the mouse on it, and one in view while a terminal has the focus or while
    the person has not moved on since it was driven (follow_up). A native app wins when no page is in view, when the
    request names it, or when both focus and mouse are on it.
    """
    state = live_state or {}
    wins = _in_view(state)
    ours = str(((tab_match or {}).get("window") or {}).get("address") or "")  # a web app the browser lane can reach stays there
    native = [w for w in wins if not _shows_pages(w) and str(w.get("address")) != ours and not _app(w).startswith("dev.omause")]
    focused = next((w for w in wins if w.get("focused")), None)
    at = str((pointer_target or {}).get("address") or "")
    hovered = next((w for w in wins if at and str(w.get("address")) == at), None) or _window_under_mouse({**state, "windows": wins}, set())
    front = focused or hovered
    if front is None and not native:
        return None
    named = next((w for w in sorted(native, key=lambda w: (w is not focused, w is not hovered)) if _said(goal, w)), None)
    if tab_match is not None:
        page = tab_match.get("window")
        if page is None:  # it is not known which window shows it
            return named
        page_seen = any(str(w.get("address")) == str(page.get("address")) for w in wins)
        if named is not None:
            return named
        if tab_match.get("named"):
            return None
        if page_seen and (front is None or _TERMINAL.search(_app(front))
                          or follow_up or hovered is not None and hovered is not focused):
            return None
    elif named is not None:
        return named
    return front if any(front is w for w in native) else None


def draws_itself(win: dict[str, Any]) -> bool:
    """A Steam, Wine or Proton window: it has no browser port and names no controls, so only its picture and a mouse are left."""
    return bool(_DRAWS_ITSELF.search(_app(win)))


def window_match(win: dict[str, Any], live_state: dict[str, Any] | None) -> dict[str, Any]:
    """The same facts about a window that the browser lane gives about a tab."""
    rect = _window_rect_from_state(win)
    return {"window": win, "window_rect": rect, "title": str(win.get("title") or _app(win)), "url": "", "screen_label": _screen_label_for_rect(rect, live_state)}


def desktop_command(*said: str) -> tuple[str, str] | None:
    """A request that is for the desktop itself and needs no model: ("workspace", "3") or ("close", "")."""
    for text in said:
        clean = " ".join(re.sub(r"[.,!?]", " ", text or "").split())
        m = _TO_WORKSPACE.match(clean)
        if m:
            return "workspace", str(_NUMBERS.get(m.group(1).lower(), m.group(1)))
        if _CLOSE_WINDOW.match(clean):
            return "close", ""
    return None


# ---------- terminals ----------

def _processes() -> dict[int, tuple[str, int, int, int, int]]:
    """pid: (name, parent, process group, terminal, the terminal's foreground group)"""
    out = {}
    for name in os.listdir("/proc"):
        if name.isdigit():
            try:
                with open(f"/proc/{name}/stat", encoding="utf-8", errors="replace") as fh:
                    head, _, tail = fh.read().rpartition(")")
                f = tail.split()
                out[int(name)] = (head.partition("(")[2], int(f[1]), int(f[2]), int(f[4]), int(f[5]))
            except (OSError, ValueError, IndexError):
                pass
    return out


def _echo_off(path: str) -> bool:
    """Whether a program reads a line there without showing it, as password prompts do. A shell's own line editor reads single keys instead."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOCTTY | os.O_NONBLOCK)
    except OSError:
        return False
    try:
        flags = termios.tcgetattr(fd)[3]
        return bool(flags & termios.ICANON) and not flags & termios.ECHO
    except termios.error:
        return False
    finally:
        os.close(fd)


def terminal_prompt(pid: int, processes: Callable[[], dict[int, tuple[str, int, int, int, int]]] = _processes) -> str:
    """What waits for typing in the terminals of a window's process: "password", "privilege" (sudo and the like is running), or ""."""
    if pid <= 1:
        return ""
    procs = processes()
    kids: dict[int, list[int]] = {}
    for p, row in procs.items():
        kids.setdefault(row[1], []).append(p)
    mine, todo = set(), [pid]
    while todo:
        p = todo.pop()
        if p not in mine:
            mine.add(p)
            todo += kids.get(p, [])
    ttys = {procs[p][3] for p in mine if p in procs and procs[p][3] >> 8 & 0xfff in range(136, 144)}
    front = [(p, row) for p, row in procs.items() if row[3] in ttys and row[2] == row[4]]
    paths = {f"/dev/pts/{(t & 0xff) | (t >> 12 & 0xfff00)}" for t in ttys}
    if any(row[0].startswith(_MUXERS) for _, row in front):  # what it shows runs in terminals of its server
        paths |= {f"/dev/pts/{n}" for n in _try(lambda: os.listdir("/dev/pts")) or [] if n.isdigit()}
        front = [(p, row) for p, row in procs.items() if row[3] and row[2] == row[4]]
    asking = [p for p, row in front if row[0] in _PRIVILEGED]
    if any(map(_echo_off, sorted(paths))) or any(p not in kids for p in asking):  # sudo starts the command only after the password
        return "password"
    return "privilege" if asking else ""


# ---------- the picture ----------

def _changed_spot(before: bytes, after: bytes) -> tuple[int, int, int, int] | None:
    """Where two pictures differ, 0 to 1000 across, or None. A blinking text cursor is no difference."""
    if not before or not after or before == after:
        return None
    try:
        from PIL import Image, ImageChops
        a, b = (Image.open(io.BytesIO(x)).convert("L") for x in (before, after))
    except Exception:
        return (0, 0, 1000, 1000)
    if a.size != b.size:
        return (0, 0, 1000, 1000)
    diff = ImageChops.difference(a, b).point(lambda v: 255 if v > 40 else 0)
    box = diff.getbbox()
    if box is None or diff.histogram()[255] < 12 or box[2] - box[0] <= 4 and box[3] - box[1] <= 48:
        return None
    w, h = a.size
    return (box[0] * 1000 // w, box[1] * 1000 // h, box[2] * 1000 // w, box[3] * 1000 // h)


def _has_pil() -> bool:
    try:
        import PIL.Image  # noqa: F401
        return True
    except ImportError:
        return False


def words_in(image: bytes, rect: tuple[int, int, int, int]) -> list[dict[str, Any]]:
    """The lines of text in a picture of rect and where they are on the desktop, shaped like AT-SPI2 items. Empty without tesseract or PIL.

    For windows that name no controls: models misjudge a menu by a row or two, and then do so again every turn.
    """
    if not image or not shutil.which("tesseract"):
        return []
    try:
        from PIL import Image
        im = Image.open(io.BytesIO(image)).convert("L")
        wide = im.resize((im.width * 2, im.height * 2), Image.LANCZOS) if im.width <= 2000 else im
        png = io.BytesIO()
        wide.save(png, format="PNG", compress_level=1)
        got = subprocess.run(["tesseract", "-", "-", "--psm", "11", "tsv"], input=png.getvalue(), capture_output=True, timeout=OCR_WAIT_S,
                             env={**os.environ, "OMP_THREAD_LIMIT": "2"}).stdout.decode("utf-8", "replace")
    except (ImportError, OSError, ValueError, subprocess.SubprocessError) as exc:
        _append_live_log(f"NATIVE_OCR err={str(exc)[:120]}")
        return []
    lines: dict[tuple[str, ...], list[tuple[str, int, int, int, int]]] = {}
    for row in got.splitlines()[1:]:
        c = row.split("\t")
        if len(c) > 11 and c[11].strip() and float(c[10]) > 50:
            x, y, w, h = map(int, c[6:10])
            lines.setdefault(tuple(c[1:5]), []).append((c[11].strip(), x, y, x + w, y + h))
    fx, fy, out = rect[2] / wide.width, rect[3] / wide.height, []
    for words in lines.values():
        name = " ".join(w[0] for w in words)
        if sum(map(str.isalnum, name)) < 2:
            continue
        x0, y0, x1, y1 = (f(w[i] for w in words) for f, i in ((min, 1), (min, 2), (max, 3), (max, 4)))
        box = [round(rect[0] + x0 * fx), round(rect[1] + y0 * fy), max(1, round((x1 - x0) * fx)), max(1, round((y1 - y0) * fy))]
        out.append({"role": "text", "name": name, "box": box, "cx": box[0] + box[2] // 2, "cy": box[1] + box[3] // 2})
    return out


class NativeVlmClient(LiveCuaVlmClient):
    text_only = False
    system_prompt = SYSTEM_PROMPT
    compact_system_prompt = COMPACT_NATIVE_SYSTEM_PROMPT


def _prompt(goal: str, step: int, max_steps: int, win: dict[str, Any], items: list[dict[str, Any]], rect: tuple[int, int, int, int],
            steps: list[list[str]], notes: list[str], *hints: str) -> str:
    x0, y0, w, h = rect

    def at(it: dict[str, Any]) -> str:
        return "" if not it.get("placed", True) else f"({max(0, min(1000, round((it['cx'] - x0) * 1000 / w)))},{max(0, min(1000, round((it['cy'] - y0) * 1000 / h)))})"

    lines = [f"Goal: {goal}", f"Turn {step} of {max_steps} | Today: {time.strftime('%A %-d %B %Y')}",
             f"Window: {scrub_secrets(win.get('title'))[:120]} | App: {_app(win)} | {w}x{h}"]
    lines.append("Your last steps:\n" + "\n".join(map(": ".join, steps[-STEPS_SHOWN:])) if steps else "Your last steps: none yet")
    if notes:
        lines.append("Your notes:\n" + "\n".join(f"- {n}" for n in notes))
    lines += filter(None, hints)
    if items:
        lines.append("UI: " + " | ".join(f"[{it.get('role')}]{scrub_secrets(it.get('name'))[:60]}{at(it)}{' (has the cursor)' if it.get('focused') else ''}" for it in items[:UI_SHOWN]))
    return "\n".join(lines)


# ---------- the loop ----------

def run_live_native_goal(
    goal: str,
    match: dict[str, Any] | None,
    *,
    rpc_fn: Callable[[str, dict[str, Any]], dict[str, Any]],
    target: str = "live",
    command: tuple[str, str] | None = None,
    allow_categories: list[str] | None = None,
    max_steps: int = 24,
    cancel_event: threading.Event | None = None,
    on_status: Callable[[str], None] | None = None,
    on_phase: Callable[[str], None] | None = None,
    clocks: Any = None,
    approval_fn: Callable[[dict[str, Any]], str] | None = None,
    safety_mode_fn: Callable[[], str] | None = None,
    step_count: int = 0,
    step_delay_fn: Callable[[], int] | None = None,
    on_action: Callable[[dict[str, Any]], None] | None = None,
    recent_turns_fn: Callable[[], str] | None = None,
    vlm_client: Any = None,
    recorder: Any = None,
    prompt_fn: Callable[[int], str] = terminal_prompt,
    second_fn: Callable[[dict[str, Any]], SafetyVerdict | None] | None = None,
    show_fn: Callable[[dict[str, Any]], None] | None = None,
    stop_before: str = "",
    policy: Any = None,
    confirm_irreversible: bool = False,
) -> dict[str, Any]:
    """Drive the native window in match (see window_match). The arguments mean the same as in run_live_cdp_goal.

    command is what desktop_command() found: it is carried out without a model, and needs no window.
    target "bg:<session>" drives a hidden display instead; nobody's hand is there to give way to.
    With step_count, the asked-for action goes out exactly that often: one without a visible effect ends the run rather
    than being tried again, because in a native app the effect may only be out of sight.
    """
    t_start, cfg = time.monotonic(), load_vlm_config()
    url, model, key, effort = _resolve_live_vlm_endpoint(cfg)
    if step_count > 0:
        effort = cfg.live_step_thinking
        max_steps = min(max_steps, step_count + 3)
    if not url and vlm_client is None and command is None:
        return {"ok": False, "status": "no_vlm_configured", "error": "No VLM endpoint configured"}
    vlm = vlm_client or NativeVlmClient(
        base_url=url, model=model, api_key=key, max_tokens=cfg.live_max_tokens,
        timeout_s=min(float(cfg.timeout_s or 45.0), 30.0) if effort == "none" else 60.0,
        reasoning_effort=effort, compact=cfg.live_compact_actions, stream=cfg.live_stream_actions, fallback=endpoint.live_fallback(cfg, url),
    )
    real_vlm, live = isinstance(vlm, LiveCuaVlmClient), not target.startswith("bg:")
    stop, hand = cancel_event or threading.Event(), threading.Event()
    rec = recorder if recorder is not None else get_active_recorder()
    policy = policy if policy is not None else load_safety_policy()
    win: dict[str, Any] = dict((match or {}).get("window") or {})
    rect = (match or {}).get("window_rect") or (0, 0, 1, 1)  # the part of the window that is in the picture, on the desktop
    title, app = str(win.get("title") or ""), _app(win)
    state: dict[str, Any] = {}
    known: set[str] = set()  # windows there were when our last input went out
    over: set[str] | None = None  # what lay over the windows when we began
    mouse: tuple[int, int] | None = None  # where it was when we last looked, or where we put it
    sent = 0
    image, items, lines_seen = b"", [], None
    ax_on = True
    settled_snap: dict[str, Any] | None = None  # freshly settled observation from settle() reused by the next look()
    pipelined_reuses = 0
    history: list[dict[str, Any]] = []
    steps: list[list[str]] = []
    notes: list[str] = []
    typed = ""  # since the last Return: "su" and "do" typed one after the other are still sudo
    steps_done, told_early, on_the_way = 0, False, False
    lacks, report, sent_back, unread = "", "", 0, 0
    finished = threading.Event()
    world = LiveWorld(goal)

    # ---- the person comes first ----
    def go_on() -> None:
        if stop.is_set():
            raise _Stopped()
        if hand.is_set():
            raise _HandOn()

    def rpc(method: str, **params: Any) -> dict[str, Any]:
        got = rpc_fn(method, {"target": target, **params})
        return got if isinstance(got, dict) else {}

    def cursor() -> tuple[int, int] | None:
        c = state.get("cursor")
        return (int(c["x"]), int(c["y"])) if isinstance(c, dict) and c.get("x") is not None and c.get("y") is not None else None

    def moved() -> bool:
        now = cursor()
        return now is not None and mouse is not None and max(abs(now[0] - mouse[0]), abs(now[1] - mouse[1])) >= HAND_PX

    def refresh() -> dict[str, Any] | None:
        """Read the desktop again; the focused window."""
        nonlocal state
        got = rpc("state", fresh=True)
        if not got.get("ok") or not isinstance(got.get("windows"), list):
            raise RuntimeError("The desktop did not say which windows there are")
        state = got
        return next((w for w in state["windows"] if w.get("focused")), None)

    def refuse(category: str, reason: str, **more: Any) -> None:
        if rec is not None and category in ("auth", "financial", "privilege"):
            _try(lambda: rec.pause_video_sensitive(reason=f"safety_{category}"))
        _append_live_log(f"NATIVE_SAFETY_PAUSED cat={category} reason={reason}")
        raise _End("blocked_safety", reason, category=category, reason=reason, **more)

    def no_prompt_open(front: dict[str, Any] | None) -> None:
        """Never look at, or act beside, a window or layer that asks who you are."""
        for w in filter(None, (front, win)):
            if is_auth_window(w):
                refuse("auth", f"A sign-in or password window is in front ({_app(w)}). That one is yours to answer")
        lock = next((n for n in state.get("layers") or [] if _AUTH_LAYER.search(n) and not _BACKDROP.search(n)), "")
        if lock:
            refuse("auth", f"A sign-in or lock prompt is open ({lock}). That one is yours to answer")

    def still_shown(front: dict[str, Any] | None) -> None:
        """The person may go to another workspace, also to an empty one where no window takes the focus from ours."""
        shown = {m.get("activeWorkspace") for m in state.get("monitors") or []}
        mine = next((w for w in state.get("windows") or [] if w.get("address") == win.get("address")), None)
        if live and sent and front is None and mine is not None and None not in shown and _window_workspace(mine) not in shown:
            raise _End("yielded", "You went to another workspace, so I stopped")

    def lying_over() -> list[dict[str, Any]]:
        """Floating windows of other apps on top of ours."""
        if win.get("floating") or win.get("fullscreen"):
            return []
        return [w for w in state.get("windows") or [] if w.get("floating") and w.get("pid") != win.get("pid") and _window_workspace(w) == _window_workspace(win)]

    def act_now(needs_keys: bool = False, at: tuple[int, int] | None = None) -> None:
        """Last look before an input goes out."""
        go_on()
        front = refresh()
        no_prompt_open(front)
        still_shown(front)
        if moved():
            raise _HandOn()
        if over is not None and any(n not in over and not _BACKDROP.search(n) for n in state.get("layers") or []):
            raise _End("yielded", "A menu or prompt opened over the window, so I stopped")
        if front is not None and front.get("address") != win.get("address") or front is None and needs_keys:
            raise _LookAgain("another window is in front")  # look() decides whether it is ours
        mine = next((w for w in state["windows"] if w.get("address") == win.get("address")), None)
        if mine is None or _visible(mine) != rect:
            raise _LookAgain("the window moved")
        for w in lying_over() if at is not None else []:
            r = _window_rect_from_state(w)
            if r and r[0] <= at[0] < r[0] + r[2] and r[1] <= at[1] < r[1] + r[3]:
                raise _LookAgain("another app's window lies over that spot, which you can not use")
        go_on()
        if clocks is not None:
            clocks.mark("action")

    def send(method: str, **params: Any) -> None:
        """One input. Call act_now first."""
        nonlocal sent, mouse, known
        known = {str(w.get("address")) for w in state.get("windows") or []}
        go_on()
        got = rpc(method, **params)
        if not got.get("ok"):
            go_on()
            if got.get("error") == "input.nack":
                raise _HandOn()
            raise RuntimeError(f"{method} was not carried out: {got.get('detail') or got.get('error') or 'no answer'}"[:160])
        sent += 1
        at = (params.get("x2", params.get("x")), params.get("y2", params.get("y")))
        if at[0] is not None:
            mouse = (int(at[0]), int(at[1]))

    def _visible(w: dict[str, Any]) -> tuple[int, int, int, int]:
        """The part of a window that lies on its monitor."""
        x, y, ww, wh = _window_rect_from_state(w) or (0, 0, 1, 1)
        for m in state.get("monitors") or []:
            scale = float(m.get("scale") or 1.0)
            mw, mh = round(m["width"] / scale), round(m["height"] / scale)
            if int(m.get("transform") or 0) % 2:
                mw, mh = mh, mw
            if m["x"] <= x + ww / 2 < m["x"] + mw and m["y"] <= y + wh / 2 < m["y"] + mh:
                left, top = max(x, m["x"]), max(y, m["y"])
                return left, top, max(1, min(x + ww, m["x"] + mw) - left), max(1, min(y + wh, m["y"] + mh) - top)
        return x, y, ww, wh

    def dispatch(lua: str, plain: str, sway: str) -> bool:
        go_on()
        got = rpc("dispatch", commands=[lua if live else sway])
        return bool(got.get("ok")) or live and bool(rpc("dispatch", commands=[plain]).get("ok"))

    def focus(address: str) -> None:
        dispatch(f'hl.dsp.focus({{ window = "address:{address}" }})', f"focuswindow address:{address}", f"[con_id={address}] focus")

    def let_rest() -> None:
        """Nothing was sent yet, so a moving mouse is no fight: wait until the hand rests."""
        nonlocal mouse
        until, still_since = time.monotonic() + HAND_WAIT_S, time.monotonic()
        refresh()
        mouse = cursor()
        while time.monotonic() - still_since < HAND_RESTS_S:
            if stop.wait(0.05):
                raise _Stopped()
            if time.monotonic() > until:
                raise _End("yielded", "You were using the mouse, so I did nothing. Ask again when you are ready")
            refresh()
            if cursor() != mouse:
                mouse, still_since = cursor(), time.monotonic()
        hand.clear()
        rpc("preempt.arm")

    def watch() -> None:
        """While the model thinks: a stop or a hand on the mouse hangs up on it."""
        n, hang_up = 0, getattr(vlm, "abandon", lambda: None)
        while not finished.wait(0.05):
            if stop.is_set():
                hang_up()
                return
            n += 1
            if n % 2 and show_fn is None:  # pointing at something does not touch the mouse
                for ev in (_try(lambda: rpc("events.poll")) or {}).get("events") or []:
                    if re.match(r"physical|double_esc", str(ev.get("reason") or "")):
                        _append_live_log(f"NATIVE_HAND_ON {ev.get('reason')}")
                        hand.set()
                        if sent:
                            hang_up()
                            return

    def closed() -> _End:
        """Our window is gone. That is only a success when it was asked for."""
        said = f"The window closed: {scrub_secrets(title)[:80]}"
        fits = steps_done >= step_count > 0 or (asked_for(f"{steps[-1][1] if steps else ''}; {said}", "") if sent else False)
        return _End("done", said) if fits else _End("window_gone", f"{said}, before I was finished" if sent else "That window is gone")

    # ---- look ----
    def _capture_raw() -> bytes:
        fd, path = tempfile.mkstemp(suffix=".jpg", prefix="oma-use-native.", dir=os.environ.get("XDG_RUNTIME_DIR") or None)
        os.close(fd)
        try:
            got = rpc("capture", region=list(rect), out_path=path, scale_width=max(PICTURE_W, int(cfg.vision_max_width or 0)), jpeg_quality=80)
            if not got.get("ok") or not got.get("region"):
                raise RuntimeError(f"No picture of the window: {got.get('detail') or got.get('error') or 'restart oma-used, it is an older version'}"[:160])
            with open(path, "rb") as fh:
                return fh.read()
        finally:
            os.unlink(path)

    def _mask_raw(raw: bytes) -> bytes:
        secret = [[it["box"][0] - rect[0], it["box"][1] - rect[1], it["box"][2], it["box"][3]] for it in items if "password" in str(it.get("raw_role") or it.get("role"))]
        if secret and rec is not None:
            _try(lambda: rec.pause_video_sensitive(reason="secret_field_visible"))
        over_it = [[r[0] - rect[0], r[1] - rect[1], r[2], r[3]] for w in lying_over() if (r := _window_rect_from_state(w))]
        return _mask_secret_pixels(raw, secret + (over_it if _has_pil() else []), rect[2], rect[3], quality=80)  # nothing of another app is looked at

    def shoot() -> bytes:
        return _mask_raw(_capture_raw())

    def _apply_ax(got: dict[str, Any]) -> None:
        nonlocal items, lines_seen
        x, y, w, h = rect
        items = [it for it in got.get("items") or [] if x <= it.get("cx", -1) < x + w and y <= it.get("cy", -1) < y + h and str(it.get("window_id")) in ("None", str(win.get("address")))]
        corner = [it for it in items if abs(it["box"][0] - x) <= 1 and abs(it["box"][1] - y) <= 1]
        for it in corner if len(corner) > 1 else []:  # the app does not say where its controls are
            it["placed"] = False
        lines_seen = [f"{it.get('role')} {it.get('name')}" for it in items] if items else None

    def read_ui() -> None:
        """What AT-SPI2 knows about the window. Many apps say nothing; one that takes too long is not asked again."""
        nonlocal ax_on
        got: dict[str, Any] = {}
        if ax_on:
            def ask() -> None:
                got.update(_try(lambda: rpc("ax.tree", window=title or app, limit=150)) or {})
            t = threading.Thread(target=ask, name="oma-native-ax", daemon=True)
            t.start()
            t.join(AX_WAIT_S)
            ax_on = bool(got.get("ok"))
        _apply_ax(got)

    def read_words() -> None:
        """For an app that names no controls, the words in its picture stand in for them."""
        nonlocal items, lines_seen
        if not items and draws_itself(win):
            items = words_in(image, rect)
            lines_seen = [f"text {it['name']}" for it in items] or None

    def look() -> None:
        nonlocal image, win, rect, title, app, mouse, over, known, settled_snap, pipelined_reuses
        front = refresh()
        no_prompt_open(front)
        still_shown(front)
        mine = next((w for w in state["windows"] if w.get("address") == win.get("address")), None)
        if front is not None and front.get("address") != win.get("address"):
            if show_fn is not None and mine is not None:
                pass  # only pointed at, so it need not have the focus
            elif not steps and mine is not None and sent == 0 and over is None:  # the mouse was on it, the focus was not
                focus(str(win["address"]))
                front = refresh()
            elif not sent or _shows_pages(front) or str(front.get("address")) in known and front.get("pid") != win.get("pid"):
                if mine is None and sent:
                    raise closed()
                raise _End("yielded", "Another window came to the front, so I stopped")
            else:
                mine = front  # a dialog, or what our last action opened
        elif mine is None:
            raise closed()
        assert mine is not None
        win, rect, title, app = mine, _visible(mine), str(mine.get("title") or ""), _app(mine)
        if over is None:
            over, known = set(state.get("layers") or []), {str(w.get("address")) for w in state["windows"]}
        if moved() and sent:
            raise _HandOn()
        mouse = cursor() or mouse
        cleared_note = bool(live and (_try(lambda: rpc("annotate.clear", id="oma-voice")) or {}).get("cleared"))
        over_rects = [r for w in lying_over() if (r := _window_rect_from_state(w))]
        snap = settled_snap
        settled_snap = None
        if (
            snap is not None
            and not cleared_note
            and time.monotonic() - snap["at"] < 0.5
            and snap["addr"] == win.get("address")
            and snap["rect"] == rect
            and snap["title"] == title
            and snap["over_rects"] == over_rects
            and image
        ):
            pipelined_reuses += 1
            _append_live_log(f"NATIVE_LOOK_REUSE count={pipelined_reuses} app={app}")
            return
        if cleared_note:  # our own note may lie on the window
            stop.wait(0.05)
            read_ui()
            image = shoot()
            read_words()
            return
        if ax_on:
            # Pipeline screen capture concurrently with AT-SPI2 tree fetch, then mask once both finish
            raw_box: list[bytes] = []
            cap_err: list[BaseException] = []

            def _cap() -> None:
                try:
                    raw_box.append(_capture_raw())
                except BaseException as exc:
                    cap_err.append(exc)

            t_cap = threading.Thread(target=_cap, name="oma-native-cap", daemon=True)
            t_cap.start()
            read_ui()
            t_cap.join()
            if cap_err:
                raise cap_err[0]
            image = _mask_raw(raw_box[0])
        else:
            read_ui()
            image = shoot()
        read_words()

    def settle(longest: float) -> str:
        """Wait until the window stands still after an action, or longest. What changed, or ""."""
        nonlocal image, ax_on, settled_snap
        settled_snap = None
        start, end, last, spot = image, time.monotonic() + longest, b"", None
        ax_thread: threading.Thread | None = None
        ax_got: dict[str, Any] = {}
        ax_started_for_change = False
        stop.wait(0.12)
        while True:
            go_on()
            front = refresh()
            no_prompt_open(front)
            still_shown(front)
            if front is not None and front.get("address") != win.get("address"):
                return f"now in front: {scrub_secrets(front.get('title'))[:80] or _app(front)}"
            mine = next((w for w in state["windows"] if w.get("address") == win.get("address")), None)
            if mine is None:
                return "the window closed"
            if str(mine.get("title") or "") != title:
                return f"the title became {scrub_secrets(mine.get('title'))[:80]!r}"
            now = shoot()
            spot = _changed_spot(start, now)
            if spot and last and not _changed_spot(last, now) or time.monotonic() >= end:
                break
            # As soon as a change is visible, speculatively prefetch AT-SPI2 during the 50ms stability wait
            if spot and ax_on and not ax_started_for_change:
                ax_started_for_change = True

                def _prefetch_ax() -> None:
                    ax_got.update(_try(lambda: rpc("ax.tree", window=title or app, limit=150)) or {})

                ax_thread = threading.Thread(target=_prefetch_ax, name="oma-native-ax-pipe", daemon=True)
                ax_thread.start()
            elif spot and last and _changed_spot(last, now) and ax_started_for_change:
                # Window kept animating after our first prefetch; discard it so we read fresh once settled
                ax_thread = None
                ax_got.clear()
            last = now
            stop.wait(0.05)
        image = now
        before = lines_seen
        if spot:
            if ax_thread is not None:
                ax_thread.join(AX_WAIT_S)
                if ax_got:
                    ax_on = bool(ax_got.get("ok"))
                    _apply_ax(ax_got)
                else:
                    read_ui()
            else:
                read_ui()
            read_words()
            over_rects = [r for w in lying_over() if (r := _window_rect_from_state(w))]
            settled_snap = {"addr": win.get("address"), "rect": rect, "title": title, "over_rects": over_rects, "at": time.monotonic()}
            told = _describe_change(_changed_lines(before, lines_seen, set()))
            return told or f"the picture changed between ({spot[0]},{spot[1]}) and ({spot[2]},{spot[3]})"
        over_rects = [r for w in lying_over() if (r := _window_rect_from_state(w))]
        settled_snap = {"addr": win.get("address"), "rect": rect, "title": title, "over_rects": over_rects, "at": time.monotonic()}
        return ""

    # ---- safety ----
    def mode() -> str:
        return safety_mode_fn() if safety_mode_fn is not None else "ask"

    def at_point(x: int, y: int) -> dict[str, Any] | None:
        hit = [it for it in items if it.get("placed", True) and it["box"][0] <= x < it["box"][0] + it["box"][2] and it["box"][1] <= y < it["box"][1] + it["box"][3]]
        return min(hit, key=lambda it: it["box"][2] * it["box"][3], default=None)

    def checks(a: dict[str, Any], kind: str, el: dict[str, Any] | None) -> list[tuple[dict[str, Any], dict[str, Any] | None]]:
        """What the rules are asked about: the action itself, and what it amounts to in this kind of app."""
        said = str(a.get("control") or (el or {}).get("name") or "").strip()
        # "OK" does not say what it does; what the window asks and why the model presses it do
        def in_context(name: str) -> dict[str, Any]:
            return {"name": " ".join([name, str(a.get("why") or ""), title, *(str(it.get("name")) for it in items if it.get("role") in ("label", "heading", "alert"))])}

        label = in_context(said) if _VAGUE_BUTTON.match(said) else {"name": said}
        real = str((el or {}).get("name") or "").strip()
        out: list[tuple[dict[str, Any], dict[str, Any] | None]] = []
        if a.get("x") is not None and kind != "scroll":
            out += [({"action": "click"}, el), ({"action": "click"}, label)]
            if real and _VAGUE_BUTTON.match(real) and not _VAGUE_BUTTON.match(said):  # the model took an "OK" for something else
                out.append(({"action": "click"}, in_context(real)))
            if _FILE_APP.search(_app_name(win)) and re.search(r"\b(trash|bin|remove)\b", said, re.I):
                out.append(({"action": "click"}, {"name": "delete"}))
        if kind == "type":
            field = el or next((it for it in items if it.get("focused")), None) or next((it for it in items if "password" in str(it.get("role"))), None)
            out += [({"action": "type", "text": typed + str(a.get("text") or "")}, {**(field or {}), "name": f"{label['name']} {(field or {}).get('name') or ''}".strip()})]
        returns = kind == "type" and a.get("enter") or kind == "key" and re.search(r"(^|\+)(return|enter|kp_enter)$", str(a.get("combo")), re.I)
        if returns:
            out.append(({"action": "key", "combo": "Return"}, None))
            if _CHAT_APP.search(_app_name(win)):
                out.append(({"action": "click"}, {"name": "send"}))
        if kind == "key":
            focused_on = next((it for it in items if it.get("focused")), None)
            if re.search(r"(^|\+)(return|enter|space)$", str(a.get("combo")), re.I) and focused_on:
                out.append(({"action": "click"}, focused_on))
            if len(str(a.get("combo"))) == 1:
                out.append(({"action": "type", "text": typed + str(a["combo"])}, focused_on))
            if re.search(r"(^|\+)(delete|del)$", str(a.get("combo")), re.I) and _FILE_APP.search(_app_name(win)):
                out.append(({"action": "click"}, {"name": "delete"}))
        return out

    def verdict(a: dict[str, Any], kind: str, el: dict[str, Any] | None) -> SafetyVerdict | None:
        allows = list(allow_categories or []) + ([c for c in _AUTO_CATEGORIES if policy.modes.get(c) != "deny"] if mode() == "auto" else [])
        guard = SafetyGuard(policy=policy, allow_categories=allows, confirm_irreversible=confirm_irreversible)
        for action, on in checks(a, kind, el):
            v = guard.check(action, target_element=on, window_title=title, window_app=app)
            if not v.allowed:
                return v
        return None

    def boundary(a: dict[str, Any], kind: str, el: dict[str, Any] | None) -> str | None:
        """The control of --stop-before that this action would press, by the app's name for it or the model's."""
        if not stop_before or kind in ("scroll", "wait"):
            return None
        on = next((it for it in items if it.get("focused")), None) if kind in ("type", "key") and a.get("x") is None else None
        return _matches_stop_before(stop_before, [str(a.get("control") or ""), *(str((it or {}).get("name") or "") for it in (el, on))])

    def no_password_prompt(kind: str, approved: bool) -> SafetyVerdict | None:
        if kind not in ("type", "key"):
            return None
        waits = prompt_fn(int(win.get("pid") or 0))
        if waits == "password":
            refuse("auth", "The terminal asks for a password. That one is yours to type")
        return SafetyVerdict(False, "privilege", "typing into a program that runs as root") if waits and not approved else None

    def ask_person(v: SafetyVerdict, kind: str, label: str, at: tuple[int, int] | None) -> None:
        """Pause on a stopped action. Returns only when a person allowed it."""
        nonlocal mouse
        if approval_fn is None or mode() == "read_only" or policy.modes.get(v.category) == "deny":
            refuse(v.category, v.reason)
        if rec is not None and v.category in ("auth", "financial", "privilege"):
            _try(lambda: rec.pause_video_sensitive(reason=f"safety_{v.category}"))
        rpc("preempt.disarm")  # the answer may well be a click
        _append_live_log(f"NATIVE_SAFETY_WAIT cat={v.category} app={app}")
        gate = approval_fn({"category": v.category, "domain": "", "where": title[:40] or app, "action": "click" if kind.endswith("click") else kind, "label": label,
                            "can_always": v.can_always, "why": v.reason})
        _append_live_log(f"NATIVE_SAFETY_ANSWER cat={v.category} answer={gate}")
        if gate == "cancel":
            raise _Stopped()
        if gate not in ("once", "always") or mode() == "read_only":
            refuse(v.category, v.reason, gate=gate)
        let_rest()
        if (refresh() or {}).get("address") != win.get("address"):
            focus(str(win.get("address")))
            stop.wait(0.1)
        refresh()
        mouse = cursor() or mouse
        spot = _changed_spot(image, shoot()) if at is not None else None
        if spot and at and spot[0] <= at[0] <= spot[2] and spot[1] <= at[1] <= spot[3]:
            raise _LookAgain("what is there changed while you were asked")  # the approval covers what the person was shown

    def second_look(a: dict[str, Any], kind: str, label: str, shown: dict[str, Any], at: tuple[int, int] | None) -> None:
        """Ask second_fn about an action that the rules let pass. Returns only when it may go out."""
        if second_fn is None:
            return
        on = next((str(it.get("name") or "") for it in items if it.get("focused")), "") if kind in ("type", "key") and at is None else ""
        v = second_fn({"action": kind, "label": label or scrub_secrets(on), "text": str(shown.get("text") or ""), "key": str(a.get("combo") or ""), "enter": bool(a.get("enter")),
                       "title": title, "app": app, "url": "", "terminal": bool(_TERMINAL.search(app))})
        go_on()
        if v is not None:
            ask_person(v, kind, label or title[:40], at)
        elif at is not None and (spot := _changed_spot(image, shoot())) and spot[0] <= at[0] <= spot[2] and spot[1] <= at[1] <= spot[3]:
            raise _LookAgain("what is there changed just now")

    # ---- one action ----
    def tell(fn: Callable[..., Any] | None, *args: Any) -> None:
        if fn is not None:
            _try(lambda: fn(*args))

    def in_window(x: int, y: int) -> tuple[int, int]:
        """A point of the desktop as the model gives it: 0..1000 across the window."""
        return round((x - rect[0]) * 1000 / rect[2]), round((y - rect[1]) * 1000 / rect[3])

    def did(kind: str, label: str = "", a: dict[str, Any] | None = None, **more: Any) -> None:
        at = {} if not a or a.get("x") is None else dict(zip(("x", "y"), in_window(a["x"], a["y"])))
        tell(on_action, {"kind": kind, "label": label, "title": title, "url": "", **at, **more})

    def press(combo: str) -> None:
        act_now(needs_keys=True)
        send("input.key", combo=combo)

    def carry_out(a: dict[str, Any], kind: str, label: str) -> str:
        """Do it. What was done, in words."""
        nonlocal typed
        x, y = a.get("x"), a.get("y")
        streamed_clicked = bool(a.get("_streamed_clicked"))
        streamed_chars = int(a.get("_streamed_chars") or 0)
        if (kind in ("click", "double_click", "right_click") or kind == "type" and x is not None) and not streamed_clicked:
            act_now(at=(x, y))
            if clocks is not None:
                clocks.mark("pointer")
            send("input.click", x=x, y=y, global_coords=True, button="right" if kind == "right_click" else "left", double=kind == "double_click")
            did("click" if kind == "type" else kind, label, a)
            typed = ""
            if kind != "type":
                meant = scrub_secrets(a.get("control"))[:60]
                missed = ""
                if meant and meant.casefold() != label.casefold():  # the point is on another control: say which point, so it is not tried again
                    nx, ny = in_window(x, y)
                    missed = f" at ({nx},{ny}) (not {meant!r})"
                return f"{ {'double_click': 'double-clicked', 'right_click': 'right-clicked'}.get(kind, 'clicked') } {label or 'there'}{missed}"
            stop.wait(0.12)
        if a.get("_streamed_partial"):  # all there is of it was sent while the model was still answering
            did("type", label)
            return partly_typed(scrub_secrets(a.get("text")))
        if kind == "type":
            text = str(a.get("text") or "")
            if a.get("clear") is True and not _TERMINAL.search(app) and not streamed_clicked and not streamed_chars:
                press("ctrl+a")
                if not text:
                    press("backspace")
            rem_text = text[streamed_chars:] if streamed_chars else text
            for line in re.findall(r"[^\n]*\n|[^\n]+", rem_text):
                no_password_prompt("type", True)
                for i in range(0, len(line), TYPE_CHUNK):
                    act_now(needs_keys=True)
                    send("input.type", text=line[i:i + TYPE_CHUNK])
                typed = "" if line.endswith("\n") else typed + line
            if a.get("enter"):
                press("Return")
                typed = ""
            did("type", label)
            return f"typed {scrub_secrets(text)[:60]!r}" + (" and pressed Return" if a.get("enter") else "")
        if kind == "key":
            combo = str(a["combo"])
            press(combo)
            typed = typed + combo if len(combo) == 1 else typed if combo.lower() == "space" else ""
            did("key", key=combo)
            return f"pressed {combo}"
        if kind == "scroll":
            act_now(at=(x, y))
            send("input.move", x=x, y=y, global_coords=True)
            act_now(at=(x, y))
            n = int(a["amount"])
            send("input.scroll", x=x, y=y, global_coords=True, notches=-n if a["direction"] == "up" else n)
            did("scroll", direction=a["direction"])
            return f"scrolled {a['direction']} {n}"
        act_now(at=(a["x1"], a["y1"]))
        send("input.drag", x1=a["x1"], y1=a["y1"], x2=a["x2"], y2=a["y2"], global_coords=True, steps=16)
        did("drag")
        return "dragged"

    def understood(a: dict[str, Any]) -> tuple[dict[str, Any], str, str]:
        """The action with desktop coordinates, its kind, and why it can not be done, if so."""
        a = {**a, "action": str(a.get("action") or "").strip().lower()}
        kind = {"click_type": "type", "doubleclick": "double_click", "press": "key", "refuse": "cannot"}.get(a["action"], a["action"])
        a["action"] = kind
        if "submit" in a and "enter" not in a:
            a["enter"] = a["submit"]
        for xk, yk in (("x", "y"), ("x1", "y1"), ("x2", "y2")):
            if a.get(xk) is not None and a.get(yk) is not None:
                a[xk], a[yk] = rect[0] + min(int(a[xk]), rect[2] - 1), rect[1] + min(int(a[yk]), rect[3] - 1)
        if kind == "scroll":
            a["direction"] = "up" if str(a.get("direction") or a.get("dir") or "down").lower() == "up" else "down"
            try:
                a["amount"] = max(1, min(15, abs(int(float(a.get("amount") or a.get("notches") or 5)))))
            except (TypeError, ValueError):
                a["amount"] = 5
            if a.get("x") is None:
                a["x"], a["y"] = rect[0] + rect[2] // 2, rect[1] + rect[3] // 2
        if kind in ("click", "double_click", "right_click") and (a.get("_bad_xy") or a.get("x") is None) or kind == "type" and a.get("_bad_xy"):
            return a, kind, "x and y must be plain numbers, so nothing was clicked"
        if kind == "drag" and (a.get("_bad_xy") or a.get("x1") is None or a.get("x2") is None):
            return a, kind, "x1, y1, x2 and y2 must be plain numbers, so nothing was dragged"
        if kind == "key":
            combo = str(a.get("name") or a.get("combo") or "").strip()
            a.pop("name", None)
            a["combo"] = combo
            parts = [p.strip().lower() for p in combo.split("+") if p.strip()]
            if not parts:
                return a, kind, "say which key"
            if any(p in ("super", "win", "meta", "logo", "cmd", "mod4") for p in parts) or {"ctrl", "alt"} <= set(parts) or "alt" in parts and "tab" in parts:
                return a, kind, "that combination is for the desktop, not for this app, so it was not pressed"
        if kind == "type" and not str(a.get("text") or "") and not a.get("enter") and not a.get("clear") and not a.get("_streamed_clicked"):
            return a, kind, "there was no text to type"
        if kind not in ("click", "double_click", "right_click", "type", "key", "scroll", "drag", "wait", "done", "cannot"):
            return a, kind, f"there is no action {kind[:20]!r}"
        return a, kind, ""

    def asked_for(outcome: str, why: str) -> bool:
        try:
            return vlm.carried_out(goal, outcome + (f" (its reason: {why})" if why else ""), step_count) if real_vlm else True
        except Exception as exc:
            go_on()
            _append_live_log(f"ASKED_FOR_CHECK err={exc}")
            return True

    def run_command() -> None:
        kind, arg = command or ("", "")
        front = refresh()
        no_prompt_open(front)
        if mode() == "read_only":
            refuse("read_only", "Read-only mode: did not change the desktop")
        if kind == "workspace":
            ok = dispatch(f'hl.dsp.focus({{ workspace = "{arg}" }})', f"workspace {arg}", f"workspace number {arg}")
            raise _End("done", f"Workspace {arg}") if ok else _End("error", f"Could not go to workspace {arg}")
        address = str(win.get("address") or "")
        if not address:
            raise _End("cannot", "No window is in front to close")
        ok = dispatch(f'hl.dsp.window.close({{ window = "address:{address}" }})', f"closewindow address:{address}", f"[con_id={address}] kill")
        end = time.monotonic() + 1.5
        while ok and time.monotonic() < end and not stop.wait(0.05):
            refresh()
            if all(str(w.get("address")) != address for w in state["windows"]):
                raise _End("done", f"Closed {title[:80] or app}")
        go_on()
        raise _End("no_change", f"Asked {app} to close, but it is still open. It may want an answer first") if ok else _End("error", "Could not close it")

    end, run_id, locked = _End("error"), 0, False
    try:
        while not locked:
            go_on()
            locked = _RUN_LOCK.acquire(timeout=0.05)
        go_on()
        rpc("events.poll")  # what happened before is over
        if show_fn is None:
            rpc("preempt.arm")
        if command is not None:
            run_command()
        threading.Thread(target=watch, name="oma-native-watch", daemon=True).start()
        with _no_focus_steal(live and bool(os.environ.get("HYPRLAND_INSTANCE_SIGNATURE"))):
            _append_live_log(f"NATIVE_START model={model} thinking={effort} app={app} title={scrub_secrets(title)[:60]!r} goal={goal!r}")
            if rec is not None:
                run_id = _try(lambda: rec.begin_run(goal=goal, url=f"app:{app}", title=title, model=model)) or 0
                if hasattr(rec, "follow_window"):
                    _try(lambda: rec.follow_window(win))
            recent = recent_turns_fn() if recent_turns_fn is not None else ""

            for step in range(1, max(1, int(max_steps)) + 1):
                go_on()
                look()

                # ---- ask ----
                hints = [recent]
                if show_fn is not None:
                    hints.append(SHOW_HINT.format(also=""))
                elif step_count > 0:
                    hints.append("Do exactly ONE action for this goal now" + (f" (time {steps_done + 1} of {step_count})" if step_count > 1 else "")
                                 + ", without a note. If what it needs is not in this window, output cannot instead.")
                if on_the_way:
                    hints.append("Your last action was not yet what was asked for. Do that now, or output cannot if it does not exist here.")
                if told_early:
                    hints.append(f"Not done yet: {steps_done} of {step_count} actions have been carried out for this request. Output the next action, or cannot.")
                if lacks:
                    hints.append(f"NOT DONE YET: you said done, but this is still missing or wrong: {lacks}. Get it with an action now, or output done with everything asked for in answer.")
                if step == max_steps > 1 and step_count <= 0:
                    hints.append("This is your LAST turn: output done with everything you found, and say plainly what is not finished.")
                hints.append(world.hint(f"app:{app}", title, " ".join(str(it.get("name") or "") for it in items), history[-1]["result"]["changed"] if history else None))
                hints.append(f"PrevResult: {steps[-1][1]}" if steps else "")
                tell(getattr(vlm, "see", None), items, rect)
                prompt = _prompt(goal, step, max_steps, win, items, rect, steps, notes, *hints)
                tell(on_phase, "thinking")
                before = sent  # typing may begin while the model is still answering
                try:
                    stream_kw: dict[str, Any] = {}
                    if real_vlm and vlm.compact and vlm.stream and show_fn is None and second_fn is None and mode() != "read_only" and not _CHAT_APP.search(_app_name(win)):
                        _st_el: dict[str, Any] | None = None
                        _st_buf = ""

                        def _stream_type_start(prefix: dict[str, Any]) -> bool:
                            nonlocal _st_el, typed
                            if stop.is_set() or hand.is_set():
                                return False
                            try:
                                if no_password_prompt("type", False) is not None:
                                    return False
                            except _End:
                                return False
                            pa = dict(prefix)
                            if pa.get("x") is not None and pa.get("y") is not None:
                                pa["x"] = rect[0] + min(int(pa["x"]), rect[2] - 1)
                                pa["y"] = rect[1] + min(int(pa["y"]), rect[3] - 1)
                            _st_el = at_point(pa["x"], pa["y"]) if pa.get("x") is not None else None
                            if _st_el and "password" in str(_st_el.get("raw_role") or _st_el.get("role") or ""):
                                return False
                            if verdict(pa, "type", _st_el) is not None or boundary(pa, "type", _st_el):
                                return False
                            try:
                                if pa.get("x") is not None and pa.get("y") is not None:
                                    act_now(at=(pa["x"], pa["y"]))
                                    if clocks is not None:
                                        clocks.mark("pointer")
                                    send("input.click", x=pa["x"], y=pa["y"], global_coords=True, button="left", double=False)
                                    typed = ""
                                    stop.wait(0.10)
                                if pa.get("clear") is True and not _TERMINAL.search(app):
                                    press("ctrl+a")
                            except (_Stopped, _HandOn, _LookAgain, _End, RuntimeError):
                                return False
                            return True

                        def _stream_text_chunk(chunk: str) -> bool:
                            nonlocal _st_buf, typed
                            if not chunk or stop.is_set() or hand.is_set():
                                return False
                            if _TERMINAL.search(app) and ("\n" in chunk or "\r" in chunk):
                                return False  # newline in a terminal executes: wait for full-action safety check
                            try:
                                if no_password_prompt("type", False) is not None:
                                    return False
                            except _End:
                                return False
                            _st_buf += chunk
                            if verdict({"action": "type", "text": _st_buf}, "type", _st_el) is not None:
                                return False
                            try:
                                for line in re.findall(r"[^\n]*\n|[^\n]+", chunk):
                                    for i in range(0, len(line), TYPE_CHUNK):
                                        act_now(needs_keys=True)
                                        send("input.type", text=line[i:i + TYPE_CHUNK])
                                    typed = "" if line.endswith("\n") else typed + line
                            except (_Stopped, _HandOn, _LookAgain, _End, RuntimeError):
                                return False
                            return True

                        stream_kw = {"on_type_start": _stream_type_start, "on_text_chunk": _stream_text_chunk}
                    raw = vlm.next_action(prompt_text=prompt, image_bytes=image, scr_w=rect[2], scr_h=rect[3], **stream_kw)
                except Exception as exc:
                    go_on()
                    unread += 1
                    if not isinstance(exc, NoAction) or step_count > 0 or unread > 1:
                        raise
                    _append_live_log(f"NO_ACTION {exc}")
                    steps.append([f"{step}. (nothing)", "your reply was no action: keep the note short and end with one action"])
                    continue
                unread = 0
                if clocks is not None:
                    clocks.mark("answer")
                a, kind, wrong = understood(raw)
                why = str(a.get("why") or "")[:90]
                el = at_point(a["x"], a["y"]) if a.get("x") is not None else None
                # what the app says is there, not what the model takes it for
                label = (scrub_secrets((el or {}).get("name")) or scrub_secrets(a.get("control")))[:60]
                secret = kind == "type" and "password" in str((el or next((it for it in items if it.get("focused")), None) or {}).get("role") or "")
                shown = {**a, "text": "[hidden]", "_raw_vlm": "[hidden]", "note": ""} if secret else a
                _take_note(notes, shown.get("note"))
                said_text = str(shown.get("text") or "")
                _append_live_log(f"NATIVE_STEP {step}/{max_steps} action={kind} x={a.get('x')} y={a.get('y')} key={a.get('combo')} text={scrub_secrets(said_text)[:32]!r} control={label!r} "
                                 f"why={why!r} vlm_ms={a.get('_vlm_ms')} app={app}")
                log_event("live_native.step", step=step, action=kind, x=a.get("x"), y=a.get("y"), text=scrub_secrets(said_text)[:40] or None, why=why or None,
                          vlm_ms=a.get("_vlm_ms"), model=a.get("_model") or model, app=app)

                def record(outcome: str) -> None:
                    if rec is not None and run_id:
                        _try(lambda: rec.record_step(run_id=run_id, step=step, url=f"app:{app}", vw=rect[2], vh=rect[3], prompt_text=prompt, raw_vlm=str(shown.get("_raw_vlm") or ""),
                                                     action=shown, img_bytes=image, outcome=outcome))

                # ---- end? ----
                if kind == "cannot":
                    said = str(a.get("reason") or a.get("why") or a.get("answer") or "it is not in this window").strip()
                    record(f"cannot: {said}")
                    raise _End("cannot", f"Can't do that here: {said}")
                if show_fn is not None:
                    record("shown, nothing pressed")
                    if wrong or a.get("x") is None or kind in ("scroll", "drag"):
                        raise _End("cannot", "I can't see that here")
                    spot = {"label": label, "box": list(el["box"]) if el else [a["x"] - 20, a["y"] - 20, 40, 40], "screen": True}
                    tell(show_fn, spot)
                    raise _End("shown", f"Here: {label or 'this spot'}", ok=True, spot=spot)
                if kind == "done":
                    said = str(a.get("answer") or a.get("summary") or f"Done in {title or app}")[:ANSWER_MAX]
                    missing = ""
                    if step_count > 0 and not told_early:
                        told_early, missing = True, f"{steps_done} of {step_count} done"
                    elif step_count <= 0 and real_vlm:
                        try:
                            _, missing = vlm.still_missing(goal, said, "\n".join(map(": ".join, steps[-10:])), f"{title} | {app} (a native app, not a web page)",
                                                           " / ".join(lines_seen or [])[:6000], image, "\n".join(f"- {n}" for n in notes))
                        except Exception as exc:
                            go_on()
                            _append_live_log(f"ANSWER_CHECK err={exc}")
                    go_on()
                    if not missing:
                        record(f"done: {said[:80]}")
                        raise _End("done", said)
                    record(f"not done yet: {missing}")
                    if step_count <= 0:
                        lacks, report, sent_back = missing, said, sent_back + 1
                        if sent_back > NOT_DONE_MAX:
                            break
                    history.append({"step": step, "action": shown, "result": {"ok": False, "changed": False}})
                    steps.append([f"{step}. done", f"not accepted, still missing: {missing}"])
                    continue

                # ---- allowed? then act ----
                if not wrong and (hit := boundary(a, kind, el)):
                    record(f"stopped at boundary: {hit}")
                    raise _End("stopped_at_boundary", f"Stopped before {hit!r} (matched --stop-before={stop_before!r})", ok=True, stopped_before=stop_before, target_label=hit)
                acted_at, changed, out, outcome = time.monotonic(), "", 0, ""
                if on_status is not None:
                    tell(on_status, f"{title[:32]} — {why or kind}")
                tell(on_phase, "acting")
                if wrong:
                    outcome = f"NO_CHANGE ({wrong})"
                elif kind == "wait":
                    stop.wait(max(0.3, min(15.0, float(a.get("seconds") or 1.0))))
                    outcome = "waited"
                else:
                    if mode() == "read_only" and kind != "scroll":
                        refuse("read_only", f"Read-only mode: did not {kind.replace('_', ' ')}")
                    try:
                        go_on()
                        v = no_password_prompt(kind, False) or verdict(a, kind, el)
                        at = None if a.get("x") is None else ((a["x"] - rect[0]) * 1000 // rect[2], (a["y"] - rect[1]) * 1000 // rect[3])
                        if v is not None:
                            ask_person(v, kind, label or (title[:40] if kind in ("type", "key") else ""), at)
                            no_password_prompt(kind, True)
                        else:
                            second_look(a, kind, label, shown, at)
                        world.acted("click" if kind.endswith("click") else "", label)
                        outcome = carry_out(a, kind, label)
                        changed = settle(SLOW_EFFECT_S if step_count > 0 else EFFECT_S)
                    except _LookAgain as exc:
                        outcome = f"NO_CHANGE ({exc}, so {'only part of it was done' if sent > before else 'nothing was done'}; look again)"
                    except _HandOn:
                        if sent:
                            raise
                        let_rest()
                        outcome = "NO_CHANGE (the person was using the mouse, so nothing was done; look again)"
                    out = sent - before
                    if out and "NO_CHANGE" not in outcome:
                        outcome += f" changed: {changed}" if changed else " -> NO_CHANGE that can be seen"
                record(outcome)
                history.append({"step": step, "action": shown, "result": {"ok": True, "changed": bool(changed)}})
                steps.append([f"{step}. {kind}{f' {label!r}' if label else ''}{f' ({why})' if why else ''}", outcome])
                if a.get("_streamed_partial"):  # not yet one of the asked-for number
                    on_the_way = step_count > 0
                elif step_count > 0 and out:
                    plain = outcome.split(" changed: ")[0].split(" -> ")[0]
                    its_own = asked_for(plain, why)
                    if its_own and not changed:
                        raise _End("no_change", f"I {plain}, but nothing changed that I can see")
                    if its_own:
                        steps_done, on_the_way = steps_done + 1, False
                        if steps_done >= step_count:
                            raise _End("done", plain, ended_by="step_count")
                    else:
                        on_the_way = True
                while step < max_steps and step_delay_fn is not None and not stop.is_set():
                    left = acted_at + max(0, min(2500, int(step_delay_fn()))) / 1000.0 - time.monotonic()
                    if left <= 0:
                        break
                    stop.wait(min(left, 0.05))

            if lacks:
                raise _End("incomplete", f"Not all of it. Missing: {lacks}", summary=report)
            raise _End("max_steps", f"Not finished after {max_steps} steps")
    except _End as exc:
        end = exc
    except _Stopped:
        end = _End("preempted")
    except _HandOn:
        end = _End("yielded", "You took over the mouse or keyboard, so I stopped. Ask again to go on")
    except NoAction as exc:
        _append_live_log(f"NO_ACTION {exc}")
        end = _End("error", "The model did not say what to do next")
    except Exception as exc:
        end = _End("error", str(exc)[:160])
        raise
    finally:
        finished.set()
        world.finish(end.status)
        if rec is not None and run_id:
            _try(lambda: rec.end_run(run_id=run_id, status=end.status, steps=len(history), total_ms=(time.monotonic() - t_start) * 1000.0, summary=end.text[:ANSWER_MAX], url=f"app:{app}"))
        if vlm_client is None:
            vlm.close()
        if locked:
            _try(lambda: rpc("preempt.disarm"))
            _RUN_LOCK.release()
    ok = end.more.pop("ok", end.status == "done")
    ms = round((time.monotonic() - t_start) * 1000.0, 1)
    _append_live_log(f"NATIVE_{end.status.upper()} steps={len(history)} inputs={sent} total_ms={ms} {end.text[:200]!r}")
    return {"ok": ok, "status": end.status, "lane": "live_native", "model": model, "url": "", "app": app, "steps": history, "inputs": sent, "total_ms": ms,
            **({"summary" if ok else "error": end.text[:ANSWER_MAX if ok else 200]} if end.text else {}), **end.more}


_WS_NATIVE_CLICK_RE = re.compile(r"^\s*(?:click|press|tap|toggle)\s+[\"']?([^\"']+?)[\"']?\s*$", re.I)
_WS_NATIVE_TYPE_RE = re.compile(r"^\s*type\s+[\"']([^\"']+)[\"']\s+(?:into|in)\s+[\"']?([^\"']+?)[\"']?\s*$", re.I)


def run_workspace_native_goal(
    goal: str,
    *,
    live_state: dict[str, Any],
    workspaces: set[int] | list[int] | tuple[int, ...],
    rpc_fn: Callable[[str, dict[str, Any]], dict[str, Any]] | None = None,
    agent_id: str = "oma-use-live",
    stop_before: str = "",
    allow_categories: list[str] | tuple[str, ...] = (),
    policy: Any = None,
    confirm_irreversible: bool = False,
    window_yield_fn: Callable[[], bool] | None = None,
    atspi_act_fn: Callable[..., dict[str, Any]] | None = None,
) -> dict[str, Any] | None:
    """Zero-seat unfocused native app execution via AT-SPI2 + workspace-filtered Skydive cursor.

    Never touches physical seat0 virtual pointer/keyboard and never drives auth/keyring windows.
    Returns None when no eligible non-browser native window exists on the leased workspace(s).
    """
    from oma_use_cdp_live import _glide_overlay_cursor, _matches_stop_before

    t0 = time.monotonic()
    ws_set = {int(w) for w in workspaces}
    wins = [
        w for w in (live_state.get("windows") or [])
        if isinstance(w, dict)
        and _window_workspace(w) in ws_set
        and not _shows_pages(w)
        and not is_auth_window(w)
    ]
    if not wins:
        return None

    # Pick best matching native window (prefer explicit app mention in goal, else first non-terminal, else first)
    win = next((w for w in wins if _said(goal, w)), None)
    if win is None:
        win = next((w for w in wins if not _TERMINAL.search(_app(w))), wins[0])
    win_addr = str(win.get("address") or "")
    target_ws = _window_workspace(win)
    win_title = str(win.get("title") or "")
    app_cls = _app(win)

    if window_yield_fn is not None and window_yield_fn():
        return {
            "ok": False,
            "status": "yielded_to_user",
            "lane": "workspace_atspi",
            "workspace": target_ws,
            "windows_touched": [win_addr] if win_addr else [],
            "error": "Yielded control: user interacted with the active target window",
            "total_ms": round((time.monotonic() - t0) * 1000.0, 1),
        }

    if draws_itself(win):
        return {
            "ok": False,
            "status": "needs_hidden_display",
            "lane": "workspace_atspi",
            "workspace": target_ws,
            "app": app_cls,
            "windows_touched": [],
            "reason": f"{app_cls} is a Steam or Windows app: it can only be used by its picture and a mouse, and on workspace {target_ws} that would be the person's. "
                      "Start it on the hidden display, where there is a mouse of your own: oma-use bg run -- <command>, then: oma-use run --bg \"<goal>\". "
                      "Do not close or restart the person's copy for that: it may hold unsaved work.",
            "total_ms": round((time.monotonic() - t0) * 1000.0, 1),
        }

    m_type = _WS_NATIVE_TYPE_RE.match(goal or "")
    m_click = _WS_NATIVE_CLICK_RE.match(goal or "")
    if m_type:
        act_kind, typed_text, ctrl_name = "type", m_type.group(1), m_type.group(2).strip()
    elif m_click:
        act_kind, typed_text, ctrl_name = "click", "", m_click.group(1).strip()
    else:
        return {
            "ok": False,
            "status": "no_zero_seat_plan",
            "lane": "workspace_atspi",
            "workspace": target_ws,
            "app": app_cls,
            "windows_touched": [win_addr] if win_addr else [],
            "reason": "Zero-seat native AT-SPI2 lane supports explicit 'click <control>' or 'type \"<text>\" into <control>' goals. "
                      f"For any other goal, an Electron app must be started with a debugging port: oma-use launch --workspace {target_ws} --cdp <app>. "
                      "Only if the person agreed to it: --allow-seat-borrow goes to that workspace for a moment and uses their mouse and keyboard",
            "total_ms": round((time.monotonic() - t0) * 1000.0, 1),
        }

    if stop_before:
        hit = _matches_stop_before(stop_before, [ctrl_name])
        if hit:
            return {
                "ok": True,
                "status": "stopped_at_boundary",
                "lane": "workspace_atspi",
                "workspace": target_ws,
                "app": app_cls,
                "stopped_before": stop_before,
                "target_label": hit,
                "windows_touched": [win_addr] if win_addr else [],
                "summary": f"Stopped before {hit!r} (matched --stop-before={stop_before!r})",
                "total_ms": round((time.monotonic() - t0) * 1000.0, 1),
            }

    eff_policy = policy if policy is not None else load_safety_policy()
    guard = SafetyGuard(policy=eff_policy, allow_categories=set(allow_categories), confirm_irreversible=confirm_irreversible)
    verdict = guard.check(
        {"action": act_kind, "name": ctrl_name, "text": typed_text},
        target_element={"name": ctrl_name, "role": "button" if act_kind == "click" else "text"},
        window_title=win_title,
        window_app=app_cls,
    )
    if not verdict.allowed:
        return {
            "ok": False,
            "status": "blocked_safety",
            "lane": "workspace_atspi",
            "category": verdict.category,
            "reason": verdict.reason,
            "workspace": target_ws,
            "app": app_cls,
            "windows_touched": [win_addr] if win_addr else [],
            "total_ms": round((time.monotonic() - t0) * 1000.0, 1),
        }

    if atspi_act_fn is None:
        import importlib.util as _iu
        _spec = _iu.spec_from_file_location("oma_use_a11y_ws", os.path.join(_HERE, "oma-use-a11y.py"))
        assert _spec and _spec.loader
        _mod = _iu.module_from_spec(_spec)
        _spec.loader.exec_module(_mod)
        atspi_act_fn = _mod.do_atspi_action

    try:
        res = atspi_act_fn(
            win_title or app_cls,
            ctrl_name,
            action_kind=act_kind,
            text=typed_text,
            windows=live_state.get("windows"),
        )
        if res.get("ok") and rpc_fn is not None and res.get("cx") is not None and res.get("cy") is not None:
            _glide_overlay_cursor(
                rpc_fn,
                agent_id,
                None,
                (float(res["cx"]), float(res["cy"])),
                action="click" if act_kind == "click" else "type",
                label=agent_id,
                workspace=target_ws,
            )
        if not res.get("ok"):
            return {
                "ok": False,
                "status": "failed",
                "lane": "workspace_atspi",
                "workspace": target_ws,
                "app": app_cls,
                "error": res.get("error") or "AT-SPI2 action failed",
                "windows_touched": [win_addr] if win_addr else [],
                "total_ms": round((time.monotonic() - t0) * 1000.0, 1),
            }
        return {
            "ok": True,
            "status": "done",
            "lane": "workspace_atspi",
            "workspace": target_ws,
            "app": app_cls,
            "steps": [{"step": 1, "action": {"action": act_kind, "control": res.get("name") or ctrl_name}, "result": {"ok": True}}],
            "lane_breakdown": {"atspi": 1, "cdp_fast": 0, "vision": 0},
            "windows_touched": [win_addr] if win_addr else [],
            "summary": f"AT-SPI2 {act_kind} on {res.get('name') or ctrl_name!r} in {app_cls} (ws {target_ws})",
            "total_ms": round((time.monotonic() - t0) * 1000.0, 1),
        }
    finally:
        if rpc_fn is not None:
            _try(lambda: rpc_fn("cursor.hide", {"agent_id": agent_id}))


# ---------- borrowing the person's mouse and keyboard ----------

BORROW_MAX_S = 45.0  # the person's screen is somewhere else for no longer than this
BORROW_QUEUE_S = 60.0  # two agents never borrow at the same time
_BORROW_REST_S = 1.9  # oma-used notices keys only 1.2 s after preempt.arm
_ARRIVE_S = 0.6  # the slide to the other workspace; a picture taken during it is of both


def _seat_lock(stop: threading.Event) -> Any:
    """An open, locked file, or None when another borrow did not end in time. Closing it, or dying, frees the seat."""
    fh = open(os.path.join(os.environ.get("XDG_RUNTIME_DIR") or tempfile.gettempdir(), "oma-use-seat-borrow.lock"), "a")
    until = time.monotonic() + BORROW_QUEUE_S
    while True:
        try:
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return fh
        except OSError:
            if time.monotonic() > until or stop.wait(0.1):
                fh.close()
                return None


def run_seat_borrow_goal(
    goal: str,
    *,
    live_state: dict[str, Any],
    workspaces: set[int] | list[int] | tuple[int, ...],
    rpc_fn: Callable[[str, dict[str, Any]], dict[str, Any]],
    cancel_event: threading.Event | None = None,
    max_steps: int = 24,
    **kw: Any,
) -> dict[str, Any] | None:
    """Use an app on a leased workspace with the person's own mouse and keyboard, because they said that is all right.

    The screen goes to that workspace and back: it waits for a pause in what the person does, stays BORROW_MAX_S at most,
    and returns to the workspace, window and mouse position from before however the run ends. If the person
    goes to another workspace meanwhile, they stay there. None when no window is there to use. Steam and Windows apps are left
    out: those belong on the hidden display.
    """
    t0, stop = time.monotonic(), threading.Event()
    ws_set = {int(w) for w in workspaces}

    def rpc(method: str, **params: Any) -> dict[str, Any]:
        got = rpc_fn(method, {"target": "live", **params})
        return got if isinstance(got, dict) else {}

    def read() -> dict[str, Any]:
        st = rpc("state", fresh=True)
        if not st.get("ok") or not isinstance(st.get("windows"), list):
            raise RuntimeError("The desktop did not say which windows there are")
        return st

    def candidates(st: dict[str, Any]) -> list[dict[str, Any]]:
        return [w for w in st.get("windows") or [] if isinstance(w, dict) and _window_workspace(w) in ws_set and not is_auth_window(w) and not draws_itself(w)]

    def choose(wins: list[dict[str, Any]]) -> dict[str, Any] | None:
        return next((w for w in wins if _said(goal, w)), None) or next((w for w in wins if not _TERMINAL.search(_app(w))), wins[0] if wins else None)

    def shown_on(st: dict[str, Any], name: str) -> Any:
        return next((m.get("activeWorkspace") for m in st.get("monitors") or [] if m.get("name") == name), None)

    def where(st: dict[str, Any]) -> tuple[int, int] | None:
        c = st.get("cursor")
        return (int(c["x"]), int(c["y"])) if isinstance(c, dict) and c.get("x") is not None and c.get("y") is not None else None

    def dispatch(lua: str, plain: str) -> None:
        if not rpc("dispatch", commands=[lua]).get("ok"):
            rpc("dispatch", commands=[plain])

    def focus_window(address: str) -> None:
        dispatch(f'hl.dsp.focus({{ window = "address:{address}" }})', f"focuswindow address:{address}")

    def focus_workspace(ws: Any) -> None:
        dispatch(f'hl.dsp.focus({{ workspace = "{ws}" }})', f"workspace {ws}")

    def out(status: str, said: str, **more: Any) -> dict[str, Any]:
        return {"ok": False, "status": status, "lane": "live_seat", "error": said, "reason": said, "windows_touched": [], "steps": [],
                "total_ms": round((time.monotonic() - t0) * 1000.0, 1), **more}

    def stopped() -> bool:
        return stop.is_set() or cancel_event is not None and cancel_event.is_set()

    if choose(candidates(live_state)) is None:
        return None

    handlers: dict[int, Any] = {}
    lock, over_time = None, threading.Event()
    try:
        for sig in (signal.SIGTERM, signal.SIGHUP):  # an agent's `timeout`, or ssh going away, must not leave the person on the other workspace
            try:
                handlers[sig] = signal.signal(sig, lambda *_: stop.set())
            except ValueError:
                pass  # not the main thread
        lock = _seat_lock(stop)
        if lock is None:
            return out("preempted", "Stopped") if stopped() else out("seat_busy", "Another agent is using the person's mouse and keyboard. Nothing was done")

        # ---- a pause in what the person does ----
        before, until = read(), time.monotonic() + HAND_WAIT_S
        rpc("events.poll")
        rpc("preempt.arm")
        still_since = time.monotonic()
        while time.monotonic() - still_since < _BORROW_REST_S:
            if stop.wait(0.1) or stopped():
                return out("preempted", "Stopped")
            if time.monotonic() > until:
                return out("yielded_to_user", "The person was using the mouse or keyboard, so nothing was done. Ask again in a while")
            now = read()
            busy = any(re.match(r"physical|double_esc", str(ev.get("reason") or "")) for ev in rpc("events.poll").get("events") or [])
            if busy or where(now) != where(before):
                still_since = time.monotonic()
                if busy:
                    rpc("preempt.arm")
            before = now

        win = choose(candidates(before))
        if win is None:
            return out("window_gone", "That window is gone")
        front = next((w for w in before["windows"] if w.get("focused")), None)
        if front is not None and is_auth_window(front) or any(_AUTH_LAYER.search(n) and not _BACKDROP.search(n) for n in before.get("layers") or []):
            return out("blocked_safety", "A sign-in, password or lock prompt is open. That one is for the person", category="auth")
        ws, address, came_from = _window_workspace(win), str(win.get("address") or ""), where(before)
        monitors = [m for m in before.get("monitors") or [] if isinstance(m, dict)]
        own_monitor = next((str(m.get("name")) for m in monitors if m.get("activeWorkspace") == ws), "")
        prior = {str(m.get("name")): m.get("activeWorkspace") for m in monitors}
        looking_at = next((m.get("activeWorkspace") for m in monitors if m.get("focused")), None)

        # ---- there ----
        timer = threading.Timer(BORROW_MAX_S, lambda: (over_time.set(), stop.set()))
        timer.daemon = True
        res: dict[str, Any] = {}
        back = moved_on = False
        with _no_focus_steal(bool(os.environ.get("HYPRLAND_INSTANCE_SIGNATURE"))):  # focusing must not drag the mouse along
            try:
                timer.start()
                if cancel_event is not None:
                    def pass_on() -> None:
                        while not stop.wait(0.05):
                            if cancel_event.is_set():
                                stop.set()
                    threading.Thread(target=pass_on, name="oma-borrow-cancel", daemon=True).start()
                focus_window(address)
                stop.wait(0.15 if own_monitor else _ARRIVE_S)
                there = read()
                mine = next((w for w in there["windows"] if str(w.get("address")) == address), None)
                if mine is None:
                    res = out("window_gone", "That window is gone")
                else:
                    res = run_live_native_goal(goal, window_match(mine, there), rpc_fn=rpc_fn, target="live", cancel_event=stop, max_steps=max_steps, **kw)
            except Exception as exc:
                res = out("error", str(exc)[:160] or type(exc).__name__)
            finally:
                timer.cancel()
                stop.set()
                # ---- and back ----
                _try(lambda: rpc("preempt.disarm"))  # after a hand on the mouse every dispatch is refused until then
                for _ in range(3):
                    try:
                        now = read()
                        moved_on = any(shown_on(now, n) not in (w, ws) for n, w in prior.items())
                        if moved_on:  # the person went somewhere else themselves
                            break
                        for name, w in prior.items():
                            if w is not None and shown_on(now, name) != w:
                                focus_workspace(w)
                        # the mouse first: where it lies can take the focus
                        if came_from and where(now) != came_from and res.get("status") != "yielded":
                            rpc("input.move", x=came_from[0], y=came_from[1], global_coords=True)
                            time.sleep(0.06)
                        home = str((front or {}).get("address") or "")
                        home = home if any(str(x.get("address")) == home for x in now["windows"]) else ""
                        if home:
                            focus_window(home)
                        elif looking_at is not None:
                            focus_workspace(looking_at)
                        now = read()
                        back = all(shown_on(now, n) == w for n, w in prior.items())
                        if back and (not home or any(str(x.get("address")) == home and x.get("focused") for x in now["windows"])):
                            break
                    except Exception as exc:
                        _append_live_log(f"BORROW_BACK err={exc}")
                    time.sleep(0.15)
                _append_live_log(f"BORROW ws={ws} back={back} status={res.get('status')} ms={round((time.monotonic() - t0) * 1000)}")
        if over_time.is_set() and res.get("status") == "preempted":
            res.update(status="time_up", error=f"Not finished after {BORROW_MAX_S:.0f} s, which is as long as the person's screen may be borrowed")
        elif res.get("status") == "yielded":
            res["status"] = "yielded_to_user"
        return {**res, "lane": "live_seat", "workspace": ws, "app": _app(win), "windows_touched": [address] if res.get("inputs") else [],
                "total_ms": round((time.monotonic() - t0) * 1000.0, 1), "screen": {"switched": not own_monitor, "returned": back, **({"person_moved_on": True} if moved_on else {})}, **({} if res.get("ok") else {"reason": res.get("reason") or res.get("error") or res.get("status")})}
    finally:
        if lock is not None:
            lock.close()
        for sig, was in handlers.items():
            signal.signal(sig, was)
