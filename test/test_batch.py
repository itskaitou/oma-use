"""Several actions in one compact reply: read whole, typed live only where they belong, and carried out one by one only as long as the page is what the model saw."""
import isolate  # noqa: F401  first: keeps logs out of ~/.local/state
import json
import os
import re
import sys
import threading
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import test_harness_steps as H  # noqa: E402
import oma_use_compact as compact  # noqa: E402
import oma_use_runner as runner  # noqa: E402
from oma_use_recorder import LiveSessionRecorder  # noqa: E402

L = H.L
FULL = '«note!"Room 4: $80, \\"quiet\\""»«click_type!348,352,"Alice"»«click_type!653,352,"O\\"Neil, «Jr» \\\\ é\\nx"»«select!7,"Master\'s degree"»«click!333,786»«select!10,20,"Blue"»«type!"end"»'
ACTIONS = [
    {"action": "click_type", "x": 348, "y": 352, "text": "Alice", "note": 'Room 4: $80, "quiet"'},
    {"action": "click_type", "x": 653, "y": 352, "text": 'O"Neil, «Jr» \\ é\nx'},
    {"action": "select", "id": 7, "option": "Master's degree", "text": "Master's degree"},
    {"action": "click", "x": 333, "y": 786},
    {"action": "select", "x": 10, "y": 20, "option": "Blue", "text": "Blue"},
    {"action": "type", "text": "end"},
]
CLICK = {"action": "click", "x": 1, "y": 2}


class Reading(unittest.TestCase):
    def both(self, raw, truncated=False):
        """The actions, the same from the whole reply and from the stream however it is cut up, and the stream's events."""
        want = compact.parse_compact_actions(raw, truncated)
        for size in (1, 2, 3, 7, len(raw)):
            r = compact.CompactStreamReader()
            events = [e for i in range(0, len(raw), size) for e in r.feed(raw[i:i + size])]
            self.assertEqual(r.results(truncated), want, (raw, size))
        self.assertEqual(compact.parse_compact_action(raw, truncated), want[0] if want else None)
        return want, events

    def test_one_to_six_in_order_with_the_note_on_the_first(self):
        parts = re.findall(r'«(?:[^«»"]|"(?:\\.|[^"\\])*")*»', FULL)
        self.assertEqual(len(parts), 7)
        for n in range(1, 7):
            self.assertEqual(self.both("".join(parts[:n + 1]))[0], ACTIONS[:n])
            self.assertEqual(self.both("\n ".join(parts[:n + 1]))[0], ACTIONS[:n])
        self.assertEqual(self.both('«note!"a">click!1,2»«click!3,4»')[0], [{**CLICK, "note": "a"}, {"action": "click", "x": 3, "y": 4}])

    def test_no_more_than_the_limit(self):
        self.assertEqual(compact.MAX_COMPACT_BATCH, 6)
        self.assertEqual(self.both("".join(f"«click!{i},1»" for i in range(9)))[0], [{"action": "click", "x": i, "y": 1} for i in range(6)])

    def test_nothing_after_what_could_not_be_read(self):
        for bad in ("«clck!3,4»", "«frobnicate»", "«3,4»", '«tpye!"x"»'):
            self.assertEqual(self.both(f"«click!1,2»{bad}«click!5,6»")[0], [CLICK], bad)
        for harmless in ("", " then ", "«»", ">", "\n", '«note!"b"»'):
            self.assertEqual(len(self.both(f"«click!1,2»{harmless}«click!5,6»")[0]), 2, harmless)

    def test_a_cut_off_action_is_left_out_and_those_before_it_count(self):
        for tail in ("«click!5,60", '«click_type!5,6,"Lon', '«click_type!5,6,"London"', "«cli"):
            self.assertEqual(self.both("«click!1,2»«click!3,4»" + tail, truncated=True)[0], [CLICK, {"action": "click", "x": 3, "y": 4}], tail)
        self.assertEqual(self.both("«click!1,2»«click!3,4")[0], [CLICK, {"action": "click", "x": 3, "y": 4}])  # it ended by itself
        self.assertEqual(self.both("no command")[0], [])

    def test_the_first_text_is_whole_and_has_nothing_of_the_rest(self):
        _, events = self.both(FULL)
        first = events[[e[0] for e in events].index("type_start"):[e[0] for e in events].index("type_end")]
        self.assertEqual("".join(e[1] for e in first if e[0] == "text"), "Alice")

    def test_prompts(self):
        p = compact.COMPACT_CDP_SYSTEM_PROMPT
        for rule in ("chain up to 6 commands", "NEVER chain anything after an action that navigates, switches tabs, scrolls, submits or changes the view", "NEVER ,submit in a form with several fields"):
            self.assertIn(rule, p)
        self.assertIn("NEVER submit", L._LIVE_CUA_SYSTEM_PROMPT)
        self.assertNotIn("chain", compact.COMPACT_TEXT_ONLY_PROMPT)
        self.assertIn("ONLY one compact command", compact.COMPACT_TEXT_ONLY_PROMPT)


