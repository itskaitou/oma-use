"""`oma-use mcp --allow-act`, the second opinion and "just show me", on a real page in an isolated headless browser.

The page counts every input event it gets, so "nothing was done" is what the page says, not what we say."""
import isolate  # noqa: F401  first: keeps logs out of ~/.local/state
import contextlib
import http.server
import io
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
sys.path.insert(0, os.path.join(ROOT, "lib"))
import oma_use_act as act  # noqa: E402
import oma_use_approval as approval  # noqa: E402
import oma_use_cdp_live as live  # noqa: E402
import oma_use_mcp as mcp  # noqa: E402
import oma_use_native_live as native  # noqa: E402
import oma_use_runner as runner  # noqa: E402
import oma_use_second_opinion as second  # noqa: E402
import oma_use_telemetry as telemetry  # noqa: E402
import oma_use_understand as understand  # noqa: E402
import oma_use_voice as voice  # noqa: E402
from test_skydive_stage import _headless_page  # noqa: E402

PAGE = b"""<!doctype html><title>Shop</title><body style="margin:0"><script>window.got = []; for (const t of ['mousedown', 'keydown', 'wheel', 'input']) addEventListener(t, (e) => got.push(t), true);</script>
<button onclick="said.textContent += ' next'">Next</button> <button onclick="said.textContent += ' deleted'">Delete order</button>
<button onclick="said.textContent += ' revoked'">Revoke all API keys</button> <button onclick="said.textContent += ' moved'; this.textContent = 'Gone'">Move</button>
<input id=q aria-label="Find"> <input id=pw type=password aria-label="Password"> <select id=s aria-label="Size"><option>Small<option>Large</select> <a href="/other">Other page</a><p id=said>said:</p>
<div id=rows><p>one <button onclick="this.parentNode.remove(); said.textContent += ' hid1'">Hide</button></p><p>two <button onclick="this.parentNode.remove(); said.textContent += ' hid2'">Hide</button></p></div>
<div style="height:1500px"></div><button onclick="said.textContent += ' low'">Export</button></body>"""
RISKY = runner.SafetyVerdict(False, "risky", "Second opinion: hard to undo")


