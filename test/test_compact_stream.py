"""Tests for compact «action!args» wire syntax, live SSE streaming execution, and native frame pipelining."""
import isolate  # noqa: F401  first: keeps logs out of ~/.local/state
import http.server
import io
import json
import os
import sys
import socket
import threading
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "lib"))
import oma_use_cdp_live as cdp_live  # noqa: E402
import oma_use_compact as compact  # noqa: E402
import oma_use_native_live as native_live  # noqa: E402
import oma_use_runner as runner  # noqa: E402
from blank_page import BlankPage  # noqa: E402

try:
    from PIL import Image
except ImportError:
    Image = None


def _jpeg(seed: int) -> bytes:
    if Image is None:
        return b"\xff\xd8\xff\xd9"
    im = Image.new("L", (400, 320), 255)
    im.paste(0, (10, 10, 60 + seed * 17 % 300, 60))
    buf = io.BytesIO()
    im.save(buf, format="JPEG")
    return buf.getvalue()


class _SseServer:
    """Loopback OpenAI-compatible SSE server that drips chunks on cue."""

    def __init__(self, script: list[list[str]], chunk_delay: float = 0.015) -> None:
        self.script = list(script)
        self.chunk_delay = chunk_delay
        self.bodies: list[dict] = []
        self.chunk_times: list[tuple[str, float]] = []
        parent = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(length)
                body = json.loads(raw.decode("utf-8"))
                parent.bodies.append(body)
                chunks = parent.script.pop(0) if parent.script else ['«done!"ok"»']
                if body.get("stream"):
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream")
                    self.send_header("Cache-Control", "no-cache")
                    self.end_headers()
                    for tok in chunks:
                        parent.chunk_times.append((tok, time.monotonic()))
                        ev = {"choices": [{"delta": {"content": tok}, "finish_reason": None}]}
                        self.wfile.write(f"data: {json.dumps(ev)}\n\n".encode("utf-8"))
                        self.wfile.flush()
                        if parent.chunk_delay:
                            time.sleep(parent.chunk_delay)
                    end_ev = {"choices": [{"delta": {}, "finish_reason": "stop"}]}
                    self.wfile.write(f"data: {json.dumps(end_ev)}\n\ndata: [DONE]\n\n".encode("utf-8"))
                    self.wfile.flush()
                else:
                    out = {"choices": [{"message": {"content": "".join(chunks)}, "finish_reason": "stop"}]}
                    data = json.dumps(out).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(data)))
                    self.end_headers()
                    self.wfile.write(data)

        self.srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.srv.server_port}/v1"
        self.thread = threading.Thread(target=self.srv.serve_forever, daemon=True)

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *exc):
        self.srv.shutdown()
        self.srv.server_close()


class _KeepAliveSseServer:
    """HTTP/1.1 chunked SSE server that keeps connections open and counts them. The end of the reply comes a little after [DONE]."""

    def __init__(self, replies: list[str], ends: bool = True) -> None:
        self.connections = 0
        self.requests = 0
        self.over = threading.Event()
        parent = self

        class Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def setup(self):
                parent.connections += 1
                super().setup()

            def log_message(self, *args):
                pass

            def chunk(self, data: bytes) -> None:
                self.wfile.write(b"%x\r\n%s\r\n" % (len(data), data))
                self.wfile.flush()

            def do_POST(self):
                self.rfile.read(int(self.headers.get("Content-Length") or 0))
                reply = replies[parent.requests]
                parent.requests += 1
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Transfer-Encoding", "chunked")
                self.end_headers()
                for tok in (reply[:6], reply[6:]):
                    self.chunk(f"data: {json.dumps({'choices': [{'delta': {'content': tok}, 'finish_reason': None}]})}\n\n".encode())
                self.chunk(b"data: [DONE]\n\n")
                if not ends:
                    parent.over.wait(10)
                    self.close_connection = True
                    return
                time.sleep(0.02)
                self.wfile.write(b"0\r\n\r\n")
                self.wfile.flush()

        self.srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.srv.daemon_threads = True
        self.url = f"http://127.0.0.1:{self.srv.server_port}/v1"

    def __enter__(self):
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        return self

    def __exit__(self, *exc):
        self.over.set()
        self.srv.shutdown()
        self.srv.server_close()


