#!/usr/bin/env python3
"""A head start for voice: sound from before the onset, the page read while someone talks, and the words worked out in a pause."""
from __future__ import annotations

import isolate  # noqa: F401
import array
import os
import re
import sys
import tempfile
import threading
import time
import unittest
import urllib.parse
import urllib.request
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import bench_speed as bench  # noqa: E402
import oma_use_cdp_live as live  # noqa: E402
import oma_use_telemetry as telemetry  # noqa: E402
import oma_use_understand as understand  # noqa: E402
import oma_use_voice as voice  # noqa: E402
from test_skydive_stage import _headless_page  # noqa: E402

WAV_HEAD = 44


def tone(level: int) -> bytes:
    return array.array("h", [level if i % 2 else -level for i in range(voice.FRAME_SAMPLES)]).tobytes()


def until(cond, timeout: float = 3.0) -> bool:
    end = time.monotonic() + timeout
    while not cond() and time.monotonic() < end:
        time.sleep(0.003)
    return bool(cond())


class PreRoll(unittest.TestCase):
    def heard(self, vad, *parts) -> list[bytes]:
        return [w[WAV_HEAD:] for level, count in parts for w in [vad.feed(tone(level)) for _ in range(count)] if w]

    def test_the_soft_start_is_kept_for_as_long_as_configured(self) -> None:
        for ms, soft in ((0, 0), (200, 9), (500, 24)):  # the last frame of the pre-roll is the onset itself
            with self.subTest(ms):
                got, = self.heard(voice.EnergyVAD(pre_roll_ms=ms), (0, 40), (300, 40), (6000, 20), (0, 40))
                self.assertEqual(got.count(tone(300)), soft)
                self.assertEqual(got.count(tone(6000)), 20)

    def test_quiet_before_speech_changes_neither_the_noise_floor_nor_what_counts_as_speech(self) -> None:
        seen = []
        for ms in (0, 500):
            vad = voice.EnergyVAD(pre_roll_ms=ms)
            row = []
            for level, count in ((90, 60), (6000, 11), (90, 1)):
                for _ in range(count):
                    vad.feed(tone(level))
                    row.append((vad._noise_floor, vad.is_speaking, vad.speech_ms, vad.pause_ms))
            self.assertIsNone(vad.peek_wav(240))  # 220 ms of speech; the 500 ms before it do not make it 720
            seen.append(row)
        self.assertEqual(seen[0], seen[1])

    def test_pre_roll_does_not_shorten_the_longest_utterance(self) -> None:
        for ms in (0, 500):
            got = self.heard(voice.EnergyVAD(pre_roll_ms=ms, max_utterance_s=2.0), (0, 40), (6000, 100))
            self.assertEqual([g.count(tone(6000)) for g in got], [100])

    def test_words_that_follow_at_once_keep_their_start_and_repeat_nothing(self) -> None:
        vad = voice.EnergyVAD(silence_ms=200)
        first, second = self.heard(vad, (0, 40), (6000, 20), (301, 5), (300, 10), (7000, 20), (0, 40))
        self.assertEqual((first.count(tone(6000)), second.count(tone(7000))), (20, 20))
        self.assertEqual((second.count(tone(6000)), second.count(tone(301)), second.count(tone(300))), (0, 0, 10))
        vad.reset()  # muted: nothing from before is kept
        third, = self.heard(vad, (7000, 20), (0, 40))
        self.assertEqual(len(third), len(tone(0)) * 30)

    def test_settings(self) -> None:
        with tempfile.NamedTemporaryFile("w", suffix=".toml") as fh:
            fh.write("[voice]\npre_roll_ms = 320\nspeculative = false\n")
            fh.flush()
            cfg = voice.load_voice_config(fh.name)
            self.assertEqual((cfg.pre_roll_ms, cfg.speculative), (320, False))
            with mock.patch.dict(os.environ, OMA_USE_PRE_ROLL_MS="99999", OMA_USE_SPECULATIVE="1"):
                cfg = voice.load_voice_config(fh.name)
                self.assertEqual((cfg.pre_roll_ms, cfg.speculative), (2000, True))
        cfg = voice.load_voice_config("/nonexistent")
        self.assertEqual((cfg.pre_roll_ms, cfg.speculative), (500, True))
        ctrl = voice.VoiceController(voice.VoiceConfig(pre_roll_ms=320), rpc_fn=lambda *a: {}, run_fn=lambda **k: {})
        self.assertEqual(ctrl.make_vad()._pre_roll.maxlen, 16)