class Model(L.LiveCuaVlmClient):
    """Says what it is told to, as a server streams it: a few characters at a time."""

    def __init__(self, *replies, stream=True, size=4, delay=0.0, ends=()):
        super().__init__(base_url="http://127.0.0.1:9/v1", model="none", compact=True, stream=stream, max_tokens=384)
        self.replies, self.size, self.delay, self.ends, self.prompts = list(replies), size, delay, list(ends), []
        self.sent = []  # all messages of each request

    def _say(self, body):
        content = [m["content"] for m in body["messages"] if isinstance(m["content"], list)][-1]  # this turn, not one before or a retry
        self.prompts.append(content[0]["text"])
        self.sent.append(json.dumps(body["messages"], ensure_ascii=False))
        got = self.replies.pop(0) if self.replies else '«done!"ok"»'
        return (got(self.prompts[-1]) if callable(got) else got), self.ends.pop(0) if self.ends else "stop"

    def _post_chat_stream(self, body, on_delta=None):
        said, end = self._say(body)
        for i in range(0, len(said), self.size):
            time.sleep(self.delay)
            on_delta(said[i:i + self.size])
        return said, end, 1.0, 1.0

    def _ask(self, messages, max_tokens, effort="none", **more):
        return (*self._say({"messages": messages}), 1.0)

    def still_missing(self, *a, **k):
        return False, ""


class Client(unittest.TestCase):
    def ask(self, raw, stream=True, chain=True, **kw):
        starts, texts = [], []
        got = Model(raw, stream=stream, size=1, **kw).next_action("go", b"x", 2000, 500, chain=chain, on_type_start=lambda p: starts.append(p) or True, on_text_chunk=lambda t: texts.append(t) or True)
        return got, starts, "".join(texts)

    def test_all_are_scaled_and_only_the_first_is_typed_live(self):
        got, starts, typed = self.ask(FULL)
        self.assertEqual((typed, len(starts), got["text"], got["_streamed_chars"]), ("Alice", 1, "Alice", 5))
        self.assertEqual([(b["action"], b.get("x"), b.get("y"), b.get("text")) for b in got["_batch"]],
                         [("click_type", 1306, 176, ACTIONS[1]["text"]), ("select", None, None, "Master's degree"), ("click", 666, 393, None), ("select", 20, 10, "Blue"), ("type", None, None, "end")])
        self.assertEqual([b["text"] for b in self.ask(FULL, stream=False)[0]["_batch"] if b.get("text")], [a["text"] for a in ACTIONS[1:] if a.get("text")])

    def test_a_text_after_another_action_is_not_typed_live(self):
        got, starts, typed = self.ask('«click!1,2»«click_type!3,4,"later"»')
        self.assertEqual((starts, typed, got["_batch"][0]["text"]), ([], "", "later"))

    def test_only_who_asks_for_it_gets_it_and_the_log_has_no_text(self):
        self.assertNotIn("_batch", self.ask(FULL, chain=False)[0])
        self.assertNotIn("_batch", self.ask("«click!1,2»")[0])
        got, _, _ = self.ask('«note!"it is hunter22"»«click_type!1,2,"Ann"»«click_type!3,4,"hunter22"»')
        self.assertNotIn("hunter22", got["_raw_vlm"])

    def test_a_reply_that_was_too_long_gives_what_is_whole(self):
        got, _, typed = self.ask('«click_type!1,2,"Ann"»«click!3,4»«click_type!5,6,"Lon', ends=("length",))
        self.assertEqual((typed, [b["action"] for b in got["_batch"]]), ("Ann", ["click"]))

    def test_there_is_room_for_six(self):
        made = {}

        class Seen(L.LiveCuaVlmClient):
            def __init__(self, **kw):
                made.update(kw)
                raise RuntimeError("seen")
        for on, given, want in ((True, 224, 384), (True, 900, 900), (False, 224, 224)):
            with mock.patch.object(L, "LiveCuaVlmClient", Seen), self.assertRaises(RuntimeError):
                L.run_live_cdp_goal("x", {"ws_url": "ws://127.0.0.1:9/x"}, isolated=True, vlm_config=runner.VLMConfig(base_url="http://127.0.0.1:9", model="m", live_compact_actions=on, live_max_tokens=given))
            self.assertEqual(made["max_tokens"], want)


