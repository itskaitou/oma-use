#!/usr/bin/env python3
"""--allow-seat-borrow goes to the app's workspace and back, and Steam or Windows apps are used on the hidden display only."""
from __future__ import annotations

import os
import signal
import sys
import threading
import time
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [os.path.join(ROOT, "lib"), os.path.join(ROOT, "test")]
import isolate  # noqa: F401, E402

import oma_use_native_live as N  # noqa: E402
import oma_use_runner as R  # noqa: E402
from test_native_live import Desktop, Says, click, desk, win  # noqa: E402

CONFIGURED = R.VLMConfig(base_url="http://127.0.0.1:9/v1", model="m")


class Shown(Desktop):
    """A desktop whose dispatches change what is shown, as Hyprland's do. The person works in 0xa on workspace 1."""

    def __init__(self, *more, front="0xa", **k):
        super().__init__(desk(win("0xa", "org.demo.Writer", ws=1), win("0xb", "org.demo.Orders", ws=5), *more, mouse=(700, 500)), **k)
        self.trail = []
        self.focus(front)

    def focus(self, address):
        for w in self.st["windows"]:
            w["focused"] = w["address"] == address
            if w["focused"]:
                self.show(w["workspace"])

    def show(self, ws):
        self.st["monitors"][1 if ws == 2 else 0]["activeWorkspace"] = ws
        self.trail.append(ws)
        for w in self.st["windows"]:
            w["focused"] = w["focused"] and w["workspace"] == ws

    def __call__(self, method, p=None):
        if method == "dispatch":
            said = p["commands"][0]
            if "address:" in said:
                self.focus(said.split("address:")[1].split('"')[0])
            elif "workspace" in said:
                self.show(int(said.split('"')[1]))
        return super().__call__(method, p)

    def there(self):
        return [ws for i, ws in enumerate(self.trail) if i == 0 or self.trail[i - 1] != ws]

    def front(self):
        return next((w["address"] for w in self.st["windows"] if w["focused"]), None)


class Borrow(unittest.TestCase):
    def setUp(self):
        for name, value in (("_BORROW_REST_S", 0.15), ("_ARRIVE_S", 0.01), ("HAND_WAIT_S", 0.6), ("HAND_RESTS_S", 0.05)):
            p = mock.patch.object(N, name, value)
            p.start()
            self.addCleanup(p.stop)
        p = mock.patch.dict(os.environ)
        p.start()
        self.addCleanup(p.stop)
        os.environ.pop("HYPRLAND_INSTANCE_SIGNATURE", None)

    def go(self, d, *says, goal="press save", ws="5", borrow=True, **k):
        with mock.patch.dict(os.environ, {"OMA_USE_ALLOW_LIVE_RUN": "1", "OMA_USE_LIVE_CDP_URL": "http://127.0.0.1:9"}), \
                mock.patch("oma_use_second_opinion.for_tasks", lambda: None):
            return R.run_goal(goal, workspaces=ws, allow_seat_borrow=borrow, rpc_fn=d, live_cdp_tabs=[], live_vlm_client=k.pop("vlm", None) or Says(*says), notify=False, **k)

    def test_there_and_back(self):
        d = Shown()
        res = self.go(d, click("Save"))
        self.assertTrue(res["ok"], res)
        self.assertEqual((d.there(), d.front(), d.kinds()), ([1, 5, 1], "0xa", ["click", "move"]))
        self.assertEqual(d.st["cursor"], {"x": 700, "y": 500})
        self.assertEqual((res["screen"], res["windows_touched"], res["workspaces"]), ({"switched": True, "returned": True}, ["0xb"], [5]))

    def test_without_the_flag_nothing_moves(self):
        d = Shown()
        res = self.go(d, click("Save"), goal="save the order", borrow=False)
        self.assertEqual((res["status"], d.there(), d.inputs), ("no_zero_seat_plan", [1], []))
        self.assertIn("Only if the person agreed", res["reason"])

    def test_an_empty_workspace_never_becomes_a_run_on_the_one_in_front(self):
        d = Shown()
        res = self.go(d, click("Save"), ws="9")
        self.assertEqual((res["status"], d.there(), d.inputs), ("no_zero_seat_target", [1], []))

    def test_it_comes_back_when_the_model_fails_or_time_runs_out(self):
        def fail():
            raise RuntimeError("model is gone")
        d = Shown()
        self.assertEqual((self.go(d, vlm=Says(before=fail))["status"], d.there(), d.front()), ("error", [1, 5, 1], "0xa"))
        d = Shown()
        with mock.patch.object(N, "BORROW_MAX_S", 0.3):
            res = self.go(d, *[click("Save")] * 20)
        self.assertEqual((res["status"], d.there(), d.front()), ("time_up", [1, 5, 1], "0xa"))

    def test_a_killed_run_comes_back(self):
        d, was = Shown(), signal.getsignal(signal.SIGTERM)
        d.on_input = lambda m, p: m == "input.click" and os.kill(os.getpid(), signal.SIGTERM)
        self.assertEqual((self.go(d, click("Save"), click("Save"))["status"], d.there()), ("preempted", [1, 5, 1]))
        self.assertIs(signal.getsignal(signal.SIGTERM), was)

    def test_the_person_goes_elsewhere_and_stays_there(self):
        d = Shown()
        d.on_input = lambda m, p: d.show(7)  # an empty workspace: no other window takes the focus
        res = self.go(d, click("Save"), click("Save"))
        self.assertEqual((res["status"], d.there(), d.kinds()), ("yielded_to_user", [1, 5, 7], ["click"]))
        self.assertEqual(res["screen"], {"switched": True, "returned": False, "person_moved_on": True})

    def test_a_busy_person_is_left_alone(self):
        d, over = Shown(), threading.Event()

        def hand():
            while not over.wait(0.02):
                d.st["cursor"] = {"x": d.st["cursor"]["x"] ^ 64, "y": 500}
        t = threading.Thread(target=hand)
        t.start()
        try:
            res = self.go(d, click("Save"))
        finally:
            over.set()
            t.join()
        self.assertEqual((res["status"], d.there(), d.inputs), ("yielded_to_user", [1], []))

    def test_a_password_prompt_in_front_stays_in_front(self):
        d = Shown(win("0xc", "polkit-gnome-authentication-agent-1", ws=1), front="0xc")
        self.assertEqual((self.go(d, click("Save"))["status"], d.there(), d.inputs), ("blocked_safety", [1], []))

    def test_one_at_a_time(self):
        stop = threading.Event()
        held = N._seat_lock(stop)
        try:
            with mock.patch.object(N, "BORROW_QUEUE_S", 0.2):
                d = Shown()
                self.assertEqual((self.go(d, click("Save"))["status"], d.there()), ("seat_busy", [1]))
        finally:
            held.close()

    def test_stop_before(self):
        d = Shown()
        res = self.go(d, click("Send Invoice"), goal="send the invoice", stop_before="Send")
        self.assertEqual((res["status"], res["stopped_before"], d.inputs, d.there()), ("stopped_at_boundary", "Send", [], [1, 5, 1]))


