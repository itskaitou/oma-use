#!/usr/bin/env python3
"""Mid-utterance stop, live phase cues and perceived-latency clocks (offline fakes from bench_speed)."""
from __future__ import annotations

import isolate  # noqa: F401
import os
import sys
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import bench_speed as bench  # noqa: E402
import oma_use_telemetry as telemetry  # noqa: E402
import oma_use_voice as voice  # noqa: E402


class TestVoiceLatency(unittest.TestCase):
    def setUp(self) -> None:
        ctx = bench.offline()
        ctx.__enter__()
        self.addCleanup(ctx.__exit__, None, None, None)

    def _busy_rig(self, **kw) -> bench.Rig:
        rig = bench.Rig(clicks=1000, **kw)
        rig.say("open every result", 400)
        self.addCleanup(rig.wait_run)
        self.addCleanup(rig.ctrl._active_cancel.set)
        rig.feed(bench.SILENCE, 15)
        rig.asr.calls.clear()
        rig.asr.max_in_flight = 0
        return rig

    def _wait(self, cond, timeout: float = 3.0) -> None:
        end = time.monotonic() + timeout
        while not cond() and time.monotonic() < end:
            time.sleep(0.005)
        self.assertTrue(cond())

    def test_peek_wav_waits_for_speech_and_does_not_consume(self) -> None:
        vad = voice.EnergyVAD(silence_ms=200, min_speech_ms=100)
        self.assertIsNone(vad.peek_wav())
        for _ in range(5):
            vad.feed(bench.SILENCE)
        for _ in range(10):
            vad.feed(bench.SPEECH)
        self.assertIsNone(vad.peek_wav(220))  # 200 ms so far
        vad.feed(bench.SPEECH)
        first = vad.peek_wav(220)
        self.assertTrue(first.startswith(b"RIFF"))
        self.assertEqual(vad.peek_wav(220), first)
        out = next(w for w in (vad.feed(bench.SILENCE) for _ in range(30)) if w)
        self.assertGreater(len(out), len(first))
        self.assertEqual(vad.last_endpoint_ms, 200.0)

    def test_stop_preempts_while_still_speaking_and_only_once(self) -> None:
        rig = self._busy_rig()
        run = rig.ctrl._active_thread
        rig.asr.script = [(0, "stop")]
        self.assertIsNone(rig.feed(bench.SPEECH, 30, realtime=True))
        self.assertTrue(rig.vad.is_speaking)
        self.assertEqual([r for _, r in rig.stops], ["voice_partial_stop"])
        run.join(2.0)
        self.assertFalse(run.is_alive())
        clicks = rig.cdp.clicks
        routed = rig.feed(bench.SILENCE, 60)
        self.assertEqual((routed["kind"], routed["partial"]), ("stop", True))
        self.assertEqual(len(rig.stops), 1)  # the finished "stop" is not carried out twice
        self.assertEqual(rig.cdp.clicks, clicks)
        self.assertIs(rig.ctrl._active_thread, run)  # and starts nothing

    def test_one_early_stop_reading_is_only_a_hint(self) -> None:
        # Real case: the first 300-400 ms of "start the video" transcribe as "Stop"
        rig = self._busy_rig()
        rig.asr.script = [(0, "Stop"), (650, "Start the video")]
        rig.feed(bench.SPEECH, 60, realtime=True)
        self.assertGreaterEqual(len(rig.asr.calls), 2)
        self.assertEqual(rig.stops, [])
        self.assertTrue(rig.ctrl._active_thread.is_alive())

    def test_short_stop_acts_in_the_pause_before_the_endpoint(self) -> None:
        rig = self._busy_rig()
        rig.asr.script = [(0, "stop")]
        rig.feed(bench.SPEECH, 12, realtime=True)  # 240 ms: one probe, too little speech for a second opinion
        rig.asr.calls.clear()
        self.assertEqual(rig.stops, [])
        rig.feed(bench.SILENCE, 14, realtime=True)  # 280 ms: before the endpoint at 360
        self.assertTrue(rig.vad.is_speaking)
        self.assertEqual([r for _, r in rig.stops], ["voice_partial_stop"])
        self.assertLessEqual(len(rig.asr.calls), 2)

    def test_the_gap_inside_stock_prices_is_not_a_pause_after_stop(self) -> None:
        # Real case: "Stock" transcribes as "Stop", and the closure before "prices" is up to 180 ms of quiet
        rig = self._busy_rig()
        rig.asr.script = [(0, "Stop")]
        rig.feed(bench.SPEECH, 12, realtime=True)
        self.assertTrue(rig.asr.calls)  # it was heard as a stop
        rig.feed(bench.SILENCE, 9, realtime=True)
        rig.asr.script = [(0, "Stock prices")]
        rig.feed(bench.SPEECH, 25, realtime=True)
        self.assertEqual(rig.stops, [])
        self.assertTrue(rig.ctrl._active_thread.is_alive())

    def test_rest_of_the_sentence_after_a_partial_stop(self) -> None:
        # The tail is never split off into its own goal
        for final, kind, scope in (("stop everything", "stop", "all"), ("stop stop please stop it now", "stop", "active"),
                                   ("cancel that and open the second result", "run", None)):
            with self.subTest(final):
                rig = self._busy_rig()
                rig.asr.script = [(0, final.split()[0]), (1000, final)]
                rig.feed(bench.SPEECH, 30, realtime=True)
                self._wait(lambda: rig.stops)
                rig.ctrl._live_run_fn = lambda **k: {"ok": True, "status": "done"}
                routed = rig.feed(bench.SILENCE, 60)
                self.assertEqual((routed["kind"], routed.get("scope")), (kind, scope))
                if kind == "run":
                    self.assertIn(final, routed["goal"])

    def test_probes_are_throttled_single_flight_and_idle_when_nothing_runs(self) -> None:
        rig = self._busy_rig()
        rig.asr.script = [(0, "show me")]
        rig.asr.delay_s = 0.4
        rig.feed(bench.SPEECH, 40, realtime=True)
        self.assertLessEqual(len(rig.asr.calls), 2)
        self.assertEqual(rig.asr.max_in_flight, 1)
        self.assertEqual(rig.stops, [])

        idle = bench.Rig()
        idle.asr.script = [(0, "stop")]
        idle.feed(bench.SILENCE, 15)
        idle.feed(bench.SPEECH, 30, realtime=True)
        self.assertEqual(idle.asr.calls, [])

    def test_late_probe_cannot_stop_the_run_its_own_sentence_started(self) -> None:
        rig = self._busy_rig()
        ctrl = rig.ctrl
        rig.feed(bench.SPEECH, 1)
        stale = ctrl._utt_id
        ctrl.discard_utterance()
        rig.asr.script = [(0, "stop")]
        ctrl._probe_stop(voice.pcm16_to_wav(bench.SPEECH * 20), stale, None, 400.0, time.monotonic())
        self.assertEqual(rig.stops, [])

    def test_swarm_probe_needs_active_slots(self) -> None:
        for state, want in (("running", ["voice_partial_stop"]), ("done", [])):
            with self.subTest(state):
                rig = bench.Rig(mode="swarm", rpc=lambda m, p=None, s=state: {"ok": True, "slots": [{"slot_id": "slot-1", "state": s}]})
                rig.feed(bench.SILENCE, 15)
                rig.asr.script = [(0, "stop")]
                rig.feed(bench.SPEECH, 25, realtime=True)
                self.assertEqual([r for _, r in rig.stops], want)

    def test_phase_cues_and_clocks_for_one_run(self) -> None:
        phases: list[str] = []
        real = voice.update_bar_status

        def _spy(section, patch, *a, **k):
            if section == "live" and patch.get("phase") is not None and (not phases or phases[-1] != patch["phase"]):
                phases.append(patch["phase"])
            return real(section, patch, *a, **k)

        with mock.patch.object(voice, "update_bar_status", _spy):
            rig = bench.Rig()
            rig.say("open the first result", 400)
            rig.wait_run()
            self.assertEqual(phases, ["listening", "heard", "thinking", "acting", "thinking", "done"])
            self.assertFalse(telemetry.read_bar_status()["live"]["active"])
            phases.clear()
            rig.say("okay", 400)  # filler starts nothing, so no cue may linger
            self.assertEqual(phases, ["listening", "heard", ""])

        clocks = [e for e in telemetry.read_events(last=200) if e["event"] == "voice.clocks"]
        self.assertEqual([c["status"] for c in clocks], ["done"])
        c = clocks[0]
        self.assertEqual(c["endpoint_ms"], 360.0)  # 350 ms limit, rounded up to whole 20 ms frames
        self.assertTrue(0 < c["feedback_ms"] < c["answer_ms"] < c["pointer_ms"] <= c["action_ms"] < c["done_ms"], c)

    def test_bench_reports_every_clock(self) -> None:
        res = bench.run_bench(4)
        self.assertEqual((res["runs"], res["traced_runs"]), (4, 4))
        self.assertTrue(all(c["n"] == 4 for c in res["clocks"].values()), res)
        self.assertTrue(res["partial_stop"]["before_speech_end"], res)
        self.assertLess(res["head_start"]["on_ms"], res["head_start"]["off_ms"] - 75, res)


if __name__ == "__main__":
    unittest.main(verbosity=2)
