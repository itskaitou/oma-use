"""Live control of a native app: when it is chosen, that it lands where it should, and that it gives way to the person."""
import isolate  # noqa: F401  first: keeps logs out of ~/.local/state
import io
import os
import pty
import subprocess
import sys
import termios
import threading
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "lib"))
import oma_use_native_live as N  # noqa: E402
from oma_use_voice import VoiceConfig, VoiceController, _load_oma_used, load_voice_config  # noqa: E402
import oma_use_understand as understand  # noqa: E402
from oma_used_compositor import HardwarePreemptor, HyprlandStateClient  # noqa: E402

try:
    from PIL import Image
except ImportError:
    Image = None


def win(addr, cls, title="", ws=1, rect=(0, 0, 1000, 800), **more):
    return {"address": addr, "class": cls, "title": title or cls, "rect": list(rect), "workspace": ws, "pid": 4_000_000 + int(addr[2:], 16), "focused": False, **more}


def desk(*wins, mouse=(500, 400), mons=None, layers=()):
    return {"ok": True, "windows": [dict(w) for w in wins], "cursor": {"x": mouse[0], "y": mouse[1]}, "layers": list(layers),
            "monitors": mons or [{"name": "A", "x": 0, "y": 0, "width": 2000, "height": 1000, "activeWorkspace": 1},
                                 {"name": "B", "x": 2000, "y": 0, "width": 2000, "height": 1000, "activeWorkspace": 2}]}


def picture(n):
    im = Image.new("L", (400, 320), 255)
    im.paste(0, (10, 10, 60 + n * 7 % 300, 60))
    out = io.BytesIO()
    im.save(out, format="JPEG")
    return out.getvalue()


class Desktop:
    """Answers like oma-used. Every input changes the picture, unless dead."""

    def __init__(self, state, items=(), dead=False):
        self.st, self.items, self.dead = state, list(items), dead
        self.inputs, self.calls, self.view = [], [], 0
        self.on_input = lambda m, p: None
        self.nack = False

    def __call__(self, method, p=None):
        p = p or {}
        self.calls.append((method, p))
        if method == "state":
            return {**self.st, "windows": [dict(w) for w in self.st["windows"]]}
        if method == "capture":
            with open(p["out_path"], "wb") as fh:
                fh.write(picture(self.view))
            return {"ok": True, "region": p["region"]}
        if method == "ax.tree":
            return {"ok": True, "items": self.items}
        if method == "dispatch":
            return {"ok": True}
        if method.startswith("input."):
            if self.nack:
                return {"ok": False, "error": "input.nack"}
            self.inputs.append((method[6:], p))
            self.view += 0 if self.dead else 1
            if p.get("x2", p.get("x")) is not None:
                self.st["cursor"] = {"x": p.get("x2", p.get("x")), "y": p.get("y2", p.get("y"))}
            self.on_input(method, p)
        return {"ok": True}

    def kinds(self):
        return [k for k, _ in self.inputs]


class Says:
    """A model that gives these answers; x and y already scaled, as the real client does."""

    def __init__(self, *answers, before=None):
        self.answers, self.before, self.prompts, self.hung_up = list(answers), before, [], threading.Event()

    def next_action(self, prompt_text, image_bytes, scr_w, scr_h, **_):
        self.prompts.append(prompt_text)
        if self.before:
            self.before()
        a = self.answers.pop(0) if self.answers else {"action": "done", "answer": "ok"}
        return N.LiveCuaVlmClient.next_action.__globals__["_rescale_norm_action"](a, scr_w, scr_h)

    def abandon(self):
        self.hung_up.set()


APP = win("0x1", "org.gnome.Nautilus", "Home", focused=True, rect=(100, 50, 1000, 800))


def click(control="Downloads", x=500, y=500, **k):
    return {"action": "click", "control": control, "x": x, "y": y, **k}


def go(d, *says, goal="open downloads", window=None, vlm=None, prompt=lambda pid: "", **k):
    k.setdefault("safety_mode_fn", lambda: "ask")
    vlm = vlm or Says(*says)
    w = window or next(w for w in d.st["windows"] if w["focused"])
    return N.run_live_native_goal(goal, N.window_match(w, d.st), rpc_fn=d, vlm_client=vlm, prompt_fn=prompt, target=k.pop("target", "bg:t"), **k)


