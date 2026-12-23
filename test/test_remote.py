"""`oma-use remote`: who may use it, what it answers, and that runs, questions and pictures are the ones asked for."""
import isolate  # noqa: F401  first: keeps logs out of ~/.local/state
import contextlib
import http.client
import io
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "lib"))
import oma_use_approval as approval  # noqa: E402
import oma_use_remote as M  # noqa: E402

ASK = {"category": "delete", "domain": "shop.example.com", "can_always": True, "action": "click", "label": "Delete draft"}
API = [("GET", "/api/health"), ("GET", "/api/sessions"), ("GET", "/api/gates"), ("GET", "/api/events"), ("GET", "/api/sessions/a/frame.jpg"),
       ("POST", "/api/sessions/a/run"), ("POST", "/api/sessions/a/stop"), ("POST", "/api/sessions/a/close"), ("POST", "/api/gates/0123456789abcdef/decide"),
       ("GET", "/api/nothing"), ("GET", "/api/")]


def until(ok, secs=5.0):
    end = time.monotonic() + secs
    while not (got := ok()):
        if time.monotonic() > end:
            raise AssertionError("waited too long")
        time.sleep(0.01)
    return got


class Runs:
    """Stands in for run_goal: a run lasts until the test ends it, or it is cancelled."""

    def __init__(self):
        self.calls, self.active, self.most, self.asks = [], 0, 0, False
        self.finish = threading.Event()
        self.result = {"status": "done", "summary": "42 euro", "url": "https://shop.example.com/end"}

    def __call__(self, goal, **kw):
        self.active += 1
        self.most = max(self.most, self.active)
        self.calls.append((goal, kw))
        try:
            kw["on_phase"]("thinking")
            kw["on_step"]({"subtier": "cdp", "action": {"kind": "click", "url": "https://shop.example.com/p", "title": "Shop"}})
            if self.asks:
                said = kw["approval_fn"](ASK)
                if said not in ("once", "always"):
                    return {"status": "preempted" if said == "cancelled" or kw["cancel_event"].is_set() else "blocked_safety", "error": "SafetyGuard: delete"}
            while not self.finish.wait(0.01):
                if kw["cancel_event"].is_set():
                    time.sleep(0.05)
                    kw["on_phase"]("late")
                    return {"status": "preempted"}
            return self.result
        finally:
            self.active -= 1


class FakeBridge(M.Bridge):
    def __init__(self, runs):
        self.displays, self.bg_calls, self.captures, self.jpeg = {}, [], 0, b"\xff\xd8 picture"
        super().__init__(rpc_fn=self.rpc, run_fn=runs, ask_timeout_s=20)

    def _bg(self, *args, timeout=30.0):
        self.bg_calls.append(args)
        name = args[1] if args[0] == "--session" else ""
        rc, out = 0, ""
        if args[0] == "sessions":
            out = json.dumps([{"session": n, "up": True} for n in self.displays])
        elif args[2] == "status":
            rc = 0 if name in self.displays else 1
        elif args[2] == "start":
            self.displays[name] = []
        elif args[2] == "run":
            self.displays[name].append(args[-1])
        elif args[2] == "stop":
            self.displays.pop(name, None)
        return subprocess.CompletedProcess(args, rc, out, "")

    def rpc(self, method, params=None):
        name = params["target"][3:]
        if method == "state":
            return {"ok": True, "windows": list(self.displays.get(name, []))}
        self.captures += 1
        self.asked = params
        with open(params["out_path"], "wb") as fh:
            fh.write(self.jpeg)
        return {"ok": True}


class Page:
    went = []

    def __init__(self, url):
        pass

    def connect(self):
        pass

    def close(self):
        pass

    def dispatch_navigate(self, url):
        self.went.append(url)

    def load_state(self):
        return ("https://x.example/", False, 10)


