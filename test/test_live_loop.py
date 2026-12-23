"""Human checks are left to the person, tabs our own click opened are followed, scrolling in circles ends, done means answered."""
import isolate  # noqa: F401  first: keeps logs out of ~/.local/state
import json
import os
import sys
import unittest
import urllib.request
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "lib"))
import oma_use_cdp_live as L  # noqa: E402
import oma_use_voice as voice  # noqa: E402
import test_harness_steps as H  # noqa: E402
from test_harness_steps import DONE, click  # noqa: E402

BOX = "position:absolute;left:20px;width:260px;height:40px"
H.PAGES.update({
    "/wall": f"<title>Shop</title><h1>One more step</h1><label style='{BOX};top:80px'><input type=checkbox onclick='n++'>I'm human</label>"
             f"<button style='{BOX};top:140px' onclick='n++'>Continue shopping</button><script>var n=0</script>",
    "/passing": "<title>Just a moment...</title><p>wait</p><script>setTimeout(()=>{document.title='Shop';document.body.innerHTML='<h1>Welcome</h1>'},900)</script>",
    "/contact": f"<title>Contact</title><script>var n=0</script><input aria-label=Name style='{BOX};top:20px'><input aria-label=Mail style='{BOX};top:80px'>"
                f"<label style='{BOX};top:140px'><input type=checkbox onclick='n++'> I am not a robot</label>"
                f"<div class=cf-turnstile style='{BOX};top:200px' onclick='n++'></div><button style='{BOX};top:260px' onclick='n++'>Press and hold</button>"
                f"<a href='#c' style='{BOX};top:320px' onclick='n++'>CAPTCHA history</a><button class=g-recaptcha style='{BOX};top:380px' onclick='n++'>Next</button>"
                f"<p>{'Long text about us. ' * 100}</p>",
    "/deep": f"<title>Deep</title><script>var n=0</script><div style='height:1500px'>{'Long text about us. ' * 100}</div><button onclick='n++'>I am not a robot</button>"
             "<button onclick='n++'>More</button><div style='height:900px'></div>",
    "/results": f"<title>Results</title><a target=_blank href='/course' style='{BOX};top:20px'>Course</a>"
                f"<button style='{BOX};top:80px' onclick=\"setTimeout(()=>window.open('/course'),700)\">Late course</button><script>var n=0</script>",
    "/course": f"<title>Course</title><h1>Global Health course</h1><button style='{BOX};top:80px' onclick='document.title=\"Bio\"'>Bio</button>",
    "/filling": "<title>Filling</title><h1>Field</h1><p>Declination 4</p><script>setTimeout(()=>document.body.insertAdjacentHTML('beforeend','<p>Total 51 uT</p>'),1300)</script>",
})


def scroll(way, notches=3):
    return {"action": "scroll", "direction": way, "notches": notches, "why": "look for filters"}


class HumanCheck(H.Browser):
    def test_a_page_that_is_one_ends_the_run_untouched(self):
        with mock.patch.object(L, "WALL_WAIT_S", 0.3):
            res, vlm = self.go("open the car", click(100), DONE, path="/wall")
        self.assertEqual((res["ok"], res["status"], self.js("n"), len(vlm.prompts)), (False, "human_check", 0, 0), res)
        self.assertLessEqual(len(res["error"]), 72)  # all of it fits the note on the screen

    def test_one_that_lets_the_browser_through_is_waited_for(self):
        res, vlm = self.go("open the shop", DONE, path="/passing")
        self.assertEqual((res["status"], len(vlm.prompts)), ("done", 1))
        self.assertIn("Welcome", vlm.prompts[0])

    def test_a_box_on_an_ordinary_form_is_never_ticked_but_the_rest_works(self):
        for act in (click(160), click(220), {"action": "key", "combo": "Space"}):
            self.open("/contact")
            if act["action"] == "key":
                self.js("document.querySelector('input[type=checkbox]').focus()")
            res, _ = self.go("send it", act, DONE, path="")
            self.assertEqual((res["status"], self.js("n")), ("human_check", 0), act)
        for y in (280, 340, 400):
            res, _ = self.go("go on", click(y), DONE, path="/contact")
            self.assertEqual((res["status"], self.js("n")), ("done", 1), (y, res))


    def test_one_further_down_the_page_is_not_pressed_either(self):
        for name, want in (("I am not a robot", ("human_check", 0)), ("More", ("done", 1))):
            def press(prompt):
                return {"action": "scroll_click", "id": next(i["id"] for i in self.cdp.page_map()["offscreen"] if i["name"] == name), "why": "go on"}
            res, _ = self.go("go on", press, DONE, path="/deep")
            self.assertEqual((res["status"], self.js("n")), want, (name, res))


