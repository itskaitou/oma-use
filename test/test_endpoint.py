#!/usr/bin/env python3
"""A live model server that sleeps when unused: who is asked while it wakes up, when it can't, and what is never asked twice."""

import http.server
import json
import os
import sys
import threading
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "lib"))

import oma_use_cdp_live as L  # noqa: E402
import oma_use_endpoint as E  # noqa: E402
import oma_use_understand as U  # noqa: E402
from oma_use_runner import VLMConfig, load_vlm_config  # noqa: E402


class Model:
    """An OpenAI-like server. load_s: how long the first answers take, as behind socket activation. refuse: 503 to everything."""

    def __init__(self, name: str, load_s: float = 0.0, refuse: bool = False, die_mid_stream: bool = False, status: int = 200) -> None:
        self.name, self.asked, self.probes, self.refuse, self.status = name, 0, 0, refuse, status
        ready, me = time.monotonic() + load_s, self

        class H(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *_a: object) -> None:
                pass

            def _send(self, code: int, body: bytes, kind: str = "application/json") -> None:
                self.send_response(code)
                self.send_header("Content-Type", kind)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self) -> None:
                me.probes += 1
                time.sleep(max(0.0, ready - time.monotonic()))
                self._send(503 if me.refuse else 200, b"{}")

            def do_POST(self) -> None:
                got = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                me.asked += 1
                time.sleep(max(0.0, ready - time.monotonic()))
                if me.refuse or me.status != 200:
                    return self._send(503 if me.refuse else me.status, b"{}")
                if got["model"] != me.name:
                    return self._send(404, b"wrong model")
                text = '{"action":"wait","kind":"ignore","seconds":1,"why":"%s"}' % me.name
                if not got.get("stream"):
                    return self._send(200, json.dumps({"choices": [{"message": {"content": text}, "finish_reason": "stop"}]}).encode())
                line = b"data: " + json.dumps({"choices": [{"delta": {"content": text}}]}).encode() + b"\n\n"
                if die_mid_stream:
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream")
                    self.end_headers()
                    self.wfile.write(line)
                    self.close_connection = True
                    return None
                return self._send(200, line + b'data: {"choices":[{"delta":{},"finish_reason":"stop"}]}\n\ndata: [DONE]\n\n', "text/event-stream")

        self.srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.srv.daemon_threads = True
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.srv.server_address[1]}/v1"

    def close(self) -> None:
        self.srv.shutdown()
        self.srv.server_close()


