"""Clicks go where they are aimed, "done" means done, back goes one page, a search ends with its results."""
import isolate  # noqa: F401  first: keeps logs out of ~/.local/state
import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "lib"))
import oma_use_cdp_live as L  # noqa: E402
import oma_use_world as W  # noqa: E402
import test_harness_steps as H  # noqa: E402
from test_harness_steps import DONE, click  # noqa: E402

BTN = "position:absolute;left:20px;width:200px;height:40px;"
H.PAGES.update({
    # An open search box the page map cannot see into, and a link out of view whose name is one word of the search
    "/overlay": f"""<title>Docs</title><body style="margin:0"><x-search style="{BTN}top:80px"></x-search><p id=out style="position:absolute;top:300px"></p>
<a style="position:absolute;top:3000px" href="/css">CSS</a><div style="height:4000px"></div><script>
const s=document.querySelector('x-search').attachShadow({{mode:'closed'}});s.innerHTML='<input style="width:190px;height:34px">';
s.firstChild.onkeydown=(e)=>{{if(e.key==='Enter')out.textContent='Results for '+s.firstChild.value}}</script>""",
    "/empty": f"""<title>Search</title><h1>Nothing found</h1><button id=reset style="{BTN}top:80px" onclick="n++;out.textContent='Filters are '+n">Reset filters</button>
<button style="{BTN}top:200px">Listing two</button><p id=out style="position:absolute;top:300px"></p><script>var n=0</script>""",
    "/pinned": """<title>Pinned</title><a style="position:fixed;left:20px;top:20px;width:200px;height:40px" href="/issues">Issues</a><div style="height:4000px">x</div>""",
    "/plus": f"""<title>Plus</title><button style="{BTN}top:80px" onclick="n++;out.textContent=n+' guests'">+</button><p id=out style="position:absolute;top:300px"></p><script>var n=0</script>""",
})
SCROLL = {"action": "scroll", "direction": "down", "why": "look for it"}
NO = {"carried_out": lambda goal, did, times=1: False}


class Words(unittest.TestCase):
    def test_the_model_is_asked_in_a_closed_form(self):
        vlm = L.LiveCuaVlmClient(base_url="http://127.0.0.1:9/v1", model="none")
        for text, want in (('{"carried_out": true}', True), ('{"carried_out":false}', False), ('{"carried_out":"yes"}', None), ("yes", None)):
            with mock.patch.object(vlm, "_post_chat", return_value=({"choices": [{"message": {"content": text}}]}, 1.0)):
                if want is None:
                    with self.assertRaises(ValueError):
                        vlm.carried_out("Open cars", "scrolled down")
                else:
                    self.assertIs(vlm.carried_out("Open cars", "scrolled down"), want)

    def test_the_prompt_offers_cannot_and_its_reply_is_read(self):
        self.assertIn('{"action":"cannot"', L._LIVE_CUA_SYSTEM_PROMPT)
        self.assertEqual(L._parse_plain_action("action: cannot\nwhy: no photo here")["action"], "cannot")

    def test_cannot_teaches_no_recipe_and_no_trap(self):
        step = {"event": "run.step", "run_id": 1, "url": "https://shop.example/find", "title": "t", "visual_diff": 0.0}
        got = W.extract_events([{"event": "run.start", "run_id": 1, "goal": "open the second"},
                                {**step, "step": 1, "action": {"action": "cannot", "why": "the list is empty"}, "outcome": "cannot: the list is empty"},
                                {"event": "run.end", "run_id": 1, "status": "cannot"}])["shop.example"]
        self.assertEqual((got["acted_paths"], got["friction"], got["signal"]), (set(), False, False))
        self.assertNotIn("done\n", "\n".join(got["lines"]) + "\n")
        self.assertIn("result=cannot", got["lines"][0])