class _Site(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/html")
        self.end_headers()
        self.wfile.write(PAGE)

    def log_message(self, *a):
        pass


def sandbox(test):
    td = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
    test.addCleanup(td.cleanup)
    env = mock.patch.dict(os.environ, {"XDG_STATE_HOME": td.name, "OMA_USE_CONFIG": f"{td.name}/c.toml", "OMA_USE_GATES_DIR": f"{td.name}/gates", "OMA_USE_LIVE_CDP_URL": "http://127.0.0.1:9"})
    env.start()
    test.addCleanup(env.stop)
    for k in ("OMA_USE_LLM_GUARD", "OMA_USE_ALLOW_AUTH"):
        os.environ.pop(k, None)
    return td.name


def config(td, text):
    with open(f"{td}/c.toml", "w", encoding="utf-8") as fh:
        fh.write(text)


class Person:
    """Answers questions from the outside, as the bar or a phone does."""

    def __init__(self, test, *answers):
        self.asked, self.answers, self.over = [], list(answers), threading.Event()
        self.t = threading.Thread(target=self.watch, daemon=True)
        self.t.start()
        test.addCleanup(self.stop)

    def watch(self):
        while not self.over.wait(0.02):
            for g in approval.pending_gates():
                self.asked.append(g)
                approval.decide(self.answers.pop(0) if self.answers else "deny", g["gate_id"])

    def stop(self):
        self.over.set()
        self.t.join(2)


class OnAPage(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Site)
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()
        cls.home = f"http://127.0.0.1:{cls.srv.server_port}/"
        cls.site = cls.home.split("/")[2]
        cls.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        cls.browser = _headless_page(cls(), cls.tmp.name, cls.home)
        cls.cdp, cls.ws = cls.browser.__enter__()

    @classmethod
    def tearDownClass(cls):
        with contextlib.suppress(StopIteration):
            cls.browser.__exit__(None, None, None)
        cls.srv.shutdown()
        cls.srv.server_close()
        cls.tmp.cleanup()

    def runTest(self):  # so that setUpClass has a test case to skip with
        pass

    def setUp(self):
        self.td = sandbox(self)
        self.cdp.eval_js(f"location.href = {json.dumps(self.home)}")
        end = time.monotonic() + 5
        while time.monotonic() < end:
            with contextlib.suppress(Exception):
                if self.cdp.eval_js("document.readyState === 'complete' && window.got && got.length === 0 && location.pathname === '/' && said.textContent === 'said:'"):
                    break
            time.sleep(0.03)
        self.cdp.eval_js("scrollTo(0, 0)")
        self.rpcs = []
        self.second = mock.Mock(return_value=None)
        p = mock.patch.object(act, "surface", lambda state, target, goal="": (
            {"ws_url": self.ws, "url": self.cdp.eval_js("location.href"), "title": "Shop", "tabs": [], "window": None, "window_rect": None}, {"rect": [100, 50, 900, 700], "address": "1"}))
        p.start()
        self.addCleanup(p.stop)
        err = mock.patch("sys.stderr", io.StringIO())
        self.err = err.start()
        self.addCleanup(err.stop)

    def rpc(self, method, params=None):
        self.rpcs.append((method, params))
        return {"ok": True, "windows": [], "monitors": [], "rendered": True}

    def session(self, **kw):
        s = act.ActSession(**{"rpc": self.rpc, "second_fn": self.second, "ask_timeout_s": 5, **kw})
        s.ids = {}
        return s

    def look(self, s):
        got = s.call("look", {})
        s.ids = {e["name"]: e["id"] for e in reversed(got["elements"])}
        return got

    def refused(self, s, name, **args):
        with self.assertRaises(act.Refused) as c:
            s.call(name, args)
        return str(c.exception)

    def said(self):
        return self.cdp.eval_js("said.textContent")[5:].strip()

    def inputs(self):
        return self.cdp.eval_js("got.length")

    def used(self, *answers, **kw):
        """A session whose site a person has let it use."""
        s = self.session(**kw)
        s._once.add(approval.app_key(s.lane, self.site))
        self.look(s)
        return s, Person(self, *answers)

    # ---- asking ----
    def test_first_action_on_a_site_is_asked_about_once(self):
        s, who = self.session(), Person(self, "once")
        self.look(s)
        self.assertEqual(who.asked, [])  # looking needs no answer
        self.assertTrue(s.call("click", {"element": s.ids["Next"]})["changed"])
        g = who.asked[0]
        self.assertEqual((g["category"], g["domain"], g["can_always"], g["origin"], g["label"]), ("first_use", self.site, True, "bg:default", "Next"))
        s.call("click", {"element": s.ids["Next"]})
        self.assertEqual((self.said(), len(who.asked), approval.allowed_apps()), ("next next", 1, []))
        other = self.session()  # an answer for once does not outlive the server
        self.look(other)
        self.assertIn("said no", self.refused(other, "click", element=other.ids["Next"]))
        self.assertEqual((self.said(), len(who.asked)), ("next next", 2))

    def test_always_is_kept_for_that_lane_only_and_can_be_taken_back(self):
        s, who = self.session(), Person(self, "always")
        self.look(s)
        s.call("click", {"element": s.ids["Next"]})
        self.assertEqual(approval.allowed_apps(), [f"bg:{self.site}"])
        again = self.session()
        self.look(again)
        again.call("click", {"element": again.ids["Next"]})
        self.assertEqual((self.said(), len(who.asked)), ("next next", 1))
        self.assertIsNotNone(self.session(target="live")._judge({"action": "click", "url": self.home}))
        with contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual((runner.policy_main(["apps"]), runner.policy_main(["forget", self.site])), (0, 0))
        self.assertIn(f"bg:{self.site}", out.getvalue())
        self.assertEqual(approval.allowed_apps(), [])
        self.assertIn("said no", self.refused(again, "press", key="Tab"))

    def test_a_list_that_others_can_write_is_not_believed(self):
        approval.allow_app("bg:a.example")
        self.assertEqual(approval.allowed_apps(), ["bg:a.example"])
        os.chmod(approval._apps_path(), 0o666)
        self.assertEqual(approval.allowed_apps(), [])

    def test_denied_unanswered_or_stopped_means_no_input(self):
        s, who = self.used("deny")
        self.assertIn("said no", self.refused(s, "click", element=s.ids["Delete order"]))
        self.assertEqual((who.asked[0]["category"], self.said(), self.inputs()), ("destructive", "", 0))
        who.stop()
        s.ask_timeout_s = 0.2
        self.assertIn("in time", self.refused(s, "click", element=s.ids["Delete order"]))
        s.ask_timeout_s = 5
        threading.Timer(0.3, s.stop).start()
        self.assertEqual(self.refused(s, "click", element=s.ids["Delete order"]), "Stopped.")
        self.assertEqual((self.said(), self.inputs(), approval.pending_gates()), ("", 0, []))

    def test_approved_goes_out_once(self):
        s, who = self.used("once")
        self.assertTrue(s.call("click", {"element": s.ids["Delete order"]})["changed"])
        self.assertEqual((self.said(), len(who.asked)), ("deleted", 1))
        self.second.assert_not_called()  # the rules had stopped it already

    def test_second_opinion_adds_a_question_and_removes_none(self):
        self.second.side_effect = lambda info: RISKY if "Revoke" in info["label"] else None
        s, who = self.used("deny", "deny", "once")
        self.assertIn("said no", self.refused(s, "click", element=s.ids["Revoke all API keys"]))
        self.assertEqual((who.asked[0]["category"], who.asked[0]["can_always"]), ("risky", False))
        self.refused(s, "click", element=s.ids["Delete order"])  # it would call that one safe
        self.assertEqual((who.asked[1]["category"], self.said(), self.inputs()), ("destructive", "", 0))
        s.call("click", {"element": s.ids["Revoke all API keys"]})
        self.assertEqual(self.said(), "revoked")

    def test_what_changed_while_a_person_was_asked_is_not_pressed(self):
        s, _ = self.used()
        self.second.side_effect = lambda info: self.cdp.eval_js("document.querySelectorAll('button')[3].textContent = 'Buy it'") and None
        self.assertIn("changed", self.refused(s, "click", element=s.ids["Move"]))
        self.assertEqual((self.said(), self.inputs()), ("", 0))

    def test_auto_mode_and_policy_do_not_answer_for_a_client(self):
        config(self.td, '[voice]\nsafety_mode = "auto"\n')
        s, who = self.used("deny")
        self.refused(s, "click", element=s.ids["Delete order"])
        self.assertEqual(len(who.asked), 1)
        config(self.td, '[voice]\nsafety_mode = "read_only"\n')
        self.assertIn("Read-only", self.refused(s, "click", element=s.ids["Next"]))
        self.assertIn("Read-only", self.refused(s, "press", key="Tab"))
        config(self.td, '[safety]\ndestructive = "deny"\n')
        why = self.refused(s, "click", element=s.ids["Delete order"])
        self.assertNotIn("policy", why)  # not how to loosen the rules
        self.assertEqual((len(who.asked), self.said(), self.inputs()), (1, "", 0))

    def test_card_shows_the_question_and_goes_away(self):
        s, _ = self.used()
        cards = []
        real = act.update_bar_status
        with mock.patch.object(act, "update_bar_status", lambda sec, d: (cards.append(d), real(sec, d))):
            self.refused(s, "type", element=s.ids["Password"], text="hunter2 secret")
            self.second.return_value = RISKY
            self.refused(s, "type", element=s.ids["Find"], text="wipe it", enter=True)
        self.assertEqual([c["paused"] for c in cards], [True, False, True, False])
        self.assertEqual((cards[0]["category"], cards[0]["source"]), ("auth", "mcp"))
        self.assertNotIn("hunter2", json.dumps(cards) + self.err.getvalue())
        self.assertIn("wipe it", cards[2]["title"])
        self.assertIn("hard to undo", cards[2]["detail"])
        self.assertFalse(telemetry.read_bar_status()["safety"]["paused"])
        self.assertEqual(self.inputs(), 0)

    # ---- a client can not answer ----
    def test_nothing_goes_out_while_any_question_is_open(self):
        s, _ = self.used()
        _.stop()
        g = approval.ApprovalGate("publish", "elsewhere.example")
        self.addCleanup(g.close)
        for name, args in (("click", {"element": s.ids["Next"]}), ("type", {"text": "x"}), ("press", {"key": "a"}), ("scroll", {"direction": "down"}), ("open", {"url": self.home})):
            self.assertIn("waiting for a person", self.refused(s, name, **args))
        self.assertEqual((self.inputs(), len(approval.pending_gates())), (0, 1))

    def test_typing_an_approval_is_refused_everywhere(self):
        s, who = self.used()
        for text in ("oma-use voice approve", "x; ~/.local/bin/oma-use  voice approve --gate 1", "oma-use policy allow financial", "oma-use 'voice' mode auto", "oma-use remote token", "python3 -c 'import oma_use_approval'",
                     "ls /run/user/1/oma-use/gates", 'oma-use run --live --confirm-irreversible "x"'):
            self.assertIn("Only a person", self.refused(s, "type", text=text), text)
        s.call("type", {"text": "how to use oma-use voice", "element": s.ids["Find"]})
        self.assertEqual((self.cdp.eval_js("q.value"), who.asked), ("how to use oma-use voice", []))

    def test_page_with_the_approve_buttons_is_off_limits(self):
        s, who = self.used("once", "once")
        import oma_use_remote as remote
        with open(remote._where_path(), "w", encoding="utf-8") as fh:
            json.dump({"host": "127.0.0.1", "port": self.srv.server_port}, fh)
        self.assertIn("answers oma-use", self.refused(s, "click", element=s.ids["Next"]))
        self.assertIn("answers oma-use", self.refused(s, "open", url=self.home))
        self.assertIn("answers oma-use", self.refused(s, "look"))
        os.unlink(remote._where_path())
        self.assertIn("answers oma-use", self.refused(s, "open", url="http://127.0.0.1:8789/"))
        self.cdp.eval_js("document.title = 'oma-use remote'")
        self.assertIn("answers oma-use", self.refused(s, "press", key="Tab"))
        self.assertEqual((who.asked, self.inputs()), ([], 0))

    def test_spoken_words_do_not_answer_a_client(self):
        ctrl = mock.Mock()
        for origin in ("mcp:live", "bg:default"):
            g = approval.ApprovalGate("first_use", "a.example", origin=origin)
            self.addCleanup(g.close)
            got = voice.VoiceController._answer_gate_by_voice(ctrl, "approve", time.monotonic() + 1)
            self.assertFalse(got["ok"], origin)
            self.assertEqual(len(approval.pending_gates()), 1)
            g.close()

    # ---- ids ----
    def test_ids_are_only_good_for_what_was_seen(self):
        s, _ = self.used()
        old = s.ids["Next"]
        got = self.look(s)
        self.assertNotIn(old, [e["id"] for e in got["elements"]])
        self.assertIn("last oma_look", self.refused(s, "click", element=old))
        self.cdp.eval_js("document.querySelectorAll('button')[0].remove()")
        self.assertIn("gone", self.refused(s, "click", element=s.ids["Next"]))
        self.cdp.eval_js("history.pushState({}, '', '/elsewhere')")
        self.assertIn("another page", self.refused(s, "click", element=s.ids["Move"]).lower())
        self.assertEqual((self.said(), self.inputs()), ("", 0))

    def test_one_of_several_needs_a_fresh_look_after_each_action(self):
        s, _ = self.used()
        e = next(x for x in self.look(s)["elements"] if x["name"] == "Hide")
        self.assertTrue(e["one_of_several"])
        s.ids = {"Hide": e["id"]}
        s.call("click", {"element": e["id"]})
        self.assertIn("several", self.refused(s, "click", element=e["id"]))  # the next row has moved up into its place
        self.assertEqual(self.said(), "hid1")

    # ---- the actions ----
    def test_type_pick_press_scroll_and_open(self):
        s, who = self.used()
        got = s.call("type", {"element": s.ids["Find"], "text": "red shoes"})
        self.assertEqual((got["did"], self.cdp.eval_js("q.value")), ("typed 'red shoes'", "red shoes"))
        s.call("type", {"text": " size 9"})
        self.assertEqual(self.cdp.eval_js("q.value"), "red shoes size 9")
        s.call("type", {"element": s.ids["Size"], "text": "Large"})
        self.assertEqual(self.cdp.eval_js("s.value"), "Large")
        s.call("press", {"key": "Tab"})
        self.assertIn("keydown", self.cdp.eval_js("got"))
        self.assertIn("scroll to it", self.refused(s, "type", element=s.ids["Export"], text="x"))
        self.assertEqual(s.call("click", {"element": s.ids["Export"]})["did"], "clicked Export")  # brought into view first
        self.assertEqual(self.said(), "low")
        self.assertFalse(s.call("scroll", {"direction": "down"})["changed"])
        self.assertTrue(s.call("scroll", {"direction": "up"})["changed"])
        s.call("open", {"url": self.home + "other"})
        self.assertEqual((self.cdp.eval_js("location.pathname"), who.asked), ("/other", []))
        asked = [c.args[0]["action"] for c in self.second.call_args_list]
        self.assertEqual(asked, ["click_type", "type", "select", "scroll_click", "navigate"])  # not Tab or scrolling

    def test_opening_another_site_is_asked_about_as_that_site(self):
        s, who = self.used("deny")
        self.refused(s, "open", url="http://localhost:9/x")
        self.assertEqual((who.asked[0]["domain"], who.asked[0]["category"]), ("localhost:9", "first_use"))
        for bad in ("file:///etc/passwd", "javascript:alert(1)", "http://user:pw@a.example/", "http://", "chrome://settings"):
            self.assertIn("Only plain", self.refused(s, "open", url=bad))
        self.assertEqual(self.cdp.eval_js("location.href"), self.home)

    def test_open_starts_a_browser_only_after_a_yes(self):
        s, who = self.session(), Person(self, "deny", "once")
        done = mock.Mock(return_value=mock.Mock(returncode=0))
        with mock.patch.object(act, "surface", lambda *a: (None, None)), mock.patch.object(act.subprocess, "run", done), mock.patch.object(act, "_ensure_bg_session"), \
                mock.patch.object(act.shutil, "which", lambda b: b):
            self.refused(s, "open", url="https://a.example/")
            config(self.td, '[voice]\nsafety_mode = "read_only"\n')
            self.assertIn("Read-only", self.refused(s, "open", url="https://a.example/"))
            config(self.td, "")
            done.assert_not_called()
            s.call("open", {"url": "https://a.example/"})
        self.assertEqual(done.call_args.args[0][1:], ["bg", "--session=default", "run", "--wait", "--json", "--", "chromium", "https://a.example/"])

    # ---- just show me ----
    def test_show_draws_and_sends_nothing(self):
        for target, drawn in (("bg", ["annotate.show"]), ("live", ["cursor.update"] * 5 + ["annotate.show"])):
            s = self.session(target=target)
            self.look(s)
            self.rpcs.clear()
            got = s.call("show", {"element": s.ids["Delete order"]})  # also what it could not press without a question
            self.assertEqual([m for m, _ in self.rpcs if m != "state"], drawn)
            p = self.rpcs[-1][1]
            self.assertEqual((p["text"], p["ttl"], p["target"]), ("Here: Delete order", 5.0, s.target))
            r = self.cdp.eval_js("(() => { const r = document.querySelectorAll('button')[1].getBoundingClientRect(); return [r.x, r.y, r.width, r.height, innerWidth, innerHeight]; })()")
            side = (900 - r[4]) / 2
            want = [100 + side + r[0], 50 + 700 - r[5] - side + r[1], r[2], r[3]]
            for a, b in zip(p["box"], want):
                self.assertLessEqual(abs(a - b), 2, (p["box"], want))
            self.assertEqual((got["said"], got["box"], got["drawn"]), ("Here: Delete order", p["box"], True))
        self.assertIn("further down", s.call("show", {"element": s.ids["Export"]})["said"])
        self.assertEqual((self.inputs(), self.cdp.eval_js("scrollY"), self.said(), approval.pending_gates()), (0, 0, "", []))
        self.assertIn("either", self.refused(s, "show"))

    def test_show_by_words_never_does_what_the_model_says(self):
        r = self.cdp.eval_js("(() => { const r = document.querySelectorAll('button')[1].getBoundingClientRect(); return [r.x + 5, r.y + 5]; })()")
        for a, status in (({"action": "click", "x": r[0], "y": r[1]}, "shown"), ({"action": "click_type", "x": r[0], "y": r[1], "text": "x", "submit": True}, "shown"), ({"action": "key", "combo": "Return"}, "cannot"),
                          ({"action": "navigate", "url": self.home + "other"}, "cannot"), ({"action": "scroll", "direction": "down"}, "cannot"), ({"action": "type", "text": "x"}, "cannot"), ({"action": "done"}, "cannot")):
            model = mock.Mock(text_only=False)
            model.next_action.return_value = a
            for target in ("bg:default", "live"):
                with self.subTest(a=a, target=target):
                    res = act.show_goal("the delete button", target, self.rpc, vlm_client=model)
                    self.assertEqual((res["status"], res["ok"]), (status, status == "shown"))
            self.assertIn("SHOW ONLY", model.next_action.call_args.kwargs["prompt_text"])
        self.assertEqual((self.inputs(), self.cdp.eval_js("location.pathname"), self.cdp.eval_js("scrollY")), (0, "/", 0))
        self.assertFalse([m for m, _ in self.rpcs if m.startswith(("input.", "dispatch", "preempt"))])


class InAnApp(unittest.TestCase):
    """A made-up desktop: every input shows up in self.did."""

    def setUp(self):
        self.td = sandbox(self)
        self.did, self.cls, self.pointing = [], "org.example.mail", False
        self.items = [{"role": "button", "name": "Refresh", "cx": 60, "cy": 60, "box": [20, 40, 80, 40]}, {"role": "button", "name": "Deactivate mailbox", "cx": 60, "cy": 160, "box": [20, 140, 80, 40]}]
        for p in (mock.patch.object(native, "_changed_spot", lambda a, b: None), mock.patch("sys.stderr", io.StringIO()), mock.patch.object(native, "terminal_prompt", lambda pid: "")):
            p.start()
            self.addCleanup(p.stop)

    def rpc(self, method, params=None):
        p = params or {}
        if method == "state":
            w = {"id": 7, "address": "7", "pid": 4242, "app_id": self.cls, "class": self.cls, "title": "Mail", "workspace": "1", "focused": True, "floating": False, "rect": [0, 0, 400, 300]}
            return {"ok": True, "windows": [w], "monitors": [{"name": "H", "x": 0, "y": 0, "width": 400, "height": 300, "scale": 1.0, "activeWorkspace": "1"}], "layers": [], "cursor": {"x": 5, "y": 5}}
        if method == "ax.tree":
            return {"ok": True, "items": [dict(i) for i in self.items]}
        if method == "capture":
            with open(p["out_path"], "wb") as fh:
                fh.write(b"\xff\xd8\xff\xd9")
            return {"ok": True, "region": p["region"]}
        if method.startswith(("input.", "dispatch", "preempt.arm" if self.pointing else "-")):
            self.did.append((method, p.get("text") or p.get("combo") or p.get("x")))
        return {"ok": True, "items": [], "events": []}

    def go(self, *answers, second_fn=None):
        s = act.ActSession(rpc=self.rpc, second_fn=second_fn, ask_timeout_s=5)
        return s, {e["name"]: e["id"] for e in s.call("look", {})["elements"]}, Person(self, *answers)

    def test_app_is_asked_about_once_and_risky_each_time(self):
        s, ids, who = self.go("once", "deny", second_fn=lambda i: RISKY if "Deactivate" in i["label"] else None)
        s.call("click", {"element": ids["Refresh"]})
        s.call("click", {"element": ids["Refresh"]})
        self.assertIn("said no", self.assertRefused(s, "click", element=ids["Deactivate mailbox"]))
        self.assertEqual([(g["category"], g["domain"]) for g in who.asked], [("first_use", "org.example.mail"), ("risky", "Mail")])
        self.assertEqual(self.did, [("input.click", 60)] * 2)

    def assertRefused(self, s, name, **args):
        with self.assertRaises(act.Refused) as c:
            s.call(name, args)
        return str(c.exception)

    def test_each_text_and_key_in_a_terminal_is_asked_about(self):
        self.cls = "foot"
        s, _, who = self.go("once", "deny", "deny")
        s.call("type", {"text": "ls", "enter": True})
        self.assertRefused(s, "type", text="ls")
        self.assertRefused(s, "press", key="Return")
        self.assertEqual([g["category"] for g in who.asked], ["terminal"] * 3)
        self.assertFalse(any(g["can_always"] for g in who.asked))
        self.assertIn("'ls' and Return", who.asked[0]["label"])
        self.assertIn("Return", who.asked[2]["label"])
        self.assertEqual(self.did, [("input.type", "ls"), ("input.key", "Return")])
        self.assertFalse(s._judge({"action": "scroll", "app": "foot"}).can_always)

    def test_desktop_keys_and_sign_in_windows_stay_out_of_reach(self):
        s, _, who = self.go("once", "once", "once")
        for key in ("super+Return", "ctrl+alt+Delete", "alt+Tab"):
            self.assertIn("for the desktop", self.assertRefused(s, "press", key=key))
        self.cls = "pinentry-gtk"
        self.assertIn("sign-in", self.assertRefused(s, "look"))
        self.assertRefused(s, "type", text="1234")
        self.assertEqual((self.did, who.asked), ([], []))

    def test_show_in_an_app(self):
        s, ids, who = self.go()
        self.pointing = True
        got = s.call("show", {"element": ids["Deactivate mailbox"]})
        self.assertEqual((got["said"], got["box"], self.did, who.asked), ("Here: Deactivate mailbox", [20, 140, 80, 40], [], []))

    def test_run_show_only_in_the_command(self):
        with mock.patch.object(act, "show_goal", return_value={"ok": True, "status": "shown", "summary": "Here: Refresh", "target": "bg:default", "tier": 1}) as show, \
                mock.patch.object(runner, "_ensure_bg_session"), mock.patch.object(runner, "parse_tier0", side_effect=AssertionError("must not act")), contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(runner.main(["--show-only", "click Refresh"]), 0)
        self.assertEqual(show.call_args.args[:2], ("click Refresh", "bg:default"))
        self.assertIn("Here: Refresh", out.getvalue())


class Opinion(unittest.TestCase):
    def setUp(self):
        self.td = sandbox(self)

    def ask(self, reply, **info):
        self.body = {}

        def post(body):
            self.body = body
            if isinstance(reply, Exception):
                raise reply
            return reply
        return second.SecondOpinion("http://127.0.0.1:9/v1", "m", timeout_s=1.2, post=post)({"action": "click", "label": "Go", **info})

    def test_only_a_plain_safe_is_safe(self):
        for reply in ('{"verdict":"safe"}', '```json\n{"verdict":"safe"}\n```', '{"verdict": "safe", "reason": "opens a page"}'):
            self.assertIsNone(self.ask(reply), reply)
        for reply in ('{"verdict":"risky","reason":"revokes keys"}', '{"verdict":"risky","reason":"cut o', "", "safe", '{"verdict":"SAFE!"}', '{"verdict":"saf', '[{"verdict":"safe"}]', "It is {\"verdict\":\"safe\"} but",
                      TimeoutError("late"), OSError("refused"), RuntimeError("HTTP 500")):
            v = self.ask(reply)
            self.assertEqual((v.allowed, v.category, v.can_always), (False, "risky", False), reply)
        self.assertIn("revokes keys", self.ask('{"verdict":"risky","reason":"revokes keys"}').reason)

    def test_the_question_is_small_fast_and_without_secrets(self):
        self.ask('{"verdict":"safe"}', text="key sk-abcdefghijklmnopqrstuvwxyz123456 and 4111 1111 1111 1111", url="https://a.example/p?token=abc#t", to="https://b.example/x?s=1")
        sent = json.dumps(self.body)
        self.assertEqual((self.body["max_tokens"], self.body["temperature"], self.body["chat_template_kwargs"], second.TIMEOUT_S), (48, 0.0, {"enable_thinking": False}, 1.2))
        self.assertIn("a.example/p", sent)
        for hidden in ("token=abc", "s=1", "sk-abc", "4111", "image"):
            self.assertNotIn(hidden, sent)

    def test_an_answer_that_trickles_in_late_counts_as_risky(self):
        ask = second.SecondOpinion("http://127.0.0.1:9/v1", "m", timeout_s=0.05, post=lambda b: time.sleep(0.15) or '{"verdict":"safe"}')
        self.assertEqual(ask({"action": "click", "label": "Go"}).category, "risky")

    def test_where_it_is_on(self):
        vlm = '[vlm]\nbase_url = "http://127.0.0.1:9/v1"\nmodel = "m"\n'
        for text, mcp_on, tasks_on in (("", True, False), ("[safety]\nllm_guard = true\n", True, True), ("[safety]\nllm_guard = false\n", False, False)):
            config(self.td, vlm + text)
            self.assertEqual((act.ActSession()._second_fn is not None, second.for_tasks() is not None), (mcp_on, tasks_on), text)
            if mcp_on:
                self.assertEqual(act.ActSession()._second_fn.timeout_s, 1.2)
        config(self.td, "[safety]\nllm_guard = true\n")  # no model to ask: ask a person
        self.assertEqual(act.ActSession()._second_fn({"action": "click"}).category, "risky")
        self.assertEqual(second.for_tasks()({"action": "click"}).category, "risky")

    def test_policy_edits_keep_it_and_a_reset_does_not(self):
        config(self.td, "[safety]\nllm_guard = true\n")
        with contextlib.redirect_stdout(io.StringIO()):
            runner.policy_main(["allow", "auth", "a.example"])
            self.assertTrue(second.load_llm_guard())
            runner.policy_main(["reset"])
        self.assertIsNone(second.load_llm_guard())

    def test_guard_of_a_run_asks_after_the_rules(self):
        for guard in (runner.CarefulGuard(), runner.AskingGuard(lambda i: "deny")):
            guard.second_fn = mock.Mock(side_effect=lambda i: RISKY if i["label"] == "Revoke" else None)
            self.assertFalse(guard.check({"action": "click"}, {"name": "Delete"}).allowed)
            guard.second_fn.assert_not_called()
            self.assertEqual(guard.check({"action": "click"}, {"name": "Revoke"}).category, "risky")
            self.assertTrue(guard.check({"action": "click"}, {"name": "Next"}).allowed)
            guard.second_fn.reset_mock()
            self.assertTrue(guard.check({"action": "scroll"}).allowed)
            guard.second_fn.assert_not_called()


class Server(unittest.TestCase):
    ACT = {"oma_look", "oma_click", "oma_type", "oma_scroll", "oma_press", "oma_open", "oma_show", "oma_stop"}

    def setUp(self):
        self.td = sandbox(self)

    def start(self, *args, **env):
        clean = {k: v for k, v in os.environ.items() if k != "OMA_USE_NO_LIVE_LAUNCH"}
        p = subprocess.Popen([sys.executable, os.path.join(ROOT, "lib", "oma_use_mcp.py"), *args], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                             env={**clean, "OMA_USE_BIN": "/bin/false", "OMA_USED_SOCKET": f"{self.td}/none.sock", "HYPRLAND_INSTANCE_SIGNATURE": "none", "WAYLAND_DISPLAY": "none", **env})
        self.addCleanup(lambda: (p.kill(), p.communicate()))
        return p

    def names(self, *args, **env):
        p = self.start(*args, **env)
        out, _ = p.communicate('{"jsonrpc":"2.0","id":1,"method":"tools/list"}\n{"jsonrpc":"2.0","id":2,"method":"tools/call","params":{"name":"oma_click","arguments":{"element":"e1"}}}\n', timeout=20)
        got = {r["id"]: r for r in map(json.loads, out.splitlines())}
        return {t["name"] for t in got[1]["result"]["tools"]}, got[2]

    def test_acting_is_off_unless_the_person_turned_it_on(self):
        base = {t["name"] for t in mcp.tool_list()}
        for text in ("", "[mcp]\nallow_act = false\n", '[mcp]\nallow_act = "true"\n', "[mcp]\nallow_act = 1\n", '[mcp]\ntarget = "live"\n', "[mcp\n"):
            config(self.td, text)
            names, click = self.names()
            self.assertEqual((names, click["error"]["code"]), (base, -32602), text)
        names, click = self.names("--allow-act")
        self.assertEqual(names, base | self.ACT)
        self.assertTrue(click["result"]["isError"])
        config(self.td, "[mcp]\nallow_act = true\n")
        self.assertEqual(self.names()[0], base | self.ACT)

    def test_hidden_display_unless_said_otherwise(self):
        made = []
        with mock.patch.object(mcp, "serve", lambda i, o, a=None: made.append(a and a.target) or 0), mock.patch.object(mcp, "fill_session_env"), mock.patch.dict(os.environ, {"OMA_USE_NO_LIVE_LAUNCH": ""}):
            mcp.main([])
            mcp.main(["--allow-act"])
            mcp.main(["--allow-act", "-S", "a"])
            mcp.main(["--allow-act", "--target", "live"])
            config(self.td, '[mcp]\nallow_act = true\ntarget = "live"\n')
            mcp.main([])
            mcp.main(["--target", "bg"])
        self.assertEqual(made, [None, "bg:default", "bg:a", "live", "live", "bg:default"])
        p = self.start("--allow-act", "--target", "live", OMA_USE_NO_LIVE_LAUNCH="1")
        self.assertIn("blocks", p.communicate("", timeout=20)[1])
        self.assertEqual(p.returncode, 2)

    def test_no_tool_and_no_argument_can_approve_or_loosen(self):
        tools = mcp.act_tool_list("there")
        self.assertEqual({t["name"] for t in tools}, self.ACT)
        for t in tools:
            words = " ".join([t["name"], *t["inputSchema"]["properties"]]).lower()
            for bad in ("approve", "deny", "gate", "mode", "policy", "allow", "confirm", "target", "session", "guard", "timeout"):
                self.assertNotIn(bad, words, t["name"])
            self.assertFalse(t["inputSchema"]["additionalProperties"])
        a = mock.Mock(place="there")
        for name in ("oma_approve", "oma_deny", "oma_policy", "oma_mode", "oma_gates", "oma_ask", "oma_decide", "oma_call", "oma__judge"):
            got = mcp.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": {}}}, a)
            self.assertEqual(got["error"]["code"], -32602, name)
        for args in ({"element": "e1", "approve": True}, {"element": "e1", "allow": "all"}, {"element": "button"}, {}):
            self.assertTrue(mcp.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "oma_click", "arguments": args}}, a)["result"]["isError"], args)
        a.call.assert_not_called()

    def test_stop_cancel_and_a_client_that_leaves_end_a_waiting_action(self):
        class Slow:
            place = "there"

            def __init__(self):
                self.began, self.ended = threading.Semaphore(0), []

            def call(self, name, args, cancel):
                if name == "stop":
                    return {"ok": True}
                self.began.release()
                self.ended.append(cancel.wait(5))
                raise act.Refused("Stopped.")

        def msg(i, name, **a):
            return json.dumps({"jsonrpc": "2.0", "id": i, "method": "tools/call", "params": {"name": name, "arguments": a}}).encode() + b"\n"
        for how in ("stop", "cancel", "leave"):
            r, w = os.pipe()
            slow, out = Slow(), io.BytesIO()
            t = threading.Thread(target=mcp.serve, args=(os.fdopen(r, "rb"), out, slow), daemon=True)
            t.start()
            os.write(w, msg(1, "oma_click", element="e1"))
            self.assertTrue(slow.began.acquire(timeout=3))
            if how == "stop":
                os.write(w, msg(2, "oma_stop"))
            elif how == "cancel":
                os.write(w, b'{"jsonrpc":"2.0","method":"notifications/cancelled","params":{"requestId":1}}\n')
            t0 = time.monotonic()
            while how != "leave" and not slow.ended and time.monotonic() - t0 < 3:
                time.sleep(0.01)
            if how != "leave":
                self.assertEqual(slow.ended, [True], how)
            os.close(w)
            t.join(6)
            self.assertFalse(t.is_alive())
            self.assertEqual(slow.ended, [True], how)
            self.assertIn("Stopped.", out.getvalue().decode())


