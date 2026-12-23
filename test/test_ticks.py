"""Tick boxes are ticked on the box and never through a link in their label, and a page that stops answering ends a run in words."""
import isolate  # noqa: F401  first: keeps logs out of ~/.local/state
import json
import os
import sys
import unittest
import urllib.request
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "lib"))
import oma_use_cdp_live as L  # noqa: E402
import test_harness_steps as H  # noqa: E402

TERMS = '<a href="/b" target="_blank">Terms of Service and the Developer Policy</a>'
STYLE = ("<style>.sr{position:absolute;width:1px;height:1px;overflow:hidden;clip:rect(0,0,0,0)}.box{display:inline-block;width:20px;height:20px;border:2px solid;"
         "vertical-align:middle}.pre::before{content:'';display:inline-block;width:18px;height:18px;border:2px solid}</style>")
LABELS = {
    "box in the label": f"<label><input type=checkbox id=c> I accept the {TERMS}</label>",
    "box beside the label": f"<input type=checkbox id=c><label for=c>I accept the {TERMS}</label>",
    "long label": f"<label><input type=checkbox id=c> I have read and understood all of this and accept the {TERMS}</label>",
    "radio": f"<label><input type=radio id=c> Agree to the {TERMS}</label>",
    "hidden box, one drawn": f"<label><input type=checkbox id=c class=sr><span class=box></span> I accept the {TERMS}</label>",
    "drawn after the link": f"<label><input type=checkbox id=c class=sr>{TERMS}<span class=box></span></label>",
    "drawn by the label": f"<input type=checkbox id=c class=sr><label for=c class=pre> I accept the {TERMS}</label>",
    "nothing drawn": f"<label><input type=checkbox id=c style='display:none'>I accept the {TERMS}</label>",
    "link first": f"<label><input type=checkbox id=c class=sr>{TERMS} is accepted</label>",
    "link on the first line": f"<label style='display:block;width:190px'><input type=checkbox id=c class=sr>{TERMS} is accepted</label>",
    "see-through box on top": f"<label style='position:relative'><input type=checkbox id=c style='opacity:0;position:absolute;left:0;width:20px;height:20px'><span class=box></span> I accept the {TERMS}</label>",
    "made by hand": f"<span role=checkbox aria-checked=false id=c onclick=\"this.setAttribute('aria-checked', 'true')\">I accept the {TERMS}</span>",
    "words before the drawn box": f"<label><input type=checkbox id=c class=sr>I accept <span class=box></span> the {TERMS}</label>",
    "link over most of it": f"<label style='display:block;width:300px'><input type=checkbox id=c style='display:none'>I accept<a href=/b target=_blank style='display:block;height:70px'>Terms of Service</a></label>",
    "a button in the middle": "<label style='display:block;width:300px'><input type=checkbox id=c class=sr>I accept<button type=button style='display:block;width:300px;height:70px'>Read the terms</button></label>",
    "in a row that is a link": "<a href='#on' style='display:block;width:300px'>Brand <label><input type=checkbox id=c class=sr>Remember this filter</label></a>",
    "box that lets clicks through": "<div onclick='c.checked = !c.checked' style='width:200px'><input type=checkbox id=c style='pointer-events:none'> Remember me</div>",
    "no link": "<label><input type=checkbox id=c class=sr>Remember me</label>",
}
TICKED = "c.checked === true || c.getAttribute('aria-checked') === 'true'"


def click(item):
    return {"action": "click", "x": item["x"], "y": item["y"]}


class Page(H.Browser):
    def put(self, html, above=0):
        self.open("/a")
        self.js(f"document.body.innerHTML = {json.dumps(f'{STYLE}<div style=height:{above}px></div>{html}<div style=height:2500px></div>')}")

    def ticks(self, page):
        return [i for i in page["visible"] + page["offscreen"] if i["role"].startswith("chk")]


class TestTicks(Page):
    def test_in_view(self):
        for name, html in LABELS.items():
            with self.subTest(name):
                self.put(html)
                tick, = self.ticks(self.cdp.page_map())
                self.assertRegex(tick["name"], "accept|Agree|Terms|Remember|understood")
                before = self.cdp.opened_tabs()
                res, _ = self.go("tick it", click(tick), path=None, step_count=1)
                self.assertEqual((res["status"], self.js(TICKED), self.cdp.opened_tabs() - before), ("done", True, set()), res)

    def test_further_down(self):
        for name, html in LABELS.items():
            with self.subTest(name):
                self.put(html, above=2000)
                tick, = self.ticks(self.cdp.page_map())
                before = self.cdp.opened_tabs()
                res, _ = self.go("tick it", {"action": "scroll_click", "id": tick["id"]}, path=None, step_count=1)
                self.assertEqual((res["status"], self.js(TICKED), self.cdp.opened_tabs() - before), ("done", True, set()), res)

    def test_the_point_is_on_the_box(self):
        for name in ("box in the label", "box beside the label", "hidden box, one drawn", "drawn after the link", "words before the drawn box", "see-through box on top"):
            with self.subTest(name):
                self.put(LABELS[name])
                tick, = self.ticks(self.cdp.page_map())
                box = "document.querySelector('.box') || c"
                self.assertEqual(self.js(f"(() => {{ const r = ({box}).getBoundingClientRect(); return {tick['x']} > r.left && {tick['x']} < r.right && {tick['y']} > r.top && {tick['y']} < r.bottom; }})()"), True)
                self.assertRegex(self.cdp.action_target(tick["x"], tick["y"])["name"], "accept|Terms")

    def test_a_label_that_is_only_a_link_is_the_link(self):
        self.put(f"<label><input type=checkbox id=c class=sr>{TERMS}</label>")
        page = self.cdp.page_map()
        self.assertEqual((self.ticks(page), [i["role"] for i in page["visible"]]), ([], ["link"]))

    def test_the_link_itself_can_still_be_clicked(self):
        self.put(LABELS["box in the label"])
        link = next(i for i in self.cdp.page_map()["visible"] if i["role"] == "link")
        before = self.cdp.opened_tabs()
        self.go("open the terms", click(link), path=None, step_count=1)
        self.assertEqual((len(self.cdp.opened_tabs() - before), self.js("c.checked")), (1, False))
        for tab in self.cdp.opened_tabs() - before:
            self.cdp.call("Target.closeTarget", {"targetId": tab})
        self.cdp.call("Page.bringToFront")

    def test_covered_boxes_are_not_offered(self):
        self.put(LABELS["box in the label"] + "<div style='position:fixed;inset:0;background:#fff'></div>")
        self.assertEqual(self.ticks(self.cdp.page_map()), [])