class Pick(unittest.TestCase):
    PAGE = win("0x9", "brave-browser", "News - Brave", rect=(0, 0, 1900, 900))

    def pick(self, goal, state, page=None, named=False, over=None, follow_up=False):
        tab = page and {"window": page, "named": named}
        hit = N.pick_window(goal, state, over and {"kind": "live_window", "address": over}, tab, follow_up)
        return hit and hit["address"]

    def test_an_app_alone_on_the_screen(self):
        self.assertEqual(self.pick("scroll down", desk(APP)), "0x1")
        away = {**self.PAGE, "workspace": 7}
        self.assertEqual(self.pick("scroll down", desk(APP, away), away), "0x1")
        self.assertIsNone(self.pick("on the news site scroll down", desk(APP, away), away, named=True))
        term = win("0x2", "foot", focused=True)
        self.assertEqual(self.pick("list the files", desk(term, away), away), "0x2")
        self.assertIsNone(self.pick("scroll", desk()))

    def test_a_browser_in_front_is_never_driven_with_the_mouse(self):
        on = {**self.PAGE, "focused": True}
        note = {**APP, "focused": False, "workspace": 2, "rect": [2000, 0, 900, 900]}
        self.assertIsNone(self.pick("scroll down", desk(on, note), on))
        self.assertIsNone(self.pick("scroll down", desk(on, note), None))  # also one without a debugging port
        self.assertIsNone(self.pick("scroll down", desk(self.PAGE, {**note, "focused": True}), self.PAGE))  # the mouse is on it

    def test_a_web_app_window_is_an_app_unless_the_browser_lane_reaches_it(self):
        files = win("0x4", "chrome-127.0.0.1__-Default", "Files", focused=True)
        self.assertEqual(self.pick("open downloads", desk(files)), "0x4")
        self.assertIsNone(self.pick("open downloads", desk(files), files))
        self.assertIsNone(self.pick("open downloads in files", desk(files), files))
        self.assertIsNone(self.pick("open downloads", desk({**files, "class": "brave-browser"})))

    def test_page_in_view_beside_a_terminal_or_a_follow_up(self):
        term = win("0x2", "foot", ws=2, rect=(2000, 0, 900, 900), focused=True)
        app = {**term, "class": "obsidian"}
        self.assertIsNone(self.pick("scroll down", desk(self.PAGE, term, mouse=(2100, 50)), self.PAGE))
        self.assertEqual(self.pick("run it in the terminal", desk(self.PAGE, term, mouse=(2100, 50)), self.PAGE), "0x2")
        self.assertEqual(self.pick("scroll down", desk(self.PAGE, app, mouse=(2100, 50)), self.PAGE), "0x2")
        self.assertIsNone(self.pick("scroll down", desk(self.PAGE, app, mouse=(2100, 50)), self.PAGE, follow_up=True))
        self.assertEqual(self.pick("search obsidian for tea", desk(self.PAGE, app), self.PAGE, follow_up=True), "0x2")

    def test_a_page_under_a_full_screen_app_is_not_in_view(self):
        full = {**APP, "fullscreen": True}
        self.assertEqual(self.pick("scroll down", desk(self.PAGE, full), self.PAGE), "0x1")

    def test_words_that_only_look_like_an_app(self):
        page, note = self.PAGE, {**APP, "focused": False, "workspace": 2, "rect": [2000, 0, 900, 900]}
        self.assertIsNone(self.pick("open the files tab", desk({**page, "focused": True}, note), page))
        self.assertEqual(self.pick("open downloads in files", desk({**page, "focused": True}, note), page), "0x1")

    def test_desktop_commands(self):
        for said, want in (("Switch to workspace 2.", ("workspace", "2")), ("go to desktop three", ("workspace", "3")), ("close this window", ("close", "")),
                           ("close the window and save", None), ("open workspace settings", None), ("close the Save dialog", None)):
            self.assertEqual(N.desktop_command(said), want, said)


