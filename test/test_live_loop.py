"""Human checks are left to the person, tabs our own click opened are followed, scrolling in circles ends, done means answered."""
import isolate  # noqa: F401  first: keeps logs out of ~/.local/state
import json
import os
import sys
import threading
import time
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
    "/tall": f"<title>Tall</title><style>.f{{position:fixed;left:20px;width:260px;height:40px}}</style><div style='height:23576px'>Long text about us.</div>"
             "<button class=f style='top:20px' onclick='n++;h.textContent=\"Shown \"+n'>Show</button><button class=f style='top:80px' onclick='n++'>Dead</button>"
             "<button class=f style='top:140px' onclick='n++;m.getContext(\"2d\").fillRect(0,0,700,300)'>Draw</button><input id=q class=f style='top:200px' aria-label=Search>"
             "<h1 id=h class=f style='top:240px'>Start</h1><canvas id=m width=700 height=300 class=f style='top:290px;width:700px;height:300px'></canvas><script>var n=0</script>",
    "/filling": "<title>Filling</title><h1>Field</h1><p>Declination 4</p><script>setTimeout(()=>document.body.insertAdjacentHTML('beforeend','<p>Total 51 uT</p>'),1300)</script>",
    # a clock, a timer and a countdown in boxes that never stand still; go(what) makes something happen 700 ms later
    "/live-feed": "<title>Feed</title><style>body{margin:0}</style><p id=c>12:00:10 PM</p><p id=e>Up 10.5s, seen 10 seconds ago</p><div>Seconds</div><div id=b>10</div><p id=s>Status: pending</p>"
             "<button id=slot disabled>Book slot</button><input id=f aria-label=Quantity value=1>"
             "<script>var i=10;setInterval(()=>{i++;c.textContent=`12:00:${i%60} PM`;e.textContent=`Up ${i}.5s, seen ${i} seconds ago`;b.textContent=i%60},60);"
             "var go=(what)=>setTimeout(what,700)</script>",
    # a panel with a PIN box in it, empty until something is typed; go(what) as above
    "/keypad": "<title>Control panel</title><p id=s>Status: pending</p><button id=slot disabled>Book slot</button><input id=pin type=password aria-label=PIN>"
               "<script>var go=(what)=>setTimeout(what,700)</script>",
    "/off": f"<title>Off</title><script>var n=0</script><button id=save disabled style='{BOX};top:20px' onclick='n++'>Save</button>"
            f"<button id=aria aria-disabled=true style='{BOX};top:80px' onclick='n++'>Archive</button>"
            f"<label style='{BOX};top:140px'><input type=checkbox id=box checked disabled> Alerts</label>"
            f"<div style='{BOX};top:200px'><button disabled style='width:260px;height:40px;pointer-events:none' onclick='n++'>Copy</button></div>"
            f"<fieldset disabled style='{BOX};top:260px;margin:0;padding:0;border:0'><button style='width:260px;height:40px' onclick='n++'>Next</button></fieldset>"
            f"<button style='{BOX};top:320px' onclick='n++'>Works</button>"
            f"<button disabled style='{BOX};top:380px' onclick='n++'>Add</button><button style='{BOX};top:440px' onclick='n++'>Add</button>"
            f"<select id=size disabled aria-label=Size style='{BOX};top:500px'><option>Small</select>"
            f"<div style='position:absolute;left:400px;top:20px'><input type=checkbox disabled aria-label=Ghost style='width:20px;height:20px;pointer-events:none'></div>"
            "<div style='height:3000px'></div><button disabled onclick='n++'>Far save</button>",
    "/panels": "<title>Panels</title><style>body{margin:0;height:3000px} .p{position:absolute;top:60px;width:300px;height:180px;overflow:auto} .p div{height:1500px}</style>"
               "<button id=t1 style='position:absolute;top:0;left:20px;width:90px;height:40px' onclick='n++;s.textContent=\"One\"'>Tab one</button>"
               "<button id=t2 style='position:absolute;top:0;left:120px;width:90px;height:40px' onclick='n++;s.textContent=\"Two\"'>Tab two</button><p id=s style='position:absolute;top:380px'>One</p>"
               "<div class=p id=chat style='left:0' aria-label='Chat messages'><div>hello</div></div><div class=p id=people style='left:400px' aria-label='People here'><div>Ann</div></div>"
               "<h2 style='position:absolute;top:2000px'>Reviews</h2><script>var n=0</script>",
    "/countdown-pad": "<title>Pad</title><style>body{margin:0}</style><div id=cd>12</div><p id=s>Arming</p>"
                      "<div><button>1</button><button>2</button><button>3</button><button>4</button><button>5</button><button>6</button><button>7</button><button>8</button><button>9</button><button>0</button></div>"
                      "<script>var t=12;setInterval(()=>{if(t>1){t--;cd.textContent=String(t)}},180);var go=(what)=>setTimeout(what,600)</script>",
    "/selectable-rows": "<title>List</title><style>body{margin:0} tr{height:40px} tr.selected{background:#def} button.active{font-weight:bold}</style>"
                        "<span id=clk class=active style='display:inline-block'>00:10.00</span>"
                        "<button id=tab1 class=active aria-selected=true style='position:absolute;top:40px;left:20px;width:100px;height:36px'>Active Tab</button>"
                        "<table style='position:absolute;top:100px;left:20px;width:300px'>"
                        "<tr id=r1 class=selected onclick='pick(this)'><td>Row alpha</td></tr>"
                        "<tr id=r2 onclick='pick(this)'><td>Row beta</td></tr></table>"
                        "<button id=dead style='position:absolute;top:220px;left:20px;width:100px;height:36px'>Dead</button>"
                        "<label style='position:absolute;top:270px;left:20px;width:140px;height:30px'><input id=cb type=checkbox> Bypass</label>"
                        "<script>var c=10;setInterval(()=>{c++;clk.textContent='00:'+String(c%60).padStart(2,'0')+'.00'},60);"
                        "function pick(el){document.querySelectorAll('tr').forEach(r=>r.classList.remove('selected'));el.classList.add('selected');}</script>",
    "/readonly-modal": "<title>Modals</title><style>body{margin:0} [role=dialog]{position:fixed;inset:40px;background:#fff;border:1px solid #333;padding:20px;z-index:10}</style>"
                       "<button id=openro style='position:absolute;top:20px;left:20px;width:140px;height:36px' onclick=\"ro.hidden=false\">Open info</button>"
                       "<button id=opened style='position:absolute;top:20px;left:180px;width:140px;height:36px' onclick=\"ed.hidden=false\">Open edit</button>"
                       "<div id=ro role=dialog aria-modal=true hidden><h2>Details</h2><p>Status: Open</p><button onclick='ro.hidden=true'>Close</button><button>History</button></div>"
                       "<div id=ed role=dialog aria-modal=true hidden><h2>Settings</h2><label><input type=checkbox> Bypass</label><button onclick='ed.hidden=true'>Save</button><button onclick='ed.hidden=true'>Close</button></div>",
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

    def last_turn(self, *then, path="/tall", max_steps=20, **kw):
        """Scroll on until only one more action is allowed, then do these. (result, model, prompts from that turn on)"""
        first = L.SCROLLS_MAX + L.SCROLLS_REFUSED_END
        res, vlm = self.go("find the tokenizer page", *[scroll("down")] * first, *then, path=path, max_steps=max_steps, **kw)
        self.assertTrue(all("LAST turn" not in p for p in vlm.prompts[:first]))
        self.assertIn("LAST turn", vlm.prompts[first])
        return res, vlm, vlm.prompts[first:]

    def test_on_the_last_turn_more_scrolling_or_waiting_ends_it(self):
        for act in (scroll("down"), scroll("up"), {"action": "wait", "seconds": 0.5}):
            res, _, asked = self.last_turn(act)
            self.assertEqual((res["ok"], res["status"], res["error"], len(asked)), (False, "stuck", L.STUCK, 1), act)
        self.assertIn("Click the best match", asked[0])
        self.assertIn("Do not scroll or wait", asked[0])

    def test_on_the_last_turn_an_action_that_works_goes_on(self):
        for act in (click(40), {"action": "navigate", "url": self.base + "/course"}, {"action": "back"}, {"action": "click_type", "x": 100, "y": 220, "text": "bpe"}):
            self.open("/course")
            res, _, asked = self.last_turn(act, DONE)
            self.assertEqual((res["status"], len(asked), res["steps"][-1]["result"]["changed"]), ("done", 2, True), (act, res))
            self.assertNotIn("SCROLLING IS OFF", asked[1])
            self.assertNotIn("LAST turn", asked[1])
        self.assertEqual(self.js("q.value"), "bpe")
        res, _, asked = self.last_turn(click(40), scroll("up"), scroll("down"), DONE)  # scrolling is on again
        self.assertEqual((res["status"], self.js("n")), ("done", 1))
        self.assertTrue(all(s["result"]["changed"] for s in res["steps"][-3:]), res)

    def test_on_the_last_turn_an_action_without_effect_ends_it(self):
        for act in (click(100), {"action": "scroll_click", "id": 999}, {"action": "click", "x": None, "y": None}, {"action": "key", "combo": "Foo"}, {"action": "dance"}):
            res, _, asked = self.last_turn(act, click(40), DONE)
            self.assertEqual((res["ok"], res["status"], res["error"], len(asked)), (False, "stuck", L.STUCK, 1), (act, res))
            self.assertEqual(self.js("n"), int(act.get("y") == 100), act)  # carried out once, and nothing after it

    def test_on_the_last_turn_an_effect_only_the_picture_shows_counts(self):
        res, _, asked = self.last_turn(click(160), DONE)
        self.assertEqual((res["status"], len(asked)), ("done", 2), res)
        self.assertNotIn("LAST turn", asked[1])

    def test_on_the_last_turn_one_look_may_be_used(self):
        for see in ({"action": "read_text"}, {"action": "zoom", "x": 100, "y": 40}):
            res, _, asked = self.last_turn(see, click(40), DONE)
            self.assertEqual((res["status"], len(asked), self.js("n")), ("done", 3, 1), (see, res))
            self.assertIn("Do not scroll, wait, read_text or zoom", asked[1])
            res, _, asked = self.last_turn(see)
            self.assertEqual((res["status"], len(asked)), ("stuck", 2), (see, res))

    def test_giving_up_scrolling_twice_ends_too(self):
        round_ = [scroll("down")] * (L.SCROLLS_MAX + L.SCROLLS_REFUSED_END) + [click(40)]
        res, vlm = self.go("find the tokenizer page", *round_, *round_[:-1], click(100), DONE, path="/tall", max_steps=40)
        self.assertEqual((res["status"], len(vlm.prompts), self.js("n")), ("stuck", 2 * len(round_), 2), res)

    def test_the_last_step_of_all_only_asks_for_what_was_found(self):
        res, _, asked = self.last_turn(click(40), max_steps=L.SCROLLS_MAX + L.SCROLLS_REFUSED_END + 1)
        self.assertEqual((res["status"], len(asked)), ("max_steps", 1))
        self.assertNotIn("Click the best match", asked[0])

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
        res, vlm = self.go("open it", DONE, path="/filling", says=self.lacking((False, "")))  # nothing to find out: no waiting, but nothing was done either
        self.assertEqual((res["status"], len(vlm.prompts)), ("done", 2))

    def test_done_before_anything_changed_is_asked_about_once(self):
        """"It already is so" to a request for a change: one more look with their own words, then it is believed."""
        nothing = self.lacking((False, ""))
        res, vlm = self.go("Change it to A, or change it to B", DONE, click(40), DONE, says=nothing, spoken="change it to A I mean to B")
        self.assertEqual((res["status"], self.js("location.pathname"), len(vlm.prompts)), ("done", "/issues", 3))
        self.assertNotIn("NOT DONE YET", vlm.prompts[0])
        self.assertIn('NOT DONE YET: you said done, but you have not changed anything', vlm.prompts[1])
        self.assertIn('"change it to A I mean to B"', vlm.prompts[1])
        self.assertNotIn("NOT DONE YET", vlm.prompts[2])
        res, vlm = self.go("make sure it is on", DONE, says=nothing)
        self.assertEqual((res["status"], len(vlm.prompts)), ("done", 2))  # it insists: fine
        self.assertEqual((self.go("make sure it is on", DONE, says=nothing, max_steps=1)[0]["status"]), "done")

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