BOX = "position:absolute;left:20px;width:220px;height:30px"
LOG = "<script>var log = []; for (const t of ['click', 'input', 'submit']) addEventListener(t, (e) => log.push(t + ':' + (e.target.id || e.target.tagName)), true)</script>"


def tick(i, top, name, more="", kind="checkbox", at=""):
    return f"<label style='position:absolute;left:20px;top:{top}px' {at}><input type={kind} id={i} {more}> {name}</label>"


def field(i, top, name, more=""):
    return f"<input id={i} aria-label='{name}' style='{BOX};top:{top}px' {more}>"


H.PAGES.update({
    "/mix": "<title>Mix</title>" + LOG + field("a", 20, "First name") + field("b", 70, "Last name") + field("m", 120, "Mail", "type=email")
            + f"<select id=s aria-label=Degree style='{BOX};top:170px'><option>None<option>Bachelor's degree<option>Master's degree</select>"
            + tick("n", 220, "News") + tick("t", 260, "Terms") + tick("r1", 300, "Morning", "name=when value=am", "radio") + tick("r2", 340, "Evening", "name=when value=pm", "radio")
            + field("d", 380, "Arrival", "type=date") + f"<textarea id=x aria-label=Remarks style='{BOX};top:430px'></textarea><button style='{BOX};top:500px' id=go>Finish</button>",
    "/shift": "<title>Shift</title>" + LOG + "<style>div,input,label,button{display:block;margin:10px}input[type=text]{width:220px;height:30px}</style><label><input type=checkbox id=c onchange=\"more.style.display = this.checked ? 'block' : 'none'\"> Company</label>"
              "<div id=more style='display:none'><input type=text id=vat aria-label='VAT number'><input type=text id=mgr aria-label=Manager><button id=del>Delete account</button></div>"
              "<input type=text id=e aria-label=Mail><input type=text id=f aria-label=Phone>",
    "/twins": "<title>Twins</title>" + LOG + "<style>input[type=text]{display:block;width:220px;height:30px;margin:10px}</style><label><input type=checkbox id=c onchange=\"this.parentElement.insertAdjacentHTML('afterend', '<input type=text aria-label=Guest>')\"> One more</label>"
              "<input type=text aria-label=Guest><input type=text aria-label=Guest>",
    "/leave": "<title>Leave</title>" + LOG + f"<a id=l href='/late' style='{BOX};top:20px'>Terms</a><a id=w target=_blank href='/found' style='{BOX};top:60px'>Help</a><button id=k style='{BOX};top:100px' onclick=\"history.pushState({{}}, '', '#two')\">Next</button>"
              + field("a", 140, "Name") + tick("j", 190, "Go there", "onchange=\"location.href = '/late'\"") + tick("o", 230, "Open it", "onchange=\"window.open('/found')\"")
              + tick("y", 270, "Slide", "onchange='window.scrollTo(0, 40)'") + tick("p", 310, "Lock", "onchange=\"document.body.insertAdjacentHTML('beforeend', '<input type=password style=&quot;position:absolute;top:600px&quot;>')\"")
              + f"<form action='/late'><input name=q id=q aria-label=Words style='{BOX};top:350px'></form><div style='position:absolute;top:2000px'>end</div>"
              + tick("ov", 400, "Cover", "onchange=\"document.body.insertAdjacentHTML('beforeend', '<div id=lid style=&quot;position:fixed;inset:0;background:#fff8&quot;></div>')\""),
    "/tall_form": "<title>Tall</title>" + LOG + tick("y", 20, "Slide", "onchange='window.scrollTo(0, 40)'") + tick("j", 60, "Go", "onchange=\"location.href = '/later'\"") + f"<button id=k style='{BOX};top:100px' onclick=\"o.textContent = 'Added one'\">Add</button>"
             "<textarea id=a aria-label=Remarks style='position:absolute;left:20px;top:150px;width:220px;height:300px'></textarea><p id=o style='position:absolute;top:500px'>None</p><div style='position:absolute;top:2000px'>end</div>",
    "/anew": "<title>Anew</title><div id=root></div><script>var v = { a: '', b: '' }, on = false; const draw = () => { root.innerHTML = `<input id=a aria-label=Name value='${v.a}' style='" + BOX + ";top:20px'><input id=b aria-label=Town value='${v.b}' style='"
             + BOX + ";top:70px'>`; for (const i of ['a', 'b']) document.getElementById(i).oninput = (e) => { v[i] = e.target.value; setTimeout(draw, 0); } }; draw()</script>",
    "/guard": "<title>Guard</title>" + LOG + field("a", 20, "Name") + tick("n", 70, "News") + tick("z", 110, "Delete account") + field("b", 150, "Town") + tick("t", 200, "Terms"),
    "/pw": "<title>Pw</title>" + LOG + field("a", 20, "Name") + field("p", 70, "Secret", "type=password") + field("b", 120, "Town"),
})


