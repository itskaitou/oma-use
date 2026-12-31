"""Browser runs in hidden sessions: they find their own browser only, leave the desktop alone, and wait for a person when asked to."""
import isolate  # noqa: F401  first: keeps logs out of ~/.local/state
import http.server
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "lib"))
import oma_use_approval as approval  # noqa: E402
import oma_use_bg_cdp as B  # noqa: E402
import oma_use_cdp_live as L  # noqa: E402
import oma_use_runner as R  # noqa: E402
import oma_use_voice as V  # noqa: E402
import oma_used_factory as F  # noqa: E402
from test_approval_gate import ITEM, FakeCdp, FakeRec, FakeVlm  # noqa: E402
from test_harness_steps import Browser  # noqa: E402

CLICK = {"action": "click", "x": 100, "y": 100, "control": "Next"}
NEXT = {**ITEM, "name": "Next"}
TAB = {"ws_url": "ws://127.0.0.1:1/devtools/page/1", "url": "https://shop.example.com/p", "title": "Example"}


def until(ok, secs=3.0):
    end = time.monotonic() + secs
    while not ok():
        if time.monotonic() > end:
            raise AssertionError("waited too long")
        time.sleep(0.01)


class Sandbox(unittest.TestCase):
    def setUp(self):
        td = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(td.cleanup)
        self.td = td.name
        env = mock.patch.dict(os.environ, {"XDG_STATE_HOME": self.td, "OMA_USE_CONFIG": f"{self.td}/c.toml", "OMA_USE_GATES_DIR": f"{self.td}/gates"})
        env.start()
        self.addCleanup(env.stop)
        for k in ("OMA_USE_BG_STATE_DIR", "OMA_USE_BG_CDP"):
            os.environ.pop(k, None)


class _Devtools(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        body = json.dumps({"webSocketDebuggerUrl": f"ws://127.0.0.1:{self.server.server_port}/devtools/browser/abc"}).encode()
        self.send_response(200)
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a):
        pass