class Changes(unittest.TestCase):
    """What counts as news during a wait."""

    def test_clocks_and_timers_are_no_news(self):
        for a, b in (("12:59:59", "13:00:00"), ("Now 9:59:59 AM", "Now 10:00:00 AM"), ("4:59 left", "4:58 left"), ("Took 9s", "Took 10s"), ("Took 1.5s", "Took 12.25s"),
                     ("Up 1h 2m 59s", "Up 1h 3m 0s"), ("just now", "3 seconds ago"), ("a minute ago", "2 minutes ago"), ("1805/54", "1805/55"), ("18", "17"), ("29", "27"),
                     ("17 Arming [ready]", "16 Arming [ready]"), ("9 Closing soon", "5 Closing soon"), ("12 Auto-refresh timer", "11 Auto-refresh timer")):
            self.assertEqual(L._news(["Title", a], ["Title", b]), "", (a, b))
        self.assertEqual(L._news(["Hours", "4", "Seconds", "59"], ["Hours", "3", "Seconds", "0"]), "")
        self.assertEqual(L._news(["\0picture1"], ["\0picture2"]), "")
        # A countdown ticking beside a numeric keypad (1..9) must not scramble against duplicate digits
        pad = ["1", "2", "3", "4", "5", "6", "7", "8", "9", "0"]
        for before_n, after_n in (("9", "8"), ("8", "7"), ("2", "1")):
            self.assertEqual(L._news(["Arming", before_n, *pad], ["Arming", after_n, *pad]), "", (before_n, after_n))
        self.assertEqual(L._news(["Arming", "1", *pad], ["Arming", "0", *pad]), '"1" became "0"')

    def test_everything_else_is(self):
        for a, b in (("Price $63,120", "Price $63,121"), ("3 messages", "4 messages"), ("Status: pending 10:01", "Status: ready 10:02"), ("Load 45%", "Load 46%"), ("0:01", "0:00"),
                     ("Ping 12ms", "Ping 13ms"), ("070/08", "010/21"), ("1", "0"), ("3", "4"),
                     ("1 Arming [ready]", "0 Arming [ready]"), ("16 Arming [ready]", "17 Arming [ready]"), ("17 Arming [ready]", "16 Arming [armed]"),
                     ("17 Arming [ready]", "9 Arming [ready]"), ("3 messages", "2 messages"), ("5 left in stock", "4 left in stock"), ("3 ready", "2 ready"), ("7 Pending", "6 Pending")):
            self.assertEqual(L._news(["Title", a], ["Title", b]), f'"{a}" became "{b}"')
        self.assertEqual(L._news(["a"], ["a", "10:32 Ann: hi"]), 'now shows "10:32 Ann: hi"')
        self.assertEqual(L._news(["a", "b"], ["a"]), 'gone: "b"')
        self.assertEqual(L._news(["a", "b", "c"], ["a", "c", "Alert"]), 'now shows "Alert"')  # not what "b" became
        self.assertEqual(L._news(["a", "b"], ["b", "a"]), "its lines are in another order")
        self.assertEqual(L._news(["a"], ["a", "a"]), 'now shows "a"')

    def test_the_time_a_run_took_is_told_when_known(self):
        self.assertIn("\nTurn 2 of 5 | Today: ", L._live_prompt("g", 2, 5, {}, [], [], []))
        self.assertIn("\nTurn 12 of 250 | Elapsed: 36.4s | Today: ", L._live_prompt("g", 12, 250, {}, [], [], [], "a hint", elapsed_s=36.44))
        self.assertIn(" | Elapsed: 0.0s | ", L._live_prompt("g", 1, 5, {}, [], [], [], elapsed_s=0.0))
        # Compact non-secret pages keep full Text: (up to 1400 chars) on turn 2+, while long or password pages stay turn-1 only
        short_page = {"excerpt": ("Status: Ready Panel B " * 55) + "BOTTOM_FEED_EVENT", "domLen": 1350}
        long_page = {"excerpt": "Long article " * 40, "domLen": 3500}
        pw_page = {"excerpt": "PIN pad", "domLen": 200, "pwThere": True}
        short_prompt = L._live_prompt("g", 3, 10, short_page, [], [], [])
        self.assertIn("\nText: Status: Ready Panel B", short_prompt)
        self.assertIn("BOTTOM_FEED_EVENT", short_prompt)
        self.assertNotIn("\nText: ", L._live_prompt("g", 3, 10, long_page, [], [], []))
        self.assertNotIn("\nText: ", L._live_prompt("g", 3, 10, pw_page, [], [], []))
        # Simultaneous UI + live-feed updates keep up to 4-5 lines without clipping the tail event
        pairs = [("Row A", "Row B"), ("Tab 1", "Tab 2"), ("Meta old", "Meta new"), ("", "Live alert: delivery arrived at front gate")]
        desc = L._describe_change(pairs)
        self.assertIn("Live alert: delivery arrived at front gate", desc)
        news = L._news(["a", "b", "c", "d"], ["a2", "b2", "c2", "Live alert: delivery arrived at front gate"])
        self.assertIn("Live alert: delivery arrived at front gate", news)

    def test_secrets_are_not_told(self):
        for lines in (["Your password is hunter2"], ["x" * 50 + " sk-abcdefghijklmnop1234"], ["API key", "Zk81"]):
            said = L._news(["a"], ["a", *lines])
            self.assertIn("now shows", said)
            for secret in ("hunter2", "sk-a", "Zk81"):
                self.assertNotIn(secret, said)

    def test_panels_are_found_by_name(self):
        panes = [{"name": n, "x": i, "y": i} for i, n in enumerate(("panel", "Team chat messages", "Chat messages", "Log"))]
        for name, want in (("chat MESSAGES", 2), ("Chat messages(500,300) 0/900", 2), ("team chat", 1), ("Log output", 3), ("side panel", None), ("Reviews", None), ("", None), ("ch", None)):
            self.assertEqual((L._find_pane(panes, name) or {}).get("x"), want, name)

    def test_loop_hints(self):
        def moves(*what):
            return [{"sig": w[0], "label": w[0], "stuck": "!" in w, "moved": ">" in w, "look": "?" in w, "noted": "n" in w[1:]} for w in what]
        for what, want in ((("A!", "A!"), "Repeated NO_CHANGE on 'A'"), (("B", "A!", "A!"), "Repeated"), (("A!",), ""), (("A!", "A"), ""), (("A!", "B!"), ""), (("A!", "A!", "B"), ""),
                           (("A", "B", "A", "B"), "the same sequence ('A' -> 'B') without"), (("A", "B", "A"), ""), (("A", "A", "A", "A"), ""), (("A", "B", "C", "B"), ""),
                           (("A>", "B", "A>", "B"), ""), (("A", "B!", "A", "B!"), "same sequence"), (("A>", "B?", "A>", "B?"), ""), (("A", "Bn", "A", "B"), ""),
                           # looking in between hides no round
                           (("A", "B", "R?", "A", "B"), "('A' -> 'B')"), (("A", "R?", "B", "Z?", "A", "R?", "B", "R?"), "('A' -> 'B')"), (("A", "B", "R?n", "A", "B"), ""),
                           (("A", "R?", "A", "R?", "A", "R?"), ""),
            # three in turns
            (("A", "B", "C", "A", "B", "C"), "('A' -> 'B' -> 'C')"), (("X", "A", "B", "R?", "C", "A", "R?", "B", "C"), "('A' -> 'B' -> 'C')"),
            (("A", "B", "C", "A", "B"), ""), (("A", "B", "C", "A", "B", "D"), ""), (("A", "A", "B", "A", "A", "B"), "('A' -> 'A' -> 'B')"),
            (("A",) * 6, ""), (("A>", "B", "C", "A>", "B", "C"), ""), (("A", "B", "Cn", "A", "B", "C"), ""), (("A", "B", "C", "A", "B", "C", "D"), ""),
            # macro-loops (4..15 steps, exact and quasi-periodic cycling)
            (("A", "B", "C", "D", "A", "B", "C", "D"), "4 steps:"),
            (("A", "Bn", "C", "D", "A", "B", "C", "D"), "4 steps:"),  # note in round 1 does not excuse repeating all 4 steps in round 2 with no new note
            (("A", "B", "C", "D", "E", "F", "G", "H", "A", "B", "C", "D", "E", "F", "G", "H"), "8 steps:"),
            (("A", "B", "C", "D", "E", "A", "B", "C", "B", "A", "C", "D", "A", "B"), "cycling among the same controls"),
            (("A", "B", "C", "D", "E", "A", "B", "X!", "A", "B", "Y!", "A"), "cycling among the same controls"),
            # legitimate non-looping workflows: new items, single repeated Next, or recent notes
            (("A", "B", "C", "D", "E", "F", "G", "H", "I", "J", "K", "L", "M", "N"), ""),
            (("A",) * 16, ""),
            (("A", "B", "C", "D", "E", "A", "B", "Cn", "B", "A", "C", "D", "A", "B"), ""),
        ):
            got = L._loop_hint(moves(*what))
            self.assertTrue(want in got if want else not got, (what, got))
        # one button over and over: fine while it does something new each time, or when only the picture tells
        def pressed(*told, **k):
            return [{"sig": "R", "label": "Reload", "stuck": not t, "moved": False, "look": False, "noted": False, "told": t, **k} for t in told]
        self.assertIn("pressed 'Reload' again and again", L._loop_hint(pressed("gone: error", "gone: error", "gone: error")))
        self.assertIn("again and again", L._loop_hint(pressed("gone: error", "", "gone: error")))
        for fine in (pressed("gone: error", "gone: error"), pressed('"1" became "2"', '"2" became "3"', '"3" became "4"'), pressed(*["the picture changed"] * 3),
                     pressed(*["gone: error"] * 3, noted=True), pressed(*["now checked"] * 3, edit=True)):
            self.assertEqual(L._loop_hint(fine), "")
        # edits suppress fuzzy macro-loop detection
        edited = [{"sig": w, "label": w, "stuck": False, "moved": False, "look": False, "noted": False, "edit": i == 7}
                  for i, w in enumerate(("A", "B", "C", "D", "E", "A", "B", "C", "B", "A", "C", "D", "A", "B"))]
        self.assertEqual(L._loop_hint(edited), "")


