#!/usr/bin/env python3
"""Talking over a running request: replace it, queue behind it, slow it down, stop it, refer back to it."""
from __future__ import annotations

import isolate  # noqa: F401
import json
import os
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
for _p in (HERE, os.path.join(HERE, "..", "lib")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import oma_use_cdp_live as live  # noqa: E402
import oma_use_recorder as rec_mod  # noqa: E402
import oma_use_turns as turns_mod  # noqa: E402
import oma_use_understand as und  # noqa: E402
import oma_use_voice as voice  # noqa: E402
from oma_use_turns import TurnMemory  # noqa: E402
from oma_use_understand import Understood  # noqa: E402
from test_understand import CLICK, DONE, TAB, FakeCdp, Rig, ScriptVlm, wait_for  # noqa: E402

SAID = {
    "first": Understood("task", goal="First"), "other": Understood("replace", goal="Other"), "next": Understood("step", goal="Next", count=1),
    **{f"then {n}": Understood("queue", goal=n) for n in ("A", "B", "C", "D")},
    "can you": Understood("wait"), "find me": Understood("wait"), "a coat": Understood("task", goal="Find me a coat"), "so anyway": Understood("ignore"),
}


class Base(unittest.TestCase):
    def rig(self, said: dict | None = None, **k) -> Rig:
        r = Rig(SAID if said is None else said, **k)
        self.addCleanup(r.close)
        return r

    def started(self, r: Rig, n: int = 1) -> None:
        self.assertTrue(wait_for(lambda: len(r.runs) >= n), f"only {r.goals()} started")

    def status(self, r: Rig) -> list[tuple[str, str]]:
        return [(t.goal, t.status) for t in r.ctrl._turns.recent()]

    def cleared(self, r: Rig) -> list[tuple[str, list[str]]]:
        return [(e["reason"], e["goals"]) for e in r.events if e["event"] == "voice.queue_cleared"]


class TestReplace(Base):
    def test_every_new_request_ends_the_running_one_and_is_remembered(self) -> None:
        r = self.rig()
        for i, text in enumerate(("first", "other", "next", "a coat"), 1):
            r.say(text)
            self.started(r, i)
        self.assertEqual([x["cancel_event"].is_set() for x in r.runs], [True, True, True, False])
        self.assertEqual(self.status(r), [("First", "replaced"), ("Other", "replaced"), ("Next", "replaced"), ("Find me a coat", "running")])
        self.assertEqual([e["steered"] for e in r.events if e["event"] == "voice.dispatch"], [False, True, True, True])

    def test_the_old_run_is_cancelled_before_the_tab_is_looked_up(self) -> None:
        r = self.rig()
        r.say("first")
        self.started(r)
        seen = []
        r.ctrl._find_tab_fn = lambda *a, **k: seen.append(r.runs[0]["cancel_event"].is_set())  # and finds none
        bar: list = []
        r.ctrl._sync_bar = lambda section, patch: bar.append(patch)
        self.assertEqual(r.say("other")["kind"], "no_live_tab")
        self.assertEqual(seen, [True])
        self.assertIs(bar[-1]["active"], False)
        self.assertFalse(r.ctrl._is_running())


class TestQueue(Base):
    def test_three_wait_in_order_and_a_fourth_is_refused(self) -> None:
        r = self.rig()
        r.say("first")
        self.started(r)
        self.assertEqual([r.say(f"then {n}")["kind"] for n in "ABCD"], ["queued"] * 3 + ["queue_full"])
        self.assertEqual(r.goals(), ["First"])
        r.release.set()
        self.started(r, 4)
        self.assertTrue(wait_for(lambda: self.status(r) == [(g, "done") for g in ("First", "A", "B", "C")]))
        self.assertEqual((r.goals(), self.cleared(r)), (["First", "A", "B", "C"], []))
        self.assertFalse(r.ctrl._handing_over)

    def test_cleared_by_stop_replace_failure_and_safety_and_put_in_the_trace(self) -> None:
        for how, reason in (("stop", "stopped"), ("other", "replaced"), ("fail", "max_steps"), ("blocked", "blocked_safety"), ("gate", "safety_pause")):
            with self.subTest(how), tempfile.TemporaryDirectory() as td:
                rec = rec_mod.LiveSessionRecorder(root_dir=td, record_video=False)
                rec.start()
                rec_mod.set_active_recorder(rec)
                self.addCleanup(rec_mod.set_active_recorder, None)
                r = self.rig()
                r.say("first")
                self.started(r)
                r.say("then A")
                r.say("then B")
                if how in ("stop", "other"):
                    r.say(how)
                elif how == "gate":
                    gate = mock.Mock(gate_id="g", wait=lambda cancel: "once")
                    with mock.patch.object(voice.approval, "ApprovalGate", return_value=gate):
                        info = {"category": "financial", "domain": "example.com", "can_always": False, "action": "click"}
                        self.assertEqual(r.runs[0]["approval_fn"](info), "once")
                else:
                    r.result = {"ok": False, "status": reason}
                    r.release.set()
                self.assertTrue(wait_for(lambda: self.cleared(r) == [(reason, ["A", "B"])]), self.cleared(r))
                r.release.set()
                self.assertTrue(wait_for(lambda: not any(t.is_alive() for t in r.threads)))
                self.assertFalse({"A", "B"} & set(r.goals()))
                with open(rec.trace_path, encoding="utf-8") as fh:
                    trace = [json.loads(line) for line in fh]
                rec.stop()
                self.assertEqual([(e["reason"], e["count"]) for e in trace if e["event"] == "voice.queue_cleared"], [(reason, 2)])
                want = {"stop": "stopped", "other": "replaced", "fail": "failed", "blocked": "blocked", "gate": "done"}[how]
                self.assertEqual(self.status(r)[0], ("First", want))

    def test_a_stop_or_new_request_while_the_next_one_is_being_started_wins(self) -> None:
        for text, goals in (("stop", ["First"]), ("other", ["First", "Other"]), ("then C", ["First", "A", "B", "C"])):
            with self.subTest(text):
                r = self.rig()
                looking, go_on = threading.Event(), threading.Event()

                def slow_find(goal, **_):
                    if goal.endswith("A"):
                        looking.set()
                        go_on.wait(3)
                    elif goal.endswith("Other"):  # the old handover gets its chance while this one looks for the tab
                        go_on.set()
                        time.sleep(0.05)
                    return TAB

                r.ctrl._find_tab_fn = slow_find
                r.say("first")
                self.started(r)
                r.say("then A")
                r.say("then B")
                r.release.set()
                self.assertTrue(looking.wait(3))
                r.say(text)
                go_on.set()
                self.started(r, len(goals))
                time.sleep(0.08)
                self.assertEqual(r.goals(), goals)
                self.assertFalse(r.ctrl._handing_over or r.ctrl._queued)

    def test_replaced_after_dispatch_but_before_its_thread_began(self) -> None:
        r = self.rig()
        write = r.ctrl.write_screen

        def stop_at_dispatch(text, **k):
            if text.startswith("▶"):
                r.ctrl.handle_stop()
            return write(text, **k)

        r.ctrl.write_screen = stop_at_dispatch
        bar: list = []
        r.ctrl._sync_bar = lambda section, patch: bar.append((section, patch))
        self.assertEqual(r.say("first")["kind"], "superseded")
        time.sleep(0.03)
        self.assertEqual((r.runs, self.status(r)), ([], [("First", "stopped")]))
        self.assertIs([p for s, p in bar if s == "live"][-1]["active"], False)

    def test_pace_leaves_the_run_and_the_queue_alone(self) -> None:
        r = self.rig()
        r.say("first")
        self.started(r)
        r.say("then A")
        for text, ms in (("slower", 600), ("slower", 1200), ("faster", 600), ("normal speed", 0)):
            self.assertEqual(r.say(text)["kind"], "pace")
            self.assertEqual(r.runs[0]["step_delay_fn"](), ms)
        self.assertEqual((r.runs[0]["cancel_event"].is_set(), len(r.ctrl._queued), self.cleared(r)), (False, 1, []))

    def test_without_a_model_answer_and_then_still_queues(self) -> None:
        r = self.rig({"first": SAID["first"]})
        self.assertEqual(r.say("after that open the map")["kind"], "run")  # nothing to wait for
        self.started(r)
        self.assertEqual(r.say("Okay, and then open the cart.")["goal"], "open the cart.")
        self.assertEqual(len(r.ctrl._queued), 1)
        for text in ("then", "the next one", "and open it", "authentic food"):
            self.assertIsNone(und.follow_up(text), text)
        for text in ("when you're done, open it", "after that open it", "then open it"):
            self.assertEqual(und.follow_up(text).goal, "open it")


class TestUnfinishedSentence(Base):
    def test_words_that_begin_in_time_get_the_whole_lead_in(self) -> None:
        r = self.rig()
        r.say("can you")
        r.say("so anyway")
        r.say("find me")
        held_at = r.ctrl._unfinished[0]
        r.ctrl._unfinished = (held_at - 5.0, r.ctrl._unfinished[1])  # it took five seconds to say the rest ...
        r.ctrl.handle_utterance("a coat", spoken_at=held_at - 2.0)  # ... which began after three
        self.assertEqual(r.asked[-1][1]["unfinished"], "can you find me")
        self.started(r)
        self.assertIsNone(r.ctrl._unfinished)

    def test_dropped_when_too_late_or_stopped(self) -> None:
        r = self.rig()
        r.say("can you")
        r.ctrl._unfinished = (time.monotonic() - voice.WAIT_WINDOW_S - 0.1, "can you")
        r.say("a coat")
        self.assertEqual(r.asked[-1][1]["unfinished"], "")
        r.say("can you")
        self.assertFalse(r.runs[0]["cancel_event"].is_set() if r.runs else False)
        r.say("stop")
        self.assertIsNone(r.ctrl._unfinished)
        r.say("a coat")
        self.assertEqual(r.asked[-1][1]["unfinished"], "")


def _click(label: str, x: int = 300, **more) -> dict:
    return {"kind": "click", "label": label, "x": x, "y": 400, "title": "Shop", "url": "https://example.com/shirts?key=1", **more}


class TestMemory(Base):
    def test_the_stopped_click_reaches_the_router_and_the_next_run(self) -> None:
        r = self.rig()
        r.say("first")
        self.started(r)
        r.runs[0]["on_action"](_click("Red shirt"))
        r.say("so anyway")
        self.assertEqual((r.asked[-1][1]["active_action"], r.asked[-1][1]["turns"]), ('clicked "Red shirt" at (300,400)', []))
        r.say("stop")
        r.say("other")
        self.started(r, 2)
        ctx = r.asked[-1][1]
        self.assertEqual(ctx["turns"], ['"First": stopped, last action: clicked "Red shirt" at (300,400), on "Shop" /shirts'])
        self.assertIn("- " + ctx["turns"][0], und.context_text(ctx))
        self.assertEqual(r.runs[1]["recent_turns_fn"](), 'Recent turns (over, do not redo): "First" stopped, clicked "Red shirt" at (300,400)')
        r.runs[0]["on_action"](_click("Blue shirt"))  # a click that was already on its way still counts
        self.assertIn("Blue shirt", r.runs[1]["recent_turns_fn"]())
        self.assertNotIn("Other", r.runs[1]["recent_turns_fn"]())
        self.assertIn("Its last action: x", und.context_text({"running": True, "active_goal": "g", "active_action": "x"}))
        self.assertNotIn("Its last action", und.context_text({"running": False, "active_action": "x"}))

    def test_keeps_six_and_forgets_old_ones(self) -> None:
        m = TurnMemory()
        for i in range(8):
            m.end(m.start(f"say {i}", f"goal {i}", "task"), "done")
        self.assertEqual([t.goal for t in m.recent()], [f"goal {i}" for i in range(2, 8)])
        m._turns[0].at -= turns_mod.MAX_AGE_S + 1
        self.assertEqual(len(m.recent()), 5)

    def test_the_first_ending_counts(self) -> None:
        m = TurnMemory()
        t = m.start("a", "a", "task")
        m.end(t, "stopped")
        m.end(t, "done")
        m.end(None, "done")
        self.assertEqual(m.recent()[0].status, "stopped")

    def test_no_secrets_no_typed_text(self) -> None:
        m = TurnMemory()
        t = m.start("my password is hunter22 and mail bob@example.com", "log in with password: hunter22", "task",
                    title="Inbox of bob@example.com", url="https://example.com/u/123456?token=abc#x")
        self.assertEqual(t.url_path, "/u/*")
        m.acted(t, {"kind": "click_type", "label": "Card 4111 1111 1111 1111", "text": "hunter22", "title": "Pay 4111111111111111", "url": "https://e.com/p?s=abc"})
        everything = repr(m.recent()) + m.prompt_line() + repr(m.context_lines())
        for bad in ("hunter22", "bob@", "4111", "abc", "123456"):
            self.assertNotIn(bad, everything)
        self.assertEqual(turns_mod.describe_action({"kind": "key", "key": "h"}), "pressed a key")
        self.assertEqual(turns_mod.describe_action({"kind": "key", "key": "Return"}), "pressed return")
        self.assertEqual(turns_mod.describe_action({"kind": "type", "label": "", "text": "hunter22"}), "typed into a field")

    def test_the_prompt_line_is_short_and_keeps_the_newest(self) -> None:
        m = TurnMemory()
        self.assertEqual(m.prompt_line(), "")
        for i in range(6):
            t = m.start("", f"find a very comfortable apartment number {i} near the harbour with parking and a large balcony", "task")
            m.acted(t, _click(f"Item {i}"))
            m.end(t, "done")
        line = m.prompt_line()
        self.assertLessEqual(turns_mod._tokens(line), turns_mod.PROMPT_TOKENS)
        self.assertIn('clicked "Item 5" at (300,400)', line)
        for goal in ("赤いシャツをクリックして" * 9, "X9-" * 40, "🛒" * 80):
            t = m.start(goal, goal, "task")
            m.acted(t, _click(goal))
            self.assertLessEqual(turns_mod._tokens(m.prompt_line()), turns_mod.PROMPT_TOKENS)


class Page(FakeCdp):
    """Counts what reaches the page; cancel is set at the chosen moment."""

    def __init__(self, stop_after: str = "") -> None:
        super().__init__()
        self.sent: list[str] = []
        self.cancel, self.stop_after = threading.Event(), stop_after

    def page_map(self):
        return {**super().page_map(), "chromeTop": 80, "visible": [{"id": 1, "name": "Blue shirt", "role": "button", "x": 100, "y": 100}]}

    def _sent(self, what: str) -> None:
        self.sent.append(what)
        if what == self.stop_after:
            self.cancel.set()

    def dispatch_click(self, *_, **__):
        self._sent("click")

    def dispatch_text(self, *_, **__):
        self._sent("text")


class TestNothingAfterAStop(Base):
    def run_page(self, page: Page, *acts, **kw) -> tuple[dict, ScriptVlm, list]:
        vlm, seen = ScriptVlm(*acts), []
        res = live.run_live_cdp_goal(goal="g", tab_match=TAB, vlm_client=vlm, cdp_client=page, cancel_event=page.cancel,
                                     max_steps=3, on_action=seen.append, **kw)
        return res, vlm, seen

    def test_stop_while_the_cursor_is_still_gliding_there(self) -> None:
        for act in (CLICK, {**CLICK, "action": "click_type", "text": "x"}):
            page = Page()
            res, _, seen = self.run_page(page, act, rpc_fn=lambda m, p=None: page.cancel.set() if m != "cursor.hide" else None)
            self.assertEqual((res["status"], page.sent, seen), ("preempted", [], []))

    def test_stop_between_the_click_and_the_typing(self) -> None:
        page = Page(stop_after="click")
        res, _, seen = self.run_page(page, {**CLICK, "action": "click_type", "text": "hunter22"})
        self.assertEqual((res["status"], page.sent), ("preempted", ["click"]))
        self.assertEqual([(s["kind"], s["label"]) for s in seen], [("click", "Blue shirt")])

    def test_the_browser_connection_refuses_input_after_a_stop(self) -> None:
        cdp, sent = live.CdpPageClient("ws://127.0.0.1:9/x"), []
        cdp._sock, stopped = mock.Mock(), threading.Event()
        cdp._send_text = lambda s: sent.append(json.loads(s))
        cdp._recv_frame = lambda: (1, json.dumps({"id": sent[-1]["id"], "result": {}}).encode())

        def gate():
            if stopped.is_set():
                raise live._Stopped()

        cdp.gate = gate
        cdp.dispatch_click(1, 1)
        self.assertEqual(len(sent), 3)
        stopped.set()
        for do in (lambda: cdp.dispatch_click(1, 1), lambda: cdp.dispatch_text("a"), lambda: cdp.dispatch_key("Return"),
                   lambda: cdp.dispatch_wheel(1, 1, 9), lambda: cdp.dispatch_navigate("https://example.com/")):
            with self.assertRaises(live._Stopped):
                do()
        cdp.call("Input.dispatchMouseEvent", {"type": "mouseReleased"})  # a button that is down may always come up
        self.assertEqual([m["params"].get("type") for m in sent[3:]], ["mouseMoved", "mouseReleased"])

    def test_actions_are_reported_without_typed_text_and_the_recent_line_is_in_every_prompt(self) -> None:
        page = Page()
        asked: list = []
        res, vlm, seen = self.run_page(page, {**CLICK, "action": "click_type", "text": "hunter22"}, CLICK, DONE,
                                       recent_turns_fn=lambda: asked.append(1) or "Recent turns: Q")
        self.assertTrue(res["ok"])
        self.assertEqual([s["kind"] for s in seen], ["click", "click_type", "click"])
        self.assertEqual((seen[0]["x"], seen[0]["y"], seen[0]["title"]), (125, 167, "Example"))
        self.assertNotIn("hunter22", repr(seen))
        self.assertEqual((len(asked), [p.count("Recent turns: Q") for p in vlm.prompts]), (1, [1, 1, 1]))


class Conn(Page):
    """Stands in for the browser connection a run opens itself."""
    gate, ws_url = None, "fake"

    def __init__(self, *a) -> None:
        super().__init__(*a)
        self.order: list[str] = []

    def connect(self):
        self.order.append("connect")

    def close(self):
        self.order.append("close")

    def dispatch_navigate(self, url):
        self._sent("navigate")


class TestOneRunAtATime(Base):
    def test_a_stopped_run_lets_go_without_waiting_for_the_page(self) -> None:
        page = Conn("navigate")
        with mock.patch.object(live, "CdpPageClient", lambda *_a, **_k: page):
            t0 = time.monotonic()
            res = live.run_live_cdp_goal("g", TAB, vlm_client=ScriptVlm({"action": "navigate", "url": "https://example.com/a"}), cancel_event=page.cancel)
        self.assertEqual((res["status"], page.sent), ("preempted", ["navigate"]))
        self.assertLess(time.monotonic() - t0, 0.5)
        with self.assertRaises(live._Stopped):  # the connection itself was told about the stop
            page.gate()

    def test_a_replacement_waits_until_the_old_run_let_go(self) -> None:
        page, stop_old = Conn(), threading.Event()
        order = page.order
        busy = threading.Event()

        class Slow(ScriptVlm):
            def next_action(self, **k):
                goal = k["prompt_text"].splitlines()[0].removeprefix("Goal: ")
                if goal == "old":
                    busy.set()
                    time.sleep(0.25)
                order.append(goal)
                return dict(DONE if goal == "new" else CLICK)

        with mock.patch.object(live, "CdpPageClient", lambda *_a, **_k: page):
            old = threading.Thread(target=live.run_live_cdp_goal, args=("old", TAB), kwargs={"vlm_client": Slow(), "cancel_event": stop_old})
            old.start()
            self.assertTrue(busy.wait(3))
            stop_old.set()
            res = live.run_live_cdp_goal("new", TAB, vlm_client=Slow(), cancel_event=threading.Event(),
                                         recent_turns_fn=lambda: order.append("memory") or "")
            old.join(3)
        self.assertTrue(res["ok"])
        self.assertEqual((order, page.sent), (["connect", "old", "close", "connect", "memory", "new", "close"], []))


if __name__ == "__main__":
    unittest.main()
