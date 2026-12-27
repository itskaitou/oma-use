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


class _BrokenSseServer:
    """Sends one token of a reply, then drops the connection, or holds it open until the test is over. Counts the requests."""

    def __init__(self, token: str, hold: bool = False, chunked: bool = False) -> None:
        self.requests = 0
        self.over = threading.Event()
        parent = self

        class Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args):
                pass

            def do_POST(self):
                parent.requests += 1
                self.rfile.read(int(self.headers.get("Content-Length") or 0))
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header(*(("Transfer-Encoding", "chunked") if chunked else ("Connection", "close")))
                self.end_headers()
                data = f"data: {json.dumps({'choices': [{'delta': {'content': token}, 'finish_reason': None}]})}\n\n".encode()
                self.wfile.write(b"%x\r\n%s\r\n" % (len(data), data) if chunked else data)
                self.wfile.flush()
                if hold:
                    parent.over.wait(10)
                self.close_connection = True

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


class BrokenStreamTests(unittest.TestCase):
    """A reply that has begun may have been acted on, so it is never asked for a second time."""
    TOKEN = '«click_type!500,400,"Hel'

    def ask(self, srv, on_text):
        vlm = cdp_live.LiveCuaVlmClient(srv.url, "m", compact=True, stream=True, timeout_s=5)
        self.addCleanup(vlm.close)
        with self.assertRaises(Exception) as caught:
            vlm.next_action("go", b"", 1000, 1000, on_type_start=lambda a: True, on_text_chunk=lambda t: on_text(vlm, t))
        time.sleep(0.05)  # a second request would have come in by now
        return caught.exception

    def test_abandoning_mid_stream_makes_one_request(self):
        for chunked in (False, True):
            with self.subTest(chunked=chunked), _BrokenSseServer(self.TOKEN, hold=True, chunked=chunked) as srv:
                typed = []

                def on_text(vlm, text):
                    typed.append(text)
                    threading.Timer(0.05, vlm.abandon).start()  # while the client waits for the next token
                    return True

                self.ask(srv, on_text)
                self.assertEqual((srv.requests, typed), (1, ["Hel"]))

    def test_a_stop_raised_while_typing_makes_one_request(self):
        with _BrokenSseServer(self.TOKEN, hold=True) as srv:
            def on_text(vlm, text):
                raise cdp_live._Stopped()  # before anyone called abandon()

            self.assertIsInstance(self.ask(srv, on_text), cdp_live._Stopped)
            self.assertEqual(srv.requests, 1)

    def test_a_server_that_disconnects_mid_stream_is_not_asked_again(self):
        for chunked in (False, True):
            with self.subTest(chunked=chunked), _BrokenSseServer(self.TOKEN, chunked=chunked) as srv:
                typed = []
                self.ask(srv, lambda vlm, text: typed.append(text) or True)
                self.assertEqual((srv.requests, typed), (1, ["Hel"]))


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

    PARENS = [
        ('«click!(721,841)»', {"action": "click", "x": 721, "y": 841}),
        ('«click!( 721, 841 ),"Save"»', {"action": "click", "x": 721, "y": 841, "control": "Save"}),
        ('«click_type!(500,600),"hello (you)",submit»', {"action": "click_type", "x": 500, "y": 600, "text": "hello (you)", "submit": True}),
        ('«select!(500,611),"k8v4"»', {"action": "select", "x": 500, "y": 611, "option": "k8v4", "text": "k8v4"}),
        ('«zoom!(620,410)»', {"action": "zoom", "x": 620, "y": 410}),
        ('«scroll!down,5,(300,400)»', {"action": "scroll", "direction": "down", "notches": 5, "amount": 5, "x": 300, "y": 400}),
        ('«drag!(10,20),(300,400)»', {"action": "drag", "x1": 10, "y1": 20, "x2": 300, "y2": 400}),
    ]

    def test_takes_coordinates_in_parentheses(self):
        for raw, want in self.PARENS:
            with self.subTest(raw=raw):
                self.assertEqual(compact.parse_compact_action(raw), want)
                r = compact.CompactStreamReader()
                events = [e for c in raw for e in r.feed(c)]
                self.assertEqual(events[-1], ("event", want))
                if want["action"] == "click_type":
                    self.assertEqual(events[0], ("type_start", {"action": "click_type", "x": 500, "y": 600}))
                    self.assertEqual("".join(e[1] for e in events if e[0] == "text"), "hello (you)")

    def test_refuses_coordinates_that_are_no_numbers(self):
        for raw in ('«click!(abc,def)»', '«click!(721)»', '«click!((1,2))»', '«zoom!(abc,def)»', '«drag!(10,20),(a,b)»', '«click_type!(abc,def),"hello"»'):
            with self.subTest(raw=raw):
                got = compact.parse_compact_action(raw)
                self.assertIs(got.get("_bad_xy"), True)
                self.assertNotIn("x", got)
        starts = [e for e in compact.CompactStreamReader().feed('«click_type!(abc,def),"hello"»') if e[0] == "type_start"]
        self.assertEqual(starts, [("type_start", {"action": "click_type", "_bad_xy": True})])

    def test_nothing_is_typed_live_without_a_place_to_click(self):
        started = []
        with _SseServer([['«click_type!(abc,def),"', 'hello"»']], chunk_delay=0) as srv:
            vlm = cdp_live.LiveCuaVlmClient(srv.url, "m", compact=True, stream=True)
            self.addCleanup(vlm.close)
            a = vlm.next_action("go", b"", 1000, 1000, on_type_start=lambda p: started.append(p) or True, on_text_chunk=lambda t: started.append(t) or True)
        self.assertEqual(started, [])
        self.assertIs(a["_bad_xy"], True)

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

    PROSE = 'The new architecture delivers "10x faster" inference, achieving ttft < 50ms > baseline. See https://example.com/1.'
    INNER_QUOTES = [
        ('«click_type!500,560,"' + PROSE + '"»', {"action": "click_type", "x": 500, "y": 560, "text": PROSE}),
        ('«click_type!500,400,"Rated "10x faster", and reliable",submit»', {"action": "click_type", "x": 500, "y": 400, "text": 'Rated "10x faster", and reliable', "submit": True}),
        ('«click_type!500,400,"Say "go", submit it, then "stop"" , submit , "Search" »', {"action": "click_type", "x": 500, "y": 400, "text": 'Say "go", submit it, then "stop"', "submit": True, "control": "Search"}),
        ('«click_type!500,400,"Tags: "fast", "cheap", and "good""»', {"action": "click_type", "x": 500, "y": 400, "text": 'Tags: "fast", "cheap", and "good"'}),
        ('«click_type!500,400,"mixed \\"a\\" and "b" \\\\",submit»', {"action": "click_type", "x": 500, "y": 400, "text": 'mixed "a" and "b" \\', "submit": True}),
        ('«type!"echo "hi there" | wc",enter»', {"action": "type", "text": 'echo "hi there" | wc', "enter": True}),
        ('«done!"Summary with "10x faster" inside"»', {"action": "done", "summary": 'Summary with "10x faster" inside', "answer": 'Summary with "10x faster" inside'}),
        ('«done!"It lists "A", "B"»', {"action": "done", "summary": 'It lists "A", "B', "answer": 'It lists "A", "B'}),
        ('«cannot!"No "Export" button, only "Print""»', {"action": "cannot", "why": 'No "Export" button, only "Print"', "reason": 'No "Export" button, only "Print"'}),
        ('«note!"Oak "Deluxe" Cabin: $120">scroll!down,5»', {"action": "scroll", "direction": "down", "notches": 5, "amount": 5, "note": 'Oak "Deluxe" Cabin: $120'}),
        ('«select!7,"The "Large" one","Size"»', {"action": "select", "id": 7, "option": 'The "Large" one', "text": 'The "Large" one', "control": "Size"}),
        # and what was right all along
        ('«select!7,"Large","Size"»', {"action": "select", "id": 7, "option": "Large", "text": "Large", "control": "Size"}),
        ('«click_type!500,400,"hello",submit»', {"action": "click_type", "x": 500, "y": 400, "text": "hello", "submit": True}),
        ('«click_type!500,400,"hi",submit,"Search"»', {"action": "click_type", "x": 500, "y": 400, "text": "hi", "submit": True, "control": "Search"}),
        ('«click_type!500,400,"hi","Next »",clear»', {"action": "click_type", "x": 500, "y": 400, "text": "hi", "control": "Next »", "clear": True}),
        ('«click_type!500,400,""»', {"action": "click_type", "x": 500, "y": 400, "text": ""}),
        ('«click_type!500,400,"« oui » dit-il"»', {"action": "click_type", "x": 500, "y": 400, "text": "« oui » dit-il"}),
        ('«click!"Save",500,300»', {"action": "click", "x": 500, "y": 300, "control": "Save"}),
        ('«note!"k">scroll!down,5»', {"action": "scroll", "direction": "down", "notches": 5, "amount": 5, "note": "k"}),
    ]

    def test_unescaped_inner_quotes_stay_in_the_text(self):
        for raw, want in self.INNER_QUOTES:
            with self.subTest(raw=raw):
                self.assertEqual(compact.parse_compact_action(raw), want)
                for size in (1, 2, 3, 7):
                    r = compact.CompactStreamReader()
                    events = [e for i in range(0, len(raw), size) for e in r.feed(raw[i:i + size])]
                    self.assertEqual(r.result(), want)
                    if want["action"] in ("click_type", "type"):
                        self.assertEqual("".join(e[1] for e in events if e[0] == "text"), want["text"])
                        self.assertEqual([e[0] for e in events if e[0] != "text"], ["type_start", "type_end", "event"])

    def test_text_with_inner_quotes_still_streams_as_it_comes(self):
        r = compact.CompactStreamReader()
        got = [[e[1] for e in r.feed(tok) if e[0] == "text"] for tok in ('«click_type!500,560,"delivers ', '"', "10x faster", '"', " inference", ', ok"', ",sub", "mit»")]
        self.assertEqual(got, [["delivers "], [], ['"10x faster'], [], ['" inference'], [", ok"], [], []])
        r = compact.CompactStreamReader()
        behind = 0
        sent = ""
        for i, c in enumerate(self.PROSE):
            sent += "".join(e[1] for e in r.feed(('«click_type!500,560,"' if i == 0 else "") + c) if e[0] == "text")
            behind = max(behind, i + 1 - len(sent))
        self.assertEqual(sent, self.PROSE)  # all of it, before the closing quote has come
        self.assertLessEqual(behind, 2)
        r = compact.CompactStreamReader()
        prose = 'He said "yes", "' + "and then went on at length " * 20
        sent = "".join(e[1] for c in '«type!"' + prose for e in r.feed(c) if e[0] == "text")
        self.assertEqual(sent, prose)  # a quote that never closes does not hold typing up for good

    def test_a_reply_cut_off_inside_a_string_is_no_action(self):
        for raw in ('«click_type!500,400,"The new "', '«click_type!500,400,"The new "10x', '«done!"Rated "good", ', '«done!"All'):
            with self.subTest(raw=raw):
                self.assertIsNone(compact.parse_compact_action(raw))
        self.assertEqual(compact.parse_compact_action('«done!"All set»\n')["answer"], "All set")

    def test_prompts_ask_for_escaped_quotes(self):
        for prompt in (compact.COMPACT_CDP_SYSTEM_PROMPT, compact.COMPACT_NATIVE_SYSTEM_PROMPT):
            self.assertIn('write a double quote as \\" and a new line as \\n', prompt)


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

    def _click_type_on(self, cdp):
        with _SseServer([['«click_type!500,400,"', "Hel", 'lo"»'], ['«cannot!"no field"»']]) as srv, mock.patch.multiple(cdp_live, EFFECT_S=0.2, LINK_WAIT_S=0.2, SLOW_EFFECT_S=0.2):
            cfg = runner.VLMConfig(base_url=srv.url, model="m", live_compact_actions=True, live_stream_actions=True, live_thinking="none", live_step_thinking="none")
            return cdp_live.run_live_cdp_goal(
                "type hello", {"ws_url": "fake", "url": "https://example.com/", "title": "Compose"},
                cdp_client=cdp, vlm_config=cfg, max_steps=3, isolated=True,
            ), srv.bodies

    def test_a_streamed_click_that_finds_no_text_field_is_not_repeated(self):
        class NoField(BlankPage):
            clicks, typed, focus_after = 0, "", None

            def page_map(self):
                return {"url": self.url, "title": "Compose", "vw": 1000, "vh": 800, "visible": [{"name": "Compose", "role": "button", "x": 500, "y": 320, "w": 200, "h": 40}], "offscreen": []}

            def screenshot_jpeg(self, max_width=1024, quality=70):
                return _jpeg(1), 1000, 800

            def takes_text(self):
                self.asked = getattr(self, "asked", 0) + 1
                return self.focus_after is not None and self.asked > self.focus_after

            def clear_focused_input(self):
                pass

            def dispatch_click(self, x, y, **k):
                self.clicks += 1

            def dispatch_text(self, text, **k):
                self.typed += text

        cdp = NoField()
        res, bodies = self._click_type_on(cdp)
        self.assertEqual((cdp.clicks, cdp.typed), (1, ""))
        self.assertIs(res["steps"][0]["result"]["changed"], True)  # what the click itself did still counts
        self.assertIn("but there is no text field there, so nothing was typed", json.dumps(bodies[1]))

        late = NoField()
        late.focus_after = 14  # the field opens only after typing live was given up: the text goes in then, whole
        self._click_type_on(late)
        self.assertEqual((late.clicks, late.typed), (1, "Hello"))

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
