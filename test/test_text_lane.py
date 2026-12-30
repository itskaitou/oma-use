"""A counted step is asked for without a picture first. The picture follows when the text does not settle it, and never a guess in its place."""
import isolate  # noqa: F401  first: keeps logs out of ~/.local/state
import os
import tempfile
import threading
import time
import unittest
from unittest import mock

import test_harness_steps as H
from oma_use_runner import load_vlm_config

L = H.L
B = "position:absolute;width:100px;height:40px;top:80px;"
H.PAGES.update({
    "/lane": f"""<title>Lane</title><style>body{{margin:0}}</style><button style="{B}left:20px" onclick="hit('open')">Open</button><button style="{B}left:140px" onclick="hit('show')">Show</button>
<button style="{B}left:260px;background:#00f" onclick="hit('blue')">Choose</button><button style="{B}left:380px;background:#f00" onclick="hit('red')">Choose</button>
<button style="{B}left:500px" onclick="n.push('dead')">Dead</button><label style="{B}left:620px"><input type=checkbox id=k>Dark mode</label>
<a style="{B}left:740px" href="#x"><button style="width:90px;height:30px" onclick="hit('both')">Read</button></a>
<div style="{B}left:20px;top:140px"><input type=checkbox id=z><label for=z>Loud</label></div><p id=o style="position:absolute;top:200px"></p>
<input type=password value="Hunter2-Zebra" aria-label="Password" style="position:absolute;left:20px;top:300px;width:200px;height:40px">
<div style="height:4000px"></div><button id=far style="height:40px" onclick="hit('far')">Far away</button>
<script>var n=[]; function hit(x) {{ n.push(x); o.textContent = 'Did ' + 'it '.repeat(n.length); }}</script>""",
})


def press(name, x, **more):
    return {"action": "click", "control": name, "x": x, "y": 100, **more}


LOOK = {"action": "need_vision", "why": "a colour"}
OPEN, SHOW, RED = press("Open", 70), press("Show", 190), press("Choose", 430)


class LaneVlm(H.Vlm):
    text_only = True

    def __init__(self, *acts):
        super().__init__(*acts)
        self.pictures, self.asked = [], []

    def next_action(self, prompt_text, image_bytes, *a, **k):
        self.pictures.append(image_bytes)
        return {"_vlm_ms": 100, **super().next_action(prompt_text)}

    def carried_out(self, goal, did, times=1):
        self.asked.append(did)
        return True


class Rec:
    def __init__(self):
        self.steps = []

    def begin_run(self, **k):
        return 1

    def record_event(self, *a, **k):
        pass

    def record_step(self, **k):
        self.steps.append(k)

    def end_run(self, *a, **k):
        pass


