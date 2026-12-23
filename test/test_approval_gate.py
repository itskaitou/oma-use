#!/usr/bin/env python3
"""Pause-and-resume approval gate, safety modes, and who may answer (offline fakes)."""
from __future__ import annotations

import isolate  # noqa: F401
import contextlib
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

LIB = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "lib")
sys.path.insert(0, LIB)
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from blank_page import BlankPage  # noqa: E402
import oma_use_approval as approval  # noqa: E402
import oma_use_cdp_live as live  # noqa: E402
import oma_use_runner as runner  # noqa: E402
import oma_use_telemetry as telemetry  # noqa: E402
import oma_use_voice as voice  # noqa: E402

DELETE = {"action": "click", "x": 100, "y": 100}
ITEM = {"id": 1, "name": "Delete account", "x": 60, "y": 85, "cx": 100, "cy": 100, "w": 80, "h": 30, "role": "btn"}


class FakeCdp(BlankPage):
    def __init__(self, item=None, url="https://shop.example.com/p", target=None):
        self.item, self.url, self.did = dict(item or ITEM), url, []
        self.target = target or {"url": url, "name": self.item["name"], "role": self.item["role"], "near": "box"}

    def page_map(self):
        return {"url": self.url, "title": "Example", "vw": 640, "vh": 400, "visible": [dict(self.item)], "offscreen": []}

    def screenshot_jpeg(self, max_width=1024, quality=70):
        return b"\xff\xd8\xff\xd9", 640, 400

    def action_target(self, x=None, y=None, el_id=None):
        return dict(self.target) if self.target else None

    def locate_offscreen(self, el_id):
        return None

    def dispatch_wheel(self, *a):
        self.did.append("wheel")

    def dispatch_click(self, *a, **k):
        self.did.append("click")

    def dispatch_text(self, text, **k):
        self.did.append(f"text:{text}")

    def dispatch_key(self, combo):
        self.did.append(f"key:{combo}")

    def dispatch_navigate(self, url):
        self.did.append("navigate")


class FakeVlm:
    def __init__(self, *acts):
        self.acts, self.n = list(acts), 0

    def next_action(self, **kw):
        self.n += 1
        return dict(self.acts.pop(0)) if self.acts else {"action": "done", "summary": "ok"}


class FakeRec:
    def __init__(self):
        self.steps, self.ended, self.paused = [], [], []

    def begin_run(self, **k):
        return 1

    def record_step(self, **k):
        self.steps.append(k)

    def end_run(self, **k):
        self.ended.append(k)

    def pause_video_sensitive(self, reason=""):
        self.paused.append(reason)


class GateCase(unittest.TestCase):
    def setUp(self) -> None:
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.td = td.name
        self.cfg = os.path.join(self.td, "config.toml")
        env = mock.patch.dict(os.environ, {
            "OMA_USE_CONFIG": self.cfg, "OMA_USE_GATES_DIR": os.path.join(self.td, "gates"),
            "XDG_STATE_HOME": os.path.join(self.td, "state"), "OMA_USE_BAR_STATUS": "1",
        })
        env.start()
        self.addCleanup(env.stop)

    def run_live(self, *acts, cdp=None, approve=None, mode="ask", cancel=None, max_steps=3):
        cdp = cdp or FakeCdp()
        self.asked, self.rec = [], FakeRec()

        def ask(info):
            self.asked.append(info)
            return approve(info) if callable(approve) else approve

        res = live.run_live_cdp_goal(
            "do it", {"ws_url": "ws://127.0.0.1:1/p", "url": cdp.url, "title": "Example"}, max_steps=max_steps,
            vlm_client=FakeVlm(*acts), cdp_client=cdp, recorder=self.rec, cancel_event=cancel,
            approval_fn=ask if approve else None, safety_mode_fn=lambda: mode,
        )
        return res, cdp.did

    def controller(self):
        return voice.VoiceController(cfg=voice.VoiceConfig(), mode="live", rpc_fn=lambda *a, **k: {"ok": True})

    def safety(self):
        return telemetry.read_bar_status().get("safety") or {}

    def open_card(self, ctrl, cancel=None, **info):
        """Start _ask_approval in a thread; returns (thread, answers, card)."""
        out: list[str] = []
        base = {"category": "destructive", "domain": "shop.example.com", "action": "click", "label": "Delete account", "can_always": True}
        t = threading.Thread(target=lambda: out.append(ctrl._ask_approval({**base, **info}, cancel or threading.Event())), daemon=True)
        t.start()
        end = time.monotonic() + 3
        while not self.safety().get("paused") and time.monotonic() < end:
            time.sleep(0.01)
        card = self.safety()
        self.assertTrue(card.get("paused"))
        return t, out, card


