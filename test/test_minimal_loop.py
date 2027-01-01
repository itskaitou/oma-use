"""The plain loop: counted steps stop exactly there, notes last, thinking is for tasks, the driven tab is in front."""
import isolate  # noqa: F401  first: keeps logs out of ~/.local/state
import base64
import json
import os
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "lib"))
import oma_use_cdp_live as L  # noqa: E402
import oma_use_recorder as R  # noqa: E402
import oma_use_voice as voice  # noqa: E402
import oma_use_world as W  # noqa: E402
import test_harness_steps as H  # noqa: E402
from oma_use_runner import VLMConfig, load_vlm_config  # noqa: E402
from test_harness_steps import DONE, click  # noqa: E402
from test_understand import CLICK, TAB, FakeCdp, ScriptVlm, serve  # noqa: E402

BTN = "position:absolute;width:60px;height:40px;"
H.PAGES.update({
    "/guests": f"""<title>Guests</title><button aria-label="Fewer adults" style="{BTN}left:20px;top:20px" onclick="a.textContent--">-</button>
<button aria-label="More adults" style="{BTN}left:120px;top:20px" onclick="a.textContent++">+</button>
<button aria-label="Fewer children" style="{BTN}left:20px;top:80px" onclick="c.textContent--">-</button>
<button style="{BTN}left:220px;top:20px">+</button><button style="{BTN}left:220px;top:80px">+</button>
<p style="position:absolute;top:140px">Adults <b id=a>2</b> Children <b id=c>2</b></p><p id=t style="position:absolute;top:200px">0 s</p>
<script>let k=0;setInterval(()=>t.textContent=(++k)+' s',30)</script>""",
    "/canvas": f"""<title>Map</title><button style="{BTN}left:20px;top:20px" onclick="n++;setTimeout(()=>m.getContext('2d').fillRect(0,0,700,400),50)">Zoom</button>
<canvas id=m width=700 height=400 style="position:absolute;top:80px"></canvas><script>var n=0</script>""",
    "/cover": f"""<title>Cover</title><button id=b style="{BTN}left:20px;top:80px;width:200px" onclick="n++">Read more</button><script>var n=0</script>""",
    "/tick": f"<title>Tick</title><label style='{BTN}left:20px;top:80px;width:200px'><input id=k type=checkbox>Dark mode</label>",
})


def plus(prompt):
    return {"action": "click", "x": 150, "y": 40, "why": "add"}


class Counted(H.Browser):
    def test_it_stops_after_exactly_that_many(self):
        for n in (1, 2, 3):
            res, vlm = self.go("Add adults", plus, path="/guests", step_count=n)
            self.assertEqual((res["status"], res["ended_by"], self.js("a.textContent"), len(vlm.prompts)), ("done", "step_count", str(2 + n), n), res)

    def test_a_wrong_no_from_the_check_neither_overshoots_nor_falls_short(self):
        for n in (1, 2, 3):
            asked = []
            res, _ = self.go("More guests", plus, path="/guests", step_count=n, says={"carried_out": lambda *a: asked.append(a) and False}, max_steps=9)
            self.assertEqual({a[-1] for a in asked}, {n})
            self.assertLessEqual(int(self.js("a.textContent")), 2 + n)
            self.assertEqual(res["status"], "done")

    def test_the_check_is_told_how_often(self):
        with mock.patch.object(L.LiveCuaVlmClient, "_post_chat", side_effect=lambda b: (seen.append(b["messages"][0]["content"]), ({"choices": [{"message": {"content": '{"carried_out":true}'}}]}, 1.0))[1]):
            seen = []
            vlm = L.LiveCuaVlmClient("http://127.0.0.1:9", "m")
            self.assertTrue(vlm.carried_out("Add two more adults", "clicked +", 2))
            self.assertTrue(vlm.carried_out("Next", "clicked >"))
        self.assertIn("done 2 times", seen[0])
        self.assertNotIn("times", seen[1])

    def test_back_twice_and_scroll_twice(self):
        for path in ("/a", "/b"):
            self.open(path)
        res, _ = self.go("Go back twice", {"action": "back"}, path="/issues", step_count=2)
        self.assertEqual((res["status"], self.js("location.pathname")), ("done", "/a"))
        self.go("Scroll down twice", {"action": "scroll", "direction": "down"}, path="/long", step_count=2)
        self.still()
        self.assertEqual(self.js("scrollY"), 1200)

    def test_a_change_only_the_picture_shows_counts_and_is_told(self):
        res, vlm = self.go("Zoom", {**click(40), "x": 50}, path="/canvas", step_count=1)
        self.assertEqual((res["status"], self.js("n")), ("done", 1))
        _, vlm = self.go("Zoom, then look", {**click(40), "x": 50}, DONE, path="/canvas")
        self.assertIn("PrevResult: clicked Zoom changed: the picture", vlm.prompts[1])

    def test_a_tick_is_seen_at_once(self):
        t0 = time.monotonic()
        res, _ = self.go("Turn on dark mode", click(100), path="/tick", step_count=1)
        self.assertEqual((res["status"], self.js("k.checked")), ("done", True))
        self.assertLess(time.monotonic() - t0, 1.4)

    def test_a_running_clock_is_not_an_effect(self):
        self.open("/guests")
        self.js("document.querySelectorAll('button').forEach((b) => b.onclick = null)")
        res, vlm = self.go("Add one", lambda p: time.sleep(0.15) or plus(p), path="", step_count=1)
        self.assertEqual((res["ok"], res["status"]), (False, "no_change"), res)


class MovesOnItsOwn(unittest.TestCase):
    """What differs between the picture and the press was not done by that press: a clock, or the press before showing late."""

    def changed(self, press, meanwhile, turns=5):
        """Which clicks counted as having an effect. `press(cdp, n)` is what click n does, `meanwhile(cdp, n)` what happens while the model thinks."""
        class Page(FakeCdp):
            left, clock, note = 30, 100, ""

            def page_text(self):
                return ["Aim", f"Remaining{self.left}", f"{self.clock} s", self.note]

            def quick_sig(self):
                return (self.url, 0, 0, 0)

            def load_state(self):
                return (self.url, False, 1)

            def dispatch_click(self, *a, **k):
                super().dispatch_click(*a, **k)
                press(self, len(self.at))

        cdp = Page()

        class Vlm(ScriptVlm):
            def next_action(self, **k):
                meanwhile(cdp, len(self.prompts) + 1)
                return super().next_action(**k)

        with mock.patch.object(L, "EFFECT_S", 0.2):
            res = L.run_live_cdp_goal("Hit the targets", TAB, vlm_client=Vlm(*[{**CLICK, "x": 100 + 90 * n} for n in range(turns)]), cdp_client=cdp, max_steps=turns)
        return [s["result"]["changed"] for s in res["steps"]]

    def test_one_late_effect_does_not_hide_the_later_ones(self):
        def press(cdp, n):
            if n == 1:
                cdp.note = "Hit"  # this shows at once, the count only after the next picture
            else:
                cdp.left -= 1

        def meanwhile(cdp, n):
            if n == 2:
                cdp.left -= 1

        self.assertEqual(self.changed(press, meanwhile), [True, False, True, True, True])

    def test_a_clock_is_no_effect_from_the_first_turn_on(self):
        def tick(cdp, n):
            cdp.clock -= 1

        self.assertEqual(self.changed(tick, tick), [False] * 5)

    def test_a_clock_seen_twice_in_a_row_is_known_for_good(self):
        def tick(cdp, n):
            cdp.clock -= 1

        self.assertEqual(self.changed(tick, lambda cdp, n: tick(cdp, n) if n <= 2 else None), [False] * 5)