@unittest.skipIf(Image is None, "needs Pillow")
class Loop(unittest.TestCase):
    def setUp(self):
        for name in ("EFFECT_S", "SLOW_EFFECT_S"):
            self.enterContext(mock.patch.object(N, name, 0.2))
        self.enterContext(mock.patch.object(N, "HAND_RESTS_S", 0.1))
        self.enterContext(mock.patch.object(N, "load_safety_policy", lambda: N.SafetyGuard().policy))

    def test_a_click_lands_in_the_window_wherever_it_is(self):
        # 0 to 1000 across the window: on one screen, on the second one, and hanging over an edge
        for rect, want in (((100, 50, 1000, 800), (600, 450)), ((2100, 20, 600, 400), (2400, 220)), ((-200, 0, 1000, 800), (400, 400))):
            d = Desktop(desk({**APP, "rect": list(rect), "workspace": 1 if rect[0] < 2000 else 2}))
            r = go(d, click())
            self.assertTrue(r["ok"], r)
            p = d.inputs[0][1]
            self.assertEqual((p["x"], p["y"], p["global_coords"]), (*want, True))

    def test_the_picture_ends_at_the_edge_of_a_scaled_screen(self):
        d = Desktop(desk({**APP, "rect": [0, 0, 1500, 900]}, mons=[{"name": "e", "x": 0, "y": 0, "width": 2560, "height": 1600, "scale": 2.0, "activeWorkspace": 1}]))
        go(d, click(x=1000, y=1000))
        self.assertEqual(next(p["region"] for m, p in d.calls if m == "capture"), [0, 0, 1280, 800])
        self.assertEqual((d.inputs[0][1]["x"], d.inputs[0][1]["y"]), (1279, 799))

    def test_every_action(self):
        d = Desktop(desk(APP))
        seen = []
        r = go(d, {**click(), "action": "double_click"}, {**click(), "action": "right_click"}, {"action": "type", "text": "a" * 30, "enter": True},
               {"action": "type", "control": "Name", "x": 10, "y": 10, "text": "tea", "clear": True}, {"action": "key", "name": "ctrl+f"},
               {"action": "scroll", "dir": "up", "x": 500, "y": 500, "amount": 4}, {"action": "drag", "x1": 0, "y1": 0, "x2": 500, "y2": 500},
               {"action": "wait", "seconds": 0.3}, {"action": "done", "answer": "all"}, on_action=lambda i: seen.append(i["kind"]))
        self.assertEqual((r["status"], r["summary"], r["lane"]), ("done", "all", "live_native"))
        self.assertEqual(d.kinds(), ["click", "click", "type", "type", "key", "click", "key", "type", "key", "move", "scroll", "drag"])
        self.assertEqual([p.get("double") for k, p in d.inputs if k == "click"], [True, False, False])
        self.assertEqual(d.inputs[1][1]["button"], "right")
        self.assertEqual("".join(p["text"] for k, p in d.inputs if k == "type"), "a" * 30 + "tea")
        self.assertEqual([p["combo"] for k, p in d.inputs if k == "key"], ["Return", "ctrl+a", "ctrl+f"])
        self.assertEqual(next(p["notches"] for k, p in d.inputs if k == "scroll"), -4)
        self.assertEqual(seen, ["double_click", "right_click", "type", "click", "type", "key", "scroll", "drag"])

    def test_nothing_goes_out_for_an_answer_that_is_not_clear(self):
        d = Desktop(desk(APP))
        go(d, {"action": "click", "control": "A", "x": "left"}, {"action": "key", "name": "super+q"}, {"action": "key", "name": "ctrl+alt+t"}, {"action": "type", "text": ""}, {"action": "dance"})
        self.assertEqual(d.inputs, [])

    def test_a_counted_step_is_done_exactly_that_often(self):
        for n in (1, 3):
            d = Desktop(desk(APP))
            r = go(d, *[click("Next")] * 9, goal="next", step_count=n)
            self.assertEqual((r["ok"], r["ended_by"], d.kinds()), (True, "step_count", ["click"] * n))

    def test_a_step_without_a_visible_effect_is_not_tried_again(self):
        d = Desktop(desk(APP), dead=True)
        r = go(d, *[click("Mute")] * 9, goal="mute", step_count=1)
        self.assertEqual((r["ok"], r["status"], d.kinds()), (False, "no_change", ["click"]))

    def test_a_click_on_the_way_there_may_change_nothing(self):
        class Judge(N.NativeVlmClient):
            def __init__(self):
                super().__init__("http://127.0.0.1:9", "m")
                self.left = [click("Name"), {"action": "type", "text": "tea"}, click("OK")]

            def next_action(self, prompt_text, image_bytes, scr_w, scr_h, **_):
                return N.LiveCuaVlmClient.next_action.__globals__["_rescale_norm_action"](self.left.pop(0), scr_w, scr_h)

            def carried_out(self, goal, did, times=1):
                return did.startswith("typed")
        d = Desktop(desk(APP), dead=True)
        d.on_input = lambda m, p: setattr(d, "view", 5) if m == "input.type" else None
        r = go(d, vlm=Judge(), goal="name it tea", step_count=1)
        self.assertEqual((r["ok"], d.kinds()), (True, ["click", "type"]))

    # ---- stop ----
    def test_a_stop_lets_nothing_more_out(self):
        stop = threading.Event()
        d = Desktop(desk(APP))
        self.assertEqual(go(d, click(), vlm=Says(click(), before=stop.set), cancel_event=stop)["status"], "preempted")
        self.assertEqual(d.inputs, [])
        for method, kinds in (("input.click", ["click"]), ("input.type", ["click", "type"])):  # in the middle of an action
            stop, d = threading.Event(), Desktop(desk(APP))
            d.on_input = lambda m, p: m == method and stop.set()
            r = go(d, {"action": "type", "control": "Name", "x": 5, "y": 5, "text": "b" * 200, "enter": True}, cancel_event=stop)
            self.assertEqual((r["status"], d.kinds()), ("preempted", kinds))

    def test_a_stop_between_the_last_look_and_the_input(self):
        stop, d = threading.Event(), Desktop(desk(APP))

        class Clocks:
            def mark(self, what):
                if what == "action":
                    stop.set()
        self.assertEqual(go(d, click(), cancel_event=stop, clocks=Clocks())["status"], "preempted")
        self.assertEqual(d.inputs, [])

    def test_a_stop_hangs_up_on_the_model(self):
        stop, vlm, d = threading.Event(), Says(click()), Desktop(desk(APP))
        threading.Timer(0.15, stop.set).start()
        vlm.before = lambda: vlm.hung_up.wait(2)
        self.assertEqual(go(d, vlm=vlm, cancel_event=stop)["status"], "preempted")
        self.assertTrue(vlm.hung_up.is_set())
        self.assertEqual(d.inputs, [])

    # ---- the person's hand ----
    def test_a_moved_mouse_ends_the_run(self):
        d = Desktop(desk(APP))
        turn = []

        def hand():
            turn.append(1)
            if len(turn) == 2:
                d.st["cursor"] = {"x": 900, "y": 90}
        r = go(d, vlm=Says(click(), click("Music"), before=hand))
        self.assertEqual((r["ok"], r["status"], len(d.inputs)), (False, "yielded", 1))

    def test_before_the_first_input_it_waits_for_the_hand_to_rest(self):
        d = Desktop(desk(APP))
        turn = []

        def hand():
            turn.append(1)
            if len(turn) == 1:
                d.st["cursor"] = {"x": 900, "y": 90}
        vlm = Says(click(), click(), before=hand)
        r = go(d, vlm=vlm)
        self.assertEqual((r["status"], len(d.inputs)), ("done", 1))
        self.assertIn("the person was using the mouse", vlm.prompts[1])
        d, mover = Desktop(desk(APP)), [0]
        real = d.__call__

        def restless(m, p=None):
            mover[0] += 30
            d.st["cursor"] = {"x": 300 + mover[0] % 900, "y": 90}
            return real(m, p)
        with mock.patch.object(N, "HAND_WAIT_S", 0.3):
            r = N.run_live_native_goal("x", N.window_match(APP, d.st), rpc_fn=restless, vlm_client=Says(click()), target="bg:t")
        self.assertEqual((r["status"], d.inputs), ("yielded", []))

    def test_a_refused_input_and_a_reported_hand_end_the_run(self):
        d = Desktop(desk(APP))
        d.on_input = lambda m, p: setattr(d, "nack", True)
        self.assertEqual(go(d, click(), click("Music"))["status"], "yielded")
        self.assertEqual(len(d.inputs), 1)
        d, told = Desktop(desk(APP)), []

        def rpc(m, p=None):
            if m == "events.poll" and d.inputs and not told:
                told.append(1)
                return {"ok": True, "events": [{"event": "input.nack", "reason": "physical_key:30"}]}
            return d(m, p)
        vlm = Says(click(), click("Music"))
        vlm.before = lambda: d.inputs and vlm.hung_up.wait(2)
        r = N.run_live_native_goal("x", N.window_match(APP, d.st), rpc_fn=rpc, vlm_client=vlm, target="bg:t")
        self.assertEqual((r["status"], len(d.inputs), vlm.hung_up.is_set()), ("yielded", 1, True))

    def test_a_hand_between_two_turns(self):
        d = Desktop(desk(APP))

        def rpc(m, p=None):
            if m == "capture" and d.inputs:
                d.st["cursor"] = {"x": 900, "y": 90}
            return d(m, p)
        r = N.run_live_native_goal("x", N.window_match(APP, d.st), rpc_fn=rpc, vlm_client=Says(click(), click("Music")), target="bg:t")
        self.assertEqual((r["status"], len(d.inputs)), ("yielded", 1))

    def test_another_window_or_a_menu_in_front_ends_the_run(self):
        other = win("0x2", "obsidian")

        def switch():
            for w in d.st["windows"]:
                w["focused"] = w["address"] == "0x2"
        d = Desktop(desk(APP, other))
        self.assertEqual(go(d, vlm=Says(click(), before=switch))["status"], "yielded")
        self.assertEqual(d.inputs, [])
        d = Desktop(desk(APP, layers=["omarchy-bar"]))
        self.assertEqual(go(d, vlm=Says(click(), before=lambda: d.st.update(layers=["omarchy-bar", "launcher"])))["status"], "yielded")
        self.assertEqual(d.inputs, [])
        d = Desktop(desk(APP))
        self.assertTrue(go(d, vlm=Says(click(), before=lambda: d.st.update(layers=["oma-use-hud", "notifications"])))["ok"])

    def test_a_dialog_our_click_opened_is_followed(self):
        d = Desktop(desk(APP))

        def opened(m, p):
            if len(d.inputs) == 1:
                d.st["windows"][0]["focused"] = False
                d.st["windows"].append(win("0x5", "org.gnome.Nautilus", "New Folder", rect=(400, 400, 200, 100), focused=True))
        d.on_input = opened
        r = go(d, click("New Folder"), click("Name", 500, 500))
        self.assertTrue(r["ok"], r)
        self.assertEqual((d.inputs[1][1]["x"], d.inputs[1][1]["y"]), (500, 450))

    def test_a_window_that_moved_is_looked_at_again(self):
        d = Desktop(desk(APP))
        vlm = Says(click(), click())
        vlm.before = lambda: d.st["windows"][0].update(rect=[300, 50, 1000, 800])
        self.assertTrue(go(d, vlm=vlm)["ok"])
        self.assertEqual([p["x"] for _, p in d.inputs], [800])

    def test_a_window_lying_over_the_spot_is_not_clicked(self):
        d = Desktop(desk(APP, win("0x7", "mpv", rect=(550, 400, 100, 100), floating=True)))
        seen = []

        class Sees(Says):
            def next_action(self, prompt_text, image_bytes, **k):
                seen.append(Image.open(io.BytesIO(image_bytes)).convert("L").getpixel((200, 160)))  # (600,450) on the desktop
                return super().next_action(prompt_text, image_bytes, **k)
        go(d, vlm=Sees(click()))
        self.assertEqual(d.inputs, [])
        self.assertTrue(10 < seen[0] < 45, seen)  # painted over

    def test_a_window_that_closes_too_early_is_no_success(self):
        class Judge(N.NativeVlmClient):
            next_action = lambda self, **k: {"action": "key", "name": "Escape"}  # noqa: E731
            carried_out = lambda self, goal, did, times=1: "close" in goal  # noqa: E731
        for goal, want in (("open downloads", (False, "window_gone")), ("close the dialog", (True, "done"))):
            d = Desktop(desk(APP, win("0x2", "foot")))
            d.on_input = lambda m, p: d.st.update(windows=[{**d.st["windows"][-1], "focused": True}])
            r = go(d, vlm=Judge("http://127.0.0.1:9", "m"), goal=goal)
            self.assertEqual((r["ok"], r["status"], d.kinds()), (*want, ["key"]))

    def test_the_window_closed(self):
        d = Desktop(desk(APP, win("0x2", "foot")))

        def gone(m, p):
            d.st["windows"] = [{**d.st["windows"][1], "focused": True}]
        d.on_input = gone
        self.assertTrue(go(d, {"action": "key", "name": "ctrl+w"}, goal="close it", step_count=1)["ok"])
        self.assertEqual(d.kinds(), ["key"])

    # ---- secrets and what can not be undone ----
    def test_sign_in_windows_are_never_looked_at(self):
        for w in (win("0x3", "org.kde.polkit-kde-authentication-agent-1", focused=True), win("0x3", "gcr-prompter", focused=True), win("0x3", "1Password", focused=True),
                  win("0x3", "zenity", "Authentication Required", focused=True)):
            d = Desktop(desk(w))
            r = go(d, {"action": "type", "text": "hunter2"}, approval_fn=lambda info: "once")
            self.assertEqual((r["status"], r["category"], d.inputs), ("blocked_safety", "auth", []), w["class"])
            self.assertNotIn("capture", [m for m, _ in d.calls])

    def test_a_prompt_that_opens_while_it_thinks(self):
        d = Desktop(desk(APP, layers=["omarchy-bar", "omarchy-clock"]))
        r = go(d, vlm=Says({"action": "type", "text": "x"}, before=lambda: d.st.update(layers=["omarchy-bar", "omarchy-clock", "omarchy-polkit"])))
        self.assertEqual((r["status"], d.inputs), ("blocked_safety", []))

    def test_a_terminal_asking_for_a_password_gets_nothing(self):
        d = Desktop(desk(win("0x2", "foot", focused=True)))
        for a in ({"action": "type", "text": "x"}, {"action": "key", "name": "Return"}):
            r = go(d, a, prompt=lambda pid: "password", approval_fn=lambda info: "once")
            self.assertEqual((r["status"], r["category"], d.inputs), ("blocked_safety", "auth", []))
        waits = iter(["", "", "password"])  # it asks after the first line
        r = go(d, {"action": "type", "text": "ssh box\nhunter2\n"}, prompt=lambda pid: next(waits, "password"))
        self.assertEqual((r["status"], [p["text"] for _, p in d.inputs]), ("blocked_safety", ["ssh box\n"]))

    def test_sudo_and_risky_buttons_need_a_person(self):
        term, asked = win("0x2", "foot", focused=True), []
        ok = {"action": "type", "control": "Password", "x": 5, "y": 5, "text": "x"}
        for w, says, cat in ((term, [{"action": "type", "text": "sudo rm x", "enter": True}], "privilege"),
                             (term, [{"action": "type", "text": "su"}, {"action": "type", "text": "do ls"}], None),
                             (APP, [click("Delete")], "destructive"), (APP, [ok], "auth"), (APP, [{"action": "key", "name": "Delete"}], "destructive"),
                             (win("0x2", "chrome-127.0.0.1__-Default", "My Files", focused=True), [click("Trash")], "destructive"),
                             (win("0x2", "Slack", focused=True), [{"action": "type", "text": "hi", "enter": True}], "publish"),
                             ({**APP, "title": "Delete 3 files?"}, [click("OK")], "destructive")):
            d = Desktop(desk(w))
            r = go(d, *says)
            if cat is None:
                self.assertEqual(([p["text"] for _, p in d.inputs], r["status"]), (["su"], "blocked_safety"))
                continue
            self.assertEqual((r["status"], r["category"], d.inputs), ("blocked_safety", cat, []))
            r = go(d, *says, approval_fn=lambda info: asked.append(info["category"]) or "deny")
            self.assertEqual((r["status"], r["gate"], d.inputs), ("blocked_safety", "deny", []))
            r = go(d, *says, approval_fn=lambda info: "once")
            self.assertTrue(r["ok"] and d.inputs, (says, r))
        self.assertEqual(asked, ["privilege", "destructive", "auth", "destructive", "destructive", "publish", "destructive"])

    def test_the_label_the_app_gives_counts_too(self):
        d = Desktop(desk(APP), items=[{"role": "button", "raw_role": "push button", "name": "Delete forever", "cx": 600, "cy": 450, "box": [580, 440, 40, 20], "window_id": "0x1"}])
        self.assertEqual(go(d, click("Trash can"))["category"], "destructive")

    def test_the_control_under_the_point_is_named_not_the_one_the_model_meant(self):
        def key(name):  # under (500, 500) of APP
            return {"role": "button", "raw_role": "push button", "name": name, "cx": 600, "cy": 450, "box": [580, 440, 40, 20], "window_id": "0x1"}
        for kind, did in (("click", "clicked"), ("double_click", "double-clicked"), ("right_click", "right-clicked")):
            for real, meant, want in (("8", "4", "8 at (500,500) (not '4')"), ("Save", " save ", "Save"), ("8", None, "8"), ("", "4", "4"), (None, "4", "4"), (None, None, "there")):
                with self.subTest(kind=kind, real=real, meant=meant):
                    d, vlm, seen = Desktop(desk(APP), items=[] if real is None else [key(real)]), Says({**click(meant), "action": kind}), []
                    self.assertTrue(go(d, vlm=vlm, on_action=lambda i: seen.append(i["label"]))["ok"])
                    self.assertIn(f"PrevResult: {did} {want} changed:", vlm.prompts[1])
                    self.assertEqual(seen, [want.split(" at (")[0] if want != "there" else ""])

    def test_a_missed_click_tells_the_place_as_the_model_gave_it(self):
        for rect in ((100, 50, 1000, 900), (2300, 40, 1400, 900)):  # the second one on another screen
            with self.subTest(rect=rect):
                w = win("0x1", "org.gnome.Calculator", focused=True, rect=rect, ws=2 if rect[0] >= 2000 else 1)
                x, y = rect[0] + round(rect[2] * .367), rect[1] + round(rect[3] * .627)
                five = {"role": "button", "raw_role": "push button", "name": "5", "cx": x, "cy": y, "box": [x - 20, y - 10, 40, 20], "window_id": "0x1"}
                d, vlm = Desktop(desk(w, mouse=(rect[0] + 500, 400)), items=[five]), Says(click("4", 367, 627), click("5", 367, 627))
                self.assertTrue(go(d, vlm=vlm, goal="press 4")["ok"])
                self.assertIn("PrevResult: clicked 5 at (367,627) (not '4') changed:", vlm.prompts[1])
                self.assertEqual(vlm.prompts[2].count("clicked 5 at (367,627) (not '4')"), 1)  # among the last steps
                self.assertIn("PrevResult: clicked 5 changed:", vlm.prompts[2])

    def test_a_vague_button_is_judged_by_its_window_whatever_the_model_calls_it(self):
        def button(name, *more):
            return [{"role": "button", "raw_role": "push button", "name": name, "cx": 600, "cy": 450, "box": [580, 440, 40, 20], "window_id": "0x1"}, *more]
        asks = {"role": "label", "raw_role": "label", "name": "Delete 3 files?", "cx": 600, "cy": 300, "box": [500, 290, 200, 20], "window_id": "0x1"}
        risky = {**APP, "title": "Delete 3 files?"}
        for w, items, kind in ((risky, button("OK"), "click"), (risky, button(" Yes "), "click"), (risky, button("OK"), "double_click"), (APP, button("OK", asks), "click")):
            with self.subTest(title=w["title"], name=items[0]["name"], kind=kind):
                d, asked = Desktop(desk(w), items=items), []
                says = {**click("Photos"), "action": kind}
                r = go(d, says)
                self.assertEqual((r["status"], r["category"], d.inputs), ("blocked_safety", "destructive", []))
                r = go(d, says, approval_fn=lambda info: asked.append((info["category"], info["label"].strip())) or "deny")
                self.assertEqual((r["status"], d.inputs, asked), ("blocked_safety", [], [("destructive", items[0]["name"].strip())]))
                self.assertTrue(go(d, says, approval_fn=lambda info: "once")["ok"] and d.inputs)
        for w, name in ((APP, "OK"), (risky, "Photos"), (risky, "Cancel"), (risky, "")):  # nothing risky, or the control says what it does (or nothing at all)
            with self.subTest(title=w["title"], name=name):
                d = Desktop(desk(w), items=button(name))
                self.assertTrue(go(d, click("Photos"))["ok"] and d.inputs)

    def test_the_person_is_asked_about_the_control_under_the_point(self):
        def ask(real, meant):
            asked = []
            d = Desktop(desk(APP), items=[{"role": "button", "raw_role": "push button", "name": real, "cx": 600, "cy": 450, "box": [580, 440, 40, 20], "window_id": "0x1"}])
            r = go(d, click(meant), approval_fn=lambda info: asked.append((info["category"], info["label"])) or "deny")
            self.assertEqual((r["status"], d.inputs), ("blocked_safety", []))
            return asked
        self.assertEqual(ask("Delete forever", "Archive"), [("destructive", "Delete forever")])
        self.assertEqual(ask("Archive", "Delete forever"), [("destructive", "Archive")])  # what the model means to press counts too

    def test_showing_a_spot_names_the_control_that_is_there(self):
        d, spots = Desktop(desk(APP), items=[{"role": "button", "raw_role": "push button", "name": "8", "cx": 600, "cy": 450, "box": [580, 440, 40, 20], "window_id": "0x1"}]), []
        r = go(d, click("4"), show_fn=spots.append)
        self.assertEqual((r["status"], spots[0]["label"], d.inputs), ("shown", "8", []))

    def test_controls_without_a_place_are_only_named(self):
        there = {"role": "button", "raw_role": "button", "box": [100, 50, 90, 30], "cx": 145, "cy": 65, "window_id": "0x1"}
        d, vlm = Desktop(desk(APP), items=[{**there, "name": "Next"}, {**there, "name": "Delete all"}]), Says(click("Next", 40, 15))
        self.assertTrue(go(d, vlm=vlm)["ok"])
        self.assertIn("UI: [button]Next | [button]Delete all", vlm.prompts[0])
        d, vlm = Desktop(desk(APP), items=[{**there, "name": "Next"}]), Says()
        go(d, vlm=vlm)
        self.assertIn("[button]Next(45,19)", vlm.prompts[0])

    def test_password_fields_are_covered_in_the_picture(self):
        field = {"role": "password", "raw_role": "password text", "name": "Secret", "cx": 200, "cy": 100, "box": [120, 70, 200, 100], "window_id": "0x1", "focused": True}
        d, seen = Desktop(desk(APP), items=[field]), []

        class Sees(Says):
            def next_action(self, prompt_text, image_bytes, **k):
                seen.append(Image.open(io.BytesIO(image_bytes)).convert("L").getpixel((30, 30)))
                return super().next_action(prompt_text, image_bytes, **k)
        r = go(d, vlm=Sees({"action": "type", "text": "hunter2"}))
        self.assertEqual((r["category"], d.inputs), ("auth", []))
        self.assertTrue(10 < seen[0] < 45, seen)
        self.assertNotIn("hunter2", str(r))

    def test_read_only_only_scrolls(self):
        d = Desktop(desk(APP))
        self.assertEqual(go(d, {"action": "scroll", "direction": "down"}, click(), safety_mode_fn=lambda: "read_only")["category"], "read_only")
        self.assertEqual(d.kinds(), ["move", "scroll"])

    # ---- the desktop itself ----
    def test_what_is_known_about_the_app_is_told_and_counted(self):
        import tempfile
        import oma_use_world as W
        with tempfile.TemporaryDirectory() as td, mock.patch.dict(os.environ, {"XDG_STATE_HOME": td}):
            host = "app:org.gnome.nautilus"
            with W._locked():
                W._save(W.merge_patch(host, None, {"views": [], "recipes": [], "prefs": [{"rule": "use the list view"}]}))
            d, vlm = Desktop(desk(APP)), Says(click())
            go(d, vlm=vlm)
            self.assertIn("use the list view", vlm.prompts[0])
            other = Says(click())
            go(Desktop(desk(win("0x2", "org.example.Paint", "Paint", focused=True))), vlm=other)
            self.assertNotIn("use the list view", other.prompts[0])

    def test_desktop_commands_need_no_model(self):
        d = Desktop(desk(APP))
        self.assertTrue(go(d, command=("workspace", "4"))["ok"])
        sent = [p["commands"] for m, p in d.calls if m == "dispatch"]
        self.assertEqual((sent, d.inputs), ([["workspace number 4"]], []))
        d = Desktop(desk(APP))
        go(d, command=("workspace", "4"), target="live")
        self.assertEqual([p["commands"] for m, p in d.calls if m == "dispatch"], [['hl.dsp.focus({ workspace = "4" })']])
        d = Desktop(desk(APP))
        self.assertEqual(go(d, command=("close", ""))["status"], "no_change")  # it stayed open

    def test_the_mouse_is_let_go_of_at_the_end(self):
        d = Desktop(desk(APP))
        go(d, click())
        names = [m for m, _ in d.calls if m.startswith("preempt")]
        self.assertEqual((names[0], names[-1]), ("preempt.arm", "preempt.disarm"))
        self.assertTrue(N._RUN_LOCK.acquire(blocking=False))
        N._RUN_LOCK.release()