class TestLiveGate(GateCase):
    def test_approve_once_runs_that_action_and_resumes(self) -> None:
        res, did = self.run_live(DELETE, approve="once")
        self.assertEqual((res["status"], did, len(self.asked)), ("done", ["click"], 1))
        self.assertEqual({k: self.asked[0][k] for k in ("category", "domain", "label", "can_always")},
                         {"category": "destructive", "domain": "shop.example.com", "label": "Delete account", "can_always": True})
        # once means once: the same action later asks again
        res, did = self.run_live(DELETE, DELETE, approve="once")
        self.assertEqual((did, len(self.asked)), (["click", "click"], 2))
        self.assertFalse(os.path.exists(self.cfg))

    def test_always_persists_for_that_domain_only(self) -> None:
        with open(self.cfg, "w", encoding="utf-8") as fh:
            fh.write('[vlm]\nmodel = "m"\n')
        os.chmod(self.cfg, 0o600)
        res, did = self.run_live(DELETE, DELETE, approve="always")
        self.assertEqual((res["status"], did, len(self.asked)), ("done", ["click", "click"], 1))
        self.assertEqual(runner.load_safety_policy().allow, {"destructive": ["shop.example.com"]})
        self.assertEqual(os.stat(self.cfg).st_mode & 0o777, 0o600)
        for url in ("https://other.example/p?x=shop.example.com", "https://evil-shop.example.com/", "https://shop.example.com.evil.example/"):
            res, did = self.run_live(DELETE, cdp=FakeCdp(url=url), approve="deny")
            self.assertEqual((res["status"], did), ("blocked_safety", []), url)

    def test_privilege_can_never_be_always_allowed(self) -> None:
        cdp = FakeCdp({**ITEM, "name": "sudo password"})
        act = {"action": "click_type", "x": 100, "y": 100, "text": "x"}
        self.run_live(act, cdp=cdp, approve="deny")
        self.assertEqual((self.asked[0]["category"], self.asked[0]["can_always"]), ("privilege", False))
        self.run_live(act, act, cdp=cdp, approve="always")
        self.assertEqual(len(self.asked), 2)  # asked again: nothing was remembered
        self.assertFalse(os.path.exists(self.cfg))
        with self.assertRaises(ValueError):
            runner.allow_domain("privilege", "shop.example.com")
        gate = approval.ApprovalGate("privilege", "shop.example.com", False)
        self.addCleanup(gate.close)
        self.assertFalse(approval.decide("always", gate.gate_id)["ok"])
        self.assertEqual(gate.wait(self._set()), "cancel")  # still unanswered

    @staticmethod
    def _set() -> threading.Event:
        e = threading.Event()
        e.set()
        return e

    def test_deny_timeout_cancel_never_execute(self) -> None:
        for answer, status in (("deny", "blocked_safety"), ("timeout", "blocked_safety"), ("cancel", "preempted"), ("junk", "blocked_safety")):
            res, did = self.run_live(DELETE, approve=answer)
            self.assertEqual((res["status"], did, self.rec.ended[0]["status"]), (status, [], status), answer)
        ev = threading.Event()  # stopped while the approval was on its way
        res, did = self.run_live(DELETE, approve=lambda i: ev.set() or "once", cancel=ev)
        self.assertEqual((res["status"], did), ("preempted", []))
        res, did = self.run_live(DELETE)  # nobody to ask
        self.assertEqual((res["status"], did), ("blocked_safety", []))

    def test_changed_page_makes_the_approval_stale(self) -> None:
        cdp = FakeCdp()

        def swap(info):
            cdp.target = {**cdp.target, "near": "Delete all 12 projects"}
            return "once"
        res, did = self.run_live(DELETE, cdp=cdp, approve=swap)
        self.assertEqual((res["status"], did), ("done", []))
        self.assertIn("page changed", self.rec.steps[0]["outcome"])

        def gone(info):
            cdp.target = None
            return "once"
        res, did = self.run_live(DELETE, cdp=cdp, approve=gone)
        self.assertEqual(did, [])

    def test_policy_deny_never_asks(self) -> None:
        with open(self.cfg, "w", encoding="utf-8") as fh:
            fh.write('[safety]\ndestructive = "deny"\n')
        for mode in ("ask", "auto"):
            res, did = self.run_live(DELETE, approve="once", mode=mode)
            self.assertEqual((res["status"], did, self.asked), ("blocked_safety", [], []), mode)

    def test_read_only_reads_but_never_acts(self) -> None:
        plain = {**ITEM, "name": "Show more"}
        for act in ({"action": "click", "x": 100, "y": 100}, {"action": "click_type", "x": 1, "y": 1, "text": "a"}, {"action": "scroll_click", "id": 1},
                    {"action": "type", "text": "a"}, {"action": "key", "combo": "Return"}, {"action": "navigate", "url": "https://a.example"},
                    {"action": "Click ", "x": 100, "y": 100}, {"action": "made_up"}):
            res, did = self.run_live(act, cdp=FakeCdp(plain), approve="once", mode="read_only")
            self.assertEqual((res["status"], res["category"], did, self.asked), ("blocked_safety", "read_only", [], []), act)
        res, did = self.run_live({"action": "scroll", "dy": 300}, cdp=FakeCdp(plain), mode="read_only")
        self.assertEqual((res["status"], did), ("done", ["wheel"]))

    def test_auto_passes_ordinary_risk_but_not_passwords_or_privilege(self) -> None:
        for name in ("Delete account", "Place order", "Publish"):
            res, did = self.run_live(DELETE, cdp=FakeCdp({**ITEM, "name": name}), approve="deny", mode="auto")
            self.assertEqual((res["status"], did, self.asked), ("done", ["click"], []), name)
        typed = {"action": "click_type", "x": 100, "y": 100, "text": "x"}
        for item, act, cat in (
            ({**ITEM, "name": "", "role": "password"}, typed, "auth"),
            ({**ITEM, "name": "sudo password"}, typed, "privilege"),
            ({**ITEM, "name": "Publish sudo password"}, typed, "privilege"),  # an allowed category hides nothing
        ):
            res, did = self.run_live(act, cdp=FakeCdp(item), approve="deny", mode="auto")
            self.assertEqual((res["status"], did, self.asked[0]["category"]), ("blocked_safety", [], cat), item)

    def test_typing_into_focused_password_is_gated_and_never_logged(self) -> None:
        cdp = FakeCdp({**ITEM, "name": "Show more"}, target={"url": "u", "name": "", "role": "password", "near": ""})
        act = {"action": "type", "text": "hunter2-secret", "_raw_vlm": '{"text":"hunter2-secret"}'}
        logs: list[str] = []
        with mock.patch.object(live, "_append_live_log", logs.append), mock.patch.object(live, "log_event", lambda *a, **k: logs.append(repr((a, k)))):
            res, did = self.run_live(act, cdp=cdp, approve="deny")
            self.assertEqual((res["status"], did), ("blocked_safety", []))
            res, did = self.run_live(act, cdp=cdp, approve="once")
        self.assertEqual(did, ["text:hunter2-secret"])
        self.assertNotIn("hunter2", repr((logs, self.rec.steps, res)))
        self.assertEqual(self.rec.paused, ["safety_auth"])


