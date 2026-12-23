"""Keys that really press, honest endings, waiting for in-place navigation, and controls out of view."""
import isolate  # noqa: F401  first: keeps logs out of ~/.local/state
import http.server
import os
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "lib"))
import oma_use_cdp_live as L  # noqa: E402
import oma_use_world as W  # noqa: E402
from test_skydive_stage import _headless_page  # noqa: E402

HOME = """<title>Home</title><style>body{margin:0;font:16px sans-serif} .b{position:absolute;left:20px;width:200px;height:40px}</style>
<a class=b style="top:20px" id=issues href="/issues">Issues</a>
<button class=b style="top:80px" id=dead onclick="n++">Dead</button>
<button class=b style="top:140px" id=slow onclick="n++;setTimeout(()=>out.textContent='Now it is here',700)">Slow</button>
<form action="/found"><input class=b style="top:200px" name=q aria-label="Search box"><button class=b style="top:260px" id=go>Go</button></form>
<form action="/bought"><input class=b style="top:320px" name=c aria-label="Coupon"><button class=b style="top:380px">Pay now</button></form>
<a class=b style="top:440px" href="/late">Late</a>
<a class=b style="top:480px" href="/later">Later</a><p id=out style="position:absolute;top:520px"></p>
<a style="position:absolute;top:2600px;left:20px" href="/talk">Discussions</a>
<input style="position:absolute;top:2700px;left:20px" aria-label="Filter names">
<div style="height:3000px"></div>
<script>var n=0; issues.onclick=(e)=>{e.preventDefault();n++;setTimeout(()=>{history.pushState({},'','/issues');out.textContent='All issues are listed here'},550)}</script>"""
LONG = "<title>Long</title><body style='margin:0'><div style='height:23576px;background:linear-gradient(red,blue)'>start</div>end"
BOUNCE = """<title>Bounce</title><body style="margin:0"><button id=b style="position:absolute;left:20px;top:80px;width:200px;height:40px;background:#fff">Later</button>
<h1 id=h style="position:absolute;top:200px">First view</h1><script>var n=0,v=0;b.onclick=()=>{n++;v=1-v;h.textContent=v?'Second view of the banner':'First view';h.style.background=v?'#000':'#fff'}</script>"""


PAGES: dict[str, str] = {}  # more pages, for the tests built on this site


