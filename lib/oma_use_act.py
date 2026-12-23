#!/usr/bin/env python3
"""Pointing at one control, and single actions for an MCP client: `oma-use run --show-only` and `oma-use mcp --allow-act`.

An action goes through the same code as a run (oma_use_cdp_live for web pages, oma_use_native_live for apps), with the
client's choice in place of the model's, so every check there holds here too. On top of those, a person is asked
  - before the first action in each site or app,
  - before each text or key that goes into a terminal, and
  - when the second opinion (oma_use_second_opinion) finds an action risky that the rules let pass.
A question is answered where every other one is (oma_use_approval): never from here. While any question is open nothing
at all goes out, so no click of a client can answer it either.
Zero third-party dependencies. MIT License.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import threading
import urllib.parse
from typing import Any, Callable

_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

import oma_use_approval as approval  # noqa: E402
import oma_use_second_opinion as second  # noqa: E402
from oma_use_bg_cdp import find_bg_tab, gate_approval  # noqa: E402
from oma_use_cdp_live import CdpPageClient, _glide_overlay_cursor, _window_rect_from_state, find_live_cdp_tab, run_live_cdp_goal  # noqa: E402
from oma_use_native_live import _TERMINAL, _app, _shows_pages, is_auth_window, pick_window, run_live_native_goal, window_match  # noqa: E402
from oma_use_runner import SafetyVerdict, _ensure_bg_session, _load_oma_used, load_safety_mode  # noqa: E402
from oma_use_telemetry import log_event, read_bar_status, update_bar_status  # noqa: E402
from oma_use_world import scrub_secrets  # noqa: E402

SHOW_S = 5.0
FIRST_USE = "first_use"
OWN_PAGE = "approval_page"  # never asked about, always refused
ELEMENTS_MAX = 150
TEXT_MAX = 4000
_NEAR_PX = 24  # a control without a name of its own is known by its place
_QUIET_KEYS = re.compile(r"(shift\+)?(tab|escape|esc|up|down|left|right|page_?up|page_?down|prior|next|home|end)", re.I)
# What would answer a question or loosen the rules, typed anywhere
_SELF_APPROVAL = re.compile(r"oma-use(-\w+)?\W+(voice\W+(approve|mode|clear)|policy\W+(allow|reset)|remote\W+(token|url|serve)|run\b.*--(allow|confirm))|"
                            r"oma_use_(approval|remote)|oma-use/(gates|mcp-apps|remote-token)", re.I | re.S)
_VERBS = {"click": "Click", "scroll_click": "Click", "click_type": "Type", "type": "Type", "select": "Choose", "key": "Press", "navigate": "Open", "scroll": "Scroll"}


# ---------- pointing ----------

def on_screen(spot: dict[str, Any], win_rect: Any, scale: float = 1.0) -> list[int]:
    """A box (or a point, without size) of the page as x, y, w, h on the display."""
    x, y, w, h = spot.get("box") or [*spot["point"], 0, 0]
    if spot.get("screen") or not win_rect:
        return [round(v) for v in (x, y, w, h)]
    wx, wy, ww, wh = win_rect
    zoom = float(spot.get("dpr") or scale) / (scale or 1.0)
    side = ww - spot["vw"] * zoom
    if side < -2:  # the page says something else than the window
        zoom, side = ww / max(1, spot["vw"]), 0.0
    left = side / 2 if side <= 40 else side  # a border, or a panel beside the page
    top = max(0.0, wh - spot["vh"] * zoom - (left if side <= 40 else 0))
    return [round(wx + left + x * zoom), round(wy + top + y * zoom), round(w * zoom), round(h * zoom)]


def pointer(rpc: Callable[..., dict[str, Any]], target: str, state: dict[str, Any] | None, win_rect: Any) -> Callable[[dict[str, Any]], None]:
    """A show_fn for the run loops: our own pointer glides to the spot and a box with a label stays for 5 seconds."""
    mon = next((m for m in (state or {}).get("monitors") or [] if win_rect and m["x"] <= win_rect[0] + win_rect[2] / 2 < m["x"] + m["width"] / float(m.get("scale") or 1)
                and m["y"] <= win_rect[1] + win_rect[3] / 2 < m["y"] + m["height"] / float(m.get("scale") or 1)), {})

    def show(spot: dict[str, Any]) -> None:
        x, y, w, h = spot["on_screen"] = on_screen(spot, win_rect, float(mon.get("scale") or 1.0))
        name = scrub_secrets(spot.get("label"))[:80]
        if not target.startswith("bg:"):  # the pointer overlay is always on the person's display
            _glide_overlay_cursor(rpc, "oma-use-live", None, (x + w / 2, y + h / 2), action="move")
        off = spot.get("off")
        text = f"{'↑' if off == 'up' else '↓'} {name or 'It'} is further {off}" if off else f"Here: {name}" if name else "Here"
        got = rpc("annotate.show", {"target": target, "id": "oma-show", "text": text, "color": "green", "ttl": SHOW_S, **({"point": [x, y]} if off else {"box": [x, y, w, h]})})
        spot["drawn"] = bool(got.get("ok") and got.get("rendered"))
    return show


def show_goal(goal: str, target: str, rpc: Callable[..., dict[str, Any]], vlm_config: Any = None, cancel_event: threading.Event | None = None,
              vlm_client: Any = None) -> dict[str, Any]:
    """Find what the goal is about in the window in front and point at it. No input goes out."""
    state = rpc("state", {"target": target, "fresh": True})
    tab, win = surface(state, target, goal)
    if tab is None and win is None:
        return {"ok": False, "status": "cannot", "error": "No window is in front", "target": target}
    kw: dict[str, Any] = {"step_count": 1, "max_steps": 1, "cancel_event": cancel_event, "vlm_client": vlm_client, "show_fn": pointer(rpc, target, state, _rect(tab, win))}
    if tab is not None:
        bg = target.startswith("bg:")
        res = run_live_cdp_goal(goal, tab, isolated=bg, rpc_fn=None if bg else rpc, vlm_config=vlm_config, **kw)
    else:
        res = run_live_native_goal(goal, window_match(win or {}, state), rpc_fn=rpc, target=target, **kw)
    return {**res, "tier": 1, "target": target}


def surface(state: dict[str, Any], target: str, goal: str = "") -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """(the browser tab in front, the window in front). The tab is None when an app is meant."""
    wins = [w for w in state.get("windows") or [] if isinstance(w, dict)]
    front = next((w for w in wins if w.get("focused")), wins[0] if len(wins) == 1 else None)
    if target.startswith("bg:"):
        return find_bg_tab(state), front
    if not goal and front is not None and not _shows_pages(front):
        return None, front
    tab = find_live_cdp_tab(goal, live_state=state, allow_active_fallback=True)
    app = pick_window(goal, state, None, tab) if goal else None
    return (None, app) if app is not None else (tab, front)


def _rect(tab: dict[str, Any] | None, win: dict[str, Any] | None) -> Any:
    return (tab or {}).get("window_rect") or (_window_rect_from_state(win) if win else None)


# ---------- one chosen action in place of the model's ----------

class _Plan:
    """Stands in for the model in a run: gives the client's one action, aimed at where its control is by now."""

    text_only = False

    def __init__(self, el: dict[str, Any] | None, action: dict[str, Any]) -> None:
        self.el, self.action, self.seen, self.outcome = el, action, (), ""

    # as a model
    def see(self, *seen: Any) -> None:
        self.seen = seen

    def next_action(self, scr_w: int = 0, scr_h: int = 0, **_: Any) -> dict[str, Any]:
        if self.el is None:
            return dict(self.action)
        got = self._in_app(*self.seen) if len(self.seen) == 2 else self._in_page(*(self.seen or ({},)))
        return got if isinstance(got, dict) else {"action": "cannot", "reason": got}

    def abandon(self) -> None:
        pass

    def close(self) -> None:
        pass

    # as a recorder: only what the run says it did
    def begin_run(self, **_: Any) -> int:
        return 1

    def record_step(self, outcome: str = "", **_: Any) -> None:
        self.outcome = outcome

    def end_run(self, **_: Any) -> None:
        pass

    def pause_video_sensitive(self, reason: str = "") -> None:
        pass

    def _find(self, items: list[dict[str, Any]], shift: float = 0.0) -> dict[str, Any] | None:
        el = self.el or {}
        same = [it for it in items if it["name"] == el["name"] and it["role"] == el["role"]]
        far = {id(it): max(abs(it["x"] - el["x"]), abs(it["y"] + shift - el["y"])) if "x" in it and "x" in el else 9999 for it in same}
        best = min(same, key=lambda it: far[id(it)], default=None)
        named = el["name"] and el["name"].lower() not in ("input", "textarea", "select")
        return best if best is not None and (len(same) == 1 and named or far[id(best)] <= _NEAR_PX) else None

    def _in_page(self, page: dict[str, Any]) -> dict[str, Any] | str:
        el, kind = self.el or {}, self.action["action"]
        if _plain(page.get("url")) != _plain(el["url"]):
            return "another page is open now; look again"
        it = self._find([_page_item(i) for i in page.get("visible") or []], float(page.get("scrollY") or 0) - el["scroll"])
        if it is not None:
            if kind == "type":
                kind = "select" if it.get("list") else "click_type"
            return {**self.action, "action": kind, "x": it["x"], "y": it["y"]}
        it = self._find([_page_item(i) for i in page.get("offscreen") or []])
        if it is None:
            return "that control is gone or has changed; look again"
        if kind == "click":
            return {"action": "scroll_click", "id": it["id"]}
        return {"action": "select", "id": it["id"], "text": self.action["text"]} if it.get("list") and kind == "type" else "it is out of view; scroll to it, then look again"

    def _in_app(self, items: list[dict[str, Any]], rect: tuple[int, int, int, int]) -> dict[str, Any] | str:
        it = self._find([_app_item(i) for i in items if i.get("placed", True)])
        if it is None:
            return "that control is gone, has moved or has no place of its own; look again"
        return {**self.action, "control": it["name"], "x": it["x"] - rect[0], "y": it["y"] - rect[1]}


