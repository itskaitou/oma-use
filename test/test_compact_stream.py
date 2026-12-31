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

    def __init__(self, script: list[list[str]], chunk_delay: float = 0.015, ends: tuple[str, ...] = ()) -> None:
        self.script = list(script)
        self.ends = list(ends)  # finish_reason of each reply; "stop" once they run out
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
                end = parent.ends.pop(0) if parent.ends else "stop"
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
                    end_ev = {"choices": [{"delta": {}, "finish_reason": end}]}
                    self.wfile.write(f"data: {json.dumps(end_ev)}\n\ndata: [DONE]\n\n".encode("utf-8"))
                    self.wfile.flush()
                else:
                    out = {"choices": [{"message": {"content": "".join(chunks)}, "finish_reason": end}]}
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
            ('«scroll!"Chat messages",down,5»', {"action": "scroll", "to": "Chat messages", "direction": "down", "notches": 5, "amount": 5}),
            ('«scroll!"Chat messages",up,end»', {"action": "scroll", "to": "Chat messages", "direction": "up", "to_end": True}),
            ('«scroll!"Chat messages",end»', {"action": "scroll", "to": "Chat messages", "to_end": True}),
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

    def test_a_click_takes_the_name_before_or_after_the_place(self):
        spots = ("120,340", "(120,340)", "( 120, 340 )")
        names = (('"Save"', "Save"), ('"8"', "8"), ('"Next »"', "Next »"), ('"Say "Hi""', 'Say "Hi"'), ('"Say "Hi" now"', 'Say "Hi" now'), ('"Say "Hi"', 'Say "Hi'),
                 ('"Say \\"Hi\\""', 'Say "Hi"'), ('"A "B", 2 of 3"', 'A "B", 2 of 3'), ('"Rows 2,3"', "Rows 2,3"))
        for word, kind in (("click", "click"), ("double_click", "double_click"), ("right_click", "right_click"), ("double", "double_click"), ("right", "right_click")):
            for quoted, name in names:
                for spot in spots:
                    for args in (f"{quoted},{spot}", f"{spot},{quoted}", f"{quoted}, {spot}"):
                        want = {"action": kind, "x": 120, "y": 340, "control": name}
                        with self.subTest(word=word, args=args):
                            self.check(f"«{word}!{args}»", want)
                            self.check(f'«note!"Invoice #42: $180">{word}!{args}»', {**want, "note": "Invoice #42: $180"})
        for raw in ('«click!"Save",120»', '«click!"Save"»'):
            self.check(raw, {"action": "click", "control": "Save", "_bad_xy": True})
        self.assertIsNone(compact.parse_compact_action('«click!"Save",120,34', truncated=True))  # more digits may have been cut off

    def test_the_native_prompt_names_the_control_before_its_place(self):
        prompt = compact.COMPACT_NATIVE_SYSTEM_PROMPT
        for example in ('«click!"Save",X,Y»', '«double_click!"Photos",X,Y»', '«right_click!"notes.txt",X,Y»', '«note!"Invoice #42: $180">click!"Downloads",120,340»'):
            self.assertEqual(prompt.count(example), 1, example)
        self.assertNotRegex(prompt, r"click!(X,Y|\d)")

    def test_select_takes_an_id_in_brackets(self):
        tokyo = {"action": "select", "option": "Tokyo", "text": "Tokyo", "control": "Region"}
        for raw, want in (
            ('«select![1],"Tokyo","Region"»', {**tokyo, "id": 1}),
            ('«select![ 12 ],"Tokyo","Region"»', {**tokyo, "id": 12}),
            ('«select!1,"Tokyo","Region"»', {**tokyo, "id": 1}),
            ('«select!500,300,"Tokyo","Region"»', {**tokyo, "x": 500, "y": 300}),
            # brackets anywhere else belong to the option or the name
            ('«select!1,"[2]","Region"»', {**tokyo, "id": 1, "option": "[2]", "text": "[2]"}),
            ('«select!1,[2],"Region"»', {**tokyo, "id": 1, "option": "[2]", "text": "[2]"}),
            ('«select!"[1]","Region"»', {**tokyo, "option": "[1]", "text": "[1]"}),
            ('«select![1],2024,"Region"»', {**tokyo, "id": 1, "option": "2024", "text": "2024"}),
        ):
            with self.subTest(raw=raw):
                self.check(raw, want)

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

    def test_a_flag_against_return_ends_the_text(self):
        cases = [(f'«{head}"hello",{flag}»', {**act, "text": "hello", key: False})
                 for flag in ("false", "noenter", "nosubmit", " False ")
                 for head, act, key in (("type!", {"action": "type"}, "enter"), ("type!5,6,clear,", {"action": "type", "x": 5, "y": 6, "clear": True}, "enter"),
                                        ("click_type!5,6,", {"action": "click_type", "x": 5, "y": 6}, "submit"))]
        cases += [
            ('«type!"hello",false,"Name"»', {"action": "type", "text": "hello", "enter": False, "control": "Name"}),
            ('«type!"hello",false', {"action": "type", "text": "hello", "enter": False}),
            ('«type!5,6,noenter,"hello"»', {"action": "type", "x": 5, "y": 6, "text": "hello", "enter": False}),
            ('«type!"he said "hi", false hope"»', {"action": "type", "text": 'he said "hi", false hope'}),
            ('«type!"he said "hi", false hope",false»', {"action": "type", "text": 'he said "hi", false hope', "enter": False}),
            ('«type!"f("a", false)",enter»', {"action": "type", "text": 'f("a", false)', "enter": True}),
            ('«type!"["a", false, "b"]"»', {"action": "type", "text": '["a", false, "b"]'}),
            ('«type!"say "no", noentering"»', {"action": "type", "text": 'say "no", noentering'}),
            ('«type!"false"»', {"action": "type", "text": "false"}),
        ]
        for raw, want in cases:
            with self.subTest(raw=raw):
                self.assertEqual(compact.parse_compact_action(raw), want)
                for size in (1, 2, 3, 7):
                    r = compact.CompactStreamReader()
                    live = "".join(e[1] for i in range(0, len(raw), size) for e in r.feed(raw[i:i + size]) if e[0] == "text")
                    self.assertEqual((r.result(), live), (want, want["text"]))
        self.assertEqual(compact.parse_compact_action("«type!false»"), {"action": "type", "text": "false"})  # nothing else it could be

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
        for raw in ('«click_type!500,400,"The new "10x', '«done!"Rated "good", ', '«done!"All', '«note!"x">done!"All', '«note!"x"', '«done!', '«select!7,"Large","Si'):
            for truncated in (False, True):
                with self.subTest(raw=raw, truncated=truncated):
                    self.assertIsNone(compact.parse_compact_action(raw, truncated=truncated))
        self.assertEqual(compact.parse_compact_action('«done!"All set»\n')["answer"], "All set")

    NO_END = [
        ('«done!"all 6 facts"', {"action": "done", "summary": "all 6 facts", "answer": "all 6 facts"}),
        ('«done!"all 6 facts" \n', {"action": "done", "summary": "all 6 facts", "answer": "all 6 facts"}),
        ('«done!"It is "fast""', {"action": "done", "summary": 'It is "fast"', "answer": 'It is "fast"'}),
        ('«note!"x">done!"y"', {"action": "done", "summary": "y", "answer": "y", "note": "x"}),
        ('«click!500,300', {"action": "click", "x": 500, "y": 300}),
        ('«click!500,300,"Save"', {"action": "click", "x": 500, "y": 300, "control": "Save"}),
        ('«note!"x">scroll!down,5\n', {"action": "scroll", "direction": "down", "notches": 5, "amount": 5, "note": "x"}),
        ('«click_type!375,48,"QUIC",submit', {"action": "click_type", "x": 375, "y": 48, "text": "QUIC", "submit": True}),
        ('«click_type!375,48,"QUIC"  ', {"action": "click_type", "x": 375, "y": 48, "text": "QUIC"}),
        ('«select!7,"Large","Size"', {"action": "select", "id": 7, "option": "Large", "text": "Large", "control": "Size"}),
        ('«back!', {"action": "back"}),
    ]

    def test_a_finished_reply_may_leave_out_the_end_mark(self):
        for raw, want in self.NO_END:
            with self.subTest(raw=raw):
                self.assertEqual(compact.parse_compact_action(raw), want)
                self.assertEqual(cdp_live._read_action(raw), want)
                for size in (1, 3, len(raw)):
                    r = compact.CompactStreamReader()
                    for i in range(0, len(raw), size):
                        r.feed(raw[i:i + size])
                    self.assertEqual(r.result(), want)

    def test_a_truncated_reply_without_the_end_mark_is_no_action(self):
        for raw, _ in self.NO_END:
            with self.subTest(raw=raw):
                self.assertIsNone(compact.parse_compact_action(raw, truncated=True))
                self.assertIsNone(cdp_live._read_action(raw, truncated=True))
                r = compact.CompactStreamReader()
                r.feed(raw)
                self.assertIsNone(r.result(truncated=True))
        self.assertEqual(compact.parse_compact_action('«click!500,300»', truncated=True), {"action": "click", "x": 500, "y": 300})
        self.assertIsNone(compact.parse_compact_action('«type!"« oui »', truncated=True))  # that » may be part of the text

    def check(self, raw, want):
        """The same action from the whole reply and from the stream, however it is cut up. Returns the events of the last way."""
        self.assertEqual(compact.parse_compact_action(raw), want)
        for size in (1, 2, 3, 7, len(raw)):
            r = compact.CompactStreamReader()
            events = [e for i in range(0, len(raw), size) for e in r.feed(raw[i:i + size])]
            self.assertEqual(r.result(), want)
        return events

    def stream(self, raw, size, truncated=False):
        """(action, text typed live, kinds of the other events)"""
        r = compact.CompactStreamReader()
        events = [e for i in range(0, len(raw), size) for e in r.feed(raw[i:i + size])]
        return r.result(truncated), "".join(e[1] for e in events if e[0] == "text"), [e[0] for e in events if e[0] != "text"]

    def test_stray_end_marks_after_a_text_without_its_quote_are_not_typed(self):
        click = {"action": "click_type", "x": 725, "y": 573}
        for head, want in (("click_type!725,573,", click), ("type!", {"action": "type"})):
            for text in ("hello.", 'He said "go" and left » for > right.'):
                for end in ("»>", "»»", "»", "»>>", "» >\n", "»>»>", "»>>>>"):
                    raw = f'«{head}"{text}{end}'
                    for size in (1, 2, 3, 7, len(raw)):
                        with self.subTest(raw=raw, size=size):
                            got, live, _ = self.stream(raw, size)
                            self.assertEqual((got, live), ({**want, "text": text}, text))
                            self.assertEqual(compact.parse_compact_action(raw), got)

    def test_a_command_after_stray_end_marks_ends_the_text(self):
        for end in ("»>", "»»", "» > "):
            raw = f'«type!"hello.{end}«done!"ok"»'
            for size in (1, 2, 3, 7):
                with self.subTest(raw=raw, size=size):
                    self.assertEqual(self.stream(raw, size), ({"action": "type", "text": "hello."}, "hello.", ["type_start", "type_end", "event", "event"]))
            self.check(f'«note!"a fact{end}«click!1,2»', {"action": "click", "x": 1, "y": 2, "note": "a fact"})

    def test_end_marks_inside_a_text_stay_there(self):
        for text in ("a »> b", "a »» b", "a »>", "»>", "x »>« y", "a »>«b» c", "a »>>>>>>>> b"):
            raw = f'«type!"{text}"»'
            for size in (1, 2, 3, 7):
                with self.subTest(raw=raw, size=size):
                    self.assertEqual(self.stream(raw, size), ({"action": "type", "text": text}, text, ["type_start", "type_end", "event"]))

    def test_a_run_of_end_marks_does_not_hold_typing_up(self):
        r = compact.CompactStreamReader()
        sent = "".join(e[1] for c in '«type!"a »' + ">" * 40 for e in r.feed(c) if e[0] == "text")
        self.assertEqual(sent, "a »" + ">" * 40)

    def test_stray_end_marks_of_a_truncated_reply_finish_nothing(self):
        for raw in ('«type!"hello.»>', '«type!"hello.»»', '«click_type!725,573,"hello.»>'):
            for size in (1, 2, 3, 7):
                with self.subTest(raw=raw, size=size):
                    got, live, kinds = self.stream(raw, size, truncated=True)
                    self.assertEqual((got, live, kinds), (None, "hello.", ["type_start"]))
            self.assertIsNone(compact.parse_compact_action(raw, truncated=True))

    def test_a_note_without_its_quote_ends_where_the_next_command_opens(self):
        fact = "Fact 4: QUIC version 1 standardized by IETF in May 2021 as RFC 9000 (supported by RFC 8999, 9001, 9002)"
        for gap in ("", "\n", " \n "):
            with self.subTest(gap=gap):
                self.check(f'«note!"{fact}»{gap}«done!"1) Aim Trainer: 219 ms"»',
                           {"action": "done", "summary": "1) Aim Trainer: 219 ms", "answer": "1) Aim Trainer: 219 ms", "note": fact})
                self.check(f'«note!"{fact}»{gap}«click_type!5,6,"hi",submit»',
                           {"action": "click_type", "x": 5, "y": 6, "text": "hi", "submit": True, "note": fact})

    def test_a_command_after_a_note_may_leave_out_its_open_mark(self):
        fact = "Remaining 13, target center at approximately (207,430)"
        click = {"action": "click", "x": 207, "y": 430, "note": fact}
        typed = {"action": "click_type", "x": 10, "y": 20, "text": "hi", "note": fact}
        for gap in ("", "\n", " \n "):
            for end in ("", "»"):
                with self.subTest(gap=gap, end=end):
                    self.check(f'«note!"{fact}"»{gap}click!207,430{end}', click)
                    events = self.check(f'«note!"{fact}"»{gap}click_type!10,20,"hi"{end}', typed)
                    self.assertEqual("".join(e[1] for e in events if e[0] == "text"), "hi")
        for raw, want in (
            ('scroll!down,5', {"action": "scroll", "direction": "down", "notches": 5, "amount": 5}),
            ('double!1,2', {"action": "double_click", "x": 1, "y": 2}),
            ('scroll_click![13]', {"action": "scroll_click", "id": 13}),
            ('key!ctrl+f', {"action": "key", "combo": "ctrl+f", "name": "ctrl+f"}),
            ('back!', {"action": "back"}),
            ('done!"219 ms"', {"action": "done", "summary": "219 ms", "answer": "219 ms"}),
            ('note!"b"»click!1,2', {"action": "click", "x": 1, "y": 2, "note": "a; b"}),
            ('click!1,2 «click!3,4»', {"action": "click", "x": 1, "y": 2}),
        ):
            with self.subTest(raw=raw):
                self.check(f'«note!"a"»{raw}', {"note": "a", **want})
        self.assertIsNone(compact.parse_compact_action('«note!"a"»click!207,43', truncated=True))  # more digits may have been cut off
        self.assertEqual(compact.parse_compact_action('«note!"a"»click!207,430»', truncated=True), {"action": "click", "x": 207, "y": 430, "note": "a"})

    def test_a_command_without_its_open_mark_types_live(self):
        r = compact.CompactStreamReader()
        self.assertEqual(r.feed('«note!"a"»\nclick_ty'), [("event", {"action": "note", "note": "a"})])
        self.assertEqual(r.feed('pe!10,20,"h'), [("type_start", {"action": "click_type", "x": 10, "y": 20}), ("text", "h")])
        self.assertEqual(r.feed("i"), [("text", "i")])
        self.assertEqual(r.feed('",submit»'), [("type_end", ""), ("event", {"action": "click_type", "x": 10, "y": 20, "text": "hi", "submit": True})])

    def test_prose_is_no_command_without_an_open_mark(self):
        for raw in ("click!1,2", "I will click!1,2 «", 'type!"hi"»'):  # nothing before it
            with self.subTest(raw=raw):
                self.assertIsNone(compact.parse_compact_action(raw))
        for prose in ("Now I click!1,2", "Done! I clicked it", "Done! I clicked it»", "Wait! There is more", 'Type! I would type "hi"', "click!1,2 to hit it", "a click!1,2"):
            with self.subTest(prose=prose):
                raw = f'«note!"a"»{prose}'
                self.assertIsNone(compact.parse_compact_action(raw))
                self.assertEqual(compact.extract_compact_note(raw), "a")
                events = self.check(f'{raw} «click!3,4»', {"action": "click", "x": 3, "y": 4, "note": "a"})
                self.assertNotIn("type_start", [e[0] for e in events])
        self.check('«note!"a"»Wait! «click!3,4»', {"action": "click", "x": 3, "y": 4, "note": "a"})

    def test_nothing_after_the_action_is_a_second_command(self):
        want = {"action": "click", "x": 1, "y": 2}
        for raw, note in (('«click!1,2»', {}), ('«note!"a">click!1,2»', {"note": "a"}), ('«note!"a"»click!1,2»', {"note": "a"}), ('«click!1,2»«note!"a"»', {"note": "a"})):
            for tail in ('click!3,4', '\ntype!"hi"»', ' click_type!3,4,"hi"', " Done! It worked"):
                with self.subTest(raw=raw, tail=tail):
                    events = self.check(raw + tail, {**want, **note})
                    self.assertEqual([e[1]["action"] for e in events if e[0] == "event" and e[1]["action"] != "note"], ["click"])
                    self.assertNotIn("type_start", [e[0] for e in events])

    def test_quoted_marks_in_a_text_do_not_end_it(self):
        for text in ("« oui » « non »", "«a»«b»", "« oui »\n« click here »", "»«"):
            with self.subTest(text=text):
                events = self.check(f'«click_type!5,6,"{text}",submit»', {"action": "click_type", "x": 5, "y": 6, "text": text, "submit": True})
                self.assertEqual("".join(e[1] for e in events if e[0] == "text"), text)
        for raw in ('«note!"a»«', '«note!"a»«don', '«note!"a»«done'):
            with self.subTest(raw=raw):
                self.assertIsNone(compact.parse_compact_action(raw))
                self.assertIsNone(compact.parse_compact_action(raw, truncated=True))

    def test_a_note_without_an_action_is_no_action_but_is_not_lost(self):
        for raw, note in (
            ('«note!"CMU founded 1900"»', "CMU founded 1900"),
            ('«note!"flags: --spec dflash2">', "flags: --spec dflash2"),
            ('«note!"the "Pro" costs $5"»', 'the "Pro" costs $5'),
            ('«note!"a"»\n«note!"b"»', "a; b"),
            ('<think>«note!"no"»</think><<note!"yes">>', "yes"),
        ):
            for truncated in (False, True):  # the note itself is complete either way
                with self.subTest(raw=raw, truncated=truncated):
                    self.assertIsNone(compact.parse_compact_action(raw, truncated=truncated))
                    self.assertEqual(compact.extract_compact_note(raw, truncated=truncated), note)
        for size in (1, 3, 50):
            r = compact.CompactStreamReader()
            raw = '«note!"CMU founded 1900"»'
            for i in range(0, len(raw), size):
                r.feed(raw[i:i + size])
            self.assertIsNone(r.result())
            self.assertEqual(r.only_note(), "CMU founded 1900")

    def test_only_a_finished_note_without_an_action_counts(self):
        self.assertEqual(compact.extract_compact_note('«note!"CMU founded 1900"'), "CMU founded 1900")
        for raw in ('«note!"CMU founded 1900"', '«note!"CMU founded 1900', '«note!"CMU founded 1900»'):
            with self.subTest(raw=raw):
                self.assertEqual(compact.extract_compact_note(raw, truncated=True), "")
        for raw in ("", "no idea", '«note!"CMU fou', '«note!""»', '«note!"x">scroll!down,5»', '«click!500,300»'):
            with self.subTest(raw=raw):
                self.assertEqual(compact.extract_compact_note(raw), "")

    def test_a_semicolon_may_follow_a_note(self):
        fact = "QUIC infobox RFCs: 9000, 8999, 9001, 9002 — need to confirm which standardized QUIC version 1 (likely RFC 9000)"
        scroll = {"action": "scroll", "direction": "down", "notches": 4, "amount": 4}
        for gap in ("; ", ";", " ;\n"):
            with self.subTest(gap=gap):
                self.check(f'«note!"{fact}"{gap}scroll!down,4»', {**scroll, "note": fact})
        self.check('«note!"a; b"; click_type!5,6,"c; d",submit»', {"action": "click_type", "x": 5, "y": 6, "text": "c; d", "submit": True, "note": "a; b"})

    def test_a_semicolon_inside_a_text_stays_there(self):
        scroll = {"action": "scroll", "direction": "down", "notches": 4, "amount": 4}
        for raw, want in (
            ('«note!"a; b">scroll!down,4»', {**scroll, "note": "a; b"}),
            ('«note!"a; scroll!up,2">scroll!down,4»', {**scroll, "note": "a; scroll!up,2"}),
            ('«note!"the "Pro"; costs $5">scroll!down,4»', {**scroll, "note": 'the "Pro"; costs $5'}),
            ('«note!a; b>scroll!down,4»', {**scroll, "note": "a; b"}),
            ('«click_type!10,20,"if (x) { ok = true; }"»', {"action": "click_type", "x": 10, "y": 20, "text": "if (x) { ok = true; }"}),
            ('«click_type!10,20,"say "a"; scroll!down,4"»', {"action": "click_type", "x": 10, "y": 20, "text": 'say "a"; scroll!down,4'}),
            ('«type!"echo "a"; key!b",enter»', {"action": "type", "text": 'echo "a"; key!b', "enter": True}),
            ('«done!"a; b"»', {"action": "done", "summary": "a; b", "answer": "a; b"}),
            ('«done!"it says "a"; click!b"»', {"action": "done", "summary": 'it says "a"; click!b', "answer": 'it says "a"; click!b'}),
        ):
            with self.subTest(raw=raw):
                self.check(raw, want)

    def test_json_that_quotes_an_open_mark_stays_json(self):
        raw = '{"action":"done","summary":"The button says «Click! now"}'
        self.assertEqual(cdp_live._read_action(raw), json.loads(raw))

    def test_prompts_ask_for_the_end_mark_and_notes(self):
        for prompt in (compact.COMPACT_CDP_SYSTEM_PROMPT, compact.COMPACT_NATIVE_SYSTEM_PROMPT):
            self.assertIn("Always end it with », never with >", prompt)
            self.assertIn('ALWAYS put note!"..."> before the command', prompt)
            for line in prompt.splitlines():
                for example in line.split("«")[1:]:
                    self.assertIn("»", example)

    def test_the_text_only_prompt_shows_the_name_and_the_heading_jump(self):
        lines = compact.COMPACT_TEXT_ONLY_PROMPT.splitlines()
        self.assertIn('«scroll!"Reviews"»   straight to a heading listed under Headings off the picture', lines)
        self.assertEqual(compact.COMPACT_TEXT_ONLY_PROMPT.count('«scroll!"Reviews"»'), 1)
        self.assertIn("always end with that control's name in quotes", compact.COMPACT_TEXT_ONLY_PROMPT)
        for start, name in (("«click!", "Archive"), ("«click_type!", "City"), ("«select!", "Colour"), ("«scroll_click!", "Imprint")):
            with self.subTest(start=start):
                line = next(ln for ln in lines if ln.startswith(start))
                self.assertTrue(line.split("»")[0].endswith(f',"{name}"'), line)
        self.assertIn("[list]", next(ln for ln in lines if ln.startswith("«select!")))

    def test_prompts_say_when_to_wait_and_when_to_stop_repeating(self):
        for prompt, wait in ((compact.COMPACT_CDP_SYSTEM_PROMPT, "use «wait!3» to «wait!10»"), (cdp_live._LIVE_CUA_SYSTEM_PROMPT, "use wait with 3 to 10 seconds")):
            self.assertEqual((prompt.count(wait), prompt.count("NO_CHANGE twice in a row")), (1, 1))

    def test_prompts_say_what_disabled_means_and_to_check_the_exact_condition(self):
        for prompt in (compact.COMPACT_CDP_SYSTEM_PROMPT, cdp_live._LIVE_CUA_SYSTEM_PROMPT):
            for rule in ("Controls tagged [disabled] cannot be clicked", "verify the exact condition asked for", "carry it out immediately, before re-checking history or extra tabs"):
                self.assertEqual(prompt.count(rule), 1, rule)

    def test_prompts_keep_the_state_of_the_screen_out_of_the_notes(self):
        rule = "Facts for the answer only, never where things are on the screen or what you will do next"
        for prompt in (compact.COMPACT_CDP_SYSTEM_PROMPT, compact.COMPACT_NATIVE_SYSTEM_PROMPT, cdp_live._LIVE_CUA_SYSTEM_PROMPT):
            self.assertEqual(prompt.count(rule), 1)

    def test_the_native_prompts_share_their_rules_on_failure_and_on_done(self):
        self.assertIn("hit something else than you meant, try something different", compact.COMPACT_NATIVE_SYSTEM_PROMPT)
        for prompt in (compact.COMPACT_NATIVE_SYSTEM_PROMPT, native_live.SYSTEM_PROMPT):
            self.assertIn("try something different", prompt)
            self.assertIn("Before done, check every part of the goal against the picture and your notes. Copy names and numbers exactly as shown.", prompt)

    def test_prompts_ask_for_escaped_quotes(self):
        for prompt in (compact.COMPACT_CDP_SYSTEM_PROMPT, compact.COMPACT_NATIVE_SYSTEM_PROMPT):
            self.assertIn('write a double quote as \\" and a new line as \\n', prompt)