class Waiting(H.Browser):
    def waited(self, happens="", seconds=3, path="/live-feed"):
        """One wait on the page. (what the model is told about it, result)"""
        def wait(prompt):
            if happens:
                self.js(f"go(()=>{{{happens}}})")
            return {"action": "wait", "seconds": seconds}
        res, vlm = self.go("tell me when it is ready", wait, DONE, path=path)
        self.assertEqual(res["status"], "done", res)
        return vlm.prompts[1].split("PrevResult: ")[1].split("\n")[0], res

    def test_it_ends_as_soon_as_something_happens(self):
        for happens, want in (("s.textContent='Status: ready'", '"Status: pending" became "Status: ready"'), ("slot.disabled=false", '"Book slot [off]" became "Book slot [ready]"'),
                              ("f.value=7", '"Quantity" field now "7"'), ("history.pushState({},'','/ready')", "now on "),
                              ("document.body.insertAdjacentHTML('beforeend','<p>Password: hunter2</p>')", 'now shows "<secret>"')):
            said, res = self.waited(happens, seconds=10)
            self.assertRegex(said, r"^waited [01]\.\ds \u2014 page changed: ", happens)
            self.assertIn(want, said)
            self.assertTrue(res["steps"][0]["result"]["changed"])

    def test_clocks_do_not_end_it(self):
        said, res = self.waited(seconds=2)
        self.assertRegex(said, r"^waited 2\.\ds \(no change yet\)$")
        self.assertFalse(res["steps"][0]["result"]["changed"])

    def test_what_came_while_the_model_was_thinking_ends_it_at_once(self):
        def late(prompt):
            self.js("s.textContent = 'Status: ready'")
            return {"action": "wait", "seconds": 5}
        res, vlm = self.go("tell me when it is ready", late, DONE, path="/live-feed")
        self.assertRegex(vlm.prompts[1], r'waited 0\.\ds \u2014 page changed: "Status: pending" became "Status: ready"')

    def test_an_empty_pin_box_does_not_make_it_blind(self):
        for happens, want in (("s.textContent='Status: ready'", '"Status: pending" became "Status: ready"'), ("slot.disabled=false", '"Book slot [off]" became "Book slot [ready]"'),
                              ("s.textContent='Password: hunter2'", 'became "<secret>"')):
            said, res = self.waited(happens, seconds=10, path="/keypad")
            self.assertRegex(said, r"^waited [01]\.\ds \u2014 page changed: ", happens)
            self.assertIn(want, said)
            self.assertNotIn("hunter2", said)

    def test_beside_an_empty_pin_box_what_came_while_thinking_is_told_too(self):
        def late(prompt):
            self.js("s.textContent = 'Status: ready'")
            return {"action": "wait", "seconds": 5}
        res, vlm = self.go("tell me when it is ready", late, DONE, path="/keypad")
        self.assertRegex(vlm.prompts[1], r'waited 0\.\ds \u2014 page changed: "Status: pending" became "Status: ready"')

    def test_a_filled_pin_box_or_a_login_page_is_not_compared(self):
        def wait(prompt):
            self.js("go(()=>{s.textContent='You typed 4821'})")
            return {"action": "wait", "seconds": 1.5}
        for path, value in (("/keypad", "4821"), ("/keypad#login", "")):
            self.open("/")
            self.open(path)
            self.js(f"pin.value = {value!r}")
            self.assertIsNone(self.cdp.watch_state()["text"], path)
            res, vlm = self.go("tell me when it is ready", wait, DONE, path="")
            self.assertRegex(vlm.prompts[1].split("PrevResult: ")[1].split("\n")[0], r"^waited 1\.\ds$", path)
            self.assertNotIn("4821", json.dumps(res) + vlm.prompts[1].split("PrevResult: ")[1].split("\n")[0])
            self.assertFalse(res["steps"][0]["result"]["changed"])

    def test_a_pin_typed_during_a_wait_is_never_told(self):
        said, res = self.waited("pin.value='4821';s.textContent='You typed 4821'", seconds=10, path="/keypad")
        self.assertIn("a password or payment field came up or was filled in", said)
        self.assertNotIn("4821", said + json.dumps(res))

    def test_countdown_beside_keypad_sleeps_smoothly_and_wakes_on_real_change(self):
        # 12 -> 11 -> ... -> 2 across ~1.8s (>5 ticks total) beside keypad digits 1..9 must not wake early
        said, res = self.waited(seconds=1.6, path="/countdown-pad")
        self.assertRegex(said, r"^waited 1\.\ds \(no change yet\)$", said)
        self.assertFalse(res["steps"][0]["result"]["changed"])
        # Real status change wakes immediately even while countdown ticks
        said2, res2 = self.waited("s.textContent='Disarmed'", seconds=5, path="/countdown-pad")
        self.assertIn('"Arming" became "Disarmed"', said2)
        self.assertTrue(res2["steps"][0]["result"]["changed"])

    def test_unsolicited_live_update_between_turns_is_surfaced_without_clock_spam(self):
        # While the model reads or acts, clocks/countdowns stay quiet, but a real unsolicited alert is surfaced
        def read_quiet(_):
            time.sleep(0.3)  # let countdown tick without real news
            return {"action": "read_text"}
        def read_with_alert(_):
            self.js("s.textContent='Door opened'")
            return {"action": "read_text"}
        def read_with_secret(_):
            self.js("s.textContent='API key sk-abcdefghijklmnopqrstuvwxyz123456'")
            return {"action": "read_text"}
        res, vlm = self.go("watch alerts", read_quiet, read_with_alert, read_with_secret, DONE, path="/countdown-pad")
        self.assertEqual(res["status"], "done", res)
        self.assertNotIn("Live update on page:", vlm.prompts[1])
        self.assertIn('Live update on page: "Arming" became "Door opened"', vlm.prompts[2])
        self.assertIn("Live update on page:", vlm.prompts[3])
        self.assertNotIn("sk-abcdef", vlm.prompts[3])
        self.assertIn("<secret>", vlm.prompts[3])

    def test_a_page_that_can_not_be_compared_is_waited_out(self):
        with mock.patch.object(L.CdpPageClient, "watch_state", side_effect=RuntimeError("no")), mock.patch.object(L.CdpPageClient, "page_text", return_value=None):
            said, _ = self.waited("s.textContent='Status: ready'", seconds=1)
        self.assertRegex(said, r"^waited 1\.\ds$")

    def test_a_stop_ends_it(self):
        stop = threading.Event()
        threading.Timer(1.0, stop.set).start()
        self.open("/live-feed")
        t0 = time.monotonic()
        res, _ = self.go("watch", {"action": "wait", "seconds": 15}, path="", cancel_event=stop)
        self.assertEqual(res["status"], "preempted")
        self.assertLess(time.monotonic() - t0, 4)

    def test_watching_for_long_is_not_being_stuck(self):
        res, vlm = self.go("wait for it", *[{"action": "wait", "seconds": 0.5}] * 13, DONE, path="/live-feed", max_steps=16)
        self.assertEqual((res["status"], len(vlm.prompts)), ("done", 14))
        for hint in ("SCROLLING IS OFF", "Repeated NO_CHANGE", "same sequence"):
            self.assertNotIn(hint, "".join(vlm.prompts))

    def test_news_allows_scrolling_again(self):
        def news(prompt):
            self.js("document.body.insertAdjacentHTML('beforeend', '<p>More</p>')")
            return {"action": "wait", "seconds": 2}
        n = L.SCROLLS_MAX + 1
        res, vlm = self.go("find it", *[scroll("down")] * n, news, scroll("down"), DONE, path="/long", max_steps=20)
        self.assertEqual(["SCROLLING IS OFF" in p for p in vlm.prompts[n:]], [True, False, False])
        self.assertTrue(res["steps"][n + 1]["result"]["changed"])