class Seeing(H.Browser):
    def test_signs_are_named_by_what_they_do_and_twins_are_both_listed(self):
        self.open("/guests")
        names = [v["name"] for v in self.cdp.page_map()["visible"]]
        self.assertEqual(names, ["Fewer adults", "More adults", "Fewer children", "+", "+"])
        self.assertEqual(self.cdp.action_target(150, 40)["name"], "More adults")

    def test_something_that_slid_over_a_listed_control_is_not_clicked(self):
        def cover(prompt):
            self.js("b.textContent = 'Accept cookies'")
            return {**click(100), "x": 120}
        res, vlm = self.go("read on", cover, DONE, path="/cover")
        self.assertEqual(self.js("n"), 0)
        self.assertIn("ABORTED_STALE_CLICK", vlm.prompts[1])
        self.go("read on", {**click(100), "x": 120}, DONE, path="/cover")
        self.assertEqual(self.js("n"), 1)

    def test_the_driven_tab_is_brought_to_the_front_and_only_at_the_start(self):
        calls, real = [], L.CdpPageClient.call

        def call(cdp, method, *a, **k):
            calls.append(method)
            return real(cdp, method, *a, **k)
        with mock.patch.object(L.CdpPageClient, "call", call):
            self.go("press", click(100), DONE)
        self.assertEqual(calls.count("Page.bringToFront"), 1)
        self.assertLess(calls.index("Page.bringToFront"), calls.index("Input.dispatchMouseEvent"))

    def test_a_tab_that_got_behind_before_the_run_is_driven_in_front(self):
        import urllib.request
        new = urllib.request.Request(f"http://{self.ws.split('/')[2]}/json/new?{self.base}/a", method="PUT")
        other = json.load(urllib.request.urlopen(new, timeout=5))["id"]
        self.addCleanup(lambda: self.cdp.call("Target.closeTarget", {"targetId": other}))
        self.wait("document.visibilityState === 'hidden'")
        res, _ = self.go("press", click(160), DONE, path="")
        self.assertEqual((res["status"], self.js("n"), self.cdp.is_hidden()), ("done", 1, False), res)


class Listing(H.Browser):
    def test_the_parts_of_a_long_page_are_told_and_a_jump_is_seen_where_it_ends(self):
        self.js("document.documentElement.style.scrollBehavior='smooth'; document.body.innerHTML = '<h1>Pie</h1><a id=j href=\"#d\" style=\"position:absolute;left:20px;top:80px;width:200px;height:40px\">Jump</a>'"
                " + '<div style=\"height:5000px\"></div><h2 id=d>Directions</h2><div style=\"height:3000px\"></div><h2>Reviews</h2>'")
        self.addCleanup(self.open, "/")
        _, vlm = self.go("find the directions", click(100), DONE, path="")
        self.assertRegex(vlm.prompts[0], r"(?m)^Headings off the picture: Directions \(\d+ px down\) \| Reviews \(\d+ px down\)$")
        self.assertRegex(vlm.prompts[1], r"(?m)^Headings off the picture: Pie \(\d+ px up\) \| Reviews \(\d+ px down\)$")
        self.assertIn(time.strftime("Today: %A"), vlm.prompts[0])
        self.js("scrollTo({top: 0, behavior: 'instant'})")
        to = [{"action": "scroll", "to": name} for name in ("Directions", "Reviews", "directions", "Nowhere")]
        res, vlm = self.go("compare the directions", *to, DONE, path="")
        self.assertEqual([st["result"]["changed"] for st in res["steps"]], [True, True, True, False])
        self.assertIn("scrolled down to 'Directions', ", vlm.prompts[1])
        self.assertNotIn("Directions (", vlm.prompts[3].split("Headings off the picture: ")[1].split("\n")[0])
        self.js("document.body.insertAdjacentHTML('beforeend', Array.from({length: 9}, (_, i) => `<h3>Part ${i}</h3>`).join('') + '<div style=\"height:2000px\"></div>'); scrollTo({top: 99999, behavior: 'instant'})")
        above = [h["name"] for h in self.cdp.page_map()["sections"]]
        self.assertEqual((above[0], above[-1], len(above)), ("Pie", "Part 8", 6))  # the title of the page stays within reach
        self.js("scrollTo({top: 0, behavior: 'instant'})")
        _, vlm = self.go("find the directions", click(100), DONE, path="")
        self.assertEqual(int(vlm.prompts[1].split("scrolled ")[1].split()[0]), self.js("Math.round(scrollY)"))

    def test_filters_and_days_deep_in_a_page_are_all_listed_with_a_name(self):
        nav = "".join(f"<a href='#{i}' style='display:inline-block;width:60px'>Nav {i}</a>" for i in range(40))
        rows = "".join(f"<div><span><input type=checkbox id=r{i}></span> <a href='#f{i}'>Age {i} years</a></div>" for i in range(5))
        days = "".join(f"<span role=checkbox aria-checked=false aria-label='{d} {m} 2027' style='display:inline-block;width:30px;height:20px'>{d}</span>" for m in ("January", "February") for d in range(1, 21))
        self.js(f"document.body.style.margin='0'; document.body.innerHTML = {nav + rows + days!r}")
        self.addCleanup(self.open, "/")
        seen = [(v["role"], v["name"]) for v in self.cdp.page_map()["visible"]]
        for want in [("chk_off", f"Age {i} years") for i in range(5)] + [("chk_off", "20 January 2027"), ("chk_off", "20 February 2027"), ("link", "Nav 39")]:
            self.assertIn(want, seen)


