#!/usr/bin/env python3
"""Utterance router, counted steps, spoken pace, and the recording fixes. All phrases and pages are made up."""
from __future__ import annotations

import isolate  # noqa: F401
import contextlib
import http.server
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

from blank_page import BlankPage  # noqa: E402
import oma_use_cdp_live as live  # noqa: E402
import oma_use_recorder as rec_mod  # noqa: E402
import oma_use_understand as und  # noqa: E402
import oma_use_voice as voice  # noqa: E402
from oma_use_understand import Understood  # noqa: E402
from test_skydive_stage import _headless_page  # noqa: E402

TAB = {"ws_url": "fake", "url": "https://example.com/", "title": "Example", "window_rect": (0, 0, 800, 700), "screen_label": "Left screen"}


def wait_for(cond, timeout: float = 3.0) -> bool:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if cond():
            return True
        time.sleep(0.005)
    return bool(cond())


@contextlib.contextmanager
def serve(handler):
    """A loopback server; handler(path, body) returns (status, content type, bytes)."""
    class _H(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def _go(self):
            body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
            status, kind, data = handler(self.path, body)
            self.send_response(status)
            self.send_header("Content-Type", kind)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            with contextlib.suppress(OSError):  # the client may have given up already
                self.wfile.write(data)

        do_GET = do_POST = _go

        def log_message(self, *a):
            pass

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _H)
    srv.daemon_threads = True
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        yield srv.server_port
    finally:
        srv.shutdown()
        srv.server_close()


class TestRules(unittest.TestCase):
    def test_only_stop_takes_any_number_of_repeats_but_no_other_instruction(self) -> None:
        for words in ("stop", "Okay, stop, stop, stop.", "stop " * 9, "no no wait stop", "please just stop it now", "oh okay cancel that"):
            self.assertTrue(und.only_stop(words), words)
            self.assertTrue(voice.is_stop_command(words), words)
        for words in ("", "okay so", "no wait", "wait", "stop the video", "Stockholm", "start", "don't stop", "stopwatch", "next stop"):
            self.assertFalse(und.only_stop(words), words)

    def test_only_pace(self) -> None:
        for words, want in {
            "Slower.": "slower", "okay a bit slower please": "slower", "slowly, slowly": "slower", "slow down": "slower", "speed up": "faster",
            "back to normal speed": "normal", "that’s too fast": "slower", "slower faster": "", "slowly scroll up": "", "": "", "okay": "",
        }.items():
            self.assertEqual(und.only_pace(words), want, words)

    def test_pace_levels(self) -> None:
        seen, ms = [], 0
        for _ in range(6):
            ms = und.next_pace_ms(ms, "slower")
            seen.append(ms)
        self.assertEqual(seen, [600, 1200, 2000, 2500, 2500, 2500])
        self.assertEqual([und.next_pace_ms(v, "faster") for v in (2500, 1200, 700, 600, 0)], [2000, 600, 600, 0, 0])
        self.assertEqual((und.next_pace_ms(2000, "normal", 300), und.next_pace_ms(900, "")), (300, 900))

    def test_parse_accepts_only_usable_decisions(self) -> None:
        def p(**k):
            return und.parse(json.dumps(k), "spoken  words")

        self.assertEqual(p(kind="step", count=2, goal="Go back"), Understood("step", goal="Go back", count=2))
        self.assertEqual(p(kind="step", count="x").count, 1)
        self.assertEqual(p(kind="step", count=500).count, und.MAX_COUNT)
        self.assertEqual(p(kind="task").goal, "spoken words")
        self.assertEqual(p(kind="task", goal="g", count=4, pace="slower", scope="all"), Understood("task", goal="g", pace="slower"))
        self.assertEqual((p(kind="stop", scope="all", goal="x").scope, p(kind="stop", goal="x").goal), ("all", ""))
        for bad in (p(kind="dance"), p(kind="pace"), p(kind="pace", pace="warp"), und.parse("no json", "x"), und.parse("[1]", "x")):
            self.assertIsNone(bad)

    def test_context_lines(self) -> None:
        text = und.context_text({"running": True, "active_goal": "find shoes", "last_goal": "find shoes", "unfinished": "can you", "page_title": "Shop"})
        self.assertEqual(text, "Running now: find shoes\nUnfinished, said just now: can you\nPage: Shop")
        self.assertIn("Last request (stopped): find shoes", und.context_text({"last_goal": "find shoes", "last_stopped": True}))