class EndpointTest(unittest.TestCase):
    def setUp(self) -> None:
        E._STATES.clear()

    def model(self, *a: object, **kw: object) -> Model:
        m = Model(*a, **kw)  # type: ignore[arg-type]
        self.addCleanup(m.close)
        return m

    def ask(self, vlm: L.LiveCuaVlmClient) -> str:
        return vlm.next_action("Goal", b"", 800, 600)["why"]

    def client(self, live: str, spare: Model, stream: bool = False) -> L.LiveCuaVlmClient:
        vlm = L.LiveCuaVlmClient(live, "live", stream=stream, timeout_s=10, fallback=E.Server(spare.url, "spare"))
        self.addCleanup(vlm.close)
        return vlm

    def test_nobody_waits_for_a_model_to_load_and_it_takes_over_once_up(self) -> None:
        for stream in (False, True):
            with self.subTest(stream=stream):
                E._STATES.clear()
                live, spare = self.model("live", load_s=2.0), self.model("spare")
                vlm, t0 = self.client(live.url, spare, stream), time.monotonic()
                self.assertEqual([self.ask(vlm), self.ask(vlm)], ["spare", "spare"])
                self.assertLess(time.monotonic() - t0, 1.2)  # the grace is waited once, not each time
                self.assertEqual((live.asked, live.probes), (0, 1))
                time.sleep(max(0.0, t0 + 2.3 - time.monotonic()))
                self.assertEqual(self.ask(vlm), "live")

    def test_a_server_that_is_up_is_used_from_the_first_call(self) -> None:
        live, spare = self.model("live"), self.model("spare")
        self.assertEqual(self.ask(self.client(live.url, spare)), "live")
        self.assertEqual(spare.asked, 0)

    def test_no_room_or_no_server_goes_to_the_fallback_and_it_is_left_alone(self) -> None:
        full, spare = self.model("live", refuse=True), self.model("spare")
        for url in (full.url, "http://127.0.0.1:9/v1"):
            vlm = self.client(url, spare)
            self.assertEqual([self.ask(vlm) for _ in range(5)], ["spare"] * 5)
        self.assertEqual((full.probes, full.asked), (1, 0))

    def test_a_server_that_fell_asleep_or_died_since(self) -> None:
        live, spare = self.model("live"), self.model("spare")
        vlm = self.client(live.url, spare, stream=True)
        self.assertEqual(self.ask(vlm), "live")
        live.refuse = True
        self.assertEqual(self.ask(vlm), "spare")

    def test_a_reply_that_broke_off_is_not_asked_for_again(self) -> None:
        live, spare = self.model("live", die_mid_stream=True), self.model("spare")
        with self.assertRaises(RuntimeError):
            self.ask(self.client(live.url, spare, stream=True))
        self.assertEqual((live.asked, spare.asked), (1, 0))

    def test_a_refused_request_is_not_a_sleeping_server(self) -> None:
        live, spare = self.model("live", status=400), self.model("spare")
        with self.assertRaises(RuntimeError):
            self.ask(self.client(live.url, spare))
        self.assertEqual(spare.asked, 0)

    def test_many_runs_at_once_ask_it_to_wake_once(self) -> None:
        live, spare = self.model("live", load_s=1.5), self.model("spare")
        got: list[str] = []
        runs = [threading.Thread(target=lambda: got.append(self.ask(self.client(live.url, spare)))) for _ in range(24)]
        for t in runs:
            t.start()
        for t in runs:
            t.join()
        self.assertEqual((got, live.probes), (["spare"] * 24, 1))

    def test_the_voice_model_answers_in_time_while_the_live_one_loads(self) -> None:
        live, spare = self.model("live", load_s=5.0), self.model("spare")
        ask = U.Understander(live.url, "live", fallback=E.Server(spare.url, "spare"))
        ask.warm()
        for one in (ask, ask.twin()):
            t0 = time.monotonic()
            self.assertIsNotNone(one("hm", {}), one.last_error)
            self.assertLess(time.monotonic() - t0, 1.5)
        self.assertEqual(live.asked, 0)

    def test_a_run_does_not_wait_for_a_sleeping_reflex_model(self) -> None:
        import oma_use_runner as R
        for load_s, want in ((8.0, False), (0.0, True)):
            with self.subTest(load_s=load_s):
                E._STATES.clear()
                plan, reflex, used = self.model("p"), self.model("r", load_s=load_s), []
                cfg = VLMConfig(base_url=plan.url, model="p", reflex_url=reflex.url, reflex_model="r", verify_done=False)

                def click(*_a: object, **_k: object) -> dict:
                    used.append(1)
                    raise RuntimeError("seen")
                t0 = time.monotonic()
                shot = lambda m, p: {"ok": True, "monitors": [{"width": 800, "height": 600, "focused": True}], "windows": [{"title": "t", "app": "x", "focused": True}], "items": [], "image": p.get("out_path")}  # noqa: E731
                with mock.patch.object(R.ReflexGrounderClient, "ground_click", click):
                    R.run_goal("click the red button", session="t", vlm_config=cfg, rpc_fn=shot, max_steps=1)
                self.assertEqual((bool(used), reflex.probes), (want, 1))
                self.assertLess(time.monotonic() - t0, 5)

    def test_which_server_is_the_fallback(self) -> None:
        cfg = VLMConfig(base_url="http://a/v1", model="a", fast_vision_url="http://f/v1", fast_vision_model="f", live_vision_url="http://l/v1", live_vision_model="l")
        self.assertEqual(E.live_fallback(cfg, "http://l/v1"), E.Server("http://f/v1", "f"))
        self.assertIsNone(E.live_fallback(cfg, "http://other/v1"))  # asked for by hand
        cfg.fast_vision_url = "http://l/v1"
        self.assertEqual(E.live_fallback(cfg, "http://l/v1"), E.Server("http://a/v1", "a"))
        with mock.patch.dict(os.environ, {"OMA_USE_LIVE_VLM_URL": "http://l/v1"}):
            self.assertIsNone(E.live_fallback(cfg, "http://l/v1"))
        self.assertIsNone(E.live_fallback(load_vlm_config(os.devnull, {}), ""))


if __name__ == "__main__":
    unittest.main()