class Lane(H.Browser):
    def lane(self, *acts, goal="press it", path="/lane", **kw):
        kw.setdefault("step_count", 1)
        with mock.patch.object(H, "Vlm", LaneVlm):
            res, vlm = self.go(goal, *acts, path=path, **kw)
        return res, vlm, "".join("P" if p else "t" for p in vlm.pictures)

    def test_a_listed_control_takes_no_picture_and_the_recorder_still_gets_one(self):
        rec = Rec()
        res, vlm, asked = self.lane(OPEN, recorder=rec)
        self.assertEqual((res["status"], asked, self.js("n")), ("done", "t", ["open"]), res)
        self.assertTrue(rec.steps[0]["img_bytes"].startswith(b"\xff\xd8"))
        self.assertEqual(res["steps"][0]["action"]["_vlm_ms"], 100)

    def test_every_counted_step_goes_that_way_and_a_task_never(self):
        res, vlm, asked = self.lane(OPEN, step_count=3)
        self.assertEqual((res["status"], asked, len(self.js("n"))), ("done", "ttt", 3))
        self.assertEqual(self.lane(OPEN, H.DONE, step_count=0, live_reasoning_effort="none")[2], "PP")

    def test_need_vision_is_asked_again_once_with_the_picture_and_stays_there(self):
        res, vlm, asked = self.lane(LOOK, RED, step_count=2)
        self.assertEqual((res["status"], asked, self.js("n")), ("done", "tPP", ["red", "red"]))
        self.assertEqual(vlm.prompts[0], vlm.prompts[1])
        self.assertEqual([s["action"]["_vlm_ms"] for s in res["steps"]], [200, 100])
        res, _, asked = self.lane(LOOK)
        self.assertEqual((res["ok"], asked, self.js("n")), (False, "tPPPP", []))  # no more than its turns, and nothing pressed

    def test_what_the_text_does_not_settle_is_not_pressed_blindly(self):
        for blind in (press("Open", 190), press("Show", 70), press("Nothing", 70), {**OPEN, "control": ""}, {"action": "click", "x": 70, "y": 100}, press("Open", 600), press("Open", None),
                      {**OPEN, "y": 160}, press("Choose", 310), RED, H.DONE, {"action": "cannot", "why": "no"}, {"action": "wait"}, {"action": "zoom", "x": 1, "y": 1},
                      {"action": "scroll_click", "control": "Far away"}, {"action": "scroll_click", "control": "Open", "id": 1}, {"action": "select", "control": "Open", "id": 99, "option": "a"}, {}):
            res, _, asked = self.lane(blind, SHOW)
            self.assertEqual((res["status"], asked, self.js("n"), len(res["steps"])), ("done", "tP", ["show"], 1), blind)

    def test_its_name_counts_with_the_mark_and_in_any_case(self):
        for said in ("open", " Open ", "[2][btn]OPEN"):
            self.assertEqual(self.lane(press(said, 70), SHOW)[2], "t", said)

    def test_only_controls_that_are_really_two_are_twins(self):
        self.open("/lane")
        pm = self.cdp.page_map()
        self.assertEqual(pm["twins"], ["Choose"])
        chooses = [v for v in pm["visible"] if v["name"] == "Choose"]
        self.assertEqual(len(chooses), 2)
        self.assertNotEqual(chooses[0]["x"], chooses[1]["x"])
        self.assertEqual(sum(1 for v in pm["visible"] if v["name"] == "Dark mode"), 1)
        self.assertEqual(sum(1 for v in pm["visible"] if v["name"] == "Read"), 1)
        self.assertEqual(self.lane(press("Dark mode", 670), SHOW)[2], "t")
        self.assertEqual(self.lane(press("Read", 780), SHOW)[2], "t")
        # Stress cap: 20 identical visible buttons cap at 6 in UI: and mark the label as a twin
        self.js("for (let i = 0; i < 20; i++) { const b = document.createElement('button'); b.textContent = 'Delete'; b.style.cssText = `position:absolute;left:${20 + (i % 5) * 90}px;top:${360 + Math.floor(i / 5) * 45}px;width:80px;height:36px`; document.body.appendChild(b); }")
        pm2 = self.cdp.page_map()
        self.assertIn("Delete", pm2["twins"])
        self.assertEqual(sum(1 for v in pm2["visible"] if v["name"] == "Delete"), 6)

    def test_one_further_down_by_its_id(self):
        self.open("/lane")
        n = next(o["id"] for o in self.cdp.page_map()["offscreen"] if o["name"] == "Far away")
        res, _, asked = self.lane({"action": "scroll_click", "control": "Far away", "id": n})
        self.assertEqual((res["status"], asked, self.js("n")), ("done", "t", ["far"]))

    def test_without_effect_the_next_try_has_the_picture(self):
        res, vlm, asked = self.lane(press("Dead", 550), SHOW)
        self.assertEqual((res["status"], asked, self.js("n")), ("done", "tP", ["dead", "show"]))
        self.assertIn("changed nothing", vlm.prompts[1])

    def test_after_something_that_could_not_be_done_too(self):
        self.assertEqual(self.lane({"action": "key", "combo": "Foo"}, SHOW)[2], "tP")

    def test_a_step_on_the_way_is_followed_by_a_picture(self):
        with mock.patch.object(LaneVlm, "carried_out", side_effect=[False, True]):
            self.assertEqual(self.lane(OPEN, SHOW)[2], "tP")

    def test_a_change_only_the_picture_shows_is_not_pressed_twice(self):
        H.PAGES["/dots"] = f"""<title>Map</title><button style="{B}left:20px" onclick="n++;setTimeout(()=>m.getContext('2d').fillRect(0,0,700,400),50)">Zoom</button>
<canvas id=m width=700 height=400 style="position:absolute;top:140px"></canvas><script>var n=0</script>"""
        res, _, asked = self.lane(press("Zoom", 70), path="/dots")
        self.assertEqual((res["status"], self.js("n"), asked), ("done", 1, "t"))  # the next picture settled it, without a question

    def test_scrolls_are_one_normal_one_unless_it_says_little_or_lot(self):
        for act, far in (({"notches": 2}, 600), ({"by": "little"}, 240), ({"by": "lot"}, 1440), ({}, 600)):
            res, _, asked = self.lane({"action": "scroll", "direction": "down", **act})
            self.still()
            self.assertEqual((asked, self.js("scrollY")), ("t", far), act)
        self.lane(LOOK, {"action": "scroll", "direction": "down", "notches": 2})
        self.still()
        self.assertEqual(self.js("scrollY"), 240)

    def test_a_secret_is_in_no_text_and_covered_in_the_picture(self):
        res, vlm, asked = self.lane(LOOK, SHOW)
        self.assertNotIn("Zebra", "".join(vlm.prompts))
        self.assertIn("[pw]Password", vlm.prompts[0])
        from io import BytesIO
        from PIL import Image
        im = Image.open(BytesIO(vlm.pictures[1])).convert("RGB")
        f = im.width / self.js("innerWidth")
        for a, b in zip(im.getpixel((round(120 * f), round(320 * f))), L._MASK_RGB):
            self.assertLess(abs(a - b), 12)
        for rects, want in ((None, True), ([[0, 0, 9, 9]], False)):  # not known: withheld; one that came after the map was read: covered
            with mock.patch.object(L.CdpPageClient, "secret_rects", return_value=rects), mock.patch.object(L, "_mask_secret_pixels", wraps=L._mask_secret_pixels) as mask:
                _, vlm, _ = self.lane(LOOK, SHOW)
            self.assertEqual(vlm.pictures[1] == L._WITHHELD_FRAME, want)
            self.assertTrue(rects is None or rects[0] in mask.call_args_list[0][0][1])

    def test_the_safety_rules_hold(self):
        H.PAGES["/pay"] = f'<title>Shop</title><button style="{B}left:20px" onclick="n++">Pay now</button><script>var n=0</script>'
        res, _, asked = self.lane(press("Pay now", 70), path="/pay")
        self.assertEqual((res["status"], asked, self.js("n")), ("blocked_safety", "t", 0))

    def test_a_stop_while_it_thinks_and_a_failed_picture(self):
        stop = threading.Event()
        res, _, asked = self.lane(lambda p: stop.set() or LOOK, cancel_event=stop)
        self.assertEqual((res["status"], asked, self.js("n")), ("preempted", "t", []))
        with mock.patch.object(L.CdpPageClient, "screenshot_jpeg", side_effect=L.NoPicture("none")), self.assertRaises(L.NoPicture):
            self.lane(OPEN)
        self.assertEqual(self.js("n"), [])

    def test_no_action_at_all_gets_the_picture(self):
        def nothing(prompt):
            raise L.NoAction("prose")
        res, _, asked = self.lane(nothing, SHOW)
        self.assertEqual((res["status"], asked), ("done", "tP"))

    def test_the_picture_is_taken_while_it_thinks(self):
        real = L.CdpPageClient.screenshot_jpeg

        def slow(cdp, *a, **k):
            time.sleep(0.4)
            return real(cdp, *a, **k)
        at = []
        self.open("/lane")
        t0 = time.monotonic()
        with mock.patch.object(L.CdpPageClient, "screenshot_jpeg", slow):
            self.lane(lambda p: at.append(time.monotonic() - t0) or OPEN, path=None)
        self.assertLess(at[0], 0.4)

    def test_off_or_thinking_or_an_unreadable_page_means_a_picture(self):
        with mock.patch.dict(os.environ, {"OMA_USE_LIVE_TEXT_FAST_LANE": "false"}):
            self.assertEqual(self.lane(OPEN)[2], "P")
        self.assertEqual(self.lane(OPEN, live_reasoning_effort="low")[2], "P")
        with mock.patch.object(L.CdpPageClient, "page_map", return_value={}):
            self.assertEqual(self.lane(OPEN)[2], "P")