class TestUnderstander(unittest.TestCase):
    @staticmethod
    def _reply(obj) -> tuple[int, str, bytes]:
        return 200, "application/json", json.dumps({"choices": [{"message": {"content": json.dumps(obj)}}]}).encode()

    def test_one_small_text_request(self) -> None:
        seen = []

        def handler(path, body):
            seen.append((path, json.loads(body)))
            return self._reply({"kind": "step", "count": 1, "goal": "Next"})

        with serve(handler) as port:
            ask = und.Understander(f"http://127.0.0.1:{port}/v1", "m")
            got = [ask("okay so next", {"running": False}), ask("next", {})]
        self.assertEqual([(g.kind, g.count, g.source) for g in got], [("step", 1, "model")] * 2)
        self.assertGreater(got[0].ms, 0)
        path, body = seen[0]
        self.assertEqual((path, len(seen)), ("/v1/chat/completions", 2))
        self.assertNotIn("response_format", body)
        self.assertEqual(body["chat_template_kwargs"], {"enable_thinking": False})
        self.assertTrue(all(isinstance(m["content"], str) for m in body["messages"]))
        self.assertIn("New words: okay so next", body["messages"][-1]["content"])

    def test_slow_or_dead_model_gives_none_and_is_not_asked_again_at_once(self) -> None:
        calls = []

        def slow(path, body):
            calls.append(1)
            time.sleep(0.6)
            return self._reply({"kind": "ignore"})

        with serve(slow) as port:
            ask = und.Understander(f"http://127.0.0.1:{port}", "m", timeout_s=0.15)
            t0 = time.monotonic()
            self.assertIsNone(ask("hello there", {}))
            self.assertLess(time.monotonic() - t0, 0.45)
            self.assertIn("Timeout", ask.last_error)
            t0 = time.monotonic()
            self.assertIsNone(ask("hello there", {}))
            self.assertLess(time.monotonic() - t0, 0.05)
            self.assertEqual(len(calls), 1)
            ask._down_until = 0.0
            ask.timeout_s = 2.0
            self.assertEqual(ask("hello there", {}).kind, "ignore")

    def test_a_connection_the_server_closed_is_opened_again(self) -> None:
        with serve(lambda path, body: self._reply({"kind": "ignore"})) as port:
            ask = und.Understander(f"http://127.0.0.1:{port}", "m")
            self.assertEqual(ask("a", {}).kind, "ignore")
            ask._conn.sock.shutdown(2)  # what an idle timeout on the server looks like from here
            self.assertEqual((ask("a", {}) or Understood("none")).kind, "ignore")

    def test_unusable_reply_does_not_start_the_cooldown(self) -> None:
        replies = ["sorry", "sorry", '{"kind":"ignore"}']
        ask = und.Understander("http://x", "m", post=lambda body: replies.pop(0))
        self.assertIsNone(ask("a", {}))  # asked twice, not three times
        self.assertEqual(ask("a", {}).kind, "ignore")

    def test_an_unusable_reply_is_asked_again_only_while_there_is_time(self) -> None:
        replies = ["## An essay", '{"kind":"ignore"}']
        ask = und.Understander("http://x", "m", post=lambda body: replies.pop(0))
        self.assertEqual((ask("a", {}).kind, ask.last_error), ("ignore", ""))
        asked = []

        def no_json_mode(body):
            asked.append("response_format" in body)
            if asked[-1]:
                raise RuntimeError("HTTP 400")
            return "## An essay" if len(asked) == 1 else '{"kind":"ignore"}'
        ask = und.Understander("http://x", "m", post=no_json_mode)
        self.assertEqual((ask("a", {}).kind, asked), ("ignore", [False, True, False]))  # only the second try is held to JSON
        asked = []
        late = und.Understander("http://x", "m", timeout_s=0.1, post=lambda body: (asked.append(1), time.sleep(0.07), "no")[2])
        self.assertIsNone(late("a", {}))
        self.assertEqual(len(asked), 1)