class Notes(unittest.TestCase):
    def run_goal(self, *acts, **kw):
        vlm = ScriptVlm(*acts)
        res = L.run_live_cdp_goal("Compare", TAB, vlm_client=vlm, cdp_client=FakeCdp(), **{"max_steps": 16, **kw})
        return res, vlm

    def test_a_note_outlives_the_steps_shown(self):
        noted = {**CLICK, "note": "Lake House: 4.7 stars, $120"}
        res, vlm = self.run_goal(noted, *[CLICK] * 11, {"action": "done", "summary": "ok"})
        last = vlm.prompts[-1]
        self.assertIn("Your notes:\n- Lake House: 4.7 stars, $120\n", last)
        self.assertEqual(last.count("Lake House"), 1)
        self.assertNotIn("\n1. click", last)
        self.assertEqual(last.count("\n12. click"), 1)
        self.assertNotIn("Your notes", vlm.prompts[0])

    def test_the_last_turn_asks_for_what_was_found(self):
        _, vlm = self.run_goal(CLICK, max_steps=3)
        self.assertEqual(["LAST turn" in p for p in vlm.prompts], [False, False, True])
        _, vlm = self.run_goal(CLICK, step_count=1)
        self.assertNotIn("LAST turn", "".join(vlm.prompts))

    def test_they_are_bounded_cleaned_and_kept_once(self):
        notes = []
        for text in ("a", "a", "", None, "  a "):
            L._take_note(notes, text)
        self.assertEqual(notes, ["a"])
        for i in range(60):
            L._take_note(notes, f"fact {i} " + "x" * 500)
        self.assertLessEqual(sum(map(len, notes)), 2400)
        self.assertLessEqual(max(map(len, notes)), L.NOTE_MAX)
        self.assertTrue(notes[-1].startswith("fact 59"))

    def test_secrets_go_and_facts_stay(self):
        for bad in ("password: hunter22", "card 4111 1111 1111 1111", "4111111111111111", "key sk-abcdefghijklmnop1234", "a1b2c3d4e5f6a7b8c9d0e1f2a3b4c5d6"):
            self.assertIn("<secret>", W.scrub_secrets(bad), bad)
            self.assertNotIn(bad.split()[-1], W.scrub_secrets(bad))
        for good in ("arXiv 2412.01234", "phone +1 (206) 555-0142", "Qwen4-35B-A3B-Instruct-2507", "see https://example.com/a?p=2", "12,500,000 people", "2027-01-22 to 2027-01-25"):
            self.assertEqual(W.scrub_secrets(good), good)

    def test_a_note_beside_a_password_is_not_logged(self):
        page = FakeCdp()
        page.action_target = lambda *a, **k: {"name": "", "role": "password"}
        said = {"action": "click_type", "x": 9, "y": 9, "text": "hunter22", "note": "used hunter22", "why": "type hunter22", "_raw_vlm": "hunter22"}
        rec = mock.Mock()
        rec.begin_run.return_value = 1
        res = L.run_live_cdp_goal("Log in", TAB, vlm_client=ScriptVlm(said, {"action": "done", "summary": "ok"}), cdp_client=page, recorder=rec, allow_categories=["auth"], max_steps=3)
        self.assertEqual(res["status"], "done")
        self.assertNotIn("hunter22", repr(rec.mock_calls) + repr(res))


class Thinking(unittest.TestCase):
    def bodies(self, *replies, effort="low", max_tokens=224):
        seen, left = [], list(replies)

        def chat(client, body):
            seen.append(json.loads(json.dumps(body)))
            got = left.pop(0)
            if isinstance(got, Exception):
                raise got
            text, why = got if isinstance(got, tuple) else (got, "stop")
            return {"choices": [{"message": {"content": text}, "finish_reason": why}]}, 1.0
        with mock.patch.object(L.LiveCuaVlmClient, "_post_chat", chat), mock.patch.object(L.LiveCuaVlmClient, "_no_effort", set()), mock.patch.object(L.LiveCuaVlmClient, "_no_reasoning_off", set()):
            vlm = L.LiveCuaVlmClient("http://127.0.0.1:9", "m", max_tokens=max_tokens, reasoning_effort=effort)
            out = [vlm.next_action("Goal", b"x", 800, 600) for _ in range(len(replies) - sum(isinstance(r, Exception) or r == "" or isinstance(r, tuple) for r in replies))]
        return seen, out

    OK = '{"action":"back"}'

    def test_what_is_sent(self):
        seen, _ = self.bodies(self.OK)
        self.assertEqual((seen[0]["reasoning"], seen[0]["temperature"]), ({"effort": "low"}, 0.0))
        self.assertEqual((seen[0]["reasoning_effort"], seen[0]["chat_template_kwargs"]), ("low", {"enable_thinking": True, "reasoning_effort": "low"}))
        self.assertGreaterEqual(seen[0]["max_tokens"], 2400)
        seen, _ = self.bodies(self.OK, effort="none")
        self.assertEqual((seen[0].get("reasoning_effort"), seen[0]["chat_template_kwargs"], seen[0].get("reasoning"), seen[0]["max_tokens"]), (None, {"enable_thinking": False}, {"enabled": False}, 224))

    def test_a_server_that_refuses_the_effort_is_asked_without_it_from_then_on(self):
        seen, out = self.bodies(RuntimeError("HTTP 400: reasoning_effort"), self.OK, self.OK)
        self.assertEqual([b.get("reasoning_effort") for b in seen], ["low", None, None])
        self.assertEqual([b.get("reasoning") for b in seen], [{"effort": "low"}, None, None])
        self.assertEqual(seen[2]["chat_template_kwargs"], {"enable_thinking": True})
        self.assertEqual([a["action"] for a in out], ["back", "back"])
        with self.assertRaises(RuntimeError):
            self.bodies(RuntimeError("HTTP 503: busy"), self.OK, self.OK)

    def test_a_server_that_refuses_reasoning_off_is_asked_without_it_from_then_on(self):
        seen, out = self.bodies(RuntimeError("HTTP 400: reasoning"), self.OK, self.OK, effort="none")
        self.assertEqual([b.get("reasoning") for b in seen], [{"enabled": False}, None, None])
        self.assertEqual(seen[2]["chat_template_kwargs"], {"enable_thinking": False})
        self.assertEqual([a["action"] for a in out], ["back", "back"])

    def test_the_same_when_streamed(self):
        for effort, asked, off in (("high", {"effort": "high"}, "_no_effort"), ("none", {"enabled": False}, "_no_reasoning_off")):
            seen = []

            def stream(client, body, on_delta=None):
                seen.append(body)
                if "reasoning" in body:
                    raise RuntimeError("HTTP 422: unknown field")
                return self.OK, "stop", 1.0, 1.0
            with mock.patch.object(L.LiveCuaVlmClient, "_post_chat_stream", stream), mock.patch.object(L.LiveCuaVlmClient, off, set()):
                vlm = L.LiveCuaVlmClient("http://127.0.0.1:9", "m", reasoning_effort=effort, stream=True)
                got = [vlm.next_action("Goal", b"x", 800, 600, temperature=0.6)["action"] for _ in range(2)]
            self.assertEqual((got, [b.get("reasoning") for b in seen], [b["temperature"] for b in seen]), (["back", "back"], [asked, None, None], [0.6] * 3))

    def test_thoughts_without_an_answer_are_asked_again_without_thinking(self):
        seen, out = self.bodies(("", "length"), self.OK)
        self.assertEqual((out[0]["action"], seen[1]["chat_template_kwargs"], seen[1].get("reasoning_effort"), seen[1].get("reasoning")), ("back", {"enable_thinking": False}, None, {"enabled": False}))

    def test_tasks_think_and_counted_steps_do_not(self):
        made = []

        class Client(L.LiveCuaVlmClient):
            def __init__(self, **kw):
                made.append(kw["reasoning_effort"])
                raise RuntimeError("seen")
        with tempfile.TemporaryDirectory() as td:
            path = os.path.join(td, "c.toml")
            for toml, extra, want in (("", {}, ["low", "none", "none"]), ('[live]\nthinking = "off"\nstep_thinking = "low"\n', {}, ["none", "low", "low"]),
                                      ('[live]\nthinking = "loud"\n', {}, ["low", "none", "none"]), ("live = 3\n", {"OMA_USE_LIVE_THINKING": "high"}, ["high", "none", "none"])):
                with open(path, "w", encoding="utf-8") as fh:
                    fh.write(toml)
                made.clear()
                with mock.patch.dict(os.environ, {"OMA_USE_CONFIG": path, "OMA_USE_LIVE_VLM_URL": "http://127.0.0.1:9", "OMA_USE_LIVE_VLM_MODEL": "m", **extra}), \
                        mock.patch.object(L, "LiveCuaVlmClient", Client):
                    for n in (0, 1, 3):
                        with self.assertRaises((RuntimeError, TypeError)):
                            L.run_live_cdp_goal("x", TAB, cdp_client=FakeCdp(), step_count=n)
                    load_vlm_config(path)
                self.assertEqual(made, want, toml)

    def test_a_stop_does_not_wait_for_a_model_that_is_thinking(self):
        asked, stop = threading.Event(), threading.Event()

        def slow(path, body):
            asked.set()
            time.sleep(1.5)
            return 200, "application/json", b"{}"
        with serve(slow) as port:
            out = {}

            def go():
                out["res"] = L.run_live_cdp_goal("g", TAB, cdp_client=FakeCdp(), cancel_event=stop, live_vlm_url=f"http://127.0.0.1:{port}/v1", live_vlm_model="m")
            t = threading.Thread(target=go)
            t.start()
            self.assertTrue(asked.wait(3))
            t0 = time.monotonic()
            stop.set()
            t.join(3)
            self.assertLess(time.monotonic() - t0, 0.5)
        self.assertEqual(out["res"]["status"], "preempted")