class Meaning:
    """A stand-in for the text model that keeps what it was asked."""

    def __init__(self, delay: float = 0.05) -> None:
        self.delay, self.asked, self.kind = delay, [], "task"
        self.answers: list = []

    def __call__(self, text, ctx):
        self.asked.append((text, ctx))
        time.sleep(self.delay)
        return self.answers.pop(0) if self.answers else understand.Understood(self.kind, goal=text)


class Guess(unittest.TestCase):
    def setUp(self) -> None:
        ctx = bench.offline()
        ctx.__enter__()
        self.addCleanup(ctx.__exit__, None, None, None)

    def rig(self, delay: float = 0.05, **cfg):
        """A live controller with a scripted ear. Its runs only keep their goal."""
        self.goals: list[str] = []
        self.model = Meaning(delay)
        self.asr = bench.FakeAsr()
        self.ctrl = voice.VoiceController(
            voice.VoiceConfig(annotate=False, pointer_aware=False, **cfg), mode="live", rpc_fn=lambda m, p=None: {"ok": True},
            asr_client=self.asr, understand_fn=self.model, find_tab_fn=lambda *a, **k: {"ws_url": "x", "title": "T", "url": "u"},
            live_run_fn=lambda **k: self.goals.append(k["goal"]) or {"ok": True, "status": "done"})
        self.vad = self.ctrl.make_vad()
        self.feed(bench.SILENCE, 30)

    def feed(self, frame, count):
        start = time.monotonic()
        for i in range(count):
            res = self.ctrl.process_frame(self.vad, frame, async_run=False)
            if res is not None:
                return res
            time.sleep(max(0.0, start + (i + 1) * bench.FRAME_S - time.monotonic()))
        return None

    def verdicts(self) -> list:
        return [e.get("guess") for e in telemetry.read_events(last=200) if e["event"] == "voice.understand"]

    def say(self, *script, speech: int = 15):
        self.asr.script = list(script)
        self.feed(bench.SPEECH, speech)
        return self.feed(bench.SILENCE, 60)

    def test_the_answer_from_the_pause_is_used_once_the_same_words_are_final(self) -> None:
        self.rig()
        res = self.say((0, "Open the cart"), (1100, "open the cart."))
        self.assertEqual((res["kind"], self.goals, len(self.model.asked)), ("run", ["Open the cart"], 1))
        self.assertEqual(self.verdicts(), ["used"])
        self.assertEqual(len(self.asr.calls), 2)  # the final words are always heard for themselves

    def test_nothing_is_done_or_stored_before_the_silence_has_run_out(self) -> None:
        self.rig(delay=0.0)
        said, last = self.ctrl._last_said, self.ctrl._active_gen
        self.asr.script = [(0, "Open the cart")]
        self.feed(bench.SPEECH, 15)
        self.assertEqual(self.model.asked, [])
        self.assertIsNone(self.feed(bench.SILENCE, 7))
        self.assertEqual(self.asr.calls, [])  # 140 ms is no pause yet
        self.assertIsNone(self.feed(bench.SILENCE, 9))
        self.assertEqual([t for t, _ in self.model.asked], ["Open the cart"])
        self.assertTrue(self.vad.is_speaking)
        self.assertEqual((self.goals, self.verdicts(), self.ctrl._last_said, self.ctrl._active_gen), ([], [], said, last))
        self.assertIsNone(self.ctrl._unfinished)

    def test_talking_on_throws_the_answer_away(self) -> None:
        self.rig(delay=0.0)
        self.model.answers = [understand.Understood("task", goal="WRONG"), understand.Understood("step", goal="Go back", count=1)]
        self.asr.script = [(0, "Open"), (1300, "Open, wait no, go back")]
        self.feed(bench.SPEECH, 15)
        self.assertIsNone(self.feed(bench.SILENCE, 14))
        self.assertEqual([t for t, _ in self.model.asked], ["Open"])
        self.assertIsNone(self.feed(bench.SPEECH, 25))
        self.assertIsNone(self.ctrl._guess)
        self.assertEqual(self.feed(bench.SILENCE, 60)["goal"], "Go back")
        self.assertEqual((self.goals, self.verdicts()), (["Go back"], ["used"]))

    def test_the_same_words_do_not_revive_an_answer_from_before_they_talked_on(self) -> None:
        self.rig(delay=0.3)  # still busy when the second pause begins, so that one gets no guess of its own
        self.asr.script = [(0, "Open the cart")]
        self.feed(bench.SPEECH, 15)
        self.feed(bench.SILENCE, 9)
        first = self.ctrl._guess
        self.feed(bench.SPEECH, 2)
        self.assertTrue(first.dropped)
        self.assertEqual(self.ctrl._judge(first, "Open the cart", first.ctx), "resumed")

    def test_other_final_words_are_asked_about_again(self) -> None:
        self.rig()
        self.model.answers = [understand.Understood("task", goal="WRONG")]
        self.say((0, "Open the card"), (1100, "Open the cart"))
        self.assertEqual((self.goals, self.verdicts()), (["Open the cart"], ["other words"]))
        self.assertEqual([t for t, _ in self.model.asked], ["Open the card", "Open the cart"])

    def test_a_change_in_the_situation_is_asked_about_again(self) -> None:
        self.rig(delay=0.0)
        self.model.answers = [understand.Understood("task", goal="WRONG")]
        self.asr.script = [(0, "Open the cart")]
        self.feed(bench.SPEECH, 15)
        self.feed(bench.SILENCE, 13)
        self.assertEqual(len(self.model.asked), 1)
        self.ctrl._last_goal = "something else"  # say, a run that was going on came to its end
        self.feed(bench.SILENCE, 60)
        self.assertEqual((self.goals, self.verdicts()), (["Open the cart"], ["other situation"]))

    def test_no_answer_or_a_late_one_falls_back_to_asking(self) -> None:
        self.rig(delay=0.0)
        self.model.answers = [None]
        self.say((0, "Open the cart"))
        self.assertEqual((self.goals, self.verdicts()), (["Open the cart"], ["no answer"]))
        guess = voice._Guess()
        guess.text = "x"
        with mock.patch.object(voice, "GUESS_WAIT_S", 0.02):
            self.assertEqual(self.ctrl._judge(guess, "X", {}), "late")

    def test_an_error_in_the_pause_costs_nothing(self) -> None:
        self.rig()
        real = self.asr.transcribe_wav
        calls = []

        def flaky(wav):
            calls.append(1)
            if len(calls) == 1:
                raise OSError("down")
            return real(wav)

        self.asr.transcribe_wav = flaky
        self.assertEqual(self.say((0, "Open the cart"))["kind"], "run")
        self.assertEqual((self.verdicts(), self.ctrl._guess_busy), (["unheard"], False))

    def test_one_question_at_a_time(self) -> None:
        self.rig()
        self.asr.delay_s = 0.5
        self.asr.script = [(0, "Open the cart")]
        for _ in range(3):
            self.feed(bench.SPEECH, 12)
            self.feed(bench.SILENCE, 10)
        self.assertLessEqual(len(self.asr.calls), 2)
        self.assertEqual(self.asr.max_in_flight, 1)

    def test_what_never_goes_to_the_model_does_not_go_there_early(self) -> None:
        for words in ("okay", "stop", "slower", ""):
            with self.subTest(words):
                self.rig(delay=0.0)
                self.say((0, words))
                self.assertEqual((self.model.asked, self.goals), ([], []))

    def test_off_means_off(self) -> None:
        for cfg in ({"speculative": False}, {"understand": False}):
            self.rig(**cfg)
            self.say((0, "Open the cart"))
            self.assertEqual((len(self.asr.calls), len(self.goals)), (1, 1))
            self.assertEqual(self.verdicts()[-1], None)
        self.assertIsNone(voice.VoiceController(voice.VoiceConfig(), mode="bg", rpc_fn=lambda *a: {}, understand_fn=Meaning(),
                                                run_fn=lambda **k: {}, live_run_fn=lambda **k: {})._guess_fn)

    def test_a_waiting_approval_is_not_guessed_at(self) -> None:
        self.rig()
        self.ctrl._gate_open = True
        self.asr.script = [(0, "approve")]
        self.feed(bench.SPEECH, 15)
        self.feed(bench.SILENCE, 14)
        self.assertEqual(self.asr.calls, [])

    def test_a_stop_and_a_discarded_utterance_drop_it(self) -> None:
        for end in ("handle_stop", "discard_utterance"):
            self.rig()
            self.ctrl._page_ahead = mock.Mock()
            guess = self.ctrl._guess = voice._Guess()
            getattr(self.ctrl, end)()
            self.assertTrue(guess.dropped)
            self.assertIsNone(self.ctrl._guess)
            self.ctrl._page_ahead.drop.assert_called()

    def test_same_words(self) -> None:
        for a, b, same in (("Open the cart.", "open the  cart", True), ("Wait, no", "wait no!", True), ("Learn C++", "learn C", False),
                           ("открой почту", "Открой почту.", True), ("открой почту", "закрой почту", False), ("設定", "検索", False),
                           ("Go to a.com", "go to acom", False), ("", "", False), ("...", "", False), ("pay 15", "pay 1.5", False)):
            self.assertEqual(voice._same_words(a, b), same, (a, b))

    def test_the_early_question_has_its_own_connection_and_failures(self) -> None:
        one = understand.Understander("http://127.0.0.1:9", "m", "k", 1.5)
        two = one.twin()
        self.assertEqual((two.base_url, two.model, two.api_key, two.timeout_s), (one.base_url, one.model, one.api_key, one.timeout_s))
        self.assertIsNot(two._lock, one._lock)
        self.assertIsNone(two("open it", {}))
        self.assertGreater(two._down_until, 0)
        self.assertEqual(one._down_until, 0)
        ctrl = voice.VoiceController(voice.VoiceConfig(), mode="live", rpc_fn=lambda *a: {}, understand_fn=one, live_run_fn=lambda **k: {})
        self.assertIsNot(ctrl._guess_fn, one)