class Find(Sandbox):
    def setUp(self):
        super().setUp()
        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Devtools)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        self.port = srv.server_port

    def says(self, text, session="default"):
        prof = os.path.join(B.session_state_dir(session), "chromium-profile")
        os.makedirs(prof, exist_ok=True)
        with open(f"{prof}/DevToolsActivePort", "w") as fh:
            fh.write(text)
        return prof

    def test_a_session_has_its_own_folder(self):
        self.assertEqual(B.session_state_dir("a"), f"{self.td}/oma-use/bg/sessions/a")
        with mock.patch.dict(os.environ, {"OMA_USE_BG_STATE_DIR": "/x/bg/sessions/b"}):  # as in an app of session b
            self.assertEqual((B.session_state_dir("a"), B.session_state_dir()), ("/x/bg/sessions/a", "/x/bg"))

    def test_only_the_browser_that_wrote_the_file_counts(self):
        self.says(f"{self.port}\n/devtools/browser/abc", "a")
        self.assertEqual((B.session_port("a"), B.session_port("b")), (self.port, 0))
        self.says(f"{self.port}\n/devtools/browser/old", "a")  # its port now belongs to another one
        self.assertEqual(B.session_port("a"), 0)
        for text in ("", "x\n/devtools/browser/abc", f"{self.port}\n/", "9\n/devtools/browser/abc"):
            self.says(text, "a")
            self.assertEqual(B.session_port("a"), 0, text)

    def test_the_port_of_the_desktops_browser_is_never_used(self):
        prof = self.says(f"{self.port}\n/devtools/browser/abc")
        with mock.patch("oma_use_bg_ax.LIVE_PORT", self.port):
            self.assertEqual(B.profile_port(prof), 0)
        pid = self.own(0)
        with mock.patch("oma_use_bg_ax.LIVE_PORT", self.port_of(pid)):
            self.assertEqual(self.port_of(pid), 0)

    def spawn(self, *argv, **kw):
        p = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, **kw)
        self.addCleanup(lambda: (p.kill(), p.wait(), p.stdin.close(), p.stdout.close()))
        return p

    def own(self, port):
        """A process that says it has this port. With 0 it opens one of its own and says that."""
        code = ("import socket,sys,os,time\ns=socket.create_server(('127.0.0.1',0))\nn=s.getsockname()[1]\n"
                "if sys.argv[1]=='0': os.set_inheritable(s.fileno(),True); os.execv(sys.executable,[sys.executable,'-c','print(1,flush=True);input()',f'--remote-debugging-port={n}'])\n"
                "print(1,flush=True);input()")
        args = ["0"] if port == 0 else ["1", f"--remote-debugging-port={port}"]
        p = self.spawn(sys.executable, "-c", code, *args)
        p.stdout.readline()
        return p.pid

    def port_of(self, pid):
        return B.process_port(pid)

    def test_a_port_the_caller_chose_must_be_held_by_that_very_process(self):
        self.assertGreater(self.port_of(self.own(0)), 0)
        self.assertEqual(self.port_of(self.own(self.port)), 0)  # somebody else has it

    def test_the_flags_are_read_from_either_form_of_the_command_line(self):
        prof = self.says(f"{self.port}\n/devtools/browser/abc", "a")
        flags = [f"--user-data-dir={prof}", "--remote-debugging-port=0", "http://127.0.0.1/x"]
        apart = self.spawn("cat", "-", stderr=subprocess.DEVNULL)
        with mock.patch("builtins.open", self.cmdline("\0".join(["chromium", *flags]) + "\0")):
            self.assertEqual(self.port_of(apart.pid), self.port)
        joined = self.spawn("bash", "-c", 'exec -a "$1" cat', "x", " ".join(["/usr/lib/chromium", *flags]))
        until(lambda: subprocess.run(["cat", f"/proc/{joined.pid}/cmdline"], capture_output=True).stdout.startswith(b"/usr/lib"))
        self.assertEqual(self.port_of(joined.pid), self.port)
        with mock.patch("builtins.open", self.cmdline(f"chromium\0--user-data-dir={prof}\0")):
            self.assertEqual(self.port_of(apart.pid), 0)  # started without a port
        self.assertEqual((self.port_of(None), self.port_of(2 ** 30)), (0, 0))

    @staticmethod
    def cmdline(text):
        real = open
        return lambda path, *a, **k: mock.mock_open(read_data=text.encode())() if str(path).endswith("/cmdline") else real(path, *a, **k)

    def tab(self, *wins, tabs=(), shown=(), port=5):
        listed = [{"type": "page", "url": u, "title": t, "webSocketDebuggerUrl": f"ws://127.0.0.1:5/devtools/page/{t}"} for u, t in tabs]
        with mock.patch.object(B, "process_port", lambda pid: port if pid == 7 else 0), mock.patch.object(B, "_get", lambda u: listed), \
                mock.patch.object(B, "_tab_visibility", lambda ts: {t["webSocketDebuggerUrl"]: "visible" if t["title"] in shown else "hidden" for t in ts}):
            got = B.find_bg_tab({"windows": list(wins)})
        return got and got["title"]

    def test_which_tab(self):
        web = {"class": "chromium", "title": "Two - Chromium", "pid": 7, "focused": True}
        term = {"class": "foot", "title": "Two", "pid": 8, "focused": False}
        tabs = [("chrome-extension://x/hello", "Hello"), ("https://a.example", "One"), ("https://b.example", "Two"), ("chrome://newtab/", "New Tab")]
        self.assertEqual(self.tab(web, term, tabs=tabs, shown=("Two",)), "Two")
        self.assertEqual(self.tab({**web, "title": "New Tab - Chromium"}, tabs=tabs, shown=("New Tab",)), "New Tab")
        self.assertEqual(self.tab({**web, "title": "late"}, tabs=tabs, shown=("One",)), "One")
        self.assertIsNone(self.tab({**web, "focused": False}, {**term, "focused": True}, tabs=tabs, shown=("Two",)))
        self.assertIsNone(self.tab({**web, "focused": False}, term, tabs=tabs, shown=("Two",)))  # not known which is meant
        self.assertEqual(self.tab({**web, "focused": False}, tabs=tabs, shown=("Two",)), "Two")
        self.assertIsNone(self.tab({**web, "pid": 8}, tabs=tabs, shown=("Two",)))
        self.assertIsNone(self.tab(web, tabs=tabs[:1]))
        self.assertIsNone(self.tab({**web, "class": "some-editor"}, tabs=tabs, shown=("Two",)))  # built on a browser, but an app
        two = [{**web, "title": "One - Chromium", "focused": False}, web]
        self.assertEqual(self.tab(*two, tabs=tabs, shown=("One", "Two")), "Two")