class Terminals(unittest.TestCase):
    def ask(self, code):
        pid, fd = pty.fork()
        if pid == 0:
            os.execvp(sys.executable, [sys.executable, "-c", code])
        try:
            end, buf = time.monotonic() + 8, b""
            while b"READY" not in buf and time.monotonic() < end:
                buf += os.read(fd, 100)
            time.sleep(0.15)
            return N.terminal_prompt(os.getpid())
        finally:
            os.kill(pid, 9)
            os.waitpid(pid, 0)
            os.close(fd)

    def test_a_hidden_line_is_a_password(self):
        self.assertEqual(self.ask("import getpass; print('READY', flush=True); getpass.getpass()"), "password")
        self.assertEqual(self.ask("print('READY', flush=True); input()"), "")
        self.assertEqual(self.ask("import tty,sys,time; tty.setraw(0); print('READY', flush=True); time.sleep(9)"), "")  # as a shell's line editor

    def test_sudo(self):
        tty = 136 << 8 | 250
        base = {10: ("foot", 1, 10, 0, -1), 11: ("bash", 10, 11, tty, 12), 12: ("sudo", 11, 12, tty, 12)}
        self.assertEqual(N.terminal_prompt(10, lambda: base), "password")  # nothing runs under it yet
        self.assertEqual(N.terminal_prompt(10, lambda: {**base, 13: ("pacman", 12, 12, tty, 12)}), "privilege")
        self.assertEqual(N.terminal_prompt(10, lambda: {10: base[10], 11: ("bash", 10, 11, tty, 11)}), "")
        self.assertEqual(N.terminal_prompt(99, lambda: base), "")