class RetryTests(unittest.TestCase):
    def ask(self, replies, ends=(), stream=True, compact_mode=True):
        """(action or the NoAction raised, requests made, lines logged)"""
        logs = []
        with _SseServer([[r] for r in replies], chunk_delay=0, ends=ends) as srv, mock.patch.object(cdp_live, "_append_live_log", logs.append):
            vlm = cdp_live.LiveCuaVlmClient(srv.url, "m", compact=compact_mode, stream=stream)
            try:
                # With the callbacks the stream reader parses the reply, as in a real run
                got = vlm.next_action("go", b"", 1000, 1000, on_type_start=lambda a: False, on_text_chunk=lambda t: False)
            except cdp_live.NoAction as exc:
                got = exc
            finally:
                vlm.close()
        return got, srv.bodies, logs

    def test_a_finished_reply_without_the_end_mark_is_not_asked_again(self):
        for stream in (True, False):
            for raw, want in CompactParserTests.NO_END:
                with self.subTest(raw=raw, stream=stream):
                    got, bodies, logs = self.ask([raw], stream=stream)
                    self.assertEqual({k: got.get(k) for k in want}, want)
                    self.assertEqual((len(bodies), logs), (1, []))

    def test_a_truncated_reply_is_asked_again(self):
        for stream in (True, False):
            for raw in ('«click!500,30', '«click_type!375,48,"QUIC",submit', '«click_type!375,48,"QU', '«done!"all 6 facts"', '«done!"all 6'):
                with self.subTest(raw=raw, stream=stream):
                    got, bodies, logs = self.ask([raw, "«click!700,800»"], ends=("length",), stream=stream)
                    self.assertEqual((got["action"], got["x"], got["y"]), ("click", 700, 800))
                    self.assertEqual(len(bodies), 2)
                    self.assertIn("cut off", bodies[1]["messages"][-1]["content"])
                    shown = raw.replace('"QUIC"', '"<typed>"').replace('"QU', '"<typed>')
                    self.assertEqual(logs, [f"VLM_RETRY compact=True tools=False ended=length cut=False raw={shown!r}"])

    def test_a_note_without_an_action_is_kept_for_the_retried_one(self):
        cmu = "CMU founded 1900"
        for stream in (True, False):
            for first, second, note in (
                (f'«note!"{cmu}"»', '«click_type!375,48,"QUIC",submit»', cmu),
                (f'«note!"{cmu}">', '«click_type!375,48,"QUIC",submit»', cmu),
                (f'«note!"{cmu}"»', '«note!"QUIC is next">click_type!375,48,"QUIC",submit»', f"{cmu}; QUIC is next"),
                (f'«note!"{cmu}"»', f'«note!"{cmu}">click_type!375,48,"QUIC",submit»', cmu),
                (f'«note!"{cmu}"»', f'«note!"{cmu}, in May">click_type!375,48,"QUIC",submit»', f"{cmu}, in May"),
                (f'«note!"{cmu}"»', '{"action":"click_type","x":375,"y":48,"text":"QUIC","submit":true}', cmu),
            ):
                with self.subTest(first=first, second=second, stream=stream):
                    got, bodies, logs = self.ask([first, second], stream=stream)
                    self.assertEqual((got["action"], got["x"], got["y"], got["text"], got["submit"]), ("click_type", 375, 48, "QUIC", True))
                    self.assertEqual(got["note"], note)
                    self.assertEqual((len(bodies), len(logs)), (2, 1))
                    self.assertTrue(bodies[1]["messages"][-1]["content"].startswith("Your note was saved. Now output ONLY the next action command"))

    def test_a_note_that_was_cut_off_is_not_kept(self):
        for stream in (True, False):
            for raw in ('«note!"CMU founded 19', '«note!"CMU founded 1900"'):
                with self.subTest(raw=raw, stream=stream):
                    got, bodies, _ = self.ask([raw, "«click!700,800»"], ends=("length",), stream=stream)
                    self.assertEqual((got["action"], got.get("note")), ("click", None))
                    self.assertNotIn("note was saved", bodies[1]["messages"][-1]["content"])

    def test_a_second_truncated_reply_is_no_action_either(self):
        got, bodies, _ = self.ask(["«click!500,30", "«click!500,30"], ends=("length", "length"))
        self.assertIsInstance(got, cdp_live.NoAction)
        self.assertEqual(len(bodies), 2)

    def test_a_cut_answer_is_kept_when_the_retry_gives_none(self):
        got, bodies, logs = self.ask(['«done!"all 6 facts"» and', "no idea"], ends=("length",))
        self.assertEqual((got["action"], got["answer"], len(bodies)), ("done", "all 6 facts", 2))
        self.assertIn("cut=True", logs[0])

    def test_the_retry_log_has_no_secrets(self):
        key = "sk-" + "a1B2c3D4" * 4
        for compact_mode in (True, False):
            with self.subTest(compact=compact_mode):
                _, _, logs = self.ask([f"The password is hunter2 and the key {key} " + "x " * 200, '«done!"ok"»'], compact_mode=compact_mode)
                self.assertEqual(len(logs), 1)
                self.assertTrue(logs[0].startswith(f"VLM_RETRY compact={compact_mode} tools=False ended=stop cut=False raw="), logs[0])
                self.assertIn("<secret>", logs[0])
                self.assertNotIn("hunter2", logs[0])
                self.assertNotIn(key[:12], logs[0])
                self.assertLess(len(logs[0]), 260)

    def test_the_retry_log_never_has_what_was_to_be_typed(self):
        for raw, shown in (
            ('«click_type!500,400,"hunter2",submit', '«click_type!500,400,"<typed>",submit'),
            ('«click_type!500,400,"hun"ter2', '«click_type!500,400,"<typed>'),
            ('«click_type!500,400,hunter2', '«click_type!500,400,<typed>'),
            ('«note!"typing hunter2"; type!"hunter2",enter', None),
            ('«note!"typing hunter2"»type!"hunter2",enter', None),
            ('«click_type(500,400,"hunter2")', None),
            ('I will type "hunter2" there', None),
            ('{"action":"click_type","x":500,"y":400,"text":"hunter2","submit":true', '{"action":"click_type","x":500,"y":400,"text":"<typed>","submit":true'),
            ('{"note":"it is hunter2","action":"type","text":"hun"ter2","why":"log in with hunter2"', None),
            ("{'text': 'hunter2', 'x': 5", None),
            ("<function=type <parameter=text>hunter2", None),
            ("<parameter=text>hunter2</parameter>", None),
            ("text: hunter2", None),
        ):
            for compact_mode in (True, False):
                with self.subTest(raw=raw, compact=compact_mode):
                    got, _, logs = self.ask([raw, raw], ends=("length", "length"), compact_mode=compact_mode)
                    if isinstance(got, cdp_live.NoAction):  # its message is logged as well
                        logs.append(str(got))
                    for line in logs:
                        self.assertNotRegex(line, "hunter2|ter2|hun\\b")
                    if compact_mode:
                        self.assertEqual(len(logs), 2, logs)
                        self.assertIn(repr(shown) if shown else "<typed>", logs[0])
        self.assertEqual(cdp_live._loggable_reply('{"action":"type","text":"1234"'), '{"action":"type","text":"<typed>"')
        self.assertEqual(cdp_live._loggable_reply('«note!"x"; scroll!down'), '«note!"x"; scroll!down')