class KeepAliveTests(unittest.TestCase):
    def test_streamed_turns_share_one_connection(self):
        with _KeepAliveSseServer(["«click!100,200»", "«click!300,400»", "«click!500,600»"]) as srv:
            vlm = cdp_live.LiveCuaVlmClient(srv.url, "m", compact=True, stream=True)
            self.addCleanup(vlm.close)
            conns = []
            for x, y in ((100, 200), (300, 400), (500, 600)):
                a = vlm.next_action("go", b"", 1000, 1000)
                self.assertEqual((a["action"], a["x"], a["y"]), ("click", x, y))
                conns.append(vlm._conn)
                self.assertTrue(vlm._conn.sock.getsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY))
                self.assertEqual(vlm._conn.sock.gettimeout(), vlm.timeout_s)
            self.assertEqual(srv.connections, 1)
            self.assertEqual(srv.requests, 3)  # nothing was asked twice
            self.assertEqual(len(set(map(id, conns))), 1)

    def test_a_reply_that_never_ends_is_not_asked_for_again(self):
        with _KeepAliveSseServer(["«click!100,200»"], ends=False) as srv, mock.patch.object(cdp_live, "DRAIN_S", 0.05):
            vlm = cdp_live.LiveCuaVlmClient(srv.url, "m", compact=True, stream=True, timeout_s=5)
            t0 = time.monotonic()
            self.assertEqual(vlm.next_action("go", b"", 1000, 1000)["x"], 100)
            self.assertLess(time.monotonic() - t0, 2)
            self.assertEqual(srv.requests, 1)
            self.assertIsNone(vlm._conn)