class DrawsItself(unittest.TestCase):
    def test_which_windows(self):
        for cls in ("steam_app_1486350", "notepad.exe", "Wine", "gamescope"):
            self.assertTrue(N.draws_itself({"class": cls}), cls)
        for cls in ("steam", "org.gnome.Nautilus", "winetricks-gui-like", "foot", "brave-browser"):
            self.assertFalse(N.draws_itself({"class": cls}), cls)

    def test_on_a_workspace_it_points_to_the_hidden_display(self):
        for borrow in (False, True):
            d = Shown(win("0xd", "steam_app_9", ws=6))
            res = Borrow.go(self, d, click("Play"), goal='click "Play"', ws="6", borrow=borrow)
            self.assertEqual((res["status"], d.there(), d.inputs), ("needs_hidden_display", [1], []))
            self.assertIn("oma-use bg run", res["reason"])

    def hidden(self, *says, words=(), **k):
        d = Desktop(desk(win("0xd", "steam_app_9", "Game", focused=True)))
        vlm = Says(*says)
        with mock.patch.object(N, "words_in", lambda image, rect: [dict(w) for w in words]), mock.patch("oma_use_second_opinion.for_tasks", lambda: None):
            return d, vlm, R.run_goal("start a new game", session="t", rpc_fn=d, live_vlm_client=vlm, vlm_config=CONFIGURED, **k)

    PLAY = {"role": "text", "name": "New Game", "box": [480, 380, 60, 20], "cx": 510, "cy": 390}

    def test_hidden_it_is_used_by_its_picture(self):
        did = []
        d, vlm, res = self.hidden(click("New Game", 510, 487), words=[self.PLAY], on_step=did.append)
        self.assertEqual((res["status"], res["subtier"], res["target"], d.kinds()), ("done", "native", "bg:t", ["click"]))
        self.assertIn("[text]New Game(510,488)", vlm.prompts[0])
        self.assertEqual([s["raw_action"] for s in did], ["click"])

    def test_hidden_stop_before_goes_by_the_words_on_screen_too(self):
        d, _, res = self.hidden(click("the blue button", 510, 487), words=[self.PLAY], stop_before="New Game")
        self.assertEqual((res["status"], res["target_label"], d.inputs), ("stopped_at_boundary", "New Game", []))

    def test_hidden_it_says_when_it_is_not_there(self):
        _, _, res = self.hidden({"action": "cannot", "reason": "no such button"})
        self.assertEqual((res["ok"], res["status"]), (False, "cannot"))

    def test_words_in_a_picture(self):
        import io
        import shutil
        try:
            from PIL import Image, ImageDraw, ImageFont
            font = ImageFont.load_default(size=22)
        except (ImportError, TypeError):
            self.skipTest("no PIL")
        if not shutil.which("tesseract"):
            self.skipTest("no tesseract")
        im = Image.new("RGB", (800, 500), "white")
        ImageDraw.Draw(im).text((300, 200), "Back to menu", fill="black", font=font)
        out = io.BytesIO()
        im.save(out, format="JPEG")
        got = [w for w in N.words_in(out.getvalue(), (1000, 100, 800, 500)) if w["name"] == "Back to menu"]
        self.assertEqual(len(got), 1)
        self.assertTrue(1300 < got[0]["cx"] < 1450 and 300 < got[0]["cy"] < 330, got)
        self.assertEqual(N.words_in(b"no picture", (0, 0, 10, 10)), [])


if __name__ == "__main__":
    unittest.main()