class Chained(H.Browser):
    def spot(self, sel):
        return self.js(f"(() => {{ const r = document.querySelector({sel!r}).getBoundingClientRect(); return [Math.round((r.left + Math.min(r.width, 220) / 2) * 1000 / innerWidth), Math.round((r.top + r.height / 2) * 1000 / innerHeight)]; }})()")

    def put(self, sel, text, more=""):
        x, y = self.spot(sel)
        return f"«click_type!{x},{y},{json.dumps(text, ensure_ascii=False)}{more}»"

    def press(self, sel):
        return "«click!{},{}»".format(*self.spot(sel))

    def pick(self, sel, choice):
        return "«select!{},{},{}»".format(*self.spot(sel), json.dumps(choice))

    def run_on(self, path, *replies, stream=True, **kw):
        """replies: texts, or functions called when the page is there."""
        self.open(path)
        kw.setdefault("max_steps", 6)
        vlm = Model(*[(lambda _, r=r: r()) if callable(r) else r for r in replies], stream=stream, size=kw.pop("size", 4))
        res = L.run_live_cdp_goal("fill it in", {"ws_url": self.ws, "url": self.base + path, "title": "T"}, vlm_client=vlm, isolated=True, **kw)
        return res, vlm

    def log(self):
        return self.js("log")

    def told(self, vlm, turn=1):
        return vlm.prompts[turn].split("PrevResult: ")[1].split("\n")[0]


class Forms(Chained):
    def test_text_lists_ticks_radios_and_dates_in_two_turns(self):
        for stream in (True, False):
            acts = []
            res, vlm = self.run_on(
                "/mix", lambda: '«note!"a fact"»' + self.put("#a", 'Al "Ice" «x»') + self.put("#b", "Smith") + self.put("#m", "a@b.example") + self.pick("#s", "Master's degree") + self.press("#n") + self.press("#r1"),
                lambda: self.press("#r2") + self.put("#d", "7 May 2027") + self.put("#x", "two\nlines") + self.press("#t"), stream=stream, on_action=acts.append)
            self.assertEqual((res["status"], len(vlm.prompts)), ("done", 3), res)
            self.assertEqual(self.js("[a.value, b.value, m.value, s.value, n.checked, t.checked, r1.checked, r2.checked, d.value, x.value]"),
                             ['Al "Ice" «x»', "Smith", "a@b.example", "Master's degree", True, True, False, True, "2027-05-07", "two\nlines"])
            self.assertEqual([(s["step"], s["chain"], s["result"]["changed"]) for s in res["steps"]], [(1, [i, 6], True) for i in range(1, 7)] + [(2, [i, 4], True) for i in range(1, 5)])
            self.assertNotIn("NO_CHANGE", "".join(vlm.prompts))
            self.assertNotIn("NOT DONE", "".join(vlm.prompts))
            self.assertRegex(self.told(vlm), r"^1\) typed .*; 2\) typed 'Smith' changed: .*; 4\) picked .*; 6\) clicked Morning changed: ")
            self.assertIn("1. 6 actions: 1) typed", vlm.prompts[1])
            self.assertIn("- a fact", vlm.prompts[1])
            self.assertEqual([a["kind"] for a in acts if a["kind"] != "click"], ["click_type"] * 3 + ["select"] + ["click_type"] * 2)

    def test_another_radio_of_a_group_is_a_change(self):
        res, vlm = self.run_on("/mix", lambda: self.press("#r1") + self.press("#r2") + self.press("#n"))
        self.assertEqual([s["result"]["changed"] for s in res["steps"]], [True] * 3)
        self.assertEqual(self.js("[r1.checked, r2.checked, n.checked]"), [False, True, True])

    def test_a_list_by_its_id_and_the_button_last(self):
        def fill(prompt):
            n = re.search(r"\[(\d+)\]\[list\]Degree", prompt)[1]
            return self.put("#a", "Ann") + f"«select!{n},\"Bachelor's degree\"»" + self.press("#go") + self.press("#n")
        self.open("/mix")
        vlm = Model(fill)
        L.run_live_cdp_goal("fill it in", {"ws_url": self.ws, "url": self.base, "title": "T"}, vlm_client=vlm, isolated=True, max_steps=3)
        self.assertEqual(self.js("[a.value, s.value, n.checked, log.filter((e) => e === 'click:go').length]"), ["Ann", "Bachelor's degree", False, 1])

    def test_fields_that_a_framework_draws_anew(self):
        res, _ = self.run_on("/anew", lambda: self.put("#a", "Ann") + self.put("#b", "Oslo"), size=99)
        self.assertEqual((self.js("[v.a, v.b]"), len(res["steps"])), (["Ann", "Oslo"], 2), res)

    def test_each_is_recorded_and_the_picture_once(self):
        rec = LiveSessionRecorder(root_dir=os.path.join(self.td.name, "rec"), record_video=False)
        folder = rec.start()
        self.run_on("/mix", lambda: self.put("#a", "Ann") + self.press("#n") + self.press("#t"), recorder=rec)
        rec.stop()
        with open(os.path.join(folder, "trace.jsonl"), encoding="utf-8") as fh:
            got = [e for e in map(json.loads, fh) if e["event"] == "run.step"]
        self.assertEqual([(e["step"], e["action"]["action"], bool(e["raw_frame"])) for e in got], [(1, "click_type", True), (1, "click", False), (1, "click", False), (2, "done", True)])