class FakePage:
    ws_url = "ws://127.0.0.1:9/devtools/page/T"

    def __init__(self, stamp: str = "s", block: threading.Event | None = None) -> None:
        self.stamp, self.block, self.maps, self.closed = stamp, block, 0, 0

    def __call__(self, ws_url, timeout=0):
        return self

    def connect(self, watch=True): self.watch = watch
    def close(self): self.closed += 1
    def still_shows(self, stamp): return stamp == self.stamp

    def page_map(self, timeout=1.5, stamp=False):
        self.maps += 1
        if self.block is not None:
            self.block.wait(3)
        return {"url": "u", "stamp": self.stamp} if stamp else {"url": "u"}


class Ahead(unittest.TestCase):
    TAB = {"ws_url": FakePage.ws_url}

    def read(self, page, tab=TAB) -> live.PageAhead:
        ahead = live.PageAhead(page)
        self.assertTrue(ahead.start(lambda: tab))
        self.assertTrue(until(lambda: not ahead._busy))
        return ahead

    def test_it_is_given_once_while_the_tab_still_shows_it(self) -> None:
        page = FakePage()
        ahead = self.read(page)
        self.assertTrue(ahead.is_fresh(1.0))
        self.assertEqual(ahead.take(page)["url"], "u")
        self.assertIsNone(ahead.take(page))
        self.assertEqual((page.closed, page.watch), (1, False))

    def test_another_tab_a_changed_page_or_an_old_read_is_not_used(self) -> None:
        page = FakePage()
        other = FakePage()
        other.ws_url = "ws://127.0.0.1:9/devtools/page/U"
        self.assertIsNone(self.read(page).take(other))
        ahead = self.read(page)
        page.stamp = "changed"
        self.assertIsNone(ahead.take(page))
        ahead = self.read(page)
        ahead._got["at"] -= live.AHEAD_MAX_AGE_S + 0.01
        self.assertIsNone(ahead.take(page))
        self.assertFalse(self.read(FakePage(stamp="")).is_fresh(1.0))  # it was behind another tab
        page.still_shows = mock.Mock(side_effect=TimeoutError)
        self.assertIsNone(self.read(page).take(page))

    def test_one_read_at_a_time_and_a_dropped_one_leaves_nothing(self) -> None:
        go = threading.Event()
        page = FakePage(block=go)
        ahead = live.PageAhead(page)
        self.assertTrue(ahead.start(lambda: self.TAB))
        self.assertTrue(until(lambda: page.maps))
        self.assertFalse(ahead.start(lambda: self.TAB))
        ahead.drop()
        go.set()
        self.assertTrue(until(lambda: not ahead._busy))
        self.assertIsNone(ahead.take(page))
        self.assertEqual(page.maps, 1)

    def test_it_never_reads_under_a_run_and_a_run_waits_for_a_read(self) -> None:
        page = FakePage()
        with live._LIVE_CDP_RUN_LOCK:
            self.assertIsNone(self.read(page).take(page))
        self.assertEqual(page.maps, 0)
        go = threading.Event()
        page.block = go
        ahead = live.PageAhead(page)
        ahead.start(lambda: self.TAB)
        self.assertTrue(until(lambda: page.maps))
        self.assertFalse(live._LIVE_CDP_RUN_LOCK.acquire(blocking=False))
        go.set()
        self.assertTrue(live._LIVE_CDP_RUN_LOCK.acquire(timeout=2))
        live._LIVE_CDP_RUN_LOCK.release()

    def test_errors_and_no_tab_are_silent(self) -> None:
        self.assertIsNone(self.read(FakePage(), tab=None).take(FakePage()))
        ahead = live.PageAhead(FakePage())
        ahead.start(lambda: 1 / 0)
        self.assertTrue(until(lambda: not ahead._busy))
        self.assertFalse(live._LIVE_CDP_RUN_LOCK.locked())

    def test_the_controller_reads_at_the_onset_and_again_when_that_is_old_but_not_during_a_run(self) -> None:
        with bench.offline():
            ahead = mock.Mock()
            got: list[dict] = []
            picks: list[tuple] = []
            ctrl = voice.VoiceController(
                voice.VoiceConfig(annotate=False, pointer_aware=False), mode="live", rpc_fn=lambda m, p=None: {"ok": True, "m": m},
                asr_client=bench.FakeAsr(), page_ahead=ahead, live_run_fn=lambda **k: got.append(k) or {"ok": True},
                find_tab_fn=lambda goal, **k: picks.append((goal, k)) or {"ws_url": "x"})
            ctrl._asr.script = [(0, "Open the cart")]
            vad = ctrl.make_vad()

            def feed(frame, n):
                for _ in range(n):
                    if (r := ctrl.process_frame(vad, frame, async_run=False)) is not None:
                        return r

            feed(bench.SILENCE, 10)
            ahead.start.assert_not_called()
            feed(bench.SPEECH, 1)
            ahead.start.assert_called_once()
            ahead.start.call_args[0][0]()
            self.assertEqual((picks[0][0], picks[0][1]["live_state"]["m"]), ("", "state"))
            ahead.is_fresh.return_value = True
            feed(bench.SPEECH, 14)
            feed(bench.SILENCE, 12)
            ahead.start.assert_called_once()
            feed(bench.SPEECH, 1)
            ahead.is_fresh.return_value = False
            feed(bench.SILENCE, 12)
            self.assertEqual(ahead.start.call_count, 2)  # once for the pause, not for each frame of it
            self.assertEqual(feed(bench.SILENCE, 60)["kind"], "run")
            self.assertIs(got[0]["page_ahead"], ahead)

            stop = threading.Event()
            ctrl._active_thread = threading.Thread(target=stop.wait, daemon=True)
            ctrl._active_thread.start()
            feed(bench.SPEECH, 1)
            self.assertEqual(ahead.start.call_count, 2)
            stop.set()

    def test_the_first_request_already_says_what_page_is_in_front(self) -> None:
        """Else "change it from A to B" in a new session is a riddle to the text model."""
        with bench.offline():
            ahead, seen, title = mock.Mock(), [], ["Oslo to Lima | Flights"]
            ctrl = voice.VoiceController(
                voice.VoiceConfig(annotate=False, pointer_aware=False), mode="live", rpc_fn=lambda m, p=None: {"ok": True, "windows": []}, page_ahead=ahead,
                asr_client=bench.FakeAsr(), live_run_fn=lambda **k: {"ok": True}, find_tab_fn=lambda goal, **k: {"ws_url": "x", "title": title[0]},
                understand_fn=lambda text, ctx: seen.append(ctx["page_title"]))
            look = lambda: (ctrl._on_speech_onset(), ahead.start.call_args[0][0]())  # noqa: E731
            look()
            ctrl.handle_utterance("change it to Rome", async_run=False)
            title[0] = "Inbox"  # they went to another tab in between
            look()
            ctrl.handle_utterance("open the first one", async_run=False)
            ctrl._front_title = (time.monotonic() - voice.FRONT_TITLE_S - 1, "Long gone")
            ctrl.handle_utterance("and the next", async_run=False)
            self.assertEqual(seen, ["Oslo to Lima | Flights", "Inbox", "Inbox"])

    def test_looking_for_the_tab_in_front_before_a_word_is_said_is_not_logged(self) -> None:
        tab = {"webSocketDebuggerUrl": "w", "title": "T", "url": "https://example.com/"}
        with mock.patch.object(live, "_append_live_log") as log:
            self.assertEqual(live.find_live_cdp_tab("", tabs=[tab], allow_active_fallback=True)["ws_url"], "w")
            log.assert_not_called()
            live.find_live_cdp_tab("scroll", tabs=[tab], allow_active_fallback=True)
            log.assert_called_once()