class Remote(unittest.TestCase):
    def setUp(self):
        td = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(td.cleanup)
        self.td = td.name
        Page.went = []
        for p in (mock.patch.dict(os.environ, {"XDG_STATE_HOME": self.td, "OMA_USE_GATES_DIR": f"{self.td}/gates", "OMA_USE_VERSION": "9.9"}),
                  mock.patch.object(M, "CdpPageClient", Page), mock.patch.object(M.shutil, "which", lambda b: "/usr/bin/" + b),
                  mock.patch.object(M.bg_cdp, "find_bg_tab", lambda st: {"ws_url": "ws://x"} if st["windows"] else None)):
            p.start()
            self.addCleanup(p.stop)
        self.token = M.make_token()
        self.runs = Runs()
        self.b = FakeBridge(self.runs)
        self.srv = M.Server("127.0.0.1", 0, self.b)
        t = threading.Thread(target=self.srv.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        t.start()

        def end():
            self.srv.shutdown()
            self.b.shutdown()
            self.srv.server_close()
        self.addCleanup(end)

    def ask(self, method, path, body=None, token=None, headers=None, raw=None):
        c = http.client.HTTPConnection("127.0.0.1", self.srv.server_port, timeout=10)
        h = dict(headers or {})
        if token != "":
            h.setdefault("Authorization", f"Bearer {token or self.token}")
        c.request(method, path, raw if raw is not None else json.dumps(body).encode() if body is not None else None, h)
        r = c.getresponse()
        data = r.read()
        c.close()
        self.head = dict(r.getheaders())
        return r.status, json.loads(data) if self.head.get("Content-Type") == "application/json" and data else data

    def stream(self, **headers):
        """The events so far, growing, as (kind, data)."""
        c = http.client.HTTPConnection("127.0.0.1", self.srv.server_port, timeout=20)
        c.request("GET", "/api/events", headers={"Authorization": f"Bearer {self.token}", **headers})
        r, got = c.getresponse(), []

        def read():
            kind = ""
            with contextlib.suppress(OSError, ValueError, AttributeError):
                for line in r:
                    if line.startswith(b"event: "):
                        kind = line[7:].decode().strip()
                    elif line.startswith(b"data: "):
                        got.append((kind, json.loads(line[6:])))
                got.append(("over", {}))
        threading.Thread(target=read, daemon=True).start()
        self.addCleanup(c.close)
        until(lambda: got)
        return got

    def view(self, name="a"):
        return next((s for s in self.ask("GET", "/api/sessions")[1]["sessions"] if s["session"] == name), {})

    def start(self, name="a", **body):
        code, got = self.ask("POST", f"/api/sessions/{name}/run", {"goal": "find the price", **body})
        self.assertEqual(code, 202, got)
        return got


class TestWhoMayUseIt(Remote):
    def test_every_route_needs_the_token(self):
        wrong = "0" * 64
        for method, path in API:
            for kw in ({"token": ""}, {"token": wrong}, {"token": self.token[:-1]}, {"headers": {"Authorization": f"Basic {self.token}"}},
                       {"headers": {"Authorization": "Bearer é"}}, {"headers": {"Authorization": "Bearer "}}):
                code, got = self.ask(method, path, {} if method == "POST" else None, **kw)
                self.assertEqual((code, got["ok"]), (401, False), (method, path, kw))
        self.assertEqual((self.b.bg_calls, self.runs.calls), ([], []))

    def test_token_in_the_address_only_where_a_header_cannot_be_sent(self):
        self.b.displays["a"] = []
        for method, path in API:
            if path.endswith(("/events", "frame.jpg")):
                continue
            self.assertEqual(self.ask(method, f"{path}?token={self.token}", token="")[0], 401, path)
        self.assertEqual(self.ask("GET", f"/api/sessions/a/frame.jpg?token={self.token}", token="")[0], 200)
        self.assertEqual(self.ask("GET", f"/api/events?token={'1' * 64}", token="")[0], 401)
        self.assertEqual(self.ask("POST", f"/api/events?token={self.token}", token="")[0], 401)

    def test_no_token_file_means_nobody(self):
        os.unlink(M.token_path())
        for token in ("", self.token):
            self.assertEqual(self.ask("GET", "/api/health", token=token)[0], 401)
        self.assertEqual(self.ask("GET", "/api/health", headers={"Authorization": "Bearer "})[0], 401)

    def test_file_is_private_and_kept(self):
        self.assertRegex(self.token, r"\A[0-9a-f]{64}\Z")
        self.assertEqual(stat.S_IMODE(os.stat(M.token_path()).st_mode), 0o600)
        self.assertEqual(M.make_token(), self.token)

    def test_file_others_could_read_or_a_link_is_not_trusted(self):
        os.chmod(M.token_path(), 0o644)
        self.assertEqual(self.ask("GET", "/api/health")[0], 401)
        new = M.make_token()
        self.assertNotEqual(new, self.token)
        self.assertEqual(stat.S_IMODE(os.stat(M.token_path()).st_mode), 0o600)
        os.rename(M.token_path(), f"{self.td}/elsewhere")
        os.symlink(f"{self.td}/elsewhere", M.token_path())
        self.assertEqual(M.read_token(), "")

    def test_a_new_token_locks_the_old_one_out_at_once(self):
        got = self.stream()
        new = M.make_token(rotate=True)
        self.assertEqual(self.ask("GET", "/api/health")[0], 401)
        self.assertEqual(self.ask("GET", "/api/health", token=new)[0], 200)
        until(lambda: got[-1][0] == "over")

    def test_token_is_never_logged(self):
        self.b.displays["a"] = []
        err = io.StringIO()
        with contextlib.redirect_stderr(err), contextlib.redirect_stdout(err):
            self.ask("GET", f"/api/sessions/a/frame.jpg?token={self.token}", token="")
            self.ask("GET", f"/{self.token}")
            self.runs.finish.set()
            self.start()
            until(lambda: self.view().get("status") == "done")
        self.assertEqual(err.getvalue(), "")
        for root, _, names in os.walk(self.td):
            for n in names:
                if n != "remote-token":
                    with open(os.path.join(root, n), "rb") as fh:
                        self.assertNotIn(self.token.encode(), fh.read(), n)

    def test_addresses(self):
        with mock.patch.object(M, "tailscale_ip", lambda: "100.100.1.2"):
            for asked, want in (("127.0.0.1", "127.0.0.1"), ("localhost", "127.0.0.1"), ("::1", "::1"), ("tailscale", "100.100.1.2"), ("100.100.1.2", "100.100.1.2")):
                self.assertEqual(M.bind_address(asked), want)
            for asked in ("0.0.0.0", "::", "192.168.1.5", "10.0.0.2", "8.8.8.8", "100.128.0.1", "100.64.9.9", "::ffff:0.0.0.0"):
                with self.assertRaises(ValueError, msg=asked):
                    M.bind_address(asked)
                self.assertEqual(M.bind_address(asked, allow_lan=True), str(M.ipaddress.ip_address(asked)))
            for asked in ("", "example.com", "127.0.0.1:80"):
                with self.assertRaises(ValueError):
                    M.bind_address(asked, allow_lan=True)
        with mock.patch.object(M, "tailscale_ip", lambda: ""), self.assertRaises(ValueError):
            M.bind_address("tailscale", allow_lan=True)

    def test_tailscale_address_is_looked_up(self):
        for out, want in (("100.101.2.3\n", "100.101.2.3"), ("192.168.1.1\n100.64.0.1\n", "100.64.0.1"), ("no address\n", ""), ("", "")):
            with mock.patch.object(M.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, out, "")):
                self.assertEqual(M.tailscale_ip(), want)
        with mock.patch.object(M.subprocess, "run", side_effect=FileNotFoundError):
            self.assertEqual(M.tailscale_ip(), "")

    def test_serve_refuses_an_open_address(self):
        err = io.StringIO()
        with contextlib.redirect_stderr(err), mock.patch.object(M, "serve") as serve:
            self.assertEqual(M.main(["serve", "--bind", "0.0.0.0"]), 2)
            self.assertFalse(serve.called)
            self.assertIn("--allow-lan", err.getvalue())
            M.main(["serve", "--bind", "0.0.0.0", "--allow-lan"])
            M.main([])
        self.assertEqual([c.args[:2] for c in serve.call_args_list], [("0.0.0.0", 8789), ("127.0.0.1", 8789)])