def _plain(url: Any) -> str:
    return str(url or "").split("#")[0]


def _page_item(it: dict[str, Any]) -> dict[str, Any]:
    role = str(it.get("role") or "")
    return {**it, "name": str(it.get("name") or ""), "role": "list" if it.get("list") else {"chk_on": "checkbox", "chk_off": "checkbox", "btn": "button"}.get(role, role),
            **({"checked": role == "chk_on"} if role.startswith("chk") else {})}


def _app_item(it: dict[str, Any]) -> dict[str, Any]:
    return {"name": scrub_secrets(it.get("name")), "role": str(it.get("role") or ""), "x": it["cx"], "y": it["cy"]}


# ---------- the session of one MCP client ----------

class Refused(Exception):
    """What the client is told instead of a result."""


class ActSession:
    """Everything `oma-use mcp --allow-act` can do. Where it acts and how long it asks is set by who starts the server."""

    def __init__(self, target: str = "bg", session: str = "default", ask_timeout_s: float = approval.GATE_TIMEOUT_S,
                 rpc: Callable[..., dict[str, Any]] | None = None, second_fn: Any = "config", command: str = "oma-use") -> None:
        self.lane, self.session, self.command = "live" if target == "live" else "bg", session, command
        self.target = "live" if self.lane == "live" else f"bg:{session}"
        self.ask_timeout_s = float(ask_timeout_s)
        self.place = "on the person's own desktop" if self.lane == "live" else "on the hidden display"
        self._given_rpc = rpc
        self._second_fn = (None if second.load_llm_guard() is False else second.SecondOpinion.from_config() or second.unavailable) if second_fn == "config" else second_fn
        self._one = threading.Lock()
        self.cancel = threading.Event()
        self._els: dict[str, dict[str, Any]] = {}
        self._n = 0
        self._acted = False  # since the last look
        self._once: set[str] = set()  # sites and apps a person let this client use until the server ends
        self._about: tuple[str, str] = ("", "")  # key and name of the site or app that is asked about
        self._typing = self._key = ""  # what a person is told that the action types or presses

    def rpc(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        if self._given_rpc is None:
            used = _load_oma_used()
            self._given_rpc = lambda m, p=None: used.rpc_call(m, params=p, auto_start=True)
        got = self._given_rpc(method, params or {})
        return got if isinstance(got, dict) else {}

    # ---- may it? ----
    def _mode(self) -> str:
        return "read_only" if load_safety_mode() == "read_only" else "ask"  # "auto" is for what the person says themselves

    def _judge(self, info: dict[str, Any]) -> SafetyVerdict | None:
        """second_fn of the run loops: asked about each action that the fixed rules let pass."""
        kind, to = str(info.get("action")), str(info.get("to") or "")
        url = to or str(info.get("url") or "")
        if _own_page(url, "" if to else str(info.get("title") or "")):
            return SafetyVerdict(False, OWN_PAGE, "This is where a person answers oma-use's questions")
        if info.get("terminal") and kind in ("type", "key"):
            return SafetyVerdict(False, "terminal", "Typing in a terminal can do anything")
        quiet = kind in ("scroll", "back", "switch_tab") or kind == "key" and _QUIET_KEYS.fullmatch(str(info.get("key") or ""))
        if not quiet and self._second_fn is not None and (v := self._second_fn(info)) is not None:
            return v
        name, lasting = _place(url, str(info.get("app") or ""))
        key = approval.app_key(self.lane, name)
        if lasting and (key in self._once or key in approval.allowed_apps()):
            return None
        self._about = (key if lasting else "", name)
        return SafetyVerdict(False, FIRST_USE, f"First action in {name}", can_always=lasting)

    def _ask(self, info: dict[str, Any]) -> str:
        """approval_fn of the run loops: put the question to a person and wait."""
        cat = str(info.get("category"))
        if cat == OWN_PAGE:
            return "deny"
        label, (key, name) = str(info.get("label") or ""), self._about
        if self._typing and cat != "auth" and str(info.get("action")) in ("type", "click_type", "select"):
            text = repr(scrub_secrets(self._typing)[:50]) + (" and Return" if self._key else "")
            label = f"{text} in {label}" if label else text
        elif self._key and str(info.get("action")) == "key":
            label = f"{self._key} in {label}" if label and label != self._key else self._key
        info = {**info, "label": label, "domain": name if cat == FIRST_USE else str(info.get("domain") or info.get("where") or "")}
        shown: list[str] = []

        def waiting(q: dict[str, Any] | None) -> None:
            if q is None:
                if shown and (read_bar_status().get("safety") or {}).get("gateId") == shown[0]:
                    update_bar_status("safety", {"paused": False, "slotId": "", "title": "", "detail": "", "category": "", "gateId": "", "domain": "", "canAlwaysDomain": False})
                return
            shown.append(q["gate_id"])
            verb = _VERBS.get(str(q["action"]), "Act")
            where = f"{q['domain'] or 'this window'} · {'hidden display' if self.lane == 'bg' else 'your desktop'}"
            update_bar_status("safety", {"paused": True, "source": "mcp", "slotId": "", "gateId": q["gate_id"], "category": cat, "domain": q["domain"], "canAlwaysDomain": bool(q.get("can_always")),
                                         "title": f"{verb} “{label[:60]}”?" if label else f"{verb} in {q['domain'] or 'this window'}?",
                                         "detail": f"An agent, first time in {where}" if cat == FIRST_USE else f"An agent in {where} · {q.get('why') if cat == second.CATEGORY else cat}"})
            print(f"oma-use mcp: waiting for a person ({cat}): {verb} {label!r} in {where}. {str(q.get('why') or '').split(' — ')[0]}\n"
                  f"  oma-use voice approve --gate {q['gate_id']}   or   oma-use voice deny --gate {q['gate_id']}", file=sys.stderr, flush=True)
        answer = gate_approval(self.session, self.cancel, self.ask_timeout_s, waiting, origin="mcp:live" if self.lane == "live" else "")(info)
        if cat == FIRST_USE and key and answer in ("once", "always") and not self.cancel.is_set():
            self._once.add(key)
            if answer == "always":
                approval.allow_app(key)
        return answer

    # ---- tools ----
    def look(self) -> dict[str, Any]:
        state = self.rpc("state", {"target": self.target, "fresh": True})
        if not state.get("ok"):
            raise Refused(f"The {'desktop' if self.lane == 'live' else 'hidden display'} does not answer. oma_open starts the hidden one." if self.lane == "bg" else "The desktop does not answer.")
        tab, win = surface(state, self.target)
        if tab is None and win is None:
            raise Refused("No window is open there. oma_open opens a web page.")
        self._els, self._acted = {}, False
        if tab is not None:
            cdp = CdpPageClient(tab["ws_url"])
            try:
                cdp.connect()
                page, text = cdp.page_map(timeout=3.0), cdp.read_text("")
            finally:
                cdp.close()
            if not page.get("url"):
                raise Refused("The page did not answer. Try again.")
            if _own_page(page["url"], str(page.get("title") or "")):
                raise Refused("This page is where a person answers oma-use's questions. It is not shown to you.")
            twins, scroll = {str(t).lower() for t in page.get("twins") or []}, float(page.get("scrollY") or 0)
            rows = [_page_item(it) for it in [*(page.get("visible") or []), *(page.get("offscreen") or [])]]
            for it in rows:
                it.update(url=page["url"], scroll=scroll, ws=tab["ws_url"], twin=it["name"].lower() in twins)
            head = {"surface": "page", "url": page["url"], "title": page.get("title") or ""}
            body = "(there is a password or payment field with something in it, so the text is not read)" if text.get("secret") else str(text.get("text") or "")
        else:
            assert win is not None
            if is_auth_window(win):
                raise Refused("A sign-in or password window is in front. That one is for the person.")
            title, x, y, w, h = str(win.get("title") or ""), *(_window_rect_from_state(win) or (0, 0, 0, 0))
            items = self.rpc("ax.tree", {"target": self.target, "window": title or _app(win), "limit": ELEMENTS_MAX}).get("items") or []
            rows = [_app_item(it) for it in items if x <= it.get("cx", -1) < x + w and y <= it.get("cy", -1) < y + h]
            names = [(r["name"], r["role"]) for r in rows]
            for r in rows:
                r.update(window=str(win.get("address")), twin=names.count((r["name"], r["role"])) > 1)
            head = {"surface": "app", "app": _app(win), "title": scrub_secrets(title)}
            said = self.rpc("ax.text", {"target": self.target, "window": title or _app(win), "limit": 200})
            body = "\n".join(scrub_secrets(s if isinstance(s, str) else s.get("text") or s.get("name") or "") for s in said.get("items") or said.get("lines") or [])
        out = []
        for it in rows[:ELEMENTS_MAX]:
            self._n += 1
            self._els[f"e{self._n}"] = it
            out.append({"id": f"e{self._n}", "role": it["role"], "name": it["name"], **{k: it[k] for k in ("value", "checked") if k in it},
                        **({"options": [o["text"] for o in it["options"]]} if it.get("options") else {}),
                        **({"out_of_view": "above" if it["dy"] < 0 else "below"} if "dy" in it else {}), **({"one_of_several": True} if it.get("twin") else {})})
        return {"ok": True, "target": self.target, **head, "elements": out, "text": body[:TEXT_MAX], **({"text_cut": True} if len(body) > TEXT_MAX else {})}

    def _element(self, ref: str) -> dict[str, Any]:
        el = self._els.get(ref)
        if el is None:
            raise Refused(f"There is no {ref} in the last oma_look. Look again and use an id from there.")
        if el.get("twin") and self._acted:
            raise Refused(f"There are several controls called {el['name']!r}, and something was done since you looked. Look again first.")
        return el

    def _run(self, goal: str, action: dict[str, Any], ref: str = "", show: bool = False) -> dict[str, Any]:
        """Send one action through the run loop that fits what is in front."""
        el = self._element(ref) if ref else None
        state = self.rpc("state", {"target": self.target, "fresh": True})
        tab, win = surface(state, self.target)
        if tab is None and win is None:
            raise Refused("No window is open there. oma_open opens a web page.")
        if el is not None and (el.get("ws") != (tab or {}).get("ws_url") or tab is None and el.get("window") != str((win or {}).get("address"))):
            raise Refused("Another window or tab is in front than when you looked. Look again.")
        plan, sent = _Plan(el, action), []
        kw: dict[str, Any] = {"vlm_client": plan, "recorder": plan, "max_steps": 1, "cancel_event": self.cancel, "approval_fn": self._ask,
                              "safety_mode_fn": self._mode, "second_fn": self._judge, "on_action": sent.append}
        if show:
            kw["show_fn"] = pointer(self.rpc, self.target, state, _rect(tab, win))
        self._typing, self._key = str(action.get("text") or ""), str(action.get("combo") or ("Return" if action.get("enter") else ""))
        try:
            if tab is not None:
                bg = self.lane == "bg"
                res = run_live_cdp_goal(goal, tab, isolated=bg, rpc_fn=None if bg else self.rpc, **kw)
            else:
                res = run_live_native_goal(goal, window_match(win or {}, state), rpc_fn=self.rpc, target=self.target, **kw)
        except Refused:
            raise
        except Exception as exc:
            raise Refused(f"It failed: {str(exc)[:160]}") from None
        finally:
            self._typing = self._key = ""
            self._acted = self._acted or bool(sent)
        return self._told(res, plan.outcome, bool(sent))

    def _told(self, res: dict[str, Any], outcome: str = "", sent: bool = False) -> dict[str, Any]:
        """The result of a run in the client's terms. outcome is what the run noted about its one action, sent whether input went out."""
        status, gate = res["status"], res.get("gate")
        log_event("mcp.act", status=status, target=self.target, category=res.get("category"), gate=gate)
        out = {k: res[k] for k in ("url", "app") if res.get(k)}
        if status == "shown":
            spot = res["spot"]
            return {"ok": True, "status": status, "said": res["summary"], "label": spot["label"], "box": spot.get("on_screen"), "drawn": bool(spot.get("drawn")), "seconds": SHOW_S, **out,
                    **({"note": "The hidden display has no overlay to draw on: the box is in `oma-use annotate --list` for those seconds."} if self.lane == "bg" else {})}
        did, _, effect = outcome.replace("scroll_clicked", "clicked").replace(" changed: ", " -> ", 1).partition(" -> ")
        if status == "max_steps" and not did.startswith(("NO_CHANGE", "ABORTED")):  # one step was all it was for
            changed = "NO_CHANGE" not in effect
            edge = "already at edge" in effect
            return {"ok": True, "status": "done", "did": did, "changed": changed, **out, **({"effect": effect} if effect and changed else {}),
                    **({} if changed else {"note": "It is already at the end." if edge else "It was carried out. Nothing else on the page or in the window changed that can be seen."})}
        if status == "blocked_safety":
            cat = res.get("category")
            why = str(res.get("reason") or "").split(" — ")[0]  # not how to loosen the rules
            raise Refused({"deny": "A person said no, so nothing was done. Do not try to reach the same in another way.",
                           "timeout": "No person answered in time, so nothing was done."}.get(str(gate), "") if cat != OWN_PAGE and gate else f"Not allowed, so nothing was done: {why}")
        if status == "preempted":
            raise Refused("Stopped.")
        said = str(res.get("error") or "")
        if status == "max_steps":  # its one action was not carried out
            said = re.sub(r"^(?:NO_CHANGE|ABORTED_STALE_CLICK) \((.*)\)$", r"\1", outcome) or said
        said = (said or f"It did not work ({status})").rstrip(".")
        raise Refused(f"{said[:1].upper()}{said[1:]}." + ("" if sent else " Nothing was done."))

    def click(self, element: str) -> dict[str, Any]:
        return self._run(f"click {self._element(element)['name']}", {"action": "click"}, element)

    def type(self, text: str, element: str = "", enter: bool = False, clear: bool = True) -> dict[str, Any]:
        if _SELF_APPROVAL.search(text):
            raise Refused("That text would answer oma-use's own questions or loosen its rules. Only a person can do that.")
        return self._run("type the given text", {"action": "type", "text": text, "submit": enter, "enter": enter, **({"clear": clear} if element else {})}, element)

    def press(self, key: str) -> dict[str, Any]:
        return self._run(f"press {key}", {"action": "key", "combo": key, "name": key})

    def scroll(self, direction: str, amount: int = 5, element: str = "") -> dict[str, Any]:
        return self._run(f"scroll {direction}", {"action": "scroll", "direction": direction, "notches": amount, "amount": amount}, element)

    def show(self, element: str = "", what: str = "") -> dict[str, Any]:
        if bool(element) == bool(what):
            raise Refused("Give either element or what.")
        if element:
            return self._run("show it", {"action": "click"}, element, show=True)
        res = show_goal(what, self.target, self.rpc, cancel_event=self.cancel)
        return self._told(res)

    def open(self, url: str) -> dict[str, Any]:
        try:
            u = urllib.parse.urlsplit(url)
            good = u.scheme in ("http", "https") and u.hostname and not u.username and not u.password and u.port != -1
        except ValueError:
            good = False
        if not good:
            raise Refused("Only plain http and https addresses can be opened.")
        if self.lane == "bg" and surface(self.rpc("state", {"target": self.target, "fresh": True}), self.target)[0] is not None:
            return self._run("open the given address", {"action": "navigate", "url": url})
        info = {"action": "navigate", "to": url, "label": url[:80]}
        if self._mode() == "read_only":
            raise Refused("Not allowed, so nothing was done: Read-only mode")
        v = self._judge(info)
        if v is not None:
            answer = self._ask({**info, "category": v.category, "can_always": v.can_always, "why": v.reason})
            if answer not in ("once", "always"):
                self._told({"status": "preempted" if answer == "cancel" else "blocked_safety", "gate": answer, "category": v.category, "reason": v.reason})
        if self.cancel.is_set():
            raise Refused("Stopped.")
        if self.lane == "live":
            argv = [self.command, "launch", "--url", url, "--wait", "--json"]
        else:
            browser = next((b for b in ("chromium", "google-chrome-stable", "brave", "brave-browser") if shutil.which(b)), "")
            if not browser:
                raise Refused("There is no Chromium-family browser here to open it with.")
            _ensure_bg_session(self.session)
            argv = [self.command, "bg", f"--session={self.session}", "run", "--wait", "--json", "--", browser, url]
        try:
            cp = subprocess.run(argv, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=25, check=False)
        except (OSError, subprocess.SubprocessError) as exc:
            raise Refused(f"The browser did not start: {str(exc)[:120]}") from None
        if cp.returncode:
            raise Refused(f"The browser did not start: {(cp.stderr or cp.stdout).strip()[-200:]}")
        self._acted = True
        return {"ok": True, "status": "done", "did": f"opened {url[:120]}", "changed": True, "url": url}

    def stop(self) -> dict[str, Any]:
        """Only what this client started. The caller also has to set the events it gave to call()."""
        busy = self._one.locked()
        self.cancel.set()
        self.rpc("annotate.clear", {"target": self.target, "id": "oma-show"})
        return {"ok": True, "stopped": busy}

    def call(self, name: str, args: dict[str, Any], cancel: threading.Event | None = None) -> dict[str, Any]:
        """One tool by its name without oma_. Raises Refused with what to tell the client."""
        if name == "stop":
            return self.stop()
        if not self._one.acquire(blocking=False):
            raise Refused("Another action is still running or waits for a person. Wait for it, or use oma_stop.")
        try:
            self.cancel = cancel or threading.Event()
            if self.cancel.is_set():
                raise Refused("Stopped.")
            if name not in ("look", "show") and approval.pending_gates():
                raise Refused("A question is waiting for a person. Nothing can be done until it is answered.")
            return {"look": self.look, "click": self.click, "type": self.type, "press": self.press, "scroll": self.scroll, "open": self.open, "show": self.show}[name](**args)
        finally:
            self._one.release()


def _place(url: str, app: str) -> tuple[str, bool]:
    """(site or app, whether an answer about it can be kept). A page without a host is asked about every time."""
    if app:
        return app, not _TERMINAL.search(app)
    try:
        u = urllib.parse.urlsplit(url)
        host = f"{u.hostname}:{u.port}" if u.hostname and u.port else u.hostname or ""
    except ValueError:
        host = ""
    return (host, True) if host and url.lower().startswith(("http://", "https://")) else (url[:60] or "this window", False)


def _own_page(url: str, title: str) -> bool:
    """The phone page of `oma-use remote`, which has approve buttons on it."""
    import oma_use_remote as remote
    try:
        port = urllib.parse.urlsplit(url).port
    except ValueError:
        return True
    try:
        with open(remote._where_path(), encoding="utf-8") as fh:
            ours = int(json.load(fh)["port"])
    except (OSError, ValueError, KeyError, TypeError):
        ours = remote.PORT
    return port in (ours, remote.PORT) or title.strip().lower() == "oma-use remote"