class RealPage(unittest.TestCase):
    """An isolated headless Chromium: what counts as the same page."""

    HTML = ("<title>T</title><body style='margin:0'><p id=t>Hello</p><input id=i><input type=checkbox id=c aria-label=Tick>"
            "<input type=password id=p><button onclick='window.n=(window.n||0)+1'>Go</button><div id=d style='height:200px;width:300px;overflow:auto'>"
            "<div style='height:900px'><button>Inner</button></div></div><div style='height:3000px'></div>")

    def test_stamp_and_first_look(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
            path = f"{td}/a.html"
            with open(path, "w", encoding="utf-8") as fh:
                fh.write(self.HTML)
            with _headless_page(self, td, f"file://{path}") as (cdp, ws):
                self.assertNotIn("stamp", cdp.page_map())
                for change, same in (
                    ("0", True), ("document.getElementById('p').value='x'", True), ("scrollTo(0,40)", False), ("d.scrollTop=30", False),
                    ("t.textContent='Hullo'", False), ("i.value='x'", False), ("c.checked=true", False), ("document.title='U'", False),
                    ("history.pushState(0,'','#b')", False),
                ):
                    stamp = cdp.page_map(stamp=True)["stamp"]
                    cdp.eval_js(change)
                    self.assertEqual(cdp.still_shows(stamp), same, change)
                self.assertFalse(cdp.still_shows(""))

                ahead = live.PageAhead()
                tab = {"ws_url": ws, "url": f"file://{path}", "title": "T"}

                class Model:
                    def next_action(self, prompt_text, **_):
                        self.saw = prompt_text
                        return {"action": "done", "summary": "ok"}

                def run() -> tuple[str, int]:
                    model, maps, real = Model(), [], live.CdpPageClient.page_map
                    with mock.patch.object(live.CdpPageClient, "page_map", lambda c, *a, **k: maps.append(1) or real(c, *a, **k)):
                        self.assertEqual(live.run_live_cdp_goal("g", tab, vlm_client=model, max_steps=1, page_ahead=ahead)["status"], "done")
                    return re.sub(r"Elapsed: [\d.]+s", "Elapsed: -", model.saw), len(maps)  # the clock may tick between two looks

                def read() -> None:
                    ahead.start(lambda: tab)
                    self.assertTrue(until(lambda: not ahead._busy))
                    self.assertTrue(ahead.is_fresh(1.0))

                looked, maps = run()
                self.assertEqual(maps, 1)
                read()
                self.assertEqual(run(), (looked, 0))  # the model is told exactly the same, without another look
                read()
                cdp.eval_js("t.textContent='News'")
                self.assertEqual(run()[1], 1)

                stamp = cdp.page_map(stamp=True)["stamp"]
                new = urllib.request.Request(f"http://{urllib.parse.urlparse(ws).netloc}/json/new?about:blank", method="PUT")
                urllib.request.urlopen(new, timeout=5).close()
                self.assertTrue(until(cdp.is_hidden))
                self.assertFalse(cdp.still_shows(stamp))
                self.assertEqual(cdp.page_map(stamp=True)["stamp"], "")


if __name__ == "__main__":
    unittest.main()