class SwitchedOff(H.Browser):
    """Controls that are disabled are listed as that, and a click on one is not sent."""

    def test_they_are_listed_as_disabled(self):
        self.open("/off")
        page = self.cdp.page_map()
        dis = {(i["name"], bool(i.get("dis"))) for i in page["visible"]}
        self.assertEqual(dis, {("Save", True), ("Archive", True), ("Alerts", True), ("Copy", True), ("Next", True), ("Works", False), ("Add", True), ("Add", False), ("Size", True), ("Ghost", True)})
        self.assertEqual(page["twins"], ["Add"])  # the one that works is not hidden by the one that does not
        ui = L._live_prompt("g", 1, 5, page, [], [], [])
        for want in ("| [disabled]Save(", "[disabled]Archive(", "[chk:on,disabled]Alerts(", "[disabled]Copy(", "[disabled]Next(", "| Works(", "[in,disabled]Size(", "[chk:off,disabled]Ghost(", "][disabled]Far save"):
            self.assertIn(want, ui)

    def test_how_each_kind_is_written(self):
        for it, want in (({"role": "btn"}, "Save("), ({"role": "btn", "dis": True}, "[disabled]Save("), ({"role": "chk_on", "dis": True}, "[chk:on,disabled]Save("),
                         ({"role": "input", "list": True, "id": 7, "dis": True}, "[7][list,disabled]Save("), ({"role": "input", "temporal": "time", "dis": True}, "[time:HH:MM,disabled]Save(")):
            page = {"vw": 1000, "vh": 1000, "visible": [{"name": "Save", "x": 739, "y": 882, **it}]}
            self.assertIn(f"UI: {want}739,882)", L._live_prompt("g", 1, 5, page, [], [], []))

    def test_a_click_on_one_says_so_at_once(self):
        for y, name in ((40, "Save"), (100, "Archive"), (160, "Alerts"), (220, "Copy"), (280, "Next")):
            with mock.patch.object(L.CdpPageClient, "dispatch_click") as sent:
                res, vlm = self.go("save it", click(y), DONE, path="/off")
            self.assertIn(f"PrevResult: NO_CHANGE ({name!r} is disabled \u2014 changes may already be saved or a prerequisite is not met)", vlm.prompts[1])
            self.assertEqual((res["status"], res["steps"][0]["result"]["changed"], sent.call_count), ("done", False, 0), name)

    def test_one_below_the_picture_too(self):
        def far(prompt):
            return {"action": "scroll_click", "id": next(i["id"] for i in self.cdp.page_map()["offscreen"] if i["name"] == "Far save")}
        res, vlm = self.go("save it", far, DONE, path="/off")
        self.assertIn("NO_CHANGE ('Far save' is disabled", vlm.prompts[1])

    def test_what_it_is_now_counts_not_what_was_listed(self):
        def on(prompt):
            self.js("save.disabled = false")
            return click(40)
        self.go("save it", on, DONE, path="/off")
        self.assertEqual(self.js("n"), 1)

        def off(prompt):
            self.js("save.disabled = true")
            return click(40)
        self.open("/off")
        self.js("save.disabled = false")
        res, vlm = self.go("save it", off, DONE, path="")
        self.assertIn("NO_CHANGE ('Save' is disabled", vlm.prompts[1])

    def test_a_click_on_one_that_works_goes_through(self):
        self.go("press", click(340), click(460), DONE, path="/off")
        self.assertEqual(self.js("n"), 2)