class TestRealPage(GateCase):
    def test_gate_in_a_real_browser_page(self) -> None:
        from test_skydive_stage import _headless_page

        path = os.path.join(self.td, "p.html")
        with open(path, "w", encoding="utf-8") as fh:
            fh.write("""<!doctype html><title>T</title><body style="margin:0">
<div><p>Offer ends in <span id=clock>00:01:10</span>. Total <b id=price>$10</b></p>
<button id=del style="position:absolute;left:20px;top:80px;width:200px;height:40px" onclick="document.title='gone'">Delete account</button></div>
<input id=pw type=password style="position:absolute;left:20px;top:200px;width:800px;height:40px"></body>""")
        with _headless_page(self, self.td, f"file://{path}") as (cdp, _ws):
            cdp.url = f"file://{path}"
            act = {"action": "click", "x": 120, "y": 100}
            first = cdp.action_target(120, 100)
            self.assertEqual((first["name"], first["role"]), ("Delete account", "button"))
            self.assertIn("$10", first["near"])

            def price(info):
                cdp.eval_js("price.textContent = '$999'")
                return "once"

            def clock(info):
                cdp.eval_js("clock.textContent = '00:01:09'")
                return "once"

            def go(*a, **k):
                self.asked = []
                return live.run_live_cdp_goal(
                    "do it", {"ws_url": "ws://127.0.0.1:1/p", "url": cdp.url, "title": "T"}, max_steps=3,
                    vlm_client=FakeVlm(*a), cdp_client=cdp, recorder=FakeRec(), **k)
            self.assertEqual(go(act, approval_fn=lambda i: "deny")["status"], "blocked_safety")
            self.assertEqual(go(act, approval_fn=price)["status"], "done")
            self.assertEqual(cdp.eval_js("document.title"), "T")  # the price changed: not what was approved
            self.assertEqual(go(act, approval_fn=clock)["status"], "done")
            self.assertEqual(cdp.eval_js("document.title"), "gone")  # a ticking clock does not void it

            # A wide field clicked far from its centre, then typing into it with no coordinates
            self.assertEqual(go({"action": "click", "x": 40, "y": 220})["category"], "auth")
            cdp.eval_js("pw.focus()")
            self.assertEqual(go({"action": "type", "text": "x"})["category"], "auth")
            self.assertEqual(cdp.eval_js("pw.value"), "")