class NewTab(H.Browser):
    def setUp(self):
        self.addCleanup(self.close_others)

    def tabs(self):
        with urllib.request.urlopen(f"http://{self.ws.split('/')[2]}/json/list", timeout=3) as r:
            return [t for t in json.load(r) if t["type"] == "page"]

    def close_others(self):
        for t in self.tabs():
            if t["webSocketDebuggerUrl"] != self.ws:
                self.cdp.call("Target.closeTarget", {"targetId": t["id"]})
        self.cdp.call("Page.bringToFront", {})
        self.wait("document.visibilityState === 'visible'")

    def test_the_run_goes_on_in_the_tab_its_click_opened(self):
        res, vlm = self.go("open the course and its bio", click(40), click(100), DONE, path="/results")
        self.assertEqual(res["status"], "done", res)
        self.assertIn("/course", res["url"])
        self.assertIn("opened a new tab", vlm.prompts[1])
        self.assertIn("Page: Bio", vlm.prompts[2])

    def test_a_single_asked_for_click_is_done(self):
        res, _ = self.go("open the course", click(40), step_count=1, path="/results")
        self.assertEqual((res["status"], len(self.tabs())), ("done", 2), res)

    def test_a_tab_that_comes_late_is_looked_at_before_anything_is_pressed(self):
        res, vlm = self.go("open the course", click(100), DONE, path="/results")
        self.assertEqual(res["status"], "done", res)
        self.assertEqual(self.js("n"), 0)

    def test_back_leads_to_the_tab_it_came_from(self):
        res, vlm = self.go("look at the course, then the results", click(40), {"action": "back"}, DONE, path="/results")
        self.assertEqual(res["status"], "done", res)
        self.assertIn("/results", vlm.prompts[2].split("URL: ")[1].split("\n")[0])
        self.assertFalse(self.cdp.is_hidden())

    def test_a_tab_the_person_opened_is_left_alone(self):
        def person(prompt):
            urllib.request.urlopen(urllib.request.Request(f"http://{self.ws.split('/')[2]}/json/new?{self.base}/course", method="PUT"), timeout=3).close()
            self.wait("document.visibilityState === 'hidden'")
            return click(100)
        res, _ = self.go("press", {"action": "key", "combo": "Escape"}, person, path="/results")
        self.assertEqual(res["status"], "tab_hidden", res)


class Scrolling(H.Browser):
    def test_up_and_down_over_the_same_part_is_stopped(self):
        acts = [scroll("down"), scroll("up", 5)] * 8
        res, vlm = self.go("find a filter", *acts, path="/long", max_steps=16)
        self.assertEqual((res["ok"], res["status"], len(vlm.prompts)), (False, "stuck", 7), res)
        self.assertIn("SCROLLING IS OFF", vlm.prompts[-1])
        self.assertEqual(["LAST turn" in x for x in vlm.prompts[-2:]], [False, True])
        res, _ = self.go("find a filter", *acts[:6], {"action": "done", "summary": "There is no filter"}, path="/long", max_steps=16)
        self.assertEqual((res["status"], res["summary"]), ("done", "There is no filter"))

    def test_one_way_is_stopped_later_and_a_click_starts_afresh(self):
        res, vlm = self.go("find the tokenizer page", scroll("down"), path="/long", max_steps=16)
        self.assertEqual((res["status"], len(vlm.prompts)), ("stuck", L.SCROLLS_MAX + L.SCROLLS_REFUSED_END + 1))
        finds = [{**scroll("down"), "note": f"pencil {i}"} for i in range(12)]
        res, vlm = self.go("find the tokenizer page", *finds, DONE, path="/long", max_steps=16)
        self.assertEqual((res["status"], len(vlm.prompts)), ("done", 13))
        acts = [scroll("down")] * (L.SCROLLS_MAX + 1) + [{"action": "navigate", "url": self.base + "/bounce"}, DONE]
        res, vlm = self.go("find the tokenizer page", *acts, path="/long", max_steps=16)
        self.assertEqual(res["status"], "done")
        self.assertIn("SCROLLING IS OFF", vlm.prompts[-2])
        self.assertNotIn("SCROLLING IS OFF", vlm.prompts[-1])

    def test_scrolling_that_was_asked_for_goes_on(self):
        res, vlm = self.go("keep scrolling down", scroll("down"), path="/long", max_steps=12)
        self.assertEqual((res["status"], len(vlm.prompts)), ("max_steps", 12))
        back_and_forth = [scroll("down", 5), scroll("up", 3), scroll("down", 3)]
        res, _ = self.go("compare top and end", *back_and_forth, DONE, path="/long")
        self.assertEqual(res["status"], "done")
        self.assertTrue(all(s["result"]["changed"] for s in res["steps"]))

    def test_a_done_that_was_sent_back_may_look_again(self):
        left = [(True, "his other courses"), (True, "")]
        acts = [scroll("down", 5), scroll("up", 3), scroll("down", 3), DONE, scroll("up", 3), DONE]
        res, _ = self.go("bio and other courses", *acts, path="/long", says={"still_missing": lambda *a: left.pop(0)})
        self.assertEqual((res["status"], res["steps"][4]["result"]["changed"]), ("done", True), res)
        left = [(True, "his other courses"), (True, "")]
        acts = [scroll("down"), scroll("up", 5)] * 3 + [DONE, scroll("down"), scroll("down"), DONE]
        res, _ = self.go("bio and other courses", *acts, path="/long", max_steps=16, says={"still_missing": lambda *a: left.pop(0)})
        self.assertEqual((res["status"], len(res["steps"])), ("done", 9), res)