def texts_and_pictures(message):
    parts = message["content"] if isinstance(message["content"], list) else [{"type": "text", "text": message["content"]}]
    return "".join(p.get("text", "") for p in parts), sum(p["type"] == "image_url" for p in parts)


class Remembering(unittest.TestCase):
    """Earlier turns go along as a conversation: ten of them, two with their picture, none with a secret."""

    PAST = [{"role": "user", "content": [{"type": "text", "text": "Earlier turn 1"}]}, {"role": "assistant", "content": "\u00abback!\u00bb"}]

    def ask(self, *replies, **kw):
        seen, left = [], list(replies)

        def chat(client, body):
            seen.append(json.loads(json.dumps(body)))
            got = left.pop(0)
            if isinstance(got, Exception):
                raise got
            return {"choices": [{"message": {"content": got}, "finish_reason": "stop"}]}, 1.0
        with mock.patch.object(L.LiveCuaVlmClient, "_post_chat", chat), mock.patch.object(L.LiveCuaVlmClient, "_no_history", set()), \
                mock.patch.object(L.LiveCuaVlmClient, "_no_reasoning_off", {("http://127.0.0.1:9", "m")}):
            vlm = L.LiveCuaVlmClient("http://127.0.0.1:9", "m")
            out = [vlm.next_action("Now", b"x", 800, 600, **kw) for _ in range(len([r for r in replies if r == Thinking.OK]))]
        return seen, out

    def test_it_goes_between_the_rules_and_this_turn_and_is_never_changed(self):
        past = json.loads(json.dumps(self.PAST))
        seen, _ = self.ask("hm", Thinking.OK, history=past, temperature=0.6)
        self.assertEqual([m["role"] for m in seen[0]["messages"]], ["system", "user", "assistant", "user"])
        self.assertEqual(seen[0]["messages"][1:3], self.PAST)
        self.assertEqual([m["role"] for m in seen[1]["messages"][4:]], ["assistant", "user"])  # the retry
        self.assertEqual([b["temperature"] for b in seen], [0.6, 0.6])
        self.assertEqual(past, self.PAST)
        seen, _ = self.ask(Thinking.OK)
        self.assertEqual(([m["role"] for m in seen[0]["messages"]], seen[0]["temperature"]), (["system", "user"], 0.0))

    def test_a_server_that_refuses_it_is_asked_without_it_from_then_on(self):
        seen, out = self.ask(RuntimeError("HTTP 400: at most 1 image"), Thinking.OK, Thinking.OK, history=self.PAST)
        self.assertEqual(([len(b["messages"]) for b in seen], len(out)), ([4, 2, 2], 2))
        for exc in ("HTTP 401: key", "HTTP 429: slow down", "HTTP 503: busy"):
            with self.assertRaises(RuntimeError):
                self.ask(RuntimeError(exc), Thinking.OK, history=self.PAST)

    def run_with(self, replies, secret=lambda x: False, page=None, **cfg):
        """The bodies of one run on a page where nothing has an effect; secret(x): whether the field at x holds a password."""
        cdp, seen, left = page or FakeCdp(), [], list(replies)
        cdp.action_target = lambda x=None, y=None, el_id=None: {"name": f"Field {x}", "role": "password" if secret(x) else "input"}
        cdp.shots, cdp.page_text = 0, lambda: ["Form"]

        def shot(max_width=1024, quality=70):
            cdp.shots += 1
            return b"\xff\xd8" + b"%03d" % cdp.shots + b"\xff\xd9", 800, 600
        cdp.screenshot_jpeg = shot

        def chat(client, body):
            if body["messages"][0]["role"] != "system":  # whether it is really done
                return {"choices": [{"message": {"content": '{"asked":"none","missing":"none"}'}}]}, 1.0
            seen.append(json.loads(json.dumps(body)))
            return {"choices": [{"message": {"content": left.pop(0)}, "finish_reason": "stop"}]}, 1.0
        conf = VLMConfig(base_url="http://127.0.0.1:9", model="m", live_thinking="none", live_stream_actions=False, **cfg)
        with mock.patch.object(L.LiveCuaVlmClient, "_post_chat", chat), mock.patch.multiple(L, EFFECT_S=0.01, LINK_WAIT_S=0.01, SLOW_EFFECT_S=0.01):
            res = L.run_live_cdp_goal("Fill it in", TAB, cdp_client=cdp, vlm_config=conf, max_steps=len(replies), allow_categories=["auth"])
        self.assertEqual(res["status"], "done", res)
        return seen

    def test_a_long_run_keeps_history_turns_and_two_pictures(self):
        n = L.HISTORY_TURNS + 10
        seen = self.run_with([f"\u00abclick!{20 * i},500\u00bb" for i in range(1, n)] + ['\u00abdone!"ok"\u00bb'])
        self.assertEqual(len(seen), n)
        for turn, body in enumerate(seen, 1):
            system, *past, now = body["messages"]
            kept = min(turn - 1, L.HISTORY_TURNS)
            self.assertEqual([m["role"] for m in past], ["user", "assistant"] * kept)
            users = [texts_and_pictures(m) for m in past[::2]]
            self.assertEqual([p for _, p in users], [0] * (kept - min(kept, 2)) + [1] * min(kept, 2), turn)
            self.assertEqual([t.split(":")[0] for t, _ in users], [f"Earlier turn {i}" for i in range(turn - kept, turn)])
            self.assertEqual([m["content"] for m in past[1::2]], [f"\u00abclick!{20 * i},500\u00bb" for i in range(turn - kept, turn)])
            self.assertEqual(texts_and_pictures(now)[1], 1)
            self.assertRegex(texts_and_pictures(now)[0], rf"\nTurn {turn} of {n} \| Elapsed: \d+\.\ds \| Today: ")
        self.assertRegex(users[0][0], rf"^Earlier turn {n - L.HISTORY_TURNS}: https://example\.com/ \| Example \| outcome: clicked .*NO_CHANGE$")
        shots = [base64.b64decode(p["image_url"]["url"].split(",")[1])[2:5] for m in seen[-1]["messages"][1:] if isinstance(m["content"], list)
                 for p in m["content"] if p["type"] == "image_url"]
        self.assertEqual(shots, [f"{i:03d}".encode() for i in range(n - 2, n + 1)])

    def test_a_zoom_takes_the_place_of_a_picture(self):
        page = FakeCdp()
        page.zoom_jpeg = lambda x, y: b"zoom"
        seen = self.run_with(["\u00abclick!100,500\u00bb", "\u00abclick!200,500\u00bb", "\u00abzoom!300,500\u00bb", '\u00abdone!"ok"\u00bb'], page=page)
        self.assertEqual([[texts_and_pictures(m)[1] for m in b["messages"] if m["role"] == "user"] for b in seen], [[1], [1, 1], [1, 1, 1], [0, 0, 1, 2]])

    def test_typed_passwords_stay_out_and_other_text_stays_in(self):
        key = "sk-abcdefghijklmnop1234"
        for compact, first in ((True, '\u00abnote!"it is hunter22"\u00bb\u00abclick_type!500,500,"hunter22"\u00bb'),
                               (True, '\u00abclick_type!100,500,"Ann"\u00bb\u00abclick_type!500,500,"hunter22"\u00bb'),
                               (False, '{"action":"click_type","x":500,"y":500,"text":"hunter22","note":"hunter22","why":"hunter22"}')):
            seen = self.run_with([first, '\u00abclick_type!100,500,"Ann"\u00bb', f'\u00abclick_type!200,500,"{key}"\u00bb', '\u00abdone!"ok"\u00bb'],
                                 secret=lambda x: x is not None and x > 300, live_compact_actions=compact)
            self.assertEqual(len(seen[-1]["messages"]), 8)
            said = json.dumps([b["messages"] for b in seen])
            self.assertNotIn("hunter22", said, first)
            self.assertNotIn(key, json.dumps([b["messages"][1:-1] for b in seen]))
            self.assertEqual(seen[-1]["messages"][4]["content"], '\u00abclick_type!100,500,"Ann"\u00bb')  # nothing it could take for a word to type

    def test_it_can_be_switched_off(self):
        seen = self.run_with(["\u00abclick!100,500\u00bb", "\u00abclick!200,500\u00bb", '\u00abdone!"ok"\u00bb'], live_history=False)
        self.assertEqual([len(b["messages"]) for b in seen], [2, 2, 2])
        for env, want in (({}, True), ({"OMA_USE_LIVE_HISTORY": "0"}, False), ({"OMA_USE_LIVE_HISTORY": "false"}, False), ({"OMA_USE_LIVE_HISTORY": "1"}, True)):
            self.assertIs(load_vlm_config("/nonexistent", env).live_history, want, env)
        with tempfile.TemporaryDirectory() as td:
            path = os.path.join(td, "c.toml")
            with open(path, "w", encoding="utf-8") as fh:
                fh.write("[live]\nhistory = false\n")
            self.assertIs(load_vlm_config(path, {}).live_history, False)
            self.assertIs(load_vlm_config(path, {"OMA_USE_LIVE_HISTORY": "1"}).live_history, True)

    def test_a_run_that_repeats_itself_is_asked_more_freely(self):
        same = "\u00abclick!100,500\u00bb"
        seen = self.run_with([same, same, "\u00abclick!200,500\u00bb", "\u00abclick!300,500\u00bb", '\u00abdone!"ok"\u00bb'])
        self.assertEqual([b["temperature"] for b in seen], [0.0, 0.0, L.LOOP_TEMPERATURE, 0.0, 0.0])
        self.assertEqual(["Repeated NO_CHANGE" in texts_and_pictures(b["messages"][-1])[0] for b in seen], [False, False, True, False, False])

    def test_configured_live_temperature_and_token_headroom(self):
        same = "\u00abclick!100,500\u00bb"
        seen = self.run_with([same, same, "\u00abclick!200,500\u00bb", '\u00abdone!"ok"\u00bb'], live_temperature=0.6)
        self.assertEqual([b["temperature"] for b in seen], [0.6, 0.6, 0.8, 0.6])
        with tempfile.TemporaryDirectory() as td:
            path = os.path.join(td, "c.toml")
            with open(path, "w", encoding="utf-8") as fh:
                fh.write("[vlm]\nlive_max_tokens = 2048\ntemperature = 0.7\n")
            cfg = load_vlm_config(path, {})
            self.assertEqual(cfg.live_max_tokens, 2048)
            self.assertAlmostEqual(cfg.live_temperature, 0.7)
            self.assertAlmostEqual(load_vlm_config(path, {"OMA_USE_LIVE_TEMPERATURE": "1.0"}).live_temperature, 1.0)