class TestPhone(unittest.TestCase):
    """The same router for a phone: a lane beside the kind, and nothing different for the desktop."""

    def reply(self, **k):
        return json.dumps({"kind": "task", "goal": "g", "count": 1, "pace": "", "scope": "", **k})

    def test_a_lane_is_read_only_on_a_phone(self) -> None:
        self.assertEqual(und.parse(self.reply(lane="phone_bg"), "x").lane, "")
        for lane in und.LANES:
            self.assertEqual(und.parse(self.reply(lane=lane), "x", phone=True).lane, lane)
        for bad in ("", "swarm", None):
            self.assertIsNone(und.parse(self.reply(lane=bad), "x", phone=True))
        self.assertEqual(und.parse(self.reply(kind="stop", lane="ask"), "x", phone=True).lane, "")

    def test_a_step_is_only_in_the_app_on_the_screen(self) -> None:
        self.assertEqual([(g.kind, g.count) for lane in ("phone_live", "phone_bg") for g in [und.parse(self.reply(kind="step", count=2, lane=lane), "x", phone=True)]], [("step", 2), ("task", 0)])

    def test_the_context_decides_which_instructions_are_sent(self) -> None:
        sent = []

        def answer(path, body):
            sent.append(json.loads(body)["messages"])
            return 200, "application/json", json.dumps({"choices": [{"message": {"content": self.reply(lane="remote")}}]}).encode()
        with serve(answer) as port:
            u = und.Understander(f"http://127.0.0.1:{port}/v1", "m", timeout_s=3)
            desk = u("look it up", {})
            phone = u("look it up", {"surface": "android", "current_app": "com.example.notes", "available_targets": ["phone_live"]})
            every = u("look it up", {"surface": "android"})
        self.assertEqual([m[0]["content"] for m in sent], [und.SYSTEM_PROMPT, und.PHONE_PROMPT, und.PHONE_PROMPT])
        self.assertNotIn("App on the screen", sent[0][1]["content"])
        self.assertIn("App on the screen: com.example.notes", sent[1][1]["content"])
        self.assertEqual([(g.lane, g.reachable) for g in (desk, phone, every)], [("", True), ("remote", False), ("remote", True)])

    def test_rules_without_a_model(self) -> None:
        for said, lane in (("compare laptops on my work computer", "remote"), ("okay, what does this mean", "ask"), ("summarize this", "ask"), ("open the second one", "phone_live"), ("turn on my mac address filter", "phone_live")):
            self.assertEqual(und.phone_fallback(said).lane, lane, said)
        self.assertFalse(und.phone_fallback("do it on my pc", ["phone_live"]).reachable)
        self.assertTrue(und.phone_fallback("what is this", []).reachable)


class Rig:
    """A live-mode controller with a scripted router and a run that lasts until finish() or a cancel."""

    def __init__(self, meanings: dict, *, model: bool = True, step_delay_ms: int = 0) -> None:
        self.runs: list[dict] = []
        self.threads: list[threading.Thread] = []
        self.asked: list[tuple[str, dict]] = []
        self.named: list[str] = []
        self.events: list[dict] = []
        self.release = threading.Event()
        self.result = {"ok": True, "status": "done"}

        def ask(text, ctx):
            self.asked.append((text, ctx))
            return meanings.get(text)

        def run(**kw):
            self.runs.append(kw)
            self.threads.append(threading.current_thread())
            while not self.release.is_set() and not kw["cancel_event"].is_set():
                time.sleep(0.003)
            return dict(self.result)

        def find(goal, **_):
            self.named.append(goal)
            return TAB

        self.ctrl = voice.VoiceController(
            cfg=voice.VoiceConfig(annotate=False, pointer_aware=False, step_delay_ms=step_delay_ms), mode="live",
            rpc_fn=lambda m, p=None: {"ok": True}, asr_client=mock.Mock(), on_event=self.events.append,
            live_run_fn=run, find_tab_fn=find, understand_fn=ask if model else None,
        )

    def close(self) -> None:
        self.ctrl.handle_stop()
        self.release.set()
        for t in self.threads:
            t.join(3)

    def say(self, text: str) -> dict:
        return self.ctrl.handle_utterance(text)

    def goals(self) -> list[str]:
        return [r["goal"] for r in self.runs]