class Honest(H.Browser):
    # 459
    def test_a_click_goes_where_it_was_aimed(self):
        typed = {"action": "click_type", "x": 100, "y": 100, "text": "CSS grid", "submit": True, "why": "Type CSS grid in search box"}
        _, vlm = self.go("Search for CSS grid", typed, DONE, path="/overlay")
        self.assertEqual((self.js("out.textContent"), self.js("scrollY")), ("Results for CSS grid", 0))
        self.assertIn("typed 'CSS grid' and pressed Return", vlm.prompts[1])

    # 460
    def test_a_scroll_never_ends_a_request_to_open_something(self):
        for says in (NO, {"carried_out": mock.Mock(side_effect=OSError)}):
            res, vlm = self.go("Open Issues", SCROLL, click(40), path="/pinned", step_count=1, says=says)
            self.assertEqual((res["status"], len(vlm.prompts)), ("done", 2))
            self.assertIn("not yet what was asked for", vlm.prompts[1])
        res, vlm = self.go("Scroll down", SCROLL, step_count=1, says=NO)  # asked for: no question needed
        self.assertEqual((res["status"], len(vlm.prompts)), ("done", 1))

    def test_pressing_something_else_is_not_done(self):
        res, vlm = self.go("Open the second listing", click(100, "reset filters"), {"action": "cannot", "why": "the list is empty"},
                           path="/empty", step_count=1, says=NO)
        self.assertEqual((res["ok"], res["status"], self.js("n")), (False, "cannot", 1))
        self.assertIn("the list is empty", res["error"])
        self.assertIn("output cannot instead", vlm.prompts[0])

    def test_a_wrong_no_never_presses_twice(self):
        res, _ = self.go("One more guest", click(100, "add"), path="/plus", step_count=1, says=NO)
        self.assertEqual((res["status"], self.js("n")), ("done", 1))

    def test_a_slow_effect_is_judged_too(self):
        res, vlm = self.go("open the list", click(160), {"action": "cannot", "why": "no list"}, step_count=1, says=NO)
        self.assertEqual((res["status"], self.js("n")), ("cannot", 1))

    def test_cannot_ends_the_run_and_presses_nothing(self):
        for kw in ({}, {"step_count": 1}):
            res, _ = self.go("Next photo", {"action": "cannot", "why": "no photo on this page"}, path="/empty", **kw)
            self.assertEqual((res["ok"], res["status"], self.js("n")), (False, "cannot", 0))
            self.assertIn("Can't do that here: no photo", res["error"])

    # 461
    def test_one_back_is_one_back(self):
        self.open("/a")
        self.open("/b")
        res, vlm = self.go("Go back to the previous page instead of the current one", {"action": "back"}, path="/c", step_count=1)
        self.assertEqual((res["status"], len(vlm.prompts), self.js("location.pathname")), ("done", 1, "/b"))


class Shown(unittest.TestCase):
    def test_the_bar_says_it_could_not_and_the_queue_is_dropped(self):
        from test_understand import Rig, Understood, wait_for
        r = Rig({"second": Understood("step", goal="Open the second one", count=1), "then photo": Understood("queue", goal="Next photo"),
                 "well": Understood("ignore")})
        self.addCleanup(r.close)
        r.result = {"ok": False, "status": "cannot", "error": "Can't do that here: the list is empty"}
        with mock.patch.object(r.ctrl, "write_screen") as shown:
            r.say("second")
            self.assertTrue(wait_for(lambda: len(r.runs) == 1))
            r.say("then photo")
            r.release.set()
            self.assertTrue(wait_for(lambda: any(e["event"] == "voice.queue_cleared" for e in r.events)))
        texts = [str(c.args[0]) for c in shown.call_args_list]
        self.assertTrue(any(t.startswith("\u2717") and "Can't do that here: the list is empty" in t for t in texts), texts)
        self.assertFalse(any(t.startswith("\u2713") for t in texts), texts)
        self.assertEqual(r.goals(), ["Open the second one"])
        self.assertEqual(next(e for e in r.events if e["event"] == "voice.clocks")["status"], "cannot")
        self.assertIn("not possible there", str(r.ctrl._turns.context_lines()))


if __name__ == "__main__":
    unittest.main()