class NoFilm(unittest.TestCase):
    """The whole monitor is filmed only when asked for."""

    def test_off_unless_asked_for(self):
        self.assertFalse(R.LiveSessionRecorder(root_dir="/nonexistent").record_video)
        with tempfile.TemporaryDirectory() as td:
            path = os.path.join(td, "c.toml")
            for toml, env, want in (("", {}, False), ("[voice]\nrecord_video = true\n", {}, True), ('[voice]\nrecord_video = "maybe"\n', {}, False),
                                    ("", {"OMA_USE_RECORD_VIDEO": "1"}, True), ("[voice]\nrecord_video = true\n", {"OMA_USE_RECORD_VIDEO": "0"}, False)):
                with open(path, "w", encoding="utf-8") as fh:
                    fh.write(toml)
                with mock.patch.dict(os.environ, env):
                    self.assertIs(voice.load_voice_config(path).record_video, want, (toml, env))

    def test_the_flag_and_the_microphone_loop_pass_it_on(self):
        for args, want in ((["--live"], False), (["--live", "--record-video"], True)):
            made = []
            with mock.patch.object(voice, "load_voice_config", lambda: voice.VoiceConfig()), \
                    mock.patch.object(voice.VoiceController, "run_mic_loop", lambda ctrl, once: made.append(ctrl.cfg.record_video) or 0):
                self.assertEqual(voice.voice_main(args), 0)
            self.assertEqual(made, [want])
        with open(voice.__file__, encoding="utf-8") as fh:
            self.assertIn("LiveSessionRecorder(mic_device=self.cfg.mic_device, record_video=self.cfg.record_video)", fh.read())

    def test_everything_else_is_still_kept(self):
        with tempfile.TemporaryDirectory() as td, mock.patch.object(R.subprocess, "Popen") as popen:
            rec = R.LiveSessionRecorder(root_dir=td)
            rec.start()
            rec.record_utterance(b"RIFF", transcript="next")
            run = rec.begin_run(goal="g", url="u", title="t", model="m")
            rec.record_step(run_id=run, step=1, url="u", vw=10, vh=10, prompt_text="p", raw_vlm="", action={"action": "wait"}, img_bytes=b"x")
            rec.stop()
            popen.assert_not_called()
            for name in ("audio/utt-001.wav", "frames/run-01-step-01-raw.jpg", "trace.jsonl", "summary.json"):
                self.assertTrue(os.path.isfile(os.path.join(rec.session_dir, name)), name)
            self.assertFalse(os.path.exists(rec.video_path))


