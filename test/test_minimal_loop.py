"""The plain loop: counted steps stop exactly there, notes last, thinking is for tasks, the driven tab is in front."""
import isolate  # noqa: F401  first: keeps logs out of ~/.local/state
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
from oma_use_runner import load_vlm_config  # noqa: E402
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
        self.assertEqual((seen[0]["reasoning_effort"], seen[0]["chat_template_kwargs"]), ("low", {"enable_thinking": True, "reasoning_effort": "low"}))
        self.assertGreaterEqual(seen[0]["max_tokens"], 2400)
        seen, _ = self.bodies(self.OK, effort="none")
        self.assertEqual((seen[0].get("reasoning_effort"), seen[0]["chat_template_kwargs"], seen[0].get("reasoning"), seen[0]["max_tokens"]), (None, {"enable_thinking": False}, {"enabled": False}, 224))

    def test_a_server_that_refuses_the_effort_is_asked_without_it_from_then_on(self):
        seen, out = self.bodies(RuntimeError("HTTP 400: reasoning_effort"), self.OK, self.OK)
        self.assertEqual([b.get("reasoning_effort") for b in seen], ["low", None, None])
        self.assertEqual(seen[2]["chat_template_kwargs"], {"enable_thinking": True})
        self.assertEqual([a["action"] for a in out], ["back", "back"])
        with self.assertRaises(RuntimeError):
            self.bodies(RuntimeError("HTTP 503: busy"), self.OK, self.OK)

    def test_a_server_that_refuses_reasoning_off_is_asked_without_it_from_then_on(self):
        seen, out = self.bodies(RuntimeError("HTTP 400: reasoning"), self.OK, self.OK, effort="none")
        self.assertEqual([b.get("reasoning") for b in seen], [{"enabled": False}, None, None])
        self.assertEqual(seen[2]["chat_template_kwargs"], {"enable_thinking": False})
        self.assertEqual([a["action"] for a in out], ["back", "back"])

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


if __name__ == "__main__":
    unittest.main()