class Stops(Chained):
    def stopped(self, vlm, after, left, why):
        said = self.told(vlm)
        self.assertRegex(said, rf"; NOT DONE: action {left} of your reply \(.*{why}")
        self.assertEqual(len(re.findall(r"(?:^|; )(\d)\) ", said)), after if after > 1 else 0)

    def test_what_moves_under_the_next_place_is_not_typed_into(self):
        res, vlm = self.run_on("/shift", lambda: self.press("#c") + self.put("#e", "a@b.example") + self.put("#f", "123"))
        self.assertEqual(self.js("[c.checked, vat.value, mgr.value, e.value, f.value]"), [True, "", "", "", ""])
        self.assertEqual((len(res["steps"]), self.log()), (1, ["click:c", "input:c"]))
        self.stopped(vlm, 1, "2 to 3", "another control|no control")

    def test_nor_is_a_like_named_one(self):
        self.run_on("/twins", lambda: self.press("#c") + self.put("[type=text]:last-of-type", "Bo"))
        self.assertEqual(self.js("[c.checked, ...[...document.querySelectorAll('[type=text]')].map((e) => e.value)]"), [True, "", "", ""])

    def test_what_moves_at_the_very_last_moment(self):
        real = L.CdpPageClient.answers_human_check  # the last look before the input goes out

        looks = []

        def late(cdp, *a, **k):
            got = real(cdp, *a, **k)
            looks.append(a)
            if len(looks) == 2:
                cdp.eval_js("a.insertAdjacentHTML('beforebegin', '<input id=vat aria-label=VAT style=\"position:absolute;left:20px;width:220px;height:30px;top:70px;z-index:9\">')")
            return got
        with mock.patch.object(L.CdpPageClient, "answers_human_check", late):
            _, vlm = self.run_on("/mix", lambda: self.put("#a", "Ann") + self.put("#b", "Smith") + self.press("#n"))
        self.assertEqual(self.js("[a.value, vat.value, b.value, n.checked, log.includes('click:vat')]"), ["Ann", "", "", False, False])
        self.assertIn("2) NO_CHANGE (not done: another control", self.told(vlm))

    def test_links_buttons_tabs_return_and_scrolling_end_it(self):
        for first, path in (("#l", "/late"), ("#w", "/found"), ("#k", "/leave")):
            with self.subTest(first=first):
                res, vlm = self.run_on("/leave", lambda: self.press(first) + self.put("#a", "Ann") + self.press("#y"), max_steps=2)
                self.assertEqual(len([s for s in res["steps"] if s["action"]["action"] != "done"]), 1)
                self.assertTrue(res["url"].split("#")[0].endswith(path), res)
                self.assertIn("NOT DONE: action 2 to 3 of your reply", self.told(vlm))
                self.close_others()
        res, _ = self.run_on("/leave", lambda: self.put("#q", "tea", ",submit") + self.put("#a", "Ann"))
        self.assertEqual((len(res["steps"]), self.js("location.pathname + location.search")), (1, "/late?q=tea"))
        res, vlm = self.run_on("/leave", lambda: "«scroll!down,3»" + self.put("#a", "Ann"))
        self.assertEqual((len(res["steps"]), self.log()), (1, []))

    def close_others(self):
        for t in self.cdp.call("Target.getTargets", {})["targetInfos"]:
            if t["type"] == "page" and t["targetId"] != self.cdp.tab_id():
                self.cdp.call("Target.closeTarget", {"targetId": t["targetId"]})
        self.cdp.call("Page.bringToFront", {})

    def test_a_tick_box_that_does_more_than_that_ends_it(self):
        for box in ("#j", "#o", "#y", "#p", "#ov"):
            with self.subTest(box=box):
                res, vlm = self.run_on("/leave", lambda: self.press(box) + self.put("#a", "Ann"), max_steps=2)
                self.assertEqual(len([s for s in res["steps"] if s["action"]["action"] != "done"]), 1, res)
                self.assertIn("NOT DONE: action 2 of your reply", self.told(vlm))
                self.close_others()
                if box not in ("#j", "#o"):
                    self.assertEqual(self.js("a.value"), "")

    def test_even_when_the_next_control_still_is_at_its_place(self):
        for box, why in (("#y", "the page scrolled"), ("#j", "another page is loading|look at the page first"), ("#k", "look at the page first")):
            with self.subTest(box=box):
                typed = []
                real = L.CdpPageClient.dispatch_text
                with mock.patch.object(L.CdpPageClient, "dispatch_text", lambda c, t, **k: typed.append(t) or real(c, t, **k)):
                    _, vlm = self.run_on("/tall_form", lambda: self.press(box) + self.put("#a", "Ann"), max_steps=2)
                self.assertEqual(typed, [])
                self.stopped(vlm, 1, "2", why)

    def test_a_page_that_began_to_load_is_not_used_any_more_but_a_frame_in_it_may_load(self):
        self.open("/mix")
        x, y = self.js("(() => { const r = a.getBoundingClientRect(); return [r.left + 9, r.top + 9]; })()")
        mark = self.cdp.mark_controls()
        self.cdp._note_event({"method": "Page.frameStartedLoading", "params": {"frameId": "an advertisement"}})
        self.assertEqual(self.cdp.still_there(mark, x, y), {"why": "", "edit": True})
        self.js("location.href = '/later'")
        self.cdp.call("Runtime.enable", {})
        self.assertIn(self.cdp.still_there(mark, x, y)["why"], ("another page is loading", "another page is there now"))
        self.cdp._note_event({"method": "Page.frameStartedLoading", "params": {"frameId": self.cdp.tab_id()}})
        mark["loads"] = self.cdp._loads
        self.wait("location.pathname === '/later' && document.readyState === 'complete'", 6)
        self.assertEqual(self.cdp.still_there(mark, x, y)["why"], "another page is there now")
        mark = self.cdp.mark_controls()
        self.cdp._note_event({"method": "Page.frameStartedLoading", "params": {"frameId": self.cdp.tab_id()}})
        self.assertEqual(self.cdp.still_there(mark, 1, 1)["why"], "another page is loading")

    def test_what_had_no_effect_ends_it(self):
        _, vlm = self.run_on("/mix", lambda: self.press("#a") + self.press("#n"))
        self.assertEqual(self.js("n.checked"), False)
        self.stopped(vlm, 1, "2", "did not work")
        self.run_on("/mix", lambda: "«click!abc,3»" + self.press("#n"))
        self.assertEqual(self.js("n.checked"), False)

    def test_what_needs_a_new_look_is_not_taken_from_an_old_one(self):
        for last in ('«done!"all filled in"»', '«cannot!"no"»', "«key!Enter»", "«back!»", '«navigate!"https://example.com/"»', "«read_text!»"):
            res, vlm = self.run_on("/mix", lambda: self.press("#n") + last + self.press("#t"))
            self.assertEqual((res["summary"], self.js("[n.checked, t.checked]")), ("ok", [True, False]), last)
            self.stopped(vlm, 1, "2 to 3", "needs a new look")

    def test_a_stop_in_the_middle(self):
        stop, at = threading.Event(), []

        def acted(a):
            if a["kind"] == "click_type" and not stop.is_set() and self.js("b.value"):
                at.append(time.monotonic())
                stop.set()
        res, vlm = self.run_on("/mix", lambda: self.put("#a", "Ann") + self.put("#b", "Smith") + self.put("#m", "x@y.example") + self.press("#n") + self.press("#t"), cancel_event=stop, on_action=acted)
        took = time.monotonic() - at[0]
        self.assertEqual((res["status"], len(vlm.prompts), self.js("[a.value, b.value, m.value, n.checked, t.checked]")), ("preempted", 1, ["Ann", "Smith", "", False, False]))
        self.assertLess(took, 0.1)

    def test_stops_at_any_moment_leave_nothing_more(self):
        for ms in range(0, 700, 70):
            stop = threading.Event()
            reply = lambda: threading.Timer(ms / 1000, lambda: (stop.set(), seen.append(time.monotonic()))).start() or self.put("#a", "Ann") + self.put("#b", "Smith") + self.put("#m", "x@y.example") + self.press("#n") + self.press("#t")
            seen, before = [], None
            res, _ = self.run_on("/mix", reply, cancel_event=stop, max_steps=1)
            if res["status"] == "preempted":
                self.assertLess(time.monotonic() - seen[0], 0.15, ms)
            before = self.js("[log.length, a.value, b.value, m.value, n.checked, t.checked].join()")
            time.sleep(0.1)
            self.assertEqual(self.js("[log.length, a.value, b.value, m.value, n.checked, t.checked].join()"), before)


