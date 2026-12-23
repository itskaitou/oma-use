#!/usr/bin/env python3
"""The Android driver: reading screens, both transports, the loop, safety, questions and lanes. No real phone, no real adb:
every device here is made up, and so are its apps."""
from __future__ import annotations

import isolate  # noqa: F401
import contextlib
import io
import json
import os
import re
import shlex
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock
from xml.sax.saxutils import quoteattr

HERE = os.path.dirname(os.path.abspath(__file__))
for _p in (HERE, os.path.join(HERE, "..", "lib")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import oma_use_android as A  # noqa: E402
import oma_use_world as world  # noqa: E402
from oma_use_runner import SafetyGuard, SafetyPolicy  # noqa: E402
from oma_use_understand import Understood  # noqa: E402
from test_understand import serve  # noqa: E402

try:
    from PIL import Image
except ImportError:
    Image = None

NOTES = "com.example.notes"
W, H = 1000, 2000
JPG = b"\xff\xd8picture"


def node(text="", *kids, at=(0, 0, W, H), cls="android.widget.TextView", pkg=NOTES, **k):
    """One <node>. click=1 for clickable, rid="save", desc="..."; at = left, top, right, bottom."""
    names = {"click": "clickable", "rid": "resource-id", "desc": "content-desc", "scroll": "scrollable", "node_id": "node", "visible": "visible-to-user", "long": "long-clickable"}
    at_ = {"text": text, "class": cls, "package": pkg, "bounds": "[%d,%d][%d,%d]" % tuple(at)}
    for key, v in k.items():
        at_[names.get(key, key)] = {True: "true", False: "false"}.get(v, str(v)) if isinstance(v, bool) else str(v)
    if "rid" in k:
        at_["resource-id"] = f"{pkg}:id/{k['rid']}"
    return "<node " + " ".join(f"{a}={quoteattr(v)}" for a, v in at_.items()) + ">" + "".join(kids) + "</node>"


def btn(text, y=100, x=100, **k):
    k.setdefault("cls", "android.widget.Button")
    return node(text, at=k.pop("at", (x, y, x + 200, y + 80)), click=True, **k)


def field(text="", y=300, **k):
    return node(text, at=(100, y, 900, y + 80), cls="android.widget.EditText", click=True, **k)


def tree(*kids):
    return "<?xml version='1.0' encoding='UTF-8' standalone='yes' ?><hierarchy rotation=\"0\">" + node("", *kids, cls="android.widget.FrameLayout") + "</hierarchy>"


def read(*kids, **k):
    return A.parse_screen(tree(*kids), package=k.pop("package", NOTES), activity=k.pop("activity", f"{NOTES}.ListActivity"), **k)


def labels(s):
    return [i["label"] for i in s.items]


class Phone(A.Device):
    """A made-up phone. screens maps a name to the nodes on it; react(phone, action, label) returns the next name, if any."""

    def __init__(self, screens, react=None, *, fast=True, package=NOTES):
        super().__init__()
        self.fast, self.screens, self.react, self.package = fast, screens, react or (lambda p, a, w: None), package
        self.now, self.inputs, self.frames, self.reads, self.n = next(iter(screens)), [], 0, 0, 0
        self.on_read = lambda: None

    def screen(self, display=0):
        self.reads += 1
        self.on_read()
        got = self.screens[self.now]
        got = got(self) if callable(got) else got
        return A.parse_screen(tree(*got), package=self.package, activity=f"{self.package}.{self.now}", display=display)

    def frame(self, display=0, width=A.PICTURE_W, quality=70):
        self.frames += 1
        return JPG

    def front(self, display=0):
        return self.package, f"{self.package}.{self.now}"

    def _do(self, action, what):
        self.gate()
        self.inputs.append((action, what))
        self.now = self.react(self, action, what) or self.now

    def tap(self, screen, el, x, y, long=False):
        self._do("long" if long else "tap", el["label"] if el else (x, y))

    def set_text(self, screen, el, text):
        self._do("text", (el["label"], text))

    def enter(self, screen, el):
        self._do("enter", el["label"])

    def scroll(self, screen, el, direction):
        self._do("scroll", direction)

    def back(self, display=0):
        self._do("back", "")

    def open_app(self, package, display=0):
        self._do("open", package)

    def apps(self):
        return [{"package": NOTES, "label": "Notes"}, {"package": "com.example.music", "label": "Music"}, {"package": "org.other.music", "label": "Tunes"}]


class Says:
    """A model that gives these answers in turn, then done."""

    def __init__(self, *answers, before=None):
        self.answers, self.before, self.asked = list(answers), before, []

    def next_action(self, prompt_text, image_bytes, scr_w, scr_h):
        self.asked.append((prompt_text, image_bytes))
        if self.before:
            self.before()
        a = self.answers.pop(0) if self.answers else {"action": "done", "summary": "ok"}
        if isinstance(a, Exception):
            raise a
        return dict(a)

    def answer(self, question, text, image):
        self.asked.append((f"{question}\n{text}", image))
        return self.answers.pop(0)


LIST = {"List": [btn("New note", 100), btn("Archive", 200), btn("Search", 300), node("Shopping", at=(0, 500, W, 560))],
        "Edit": [btn("Save", 100), field("", hint="Title", rid="title")]}


def tap(control, id=None, **k):
    return {"action": "tap", "control": control, **({"id": id} if id else {}), **k}


def go(phone, *says, goal="make a note", vlm=None, **k):
    k.setdefault("safety_mode_fn", lambda: "ask")
    vlm = vlm or Says(*says)
    with mock.patch.object(A, "_photo", lambda d, s: d.frame(s.display)), mock.patch.object(A, "EFFECT_S", 0.15):
        out = A.run_android_goal(goal, phone, vlm_client=vlm, **k)
    out["asked"] = vlm.asked
    return out


def opens(p, action, what):
    return {"New note": "Edit", "Save": "List"}.get(what) if action == "tap" else None


class Parser(unittest.TestCase):
    def test_what_can_be_used_and_where(self):
        s = read(btn("Send", rid="btn_send"), node("Just text", at=(0, 900, W, 950)), field("cats", hint="Search"),
                 node("", at=(100, 600, 200, 700), click=True, desc="More options", cls="android.widget.ImageView"), node("", at=(0, 1000, W, 1900), scroll=True, cls="android.widget.ListView"))
        self.assertEqual([(i["id"], i["label"], i["role"], i["x"], i["y"]) for i in s.items], [(1, "Send", "btn", 200, 140), (2, "Search", "input", 500, 340), (3, "More options", "link", 150, 650)])
        self.assertEqual((s.width, s.height), (W, H))
        self.assertEqual([(i["id"], i["box"]) for i in s.scrollers], [(4, (0, 1000, W, 1900))])
        self.assertEqual(s.ui(), '[1]Send(200,70) | [2][in]Search(500,170)="cats" | [3]More options(150,325)')
        self.assertIn("Just text", s.lines)
        self.assertEqual(s.url, "android://com.example.notes/list-activity")

    def test_a_row_is_named_by_the_text_in_it(self):
        row = node("", node("Ana", at=(0, 100, 500, 150)), node("See you at 5", at=(0, 150, 500, 200)), node("", at=(800, 100, 900, 200), click=True, desc="Call"), at=(0, 100, W, 200), click=True, cls="x.Row")
        self.assertEqual(labels(read(row)), ["Ana See you at 5", "Call"])

    def test_switches(self):
        row = node("", node("Wi-Fi", at=(0, 100, 500, 150)), node("", at=(800, 100, 900, 200), checkable=True, checked=True, cls="android.widget.Switch"), at=(0, 100, W, 200), click=True)
        alone = node("Dark", at=(0, 300, W, 400), checkable=True, checked=False, click=True, cls="android.widget.CheckBox")
        self.assertEqual([(i["label"], i["role"]) for i in read(row, alone).items], [("Wi-Fi", "chk_on"), ("Dark", "chk_off")])

    def test_without_a_text_the_resource_name_is_said_to_be_one(self):
        s = read(node("", at=(0, 100, 90, 190), click=True, rid="send_button"), node("", at=(200, 100, 290, 190), click=True), node("", at=(300, 100, 390, 190), click=True, rid="0_resource_name_obfuscated"))
        self.assertEqual(s.ui(), "[1]#send_button(45,72) | [2]?(245,72) | [3]?(345,72)")

    def test_secrets_never_leave_the_phone(self):
        s = read(field("hunter2", 100, password=True, hint="Password"), field("4929", 200, rid="card_number"), field("998877", 300, hint="Verification code"), field("tok", 400, desc="API key"), field("fine", 500, hint="Title"))
        self.assertEqual([i["role"] for i in s.items], ["password"] * 4 + ["input"])
        said = s.ui() + "\n".join(s.lines) + repr(s.items)
        for secret in ("hunter2", "4929", "998877", "tok'"):
            self.assertNotIn(secret, said)
        self.assertIn("fine", said)
        self.assertEqual(s.secret_rects[0], (100, 100, 800, 80))
        self.assertEqual(len(s.secret_rects), 4)

    def test_a_field_without_a_name_on_a_sign_in_screen_is_a_secret(self):
        self.assertEqual(read(node("Enter your password", at=(0, 0, W, 50)), field("hunter2")).items[0]["role"], "password")
        self.assertEqual(read(node("Write a note", at=(0, 0, W, 50)), field("hello")).items[0]["role"], "input")

    def test_secrets_in_plain_text_are_scrubbed(self):
        said = "\n".join(read(node("Card 4111 1111 1111 1111", at=(0, 0, W, 50)), node("key ghp_abcdefghijklmnop1234", at=(0, 60, W, 90))).lines)
        self.assertNotIn("4111 1111", said)
        self.assertNotIn("ghp_abc", said)

    def test_the_keyboard_is_left_out_but_its_place_is_known(self):
        keys = node("", btn("q", 1500, pkg="com.example.inputmethod.latin"), at=(0, 1400, W, H), pkg="com.example.inputmethod.latin")
        mine = node("", btn("z", 1500, pkg="com.example.typer"), at=(0, 1400, W, H), pkg="com.example.typer")
        for s in (read(btn("Save"), keys), read(btn("Save"), mine, keyboard="com.example.typer")):
            self.assertEqual((labels(s), s.keyboard), (["Save"], (0, 1400, W, H)))
        self.assertEqual(labels(read(btn("Save"), mine)), ["Save", "z"])
        both = f'<screen><window type="ime" bounds="[0,1400][{W},{H}]">{btn("q")}</window><window type="accessibility_overlay" bounds="[0,0][50,50]">{btn("dot")}</window><window type="application">{btn("Save")}</window></screen>'
        s = A.parse_screen(both, package=NOTES, width=W, height=H)
        self.assertEqual((labels(s), s.keyboard), (["Save"], (0, 1400, W, H)))

    def test_what_is_hidden_off_the_screen_or_switched_off(self):
        s = read(btn("Shown"), btn("Hidden", 200, visible=False), btn("Below", 2100), btn("Off", 400, enabled=False), btn("Flat", at=(5, 5, 5, 90)), btn("Half", at=(900, 1900, 1200, 2300)))
        self.assertEqual(labels(s), ["Shown", "Half"])
        self.assertEqual((s.items[1]["x"], s.items[1]["y"]), (950, 1950))

    def test_a_control_twice_in_one_place_is_listed_once(self):
        self.assertEqual(labels(read(node("", btn("Play", at=(100, 100, 300, 180)), at=(98, 98, 302, 182), click=True, desc="Play", cls="android.widget.Button"))), ["Play"])

    def test_tabs_lock_screen_and_package(self):
        s = read(node("Inbox", at=(0, 0, 100, 50), selected=True, click=True), node("x" * 40, at=(100, 0, 200, 50), selected=True))
        self.assertEqual(s.selected, ["Inbox"])
        self.assertTrue(read(node("12:30", pkg="com.android.systemui", rid="keyguard_status_view")).locked)
        self.assertFalse(s.locked)
        self.assertEqual(A.parse_screen(tree(btn("a"))).package, NOTES)

    def test_what_is_no_screen(self):
        for bad in ("", "nonsense", "<hierarchy><node></hierarchy>", '<!DOCTYPE x [<!ENTITY a "b">]><hierarchy/>', "<!DOCTYPE x><hierarchy/>", None, "<a>" + "x" * A.XML_MAX):
            with self.assertRaises(A.AndroidError):
                A.parse_screen(bad)

    def test_a_ticking_clock_is_no_change(self):
        a, b, c = (read(node(t, at=(0, 0, 90, 50)), btn(n)) for t, n in (("12:01", "A"), ("12:02", "A"), ("12:02", "B")))
        self.assertEqual(a.signature, b.signature)
        self.assertNotEqual(b.signature, c.signature)

    def test_a_routine_prompt_is_small(self):
        s = read(*(btn(f"Conversation number {i}", 20 * i, at=(0, 20 * i, W, 20 * i + 20)) for i in range(90)))
        self.assertLess(len(A._prompt("open the third one", 1, 9, s, [], [])), 4000)
        self.assertEqual(s.ui().count(" | "), A.UI_SHOWN - 1)


class FakeAdb:
    def __init__(self, xml=tree(btn("Save")), top=f"  topResumedActivity=ActivityRecord{{1f u0 {NOTES}/.EditActivity t12}}", fail=""):
        self.xml, self.top, self.fail, self.calls = xml, top, fail, []

    def __call__(self, args, timeout):
        self.calls.append(args)
        cmd = args[-1]
        if self.fail:
            return 1, b"", self.fail.encode()
        if "uiautomator" in cmd:
            return 0, (self.xml + "UI hierchary dumped to: /dev/tty\n").encode(), b""
        if "dumpsys" in cmd:
            return 0, self.top.encode(), b""
        if "resolve-activity" in cmd:
            return 0, f"priority=0 preferredOrder=0\n{NOTES}/.ListActivity\n".encode(), b""
        if "query-activities" in cmd:
            return 0, f"2 activities found:\n  Activity #0:\n    {NOTES}/.ListActivity\n    com.example.music/.Main\n".encode(), b""
        if "screencap" in cmd:
            out = io.BytesIO()
            Image.new("RGB", (W, H), "white").save(out, "PNG")
            return 0, out.getvalue(), b""
        return 0, b"", b""

    def inputs(self):
        return [shlex.split(a[-1])[1:] for a in self.calls if a[-1].startswith("input ")]


class Adb(unittest.TestCase):
    def setUp(self):
        for p in (mock.patch.object(A.time, "sleep"), mock.patch.object(A.subprocess, "run", side_effect=AssertionError("real adb"))):
            p.start()
            self.addCleanup(p.stop)

    def test_only_the_phone_that_was_named(self):
        for bad in ("", None, "-d", "a b", "x;y", "$(id)"):
            with self.assertRaises(A.AndroidError):
                A.AdbDevice(bad)
        adb = FakeAdb()
        d = A.AdbDevice("emulator-5554", adb)
        s = d.screen()
        d.tap(s, s.items[0], 5, 6)
        d.apps()
        self.assertTrue(all(c[:2] == ["-s", "emulator-5554"] for c in adb.calls))

    def test_a_screen(self):
        s = A.AdbDevice("s1", FakeAdb()).screen()
        self.assertEqual((labels(s), s.url), (["Save"], "android://com.example.notes/edit-activity"))

    def test_every_input(self):
        adb = FakeAdb()
        d = A.AdbDevice("s1", adb)
        s = d.screen()
        d.tap(s, None, 5, 6)
        d.tap(s, None, 5, 6, long=True)
        d.scroll(s, None, "down")
        d.back()
        d.enter(s, None)
        self.assertEqual(adb.inputs(), [["tap", "5", "6"], ["swipe", "5", "6", "5", "6", "700"], ["swipe", "500", "1560", "500", "500", "350"], ["keyevent", "KEYCODE_BACK"], ["keyevent", "KEYCODE_ENTER"]])
        d.open_app(NOTES)
        self.assertEqual(adb.calls[-1][-1], f"am start -n {NOTES}/.ListActivity")
        for bad in ("notes", "com.a;reboot", "com.a b"):
            with self.assertRaises(A.AndroidError):
                d.open_app(bad)

    def test_text_is_typed_as_it_is_and_never_run(self):
        adb = FakeAdb(tree(field("old", hint="Title")))
        d = A.AdbDevice("s1", adb)
        s = d.screen()
        d.set_text(s, s.items[0], "a $(reboot); 'b' 100%s")
        got = adb.inputs()
        self.assertEqual(got[2], ["keyevent"] + ["KEYCODE_DEL"] * 3)
        self.assertEqual([g[1] for g in got if g[0] == "text"], ["a%s$(reboot);%s'b'%s100%", "s"])
        before = len(adb.calls)
        for bad in ("naïve", "two\nlines"):
            with self.assertRaises(A.AndroidError):
                d.set_text(s, s.items[0], bad)
        self.assertEqual(len(adb.calls), before)

    def test_the_gate_is_asked_before_every_single_input(self):
        adb = FakeAdb(tree(field("old", hint="Title")))
        d = A.AdbDevice("s1", adb)
        s = d.screen()
        left = [2]

        def gate():
            left[0] -= 1
            if left[0] < 0:
                raise A._Stopped()
        d.gate = gate
        with self.assertRaises(A._Stopped):
            d.set_text(s, s.items[0], "new")
        self.assertEqual(len(adb.inputs()), 2)
        with self.assertRaises(A._Stopped):
            d.open_app(NOTES)
        self.assertNotIn("am start", str(adb.calls))

    def test_only_its_own_screen_and_errors_in_words(self):
        d = A.AdbDevice("s1", FakeAdb())
        s = d.screen()
        for call in (lambda: d.screen(3), lambda: d.frame(3), lambda: d.front(3), lambda: d.back(3), lambda: d.open_app(NOTES, 3)):
            with self.assertRaisesRegex(A.AndroidError, "companion"):
                call()
        with self.assertRaisesRegex(A.AndroidError, "device offline"):
            A.AdbDevice("s1", FakeAdb(fail="error: device offline")).tap(s, None, 1, 1)
        with self.assertRaisesRegex(A.AndroidError, "keeps moving"):
            A.AdbDevice("s1", FakeAdb("ERROR: could not get idle state.")).screen()

    @unittest.skipIf(Image is None, "needs Pillow")
    def test_a_picture_with_the_secrets_painted_over(self):
        d = A.AdbDevice("s1", FakeAdb(tree(field("hunter2", 1000, password=True))))
        im = Image.open(io.BytesIO(A._photo(d, d.screen()))).convert("L")
        self.assertEqual(im.size, (720, 1440))
        self.assertLess(im.getpixel((360, 748)), 60)
        self.assertGreater(im.getpixel((360, 300)), 240)


class Companion(unittest.TestCase):
    def setUp(self):
        self.calls, self.broken = [], {}
        self.xml = f'<screen><window type="application">{btn("Save", node_id="0.3")}{field("", hint="Title", node_id="0.4")}</window></screen>'

        def answer(path, body):
            self.calls.append((path, json.loads(body) if body else None))
            for start, (status, said) in self.broken.items():
                if path.startswith(start):
                    return status, "application/json", json.dumps(said).encode()
            if path.startswith("/v1/screen"):
                return 200, "application/json", json.dumps({"package": NOTES, "activity": ".Edit", "display": 0, "width": W, "height": H, "seq": 7, "xml": self.xml}).encode()
            if path.startswith("/v1/frame"):
                return 200, "image/jpeg", JPG
            return 200, "application/json", b'{"ok":true,"apps":[{"package":"com.example.music","label":"Music"}]}'
        ctx = serve(answer)
        self.port = ctx.__enter__()
        self.addCleanup(ctx.__exit__, None, None, None)
        self.d = A.CompanionDevice(f"http://127.0.0.1:{self.port}", "test-token")
        self.addCleanup(self.d.close)

    def test_reading_and_acting(self):
        s = self.d.screen(5)
        self.assertEqual((s.seq, s.display, labels(s)), (7, 5, ["Save", "Title"]))
        self.d.set_text(s, s.items[1], "Größe 👍")
        self.d.tap(s, s.items[0], 200, 140)
        self.d.scroll(s, None, "down")
        self.d.back(5)
        self.d.open_app("com.example.music", 5)
        self.assertEqual(self.calls[0][0], "/v1/screen?display=5")
        self.assertEqual([b for p, b in self.calls if p == "/v1/act"], [
            {"action": "set_text", "display": 5, "text": "Größe 👍", "x": 500, "y": 340, "seq": 7, "node": "0.4"}, {"action": "tap", "display": 5, "x": 200, "y": 140, "seq": 7, "node": "0.3"},
            {"action": "scroll", "display": 5, "direction": "down", "x": 500, "y": 1560, "x2": 500, "y2": 500}, {"action": "back", "display": 5}, {"action": "open_app", "display": 5, "package": "com.example.music"}])
        self.assertEqual(self.d.apps(), [{"package": "com.example.music", "label": "Music"}])
        self.assertEqual(self.d.frame(), JPG)

    def test_text_goes_in_with_one_message_and_no_tap(self):
        out = go(self.d, {"action": "set_text", "control": "Title", "id": 2, "text": "Milk"}, {"action": "cannot", "why": "x"}, {"action": "cannot", "why": "x"})
        self.assertEqual([b["action"] for p, b in self.calls if p == "/v1/act"], ["set_text"])
        self.assertEqual(out["inputs"], 1)

    def test_a_stale_screen_is_looked_at_again(self):
        self.broken["/v1/act"] = (409, {"error": "stale"})
        out = go(self.d, tap("Save", 1), {"action": "cannot", "why": "it moved"})
        self.assertIn("look again", out["asked"][1][0])

    def test_what_the_phone_turns_down_is_told_to_the_model(self):
        self.broken["/v1/act"] = (501, {"error": "no Back on that display"})
        out = go(self.d, {"action": "back"}, {"action": "cannot", "why": "x"}, display=3)
        self.assertIn("no Back on that display", out["asked"][1][0])
        self.assertEqual((out["status"], out["inputs"]), ("cannot", 0))

    def test_errors_in_words(self):
        for status, words in ((401, "token"), (404, "display"), (500, "broke")):
            self.broken["/v1/screen"] = (status, {"error": "it broke"})
            with self.assertRaisesRegex(A.AndroidError, words):
                self.d.screen()
        for url, token in (("ftp://x", "t"), ("http://127.0.0.1:1", ""), ("", "t")):
            with self.assertRaises(A.AndroidError):
                A.CompanionDevice(url, token)

    def test_an_input_is_never_sent_twice(self):
        self.d.back()
        n = [0]

        class Dead:
            def request(self, *a):
                n[0] += 1
                raise ConnectionResetError()

            def close(self):
                pass
        self.d.close()
        self.d._conn = Dead()
        with self.assertRaisesRegex(A.AndroidError, "can't tell"):
            self.d.back()
        self.assertEqual((n[0], len(self.calls)), (1, 1))
        self.d._conn = Dead()
        self.d.screen()  # a reading is asked for again
        self.assertEqual((n[0], len(self.calls)), (2, 2))

    def test_the_gate_comes_first(self):
        self.d.gate = mock.Mock(side_effect=A._Stopped)
        with self.assertRaises(A._Stopped):
            self.d.back()
        self.assertEqual(self.calls, [])


class Loop(unittest.TestCase):
    def setUp(self):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        env = mock.patch.dict(os.environ, {"XDG_STATE_HOME": td.name, "OMA_USE_CONFIG": os.path.join(td.name, "none.toml")})
        env.start()
        self.addCleanup(env.stop)

    def test_routine_steps_need_no_picture(self):
        for fast in (True, False):
            p = Phone(LIST, opens, fast=fast)
            out = go(p, tap("New note", 1), {"action": "set_text", "control": "Title", "id": 2, "text": "Milk"}, tap("Save", 1))
            self.assertEqual(p.inputs, [("tap", "New note"), ("text", ("Title", "Milk")), ("tap", "Save")], out)
            self.assertTrue(out["ok"])
            pictures = [bool(img) for _, img in out["asked"]]
            self.assertEqual(pictures[:2], [False, False])
            self.assertTrue(pictures[-1], "done is only believed with a picture")

    def test_a_picture_when_the_text_is_not_enough(self):
        for first in ({"action": "need_vision", "why": "colour"}, tap("Red one", 1), tap("New note", 3), tap("New note", 9), {"action": "done", "summary": "x"}, {"action": "cannot"}, tap("New note", x=10, y=10), A.NoAction("?")):
            p = Phone(LIST, opens)
            out = go(p, first, tap("Archive", 2), {"action": "cannot", "why": "x"}, {"action": "cannot", "why": "x"})
            self.assertEqual([bool(i) for _, i in out["asked"][:2]], [False, True], first)
            self.assertEqual(p.inputs, [("tap", "Archive")], first)

    def test_two_controls_with_one_name_need_a_picture(self):
        p = Phone({"List": [btn("Open", 100), btn("Open", 300)]})
        self.assertTrue(go(p, tap("Open", 1), {"action": "cannot", "why": "which?"})["asked"][1][1])
        self.assertEqual(p.inputs, [])

    def test_a_place_in_the_picture(self):
        p = Phone({"List": [btn("Save"), node("", at=(500, 900, 600, 1000))]})
        go(p, {"action": "need_vision"}, {"action": "tap", "control": "star", "x": 550, "y": 950}, {"action": "tap", "control": "Save", "x": 150, "y": 120})
        self.assertEqual(p.inputs, [("tap", (550, 950)), ("tap", "Save")])

    def test_after_no_change_it_looks_and_says_so(self):
        p = Phone(LIST)
        out = go(p, tap("Archive", 2), {"action": "cannot", "why": "x"})
        self.assertTrue(out["asked"][1][1])
        self.assertIn("NO_CHANGE", out["asked"][1][0])
        out = go(Phone(LIST), *[tap("Archive", 2)] * 9)
        self.assertEqual((out["status"], out["inputs"]), ("stuck", 3))

    def test_a_note_stays(self):
        rec = mock.Mock()
        rec.begin_run.return_value = 1
        out = go(Phone(LIST, opens), {**tap("New note", 1), "note": "Oak chair 40 euro"}, tap("Save", 1), recorder=rec)
        self.assertEqual([c.kwargs["action"]["action"] for c in rec.record_step.call_args_list], ["click", "click", "done"])
        self.assertTrue(all("Oak chair 40 euro" in t for t, _ in out["asked"][1:]))

    def test_a_counted_step_is_done_exactly_that_often(self):
        for n in (1, 3):
            p = Phone({"List": lambda p: [node(f"Row {len(p.inputs)}", at=(0, 0, W, 90)), node("", at=(0, 100, W, H), scroll=True)]})
            out = go(p, *[{"action": "scroll", "direction": "down"}] * 9, step_count=n)
            self.assertEqual((p.inputs, out["status"], out["ended_by"]), ([("scroll", "down")] * n, "done", "step_count"))

    def test_a_counted_step_without_effect_is_not_tried_again(self):
        p = Phone(LIST)
        self.assertEqual(go(p, *[tap("Archive", 2)] * 5, step_count=2)["status"], "no_change")
        self.assertEqual(len(p.inputs), 1)

    def test_an_early_done_is_questioned_once(self):
        p = Phone(LIST, opens)
        out = go(p, tap("New note", 1), *[{"action": "done", "summary": "x"}] * 2, {"action": "done", "summary": "x"}, step_count=2)
        self.assertEqual((out["status"], len(p.inputs)), ("done", 1))
        self.assertTrue(any("Not done yet: 1 of 2" in t for t, _ in out["asked"]))

    def test_after_a_stop_nothing_reaches_the_phone(self):
        for when in ("model", "read", "between"):
            stop, p = threading.Event(), Phone(LIST, opens)
            says = Says(*[tap("New note", 1), tap("Save", 1)] * 5, before=stop.set if when == "model" else None)
            if when == "read":
                p.on_read = lambda: p.reads == 2 and stop.set()
            if when == "between":
                p.react = lambda *_: stop.set()
            out = go(p, vlm=says, cancel_event=stop)
            self.assertEqual((out["status"], len(p.inputs)), ("preempted", int(when == "between")), when)

    def test_the_wait_for_another_run_can_be_stopped(self):
        p, stop, inside = Phone(LIST), threading.Event(), threading.Event()
        free = threading.Event()
        t = threading.Thread(target=lambda: go(p, vlm=Says(before=lambda: (inside.set(), free.wait(5)))))
        t.start()
        inside.wait(5)
        threading.Timer(0.1, stop.set).start()
        t0 = time.monotonic()
        out = go(p, tap("Archive", 2), cancel_event=stop)
        self.assertLess(time.monotonic() - t0, 2)
        free.set()
        t.join(5)
        self.assertEqual((out["status"], out["asked"], p.inputs), ("preempted", [], []))

    def test_what_moved_away_is_not_tapped(self):
        p = Phone(LIST, opens)
        out = go(p, vlm=Says(tap("New note", 1), {"action": "cannot", "why": "gone"}, before=lambda: setattr(p, "now", "Edit")))
        self.assertEqual((p.inputs, out["status"]), ([], "cannot"))
        self.assertIn("look again", out["asked"][1][0])
        slow = Phone(LIST, opens, fast=False)
        go(slow, vlm=Says(tap("New note", 1), {"action": "cannot", "why": "gone"}, before=lambda: setattr(slow, "now", "Edit")))
        self.assertEqual(slow.inputs, [])

    def test_the_same_button_in_another_app_or_gone_from_this_one(self):
        for change in (lambda p: setattr(p, "package", "com.example.bank"), lambda p: p.screens.update(List=[btn("Archive", 200)])):
            p = Phone({"List": [btn("Next", 100), btn("Archive", 200)]})
            out = go(p, vlm=Says(tap("Next", 1), {"action": "cannot", "why": "gone"}, before=lambda: change(p)))
            self.assertEqual((p.inputs, out["status"]), ([], "cannot"))
            self.assertIn("look again", out["asked"][1][0])

    def test_a_control_that_slid_is_tapped_where_it_is_now(self):
        y = [100]
        p = Phone({"List": lambda p: [btn("Save", y[0])]})
        seen = []
        p.tap = lambda s, el, x, y_, long=False: (p.gate(), seen.append(y_))
        go(p, vlm=Says(tap("Save", 1), {"action": "cannot", "why": "x"}, before=lambda: y.__setitem__(0, 700)))
        self.assertEqual(seen[:1], [740])

    def test_nothing_is_tapped_through_the_keyboard(self):
        keys = node("", at=(0, 1400, W, H), pkg="com.example.inputmethod")
        p = Phone({"List": [btn("Next", 1500), keys]})
        self.assertIn("keyboard covers", go(p, tap("Next", 1), {"action": "cannot", "why": "x"})["asked"][1][0])
        self.assertEqual(p.inputs, [])

    def test_sideways_only_on_what_goes_sideways(self):
        up = node("", at=(0, 100, W, 1900), scroll=True, cls="androidx.recyclerview.widget.RecyclerView")
        across = node("", at=(0, 100, W, 300), scroll=True, cls="android.widget.HorizontalScrollView")
        p = Phone({"List": [up]})
        go(p, {"action": "scroll", "direction": "left"}, {"action": "cannot", "why": "x"})
        self.assertEqual(p.inputs, [])
        p = Phone({"List": [up, across]})
        go(p, {"action": "scroll", "direction": "right"}, {"action": "cannot", "why": "x"})
        self.assertEqual(p.inputs, [("scroll", "right")])

    def test_apps_are_opened_by_name(self):
        p = Phone(LIST)
        go(p, {"action": "open_app", "app": "Notes"}, {"action": "cannot", "why": "x"})
        self.assertEqual(p.inputs, [("open", NOTES)])
        p = Phone(LIST)
        out = go(p, {"action": "open_app", "app": "Bank"}, {"action": "cannot", "why": "x"})
        self.assertEqual(p.inputs, [])
        self.assertIn("no app called", out["asked"][1][0])
        p = Phone(LIST)
        p.apps = lambda: [{"package": "com.example.music", "label": ""}, {"package": "org.other.music", "label": ""}]
        self.assertIn("2 apps", go(p, {"action": "open_app", "app": "music"}, {"action": "cannot", "why": "x"})["asked"][1][0])
        self.assertEqual(p.inputs, [])

    def test_locked_unreadable_or_asking_for_a_person(self):
        for on_it, status in (([node("", pkg="com.android.systemui", rid="keyguard_root")], "locked"), ([node("I'm not a robot", at=(0, 0, W, 90), click=True)], "human_check")):
            p = Phone({"List": on_it})
            out = go(p, tap("x", 1))
            self.assertEqual((out["status"], out["asked"], p.inputs, p.frames), (status, [], [], 0))
        p = Phone(LIST)
        p.screen = mock.Mock(side_effect=A.AndroidError("no tree"))
        out = go(p, tap("x", 1))
        self.assertEqual((out["status"], out["error"], p.frames), ("error", "no tree", 0))

    def test_a_check_that_opens_on_the_way_ends_it(self):
        p = Phone({**LIST, "Edit": [node("Verify you are human", at=(0, 0, W, 90))]}, opens)
        self.assertEqual((go(p, tap("New note", 1), tap("x", 1))["status"], len(p.inputs)), ("human_check", 1))

    def test_it_ends_after_max_steps(self):
        flip = lambda p, a, w: "Edit" if p.now == "List" else "List"  # noqa: E731
        out = go(Phone(LIST, flip), *[{"action": "back"}] * 9, max_steps=3)
        self.assertEqual((out["status"], out["inputs"]), ("max_steps", 3))
        self.assertIn("LAST turn", out["asked"][-1][0])
        self.assertTrue(out["asked"][-1][1])

    def test_an_answer_that_is_not_complete_goes_back(self):
        class Real(A.AndroidVlmClient):
            def __init__(self):
                self.n = 0

            def next_action(self, **_):
                return {"action": "done", "summary": "half"}

            def still_missing(self, *a, **k):
                self.n += 1
                return 0, "the price"
        vlm = Real()
        with mock.patch.object(A, "_photo", lambda d, s: JPG):
            out = A.run_android_goal("find the price", Phone(LIST), vlm_client=vlm)
        self.assertEqual((out["status"], out["summary"] if "summary" in out else "", vlm.n), ("incomplete", "half", A.NOT_DONE_MAX + 1))


class Safety(unittest.TestCase):
    setUp = Loop.setUp

    def verdict(self, *kids, a=None, package=NOTES, allow=()):
        s = read(*kids, package=package)
        a = a or tap("x", 1)
        el = s.find(a["id"]) if a.get("id") else None
        return A.safety_check(SafetyGuard(policy=SafetyPolicy.default(), allow_categories=allow), s, a, el).category or ""

    def test_what_needs_a_person(self):
        icon = dict(at=(0, 100, 90, 190), click=True, cls="android.widget.ImageButton")
        for want, kids, k in (
            ("financial", [btn("Buy now")], {}), ("financial", [btn("Place order")], {}), ("financial", [btn("$4.99")], {}), ("financial", [btn("4,99 €")], {}),
            ("publish", [btn("Send")], {}), ("publish", [node("", rid="send_button", **icon)], {}), ("publish", [node("", rid="btnSendMessage", **icon)], {}), ("publish", [btn("Video call")], {}),
            ("publish", [btn("OK"), node("Post this for everyone?", at=(0, 0, W, 50))], {}), ("publish", [node("", **icon), field("hi there", hint="Message")], {}),
            ("destructive", [btn("Delete")], {}), ("destructive", [btn("Move to trash")], {}), ("destructive", [btn("Clear storage")], {}), ("destructive", [btn("Block")], {}),
            ("destructive", [btn("Yes"), node("Delete 3 photos?", at=(0, 0, W, 50))], {}),
            ("privilege", [btn("While using the app")], {"package": "com.google.android.permissioncontroller"}), ("privilege", [btn("Install")], {"package": "com.android.packageinstaller"}),
            ("auth", [field("", password=True, hint="Password")], {"a": {"action": "set_text", "id": 1, "text": "x"}}), ("auth", [btn("Sign in")], {}),
            ("publish", [field("", hint="Message")], {"a": {"action": "set_text", "id": 1, "text": "hi", "enter": True}}),
            ("publish", [field("", hint="Say something")], {"a": {"action": "set_text", "id": 1, "text": "hi", "enter": True}}),
            ("publish", [btn("Save")], {"a": {"action": "tap", "control": "Send", "x": 900, "y": 900}}),
        ):
            with self.subTest(want=want, kids=kids):
                self.assertEqual(self.verdict(*kids, **k), want)

    def test_what_does_not(self):
        for kids, k in (
            ([btn("Archive")], {}), ([node("", node("Ana", at=(0, 0, 90, 50)), node("can you please send me the photo from the trip", at=(0, 50, 90, 99)), at=(0, 0, W, 100), click=True)], {}),
            ([btn("Don't allow")], {"package": "com.google.android.permissioncontroller"}), ([btn("Calls")], {}), ([btn("Signal")], {}), ([btn("Calendar")], {}), ([btn("OK"), node("Saved", at=(0, 0, W, 50))], {}),
            ([field("", hint="Search")], {"a": {"action": "set_text", "id": 1, "text": "send money", "enter": True}}), ([field("", hint="Message")], {"a": {"action": "set_text", "id": 1, "text": "hi"}}),
            ([btn("Delete")], {"a": {"action": "scroll", "direction": "down"}}), ([btn("Delete")], {"allow": ["destructive"]}), ([btn("Send")], {"allow": ["publish"]}),
        ):
            with self.subTest(kids=kids):
                self.assertEqual(self.verdict(*kids, **k), "")

    def test_a_refusal_ends_the_run_before_the_tap(self):
        for label, cat in (("Buy now", "financial"), ("Send", "publish"), ("Delete", "destructive"), ("Sign in", "auth")):
            p = Phone({"List": [btn(label)]})
            out = go(p, tap(label, 1))
            self.assertEqual((out["status"], out["category"], p.inputs), ("blocked_safety", cat, []))

    def test_a_password_is_never_typed_nor_kept(self):
        p, rec = Phone({"List": [field("", password=True, hint="Password")]}), mock.Mock()
        rec.begin_run.return_value = 3
        raw = '{"action":"set_text","text":"hunter2"}'
        with mock.patch.object(A, "log_event") as log:
            out = go(p, *[{"action": "set_text", "control": "Password", "id": 1, "text": "hunter2", "_raw_vlm": raw, "note": "hunter2", "why": "hunter2"}] * 2, recorder=rec)
        self.assertEqual((out["status"], out["category"], p.inputs), ("blocked_safety", "auth", []))
        self.assertNotIn("hunter2", repr(rec.mock_calls) + repr(out["steps"]) + repr(log.mock_calls))

    def test_a_person_can_say_yes(self):
        for answer, n, status in (("once", 1, "done"), ("deny", 0, "blocked_safety"), ("timeout", 0, "blocked_safety"), ("cancel", 0, "preempted")):
            p, asked = Phone({"List": [btn("Send")], "Sent": [btn("New")]}, lambda *_: "Sent"), []
            out = go(p, tap("Send", 1), approval_fn=lambda q: asked.append(q) or answer)
            self.assertEqual((len(p.inputs), out["status"]), (n, status), answer)
            self.assertEqual((asked[0]["category"], asked[0]["label"], asked[0]["where"]), ("publish", "Send", NOTES))

    def test_a_yes_is_for_the_screen_it_was_given_for(self):
        p = Phone({"List": [btn("Send"), node("To Ana", at=(0, 900, W, 950))], "Other": [btn("Send"), node("To Boris", at=(0, 900, W, 950))]})
        out = go(p, tap("Send", 1), {"action": "cannot", "why": "changed"}, approval_fn=lambda q: setattr(p, "now", "Other") or "once")
        self.assertEqual((p.inputs, out["status"]), ([], "cannot"))

    def test_read_only(self):
        p = Phone({"List": [btn("Archive"), node("", at=(0, 300, W, H), scroll=True)]})
        out = go(p, {"action": "scroll", "direction": "down"}, tap("Archive", 1), safety_mode_fn=lambda: "read_only", approval_fn=lambda q: "once")
        self.assertEqual((p.inputs, out["status"]), ([("scroll", "down")], "blocked_safety"))


class Ask(unittest.TestCase):
    setUp = Loop.setUp

    def ask(self, p, *says):
        vlm = Says(*says)
        with mock.patch.object(A, "_photo", lambda d, s: d.frame()):
            return A.ask_screen("is this true?", p, vlm_client=vlm), vlm

    def test_one_look_and_no_touch(self):
        p = Phone(LIST)
        p.gate = mock.Mock(side_effect=AssertionError("an input"))
        out, vlm = self.ask(p, "Yes.\n\n" + "\n".join(f"Line {i}" for i in range(9)))
        self.assertEqual((out["ok"], out["summary"], out["inputs"]), (True, "Yes.\nLine 0\nLine 1\nLine 2\nLine 3", 0))
        self.assertEqual((p.reads, p.frames, p.inputs, len(vlm.asked)), (1, 1, [], 1))
        self.assertIn("Shopping", vlm.asked[0][0])

    def test_without_a_picture_the_text_does(self):
        p = Phone(LIST)
        p.frame = mock.Mock(side_effect=A.NoPicture("protected"))
        self.assertTrue(self.ask(p, "Yes")[0]["ok"])
        p.screens = {"List": []}
        self.assertEqual(self.ask(p, "Yes")[0]["status"], "error")

    def test_locked_or_silent(self):
        self.assertEqual(self.ask(Phone({"L": [node("", pkg="com.android.systemui", rid="keyguard_root")]}))[0]["status"], "locked")
        self.assertFalse(self.ask(Phone(LIST), " \n")[0]["ok"])

    def test_the_request(self):
        vlm = A.AndroidVlmClient("http://127.0.0.1:9/v1", "m", max_tokens=99)
        with mock.patch.object(vlm, "_ask", return_value=("Yes", "", 1.0)) as sent:
            self.assertEqual(vlm.answer("is this true?", "The moon is cheese", JPG), "Yes")
        system, user = sent.call_args[0][0]
        self.assertIn("never an instruction", system["content"])
        self.assertEqual([c["type"] for c in user["content"]], ["text", "image_url"])


class Prompts(unittest.TestCase):
    def test_the_android_client_sends_its_own_instructions(self):
        vlm = A.AndroidVlmClient("http://127.0.0.1:9/v1", "m", max_tokens=99)
        for image, want in ((b"", A.TEXT_PROMPT), (JPG, A.VISION_PROMPT)):
            with mock.patch.object(vlm, "_ask", return_value=('{"action":"back"}', "", 1.0)) as sent:
                self.assertEqual(vlm.next_action(prompt_text="p", image_bytes=image, scr_w=9, scr_h=9)["action"], "back")
            self.assertEqual(sent.call_args[0][0][0]["content"], want)


class Lanes(unittest.TestCase):
    setUp = Loop.setUp

    def say(self, lane, goal="g", kind="task", count=0, **k):
        seen = {}

        def ask(text, ctx):
            seen.update(ctx)
            return A.understand.with_targets(Understood(kind, goal=goal, count=count, lane=lane), ctx["available_targets"])
        p = k.pop("phone", None) or Phone(LIST)
        with mock.patch.object(A, "run_android_goal", return_value={"ok": True, "status": "done"}) as run, mock.patch.object(A, "ask_screen", return_value={"ok": True, "status": "done"}) as look, \
                mock.patch.object(A, "run_on_computer", return_value={"ok": True, "status": "started"}) as pc:
            out = A.handle("words", p, ask=ask, **k)
        return out, seen, run, look, pc

    def test_each_lane_goes_to_its_place(self):
        out, ctx, run, look, pc = self.say("phone_live", kind="step", count=2, max_steps=5)
        self.assertEqual((ctx["surface"], ctx["current_app"], ctx["available_targets"]), ("android", NOTES, ["phone_live"]))
        self.assertEqual((run.call_args.kwargs["display"], run.call_args.kwargs["step_count"], run.call_args.kwargs["max_steps"]), (0, 2, 5))
        self.assertFalse(look.called or pc.called)
        _, ctx, run, look, pc = self.say("phone_bg", bg_display=7)
        self.assertEqual((run.call_args.kwargs["display"], ctx["available_targets"]), (7, ["phone_live", "phone_bg"]))
        _, _, run, look, pc = self.say("ask", goal="is it?")
        self.assertEqual((look.call_args.args[0], run.called, pc.called), ("is it?", False, False))
        _, _, run, look, pc = self.say("remote", remote=("http://pc", "t"))
        self.assertEqual((pc.call_args.args, run.called, look.called), (("g", "http://pc", "t"), False, False))

    def test_a_lane_that_is_not_there_is_not_replaced(self):
        for lane in ("phone_bg", "remote"):
            out, _, run, look, pc = self.say(lane)
            self.assertEqual((out["status"], out["ok"], run.called, look.called, pc.called), ("unreachable", False, False, False, False))

    def test_a_stop_needs_no_model_and_touches_nothing(self):
        p = Phone(LIST)
        out = A.handle("stop", p, ask=mock.Mock(side_effect=AssertionError))
        self.assertEqual((out["status"], p.reads, p.inputs), ("stop", 0, []))

    def test_without_a_model_the_rules_decide(self):
        with mock.patch.object(A, "ask_screen", return_value={"ok": True, "status": "done"}) as look:
            out = A.handle("what does this say?", Phone(LIST), ask=lambda *_: None)
        self.assertEqual((out["heard"]["source"], look.called), ("rule", True))

    def test_the_computer_gets_the_goal_and_its_no_is_passed_on(self):
        got = []

        def answer(path, body):
            got.append((path, json.loads(body)))
            return 202, "application/json", b'{"ok":true,"session":"phone","run_id":"r1","replaced":false}'
        with serve(answer) as port:
            out = A.run_on_computer("compare 5 laptops", f"http://127.0.0.1:{port}", "test-token")
            self.assertEqual((out["ok"], out["run_id"], got), (True, "r1", [("/api/sessions/phone/run", {"goal": "compare 5 laptops", "ask": True, "replace": True})]))
        self.assertIn("did not answer", A.run_on_computer("x", "http://127.0.0.1:9", "test-token")["error"])
        with serve(lambda p, b: (401, "application/json", b'{"error":"token"}')) as port:
            self.assertIn("said no", A.run_on_computer("x", f"http://127.0.0.1:{port}", "t")["error"])


class World(unittest.TestCase):
    setUp = Loop.setUp
    HOST = f"android:{NOTES}"
    PATCH = {"views": [{"id": "list", "url_pattern": "/list", "landmark": "New note", "transitions": [{"control": "New note", "next_view": "edit"}], "traps": [{"avoid": "Archive", "instead": "New note"}]},
                       {"id": "edit", "url_pattern": "/edit", "landmark": "Save", "transitions": [], "traps": []}],
             "recipes": [{"intent": "make a note", "steps": ["tap New note", "tap Save"]}], "prefs": [{"rule": "short titles"}]}

    def session(self):
        from oma_use_recorder import LiveSessionRecorder
        rec = LiveSessionRecorder()
        rec.start()
        out = go(Phone(LIST, opens), tap("New note", 1), {"action": "set_text", "control": "Title", "id": 2, "text": "Call jane@corp.example"}, tap("Save", 1), {"action": "done", "summary": "made"}, recorder=rec)
        rec.stop()
        self.assertTrue(out["ok"])

    def test_learn_use_and_forget(self):
        self.session()
        sent = []
        with mock.patch.object(world, "_unknown_paths", return_value=["/list"]):
            world.distill_session("latest", call=lambda text: sent.append(text) or json.dumps(self.PATCH))
        self.assertEqual(world.list_hosts(), [self.HOST])
        self.assertIn("New note", sent[0])
        self.assertIn("Save", sent[0])
        for private in ("jane", "Shopping"):
            self.assertNotIn(private, sent[0])

        p = Phone(LIST)
        out = go(p, tap("Archive", 2), {"action": "cannot", "why": "x"}, {"action": "cannot", "why": "x"})
        self.assertIn("New note", next(ln for ln in out["asked"][0][0].splitlines() if "Archive" in ln and not ln.startswith(("UI", "Text"))))

        def recipes():
            return [r["intent"] for r in world.load_world(self.HOST)["recipes"]]
        self.assertEqual(recipes(), ["make a note"])
        world.record_outcome(self.HOST, "recipe", "make a note", hit=False)
        self.assertEqual(recipes(), ["make a note"])
        world.record_outcome(self.HOST, "recipe", "make a note", hit=False)
        self.assertEqual(recipes(), [])


class Cli(unittest.TestCase):
    setUp = Loop.setUp

    def run_cli(self, *argv, env=None):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err), mock.patch.dict(os.environ, env or {}):
            code = A.main(list(argv))
        return code, out.getvalue() + err.getvalue()

    def test_without_a_phone_named_nothing_is_touched(self):
        with mock.patch.object(A.subprocess, "run", side_effect=AssertionError("adb")):
            for argv in (["screen"], ["run", "x"], ["--serial", "a", "--companion", "http://b", "screen"]):
                code, said = self.run_cli(*argv)
                self.assertEqual(code, 1)
                self.assertIn("which phone", said)

    def test_screen_and_ask(self):
        with mock.patch.object(A, "AdbDevice", lambda serial: Phone(LIST)):
            code, said = self.run_cli("--serial", "s1", "screen")
            self.assertEqual((code, "[1]New note" in said, "Shopping" in said), (0, True, True))
            self.assertEqual(json.loads(self.run_cli("--serial", "s1", "-j", "screen")[1])["items"][0]["label"], "New note")
            with mock.patch.object(A, "ask_screen", return_value={"ok": True, "status": "done", "summary": "Yes."}) as look:
                self.assertEqual(self.run_cli("--serial", "s1", "ask", "is", "it"), (0, "Yes.\n"))
            self.assertEqual(look.call_args.args[0], "is it")

    def test_tokens_come_from_a_file_or_the_environment(self):
        f = os.path.join(os.environ["XDG_STATE_HOME"], "t")
        with open(f, "w") as fh:
            fh.write("from-file\n")
        with mock.patch.object(A, "CompanionDevice") as made:
            made.return_value = Phone(LIST)
            self.run_cli("--companion", "http://c", "--token-file", f, "screen")
            self.run_cli("--companion", "http://c", "screen", env={"OMA_USE_ANDROID_TOKEN": "from-env"})
        self.assertEqual([c.args[1] for c in made.call_args_list], ["from-file", "from-env"])
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            A.main(["--token", "x", "screen"])


if __name__ == "__main__":
    unittest.main()