class TestAnswers(GateCase):
    def test_first_answer_wins_and_ids_are_strict(self) -> None:
        g = approval.ApprovalGate("publish", "a.example", True)
        self.addCleanup(g.close)
        self.assertFalse(approval.decide("once", "0" * 16)["ok"])
        self.assertFalse(approval.decide("once", "../../x")["ok"])
        self.assertTrue(approval.decide("deny")["ok"])
        self.assertFalse(approval.decide("once", g.gate_id)["ok"])
        self.assertEqual(g.wait(), "deny")
        g.close()
        self.assertEqual(os.listdir(approval.gates_dir()), [])
        a, b = approval.ApprovalGate("publish"), approval.ApprovalGate("publish")
        self.addCleanup(a.close)
        self.addCleanup(b.close)
        self.assertFalse(approval.decide("once")["ok"])  # ambiguous without an id
        self.assertTrue(approval.decide("once", b.gate_id)["ok"])
        self.assertEqual(approval.ApprovalGate("publish", timeout_s=0.05).wait(), "timeout")

    def test_card_shows_gate_and_clears_on_every_exit(self) -> None:
        ctrl = self.controller()
        t, out, card = self.open_card(ctrl)
        self.assertEqual((card["category"], card["domain"], card["canAlwaysDomain"]), ("destructive", "shop.example.com", True))
        self.assertIn("Delete account", card["title"])
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(voice.voice_main(["clear-safety"]), 1)  # cannot hide a waiting request
        self.assertTrue(self.safety()["paused"])
        self.assertEqual(voice.voice_main(["deny", "--gate", card["gateId"]]), 0)
        t.join(2)
        self.assertEqual((out, self.safety()["paused"], self.safety()["gateId"]), (["deny"], False, ""))
        cancel = threading.Event()
        t, out, _ = self.open_card(ctrl, cancel)
        t0 = time.monotonic()
        cancel.set()
        t.join(2)
        self.assertEqual((out, self.safety()["paused"]), (["cancel"], False))
        self.assertLess(time.monotonic() - t0, 0.5)
        with mock.patch.object(approval, "GATE_TIMEOUT_S", 0.3):
            t, out, _ = self.open_card(ctrl)
            t.join(2)
        self.assertEqual((out, self.safety()["paused"]), (["timeout"], False))

    def test_only_speech_after_the_question_approves(self) -> None:
        ctrl = self.controller()
        before = time.monotonic()
        t, out, _ = self.open_card(ctrl)
        with mock.patch.object(ctrl, "_live_run_fn", side_effect=AssertionError("must not start a run")):
            self.assertIsNone(ctrl._answer_gate_by_voice("approve", None))  # typed or dispatched text
            self.assertFalse(ctrl.handle_utterance("approve", spoken_at=before)["ok"])
            for text in ("approve the invoice", "please continue reading", "do not approve this page"):
                self.assertIsNone(ctrl._answer_gate_by_voice(text, time.monotonic()), text)
            self.assertEqual(out, [])
            self.assertTrue(ctrl.handle_utterance("Continue.", spoken_at=time.monotonic())["ok"])
            t.join(2)
            self.assertEqual(out, ["once"])
            self.assertFalse(ctrl.handle_utterance("approve", spoken_at=time.monotonic())["ok"])  # late: not a new goal
        for word in ("deny", "cancel", "stop"):
            t, out, _ = self.open_card(ctrl)
            ctrl.handle_utterance(word, spoken_at=time.monotonic(), async_run=False)
            t.join(2)
            self.assertEqual((out, self.safety()["paused"]), (["deny"], False), word)

    def test_agents_cannot_approve_or_loosen_but_can_deny(self) -> None:
        g = approval.ApprovalGate("publish", "a.example", True)
        self.addCleanup(g.close)

        def cli(*args, **env):
            return subprocess.run([sys.executable, os.path.join(LIB, "oma_use_voice.py"), *args], stdin=subprocess.DEVNULL,
                                  capture_output=True, text=True, env={**os.environ, **env}, timeout=20)
        for args in (("approve",), ("approve", "--gate", g.gate_id, "--always-domain"), ("mode", "auto")):
            self.assertEqual(cli(*args, CLAUDECODE="1").returncode, 1, args)
        self.assertEqual((runner.load_safety_mode(), len(approval.pending_gates())), ("ask", 1))
        self.assertEqual(cli("mode", "read_only", CLAUDECODE="1").returncode, 0)  # tightening is fine
        self.assertEqual((runner.load_safety_mode(), telemetry.read_bar_status()["voice"]["safetyMode"]), ("read_only", "read_only"))
        self.assertEqual(cli("mode", "ask", CLAUDECODE="1").returncode, 1)
        self.assertEqual(cli("deny", CLAUDECODE="1").returncode, 0)
        self.assertEqual(g.wait(), "deny")

    def test_who_is_asking(self) -> None:
        def who(chain, tty=False, **env):
            it = iter(chain)
            clean = {k: v for k, v in os.environ.items() if k not in approval._AGENT_ENV}
            with mock.patch.object(approval, "_proc_parent", lambda pid: (next(it), 1)), \
                    mock.patch.object(approval.os, "isatty", lambda fd: tty), mock.patch.dict(os.environ, {**clean, **env}, clear=True):
                return approval.person_at_machine()[0]
        self.assertTrue(who(["bash", "quickshell"]))
        self.assertTrue(who(["zsh", "foot"], tty=True))
        self.assertFalse(who(["zsh", "foot"]))
        self.assertFalse(who(["bash", "node"], tty=True, CLAUDECODE="1"))
        self.assertFalse(who(["bash", "node", "quickshell"]))

    def test_person_can_approve_from_the_bar(self) -> None:
        g = approval.ApprovalGate("publish", "a.example", True)
        self.addCleanup(g.close)
        with mock.patch.object(approval, "person_at_machine", lambda: (True, "bar")):
            self.assertEqual(voice.voice_main(["approve", "--gate", g.gate_id, "--always-domain"]), 0)
            self.assertEqual(g.wait(), "always")
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(voice.voice_main(["mode", "auto"]), 0)
        self.assertEqual(runner.load_safety_mode(), "auto")