class Run(Sandbox):
    def go(self, *acts, cdp=None, tab=TAB, **kw):
        self.cdp = cdp or FakeCdp(NEXT)
        self.vlm = FakeVlm(*acts)
        return B.run_bg_cdp_goal("press next", dict(tab), session="s", vlm_client=self.vlm, cdp_client=self.cdp, **kw)

    def test_it_leaves_the_desktop_and_live_runs_alone(self):
        was = mock.patch.dict(L._LAST_DRIVEN_TAB, {"window": "0x1"})
        was.start()
        self.addCleanup(was.stop)
        rec, last = FakeRec(), dict(L._LAST_DRIVEN_TAB)
        with mock.patch.object(L, "get_active_recorder", lambda: rec), mock.patch.object(L.subprocess, "run", side_effect=AssertionError("desktop")), \
                mock.patch.dict(os.environ, {"HYPRLAND_INSTANCE_SIGNATURE": "x"}), mock.patch.object(L, "CdpPageClient", lambda ws: self.page):
            self.page = FakeCdp(NEXT)
            self.page.connect = self.page.close = lambda: None
            self.page.ws_url = TAB["ws_url"]
            self.page.opened_tabs = set
            res = B.run_bg_cdp_goal("press next", dict(TAB), session="s", vlm_client=FakeVlm(CLICK))
        self.assertEqual((res["status"], res["lane"], res["tier"], res["subtier"], res["target"]), ("done", "bg_cdp", 1, "cdp", "bg:s"))
        self.assertEqual((self.page.did, rec.steps, dict(L._LAST_DRIVEN_TAB)), (["click"], [], last))
        self.assertEqual(sorted(n for n in os.listdir(f"{self.td}/oma-use") if n.endswith(".log")), ["bg.log"])
        L._append_live_log("x")
        self.assertIn("live.log", os.listdir(f"{self.td}/oma-use"))

    def test_the_log_is_put_back_also_after_an_error(self):
        with self.assertRaises(ZeroDivisionError):
            self.go(cdp=mock.Mock(page_map=lambda: 1 / 0, screenshot_jpeg=lambda **k: 1 / 0, human_check=lambda: False, load_state=lambda: None))
        self.assertFalse(hasattr(L._LOG, "name"))

    def test_steps_are_told_and_a_given_recorder_gets_them(self):
        told, rec = [], FakeRec()
        self.go(CLICK, on_step=told.append, recorder=rec)
        self.assertEqual([(t["step"], t["subtier"], t["raw_action"], t["target_xy"]) for t in told], [(1, "cdp", "click", [94, 212])])  # on the control it named, not the 100,100 beside it
        self.assertEqual(len(rec.steps), 2)

    def test_how_many_steps(self):
        for given, want in ((None, 24), (0, 120), (3, 3)):
            with mock.patch.object(B, "run_live_cdp_goal", return_value={}) as run:
                B.run_bg_cdp_goal("g", TAB, session="s", max_steps=given)
            self.assertEqual(run.call_args.kwargs["max_steps"], want)

    def test_runs_wait_for_their_own_browser_only(self):
        inside, let = [], threading.Event()

        class Page(FakeCdp):
            def __init__(self, ws):
                super().__init__(NEXT)
                self.ws_url = ws

            def connect(self):
                inside.append(self.ws_url)
                let.wait(5)

            def close(self):
                pass

            opened_tabs = staticmethod(set)
        urls = ["ws://127.0.0.1:1001/devtools/page/a", "ws://127.0.0.1:1002/devtools/page/b", "ws://127.0.0.1:1001/devtools/page/c"]
        with mock.patch.object(L, "CdpPageClient", Page), L._LIVE_CDP_RUN_LOCK:  # a live run is on, too
            ts = [threading.Thread(target=B.run_bg_cdp_goal, args=("g", {**TAB, "ws_url": u}), kwargs={"session": "s", "vlm_client": FakeVlm()}) for u in urls]
            for t in ts:
                t.start()
                time.sleep(0.05)
            until(lambda: len(inside) == 2)
            time.sleep(0.1)
            self.assertEqual(inside, urls[:2])
            let.set()
            for t in ts:
                t.join(5)
        self.assertEqual(inside, urls)

    def test_safety(self):
        self.assertEqual(self.go(CLICK, cdp=FakeCdp())["status"], "blocked_safety")
        self.assertEqual(self.cdp.did, [])
        self.assertEqual(self.go(CLICK, cdp=FakeCdp(), confirm_irreversible=True)["status"], "done")
        allowed = R.SafetyPolicy(modes={**R.SafetyPolicy.default().modes, "destructive": "allow"}, allow={})
        self.assertEqual(self.go(CLICK, cdp=FakeCdp(), policy=allowed)["status"], "done")

    def test_always_holds_for_the_rest_of_a_run_with_its_own_policy(self):
        asked = []
        own = R.SafetyPolicy.default()
        with mock.patch.object(L, "load_safety_policy", side_effect=AssertionError("not the user's")):
            res = self.go(CLICK, CLICK, cdp=FakeCdp(), policy=own, approval_fn=lambda i: asked.append(i) or "always")
        self.assertEqual((res["status"], len(asked), self.cdp.did), ("done", 1, ["click", "click"]))

    def test_a_tab_the_page_opened_by_itself_does_not_end_the_run(self):
        page = FakeCdp(NEXT)
        page.connect = page.close = lambda: None
        page.ws_url, page.opened_tabs, page.fronted = TAB["ws_url"], set, 0
        page.is_hidden = lambda: page.fronted < 2

        def call(method, *a, **k):
            page.fronted += method == "Page.bringToFront"
            return {}
        page.call = call
        with mock.patch.object(L, "CdpPageClient", lambda ws: page):
            res = B.run_bg_cdp_goal("press next", dict(TAB), session="s", vlm_client=FakeVlm(CLICK))
        self.assertEqual((res["status"], page.did), ("done", ["click"]))