class TestRequests(Remote):
    def test_session_names(self):
        for name in ("..", "%2e%2e", "..%2f..%2fetc", "a%2fb", "a.b", "a%00", "a%0a", "%C3%A9", "x" * 33, "a%20b", ""):
            for method, what in (("GET", "frame.jpg"), ("POST", "run"), ("POST", "stop"), ("POST", "close")):
                code, _ = self.ask(method, f"/api/sessions/{name}/{what}", {"goal": "x"} if method == "POST" else None)
                self.assertEqual(code, 400, (name, what))
        self.assertEqual((self.b.bg_calls, self.runs.calls), ([], []))

    def test_unknown_things(self):
        for method, path, code in (("GET", "/api/nothing", 404), ("GET", "/etc/passwd", 404), ("GET", "/../lib/oma_use_remote.py", 404), ("POST", "/", 405),
                                   ("GET", "/api/sessions/a/run", 404), ("POST", "/api/sessions/a/frame.jpg", 404), ("POST", "/api/sessions/a/stop", 404),
                                   ("POST", "/api/sessions/a/close", 404), ("GET", "/api/sessions/a/frame.jpg", 404), ("POST", "/api/gates/xyz/decide", 400)):
            self.assertEqual(self.ask(method, path, {} if method == "POST" else None)[0], code, path)

    def test_bodies(self):
        run = "/api/sessions/a/run"
        for body in ({}, {"goal": ""}, {"goal": "  "}, {"goal": 5}, {"goal": "x" * 4001}, {"goal": "x", "url": "file:///etc/passwd"}, {"goal": "x", "url": "javascript:alert(1)"},
                     {"goal": "x", "url": "--no-sandbox"}, {"goal": "x", "url": "https://a b"}, {"goal": "x", "url": 7}, {"goal": "x", "ask": "no"}, {"goal": "x", "replace": 1}):
            self.assertEqual(self.ask("POST", run, body)[0], 400, body)
        for raw in (b"nonsense", b"[1]", b"\xff", b"[" * 60000):
            self.assertEqual(self.ask("POST", run, raw=raw)[0], 400, raw[:9])
        self.assertEqual(self.ask("POST", run, raw=b"x" * (M.BODY_MAX + 1))[0], 413)
        self.assertEqual(self.ask("POST", run, headers={"Content-Length": "-4"})[0], 413)
        self.assertEqual(self.runs.calls, [])

    def test_other_sites_cannot_read_or_frame_it(self):
        self.ask("GET", "/api/health", headers={"Origin": "https://evil.example"})
        self.assertFalse([k for k in self.head if k.lower().startswith("access-control")])
        self.assertEqual((self.head["Cache-Control"], self.head["X-Frame-Options"]), ("no-store", "DENY"))

    def test_health(self):
        self.b.displays["a"] = []
        self.assertEqual(self.ask("GET", "/api/health")[1], {"ok": True, "version": "9.9", "sessions_active": 1, "pending_gates": 0})

    def test_a_failure_tells_no_details(self):
        with mock.patch.object(self.b, "health", side_effect=RuntimeError("secret")):
            code, got = self.ask("GET", "/api/health")
        self.assertEqual((code, got), (500, {"ok": False, "error": "internal error"}))