class Loops(H.Browser):
    ONE, TWO = ({"action": "click", "x": x, "y": 20, "why": "tab"} for x in (60, 160))

    def test_a_control_without_effect_is_not_to_be_repeated(self):
        res, vlm = self.go("watch the tab", self.ONE, {"action": "wait", "seconds": 0.5}, self.ONE, self.TWO, DONE, path="/panels")
        self.assertEqual((res["status"], self.js("n")), ("done", 3), res)
        self.assertEqual(["Repeated NO_CHANGE on 'Tab one'" in p for p in vlm.prompts], [False, False, False, True, False])

    def test_two_controls_in_turns(self):
        res, vlm = self.go("find it", self.TWO, self.ONE, self.TWO, self.ONE, DONE, path="/panels")
        self.assertEqual((res["status"], self.js("n")), ("done", 4), res)
        self.assertEqual(["the same sequence ('Tab two' -> 'Tab one')" in p for p in vlm.prompts], [False] * 4 + [True])

    def test_reading_and_waiting_in_between_hide_no_round(self):
        read, wait = {"action": "read_text"}, {"action": "wait", "seconds": 0.5}
        res, vlm = self.go("find it", self.TWO, self.ONE, read, wait, self.TWO, self.ONE, DONE, path="/panels")
        self.assertEqual((res["status"], self.js("n")), ("done", 4), res)
        self.assertEqual(["the same sequence ('Tab two' -> 'Tab one')" in p for p in vlm.prompts], [False] * 6 + [True])

    def test_three_controls_in_turns_are_told_and_carried_out(self):
        top = {"action": "key", "combo": "Escape"}
        acts = [self.TWO, self.ONE, top]
        res, vlm = self.go("find it", *acts, *acts, *acts, DONE, path="/panels", max_steps=12)
        self.assertEqual((res["status"], self.js("n")), ("done", 6), res)  # advice only: the run goes on
        self.assertEqual(["the same sequence ('Tab two' -> 'Tab one' -> 'key Escape')" in p for p in vlm.prompts[:7]], [False] * 6 + [True])

    def test_an_effect_only_the_picture_shows_is_one(self):
        self.go("draw", click(160), DONE, path="/tall")
        res, vlm = self.go("draw", click(160), lambda p: self.js("m.getContext('2d').clearRect(0,0,700,300)") or click(160), DONE, path="/tall")
        self.assertNotIn("Repeated NO_CHANGE", vlm.prompts[-1])

    def test_selection_change_and_already_active_feedback(self):
        later = lambda act: (lambda _: time.sleep(0.15) or act)
        click_tab = later({"action": "click", "x": 60, "y": 58, "why": "active tab"})
        click_row2 = later({"action": "click", "x": 80, "y": 160, "why": "select row 2"})
        click_dead = later({"action": "click", "x": 60, "y": 238, "why": "dead"})
        click_cb = later({"action": "click", "x": 40, "y": 282, "why": "toggle checkbox"})
        res, vlm = self.go("select row", click_tab, click_row2, click_dead, click_cb, click_cb, DONE, path="/selectable-rows")
        self.assertEqual(res["status"], "done", res)
        self.assertIn("[active]Active Tab(", vlm.prompts[0])
        self.assertIn("Selected: Row alpha", vlm.prompts[0])
        self.assertIn("-> NO_CHANGE (already active/selected)", vlm.prompts[1])
        self.assertIn("changed: a selection changed", vlm.prompts[2])
        self.assertIn("Selected: Row beta", vlm.prompts[2])
        self.assertNotIn("NO_CHANGE", vlm.prompts[2].split("PrevResult: ")[1].split("\n")[0])
        self.assertTrue(vlm.prompts[3].split("PrevResult: ")[1].split("\n")[0].endswith("clicked Dead -> NO_CHANGE"))
        self.assertIn("changed: now checked", vlm.prompts[4])
        self.assertIn("changed: now unchecked", vlm.prompts[5])

    def test_readonly_modal_is_flagged_while_editable_modal_is_not(self):
        open_ro = {"action": "click", "x": 80, "y": 38, "why": "open info"}
        close_ro = {"action": "click", "x": 90, "y": 150, "why": "close"}
        open_ed = {"action": "click", "x": 240, "y": 38, "why": "open edit"}
        res, vlm = self.go("inspect modals", open_ro, lambda p: {"action": "click", "x": next(i["x"] for i in self.cdp.page_map()["visible"] if i["name"] == "Close"),
                                                                  "y": next(i["y"] for i in self.cdp.page_map()["visible"] if i["name"] == "Close"), "why": "close"},
                           open_ed, DONE, path="/readonly-modal")
        self.assertEqual(res["status"], "done", res)
        self.assertIn("Dialog in front is read-only", vlm.prompts[1])
        self.assertIn("opened a read-only dialog (no inputs or edit controls)", vlm.prompts[2])
        self.assertIn("closed read-only dialog from 'Open info'", vlm.prompts[2])
        self.assertIn("[read-only]Open info(", vlm.prompts[2])
        self.assertNotIn("Dialog in front is read-only", vlm.prompts[2])
        self.assertNotIn("Dialog in front is read-only", vlm.prompts[3])

    def test_scrollable_doc_dialog_not_flagged_readonly_and_read_text_notes_above(self):
        self.open("/readonly-modal")
        self.js("""(() => {
          const d = document.createElement('div');
          d.setAttribute('role', 'dialog');
          d.style.cssText = 'position:fixed;inset:40px;background:#fff;overflow-y:auto;z-index:999;padding:20px';
          d.innerHTML = '<h2>Reference</h2>' + Array.from({length: 40}, (_, i) => `<p>Section ${i}: detailed command syntax reference line.</p>`).join('') + '<button>Close</button>';
          document.body.appendChild(d);
          window._docDlg = d;
        })()""")
        pm = self.cdp.page_map()
        self.assertFalse(pm["readonlyDialog"])
        top_read = self.cdp.read_text()
        self.assertFalse(top_read.get("skippedAbove"))
        self.js("window._docDlg.scrollTop = window._docDlg.scrollHeight")
        bot_read = self.cdp.read_text()
        self.assertTrue(bot_read.get("skippedAbove"))

    def test_empty_pin_box_keeps_compact_text_and_empty_label_wrapper_deduped(self):
        self.open("/readonly-modal")
        self.js("""(() => {
          document.body.innerHTML = '<h1>Panel</h1><p>Sensor A: Open</p><input id=pin type=password aria-label="Code" style="width:120px;height:30px"><label style="display:inline-block"><input type=checkbox aria-label="Select row 1"></label>';
        })()""")
        pm = self.cdp.page_map()
        self.assertFalse(pm["hasSecret"])
        prompt = L._live_prompt("g", 3, 10, pm, [], [], [])
        self.assertIn("Sensor A: Open", prompt)
        names = [v["name"] for v in pm["visible"]]
        self.assertIn("Select row 1", names)
        self.assertNotIn("label", names)
        # Once a code is typed into the password box, hasSecret flips True and Text: is suppressed
        self.js("document.getElementById('pin').value = '1234'")
        pm2 = self.cdp.page_map()
        self.assertTrue(pm2["hasSecret"])
        prompt2 = L._live_prompt("g", 3, 10, pm2, [], [], [])
        self.assertNotIn("\nText: ", prompt2)
        self.assertNotIn("1234", prompt2)
        # Adversarial: login page with EMPTY password box must still set hasSecret=True and suppress Text:
        self.js("""(() => {
          document.body.innerHTML = '<h1>Sign in</h1><p>Account notice</p><form><input type=email aria-label="Email"><input type=password aria-label="Password"><button>Log in</button></form>';
        })()""")
        pm3 = self.cdp.page_map()
        self.assertTrue(pm3["hasSecret"])
        self.assertNotIn("\nText: ", L._live_prompt("g", 3, 10, pm3, [], [], []))
        # Adversarial: payment page with EMPTY card input must still set hasSecret=True and suppress Text:
        self.js("""(() => {
          document.body.innerHTML = '<h1>Checkout Payment</h1><p>Card details</p><form><input autocomplete="cc-number" aria-label="Card number"><button>Pay</button></form>';
        })()""")
        pm4 = self.cdp.page_map()
        self.assertTrue(pm4["hasSecret"])
        self.assertNotIn("\nText: ", L._live_prompt("g", 3, 10, pm4, [], [], []))

    def test_button_heavy_page_uses_unused_link_budget_beyond_45(self):
        self.open("/readonly-modal")
        self.js("""(() => {
          document.body.style.margin = '0';
          document.body.innerHTML = Array.from({length: 80}, (_, i) =>
            `<button style="position:absolute;left:${(i % 8) * 95 + 5}px;top:${Math.floor(i / 8) * 42 + 5}px;width:88px;height:36px">Item ${i + 1}</button>`
          ).join('');
        })()""")
        names = [v["name"] for v in self.cdp.page_map()["visible"]]
        self.assertIn("Item 1", names)
        self.assertIn("Item 50", names)
        self.assertIn("Item 80", names)
        self.assertGreaterEqual(len(names), 80)