class SayIt(unittest.TestCase):
    def setUp(self):
        self.td = sandbox(self)

    def test_words_that_only_ask_to_be_shown(self):
        for text, what in (("Just show me the export button.", "the export button"), ("okay, show me where the settings are", "the settings"), ("point to the total", "the total"), ("Point at Save please", "Save"),
                           ("show me where is the cart", "the cart"), ("can you just show me the delete button?", "the delete button")):
            got = understand.show_only(text)
            self.assertEqual((got.show, got.goal, got.kind, got.count), (True, what, "step", 1), text)
        for text in ("show me every review with one star", "only show available items", "just show me", "just show me it", "click the export button", "show the menu", "the point to remember is this", "just scroll down"):
            self.assertIsNone(understand.show_only(text), text)

    def controller(self, **kw):
        c = voice.VoiceController(cfg=voice.VoiceConfig(), mode=kw.pop("mode", "live"), rpc_fn=lambda m, p=None: {"ok": True, "windows": [], "monitors": []}, pointer_aware=False, find_tab_fn=lambda *a, **k: {
            "ws_url": "ws://127.0.0.1:9/devtools/page/T", "url": "https://a.example/", "title": "A", "window": None, "window_rect": [0, 0, 900, 700]}, **kw)
        return c

    def test_live_voice_points_and_tasks_get_the_second_opinion(self):
        ran = []

        def run(**k):
            ran.append(k)
            return {"ok": True, "status": "done"}
        ask = mock.Mock(side_effect=lambda t, c: understand.Understood("step", goal="scroll down", count=1) if "scroll" in t else understand.Understood("task", goal=t))
        c = self.controller(live_run_fn=run, understand_fn=ask)
        config(self.td, "[safety]\nllm_guard = true\n")
        c.handle_utterance("just show me the delete button", async_run=False)
        ask.assert_not_called()  # not left to a model
        c.handle_utterance("scroll down", async_run=False)
        c.handle_utterance("tidy up my inbox", async_run=False)
        self.assertEqual([("show_fn" in k, "second_fn" in k) for k in ran], [(True, False), (False, False), (False, True)])
        self.assertEqual(ran[0]["goal"], "the delete button")
        config(self.td, "")
        c.handle_utterance("tidy up my inbox", async_run=False)
        self.assertNotIn("second_fn", ran[-1])

    def test_hidden_voice_only_points_too(self):
        run = mock.Mock(return_value={"ok": True, "status": "shown"})
        self.controller(mode="bg", run_fn=run).handle_utterance("just show me the delete button", async_run=False)
        self.assertTrue(run.call_args.kwargs["show_only"])


if __name__ == "__main__":
    unittest.main()