class OwnWindow(Browser):
    def test_a_window_beside_the_page_is_followed_in_a_hidden_session_only(self):
        for isolated, end in ((True, "/long"), (False, "/")):
            self.open("/")
            self.js("document.body.innerHTML = '<button style=\"position:fixed;left:0;top:0;width:300px;height:200px\" onclick=\"window.open(\\'/long\\',\\'_blank\\',\\'popup,width=400,height=400\\')\">Open</button>'")
            with mock.patch.object(L, "NEW_TAB_S", 2.0):
                res, _ = self.go("open it", {"action": "click", "x": 100, "y": 100}, path=None, isolated=isolated)
            self.assertTrue(res["url"].endswith(end), (isolated, res))


class Gate(Sandbox):
    INFO = {"category": "destructive", "domain": "a.example", "action": "click", "label": "Delete it", "can_always": True}

    def ask(self, cancel=None, **kw):
        self.told, self.got = [], []
        fn = B.gate_approval("s", cancel, on_wait=self.told.append, **kw)
        t = threading.Thread(target=lambda: self.got.append(fn(self.INFO)))
        t.start()
        self.addCleanup(t.join, 5)
        return t

    def test_the_question_says_where_and_what(self):
        t = self.ask()
        until(lambda: self.told)
        g, = approval.pending_gates()
        self.assertEqual([g[k] for k in ("origin", "category", "domain", "action", "label", "can_always")], ["bg:s", "destructive", "a.example", "click", "Delete it", True])
        self.assertEqual(self.told[0]["gate_id"], g["gate_id"])
        # Someone who speaks at the desk was not shown it
        v = V.VoiceController(cfg=V.VoiceConfig(), mode="live", rpc_fn=lambda *a, **k: {"ok": True})
        self.assertEqual(v._answer_gate_by_voice("approve", time.monotonic())["error"], "nothing is waiting for approval")
        self.assertTrue(approval.decide("once", g["gate_id"])["ok"])
        t.join(5)
        self.assertEqual((self.got, self.told[1:], approval.pending_gates()), (["once"], [None], []))

    def test_a_stop_and_the_time_limit_end_the_wait(self):
        stop = threading.Event()
        t = self.ask(stop)
        until(lambda: self.told)
        stop.set()
        t.join(5)
        self.assertEqual(self.got, ["cancel"])
        self.ask(timeout_s=0.1).join(5)
        self.assertEqual((self.got, approval.pending_gates()), (["timeout"], []))

    def test_without_a_place_for_the_question_the_answer_is_no(self):
        with mock.patch.object(approval, "ApprovalGate", side_effect=OSError):
            self.assertEqual(B.gate_approval("s")(self.INFO), "deny")