class Route(unittest.TestCase):
    """Through the voice router: which lane a request takes, and that both behave alike."""

    def voice(self, state, tab=None, understood=None, native=None, **cfg):
        self.browser, self.native, self.events = [], [], []

        def rpc(m, p=None):
            return state if m == "state" else {"ok": True}

        def run(where):
            def fn(**k):
                where.append(k)
                return native(**k) if native and where is self.native else {"ok": True, "summary": "ok"}
            return fn
        return VoiceController(VoiceConfig(**cfg), mode="live", rpc_fn=rpc, live_run_fn=run(self.browser), native_run_fn=run(self.native),
                               find_tab_fn=lambda *a, **k: tab, understand_fn=lambda text, ctx: understood, on_event=self.events.append)

    def lanes(self):
        return len(self.browser), len(self.native)

    PAGE = {**Pick.PAGE, "focused": True}
    TAB = {"ws_url": "ws://x", "url": "https://news.example/", "title": "News", "window": PAGE, "screen_label": "Live screen"}

    def test_brave_in_front_keeps_its_own_lane(self):
        v = self.voice(desk(self.PAGE, {**APP, "focused": False}), self.TAB)
        v.handle_utterance("scroll down", async_run=False)
        self.assertEqual(self.lanes(), (1, 0))
        self.assertIn("live_cdp", [e.get("mode") for e in self.events])
        v.handle_utterance("go to workspace 2", async_run=False)  # may be something on the page
        self.assertEqual(self.lanes(), (2, 0))

    def test_an_app_in_front_is_driven_with_everything_the_browser_lane_gets(self):
        step = understand.Understood("step", goal="scroll down", count=2)
        v = self.voice(desk(APP), understood=step)
        r = v.handle_utterance("scroll down twice", async_run=False)
        self.assertEqual((r["ok"], self.lanes()), (True, (0, 1)))
        k = self.native[0]
        self.assertEqual((k["step_count"], k["match"]["window"]["address"], k["command"]), (2, "0x1", None))
        self.assertTrue(all(callable(k[n]) for n in ("approval_fn", "step_delay_fn", "on_action", "recent_turns_fn", "on_phase", "safety_mode_fn")))
        v.set_pace("slower")
        self.assertGreater(k["step_delay_fn"](), 0)

    def test_switched_off_it_says_so_as_before(self):
        v = self.voice(desk(APP), live_native_fallback=False)
        self.assertEqual((v.handle_utterance("scroll down", async_run=False)["kind"], self.lanes()), ("no_live_tab", (0, 0)))
        with mock.patch.dict(os.environ, {"OMA_USE_LIVE_NATIVE_FALLBACK": "false"}):
            self.assertFalse(load_voice_config("/nonexistent").live_native_fallback)
        with mock.patch.dict(os.environ):
            os.environ.pop("OMA_USE_LIVE_NATIVE_FALLBACK", None)
            self.assertTrue(load_voice_config("/nonexistent").live_native_fallback)

    def test_a_process_that_may_not_touch_the_desktop_has_no_native_lane(self):
        for guard, want in (("1", False), ("", True)):
            with mock.patch.dict(os.environ, {"OMA_USE_NO_LIVE_LAUNCH": guard, "OMA_USE_ALLOW_LIVE_RUN": ""}), mock.patch("oma_use_voice._load_oma_used"):
                self.assertEqual(VoiceController(VoiceConfig(understand=False), mode="live")._native_lane, want)

    def test_workspace_command_on_an_empty_desktop(self):
        v = self.voice(desk())
        self.assertTrue(v.handle_utterance("switch to workspace 2", async_run=False)["ok"])
        self.assertEqual(self.native[0]["command"], ("workspace", "2"))
        self.assertEqual(v.handle_utterance("scroll down", async_run=False)["kind"], "no_live_tab")

    def test_a_follow_up_stays_with_the_page_until_the_person_moves_on(self):
        page = {**Pick.PAGE, "rect": [2000, 0, 1900, 900], "workspace": 2}
        note = {**APP, "class": "obsidian"}
        state = desk({**page, "focused": True}, {**note, "focused": False}, mouse=(2100, 50))
        v = self.voice(state, {**self.TAB, "window": page})
        v.handle_utterance("open the first story", async_run=False)
        state.update(desk(page, note))  # they click into their notes
        v.handle_utterance("scroll down", async_run=False)
        self.assertEqual(self.lanes(), (1, 1))

    def test_stop_and_replace_work_on_the_native_lane(self):
        started, stops = threading.Semaphore(0), []

        def native(**k):
            started.release()
            stops.append(k["cancel_event"].wait(5))
            return {"ok": False, "status": "preempted"}
        v = self.voice(desk(APP), native=native)
        v.handle_utterance("open downloads")
        self.assertTrue(started.acquire(timeout=5))
        v.handle_utterance("no, open music")
        self.assertTrue(started.acquire(timeout=5))
        self.assertEqual(v.handle_utterance("okay stop stop stop")["kind"], "stop")
        v._active_thread.join(5)
        self.assertEqual(stops, [True, True])