class CompactParserTests(unittest.TestCase):
    def test_parses_all_cdp_and_native_actions(self):
        cases = [
            ('«click!512,340»', {"action": "click", "x": 512, "y": 340}),
            ('«click!512,340,"Save"»', {"action": "click", "x": 512, "y": 340, "control": "Save"}),
            ('«double!100,200,"Photos"»', {"action": "double_click", "x": 100, "y": 200, "control": "Photos"}),
            ('«right!100,200,"notes.txt"»', {"action": "right_click", "x": 100, "y": 200, "control": "notes.txt"}),
            ('«scroll_click!13,"Imprint"»', {"action": "scroll_click", "id": 13, "control": "Imprint"}),
            ('«click_type!400,250,"hello \\"world\\"",submit»', {"action": "click_type", "x": 400, "y": 250, "text": 'hello "world"', "submit": True}),
            ('«type!100,200,clear,"line1\\nline2",enter»', {"action": "type", "x": 100, "y": 200, "clear": True, "text": "line1\nline2", "enter": True}),
            ('«select!7,"Large","Size"»', {"action": "select", "id": 7, "option": "Large", "text": "Large", "control": "Size"}),
            ('«scroll!up,6,300,400»', {"action": "scroll", "direction": "up", "notches": 6, "amount": 6, "x": 300, "y": 400}),
            ('«scroll!down,end»', {"action": "scroll", "direction": "down", "to_end": True}),
            ('«scroll!"Reviews"»', {"action": "scroll", "to": "Reviews"}),
            ('«read_text!»', {"action": "read_text"}),
            ('«read_text!"Ingredients"»', {"action": "read_text", "to": "Ingredients"}),
            ('«zoom!620,410»', {"action": "zoom", "x": 620, "y": 410}),
            ('«key!ctrl+f»', {"action": "key", "combo": "ctrl+f", "name": "ctrl+f"}),
            ('«drag!10,20,300,400»', {"action": "drag", "x1": 10, "y1": 20, "x2": 300, "y2": 400}),
            ('«back!»', {"action": "back"}),
            ('«navigate!"https://example.com/a?b=1"»', {"action": "navigate", "url": "https://example.com/a?b=1"}),
            ('«switch_tab!2»', {"action": "switch_tab", "tab": 2}),
            ('«wait!3»', {"action": "wait", "seconds": 3}),
            ('«need_vision!"icon"»', {"action": "need_vision", "why": "icon"}),
            ('«done!"All set"»', {"action": "done", "summary": "All set", "answer": "All set"}),
            ('«cannot!"Not found"»', {"action": "cannot", "why": "Not found", "reason": "Not found"}),
            ('«note!"Oak Cabin: $120">scroll!down,5»', {"action": "scroll", "direction": "down", "notches": 5, "amount": 5, "note": "Oak Cabin: $120"}),
            ('<<click!50,60>>', {"action": "click", "x": 50, "y": 60}),
        ]
        for raw, want in cases:
            with self.subTest(raw=raw):
                self.assertEqual(compact.parse_compact_action(raw), want)
                self.assertEqual(cdp_live._read_action(raw), want)

    def test_stream_reader_ignores_split_think_and_streams_type_incrementally(self):
        r = compact.CompactStreamReader()
        tokens = ["<thi", "nk>ignore «click!1,2»</thi", 'nk>«note!"k">click_type!500,300,"Hel', 'lo ', 'wo\\u0072ld"', ",submit»"]
        events = []
        for tok in tokens:
            events.extend(r.feed(tok))
        self.assertEqual([e[0] for e in events], ["event", "type_start", "text", "text", "text", "type_end", "event"])
        self.assertEqual(events[1], ("type_start", {"action": "click_type", "x": 500, "y": 300}))
        typed_chunks = [e[1] for e in events if e[0] == "text"]
        self.assertEqual(typed_chunks, ["Hel", "lo ", "world"])
        self.assertEqual(r.result(), {"action": "click_type", "x": 500, "y": 300, "text": "Hello world", "submit": True, "note": "k"})