class Guarded(Chained):
    REPLY = ("#a", "#n", "#z", "#b", "#t")

    def reply(self):
        return self.put("#a", "Ann") + self.press("#n") + self.press("#z") + self.put("#b", "Oslo") + self.press("#t")

    def values(self):
        return self.js("[a.value, n.checked, z.checked, b.value, t.checked]")

    def test_the_rules_stop_the_third_of_five(self):
        res, _ = self.run_on("/guard", self.reply, policy=runner.SafetyPolicy.default())
        self.assertEqual((res["status"], res["category"], self.values()), ("blocked_safety", "destructive", ["Ann", True, False, "", False]))
        self.assertEqual(len(res["steps"]), 2)

    def test_a_person_is_asked_and_what_follows_waits_for_a_new_look(self):
        for answer, status, z in (("deny", "blocked_safety", False), ("timeout", "blocked_safety", False), ("cancel", "preempted", False), ("once", "done", True)):
            asked = []
            res, vlm = self.run_on("/guard", self.reply, policy=runner.SafetyPolicy.default(), approval_fn=lambda q: asked.append(q["label"]) or answer)
            self.assertEqual((res["status"], asked, self.values()), (status, ["Delete account"], ["Ann", True, z, "", False]), answer)

    def test_the_second_opinion_sees_every_one_of_them(self):
        seen = []

        def second(q):
            seen.append((q["action"], q["label"]))
            return runner.SafetyVerdict(False, "publish", "no") if q["label"] == "News" else None
        res, _ = self.run_on("/mix", lambda: self.put("#a", "Ann") + self.press("#t") + self.press("#n") + self.press("#r1"), second_fn=second)
        self.assertEqual((res["status"], [s[1] for s in seen]), ("blocked_safety", ["First name", "Terms", "News"]))
        self.assertEqual(self.js("[a.value, t.checked, n.checked, r1.checked]"), ["Ann", True, False, False])

    def test_read_only_does_none(self):
        res, _ = self.run_on("/guard", self.reply, safety_mode_fn=lambda: "read_only")
        self.assertEqual((res["status"], self.values()), ("blocked_safety", ["", False, False, "", False]))

    def test_a_password_in_a_later_one_is_gated_and_not_told(self):
        reply = lambda: '«note!"it is hunter22"»' + self.put("#a", "Ann") + self.put("#p", "hunter22") + self.put("#b", "Oslo")
        logs = []
        with mock.patch.object(L, "_append_live_log", logs.append), mock.patch.object(L, "log_event", lambda *a, **k: logs.append(str(k))):
            res, vlm = self.run_on("/pw", reply, policy=runner.SafetyPolicy.default())
            self.assertEqual((res["status"], res["category"], self.js("[a.value, p.value, b.value]")), ("blocked_safety", "auth", ["Ann", "", ""]))
            self.assertNotIn("hunter22", json.dumps(res) + "".join(logs))
            res, vlm = self.run_on("/pw", reply, policy=runner.SafetyPolicy.default(), allow_categories=["auth"])
        self.assertEqual(self.js("[a.value, p.value, b.value]"), ["Ann", "hunter22", "Oslo"])
        self.assertNotIn("hunter22", json.dumps(res) + "".join(logs) + "".join(vlm.sent))
        self.assertIn("Earlier turn 1: ", vlm.sent[1])
        _, vlm = self.run_on("/pw", lambda: self.put("#a", "Ann") + self.put("#b", "Oslo"))
        self.assertIn("Ann", vlm.sent[1].split("Earlier turn 1: ")[1].split("Goal: ")[0].split('"role": "assistant"')[1])  # else as it was said

    def test_a_counted_step_and_showing_do_one_at_most(self):
        cfg = runner.VLMConfig(live_text_fast_lane=False, live_step_thinking="none")
        for more in ({"step_count": 1}, {"step_count": 3, "max_steps": 1}, {"step_count": 3, "max_steps": 1, "vlm_config": cfg}):
            res, vlm = self.run_on("/mix", *[lambda: self.press("#n") + self.press("#t")] * 2, **more)
            self.assertEqual((self.log().count("click:n"), self.js("t.checked")), (1, False), res)
        spots = []
        res, _ = self.run_on("/mix", lambda: self.press("#n") + self.press("#t"), show_fn=spots.append)
        self.assertEqual((res["status"], len(spots), self.log()), ("shown", 1, []))