class Daemon(unittest.TestCase):
    def test_global_coordinates_on_a_scaled_and_a_turned_screen(self):
        c = HyprlandStateClient("live", "/nonexistent", "/nonexistent")
        c.state = lambda fresh=False: {"monitors": [{"name": "e", "x": 0, "y": 0, "width": 2560, "height": 1600, "scale": 2.0, "focused": True},
                                                    {"name": "p", "x": 1280, "y": 0, "width": 1920, "height": 1080, "scale": 1.0, "transform": 1}]}
        self.assertEqual(c.desktop_bounds("", logical=True)[:4], (0, 0, 1280 + 1080, 1920))
        self.assertEqual(c.desktop_bounds("")[:4], (0, 0, 3200, 1600))

    def test_a_click_reaches_the_compositor_in_its_own_units(self):
        used = _load_oma_used()
        server, sent = used.OmaUsedServer("/nonexistent/x.sock"), []
        mons = [{"name": "e", "x": 0, "y": 0, "width": 2560, "height": 1600, "scale": 2.0, "focused": True}, {"name": "p", "x": 1280, "y": 0, "width": 1920, "height": 1080, "scale": 1.0}]
        comp = HyprlandStateClient("live", "/nonexistent", "/nonexistent")
        comp.state = lambda fresh=False: {"monitors": mons, "windows": []}
        ctx = mock.MagicMock(is_bg=False, compositor=comp, preemptor=None, hud=None, target="live")
        ctx.check_preempted.return_value = ctx.check_fence.return_value = None
        ctx.vinput.click = lambda x, y, w, h, **k: sent.append((x, y, w, h))
        server._get_ctx = lambda target, hud=None: ctx
        for x, y in ((640, 400), (1300, 30)):  # the middle of the laptop's screen, and a corner of the other one
            got = server.handle_request({"method": "input.click", "params": {"target": "live", "x": x, "y": y, "global_coords": True}})
            self.assertTrue(got["ok"], got)
        self.assertEqual(sent, [(640, 400, 3200, 1080), (1300, 30, 3200, 1080)])

    def test_it_watches_again_right_after_it_was_told_to_stop(self):
        at = [0, 0]
        fired = threading.Event()
        p = HardwarePreemptor(lambda ev: (fired.set(), time.sleep(0.05)), cursor_probe=lambda: tuple(at))
        with mock.patch.object(p, "_open_evdev_fds"):
            for x in (500, 1000, 1500):  # armed again while the watch that just fired is still winding down
                p.arm()
                p._suppress_until = 0.0
                p.note_synthetic_input((x - 500, 0), hold_ms=0)
                at[0] = x
                self.assertTrue(fired.wait(2), x)
                fired.clear()
            p.disarm()


if __name__ == "__main__":
    unittest.main()