class ToolCallsMode(unittest.TestCase):
    """Native OpenAI tools=[...] function calling, role=tool history, SSE deltas, fallback, and secret hygiene."""

    def setUp(self):
        L.LiveCuaVlmClient._no_tools.clear()
        L.LiveCuaVlmClient._no_history.clear()
        L.LiveCuaVlmClient._no_reasoning_history.clear()

    def test_config_flag_and_env_override(self):
        with tempfile.TemporaryDirectory() as td:
            path = os.path.join(td, "c.toml")
            with open(path, "w", encoding="utf-8") as fh:
                fh.write("[live]\ntool_calls = true\n")
            self.assertTrue(load_vlm_config(path, {}).live_tool_calls)
            self.assertFalse(load_vlm_config(path, {"OMA_USE_LIVE_TOOL_CALLS": "0"}).live_tool_calls)
            with open(path, "w", encoding="utf-8") as fh:
                fh.write("[live]\ntool_calls = false\n")
            self.assertFalse(load_vlm_config(path, {}).live_tool_calls)
            self.assertTrue(load_vlm_config(path, {"OMA_USE_LIVE_TOOL_CALLS": "1"}).live_tool_calls)

    def test_tool_calls_multi_turn_history_and_password_scrubbing(self):
        seen: list[dict] = []
        replies = iter([
            {"content": "Clicking password field.", "tool_calls": [{"id": "tc_1", "type": "function", "function": {"name": "click_type", "arguments": '{"x":500,"y":500,"text":"hunter22","note":"pw hunter22"}'}}]},
            {"content": "", "tool_calls": [{"id": "tc_2", "type": "function", "function": {"name": "click", "arguments": '{"x":200,"y":500,"note":"token sk-1234567890abcdefghijklmnop"}'}}]},
            {"content": "", "tool_calls": [{"id": "tc_3", "type": "function", "function": {"name": "done", "arguments": '{"summary":"all set"}'}}]},
        ])
        vlm = L.LiveCuaVlmClient("http://fake", "m", compact=True, stream=False, tool_calls=True)
        def _fake_post(body):
            if body["messages"][0]["role"] != "system":
                return {"choices": [{"message": {"content": '{"asked":"none","missing":"none"}'}}]}, 1.0
            seen.append(json.loads(json.dumps(body)))
            return {"choices": [{"message": next(replies), "finish_reason": "tool_calls"}]}, 1.0
        vlm._post_chat = _fake_post
        cdp = FakeCdp()
        cdp.action_target = lambda x=None, y=None, el_id=None: {"name": f"Field {x}", "role": "password" if (x is not None and x > 300) else "input"}
        cfg = VLMConfig(live_compact_actions=True, live_tool_calls=True, live_stream_actions=False, live_history=True, live_max_tokens=1024)
        with mock.patch.multiple(L, EFFECT_S=0.01, LINK_WAIT_S=0.01, SLOW_EFFECT_S=0.01):
            res = L.run_live_cdp_goal("sign in", {"ws_url": "ws://x", "url": cdp.url, "title": "t"},
                                    cdp_client=cdp, vlm_client=vlm, vlm_config=cfg, isolated=True, max_steps=6, allow_categories=["auth"])
        self.assertTrue(res["ok"], res)
        self.assertEqual(len(seen), 3)
        # First turn sends OpenAI tools + tool_choice=auto
        self.assertIn("tools", seen[0])
        self.assertEqual(seen[0]["tool_choice"], "auto")
        self.assertGreaterEqual(len(seen[0]["tools"]), 10)
        # Second turn includes native assistant(tool_calls) + role=tool message, with password redacted
        turn2_msgs = seen[1]["messages"]
        self.assertEqual([m["role"] for m in turn2_msgs], ["system", "user", "assistant", "tool", "user"])
        self.assertEqual(turn2_msgs[2]["tool_calls"][0]["id"], "tc_1")
        self.assertEqual(turn2_msgs[3]["tool_call_id"], "tc_1")
        self.assertNotIn("hunter22", json.dumps(turn2_msgs))
        self.assertIn("<typed>", turn2_msgs[2]["tool_calls"][0]["function"]["arguments"])
        # Third turn scrubs API key inside tool_calls arguments
        turn3_dump = json.dumps(seen[2]["messages"])
        self.assertNotIn("sk-1234567890abcdefghijklmnop", turn3_dump)
        self.assertNotIn("hunter22", turn3_dump)

    def test_unnamed_click_reports_normalized_0_1000_coords(self):
        seen: list[dict] = []
        replies = iter([
            {"content": "", "tool_calls": [{"id": "c1", "type": "function", "function": {"name": "click", "arguments": '{"x":250,"y":500}'}}]},
            {"content": "", "tool_calls": [{"id": "c2", "type": "function", "function": {"name": "done", "arguments": '{"summary":"ok"}'}}]},
        ])
        vlm = L.LiveCuaVlmClient("http://fake-norm", "m", compact=True, stream=False, tool_calls=True)
        def _fake_post(body):
            if body["messages"][0]["role"] != "system":
                return {"choices": [{"message": {"content": '{"asked":"none","missing":"none"}'}}]}, 1.0
            seen.append(json.loads(json.dumps(body)))
            return {"choices": [{"message": next(replies), "finish_reason": "tool_calls"}]}, 1.0
        vlm._post_chat = _fake_post
        cdp = FakeCdp()
        cdp.action_target = lambda x=None, y=None, el_id=None: {"name": "", "role": ""}
        cdp.screenshot_jpeg = lambda max_width=1024, quality=70: (b"\xff\xd8\xff\xd9", 1400, 800)
        cfg = VLMConfig(live_compact_actions=True, live_tool_calls=True, live_stream_actions=False, live_history=True, live_max_tokens=1024)
        with mock.patch.multiple(L, EFFECT_S=0.01, LINK_WAIT_S=0.01, SLOW_EFFECT_S=0.01):
            res = L.run_live_cdp_goal("click blank", {"ws_url": "ws://x", "url": cdp.url, "title": "t"},
                                    cdp_client=cdp, vlm_client=vlm, vlm_config=cfg, isolated=True, max_steps=4)
        self.assertTrue(res["ok"], res)
        # Tool result must report normalized (250,500), never raw viewport pixels (350,400)
        tool_msg = seen[1]["messages"][3]["content"]
        self.assertIn("clicked (250,500)", tool_msg)
        self.assertNotIn("(350,400)", tool_msg)

    def test_go_history_refuses_stepping_back_to_blank_tab(self):
        cdp = L.CdpPageClient("ws://unused")
        evals = []
        cdp.eval_js = lambda expr, timeout=0.8: evals.append(expr)
        # Stepping back from https://app.example to about:blank is refused
        cdp.call = lambda m, p=None, timeout=0.8: {"currentIndex": 1, "entries": [{"url": "about:blank"}, {"url": "https://app.example/"}]}
        self.assertFalse(cdp.go_history(-1))
        self.assertEqual(evals, [])
        # Stepping back from https://app.example/b to https://app.example/a succeeds
        cdp.call = lambda m, p=None, timeout=0.8: {"currentIndex": 1, "entries": [{"url": "https://app.example/a"}, {"url": "https://app.example/b"}]}
        self.assertTrue(cdp.go_history(-1))
        self.assertEqual(evals, ["history.go(-1)"])

    def test_reasoning_history_preserved_scrubbed_omitted_on_password_and_fallback(self):
        seen: list[dict] = []
        replies = iter([
            {"content": "", "reasoning": "Check tab A before typing sk-1234567890abcdefghijklmnop",
             "reasoning_details": [{"type": "reasoning.text", "text": "Check tab A before typing sk-1234567890abcdefghijklmnop", "index": 0}],
             "tool_calls": [{"id": "r1", "type": "function", "function": {"name": "click", "arguments": '{"x":150,"y":500}'}}]},
            {"content": "", "reasoning": "Typing password hunter22 into box",
             "reasoning_details": [{"type": "reasoning.text", "text": "Typing password hunter22 into box", "index": 0}],
             "tool_calls": [{"id": "r2", "type": "function", "function": {"name": "click_type", "arguments": '{"x":500,"y":500,"text":"hunter22"}'}}]},
            {"content": "", "reasoning": "All done now.", "tool_calls": [{"id": "r3", "type": "function", "function": {"name": "done", "arguments": '{"summary":"ok"}'}}]},
        ])
        vlm = L.LiveCuaVlmClient("http://fake-r", "m", compact=True, stream=False, tool_calls=True)
        def _fake_post(body):
            if body["messages"][0]["role"] != "system":
                return {"choices": [{"message": {"content": '{"asked":"none","missing":"none"}'}}]}, 1.0
            seen.append(json.loads(json.dumps(body)))
            return {"choices": [{"message": next(replies), "finish_reason": "tool_calls"}]}, 1.0
        vlm._post_chat = _fake_post
        cdp = FakeCdp()
        cdp.action_target = lambda x=None, y=None, el_id=None: {"name": f"Field {x}", "role": "password" if (x is not None and x > 300) else "input"}
        cfg = VLMConfig(live_compact_actions=True, live_tool_calls=True, live_stream_actions=False, live_history=True, live_max_tokens=1024)
        with mock.patch.multiple(L, EFFECT_S=0.01, LINK_WAIT_S=0.01, SLOW_EFFECT_S=0.01):
            res = L.run_live_cdp_goal("sign in", {"ws_url": "ws://x", "url": cdp.url, "title": "t"},
                                    cdp_client=cdp, vlm_client=vlm, vlm_config=cfg, isolated=True, max_steps=5, allow_categories=["auth"])
        self.assertTrue(res["ok"], res)
        # Turn 2 preserves scrubbed reasoning from Turn 1
        asst1 = seen[1]["messages"][2]
        self.assertIn("Check tab A", asst1["reasoning"])
        self.assertNotIn("sk-1234567890abcdefghijklmnop", json.dumps(asst1))
        self.assertEqual(asst1["reasoning_details"][0]["type"], "reasoning.text")
        # Turn 3 completely omits reasoning from Turn 2 (password turn)
        asst2 = seen[2]["messages"][5]
        self.assertNotIn("reasoning", asst2)
        self.assertNotIn("reasoning_details", asst2)
        self.assertNotIn("hunter22", json.dumps(seen[2]["messages"]))

        # HTTP 400 rejection of reasoning_details falls back cleanly while keeping history
        seen_fb: list[dict] = []
        def _reject_r(body):
            seen_fb.append(json.loads(json.dumps(body)))
            if any("reasoning_details" in m for m in body["messages"]):
                raise RuntimeError("HTTP 400: unsupported reasoning_details")
            return {"choices": [{"message": {"content": "", "tool_calls": [{"id": "c9", "type": "function", "function": {"name": "click", "arguments": '{"x":200,"y":200}'}}]}, "finish_reason": "tool_calls"}]}, 1.0
        vlm2 = L.LiveCuaVlmClient("http://fake-no-r", "m", compact=True, stream=False, tool_calls=True)
        vlm2._post_chat = _reject_r
        hist = [
            {"role": "user", "content": [{"type": "text", "text": "Earlier turn 1"}]},
            {"role": "assistant", "content": "", "tool_calls": [{"id": "c0", "type": "function", "function": {"name": "click", "arguments": '{"x":100,"y":100}'}}], "reasoning_details": [{"type": "reasoning.text", "text": "x"}]},
            {"role": "tool", "tool_call_id": "c0", "content": "ok"},
        ]
        act = vlm2.next_action("Goal", b"IMG", 1000, 1000, history=hist)
        self.assertEqual(act["action"], "click")
        self.assertIn(("http://fake-no-r", "m"), L.LiveCuaVlmClient._no_reasoning_history)
        self.assertEqual(len(seen_fb[-1]["messages"]), 5)  # history kept, only reasoning_details stripped

    def test_snap_to_control_fixes_coordinate_slips_without_breaking_twins(self):
        page = {"visible": [
            {"name": "Add Responders", "x": 1040, "y": 643},
            {"name": "Delete", "x": 300, "y": 200},
            {"name": "Delete", "x": 300, "y": 400},
        ]}
        # Unique match snaps even when y was aspect-ratio-shifted (e.g. *0.71)
        s1 = L._snap_to_control({"action": "click", "x": 1040, "y": 456, "control": "Add Responders"}, page)
        self.assertEqual((s1["x"], s1["y"]), (1040.0, 643.0))
        # Prefixed tag from UI: is stripped cleanly
        s2 = L._snap_to_control({"action": "click", "x": 10, "y": 10, "control": "[active]Add Responders"}, page)
        self.assertEqual((s2["x"], s2["y"]), (1040.0, 643.0))
        # Twin within 45px snaps to the right twin; distant twin does not mis-snap
        s3 = L._snap_to_control({"action": "click", "x": 310, "y": 385, "control": "Delete"}, page)
        self.assertEqual((s3["x"], s3["y"]), (300.0, 400.0))
        s4 = L._snap_to_control({"action": "click", "x": 300, "y": 300, "control": "Delete"}, page)
        self.assertEqual((s4["x"], s4["y"]), (300, 300))

    def test_sse_tool_call_deltas_and_chained_calls(self):
        acc: dict = {}
        L._merge_tool_call_deltas(acc, [{"index": 0, "id": "call_a", "type": "function", "function": {"name": "click_type", "arguments": '{"x":500,'}}])
        L._merge_tool_call_deltas(acc, [{"index": 0, "function": {"arguments": '"y":400,"text":"hello"}'}}])
        L._merge_tool_call_deltas(acc, [{"index": 1, "id": "call_b", "type": "function", "function": {"name": "click", "arguments": '{"x":700,"y":400}'}}])
        tcs = L._finalize_tool_calls(acc)
        pairs = L._tool_calls_to_actions(tcs)
        self.assertEqual(len(pairs), 2)
        self.assertEqual(pairs[0][1]["action"], "click_type")
        self.assertEqual(pairs[0][1]["text"], "hello")
        self.assertEqual(pairs[1][1]["action"], "click")

    def test_retry_on_plain_text_and_fallback_on_http_400(self):
        # 1) Plain text reply triggers retry with tool_choice=required
        seen: list[dict] = []
        replies = iter([
            {"choices": [{"message": {"content": "I should click the button."}, "finish_reason": "stop"}]},
            {"choices": [{"message": {"content": "", "tool_calls": [{"id": "c1", "type": "function", "function": {"name": "click", "arguments": '{"x":500,"y":400}'}}]}, "finish_reason": "tool_calls"}]},
        ])
        vlm = L.LiveCuaVlmClient("http://fake-retry", "m", compact=True, stream=False, tool_calls=True)
        vlm._post_chat = lambda body: (seen.append(body) or next(replies), 1.0)
        act = vlm.next_action("Goal: click", b"IMG", 1000, 1000)
        self.assertEqual(act["action"], "click")
        self.assertEqual(seen[1]["tool_choice"], "required")

        # 2) Server rejecting tools with HTTP 400 falls back to compact mode and remembers _no_tools
        seen2: list[dict] = []
        def _reject_tools(body):
            seen2.append(body)
            if "tools" in body:
                raise RuntimeError("HTTP 400: tools unsupported")
            return {"choices": [{"message": {"content": "\u00abclick!500,400\u00bb"}, "finish_reason": "stop"}]}, 1.0
        vlm2 = L.LiveCuaVlmClient("http://fake-notools", "m", compact=True, stream=False, tool_calls=True)
        vlm2._post_chat = _reject_tools
        act2 = vlm2.next_action("Goal: click", b"IMG", 1000, 1000)
        self.assertEqual(act2["action"], "click")
        self.assertIn(("http://fake-notools", "m"), L.LiveCuaVlmClient._no_tools)
        self.assertNotIn("tools", seen2[-1])