class Panels(H.Browser):
    def tops(self):
        return [self.js(x) for x in ("chat.scrollTop", "people.scrollTop", "Math.round(scrollY)")]

    def go(self, *a, **k):
        type(self).visit += 1  # another address each time, or the browser puts back where the panels were
        return super().go(*a, **{**k, "path": f"/panels?{self.visit}"})

    visit = 0

    def to(self, name, **more):
        return {"action": "scroll", "to": name, **more}

    def test_a_panel_is_scrolled_by_its_name(self):
        for act, want in ((self.to("Chat messages", direction="down", notches=5), [600, 0, 0]), (self.to("people", notches=2), [0, 240, 0]), (self.to("Chat messages", to_end=True), [1320, 0, 0]),
                          (self.to("chat messages"), [600, 0, 0])):
            res, vlm = self.go("read the chat", act, DONE)
            self.assertEqual(self.tops(), want, act)
            self.assertIn(" in '", vlm.prompts[1].split("PrevResult: ")[1].split("\n")[0])

    def test_a_heading_goes_first_and_an_unknown_name_is_refused(self):
        res, _ = self.go("read reviews", self.to("Reviews"), DONE)
        self.assertEqual(self.tops()[:2], [0, 0])
        self.assertGreater(self.tops()[2], 1000)
        res, vlm = self.go("read it", self.to("Nowhere", notches=5), DONE)
        self.assertEqual(self.tops(), [0, 0, 0])
        self.assertIn("there is no heading 'Nowhere' off the picture, and no scrollable panel of that name", vlm.prompts[1])

    def test_at_its_edge_it_says_so_and_the_page_stays(self):
        end = self.to("Chat messages", to_end=True)
        res, vlm = self.go("read the chat", end, end, DONE)
        self.assertEqual(self.tops(), [1320, 0, 0])
        self.assertIn("scrolled down in 'Chat messages' -> NO_CHANGE (already at edge \u2014 stop scrolling this way or wait if expecting live updates)", vlm.prompts[2])
        res, vlm = self.go("read the chat", self.to("Chat messages", direction="up"), DONE)
        self.assertIn("already at edge \u2014 stop", vlm.prompts[1])

    def test_its_place_means_the_panel_too(self):
        def at(prompt):
            pane = next(p for p in self.cdp.page_map()["scrollables"] if p["name"] == "Chat messages")
            return {"action": "scroll", "direction": "down", "x": pane["x"], "y": pane["y"], "to_end": True}
        res, vlm = self.go("read the chat", at, at, DONE)
        self.assertEqual(self.tops(), [1320, 0, 0])
        self.assertIn("already at edge \u2014 stop", vlm.prompts[2])

    def test_a_feed_that_grows_upwards(self):
        def turn(prompt):
            self.js("chat.style.display = 'flex'; chat.style.flexDirection = 'column-reverse'; chat.firstChild.style.flexShrink = 0")
            return self.to("Chat messages")
        res, vlm = self.go("read the chat", turn, self.to("Chat messages", direction="up"), DONE)
        self.assertIn("already at edge \u2014 stop", vlm.prompts[1])
        self.assertEqual(self.tops(), [-600, 0, 0])


if __name__ == "__main__":
    unittest.main()