class Answered(H.Browser):
    def lacking(self, *answers):
        left = list(answers)
        return {"still_missing": lambda *a: left.pop(0) if len(left) > 1 else left[0]}

    def test_a_done_without_the_answer_is_sent_back(self):
        res, vlm = self.go("last closed issues", DONE, click(40), {"action": "done", "summary": "closed: 1, 2, 3"},
                           says=self.lacking((True, "these are open issues"), (True, "")))
        self.assertEqual((res["status"], res["summary"], self.js("location.pathname")), ("done", "closed: 1, 2, 3", "/issues"))
        self.assertIn("still missing or wrong: these are open issues", vlm.prompts[1])

    def test_insisting_or_running_out_of_steps_is_not_done(self):
        res, vlm = self.go("last closed issues", DONE, says=self.lacking((True, "closed issues")))
        self.assertEqual((res["ok"], res["status"], res["summary"], len(vlm.prompts)), (False, "incomplete", "ok", L.NOT_DONE_MAX + 1))
        self.assertIn("closed issues", res["error"])
        res, _ = self.go("last closed issues", DONE, {"action": "wait", "seconds": 0.5}, says=self.lacking((True, "closed issues")), max_steps=2)
        self.assertEqual((res["status"], res["summary"]), ("incomplete", "ok"))

    def test_a_page_still_filling_in_is_looked_at_again(self):
        res, vlm = self.go("total field", DONE, path="/filling", says=self.lacking((True, "")))
        self.assertEqual((res["status"], len(vlm.prompts)), ("done", 2), res)
        res, vlm = self.go("open it", DONE, path="/filling", says=self.lacking((False, "")))  # nothing to find out: no waiting
        self.assertEqual((res["status"], len(vlm.prompts)), ("done", 1))

    def test_an_answer_cut_off_by_the_token_limit_is_asked_for_again(self):
        cut = '{"action":"done","summary":"Bio: he has more than 40 years of experience in internatio'
        for second, want in (('{"action":"done","summary":"Bio: 40 years in health."}', "Bio: 40 years in health."), ("no", "Bio: he has more than 40")):
            replies, bodies = [(cut, "length"), (second, "stop")], []

            def chat(client, body):
                bodies.append(body)
                text, why = replies[len(bodies) - 1]
                return {"choices": [{"message": {"content": text}, "finish_reason": why}]}, 1.0
            with mock.patch.object(L.LiveCuaVlmClient, "_post_chat", chat):
                got = L.LiveCuaVlmClient("http://127.0.0.1:9", "m").next_action("Goal", b"x", 800, 600)
            self.assertTrue(got["summary"].startswith(want), got)
            self.assertGreaterEqual(bodies[1]["max_tokens"], 768)

    def test_no_answer_from_the_check_leaves_done_as_it_was(self):
        def broken(*a):
            raise RuntimeError("HTTP 500")
        self.assertEqual(self.go("total", DONE, says={"still_missing": broken})[0]["status"], "done")

    def test_what_the_check_reads(self):
        for said, want in (({"asked": "issues", "missing": "None."}, (True, "")), ({"asked": "none", "missing": "a click"}, (False, "")),
                           ({"asked": "issues", "missing": "closed ones"}, (True, "closed ones"))):
            with mock.patch.object(L.LiveCuaVlmClient, "_post_chat", lambda c, b, said=said: ({"choices": [{"message": {"content": json.dumps(said)}}]}, 1.0)):
                self.assertEqual(L.LiveCuaVlmClient("http://127.0.0.1:9", "m").still_missing("g", "r", "s", "p", "t", b"x"), want)

    def test_voice_shows_it_as_unfinished_with_what_was_found(self):
        shown = []
        voice.VoiceController(
            cfg=voice.VoiceConfig(annotate=True, pointer_aware=False), mode="live", asr_client=mock.Mock(),
            rpc_fn=lambda m, p=None: shown.append(p["text"]) if m == "annotate.show" else {"ok": True},
            live_run_fn=lambda **k: {"ok": False, "status": "incomplete", "error": "Not all of it. Missing: closed issues", "summary": "three open issues"},
            find_tab_fn=lambda *a, **k: {"title": "T", "url": "u", "screen_label": ""},
        ).handle_utterance("Which issues", async_run=False)
        self.assertIn("⚠ Not all of it. Missing: closed issues. It found: three open issues", shown)


if __name__ == "__main__":
    unittest.main()