class Native(Sandbox):
    """What the older loop does in an app that is no browser."""

    def rpc(self, method, params=None):
        self.calls.append(method)
        if method == "ax.tree":
            name = self.names.pop(0) if len(self.names) > 1 else self.names[0]
            return {"ok": True, "items": [{"ref": 1, "name": name, "role": "button", "box": [50, 40, 100, 30], "cx": 100, "cy": 55}] if name else []}
        return {"ok": True, "fence": 1, "windows": [{"class": "org.example.Shop", "title": "Shop", "focused": True}], "monitors": [{"width": 800, "height": 600, "focused": True}]}

    def act(self, action, answer=None, ax=None, names=("Delete all",), cancel=None, **kw):
        self.calls, self.names, self.asked = [], list(names), []

        def ask(info):
            self.asked.append(info["label"])
            return answer(info) if callable(answer) else answer
        args = {"policy": R.SafetyPolicy.default(), **kw}
        guard = R.AskingGuard(ask, **args) if answer else R.SafetyGuard(**args)
        res = R.execute_action(self.rpc, "bg:s", action, self.rpc("state"), ax or [], guard, smooth_cursor=False, cancel_event=cancel)
        return res.get("status") or res.get("ok"), self.calls.count("input.click")

    def test_a_point_from_a_picture_is_checked_by_what_is_there(self):
        for kind in ("click", "double_click", "right_click", "click_type"):
            self.assertEqual(self.act({"action": kind, "x": 100, "y": 55, "text": "a"}), ("blocked_safety", 0), kind)
        self.assertEqual(self.act({"action": "click", "x": 100, "y": 55}, names=("Next",)), (True, 1))
        self.assertEqual(self.act({"action": "click", "x": 100, "y": 55}, names=("",)), (True, 1))  # an app without AT-SPI2
        self.assertEqual(self.act({"action": "click", "x": 100, "y": 55}, confirm_irreversible=True), (True, 1))
        self.assertNotIn("ax.tree", self.calls)

    def test_asking(self):
        click = {"action": "click", "x": 100, "y": 55}
        self.assertEqual((self.act(click, "deny"), self.asked), (("blocked_safety", 0), ["Delete all"]))
        self.assertEqual((self.act(click, "once"), self.asked), ((True, 1), ["Delete all"]))
        # Another control is there by the time the answer comes: that is another question
        self.assertEqual((self.act(click, lambda i: "once" if i["label"] == "Delete all" else "deny", names=("Delete all", "Delete account")), self.asked),
                         (("blocked_safety", 0), ["Delete all", "Delete account"]))
        never = R.SafetyPolicy(modes={**R.SafetyPolicy.default().modes, "destructive": "deny"}, allow={})
        self.assertEqual((self.act(click, "once", policy=never), self.asked), (("blocked_safety", 0), []))
        stop = threading.Event()
        self.assertEqual(self.act(click, lambda i: stop.set() or "cancel", cancel=stop), ("preempted", 0))

    def test_once_is_once(self):
        asked = []
        guard = R.AskingGuard(lambda i: asked.append(1) or "once", policy=R.SafetyPolicy.default())
        self.calls, self.names = [], ["Delete all"]
        for _ in range(2):
            R.execute_action(self.rpc, "bg:s", {"action": "click", "x": 100, "y": 55}, self.rpc("state"), [], guard, smooth_cursor=False)
        self.assertEqual((len(asked), self.calls.count("input.click")), (2, 2))