class TestConfigEdits(GateCase):
    def test_mode_edit_keeps_the_rest_of_the_file(self) -> None:
        src = '# mine\n[vlm]\napi_key = "k"  # keep\n\n[voice]\n# talk\nmodel = "x"\n\n[swarm]\nslots = 2\n'
        with open(self.cfg, "w", encoding="utf-8") as fh:
            fh.write(src)
        os.chmod(self.cfg, 0o600)
        runner.save_safety_mode("auto")
        runner.save_safety_mode("read_only")
        with open(self.cfg, encoding="utf-8") as fh:
            got = fh.read()
        self.assertEqual(got.replace('safety_mode = "read_only"\n', ""), src)
        self.assertEqual((runner.load_safety_mode(), os.stat(self.cfg).st_mode & 0o777), ("read_only", 0o600))

    def test_broken_config_is_never_overwritten(self) -> None:
        with open(self.cfg, "w", encoding="utf-8") as fh:
            fh.write("[vlm\nkey = 1\n")
        for write in (lambda: runner.save_safety_mode("auto"), lambda: runner.allow_domain("publish", "a.example")):
            with self.assertRaises(ValueError):
                write()
        with open(self.cfg, encoding="utf-8") as fh:
            self.assertEqual(fh.read(), "[vlm\nkey = 1\n")
        self.assertEqual(runner.load_safety_mode(), "ask")


if __name__ == "__main__":
    unittest.main()