class TestVoiceRouting(unittest.TestCase):
    def rig(self, *a, **k) -> Rig:
        r = Rig(*a, **k)
        self.addCleanup(r.close)
        return r

    def test_filler_and_unfinished_sentences_never_start_or_disturb_a_run(self) -> None:
        r = self.rig({"Okay, so": Understood("ignore"), "can you find me": Understood("wait"), "find shoes": Understood("task", goal="Find shoes"),
                      "a red coat": Understood("task", goal="Find me a red coat")})
        self.assertEqual([r.say(t)["kind"] for t in ("Okay, so", "can you find me")], ["ignore", "wait"])
        self.assertEqual(r.runs, [])
        r.say("a red coat")
        self.assertEqual(r.asked[-1][1]["unfinished"], "can you find me")
        self.assertTrue(wait_for(lambda: r.goals() == ["Find me a red coat"]))
        r.say("Okay, so")
        self.assertEqual(r.asked[-1][1]["unfinished"], "")
        self.assertFalse(r.runs[0]["cancel_event"].is_set())

    def test_step_carries_its_count_and_a_task_does_not(self) -> None:
        r = self.rig({"go back twice": Understood("step", goal="Go back twice", count=2), "last slide": Understood("task", goal="Go to the last slide")})
        r.say("go back twice")
        r.say("last slide")
        self.assertTrue(wait_for(lambda: len(r.runs) == 2))
        self.assertEqual([x.get("step_count") for x in r.runs], [2, None])

    def test_replace_cancels_and_uses_the_resolved_goal(self) -> None:
        r = self.rig({"blue shirt": Understood("task", goal="Click the blue shirt"), "no, on my GitHub the red one": Understood("replace", goal="Click the red shirt")})
        r.say("blue shirt")
        self.assertTrue(wait_for(lambda: len(r.runs) == 1))
        r.say("no, on my GitHub the red one")
        self.assertTrue(wait_for(lambda: len(r.runs) == 2))
        self.assertTrue(r.runs[0]["cancel_event"].is_set())
        self.assertEqual(r.goals()[1], "Click the red shirt")
        ctx = r.asked[1][1]
        self.assertEqual((ctx["running"], ctx["active_goal"], ctx["page_title"]), (True, "Click the blue shirt", "Example"))
        self.assertIn("GitHub", r.named[1])  # the window it named still picks the tab

    def test_queue_waits_for_the_run_and_is_dropped_by_stop_failure_or_a_new_request(self) -> None:
        said = {"first": Understood("task", goal="First"), "then second": Understood("queue", goal="Second"), "other": Understood("replace", goal="Other")}
        r = self.rig(said)
        r.say("first")
        self.assertEqual(r.say("then second")["kind"], "queued")
        time.sleep(0.05)
        self.assertEqual(r.goals(), ["First"])
        self.assertFalse(r.runs[0]["cancel_event"].is_set())
        r.release.set()
        self.assertTrue(wait_for(lambda: r.goals() == ["First", "Second"]))
        self.assertEqual(len(r.asked), 2)  # not asked again when it starts
        self.assertFalse(next(e for e in reversed(r.events) if e["event"] == "voice.dispatch")["steered"])

        for how in ("stop", "fail", "other"):
            with self.subTest(how):
                r = self.rig(said)
                r.say("first")
                self.assertTrue(wait_for(lambda: len(r.runs) == 1))
                r.say("then second")
                if how == "fail":
                    r.result = {"ok": False, "status": "max_steps"}
                    r.release.set()
                    self.assertTrue(wait_for(lambda: any(e["event"] == "voice.queue_cleared" for e in r.events)))
                else:
                    r.say(how)
                    self.assertFalse(r.ctrl._queued)
                    r.release.set()
                time.sleep(0.08)
                self.assertNotIn("Second", r.goals())

    def test_queue_with_nothing_running_starts_now(self) -> None:
        r = self.rig({"then second": Understood("queue", goal="Second")})
        self.assertEqual(r.say("then second")["kind"], "run")
        self.assertTrue(wait_for(lambda: r.goals() == ["Second"]))

    def test_pace_changes_the_running_job_without_restarting_it(self) -> None:
        r = self.rig({"browse": Understood("task", goal="Browse"), "too quick for me": Understood("pace", pace="slower"),
                      "now slowly go right": Understood("step", goal="Go right", count=1, pace="slower"),
                      "home": Understood("task", goal="Home", pace="normal")})
        r.say("browse")
        self.assertTrue(wait_for(lambda: len(r.runs) == 1))
        delay = r.runs[0]["step_delay_fn"]
        self.assertEqual(delay(), 0)
        self.assertEqual(r.say("Slower.")["kind"], "pace")
        self.assertEqual((delay(), len(r.asked)), (600, 1))  # a bare pace word does not wait for the model
        r.say("too quick for me")
        self.assertEqual(delay(), 1200)
        self.assertFalse(r.runs[0]["cancel_event"].is_set())
        r.say("now slowly go right")
        self.assertEqual(delay(), 2000)
        r.say("home")
        self.assertEqual(delay(), 2000)  # "normal" beside another request is the model's default, not a wish
        r.say("normal speed")
        self.assertEqual(delay(), 0)
        self.assertEqual([(e["from_ms"], e["to_ms"]) for e in r.events if e["event"] == "voice.pace"],
                         [(0, 600), (600, 1200), (1200, 2000), (2000, 0)])

    def test_pace_is_in_the_status_and_the_session_trace(self) -> None:
        r = self.rig({"browse": Understood("task", goal="Browse")}, step_delay_ms=600)
        bar: list = []
        r.ctrl._sync_bar = lambda section, patch: bar.append((section, patch))
        with tempfile.TemporaryDirectory() as td:
            rec = rec_mod.LiveSessionRecorder(root_dir=td, record_video=False)
            rec.start()
            rec_mod.set_active_recorder(rec)
            self.addCleanup(rec_mod.set_active_recorder, None)
            r.say("browse")
            self.assertTrue(wait_for(lambda: len(r.runs) == 1))
            r.runs[0]["on_phase"]("thinking")
            self.assertTrue(bar[-1][1]["status"].startswith("Thinking · slowed 0.6 s · "))
            r.say("slower")
            self.assertIn(("live", {"status": "Pace: 1.2 s between actions"}), bar)
            with open(rec.trace_path, encoding="utf-8") as fh:
                trace = [json.loads(line) for line in fh]
            rec.stop()
        self.assertEqual([(e["pace"], e["to_ms"]) for e in trace if e["event"] == "voice.pace"], [("slower", 1200)])
        self.assertEqual([e["kind"] for e in trace if e["event"] == "voice.understand"], ["task", "pace"])

    def test_clear_stop_skips_the_model_and_a_stop_about_the_page_does_not(self) -> None:
        r = self.rig({"browse": Understood("task", goal="Browse"), "stop the video": Understood("step", goal="Stop the video", count=1),
                      "whoa hang on": Understood("stop")})
        r.say("browse")
        self.assertTrue(wait_for(lambda: len(r.runs) == 1))
        self.assertEqual(r.say("okay, stop, stop, stop, stop")["kind"], "stop")
        self.assertEqual((len(r.asked), r.runs[0]["cancel_event"].is_set()), (1, True))
        self.assertEqual([r.say(t)["kind"] for t in ("never mind", "stop everything", "pause it")], ["stop"] * 3)
        self.assertEqual(len(r.asked), 1)
        self.assertTrue(wait_for(lambda: not r.ctrl._active_thread.is_alive()))
        self.assertEqual(r.say("stop the video")["kind"], "run")
        self.assertTrue(r.asked[-1][1]["last_stopped"])
        self.assertTrue(wait_for(lambda: len(r.runs) == 2))
        self.assertEqual(r.say("whoa hang on")["kind"], "stop")
        self.assertTrue(r.runs[1]["cancel_event"].is_set())

    def test_without_an_answer_the_old_rules_still_work(self) -> None:
        for model in (True, False):
            with self.subTest(model=model):
                r = self.rig({}, model=model)
                self.assertEqual(r.say("Okay")["kind"], "ignored_filler")
                self.assertEqual(r.say("find shoes")["kind"], "run")
                self.assertTrue(wait_for(lambda: r.goals() == ["find shoes"]))
                self.assertEqual(r.say("stop the run")["kind"], "stop")
                self.assertTrue(r.runs[0]["cancel_event"].is_set())

    def test_config_values(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            path = os.path.join(td, "c.toml")
            for body, want in (("", (0, True, 224)), ('[voice]\nstep_delay_ms = 9000\nunderstand = false\n[vlm]\nlive_max_tokens = 300\n', (2500, False, 300))):
                with open(path, "w", encoding="utf-8") as fh:
                    fh.write(body)
                clean = {k: v for k, v in os.environ.items() if not k.startswith("OMA_USE_")}
                with mock.patch.dict(os.environ, clean, clear=True):
                    cfg = voice.load_voice_config(path)
                    vlm = voice.load_vlm_config(path)
                self.assertEqual((cfg.step_delay_ms, cfg.understand, vlm.live_max_tokens), want)


class FakeCdp(BlankPage):
    def __init__(self) -> None:
        self.at: list[float] = []

    def page_map(self):
        return {"url": "https://example.com/", "title": "Example", "vw": 800, "vh": 600, "visible": [], "offscreen": []}

    def screenshot_jpeg(self, max_width=1024, quality=70):
        return b"\xff\xd8\xff\xd9", 800, 600

    def dispatch_click(self, *_, **__):
        self.at.append(time.monotonic())


class ScriptVlm:
    def __init__(self, *acts) -> None:
        self.acts, self.prompts = list(acts), []

    def next_action(self, **k):
        self.prompts.append(k["prompt_text"])
        return dict(self.acts.pop(0) if len(self.acts) > 1 else self.acts[0])


CLICK = {"action": "click", "x": 100, "y": 100, "why": "next"}
DONE = {"action": "done", "summary": "ok"}


class TestCountedStepsAndPace(unittest.TestCase):
    def run_goal(self, *acts, **kw):
        cdp, vlm = FakeCdp(), ScriptVlm(*acts)
        res = live.run_live_cdp_goal("Next", TAB, vlm_client=vlm, cdp_client=cdp, **{"max_steps": 6, **kw})
        return res, cdp, vlm

    def test_runs_exactly_n_actions(self) -> None:
        for n in (1, 2, 3):
            res, cdp, vlm = self.run_goal(CLICK, step_count=n)
            self.assertEqual((res["status"], res["ok"], len(cdp.at), len(vlm.prompts)), ("done", True, n, n))
        self.assertIn("(time 3 of 3)", vlm.prompts[-1])
        self.assertEqual(len(self.run_goal(CLICK)[1].at), 6)  # an open-ended goal is not limited
        self.assertNotIn("exactly ONE", self.run_goal(CLICK)[2].prompts[0])

    def test_early_done_is_questioned_once_then_believed(self) -> None:
        res, cdp, vlm = self.run_goal(CLICK, DONE, CLICK, step_count=2)
        self.assertEqual((res["status"], len(cdp.at)), ("done", 2))
        self.assertIn("1 of 2 actions", vlm.prompts[2])
        res, cdp, vlm = self.run_goal(DONE, step_count=1)
        self.assertEqual((res["status"], len(cdp.at), len(vlm.prompts)), ("done", 0, 2))

    def test_actions_that_never_went_out_do_not_count(self) -> None:
        res, cdp, _ = self.run_goal({**CLICK, "_bad_xy": True}, {"action": "wait", "seconds": 0.5}, CLICK, step_count=1)
        self.assertEqual((res["status"], len(cdp.at)), ("done", 1))

    def test_back_without_history_leaves_the_turn_to_another_control(self) -> None:
        cdp = FakeCdp()
        cdp.dispatch_key = lambda combo: False
        vlm = ScriptVlm({"action": "back"}, CLICK)
        cdp.connect = cdp.close = lambda: None
        with mock.patch.object(live, "CdpPageClient", lambda ws: cdp):
            res = live.run_live_cdp_goal("Go back", TAB, vlm_client=vlm, step_count=1, max_steps=6)
        self.assertEqual((res["status"], len(cdp.at), len(vlm.prompts)), ("done", 1, 2))
        self.assertIn("no browser back history", vlm.prompts[1])

    def test_pause_between_actions_but_not_after_the_last(self) -> None:
        t0 = time.monotonic()
        _, cdp, _ = self.run_goal(CLICK, step_count=2, step_delay_fn=lambda: 300)
        self.assertGreaterEqual(cdp.at[1] - cdp.at[0], 0.29)
        self.assertLess(time.monotonic() - t0, 0.58)

    def test_stop_and_faster_cut_a_pause_short(self) -> None:
        cancel, out = threading.Event(), {}

        def go():
            out["res"], out["cdp"], _ = self.run_goal(CLICK, cancel_event=cancel, step_delay_fn=lambda: 2500)
            out["end"] = time.monotonic()

        t = threading.Thread(target=go)
        t.start()
        time.sleep(0.4)
        said = time.monotonic()
        cancel.set()
        t.join(3)
        self.assertLess(out["end"] - said, 0.1)
        self.assertEqual((out["res"]["status"], len(out["cdp"].at)), ("preempted", 1))

        for with_event in (True, False):
            t0 = time.monotonic()
            _, cdp, _ = self.run_goal(CLICK, step_count=2, cancel_event=threading.Event() if with_event else None,
                                      step_delay_fn=lambda: 2500 if time.monotonic() - t0 < 0.3 else 0)
            self.assertLess(cdp.at[1] - cdp.at[0], 0.6)

    def test_cut_off_reply_is_asked_again_with_more_room(self) -> None:
        for reason, room in (("length", 768), ("stop", 224)):
            bodies = []

            def chat(client, body):
                bodies.append(body)
                text = '{"action":"navigate","url":"https://example.com/?q=%7B' if len(bodies) == 1 else '{"action":"navigate","url":"https://example.com/"}'
                return {"choices": [{"message": {"content": text}, "finish_reason": reason if len(bodies) == 1 else "stop"}]}, 1.0

            vlm = live.LiveCuaVlmClient("http://127.0.0.1:9", "m", max_tokens=224)
            with mock.patch.object(live.LiveCuaVlmClient, "_post_chat", chat):
                self.assertEqual(vlm.next_action("Goal", b"x", 800, 600)["url"], "https://example.com/")
            self.assertEqual([b["max_tokens"] for b in bodies], [224, room])
            self.assertEqual("too long" in bodies[1]["messages"][-1]["content"], reason == "length")

    def test_live_run_uses_the_configured_room(self) -> None:
        made = {}

        class Client(live.LiveCuaVlmClient):
            def __init__(self, **kw):
                made.update(kw)
                raise RuntimeError("seen")

        env = {"OMA_USE_CONFIG": "/nonexistent", "OMA_USE_LIVE_VLM_URL": "http://127.0.0.1:9", "OMA_USE_LIVE_VLM_MODEL": "m"}
        for extra, want in (({}, 384), ({"OMA_USE_LIVE_MAX_TOKENS": "400"}, 400)):  # compact replies may chain actions, so 224 is too little there
            with mock.patch.dict(os.environ, {**env, **extra}), mock.patch.object(live, "LiveCuaVlmClient", Client), self.assertRaises(RuntimeError):
                live.run_live_cdp_goal("x", TAB, cdp_client=FakeCdp())
            self.assertEqual(made["max_tokens"], want)


class TestRecording(unittest.TestCase):
    MONS = [{"name": "A", "focused": True, "activeWorkspace": {"id": 2}}, {"name": "B", "focused": False, "activeWorkspace": {"id": 18}}]

    def hypr(self, clients, mons=None):
        def out(cmd, **_):
            return json.dumps((mons or self.MONS) if cmd[1] == "monitors" else clients)
        return mock.patch.object(rec_mod.subprocess, "check_output", out)

    @staticmethod
    def win(cls, ws, used, address="0x1"):
        return {"class": cls, "workspace": {"id": ws}, "focusHistoryID": used, "address": address}

    def test_picks_the_browser_window_used_last_not_the_first_listed(self) -> None:
        for clients, want in (
            ([self.win("brave-x.com__-Default", 2, 1), self.win("brave-browser", 18, 5)], "B"),  # the real layout that went wrong
            ([self.win("brave-browser", 2, 7), self.win("chromium", 18, 3)], "B"),
            ([self.win("brave-x.com__-Default", 18, 4), self.win("foot", 2, 0)], "B"),
            ([self.win("brave-browser", 5, 1), self.win("foot", 18, 0)], "A"),  # not on screen: focused monitor
            ([], "A"),
        ):
            with self.hypr(clients):
                self.assertEqual(rec_mod._pick_record_monitor(), want)

    def test_recording_follows_the_driven_window_and_never_restarts_after_a_secret(self) -> None:
        from test_skydive_stage import TestZeroSeatLiveCdp as Stage

        clients = [self.win("brave-browser", 18, 3, "0xb"), self.win("foot", 2, 0, "0xa")]
        with tempfile.TemporaryDirectory() as td, Stage._fake_wf_recorder(td), self.hypr(clients):
            with mock.patch.object(rec_mod, "_pick_record_monitor", lambda: "A"):
                rec = Stage._started_recorder(td)
            self.addCleanup(rec.stop)
            first = rec._video_proc
            for same in (None, {}, {"address": "0xa"}, {"address": "0xgone"}):
                self.assertFalse(rec.follow_window(same))
            self.assertIs(rec._video_proc, first)
            self.assertTrue(rec.follow_window({"address": "0xb"}))
            self.assertEqual((first.returncode, rec._video_monitor), (0, "B"))
            self.assertIn("B", rec._video_proc.args)
            self.assertTrue(wait_for(lambda: os.path.exists(os.path.join(rec.session_dir, "session-2.mp4"))))
            self.assertTrue(rec.pause_video_sensitive("secret_field_visible"))
            self.assertFalse(rec.follow_window({"address": "0xa"}))
            self.assertIsNone(rec._video_proc)
            summary = rec.stop()
            self.assertEqual([os.path.basename(p) for p in summary["video_parts"]], ["session.mp4", "session-2.mp4"])

    def test_secret_seen_while_moving_keeps_the_video_off(self) -> None:
        from test_skydive_stage import TestZeroSeatLiveCdp as Stage

        with tempfile.TemporaryDirectory() as td, Stage._fake_wf_recorder(td), self.hypr([self.win("brave-browser", 18, 3, "0xb")]):
            rec = Stage._started_recorder(td)
            self.addCleanup(rec.stop)
            real = rec._stop_video

            def stop_then_secret(proc):
                real(proc)
                rec._stop_video = real
                self.assertTrue(rec.pause_video_sensitive("secret_field_visible"))

            rec._stop_video = stop_then_secret
            self.assertFalse(rec.follow_window({"address": "0xb"}))
            self.assertIsNone(rec._video_proc)

    def test_autofill_tricks_on_search_boxes_are_not_secrets_but_real_ones_are(self) -> None:
        plain = [
            '<input autocomplete=new-password placeholder="Address, neighborhood, city, ZIP">',
            '<input autocomplete=new-password role=combobox aria-label="Where to?">',
            '<input autocomplete=one-time-code type=search>',
            '<label>Zip code <input autocomplete=new-password></label>',
        ]
        secret = [
            "<input type=password placeholder='Search city'>",
            "<input autocomplete=current-password placeholder='Search city'>",
            "<input autocomplete=new-password>",
            "<input autocomplete=new-password placeholder='Find a new password'>",
            "<input autocomplete=new-password name=newPasswd role=combobox>",
            "<input autocomplete=one-time-code>",
            "<input autocomplete=one-time-code role=combobox aria-label='Verification code'>",
            "<input autocomplete=one-time-code placeholder='6-digit code'>",
            "<input autocomplete=cc-number placeholder='Search'>",
            "<label>Card PIN, city branch <input autocomplete=new-password></label>",
        ]

        def page(title, items):
            return f"<!doctype html><title>{title}</title><body>" + "".join(f"<div style='height:40px'>{i}</div>" for i in items)

        pages = {"/plain": page("Homes", plain), "/secret": page("Homes", secret), "/login": page("Homes", plain),
                 "/toggle": page("Homes", ["<input id=p type=password placeholder='Search'>"])}
        with serve(lambda path, body: (200, "text/html", pages.get(path, "").encode())) as port, \
                tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td, _headless_page(self, td, f"http://127.0.0.1:{port}/plain") as (cdp, _):
            def go(path):
                cdp.dispatch_navigate(f"http://127.0.0.1:{port}{path}")
                self.assertTrue(wait_for(lambda: cdp.eval_js("location.pathname + document.readyState") == path + "complete", 5))

            pmap = cdp.page_map()
            self.assertEqual((pmap["pwRects"], pmap["pwWhy"], cdp.secret_rects()), ([], [], []))
            self.assertNotIn("password", {v["role"] for v in pmap["visible"]})
            self.assertIsNotNone(cdp.page_text())  # the "what changed" notes work again
            go("/secret")
            pmap = cdp.page_map()
            self.assertEqual((len(pmap["pwRects"]), len(cdp.secret_rects())), (len(secret), len(secret)))
            self.assertIn("type=password", pmap["pwWhy"][0])
            go("/login")  # same boxes on a sign-in page: stay careful
            self.assertEqual(len(cdp.secret_rects()), len(plain))
            go("/toggle")
            self.assertEqual(len(cdp.secret_rects()), 1)
            cdp.eval_js("p.type = 'text'; p.autocomplete = 'new-password'")
            self.assertEqual(len(cdp.secret_rects()), 1)

    def test_unseen_sign_in_frames_do_not_count_but_visible_ones_do(self) -> None:
        def frame(name, style):
            return f"<iframe id={name} src='http://localhost:PORT/pw' style='position:absolute;left:20px;width:300px;height:60px;border:0;{style}'></iframe>"

        shown = "<iframe src='http://localhost:PORT/plain' style='position:absolute;left:400px;top:10px;width:200px;height:60px;border:0'></iframe>"
        home = "<!doctype html><title>Homes</title><body style='height:4000px'>" + shown + frame("low", "top:3000px") + frame("left", "top:100px;left:-900px") \
            + frame("gone", "top:200px;visibility:hidden") + "<div style='opacity:0'>" + frame("clear", "top:300px") + "</div>" + frame("tiny", "top:400px;width:4px;height:4px")
        pages = {"/": home, "/pw": "<input type=password>", "/plain": "<p>hello"}
        with serve(lambda path, body: (200, "text/html", pages.get(path, "").replace("PORT", str(ports[0])).encode())) as port, \
                tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
            ports = [port]
            with _headless_page(self, td, f"http://127.0.0.1:{port}/", "--site-per-process") as (cdp, _):
                self.assertEqual((cdp.secret_rects(), cdp.page_map()["pwRects"]), ([], []))
                for name, style, top in (("low", "top", "120px"), ("gone", "visibility", "visible")):
                    cdp.eval_js(f"document.getElementById('{name}').style.{style} = '{top}'")
                    with self.subTest(name):
                        self.assertTrue(wait_for(lambda: len(cdp.secret_rects()) == (1 if name == "low" else 2)))
                        self.assertEqual(len(cdp.page_map()["pwRects"]), 1 if name == "low" else 2)


if __name__ == "__main__":
    unittest.main()