class Route(Sandbox):
    def goal(self, text="find the price", tab=TAB, res=None, **kw):
        kw.setdefault("vlm_config", R.VLMConfig())
        self.ran = []

        def run(goal, t, **k):
            self.ran.append((goal, t, k))
            return res or {"ok": True, "status": "done", "lane": "bg_cdp"}
        with mock.patch.object(B, "find_bg_tab", lambda st: tab), mock.patch.object(B, "run_bg_cdp_goal", run):
            return R.run_goal(text, session="s", rpc_fn=lambda m, p=None: {"ok": True, "windows": [], "monitors": []}, **kw)

    def test_a_page_gets_the_page_loop_with_everything_it_needs(self):
        stop, ask, rec = threading.Event(), (lambda i: "deny"), object()
        self.assertEqual(self.goal(cancel_event=stop, approval_fn=ask, recorder=rec, allow_auth=True, confirm_irreversible=True, max_steps=0)["lane"], "bg_cdp")
        goal, tab, k = self.ran[0]
        self.assertEqual((goal, tab, k["session"], k["max_steps"], k["allow_categories"], k["confirm_irreversible"]), ("find the price", TAB, "s", 0, ["auth"], True))
        self.assertTrue(k["cancel_event"] is stop and k["approval_fn"] is ask and k["recorder"] is rec and k["policy"])
        self.goal()
        self.assertIsNone(self.ran[0][2]["max_steps"])

    def test_everything_else_goes_where_it_went(self):
        self.assertEqual((self.goal(tab=None)["status"], self.ran), ("vlm_unconfigured", []))
        self.assertEqual(self.goal(res={"status": "no_vlm_configured", "ok": False})["status"], "vlm_unconfigured")
        with mock.patch.dict(os.environ, {"OMA_USE_BG_CDP": "0"}):
            self.assertEqual((self.goal()["status"], self.ran), ("vlm_unconfigured", []))
        self.assertEqual((self.goal(mode="live")["status"], self.ran), ("vlm_unconfigured", []))
        self.assertEqual((self.goal("click 5 5")["tier"], self.ran), (0, []))  # what needs no model stays as fast as it was

    def test_the_page_map_of_the_older_loop_is_for_swarm_slots(self):
        with mock.patch.object(B, "session_port", return_value=0) as port:
            R._cdp_eval("bg:work", "1")
            self.assertFalse(port.called)
            R._cdp_eval("bg:factory-slot-2", "1")
            port.assert_called_once_with("factory-slot-2")


class Swarm(Sandbox):
    def slot(self, **job):
        m = F.FactoryManager(max_slots=1, bg_bin="false", job_runner=lambda s: s._stop_event.wait(5))
        self.addCleanup(m.stop, stop_all=True)
        m.submit("delete it", url="https://a.example", keep_open=True, **job)
        return m, m._slots[1]

    def test_a_waiting_job_shows_and_keeps_its_slot(self):
        m, s = self.slot(ask=True)
        until(lambda: s.state == "running")
        self.assertTrue(s.job.ask)
        m._on_gate(s, {"gate_id": "g1", "category": "destructive", "action": "click", "label": "Delete"})
        st = m.status()["slots"][0]
        self.assertEqual((st["state"], st["gate_id"], st["safety_category"], st["safety_reason"]), ("safety_paused", "g1", "destructive", "Waiting for approval: click 'Delete'"))
        self.assertTrue(m.submit("another", keep_open=True)["queued"])
        m._on_gate(s, None)
        st = m.status()["slots"][0]
        self.assertEqual((st["state"], st["gate_id"], st["safety_category"]), ("running", "", ""))

    def test_the_browser_gets_its_port_from_the_session(self):
        m, s = self.slot()
        seen = []
        with mock.patch.object(m, "_bg_cmd", lambda *a, **k: seen.append(a) or mock.Mock(returncode=0)), mock.patch.object(F, "bg_swaymsg"), \
                mock.patch("oma_used_wayland.wait_shm_settle"), mock.patch.object(B, "session_port", side_effect=[0, 4321]):
            m._ensure_bg_started(s)
        self.assertEqual(s.cdp_port, 4321)
        self.assertFalse([x for a in seen for x in a if "remote-debugging" in str(x)])

    def test_the_run_can_ask_and_its_actions_are_counted(self):
        got = {}

        def run_goal(**k):
            got.update(k)
            k["on_step"]({"step": 3, "subtier": "cdp", "raw_action": "click", "target_xy": [500, 250], "action": {"label": "Buy"}})
            got["slot"] = m.status()["slots"][0]
            return {"ok": True, "status": "done"}
        with mock.patch.object(F.FactoryManager, "_ensure_bg_started", return_value="x"), mock.patch.object(R, "run_goal", run_goal):
            for ask in (True, False):
                m = F.FactoryManager(max_slots=1, bg_bin="false")
                m.submit("g", url="https://a.example", keep_open=True, ask=ask, size="1000x800")
                until(lambda: m.status()["slots"][0]["state"] == "done", 5)
                self.assertEqual(callable(got["approval_fn"]), ask)
                s = got["slot"]
                self.assertEqual((s["actions_count"], s["step"], s["cursor"], s["step_label"]), (1, 3, {"x": 500, "y": 200}, "Buy"))
                m.stop(stop_all=True)


if __name__ == "__main__":
    unittest.main()