class TestRuns(Remote):
    def test_from_nothing_to_an_answer(self):
        got = self.stream()
        self.start(url="https://shop.example.com/")
        until(lambda: self.view().get("last_url"))
        v = self.view()
        self.assertEqual((v["running"], v["status"], v["phase"], v["goal"], v["last_title"], v["step"]), (True, "running", "acting", "find the price", "Shop", 1))
        self.assertEqual(self.b.displays, {"a": ["https://shop.example.com/"]})
        self.runs.finish.set()
        until(lambda: got[-1][0] == "run.end")
        v = self.view()
        self.assertEqual((v["running"], v["status"], v["answer"], v["last_url"], v["phase"]), (False, "done", "42 euro", "https://shop.example.com/end", ""))
        self.assertEqual([k for k, _ in got], ["hello", "run.start", "run.phase", "run.phase", "run.end"])
        self.assertEqual([d.get("phase") for _, d in got[1:]], ["starting", "thinking", "acting", ""])
        self.assertEqual((got[-1][1]["answer"], got[-1][1]["last_url"], got[-1][1]["session"]), ("42 euro", "https://shop.example.com/end", "a"))
        goal, kw = self.runs.calls[0]
        self.assertEqual((goal, kw["session"], kw["approval_fn"] is not None), ("find the price", "a", True))
        self.assertEqual({k for k, d in got for _ in [0] if d["type"] != k}, set())

    def test_page_that_is_open_is_used(self):
        self.b.displays["a"] = ["there"]
        self.runs.finish.set()
        self.start()
        until(lambda: self.view()["status"] == "done")
        self.assertEqual((self.b.displays["a"], Page.went), (["there"], []))
        self.start(url="https://b.example/")
        until(lambda: self.view()["status"] == "done" and len(self.runs.calls) == 2)
        self.assertEqual((self.b.displays["a"], Page.went), (["there"], ["https://b.example/"]))

    def test_no_address_and_no_page_starts_at_a_search_page(self):
        self.runs.finish.set()
        self.start()
        until(lambda: self.runs.calls)
        self.assertEqual(self.b.displays["a"], [M.START_PAGE])

    def test_steering_replaces_the_run_and_never_runs_two(self):
        got = self.stream()
        first = self.start()
        until(lambda: self.runs.calls)
        second = self.start(goal="something else")
        self.assertTrue(second["replaced"])
        until(lambda: len(self.runs.calls) == 2)
        self.assertEqual((self.runs.most, self.view()["goal"], self.view()["running"]), (1, "something else", True))
        self.runs.finish.set()
        until(lambda: got[-1][0] == "run.end" and got[-1][1]["run_id"] == second["run_id"])
        ends = [(d["run_id"], d["status"], d["goal"]) for k, d in got if k == "run.end"]
        self.assertNotIn("late", [d.get("phase") for _, d in got])
        self.assertEqual(ends, [(first["run_id"], "replaced", "find the price"), (second["run_id"], "done", "something else")])

    def test_a_run_replaced_before_it_began_does_nothing(self):
        self.start()
        until(lambda: self.runs.calls)
        self.start(goal="two")
        self.start(goal="three")
        self.runs.finish.wait(0.3)
        self.runs.finish.set()
        until(lambda: self.view()["status"] == "done")
        self.assertEqual([g for g, _ in self.runs.calls][-1], "three")
        self.assertNotIn("two", [g for g, _ in self.runs.calls])

    def test_replace_false_leaves_the_run(self):
        self.start()
        self.assertEqual(self.ask("POST", "/api/sessions/a/run", {"goal": "x", "replace": False})[0], 409)
        self.assertEqual((self.view()["goal"], self.view()["running"]), ("find the price", True))

    def test_stop(self):
        self.start()
        until(lambda: self.runs.calls)
        self.assertEqual(self.ask("POST", "/api/sessions/a/stop")[1], {"ok": True, "session": "a", "stopped": True, "ended": True})
        self.assertEqual((self.view()["status"], self.view()["running"], self.view()["answer"], self.runs.active), ("stopped", False, "", 0))
        self.assertEqual(self.ask("POST", "/api/sessions/a/stop")[1]["stopped"], False)

    def test_close_waits_for_the_run_and_takes_the_display_down(self):
        got = self.stream()
        self.start()
        until(lambda: self.runs.calls)
        stopped_at = []
        real = self.b._bg
        self.b._bg = lambda *a, **k: (stopped_at.append(self.runs.active) if a[-1] == "stop" else None, real(*a, **k))[1]
        self.assertEqual(self.ask("POST", "/api/sessions/a/close")[1], {"ok": True, "session": "a", "closed": True})
        self.assertEqual((stopped_at, self.b.displays, self.view()), ([0], {}, {}))
        until(lambda: got[-1][0] == "session.closed")

    def test_swarm_sessions_are_not_ours(self):
        self.b.displays["factory-slot-1"] = ["x"]
        for what in ("run", "stop", "close"):
            self.assertEqual(self.ask("POST", f"/api/sessions/factory-slot-1/{what}", {"goal": "x"})[0], 409)
        self.assertEqual(self.ask("GET", "/api/sessions/factory-slot-1/frame.jpg")[0], 200)
        self.assertIn("factory-slot-1", self.b.displays)

    def test_a_run_that_breaks_says_so(self):
        with mock.patch.object(self.b, "_ready", side_effect=RuntimeError("no browser")):
            self.start()
            until(lambda: self.view()["status"] == "error")
        self.assertIn("no browser", self.view()["answer"])

    def test_shutdown_stops_runs(self):
        self.start()
        until(lambda: self.runs.calls)
        self.b.shutdown()
        self.assertEqual(self.runs.active, 0)
        self.assertEqual(self.ask("POST", "/api/sessions/a/run", {"goal": "x"})[0], 503)