class StreamingCdpTests(unittest.TestCase):
    def test_streams_click_type_live_before_sse_finishes_without_double_typing(self):
        script = [
            ['«click_type!500,400,"', "Hello ", "streaming ", "world", '",submit»'],
            ['«done!"typed"»'],
        ]
        events_log: list[tuple[str, str, float]] = []

        class StreamCdp(BlankPage):
            def __init__(self):
                self.typed = ""
                self.clicks = 0
                self.submits = 0
                self.clears = 0

            def page_text(self):
                return ["Compose", self.typed]

            def quick_sig(self):
                return (self.url, 0, len(self.typed), 0)

            def load_state(self):
                return (self.url, False, len(self.typed))

            def page_map(self):
                return {"url": "https://example.com/", "title": "Compose", "vw": 1000, "vh": 800, "visible": [{"name": "Body", "role": "input", "x": 500, "y": 320, "w": 400, "h": 40}], "offscreen": []}

            def screenshot_jpeg(self, max_width=1024, quality=70):
                return _jpeg(len(self.typed)), 1000, 800

            def action_target(self, x=None, y=None, el_id=None):
                return {"name": "Body", "role": "input"}

            def takes_text(self):
                return True

            def clear_focused_input(self):
                self.clears += 1

            def dispatch_click(self, x, y, **k):
                self.clicks += 1
                events_log.append(("click", f"{int(x)},{int(y)}", time.monotonic()))

            def dispatch_text(self, text, submit=False, clear=False):
                if clear:
                    self.clears += 1
                if text:
                    self.typed += text
                    events_log.append(("text", text, time.monotonic()))
                if submit:
                    self.submits += 1
                    events_log.append(("submit", "", time.monotonic()))

        cdp = StreamCdp()
        t0 = time.monotonic()
        # Far longer than the whole run takes, so waiting either of them out shows
        with _SseServer(script, chunk_delay=0.03) as srv, mock.patch.multiple(cdp_live, EFFECT_S=5.0, LINK_WAIT_S=5.0, SLOW_EFFECT_S=5.0):
            cfg = runner.VLMConfig(base_url=srv.url, model="m", live_compact_actions=True, live_stream_actions=True, live_thinking="none", live_step_thinking="none")
            res = cdp_live.run_live_cdp_goal(
                "type hello streaming world",
                {"ws_url": "fake", "url": "https://example.com/", "title": "Compose"},
                cdp_client=cdp, vlm_config=cfg, max_steps=4, isolated=True,
            )
            last_sse_ts = srv.chunk_times[4][1]  # timestamp of the closing `",submit»` token
        self.assertTrue(res["ok"], res)
        self.assertIs(res["steps"][0]["result"]["changed"], True)
        self.assertLess(time.monotonic() - t0, 4.0)
        self.assertEqual(cdp.clicks, 1)
        self.assertEqual(cdp.clears, 1)
        self.assertEqual(cdp.typed, "Hello streaming world")
        self.assertEqual(cdp.submits, 1)
        # First streamed text chunk arrived BEFORE the closing SSE token was even sent!
        first_text_ts = next(t for k, _, t in events_log if k == "text")
        self.assertLess(first_text_ts, last_sse_ts)
        self.assertEqual([v for k, v, _ in events_log if k == "text"], ["Hello ", "streaming ", "world"])

    def test_streaming_refuses_password_field_and_preserves_safety_gate(self):
        script = [['«click_type!500,400,"s3cr3t",submit»']]
        typed = []

        class PwCdp(BlankPage):
            def page_map(self):
                return {"url": "https://example.com/login", "title": "Login", "vw": 1000, "vh": 800, "visible": [{"name": "Password", "role": "password", "x": 500, "y": 320, "w": 200, "h": 40}], "offscreen": []}

            def screenshot_jpeg(self, max_width=1024, quality=70):
                return _jpeg(1), 1000, 800

            def action_target(self, x=None, y=None, el_id=None):
                return {"name": "Password", "role": "password"}

            def takes_text(self):
                return True

            def dispatch_text(self, text, **k):
                typed.append(text)

        cdp = PwCdp()
        with _SseServer(script, chunk_delay=0.01) as srv:
            cfg = runner.VLMConfig(base_url=srv.url, model="m", live_compact_actions=True, live_stream_actions=True, live_thinking="none")
            res = cdp_live.run_live_cdp_goal(
                "enter password",
                {"ws_url": "fake", "url": "https://example.com/login", "title": "Login"},
                cdp_client=cdp, vlm_config=cfg, max_steps=2, isolated=True,
            )
        self.assertEqual(res["status"], "blocked_safety")
        self.assertEqual(typed, [])