class TestNoAnswer(Page):
    """What a run says when an input gets no answer. It never raises."""
    HTML = "<button id=b onclick='window.n = (window.n || 0) + 1' style='width:200px;height:60px'>Next</button>"
    BUTTON = {"action": "click", "x": 100, "y": 38}

    def failing(self, when, exc=TimeoutError("timed out"), first=lambda: None, really=False):
        """Input events for which when(params) is true end in exc."""
        call = L.CdpPageClient.call

        def fake(client, method, params=None, *a, **k):
            if method.startswith("Input.") and when(params or {}):
                if really:
                    call(client, method, params, *a, **k)
                first()
                raise exc
            return call(client, method, params, *a, **k)
        return mock.patch.object(L.CdpPageClient, "call", fake)

    def test_each_input_event(self):
        for kind, act in (("mouseMoved", self.BUTTON), ("mousePressed", self.BUTTON), ("mouseReleased", self.BUTTON), ("mouseWheel", {"action": "scroll", "direction": "down"}),
                          ("rawKeyDown", {"action": "key", "combo": "Escape"}), (None, {"action": "type", "text": "x"})):
            for steps in (0, 1):
                with self.subTest(kind=kind, steps=steps):
                    self.put(self.HTML)
                    with self.failing(lambda p: p.get("type") == kind):
                        res, vlm = self.go("press it", act, path=None, step_count=steps)
                    self.assertEqual((res["ok"], res["status"], len(vlm.prompts)), (False, "timeout", 1), res)
                    self.assertTrue(res["error"].startswith("The page stopped answering"), res)
                    self.assertEqual("can't tell" in res["error"], kind != "mouseWheel", res)

    def test_a_page_that_really_hangs(self):
        self.put(self.HTML.replace("window.n =", "for (const t = Date.now(); Date.now() - t < 2500;); window.n ="))
        with mock.patch.object(L.CdpPageClient.__init__, "__defaults__", (0.5,)):
            res, _ = self.go("press it", self.BUTTON, path=None, step_count=1)
        self.assertEqual((res["status"], res["error"]), ("timeout", "The page stopped answering, so I can't tell whether this went through: click Next"))
        self.assertEqual(self.cdp.eval_js("window.n", timeout=6), 1)

    def test_another_tab_came_in_front(self):
        self.put(self.HTML)
        made = []

        def cover():
            req = urllib.request.Request(f"http://{self.ws.split('/')[2]}/json/new?{self.base}/b", method="PUT")
            with urllib.request.urlopen(req, timeout=3) as r:
                made.append(json.load(r)["id"])
            self.wait("document.visibilityState === 'hidden'")
        with self.failing(lambda p: p.get("type") == "mousePressed", first=cover):
            res, _ = self.go("press it", self.BUTTON, path=None)
        self.assertEqual((res["ok"], res["status"], res["error"]), (False, "tab_hidden", L.BEHIND))
        self.cdp.call("Target.closeTarget", {"targetId": made[0]})
        self.cdp.call("Page.bringToFront")

    def test_our_press_opened_a_tab_over_it(self):
        self.put(f"<p>{TERMS}</p>")
        link, = self.cdp.page_map()["visible"]
        done = []
        with self.failing(lambda p: p.get("type") == "mouseReleased", really=True):
            res, vlm = self.go("read the terms", click(link), {"action": "done", "summary": "read"}, path=None, on_action=done.append)
        self.assertEqual((res["status"], res["url"], [d["kind"] for d in done]), ("done", self.base + "/b", ["click"]), res)
        self.assertIn("that opened a new tab, and you are in it now", vlm.prompts[1])
        for tab in self.cdp.opened_tabs():
            self.cdp.call("Target.closeTarget", {"targetId": tab})
        self.cdp.call("Page.bringToFront")

    def test_the_tab_is_gone(self):
        self.put(self.HTML)
        with self.failing(lambda p: p.get("type") == "mousePressed", ConnectionResetError("reset")):
            res, _ = self.go("press it", self.BUTTON, path=None)
        self.assertEqual((res["status"], res["error"]), ("error", "Lost the connection to the tab"))

    def test_no_answer_while_looking(self):
        self.put(self.HTML)
        with mock.patch.object(L.CdpPageClient, "action_target", side_effect=L._NoAnswer("CDP call timed out: Runtime.evaluate")):
            res, _ = self.go("press it", self.BUTTON, path=None)
        self.assertEqual((res["status"], res["error"], self.js("window.n")), ("timeout", "The page stopped answering, so I stopped", None))

    def test_a_late_answer_names_the_call(self):
        self.put("")
        with self.assertRaisesRegex(TimeoutError, "Runtime.evaluate"):
            self.cdp.eval_js("(() => { for (const t = Date.now(); Date.now() - t < 700;); return 1; })()", timeout=0.1)
        self.assertEqual(self.js("2"), 2)


if __name__ == "__main__":
    unittest.main()