class ScreenshotRetry(unittest.TestCase):
    def test_transient_timeout_retries_once_with_longer_timeout(self):
        client = L.CdpPageClient("ws://127.0.0.1:9/devtools/page/fake")
        calls: list[tuple[str, float | None]] = []
        tiny_jpg = base64.b64encode(b"\xff\xd8\xff\xd9").decode("ascii")

        def fake_call(method, params=None, timeout=None, session=""):
            calls.append((method, timeout))
            if len(calls) == 1:
                raise L._NoAnswer("CDP call timed out: Page.captureScreenshot")
            return {"data": tiny_jpg}

        client.call = fake_call
        raw, vw, vh = client.screenshot_jpeg(max_width=1024, quality=75)
        self.assertEqual(raw, b"\xff\xd8\xff\xd9")
        self.assertEqual(calls, [("Page.captureScreenshot", 4.0), ("Page.captureScreenshot", 6.0)])

    def test_double_timeout_escalates_cleanly(self):
        client = L.CdpPageClient("ws://127.0.0.1:9/devtools/page/fake")
        calls: list[float | None] = []

        def fake_call(method, params=None, timeout=None, session=""):
            calls.append(timeout)
            raise L._NoAnswer("CDP call timed out: Page.captureScreenshot")

        client.call = fake_call
        with self.assertRaises(L._NoAnswer):
            client.screenshot_jpeg()
        self.assertEqual(calls, [4.0, 6.0])

    def test_gate_stop_aborts_before_retry(self):
        client = L.CdpPageClient("ws://127.0.0.1:9/devtools/page/fake")
        calls: list[float | None] = []

        def fake_call(method, params=None, timeout=None, session=""):
            calls.append(timeout)
            raise L._NoAnswer("CDP call timed out: Page.captureScreenshot")

        def stop_gate():
            raise L._Stopped("user cancelled")

        client.call = fake_call
        client.gate = stop_gate
        with self.assertRaises(L._Stopped):
            client.screenshot_jpeg()
        self.assertEqual(calls, [4.0])


if __name__ == "__main__":
    unittest.main()