class TestQuestions(Remote):
    def setUp(self):
        super().setUp()
        self.runs.asks = True

    def gate(self):
        return until(lambda: self.ask("GET", "/api/gates")[1]["gates"])[0]

    def test_yes(self):
        got = self.stream()
        self.start()
        g = self.gate()
        self.assertEqual({k: g[k] for k in ASK}, ASK)
        self.assertEqual((g["session"], g["origin"], 15 < g["expires_in_s"] <= 20, "pid" in g), ("a", "bg:a", True, False))
        until(lambda: self.view()["phase"] == "waiting")
        self.assertEqual(self.view()["pending_gate"]["gate_id"], g["gate_id"])
        self.assertEqual(self.ask("GET", "/api/health")[1]["pending_gates"], 1)
        self.assertEqual(self.ask("POST", f"/api/gates/{g['gate_id']}/decide", {"decision": "once"})[1], {"ok": True, "gate_id": g["gate_id"], "decision": "once"})
        self.runs.finish.set()
        until(lambda: got[-1][0] == "run.end" and [k for k, _ in got].count("gate.resolved"))
        self.assertEqual(self.view()["status"], "done")
        told = [(k, d["gate"]["gate_id"], d["gate"].get("answer")) for k, d in got if k.startswith("gate.")]
        self.assertEqual(told, [("gate.pending", g["gate_id"], None), ("gate.resolved", g["gate_id"], "once")])
        self.assertIn(self.ask("POST", f"/api/gates/{g['gate_id']}/decide", {"decision": "once"})[0], (404, 409))

    def test_no(self):
        got = self.stream()
        self.start()
        self.ask("POST", f"/api/gates/{self.gate()['gate_id']}/decide", {"decision": "deny"})
        until(lambda: self.view()["status"] == "blocked_safety")
        self.assertEqual((self.view()["answer"], self.view()["pending_gate"]), ("You said no, so I stopped there.", None))
        until(lambda: "run.end" in [k for k, _ in got])
        phases = [d["phase"] for k, d in got if k.startswith("run.")]
        self.assertEqual(phases[phases.index("waiting"):], ["waiting", ""])

    def test_only_the_three_answers(self):
        self.start()
        gid = self.gate()["gate_id"]
        for body in ({}, {"decision": "yes"}, {"decision": True}, {"decision": ["once"]}):
            self.assertEqual(self.ask("POST", f"/api/gates/{gid}/decide", body)[0], 400)
        self.assertEqual(self.ask("POST", "/api/gates/0123456789abcdef/decide", {"decision": "once"})[0], 404)
        self.assertEqual(self.gate()["gate_id"], gid)
        self.assertEqual(self.ask("POST", "/api/gates/..%2fx/decide", {"decision": "once"})[0], 400)

    def test_stop_takes_the_question_back(self):
        got = self.stream()
        self.start()
        self.gate()
        self.ask("POST", "/api/sessions/a/stop")
        self.assertEqual((self.view()["status"], self.ask("GET", "/api/gates")[1]["gates"]), ("stopped", []))
        until(lambda: "gate.resolved" in [k for k, _ in got])

    def test_without_ask_there_is_no_question(self):
        self.runs.asks = False
        self.start(ask=False)
        until(lambda: self.runs.calls)
        self.assertIsNone(self.runs.calls[0][1]["approval_fn"])

    def test_questions_of_runs_started_elsewhere(self):
        got = self.stream()
        gate = approval.ApprovalGate("send", "mail.example", False, timeout_s=20, origin="bg:other", action="click", label="Send")
        self.addCleanup(gate.close)
        until(lambda: got[-1][0] == "gate.pending")
        self.assertEqual(got[-1][1]["session"], "other")
        self.assertEqual(self.ask("POST", f"/api/gates/{gate.gate_id}/decide", {"decision": "always"})[0], 400)
        self.assertEqual(self.ask("POST", f"/api/gates/{gate.gate_id}/decide", {"decision": "deny"})[0], 200)
        self.assertEqual(gate.wait(None), "deny")
        gate.close()
        until(lambda: got[-1][0] == "gate.resolved")
        self.assertEqual(got[-1][1]["gate"]["answer"], "deny")