class PartlyTypedTests(unittest.TestCase):
    """A reply that broke off after a part of it was typed live is never asked for again: that part is the action."""

    def ask(self, chunks, end="length", start=True, take=lambda t: True):
        """(action, prefixes given to on_type_start, texts given to on_text_chunk, requests made, lines logged)"""
        starts, texts, logs = [], [], []
        with _SseServer([chunks, ["«click!700,800»"]], chunk_delay=0, ends=(end,)) as srv, mock.patch.object(cdp_live, "_append_live_log", logs.append):
            vlm = cdp_live.LiveCuaVlmClient(srv.url, "m", compact=True, stream=True)
            self.addCleanup(vlm.close)
            got = vlm.next_action("go", b"", 2000, 500, on_type_start=lambda p: starts.append(dict(p)) or start, on_text_chunk=lambda t: texts.append(t) or take(t))
        return got, starts, texts, len(srv.bodies), logs

    def test_what_was_typed_is_the_action(self):
        for end, chunks in (
            ("length", ['«click_type!725,573,"', "Hello ", "there"]),
            ("length", ['«click_type!725,573,"', "Hello ", 'there"']),
            ("length", ['«click_type!725,573,"', "Hello ", "there»>"]),  # the marks were never typed
            ("length", ['«click_type!725,573,"', "Hello ", 'there",submit']),
            ("stop", ['«click_type!725,573,"', "Hello ", "there"]),
        ):
            with self.subTest(end=end, chunks=chunks):
                got, starts, texts, requests, logs = self.ask(chunks, end)
                self.assertEqual(requests, 1)
                self.assertEqual("".join(texts), "Hello there")
                self.assertEqual(starts, [{"action": "click_type", "x": 1450, "y": 286}])  # scaled once, and the action has the same place
                want = {"action": "click_type", "x": 1450, "y": 286, "text": "Hello there", "enter": False, "submit": False,
                        "_streamed_chars": len("Hello there"), "_streamed_clicked": True, "_streamed_partial": True}
                self.assertEqual({k: got.get(k) for k in want}, want)
                self.assertEqual(len(logs), 1)
                self.assertTrue(logs[0].startswith(f"VLM_PARTIAL ended={end} chars=11 clicked=True"), logs)
                self.assertNotIn("Hello", logs[0])

    def test_a_stray_end_is_a_whole_action(self):
        got, _, texts, requests, logs = self.ask(['«click_type!725,573,"', "Hello", ".»", ">"], "stop")
        self.assertEqual((got["text"], "".join(texts), requests, logs), ("Hello.", "Hello.", 1, []))
        self.assertEqual((got["x"], got["y"], got["_streamed_chars"], got["_streamed_clicked"]), (1450, 286, 6, True))
        self.assertNotIn("_streamed_partial", got)

    def test_a_click_alone_counts_as_well(self):
        got, _, _, requests, _ = self.ask(['«note!"a fact">click_type!725,573,"'])
        self.assertEqual((requests, got["text"], got["_streamed_chars"], got["_streamed_clicked"], got["note"]), (1, "", 0, True, "a fact"))

    def test_text_without_a_place(self):
        got, _, _, requests, _ = self.ask(['«type!"', "Hello"])
        self.assertEqual((requests, got["action"], got["text"], got["_streamed_chars"], got["_streamed_clicked"]), (1, "type", "Hello", 5, False))
        self.assertNotIn("x", got)

    def test_only_what_was_let_through_is_in_it(self):
        got, _, _, requests, _ = self.ask(['«click_type!725,573,"', "Hello ", "there ", "you"], take=lambda t: t != "there ")
        self.assertEqual((requests, got["text"], got["_streamed_chars"]), (1, "Hello ", 6))

    def test_json_in_the_typed_text_is_not_the_action(self):
        got, _, _, requests, _ = self.ask(['«click_type!725,573,"', '{"action":"click","x":1,"y":2} and'])
        self.assertEqual((requests, got["action"], got["text"]), (1, "click_type", '{"action":"click","x":1,"y":2} and'))

    def test_nothing_typed_live_is_asked_again(self):
        got, _, _, requests, _ = self.ask(['«click_type!725,573,"', "Hello"], start=False)
        self.assertEqual((requests, got["action"]), (2, "click"))
        self.assertNotIn("_streamed_chars", got)

    def test_a_second_command_is_not_typed_live(self):
        for first, want in (("«click!1,2»", "click"), ('«done!"ok"»', "done")):
            with self.subTest(first=first):
                got, starts, texts, _, _ = self.ask([first, '«click_type!725,573,"', 'Hello"»'], "stop")
                self.assertEqual((got["action"], starts, texts), (want, [], []))
                self.assertNotIn("_streamed_clicked", got)


