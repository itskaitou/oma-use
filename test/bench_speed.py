#!/usr/bin/env python3
"""Offline perceived-latency bench for the live voice lane: fake mic, ASR, VLM and browser.

Drives the real EnergyVAD -> VoiceController -> run_live_cdp_goal path with fixed fake service delays, so
the numbers show our own overhead on top of those delays, not real model speed. It uses a temporary state
folder, refuses every socket connection, and never touches a display, browser or microphone.

  python3 test/bench_speed.py [-n 20] [--json]
"""
from __future__ import annotations

import argparse
import array
import contextlib
import functools
import json
import math
import os
import socket
import sys
import tempfile
import threading
import time
from unittest import mock

LIB = os.path.join(os.path.abspath(os.path.dirname(__file__)), "..", "lib")
if LIB not in sys.path:
    sys.path.insert(0, LIB)

from blank_page import BlankPage  # noqa: E402
import oma_use_cdp_live as cdp_live  # noqa: E402
import oma_use_recorder as rec_mod  # noqa: E402
import oma_use_telemetry as telemetry  # noqa: E402
import oma_use_understand as understand  # noqa: E402
import oma_use_voice as voice  # noqa: E402

CLOCKS = ("endpoint_ms", "feedback_ms", "pointer_ms", "action_ms", "answer_ms", "done_ms")
ASR_DELAY_S = 0.03
VLM_DELAY_S = 0.05
UNDERSTAND_DELAY_S = 0.15
FRAME_S = voice.FRAME_MS / 1000.0
SILENCE = b"\x00\x00" * voice.FRAME_SAMPLES
SPEECH = array.array(
    "h", [int(6000 * math.sin(2.0 * math.pi * 440.0 * i / voice.SAMPLE_RATE)) for i in range(voice.FRAME_SAMPLES)]
).tobytes()


class FakeAsr:
    """Transcript depends on how much audio it is given: script = [(at_least_ms, text), ...] ascending."""

    def __init__(self, delay_s: float = ASR_DELAY_S) -> None:
        self.delay_s = delay_s
        self.script: list[tuple[float, str]] = [(0.0, "")]
        self.calls: list[float] = []
        self.in_flight = 0
        self.max_in_flight = 0
        self._lock = threading.Lock()

    def transcribe_wav(self, wav: bytes) -> dict:
        ms = (len(wav) - 44) / 2 / voice.SAMPLE_RATE * 1000.0
        with self._lock:
            self.calls.append(ms)
            self.in_flight += 1
            self.max_in_flight = max(self.max_in_flight, self.in_flight)
        time.sleep(self.delay_s)
        with self._lock:
            self.in_flight -= 1
        return {"text": [t for at, t in self.script if ms >= at][-1], "asr_ms": self.delay_s * 1000.0}


class FakeVlm:
    """Clicks `clicks` times, then reports done."""

    def __init__(self, clicks: int = 1) -> None:
        self.clicks = clicks
        self.n = 0

    def next_action(self, **_):
        time.sleep(VLM_DELAY_S)
        self.n += 1
        if self.n <= self.clicks:
            return {"action": "click", "x": 100, "y": 100, "why": "next"}
        return {"action": "done", "summary": "ok"}


class FakeCdp(BlankPage):
    def __init__(self) -> None:
        self.clicks = 0

    def page_map(self):
        return {"url": "https://example.com/", "title": "Example", "vw": 800, "vh": 600, "visible": [], "offscreen": []}

    def screenshot_jpeg(self, max_width=1024, quality=70):
        return b"\xff\xd8\xff\xd9", 800, 600

    def dispatch_click(self, *_, **__):
        self.clicks += 1