class TestPictures(Remote):
    def setUp(self):
        super().setUp()
        self.b.displays["a"] = []

    def test_size_and_quality(self):
        for q, want in (("", (960, 65)), ("?w=480&q=40", (480, 40)), ("?w=99999&q=0", (1920, 20)), ("?w=1&q=100", (160, 90)), ("?w=-5&q=x", (960, 65))):
            self.b._sessions.clear()
            code, data = self.ask("GET", f"/api/sessions/a/frame.jpg{q}")
            self.assertEqual((code, data, self.head["Content-Type"]), (200, self.b.jpeg, "image/jpeg"))
            self.assertEqual((self.b.asked["scale_width"], self.b.asked["jpeg_quality"], self.b.asked["target"]), (*want, "bg:a"))

    def test_many_who_ask_share_one_picture(self):
        with mock.patch.object(M, "FRAME_EVERY_S", 30):
            ts = [threading.Thread(target=self.b.frame, args=("a", 960, 65)) for _ in range(12)]
            [t.start() for t in ts]
            [t.join() for t in ts]
            self.assertEqual(self.b.captures, 1)
            self.b.frame("a", 480, 65)
            self.assertEqual(self.b.captures, 2)
        with mock.patch.object(M, "FRAME_EVERY_S", 0):
            self.b.frame("a", 480, 65)
        self.assertEqual(self.b.captures, 3)

    def test_same_picture_is_not_sent_twice(self):
        self.ask("GET", "/api/sessions/a/frame.jpg")
        tag = {"If-None-Match": self.head["ETag"]}
        self.assertEqual(self.ask("GET", "/api/sessions/a/frame.jpg", headers=tag), (304, b""))
        self.b.jpeg = b"\xff\xd8 another"
        with mock.patch.object(M, "FRAME_EVERY_S", 0):
            self.assertEqual(self.ask("GET", "/api/sessions/a/frame.jpg", headers=tag)[0], 200)

    def test_no_picture(self):
        self.b.jpeg = b""
        self.assertEqual(self.ask("GET", "/api/sessions/a/frame.jpg")[0], 503)
        self.assertEqual(os.listdir(self.b._tmp), [])