class _Site(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        path = self.path.split("?")[0]
        if path == "/late":
            time.sleep(0.5)
        elif path == "/later":
            time.sleep(3)
        body = {**PAGES, "/": HOME, "/long": LONG, "/bounce": BOUNCE}.get(path, f"<title>{path}</title><h1>This is {self.path}</h1>")
        self.send_response(200)
        self.send_header("Content-Type", "text/html")
        self.end_headers()
        self.wfile.write(body.encode())

    def log_message(self, *a):
        pass


class Vlm(L.LiveCuaVlmClient):
    text_only = False  # one answer per turn; test_text_lane.py asks without a picture

    def __init__(self, *acts):
        super().__init__(base_url="http://127.0.0.1:9/v1", model="none")
        self.acts, self.prompts = list(acts), []

    def next_action(self, prompt_text, *a, **k):
        self.prompts.append(prompt_text)
        act = self.acts.pop(0) if len(self.acts) > 1 else self.acts[0]
        return dict(act(prompt_text) if callable(act) else act)

    # what the model would say; the tests in test_harness_honest.py set these
    def carried_out(self, goal, did, times=1):
        return True


def click(y, why="press it", **more):
    return {"action": "click", "x": 100, "y": y, "why": why, **more}


DONE = {"action": "done", "summary": "ok"}


class Keys(unittest.TestCase):
    def test_every_named_key_has_its_code(self):
        want = {"End": (35, "End"), "Home": (36, "Home"), "PageDown": (34, "PageDown"), "page up": (33, "PageUp"), "ArrowLeft": (37, "ArrowLeft"),
                "Up": (38, "ArrowUp"), "right": (39, "ArrowRight"), "ArrowDown": (40, "ArrowDown"), "Backspace": (8, "Backspace"),
                "Delete": (46, "Delete"), "Esc": (27, "Escape"), "Tab": (9, "Tab"), "Enter": (13, "Enter"), "Space": (32, "Space"),
                "F1": (112, "F1"), "F12": (123, "F12"), "a": (65, "KeyA"), "7": (55, "Digit7")}
        for name, (vk, code) in want.items():
            key, got_code, got_vk, _, mods = L.parse_key(name)
            self.assertEqual((got_vk, got_code, mods), (vk, code, 0), name)
        self.assertEqual(L.parse_key("Return")[3], "\r")
        for combo, mods in {"ctrl+a": 2, "Alt+F4": 1, "ctrl+shift+Tab": 10, "Control+End": 2, "meta+c": 4}.items():
            self.assertEqual(L.parse_key(combo)[4], mods, combo)
            self.assertEqual(L.parse_key(combo)[3], "", combo)  # a shortcut never types its letter
        for name, key in {"back": "BrowserBack", "Alt+ArrowLeft": "BrowserBack", "alt+left": "BrowserBack",
                          "forward": "BrowserForward", "Alt+ArrowRight": "BrowserForward"}.items():
            self.assertEqual(L.parse_key(name)[0], key, name)

    def test_unknown_keys_are_refused(self):
        for name in ("", " ", "Foo", "F13", "hyper+x", "ctrl+", "\u00e9"):
            with self.assertRaises(L.InvalidKey, msg=name):
                L.parse_key(name)


class Learning(unittest.TestCase):
    def test_what_our_tool_did_wrong_is_not_held_against_the_site(self):
        for name, outcome in (("key", "NO_CHANGE (INVALID_KEY: unknown key 'Foo', nothing was pressed)"), ("key", "key End -> NO_CHANGE"),
                              ("click", "NO_CHANGE (not clicked: 'Later' was already tried 2 times)")):
            self.assertTrue(W._harness_fault(name, outcome), outcome)
        for name, outcome in (("click", "clicked 'Buy' -> NO_CHANGE"), ("key", "key End"), ("click", "NO_CHANGE (offscreen element [3] not found)")):
            self.assertFalse(W._harness_fault(name, outcome), outcome)

    def test_a_key_the_page_did_not_answer_is_no_friction(self):
        step = {"event": "run.step", "run_id": 1, "url": "https://shop.example/", "title": "t", "visual_diff": 0.0}
        got = W.extract_events([{"event": "run.start", "run_id": 1, "goal": "g"},
                                {**step, "step": 1, "action": {"action": "key", "combo": "Escape"}, "outcome": "key Escape"},
                                {**step, "step": 2, "action": {"action": "done"}, "outcome": ""}])
        self.assertFalse(got["shop.example"]["friction"])

    def test_the_lesson_material_leaves_those_steps_out(self):
        steps = [("key", {"combo": "Foo"}, "NO_CHANGE (INVALID_KEY: unknown key 'Foo', nothing was pressed)"),
                 ("key", {"combo": "End"}, "key End -> NO_CHANGE"),
                 ("click", {"x": 5, "y": 5, "why": "open menu"}, "clicked 'Menu' -> NO_CHANGE")]
        text = str(W.extract_events([{"event": "run.start", "run_id": 1, "goal": "g"}] + [
            {"event": "run.step", "run_id": 1, "step": i, "url": "https://shop.example/", "title": "t",
             "action": {"action": name, **args}, "outcome": outcome} for i, (name, args, outcome) in enumerate(steps, 1)]))
        self.assertIn("Menu", text)
        self.assertEqual(text.count("NO_VISUAL_CHANGE"), 1)  # the dead button, not our keys
        self.assertNotIn("] key", text)


class Wire(unittest.TestCase):
    def test_a_timeout_inside_a_message_does_not_garble_the_next_one(self):
        import socket
        here, there = socket.socketpair()
        cdp = L.CdpPageClient("ws://127.0.0.1:9/x")
        cdp._sock = here
        here.settimeout(0.05)
        body = b'{"id":1,"result":{}}'
        there.sendall(bytes([0x81, len(body)]) + body[:5])
        with self.assertRaises(TimeoutError):
            cdp._recv_frame()
        there.sendall(body[5:])
        self.assertEqual(cdp._recv_frame(), (1, body))
        here.close()
        there.close()


class Browser(unittest.TestCase):
    """A headless browser on a small local site; the tests are in the classes built on it."""

    @classmethod
    def setUpClass(cls):
        cls.srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Site)
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()
        cls.base = f"http://127.0.0.1:{cls.srv.server_address[1]}"
        cls.td = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        cls.cm = _headless_page(unittest.FunctionTestCase(lambda: None), cls.td.name, cls.base + "/")
        cls.cdp, cls.ws = cls.cm.__enter__()

    @classmethod
    def tearDownClass(cls):
        cls.cm.__exit__(None, None, None)
        cls.srv.shutdown()
        cls.srv.server_close()
        cls.td.cleanup()

    def js(self, code):
        return self.cdp.eval_js(code)

    def wait(self, code, secs=4.0):
        end = time.monotonic() + secs
        while not self.js(code):
            self.assertLess(time.monotonic(), end, code)
            time.sleep(0.03)

    def still(self):
        last, same = None, 0
        while same < 4:
            now = self.js("scrollY")
            last, same = now, same + 1 if now == last else 0
            time.sleep(0.1)

    def open(self, path):
        # The page being left can have this very address and be complete too, so wait until it is really gone
        self.js(f"window.leaving = true; location.href = {(self.base + path)!r}")
        self.wait(f"!window.leaving && location.href === {(self.base + path)!r} && document.readyState === 'complete'")

    def go(self, goal, *acts, path="/", says=None, **kw):
        if path:
            self.open(path)
        vlm = Vlm(*acts)
        for name, answer in (says or {}).items():
            setattr(vlm, name, answer)
        kw.setdefault("max_steps", 8)
        res = L.run_live_cdp_goal(goal, {"ws_url": self.ws, "url": self.base + "/", "title": "T"}, vlm_client=vlm, **kw)
        return res, vlm