KINDS = ("text", "list", "tick", "radio", "date", "email", "number", "area")


def big_form(n):
    """n controls of all kinds in two columns; some lists and boxes open or close others, one field at a time checks what was typed late."""
    out = ["<meta charset=utf-8><title>Big form</title><style>body{margin:0;font:14px sans-serif}form{display:grid;grid-template-columns:1fr 1fr;gap:14px;padding:16px}.f{min-height:52px}input:not([type=checkbox]):not([type=radio]),select,textarea{width:260px;height:26px;display:block}</style><form action='/found' method=get>"]
    want = {}
    for i in range(n):
        kind, name = KINDS[i % len(KINDS)], f"f{i}"
        cap = f"{kind.title()} question {i}"
        if kind == "list":
            want[name], inner = f"Choice {i % 5 + 1}", f"<label>{cap}<select name={name}><option>Pick one{''.join(f'<option>Choice {k}' for k in range(1, 7))}</select></label>"
        elif kind == "tick":
            want[name], inner = "on", f"<label><input type=checkbox name={name}> {cap}</label>"
        elif kind == "radio":
            want[name], inner = "b", f"<label><input type=radio name={name} value=a checked> {cap} no</label><label><input type=radio name={name} value=b> {cap} yes</label>"
        elif kind == "area":
            want[name], inner = f'Line "{i}" «ok», é', f"<label>{cap}<textarea name={name}></textarea></label>"
        else:
            want[name] = {"text": f"Answer {i}, \\ \"q\"", "date": f"2027-05-{i % 28 + 1:02}", "email": f"user{i}@mail.example", "number": str(1000 + i)}[kind]
            inner = f"<label>{cap}<input type={kind} name={name}></label>"
        out.append(f"<div class=f>{inner}</div>")
    return "".join(out) + "<button>Finish the form</button></form>", want