class NativePipeliningAndStreamingTests(unittest.TestCase):
    def test_reuses_settled_frame_and_overlaps_cold_capture_with_ax(self):
        win = {"address": "0x1", "class": "org.gnome.Nautilus", "title": "Home", "rect": [0, 0, 1000, 800], "workspace": 1, "pid": 4000001, "focused": True}
        st = {"ok": True, "windows": [win], "cursor": {"x": 500, "y": 400}, "layers": [], "monitors": [{"name": "A", "x": 0, "y": 0, "width": 2000, "height": 1000, "activeWorkspace": 1}]}
        view = [0]
        counts = {"capture": 0, "ax": 0}
        overlap_seen = [False]
        in_cap = threading.Event()
        in_ax = threading.Event()

        def rpc(method, p=None):
            p = p or {}
            if method == "state":
                return {**st, "windows": [dict(win)]}
            if method == "capture":
                counts["capture"] += 1
                in_cap.set()
                if in_ax.wait(0.06):
                    overlap_seen[0] = True
                time.sleep(0.04)
                in_cap.clear()
                with open(p["out_path"], "wb") as fh:
                    fh.write(_jpeg(view[0]))
                return {"ok": True, "region": p["region"]}
            if method == "ax.tree":
                counts["ax"] += 1
                in_ax.set()
                if in_cap.wait(0.06):
                    overlap_seen[0] = True
                time.sleep(0.04)
                in_ax.clear()
                return {"ok": True, "items": [{"role": "button", "name": f"Btn{view[0]}", "cx": 500, "cy": 400, "box": [450, 380, 100, 40], "window_id": "0x1"}]}
            if method.startswith("input."):
                view[0] += 1
                if p.get("x") is not None:
                    st["cursor"] = {"x": p["x"], "y": p["y"]}
                return {"ok": True}
            return {"ok": True}

        answers = [
            {"action": "click", "control": "Btn0", "x": 500, "y": 400},
            {"action": "done", "answer": "clicked"},
        ]

        class StubVlm:
            def next_action(self, prompt_text, image_bytes, scr_w, scr_h, **_):
                a = answers.pop(0)
                return cdp_live._rescale_norm_action(a, scr_w, scr_h)

        res = native_live.run_live_native_goal(
            "click btn0", native_live.window_match(win, st),
            rpc_fn=rpc, vlm_client=StubVlm(), target="bg:t", prompt_fn=lambda pid: "",
        )
        self.assertTrue(res["ok"], res)
        # Cold look() ran capture + ax.tree concurrently!
        self.assertTrue(overlap_seen[0], "expected cold capture and ax.tree to overlap")
        # Step 2 reused the settled snapshot from step 1's settle(): only 2 ax calls total (step 1 look + step 1 settle), NOT 3!
        self.assertEqual(counts["ax"], 2)

    def test_native_streams_typing_and_stops_on_terminal_newline(self):
        win = {"address": "0x2", "class": "org.gnome.TextEditor", "title": "Notes", "rect": [0, 0, 1000, 800], "workspace": 1, "pid": 4000002, "focused": True}
        st = {"ok": True, "windows": [win], "cursor": {"x": 500, "y": 400}, "layers": [], "monitors": [{"name": "A", "x": 0, "y": 0, "width": 2000, "height": 1000, "activeWorkspace": 1}]}
        typed_chunks: list[str] = []
        view = [0]

        def rpc(method, p=None):
            p = p or {}
            if method == "state":
                return {**st, "windows": [dict(win)]}
            if method == "capture":
                with open(p["out_path"], "wb") as fh:
                    fh.write(_jpeg(view[0]))
                return {"ok": True, "region": p["region"]}
            if method == "ax.tree":
                return {"ok": True, "items": []}
            if method == "input.type":
                typed_chunks.append(p["text"])
                view[0] += 1
                return {"ok": True}
            if method.startswith("input."):
                view[0] += 1
                if p.get("x") is not None:
                    st["cursor"] = {"x": p["x"], "y": p["y"]}
                return {"ok": True}
            return {"ok": True}

        script = [
            ['«type!"Alpha ', "Beta ", 'Gamma"»'],
            ['«done!"typed"»'],
        ]
        with _SseServer(script, chunk_delay=0.02) as srv:
            vlm = native_live.NativeVlmClient(base_url=srv.url, model="m", compact=True, stream=True)
            res = native_live.run_live_native_goal(
                "type alpha beta gamma", native_live.window_match(win, st),
                rpc_fn=rpc, vlm_client=vlm, target="bg:t", prompt_fn=lambda pid: "",
            )
        self.assertTrue(res["ok"], res)
        self.assertEqual("".join(typed_chunks), "Alpha Beta Gamma")
        self.assertEqual(typed_chunks, ["Alpha ", "Beta ", "Gamma"])


if __name__ == "__main__":
    unittest.main()