class Asking(unittest.TestCase):
    def test_without_a_picture_none_is_sent_and_it_has_its_own_instructions(self):
        seen = []
        with mock.patch.object(L.LiveCuaVlmClient, "_post_chat", side_effect=lambda b: (seen.append(b["messages"]), ({"choices": [{"message": {"content": '{"action":"back"}'}}]}, 1.0))[1]):
            vlm = L.LiveCuaVlmClient("http://127.0.0.1:9", "m")
            vlm.next_action("p", b"", 100, 100)
            vlm.next_action("p", b"x", 100, 100)
        self.assertEqual([[c["type"] for c in m[1]["content"]] for m in seen], [["text"], ["text", "image_url"]])
        self.assertEqual([m[0]["content"] for m in seen], [L._TEXT_ONLY_PROMPT, L._LIVE_CUA_SYSTEM_PROMPT])

    def test_the_setting(self):
        with tempfile.TemporaryDirectory() as td:
            path = os.path.join(td, "c.toml")
            for toml, env, want in (("", {}, True), ("[live]\ntext_fast_lane = false\n", {}, False), ("[live]\ntext_fast_lane = true\n", {"OMA_USE_LIVE_TEXT_FAST_LANE": "0"}, False),
                                    ('[live]\ntext_fast_lane = "off"\n', {}, False), ("live = 3\n", {}, True)):
                with open(path, "w", encoding="utf-8") as fh:
                    fh.write(toml)
                self.assertIs(load_vlm_config(path, env).live_text_fast_lane, want, toml)


if __name__ == "__main__":
    unittest.main()