class Filler:
    """Fills in what the prompt lists and it has not done yet, as many a turn as it is allowed to."""

    def __init__(self, want, per_turn):
        self.want, self.per_turn, self.turns = want, per_turn, 0

    def __call__(self, prompt):
        self.turns += 1
        if "/found?" in prompt.split("URL: ")[1].split(" | ")[0]:
            return '«done!"sent"»'
        ui = prompt.split("\nUI: ")[1].split("\n")[0]
        out = []
        for kind, i, yes, x, y, tail in re.findall(r"(\[[^|]*?\])[A-Z][a-z]+ question (\d+)( yes| no|)\((\d+),(\d+)\)([^|]*)", ui):
            value, at = self.want[f"f{i}"], f"{x},{y}"
            if "[list]" in kind:
                if f'="{value}"' not in tail:
                    out.append(f"«select!{re.search(r'[0-9]+', kind)[0]},{json.dumps(value)}»")
            elif "chk" in kind:
                if "off" in kind and yes != " no":
                    out.append(f"«click!{at}»")
            elif '="' not in tail:
                out.append(f"«click_type!{at},{json.dumps(value, ensure_ascii=False)}»")
        if out:
            return "".join(out[:self.per_turn])
        if "Offscreen: " in prompt and "question" in prompt.split("Offscreen: ")[1] and " px down" not in prompt and not self.at_end(prompt):
            return "«scroll!down,4»"
        at = re.search(r"Finish the form\((\d+,\d+)\)", ui)
        return f"«click!{at[1]}»" if at else "«wait!0.5»"

    @staticmethod
    def at_end(prompt):
        at, end = map(int, re.search(r"scrolled (\d+) of (\d+)", prompt).groups())
        return at >= end - 2


class BigForm(Chained):
    def fill(self, n=40, per_turn=6, delay=0.0):
        page, want = big_form(n)
        H.PAGES["/big"] = page
        self.open("/big")
        filler = Filler(want, per_turn)
        vlm = Model(*[filler] * 200, delay=delay)
        began = time.monotonic()
        res = L.run_live_cdp_goal("fill in the form and send it", {"ws_url": self.ws, "url": self.base + "/big", "title": "T"}, vlm_client=vlm, isolated=True, max_steps=120)
        took = time.monotonic() - began
        got = self.js("Object.fromEntries(new URLSearchParams(location.search))")
        return {"res": res, "took": took, "turns": filler.turns, "prompts": vlm.prompts, "right": sum(got.get(k, "").replace("\r\n", "\n") == v for k, v in want.items()), "got": got, "want": want}

    def test_forty_fields_all_right(self):
        r = self.fill()
        self.assertEqual((r["res"]["status"], r["right"]), ("done", 40), {k: (r["got"].get(k), v) for k, v in r["want"].items() if r["got"].get(k) != v})
        self.assertEqual(sum("chain" in s and s["result"]["changed"] is False for s in r["res"]["steps"]), 0)
        self.assertNotIn("NO_CHANGE", "".join(p.split("PrevResult: ")[-1].split("\n")[0] for p in r["prompts"]))
        self.assertLess(r["turns"], 22)


if __name__ == "__main__":
    unittest.main()