class Rig:
    """One live-mode VoiceController wired to fakes."""

    def __init__(self, clicks: int = 1, mode: str = "live", rpc=None, understand_fn=None, **cfg) -> None:
        self.asr = FakeAsr()
        self.cdp = FakeCdp()
        self.vlm = FakeVlm(clicks)
        self.events: list[dict] = []
        self.stops: list[tuple[float, str]] = []
        tab = {"ws_url": "fake", "url": "https://example.com/", "title": "Example", "window_rect": (0, 0, 800, 700), "screen_label": "Left screen"}

        def _run(**kw):
            self.vlm.n = 0
            return cdp_live.run_live_cdp_goal(vlm_client=self.vlm, cdp_client=self.cdp, **kw)

        self.ctrl = voice.VoiceController(
            cfg=voice.VoiceConfig(annotate=False, pointer_aware=False, **cfg), mode=mode,
            rpc_fn=rpc or (lambda m, p=None: {"ok": True}), asr_client=self.asr, on_event=self.events.append,
            live_run_fn=_run, find_tab_fn=lambda *a, **k: tab, understand_fn=understand_fn,
        )
        real_stop = self.ctrl.handle_stop

        @functools.wraps(real_stop)
        def _stop(*a, **k):
            res = real_stop(*a, **k)
            self.stops.append((time.monotonic(), str(k.get("reason") or "")))
            return res

        self.ctrl.handle_stop = _stop
        self.vad = self.ctrl.make_vad()

    def feed(self, frame: bytes, count: int, realtime: bool = False, recorder=None) -> dict | None:
        """Feed frames until an utterance is routed; returns that result."""
        start = time.monotonic()
        for i in range(count):
            res = self.ctrl.process_frame(self.vad, frame, recorder=recorder)
            if res is not None:
                return res
            if realtime:
                time.sleep(max(0.0, start + (i + 1) * FRAME_S - time.monotonic()))
        return None

    def say(self, script, speech_ms: float, realtime: bool = False, recorder=None) -> dict | None:
        self.asr.script = [(0.0, script)] if isinstance(script, str) else script
        self.feed(SILENCE, 15)
        self.feed(SPEECH, int(speech_ms / voice.FRAME_MS), realtime, recorder)
        return self.feed(SILENCE, 60, realtime, recorder)

    def wait_run(self, timeout: float = 10.0) -> None:
        t = self.ctrl._active_thread
        if t is not None:
            t.join(timeout)
            if t.is_alive():
                raise RuntimeError("live run did not finish")


@contextlib.contextmanager
def offline():
    """Temporary state folder, no user config, no compositor, and no network."""
    def _refuse(*_a, **_k):
        raise OSError("bench is offline: network refused")

    with tempfile.TemporaryDirectory(prefix="oma-bench-") as td:
        env = {k: v for k, v in os.environ.items() if k not in ("HYPRLAND_INSTANCE_SIGNATURE", "WAYLAND_DISPLAY", "DISPLAY")}
        env.update(XDG_STATE_HOME=td, OMA_USE_CONFIG=os.path.join(td, "none.toml"), OMA_USE_BAR_STATUS="1")
        with mock.patch.dict(os.environ, env, clear=True), mock.patch.object(socket.socket, "connect", _refuse), \
                mock.patch.object(socket, "create_connection", _refuse):
            yield td


def percentile(values: list[float], pct: float) -> float | None:
    """Nearest-rank percentile."""
    if not values:
        return None
    srt = sorted(values)
    return srt[max(0, math.ceil(pct / 100.0 * len(srt)) - 1)]


def head_start(n: int = 3) -> dict:
    """End of speech until the request is understood and started, without and with working it out in the last silence."""
    def _understand(text, _ctx):
        time.sleep(UNDERSTAND_DELAY_S)
        return understand.Understood("task", goal=text)

    out = {}
    for name, on in (("off_ms", False), ("on_ms", True)):
        rig, took = Rig(understand_fn=_understand, speculative=on), []
        for _ in range(n):
            rig.asr.script = [(0.0, "open the next result")]
            rig.feed(SILENCE, 30)
            rig.feed(SPEECH, 20, realtime=True)
            end = time.monotonic()
            rig.feed(SILENCE, 60, realtime=True)
            took.append((time.monotonic() - end) * 1000.0)
            rig.wait_run()
        out[name] = round(percentile(took, 50), 1)
    return out