class StreamingCdpTests(unittest.TestCase):
    def test_a_reply_that_breaks_off_while_typing_is_not_typed_twice(self):
        class Page(BlankPage):
            typed, clicks, clears, submits = "", 0, 0, 0

            def page_text(self):
                return ["Compose", self.typed]

            def quick_sig(self):
                return (self.url, 0, len(self.typed), 0)

            def page_map(self):
                return {"url": self.url, "title": "Compose", "vw": 1000, "vh": 800, "visible": [{"name": "Body", "role": "input", "x": 500, "y": 320, "w": 400, "h": 40}], "offscreen": []}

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

            def dispatch_text(self, text, submit=False, clear=False):
                self.typed, self.clears, self.submits = self.typed + text, self.clears + clear, self.submits + submit

        for end, tail in (("length", "world"), ("stop", "world"), ("length", 'world",submit')):
            with self.subTest(end=end, tail=tail):
                cdp = Page()
                script = [['«click_type!500,400,"', "Hello ", tail], ['«done!"typed"»']]
                with _SseServer(script, chunk_delay=0, ends=(end,)) as srv, mock.patch.multiple(cdp_live, EFFECT_S=0.2, LINK_WAIT_S=0.2, SLOW_EFFECT_S=0.2):
                    cfg = runner.VLMConfig(base_url=srv.url, model="m", live_compact_actions=True, live_stream_actions=True, live_thinking="none", live_step_thinking="none")
                    res = cdp_live.run_live_cdp_goal("type hello world", {"ws_url": "fake", "url": "https://example.com/", "title": "Compose"},
                                                     cdp_client=cdp, vlm_config=cfg, max_steps=4, isolated=True)
                self.assertTrue(res["ok"], res)
                self.assertEqual((cdp.typed, cdp.clicks, cdp.clears, cdp.submits), ("Hello world", 1, 1, 0))
                self.assertIs(res["steps"][0]["result"]["changed"], True)
                self.assertIn("your reply broke off there", json.dumps(srv.bodies[1]))  # the next turn, not a retry
                self.assertNotIn("Output ONLY one valid", json.dumps(srv.bodies[1]))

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

    def run_editor(self, script, ends=(), **more):
        """(result, input calls, request bodies) of a run in a text editor."""
        win = {"address": "0x2", "class": "org.gnome.TextEditor", "title": "Notes", "rect": [100, 50, 1000, 800], "workspace": 1, "pid": 4000002, "focused": True}
        st = {"ok": True, "windows": [win], "cursor": {"x": 500, "y": 400}, "layers": [], "monitors": [{"name": "A", "x": 0, "y": 0, "width": 2000, "height": 1000, "activeWorkspace": 1}]}
        inputs = []

        def rpc(method, p=None):
            p = p or {}
            if method == "state":
                return {**st, "windows": [dict(win)]}
            if method == "capture":
                with open(p["out_path"], "wb") as fh:
                    fh.write(_jpeg(len(inputs)))
                return {"ok": True, "region": p["region"]}
            if method == "ax.tree":
                return {"ok": True, "items": []}
            if method.startswith("input."):
                inputs.append((method, p.get("text") or p.get("combo") or (p.get("x"), p.get("y"))))
                if p.get("x") is not None:
                    st["cursor"] = {"x": p["x"], "y": p["y"]}
            return {"ok": True}

        with _SseServer(script, chunk_delay=0, ends=ends) as srv:
            vlm = native_live.NativeVlmClient(base_url=srv.url, model="m", compact=True, stream=True)
            self.addCleanup(vlm.close)
            res = native_live.run_live_native_goal("type alpha beta", native_live.window_match(win, st), rpc_fn=rpc, vlm_client=vlm, target="bg:t", prompt_fn=lambda pid: "", **more)
        return res, inputs, srv.bodies

    def test_native_does_not_repeat_a_reply_that_breaks_off_while_typing(self):
        click = ("input.click", (600, 450))  # once scaled, once moved to where the window is
        for chunks, want, said in (
            (['«type!500,500,"', "Alpha ", "Beta"], [click, ("input.type", "Alpha "), ("input.type", "Beta")], "typed only a part, starting 'Alpha Beta'"),
            (['«type!"', "Alpha ", "Beta"], [("input.type", "Alpha "), ("input.type", "Beta")], "typed only a part, starting 'Alpha Beta'"),
            (['«type!500,500,"'], [click], "clicked the field, but typed nothing"),
        ):
            for end in ("length", "stop"):
                with self.subTest(chunks=chunks, end=end):
                    res, inputs, bodies = self.run_editor([chunks, ['«done!"typed"»']], ends=(end,))
                    self.assertTrue(res["ok"], res)
                    self.assertEqual(inputs, want)
                    self.assertIs(res["steps"][0]["result"]["changed"], True)
                    sent = json.dumps(bodies[1])
                    self.assertIn(said, sent)
                    self.assertIn("your reply broke off there", sent)

    def test_native_counts_a_whole_live_typed_action_but_not_a_part(self):
        with mock.patch.object(native_live.NativeVlmClient, "carried_out", lambda *a, **k: True):
            res, inputs, bodies = self.run_editor([['«type!"', 'Alpha"»']], step_count=1)
            self.assertEqual((res["status"], len(inputs), len(bodies)), ("done", 1, 1), res)
            res, inputs, bodies = self.run_editor([['«type!"', "Alpha"], ['«type!"', ' Beta"»']], ends=("length",), step_count=1)
            self.assertEqual((res["status"], inputs, len(bodies)), ("done", [("input.type", "Alpha"), ("input.type", " Beta")], 2), res)


if __name__ == "__main__":
    unittest.main()