class TestStreams(Remote):
    def test_starts_with_everything_and_keeps_alive(self):
        self.b.displays["a"] = []
        with mock.patch.object(M, "HEARTBEAT_S", 0):
            c = http.client.HTTPConnection("127.0.0.1", self.srv.server_port, timeout=10)
            c.request("GET", f"/api/events?token={self.token}")
            r = c.getresponse()
            text = b""
            while b": still here" not in text:
                text += r.readline()
            c.close()
        self.assertEqual(r.getheader("Content-Type"), "text/event-stream")
        self.assertIn(b"event: hello", text)
        self.assertEqual(json.loads(re.search(rb"data: (.*)", text).group(1))["sessions"][0]["session"], "a")

    def test_limits(self):
        with mock.patch.object(M, "STREAMS_MAX", 1):
            q = self.b.subscribe()
            self.assertEqual(self.ask("GET", "/api/events")[0], 503)
        for i in range(300):  # it never reads
            self.b.tell("run.phase", n=i)
        self.assertEqual((self.b._streams, q.get_nowait()), ([], None))


class TestPage(Remote):
    def test_page(self):
        code, page = self.ask("GET", "/", token="")
        text = page.decode()
        self.assertEqual((code, self.head["Content-Type"]), (200, "text/html; charset=utf-8"))
        self.assertNotIn(self.token, text)
        self.assertEqual(re.findall(r"(?:src|href)=[\"']?((?:https?:)?//[^\"' >]+)", text), [])
        policy = self.head["Content-Security-Policy"]
        for part in ("default-src 'none'", "script-src 'sha256-", "frame-ancestors 'none'"):
            self.assertIn(part, policy)
        self.assertNotIn("unsafe", policy)
        for path, kind in (("/manifest.webmanifest", "application/manifest+json"), ("/icon.svg", "image/svg+xml")):
            self.assertEqual((self.ask("GET", path, token="")[0], self.head["Content-Type"]), (200, kind))

    @unittest.skipUnless(shutil.which("node"), "needs node")
    def test_script_parses(self):
        with open(os.path.join(os.path.dirname(M.__file__), "oma_use_remote.html"), encoding="utf-8") as fh:
            script = re.search(r"<script>(.*?)</script>", fh.read(), re.S).group(1)
        got = subprocess.run(["node", "--check", "-"], input=script, capture_output=True, text=True)
        self.assertEqual(got.returncode, 0, got.stderr)