def run_bench(n: int = 20) -> dict:
    with offline() as td:
        rig = Rig()
        recorder = rec_mod.LiveSessionRecorder(root_dir=os.path.join(td, "rec"), record_video=False)
        recorder.start()
        rec_mod.set_active_recorder(recorder)
        try:
            for i in range(n):
                # Alternate short and long utterances: they use different trailing-silence limits
                rig.say(f"open the next result number {i}", 400 if i % 2 else 900, recorder=recorder)
                rig.wait_run()
        finally:
            rec_mod.set_active_recorder(None)
            recorder.stop()
        runs = [e for e in telemetry.read_events(last=100 * n + 100) if e["event"] == "voice.clocks"]
        with open(recorder.trace_path, encoding="utf-8") as fh:
            traced = sum(json.loads(ln)["event"] == "voice.clocks" for ln in fh)

        stop = Rig(clicks=1000)
        stop.say("open every result", 400)
        time.sleep(0.15)
        stop.feed(SILENCE, 15)
        stop.asr.script = [(0.0, "stop")]
        onset = time.monotonic()
        stop.feed(SPEECH, 35, realtime=True)  # 700 ms of continuous talking
        speech_end = time.monotonic()
        stop.feed(SILENCE, 60, realtime=True)
        routed_at = time.monotonic()
        stop.wait_run()
        early = head_start()
        fired = [t for t, reason in stop.stops if reason == "voice_partial_stop"]

    return {
        "runs": len(runs),
        "traced_runs": traced,
        "fake_delays_ms": {"asr": ASR_DELAY_S * 1000.0, "vlm": VLM_DELAY_S * 1000.0},
        "clocks": {
            c: {"n": len(v), "p50": percentile(v, 50), "p95": percentile(v, 95)}
            for c in CLOCKS for v in [[r[c] for r in runs if r.get(c) is not None]]
        },
        "head_start": early,
        "partial_stop": {
            "fired": bool(fired),
            "onset_to_stop_ms": round((fired[0] - onset) * 1000.0, 1) if fired else None,
            "before_speech_end": bool(fired) and fired[0] < speech_end,
            "without_probe_ms": round((routed_at - onset) * 1000.0, 1),
        },
    }


def format_table(res: dict) -> str:
    d = res["fake_delays_ms"]
    lines = [f"{res['runs']} runs · fake ASR {d['asr']:.0f} ms, fake VLM {d['vlm']:.0f} ms", f"{'clock':<14}{'n':>4}{'p50':>9}{'p95':>9}"]
    for name, c in res["clocks"].items():
        lines.append(f"{name:<14}{c['n']:>4}" + "".join(f"{'-' if c[p] is None else format(c[p], '.1f'):>9}" for p in ("p50", "p95")))
    hs = res["head_start"]
    lines.append(f"understood after the last word: {hs['on_ms']} ms (speculative = false: {hs['off_ms']} ms)")
    ps = res["partial_stop"]
    lines.append(f"mid-utterance stop: {ps['onset_to_stop_ms']} ms after speech onset (waiting for silence: {ps['without_probe_ms']} ms)")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("-n", type=int, default=20, help="synthetic utterances (default 20)")
    p.add_argument("--json", action="store_true", help="print only the JSON result")
    ns = p.parse_args(argv)
    n = max(1, ns.n)
    res = run_bench(n)
    if not ns.json:
        print(format_table(res))
    print(json.dumps(res))
    complete = res["runs"] == res["traced_runs"] == n and all(c["n"] == n for c in res["clocks"].values())
    return 0 if complete and res["partial_stop"]["before_speech_end"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