class InBrowser(Browser):
    # keys
    def test_keys_do_what_they_do_on_a_keyboard(self):
        self.open("/long")
        self.cdp.dispatch_key("End")
        self.wait("scrollY > 22000")
        self.still()  # a key pressed while the page still glides is swallowed
        self.cdp.dispatch_key("Home")
        self.wait("scrollY === 0")
        self.still()
        self.cdp.dispatch_key("PageDown")
        self.wait("scrollY > 300")
        self.js("document.body.innerHTML = '<input id=t value=abc>'; t.focus(); t.setSelectionRange(3, 3); "
                "window.seen = []; onkeydown = (e) => seen.push([e.key, e.code, e.keyCode, e.altKey, e.ctrlKey])")
        for k in ("Backspace", "ArrowLeft", "Delete", "Alt+x", "F5x", "Escape"):
            try:
                self.cdp.dispatch_key(k)
            except L.InvalidKey:
                self.assertEqual(k, "F5x")
        self.wait("seen.length >= 5")
        self.assertEqual(self.js("t.value"), "a")
        self.assertEqual(self.js("seen"), [["Backspace", "Backspace", 8, False, False], ["ArrowLeft", "ArrowLeft", 37, False, False],
                                           ["Delete", "Delete", 46, False, False], ["x", "KeyX", 88, True, False], ["Escape", "Escape", 27, False, False]])

    def test_back_and_forward_walk_the_history(self):
        self.open("/a")
        self.open("/b")
        for key, at in (("Alt+ArrowLeft", "/a"), ("forward", "/b"), ("back", "/a"), ("alt+right", "/b")):
            self.assertIsNot(self.cdp.dispatch_key(key), False)
            self.wait(f"location.pathname === {at!r}")
        self.assertIs(self.cdp.dispatch_key("forward"), False)
        for act in ({"action": "back"}, {"action": "key", "combo": "Alt+ArrowLeft"}):
            self.open("/a")
            res, vlm = self.go("Go back", act, path="/b", step_count=1)
            self.assertEqual((res["status"], len(vlm.prompts), self.js("location.pathname")), ("done", 1, "/a"))

    def test_an_unknown_key_is_reported_and_never_done(self):
        res, vlm = self.go("press it", {"action": "key", "combo": "Foo"}, step_count=1)
        self.assertFalse(res["ok"])
        self.assertIn("INVALID_KEY", vlm.prompts[1])

    def test_no_page_to_go_back_to_is_not_done(self):
        with mock.patch.object(L.CdpPageClient, "go_history", return_value=False):
            for second in ({"action": "back"}, DONE):
                res, vlm = self.go("Go back", {"action": "back"}, second, step_count=1)
                self.assertEqual((res["ok"], res["status"], len(vlm.prompts)), (False, "no_change", 2))
                self.assertIn("no earlier page", res["error"])

    # honest endings
    def test_one_step_without_effect_is_never_done_and_never_pressed_twice(self):
        res, vlm = self.go("press dead", click(100), step_count=1)
        self.assertEqual((res["ok"], res["status"], self.js("n")), (False, "no_change", 1))
        self.assertIn("ONE different way", vlm.prompts[1])
        res, _ = self.go("press dead", click(100), DONE, step_count=1)
        self.assertEqual((res["ok"], res["status"]), (False, "no_change"))

    def test_one_different_way_may_still_do_it_but_only_one(self):
        res, _ = self.go("press", click(100), click(40), step_count=1)
        self.assertEqual((res["status"], self.js("location.pathname")), ("done", "/issues"))
        res, vlm = self.go("press", click(100), {"action": "key", "combo": "Escape"}, click(40), step_count=1)
        self.assertEqual((res["status"], len(vlm.prompts), self.js("location.pathname")), ("no_change", 2, "/"))

    def test_a_slow_effect_counts_without_a_second_press(self):
        res, vlm = self.go("press slow", click(160), click(100), step_count=1)
        self.assertEqual((res["status"], self.js("n"), len(vlm.prompts)), ("done", 1, 1))

    def test_scrolling_past_the_end_says_so_and_keeps_the_queue(self):
        self.open("/long")
        self.js("scrollTo(0, 1e6)")
        res, vlm = self.go("Down again", {"action": "scroll", "direction": "down"}, path="", step_count=1)
        self.assertEqual((res["ok"], res["status"], len(vlm.prompts)), (True, "no_change", 1))
        self.assertIn("bottom", res["summary"])

    # in-place navigation
    def test_the_next_look_waits_for_a_page_swapped_in_place(self):
        for y, path in ((40, "/issues"), (460, "/late")):
            res, vlm = self.go("open it", click(y), DONE)
            self.assertIn(path, vlm.prompts[1].split("URL: ")[1].split("\n")[0])
        res, _ = self.go("open it", click(500), step_count=1)  # nothing for 3 s, then the page
        self.assertEqual((res["status"], self.js("location.pathname")), ("done", "/later"))
        self.assertIn("NO_CHANGE", self.go("press dead", click(100), DONE)[1].prompts[1])

    def test_stop_is_heard_while_waiting_for_the_page(self):
        stop = threading.Event()
        real = L.CdpPageClient.dispatch_click

        def press(cdp, *a, **k):
            real(cdp, *a, **k)
            threading.Timer(0.05, stop.set).start()
        t = []
        stop_set = stop.set
        stop.set = lambda: (t.append(time.monotonic()), stop_set())
        with mock.patch.object(L.CdpPageClient, "dispatch_click", press):
            res, _ = self.go("open it", click(40), DONE, cancel_event=stop)
        self.assertLess(time.monotonic() - t[0], 0.3)
        self.assertFalse(res["ok"])

    # typing
    def test_return_submits_and_a_field_must_be_there(self):
        res, _ = self.go("find cats", {"action": "click_type", "x": 100, "y": 220, "text": "cats", "submit": True}, DONE)
        self.assertEqual(self.js("location.pathname + location.search"), "/found?q=cats")
        _, vlm = self.go("find cats", {"action": "click_type", "x": 400, "y": 560, "text": "cats", "submit": True, "why": "zz"}, DONE)
        self.assertNotIn("typed 'cats'", vlm.prompts[1])

    def test_return_is_held_to_the_rules_of_the_button_it_presses(self):
        res, _ = self.go("use coupon", {"action": "click_type", "x": 100, "y": 340, "text": "X1", "submit": True}, DONE)
        self.assertEqual((res["ok"], self.js("location.pathname")), (False, "/"))

    # long pages
    def test_the_whole_page_is_one_action(self):
        res, vlm = self.go("scroll through the whole page", {"action": "scroll", "direction": "down", "to_end": True}, DONE, path="/long")
        self.assertTrue(self.js("scrollY >= document.documentElement.scrollHeight - innerHeight - 2"))
        self.assertIn("all the way to the bottom", vlm.prompts[1])
        res, vlm = self.go("scroll down", {"action": "scroll", "direction": "down", "to_end": True}, path="", step_count=1)
        self.assertEqual((res["ok"], res["status"]), (True, "no_change"))

    def test_stop_ends_a_long_scroll_at_once(self):
        stop, t = threading.Event(), []

        def halt():
            t.append((time.monotonic(), self.js("scrollY")))
            stop.set()
        self.open("/long")
        timer = threading.Timer(1.5, halt)
        timer.start()
        res, _ = self.go("whole page", {"action": "scroll", "direction": "down", "to_end": True}, path="", cancel_event=stop)
        self.assertLess(time.monotonic() - t[0][0], 0.4)
        self.assertFalse(res["ok"])
        time.sleep(0.3)
        self.assertLess(self.js("scrollY"), 15000)


if __name__ == "__main__":
    unittest.main()