class TestCommands(Remote):
    def out(self, *args):
        o, e = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(o), contextlib.redirect_stderr(e):
            code = M.main(list(args))
        return code, o.getvalue().strip(), e.getvalue()

    def test_token_url_status(self):
        self.assertEqual(self.out("token"), (0, self.token, ""))
        code, url, err = self.out("url")
        self.assertEqual((code, url), (0, f"http://127.0.0.1:8789/#token={self.token}"))
        self.assertIn("not running", err)
        self.assertEqual(self.out("status")[:2], (1, "DOWN"))
        with open(M._where_path(), "w", encoding="utf-8") as fh:
            json.dump({"host": "127.0.0.1", "port": self.srv.server_port, "pid": 1}, fh)
        self.assertEqual(self.out("url"), (0, f"http://127.0.0.1:{self.srv.server_port}/#token={self.token}", ""))
        code, text, _ = self.out("status")
        self.assertEqual((code, text), (0, f"UP  http://127.0.0.1:{self.srv.server_port}  sessions:0  waiting:0"))
        code, text, _ = self.out("status", "--json")
        self.assertTrue(json.loads(text)["running"])
        self.assertNotIn(self.token, text)
        self.assertNotEqual(self.out("token", "--rotate")[1], self.token)

    def test_the_server_itself(self):
        env = {**os.environ, "OMA_USE_CONFIG": f"{self.td}/none.toml"}
        exe = os.path.join(os.path.dirname(M.__file__), "..", "bin", "oma-use")
        p = subprocess.Popen([exe, "remote", "serve", "--port", "0", "--socket", f"{self.td}/no.sock"], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env)
        try:
            line = p.stdout.readline()
            self.assertRegex(line, r"listening on http://127\.0\.0\.1:\d+$")
            self.assertEqual(subprocess.run([exe, "remote", "status"], env=env, capture_output=True).returncode, 0)
        finally:
            p.terminate()
            out, err = p.communicate(timeout=20)
        self.assertEqual((p.returncode, err), (0, ""))
        self.assertNotIn(self.token, line + out)
        self.assertFalse(os.path.exists(M._where_path()))


class FromThePhone(Remote):
    """The phone's "do it on my computer" lane, against this server."""

    def test_a_goal_from_the_phone_starts_a_run(self):
        import oma_use_android as android
        at = f"http://127.0.0.1:{self.srv.server_port}"
        got = android.run_on_computer("compare five laptops", at, self.token)
        self.assertEqual((got["ok"], got["status"], got["session"]), (True, "started", "phone"))
        until(lambda: self.runs.calls)
        self.assertEqual(self.runs.calls[0][0], "compare five laptops")
        self.runs.finish.set()
        self.assertFalse(android.run_on_computer("x", at, "not-the-token")["ok"])
        self.assertEqual(len(self.runs.calls), 1)


if __name__ == "__main__":
    unittest.main()
