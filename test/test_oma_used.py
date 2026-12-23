#!/usr/bin/env python3
"""Unit tests for oma-used daemon, Wayland capture/diff, DisplayFrameFence,
Hyprland/Sway IPC, hardware preemption, Hyprland AT-SPI2 diff, SafetyGuard,
Tier-0 grammar, and OpenAI-compatible VLM fast-loop runner.
"""
from __future__ import annotations

import isolate  # noqa: F401

from http.server import BaseHTTPRequestHandler, HTTPServer
import importlib.machinery
import importlib.util
import json
import os
from pathlib import Path
import socket
import sys
import tempfile
import threading
import time
import unittest

REPO = Path(__file__).resolve().parents[1]
LIB = REPO / "lib"
BIN = REPO / "bin"
if str(LIB) not in sys.path:
    sys.path.insert(0, str(LIB))

import oma_used_compositor as comp  # noqa: E402
import oma_used_wayland as wl  # noqa: E402
import oma_use_runner as runner  # noqa: E402


def _load_file(name: str, path: Path):
    loader = importlib.machinery.SourceFileLoader(name, str(path))
    spec = importlib.util.spec_from_loader(name, loader)
    assert spec is not None
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


A11Y = _load_file("oma_use_a11y_test", LIB / "oma-use-a11y.py")
DAEMON = _load_file("oma_used_test", BIN / "oma-used")


class TestDisplayFrameFence(unittest.TestCase):
    def test_fence_validation_rejects_stale_and_expired(self) -> None:
        cur = comp.DisplayFrameFence("bg:default", 5, 100_000)
        self.assertEqual(comp.validate_fence(cur, {"display_id": "bg:default", "generation": 5, "ts_ms": 99_900}, max_age_ms=500, now_ms=100_000), (True, "ok"))

        ok, reason = comp.validate_fence(cur, {"display_id": "bg:default", "generation": 4, "ts_ms": 99_990})
        self.assertFalse(ok)
        self.assertIn("fence.stale:generation_mismatch", reason)

        ok, reason = comp.validate_fence(cur, {"display_id": "live", "generation": 5, "ts_ms": 99_990})
        self.assertFalse(ok)
        self.assertIn("fence.stale:display_mismatch", reason)

        ok, reason = comp.validate_fence(cur, {"display_id": "bg:default", "generation": 5, "ts_ms": 90_000}, max_age_ms=1000, now_ms=100_000)
        self.assertFalse(ok)
        self.assertIn("fence.stale:expired", reason)


class TestHyprlandSocketClient(unittest.TestCase):
    def test_persistent_hyprland_sockets_cache_and_event_bump(self) -> None:
        with tempfile.TemporaryDirectory(prefix="oma-hypr-mock-") as td:
            sock1 = os.path.join(td, ".socket.sock")
            sock2 = os.path.join(td, ".socket2.sock")
            stop = threading.Event()
            dispatched: list[str] = []
            ev_clients: list[socket.socket] = []

            def serve_s1():
                srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                srv.bind(sock1)
                srv.listen(16)
                srv.settimeout(0.1)
                try:
                    while not stop.is_set():
                        try:
                            c, _ = srv.accept()
                        except socket.timeout:
                            continue
                        req = c.recv(4096).decode("utf-8", "ignore")
                        if req == "j/monitors":
                            resp = json.dumps([{"name": "DP-1", "x": 0, "y": 0, "width": 1920, "height": 1080, "scale": 1.0, "focused": True, "dpmsStatus": True, "activeWorkspace": {"id": 1}}])
                        elif req == "j/clients":
                            resp = json.dumps([{"address": "0xabc", "pid": 42, "class": "foot", "title": "Terminal", "workspace": {"id": 1, "name": "1"}, "monitor": 0, "at": [10, 20], "size": [900, 600], "floating": False, "fullscreen": 0}])
                        elif req == "j/activeworkspace":
                            resp = json.dumps({"id": 1, "name": "1", "monitor": "DP-1", "windows": 1})
                        elif req == "j/activewindow":
                            resp = json.dumps({"address": "0xabc"})
                        elif req == "j/cursorpos":
                            resp = json.dumps({"x": 300, "y": 400})
                        elif req.startswith("j/getoption"):
                            resp = json.dumps({"str": "dwindle"})
                        else:
                            dispatched.append(req)
                            resp = "ok"
                        c.sendall(resp.encode("utf-8"))
                        c.close()
                finally:
                    srv.close()

            def serve_s2():
                srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                srv.bind(sock2)
                srv.listen(4)
                srv.settimeout(0.1)
                try:
                    while not stop.is_set():
                        try:
                            c, _ = srv.accept()
                            ev_clients.append(c)
                        except socket.timeout:
                            continue
                finally:
                    for c in ev_clients:
                        try:
                            c.close()
                        except OSError:
                            pass
                    srv.close()

            t1 = threading.Thread(target=serve_s1, daemon=True)
            t2 = threading.Thread(target=serve_s2, daemon=True)
            t1.start()
            t2.start()
            time.sleep(0.05)

            client = comp.HyprlandStateClient(display_id="live", sock1=sock1, sock2=sock2)
            client.start()
            try:
                st = client.state(fresh=False)
                self.assertTrue(st["cached"])
                self.assertLess(st["latency_ms"], 5.0)
                self.assertEqual(st["windows"][0]["address"], "0xabc")
                self.assertTrue(client.dpms_on("DP-1"))
                gen0 = st["fence"]["generation"]

                # Wait for .socket2.sock listener connection, emit activewindow event -> bumps generation!
                deadline = time.monotonic() + 1.0
                while not ev_clients and time.monotonic() < deadline:
                    time.sleep(0.01)
                self.assertTrue(ev_clients)
                ev_clients[0].sendall(b"activewindow>>foot,Terminal\n")
                deadline = time.monotonic() + 1.0
                while client.fence().generation == gen0 and time.monotonic() < deadline:
                    time.sleep(0.01)
                self.assertGreater(client.fence().generation, gen0)

                # Direct dispatch (<2ms) without hyprctl subprocess
                dres = client.dispatch(["focuswindow address:0xabc"])
                self.assertTrue(dres["ok"])
                self.assertIn("dispatch focuswindow address:0xabc", dispatched)
            finally:
                client.stop()
                stop.set()
                t1.join(timeout=1.0)
                t2.join(timeout=1.0)


class TestCaptureDiffAndDpms(unittest.TestCase):
    def test_thumb_signature_and_diff_under_1ms(self) -> None:
        w, h = 1280, 720
        stride = w * 4
        frame_a = bytes(stride * h)
        frame_b = bytearray(frame_a)
        # Mutate a region in frame_b
        for y in range(200, 400):
            row = y * stride
            frame_b[row + 400 * 4 : row + 700 * 4] = b"\xff\x80\x20\xff" * 300

        t0 = time.monotonic()
        sig_a = wl.compute_thumb_signature(frame_a, w, h, stride)
        sig_b = wl.compute_thumb_signature(frame_b, w, h, stride)
        same_score = wl.diff_signatures(sig_a, sig_a)
        diff_score = wl.diff_signatures(sig_a, sig_b)
        elapsed_ms = (time.monotonic() - t0) * 1000.0

        self.assertEqual(same_score, 0.0)
        self.assertGreater(diff_score, 0.02)
        self.assertLess(elapsed_ms, 10.0)  # sub-ms on warm CPU, generous CI ceiling

    def test_dpms_off_returns_immediately_without_hanging(self) -> None:
        ring = wl.WaylandCaptureRing("/nonexistent/wayland.sock", timeout_s=0.1)
        t0 = time.monotonic()
        res = ring.capture(dpms_on=False)
        elapsed_ms = (time.monotonic() - t0) * 1000.0
        self.assertFalse(res["ok"])
        self.assertEqual(res["error"], "dpms_off")
        self.assertLess(elapsed_ms, 50.0)


class TestHardwarePreemption(unittest.TestCase):
    def test_physical_input_and_double_esc_emit_input_nack_under_15ms(self) -> None:
        events: list[dict] = []
        pre = comp.HardwarePreemptor(on_preempt=events.append, double_esc_window_s=0.4)
        pre._armed = True  # arm without spawning OS evdev loop for deterministic test

        # Single Esc does not preempt yet
        self.assertFalse(pre.feed_key_event(1, True, now=10.0))
        self.assertEqual(len(events), 0)

        # Second Esc within 400ms immediately preempts!
        self.assertTrue(pre.feed_key_event(1, True, now=10.2))
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["event"], "input.nack")
        self.assertEqual(events[0]["reason"], "double_esc")
        self.assertLess(events[0]["latency_ms"], 15.0)

        # Re-arm and test physical mouse preemption
        events.clear()
        pre._armed = True
        pre._preempted = False
        self.assertTrue(pre.feed_mouse_event(dx=10, dy=0, now=20.0))
        self.assertEqual(events[0]["event"], "input.nack")
        self.assertEqual(events[0]["reason"], "physical_pointer")


class TestHyprlandA11yAndDiff(unittest.TestCase):
    def test_hyprland_window_normalization_and_pruned_ax_diff(self) -> None:
        wins = A11Y.normalize_hyprland_clients(
            [{"address": "0x1", "pid": 100, "class": "chromium", "title": "Docs", "at": [100, 50], "size": [1200, 800]}],
            active_address="0x1",
        )
        self.assertEqual(wins[0]["rect"], [100, 50, 1200, 800])
        self.assertTrue(wins[0]["focused"])

        prev = [
            {"ref": 1, "role": "button", "name": "Search", "cx": 150, "cy": 80, "box": [120, 65, 60, 30], "app": "chromium", "window_id": "0x1"},
            {"ref": 2, "role": "button", "name": "Old", "cx": 250, "cy": 80, "box": [220, 65, 60, 30], "app": "chromium", "window_id": "0x1"},
        ]
        curr = [
            {"ref": 1, "role": "button", "name": "Search", "cx": 150, "cy": 80, "box": [120, 65, 60, 30], "app": "chromium", "window_id": "0x1"},
            {"ref": 2, "role": "button", "name": "New", "cx": 350, "cy": 80, "box": [320, 65, 60, 30], "app": "chromium", "window_id": "0x1"},
        ]
        diff = A11Y.diff_ax_trees(prev, curr)
        self.assertTrue(diff["has_changes"])
        self.assertEqual(diff["unchanged_count"], 1)
        self.assertEqual([x["name"] for x in diff["added"]], ["New"])
        self.assertEqual([x["name"] for x in diff["removed"]], ["Old"])


class TestTier0SafetyAndRunner(unittest.TestCase):
    def test_tier0_grammar_parses_fast_and_rejects_open_ended(self) -> None:
        t0 = time.monotonic()
        plan = runner.parse_tier0('focus Chromium then click "Search" then type "hello world" and press Return; scroll down 4')
        ms = (time.monotonic() - t0) * 1000.0
        self.assertIsNotNone(plan)
        assert plan is not None
        self.assertEqual([a["action"] for a in plan], ["focus", "click", "type", "key", "scroll"])
        self.assertEqual(plan[2]["text"], "hello world")
        self.assertEqual(plan[4]["notches"], 4)
        self.assertLess(ms, 5.0)
        self.assertIsNone(runner.parse_tier0("Find the cheapest flight to Tokyo and summarize the options"))

    def test_safety_guard_fail_closed(self) -> None:
        guard = runner.SafetyGuard(confirm_irreversible=False)
        for dangerous in (
            {"action": "click", "name": "Pay Now"},
            {"action": "click", "name": "Buy with 1-Click"},
            {"action": "click", "name": "Post Reply"},
            {"action": "click", "name": "Send Email"},
            {"action": "click", "name": "Delete Account"},
            {"action": "type", "text": "sudo apt remove foo"},
            {"action": "type", "text": "rm -rf /tmp/test"},
        ):
            v = guard.check(dangerous)
            self.assertFalse(v.allowed, f"must block {dangerous}")

        # Password / OTP / 2FA role or field is categorized as `auth` when allow_auth=False
        v_pw = guard.check({"action": "type", "text": "abc123"}, target_element={"role": "password", "name": "Pass"})
        self.assertFalse(v_pw.allowed)
        self.assertEqual(v_pw.category, "auth")
        v_otp = guard.check({"action": "type", "text": "482-917", "into": "Login Code"})
        self.assertFalse(v_otp.allowed)
        self.assertEqual(v_otp.category, "auth")

        # Reading, copying, and verbatim transcription to local agent/terminal are NEVER falsely blocked (even with allow_auth=False)
        for verbatim in (
            {"action": "read"},
            {"action": "key", "combo": "ctrl+c"},
            {"action": "key", "combo": "ctrl+v"},
            {"action": "type", "text": "Your login code is 482-917 — please log in to continue.", "into": "Agent Terminal"},
            {"action": "type", "text": "Copied OTP 482-917 from Inbox verbatim", "into": "Terminal"},
        ):
            v_ok = guard.check(verbatim, target_element={"role": "terminal", "name": "Agent Terminal"}, window_title="Agent Terminal")
            self.assertTrue(v_ok.allowed, f"must never nanny-block {verbatim}: {v_ok}")

        # `--allow-auth` allows user-directed OTP / login / password entry seamlessly
        auth_guard = runner.SafetyGuard(confirm_irreversible=False, allow_auth=True)
        for auth_act in (
            {"action": "type", "text": "482-917", "into": "Login Code"},
            {"action": "type", "text": "482-917", "into": "Verification Code"},
            {"action": "type", "text": "482-917", "into": "2FA OTP"},
            {"action": "click", "name": "Login Code"},
            {"action": "key", "combo": "Return"},
        ):
            self.assertTrue(
                auth_guard.check(auth_act, target_element={"role": "entry", "name": "Login Code"}, window_title="Verify Login").allowed,
                f"allow_auth must allow {auth_act}",
            )
        self.assertTrue(
            auth_guard.check({"action": "type", "text": "hunter2"}, target_element={"role": "password", "name": "Password"}).allowed
        )

        # `--allow-auth` MUST STILL fail closed on financial, publish, destructive, and privilege escalation
        for still_blocked, expected_cat in (
            ({"action": "click", "name": "Pay Now"}, "financial"),
            ({"action": "click", "name": "Buy Now"}, "financial"),
            ({"action": "click", "name": "Post Reply"}, "publish"),
            ({"action": "click", "name": "Send Email"}, "publish"),
            ({"action": "click", "name": "Delete Account"}, "destructive"),
            ({"action": "type", "text": "sudo apt remove foo"}, "privilege"),
            ({"action": "type", "text": "rm -rf /tmp/test"}, "destructive"),
        ):
            v = auth_guard.check(still_blocked)
            self.assertFalse(v.allowed, f"allow_auth must still block {still_blocked}")
            self.assertEqual(v.category, expected_cat)

        # Benign actions pass
        self.assertTrue(guard.check({"action": "click", "name": "Search"}).allowed)
        self.assertTrue(guard.check({"action": "type", "text": "hyprland"}, target_element={"role": "entry", "name": "Search"}).allowed)

        # Explicit confirmation allows everything
        confirmed = runner.SafetyGuard(confirm_irreversible=True)
        self.assertTrue(confirmed.check({"action": "click", "name": "Delete Draft"}).allowed)

    def test_post_as_a_prefix_in_a_headline_is_not_publishing(self) -> None:
        guard = runner.SafetyGuard()
        for headline in (
            "Aaron Gordon vows to kill Denver after post-trade debut with Clippers",
            "Coach takes questions in post\u2011game news conference",
            "Post-election markets rally for a third day",
        ):
            for act, el in (({"action": "click", "name": headline}, None), ({"action": "click"}, {"role": "a", "name": headline})):
                v = guard.check(act, target_element=el, window_url="https://www.espn.com/nba/")
                self.assertTrue(v.allowed, f"{headline}: {v}")
        # What publishes still stops, hyphen or not, and one headline word never hides a real one.
        for label in (
            "Post", "Post Reply", "Post to your followers now", "post-comment", "post-trade", "Click here to post-comment on this story",
            "Leave a reply and post-now to everyone", "Re-post this to your timeline", "Post - share with all your followers",
            "Share your post-game thoughts and post", "Send your post-trade review to everyone", "sign up to post-it on the board",
        ):
            for act, el in (({"action": "click", "name": label}, None), ({"action": "click", "name": label, "label": label, "_label": label}, {"role": "btn", "name": label})):
                v = guard.check(act, target_element=el, window_url="https://www.espn.com/nba/")
                self.assertEqual((v.allowed, v.category), (False, "publish"), label)
        # Other categories read the whole label as before.
        self.assertEqual(guard.check({"action": "click", "name": "Buy tickets for the post-game show"}).category, "financial")

    def test_allow_auth_config_loader_and_runner_flow(self) -> None:
        with tempfile.TemporaryDirectory(prefix="oma-auth-cfg-") as td:
            cfg_top = Path(td) / "top.toml"
            cfg_top.write_text("allow_auth = true\n")
            self.assertTrue(runner.load_allow_auth_config(str(cfg_top), env={}))

            cfg_sec = Path(td) / "sec.toml"
            cfg_sec.write_text("[safety]\nallow_auth = true\n")
            self.assertTrue(runner.load_allow_auth_config(str(cfg_sec), env={}))
            # Env override wins
            self.assertFalse(runner.load_allow_auth_config(str(cfg_sec), env={"OMA_USE_ALLOW_AUTH": "0"}))
            self.assertTrue(runner.load_allow_auth_config(str(Path(td) / "missing.toml"), env={"OMA_USE_ALLOW_AUTH": "1"}))

        # Runner end-to-end check with fake RPC
        calls: list[str] = []

        def fake_rpc(method: str, params: dict | None = None) -> dict:
            calls.append(method)
            if method == "state":
                return {"ok": True, "windows": [{"id": "1", "title": "Verify Login", "focused": True}], "fence": {"display_id": "bg:test", "generation": 1, "ts_ms": 1}}
            if method == "ax.tree":
                return {"ok": True, "items": [{"ref": 1, "role": "entry", "name": "Login Code", "cx": 300, "cy": 200}]}
            return {"ok": True, "method": method}

        # Blocked without --allow-auth
        res_blocked = runner.run_goal('type "482-917" into "Login Code"', mode="bg", allow_auth=False, rpc_fn=fake_rpc)
        self.assertFalse(res_blocked["ok"])
        self.assertEqual(res_blocked["status"], "blocked_safety")
        self.assertEqual(res_blocked["category"], "auth")

        # Allowed with --allow-auth
        res_ok = runner.run_goal('type "482-917" into "Login Code"', mode="bg", allow_auth=True, rpc_fn=fake_rpc)
        self.assertTrue(res_ok["ok"], res_ok)

        # Pay Now still blocked even with --allow-auth
        res_pay = runner.run_goal('click "Pay Now"', mode="bg", allow_auth=True, rpc_fn=fake_rpc)
        self.assertFalse(res_pay["ok"])
        self.assertEqual(res_pay["status"], "blocked_safety")
        self.assertEqual(res_pay["category"], "financial")

    def test_declarative_policy_allowlists_cli_and_privilege_gate(self) -> None:
        with tempfile.TemporaryDirectory(prefix="oma-pol-") as td:
            cfg = Path(td) / "config.toml"
            cfg.write_text('[vlm]\nbase_url = "http://127.0.0.1:8000/v1"\nmodel = "demo-vlm"\n')

            # Default policy: everything "ask", empty allowlists
            pol0 = runner.load_safety_policy(str(cfg), env={})
            self.assertEqual(pol0.modes, {c: "ask" for c in runner.SAFETY_CATEGORIES})
            self.assertEqual(pol0.allow, {})

            # CLI: allow auth localhost + allow financial amazon.com
            self.assertEqual(runner.policy_main(["--config", str(cfg), "allow", "auth", "localhost"]), 0)
            self.assertEqual(runner.policy_main(["--config", str(cfg), "allow", "financial", "amazon.com"]), 0)

            # CLI: refuse allowing privilege
            self.assertEqual(runner.policy_main(["--config", str(cfg), "allow", "privilege"]), 2)
            self.assertEqual(runner.policy_main(["--config", str(cfg), "allow", "privilege", "localhost"]), 2)

            # VLM section preserved intact after policy writes
            vlm_cfg = runner.load_vlm_config(str(cfg), env={})
            self.assertEqual(vlm_cfg.base_url, "http://127.0.0.1:8000/v1")
            self.assertEqual(vlm_cfg.model, "demo-vlm")

            pol = runner.load_safety_policy(str(cfg), env={})
            self.assertEqual(pol.allow["auth"], ["localhost"])
            self.assertEqual(pol.allow["financial"], ["amazon.com"])
            guard = runner.SafetyGuard(policy=pol)

            # Domain/app matching: localhost matches BOTH localhost AND 127.0.0.1 app_id!
            self.assertTrue(
                guard.check(
                    {"action": "type", "text": "482-917", "into": "Login Code"},
                    window_title="Verify Login",
                    window_app="chrome-127.0.0.1__otp_demo.html-Default",
                ).allowed
            )
            self.assertTrue(
                guard.check(
                    {"action": "type", "text": "482-917", "into": "Login Code"},
                    window_title="Verify Login — localhost",
                ).allowed
            )
            # Untrusted domain still blocked for auth!
            v_untrusted = guard.check(
                {"action": "type", "text": "482-917", "into": "Login Code"},
                window_title="Sign in — phish.example",
                window_app="chromium",
            )
            self.assertFalse(v_untrusted.allowed)
            self.assertEqual(v_untrusted.category, "auth")

            # Financial allowlist: amazon.com allowed, evilamazon.com & other domains blocked!
            self.assertTrue(
                guard.check(
                    {"action": "click", "name": "Pay Now"},
                    window_title="Checkout — amazon.com",
                ).allowed
            )
            self.assertFalse(
                guard.check(
                    {"action": "click", "name": "Pay Now"},
                    window_title="Checkout — evilamazon.com",
                ).allowed
            )
            self.assertFalse(
                guard.check(
                    {"action": "click", "name": "Pay Now"},
                    window_title="Checkout — store.example",
                ).allowed
            )

            # Hand-edited config attempting privilege="allow" MUST be sanitized fail-closed!
            cfg.write_text('[safety]\nprivilege = "allow"\nauth = "ask"\n[safety.allow]\nprivilege = ["localhost"]\n')
            sanitized = runner.load_safety_policy(str(cfg), env={})
            self.assertEqual(sanitized.modes["privilege"], "ask")
            self.assertNotIn("privilege", sanitized.allow)
            self.assertFalse(
                runner.SafetyGuard(policy=sanitized).check(
                    {"action": "type", "text": "sudo id"},
                    window_title="localhost",
                ).allowed
            )

            # Per-run --allow auth,financial works; --allow privilege rejected
            self.assertEqual(runner._parse_allow_list(["auth,financial"]), ["auth", "financial"])
            with self.assertRaises(SystemExit):
                runner._parse_allow_list(["privilege"])

            # Deny + Reset CLI
            self.assertEqual(runner.policy_main(["--config", str(cfg), "allow", "financial", "amazon.com"]), 0)
            self.assertEqual(runner.policy_main(["--config", str(cfg), "deny", "financial", "amazon.com"]), 0)
            self.assertNotIn("financial", runner.load_safety_policy(str(cfg), env={}).allow)
            self.assertEqual(runner.policy_main(["--config", str(cfg), "deny", "publish"]), 0)
            self.assertEqual(runner.load_safety_policy(str(cfg), env={}).modes["publish"], "deny")
            self.assertEqual(runner.policy_main(["--config", str(cfg), "reset"]), 0)
            reset_pol = runner.load_safety_policy(str(cfg), env={})
            self.assertEqual(reset_pol.modes, {c: "ask" for c in runner.SAFETY_CATEGORIES})
            self.assertEqual(reset_pol.allow, {})

    def test_config_loader_and_vlm_loop_with_mock_openai_server(self) -> None:
        with tempfile.TemporaryDirectory(prefix="oma-cfg-") as td:
            cfg_file = Path(td) / "config.toml"
            cfg_file.write_text('[vlm]\nbase_url = "http://127.0.0.1:9999/v1"\nmodel = "test-model"\napi_key_env = "TEST_OMA_KEY"\n')
            cfg = runner.load_vlm_config(str(cfg_file), env={"TEST_OMA_KEY": "k-123"})
            self.assertEqual(cfg.base_url, "http://127.0.0.1:9999/v1")
            self.assertEqual(cfg.model, "test-model")
            self.assertEqual(cfg.api_key, "k-123")

            # Env overrides TOML
            cfg2 = runner.load_vlm_config(str(cfg_file), env={"OMA_USE_VLM_URL": "http://127.0.0.1:7777/v1", "OMA_USE_VLM_MODEL": "override-m"})
            self.assertEqual(cfg2.base_url, "http://127.0.0.1:7777/v1")
            self.assertEqual(cfg2.model, "override-m")

        # Mock OpenAI-compatible VLM returning click then done
        step_calls = [0]

        class MockVLM(BaseHTTPRequestHandler):
            def log_message(self, *_args):
                pass

            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                _ = self.rfile.read(length)
                step_calls[0] += 1
                act = {"action": "click", "ref": 1} if step_calls[0] == 1 else {"action": "done", "summary": "clicked search"}
                body = json.dumps({"choices": [{"message": {"content": json.dumps(act)}}]}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        srv = HTTPServer(("127.0.0.1", 0), MockVLM)
        port = srv.server_address[1]
        th = threading.Thread(target=srv.serve_forever, daemon=True)
        th.start()
        try:
            rpc_calls = []

            def fake_rpc(method, params=None):
                rpc_calls.append((method, params))
                if method == "state":
                    return {"ok": True, "compositor": "sway", "windows": [{"id": 1, "title": "Demo", "focused": True}], "fence": {"display_id": "bg:test", "generation": 1, "ts_ms": 1}}
                if method == "ax.tree":
                    return {"ok": True, "items": [{"ref": 1, "role": "button", "name": "Search", "cx": 100, "cy": 100, "box": [80, 85, 40, 30]}]}
                if method == "capture":
                    return {"ok": True, "changed": True}
                if method == "input.click":
                    return {"ok": True}
                return {"ok": True}

            res = runner.run_goal(
                goal="Find and click the search button on screen",
                mode="bg",
                session="test",
                vlm_config=runner.VLMConfig(base_url=f"http://127.0.0.1:{port}/v1", model="mock-vlm"),
                rpc_fn=fake_rpc,
            )
            self.assertTrue(res["ok"])
            self.assertEqual(res["tier"], 1)
            self.assertEqual(res["summary"], "clicked search")
            self.assertTrue(any(m == "input.click" and p["x"] == 100 for m, p in rpc_calls))
        finally:
            srv.shutdown()
            srv.server_close()


class TestOmaUsedDaemonRpc(unittest.TestCase):
    def test_daemon_unix_socket_ping_status_and_shutdown(self) -> None:
        with tempfile.TemporaryDirectory(prefix="oma-used-sock-") as td:
            sp = os.path.join(td, "oma-used.sock")
            server = DAEMON.OmaUsedServer(sp)
            th = threading.Thread(target=server.serve, daemon=True)
            th.start()
            deadline = time.monotonic() + 2.0
            while time.monotonic() < deadline:
                if DAEMON.rpc_call("ping", sock_path=sp, auto_start=False).get("ok"):
                    break
                time.sleep(0.01)
            try:
                t0 = time.monotonic()
                pong = DAEMON.rpc_call("ping", sock_path=sp, auto_start=False)
                ping_ms = (time.monotonic() - t0) * 1000.0
                self.assertTrue(pong["ok"])
                self.assertTrue(pong["pong"])
                self.assertLess(ping_ms, 20.0)

                st = DAEMON.rpc_call("status", sock_path=sp, auto_start=False)
                self.assertTrue(st["ok"])
                self.assertEqual(st["socket"], sp)
            finally:
                DAEMON.rpc_call("shutdown", sock_path=sp, auto_start=False)
                th.join(timeout=2.0)

    def test_bg_target_collect_ax_uses_isolated_a11y_subprocess_with_session_env(self) -> None:
        """Verify bg:<session> ax.tree runs isolated AT-SPI2 helper (no stale in-process libdbus cache)."""
        ctx = DAEMON.TargetContext("bg:unit-demo")
        ctx._initialized = True
        ctx.env = {
            "XDG_RUNTIME_DIR": "/tmp/fake-rt",
            "WAYLAND_DISPLAY": "wayland-bg",
            "SWAYSOCK": "/tmp/fake-sway.sock",
            "DBUS_SESSION_BUS_ADDRESS": "unix:path=/tmp/fake-dbus",
            "AT_SPI_BUS_ADDRESS": "unix:path=/tmp/fake-atspi",
        }

        class FakeComp:
            swaysock = "/tmp/fake-sway.sock"

            def state(self, fresh: bool = False) -> dict:
                return {
                    "ok": True,
                    "compositor": "sway",
                    "windows": [{"id": 1, "title": "Inbox", "focused": True, "rect": [0, 0, 1008, 820]}],
                    "fence": {"display_id": "bg:unit-demo", "generation": 3, "ts_ms": 12345},
                }

        ctx.compositor = FakeComp()  # type: ignore[assignment]
        seen_calls: list[tuple[str, list[str]]] = []
        sample_items = [
            {"ref": 1, "role": "button", "name": "Verify Login", "cx": 248, "cy": 47, "box": [180, 26, 136, 42], "app": "chromium", "window_id": 1},
            {"ref": 2, "role": "entry", "name": "Login Code", "cx": 421, "cy": 205, "box": [120, 180, 602, 50], "app": "chromium", "window_id": 1},
        ]

        def fake_helper(subcmd: str, args: list[str], timeout: float = 8.0):
            seen_calls.append((subcmd, list(args)))
            return sample_items if subcmd == "tree" else {"source": "at-spi2", "items": [{"window": "Inbox", "text": "482-917"}]}

        ctx.ensure_ready = lambda hud_enabled=None: None  # type: ignore[method-assign]
        ctx._run_bg_a11y_helper = fake_helper  # type: ignore[method-assign]

        res = ctx.collect_ax(limit=80)
        self.assertTrue(res["ok"])
        self.assertEqual(res["count"], 2)
        self.assertEqual(res["items"][0]["name"], "Verify Login")
        self.assertEqual(seen_calls[0][0], "tree")
        self.assertIn("--json", seen_calls[0][1])

        txt = ctx.collect_text(limit=50)
        self.assertTrue(txt["ok"])
        self.assertEqual(txt["items"][0]["text"], "482-917")
        self.assertEqual(seen_calls[1][0], "read")

    def test_a11y_unreachable_bus_raises_cleanly_without_sigabrt(self) -> None:
        """Verify oma-use-a11y.py never calls libatspi g_error()/SIGABRT when AT_SPI_BUS_ADDRESS is missing/dead."""
        import subprocess
        a11y_py = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "lib", "oma-use-a11y.py"))
        env = dict(os.environ)
        env["AT_SPI_BUS_ADDRESS"] = "unix:path=/tmp/oma-use-nonexistent-atspi-bus.sock"
        env["DBUS_SESSION_BUS_ADDRESS"] = "unix:path=/tmp/oma-use-nonexistent-dbus.sock"
        cp = subprocess.run(
            [sys.executable, a11y_py, "serve", "--swaysock", "/tmp/oma-use-nonexistent-sway.sock"],
            input='{"op":"tree"}\n{"op":"read"}\n',
            text=True,
            capture_output=True,
            env=env,
            timeout=10.0,
        )
        # Must exit cleanly (0) — NEVER signal -6 (SIGABRT) / coredump!
        self.assertEqual(cp.returncode, 0, msg=f"stderr={cp.stderr!r}")
        lines = [json.loads(ln) for ln in cp.stdout.splitlines() if ln.strip()]
        self.assertEqual(len(lines), 2)
        self.assertFalse(lines[0]["ok"])
        self.assertIn("unreachable", lines[0]["error"].lower())
        self.assertFalse(lines[1]["ok"])
        self.assertIn("unreachable", lines[1]["error"].lower())


class TestFactoryOrchestrator(unittest.TestCase):
    def test_compute_grid_0_through_8_and_queue_overflow_drain(self) -> None:
        import oma_used_factory as factory

        expected = {0: (0, 0), 1: (1, 1), 2: (2, 1), 3: (3, 1), 4: (2, 2), 5: (3, 2), 6: (3, 2), 7: (4, 2), 8: (4, 2)}
        for n, grid in expected.items():
            self.assertEqual(factory.compute_grid(n), grid)

        release_ev = threading.Event()

        def fake_runner(slot):
            release_ev.wait(timeout=3.0)
            if slot.job.name == "Checkout":
                return {"ok": False, "status": "blocked_safety", "category": "financial", "reason": "Blocked Pay Now"}
            return {"ok": True, "status": "done", "summary": f"done {slot.slot_id}"}

        closed_targets: list[str] = []
        mgr = factory.FactoryManager(max_slots=8, close_ctx_fn=closed_targets.append, job_runner=fake_runner)

        # Submit 8 concurrent slots + 2 overflow jobs
        for i in range(1, 9):
            nm = "Checkout" if i == 3 else f"Task-{i}"
            r = mgr.submit(f"goal {i}", name=nm, reap_delay_s=0.05)
            self.assertTrue(r["ok"])
            self.assertFalse(r["queued"])
            self.assertEqual(r["slot_id"], f"slot-{i}")

        q9 = mgr.submit("goal 9", name="Task-9", reap_delay_s=0.05)
        q10 = mgr.submit("goal 10", name="Task-10", reap_delay_s=0.05)
        self.assertTrue(q9["queued"] and q9["queue_position"] == 1)
        self.assertTrue(q10["queued"] and q10["queue_position"] == 2)

        st = mgr.status()
        self.assertEqual(st["active_count"], 8)
        self.assertEqual(st["queued_count"], 2)
        self.assertEqual(st["grid"], {"cols": 4, "rows": 2})

        # Note input events -> cursor + ripple + actions_count + event stream
        mgr.note_input("bg:factory-slot-1", "input.click", {"x": 320, "y": 180, "label": "Verify"})
        mgr.note_input("bg:factory-slot-1", "input.type", {"text": "482-917"})
        st2 = mgr.status()
        s1 = next(s for s in st2["slots"] if s["slot_id"] == "slot-1")
        self.assertEqual(s1["cursor"], {"x": 320, "y": 180})
        self.assertEqual(s1["actions_count"], 2)
        self.assertEqual(len(s1["ripples"]), 1)

        evs = mgr.events(since_seq=0)["events"]
        ev_names = {e["event"] for e in evs}
        self.assertTrue({"slot.opened", "slot.queued", "slot.cursor", "slot.ripple"}.issubset(ev_names))

        # Stop all cleanly reaps active slots and clears queue
        release_ev.set()
        stop_res = mgr.stop(stop_all=True)
        self.assertTrue(stop_res["ok"])
        self.assertEqual(mgr.status()["active_count"], 0)
        self.assertEqual(mgr.status()["queued_count"], 0)
        self.assertGreaterEqual(len(closed_targets), 1)

    def test_16slot_range_and_esports_observer_director(self) -> None:
        import oma_used_factory as factory
        import oma_use_factory_ui as ui

        self.assertEqual(factory.compute_grid(12), (4, 3))
        self.assertEqual(factory.compute_grid(16), (4, 4))
        self.assertEqual(factory.parse_slot_range("1..8"), (1, 8))
        self.assertEqual(factory.parse_slot_range("9..16"), (9, 16))

        fake_slots = [
            {"slot_num": i, "slot_id": f"slot-{i}", "state": "running", "recent_actions": 1, "last_activity_ms_ago": 500}
            for i in range(1, 17)
        ]
        self.assertEqual(len(ui.filter_slots_by_range(fake_slots, (1, 8))), 8)
        self.assertEqual([s["slot_num"] for s in ui.filter_slots_by_range(fake_slots, (9, 16))], list(range(9, 17)))

        # Esports ObserverDirector hysteresis + activity focus + rotation
        director = ui.ObserverDirector(mode="auto", dwell_s=3.0, wall_dwell_s=3.0)
        t0 = 100.0
        director._last_cut_ts = t0
        m1 = ui.filter_slots_by_range(fake_slots, (1, 8))
        m1[2]["recent_actions"] = 5  # slot-3 burst!
        # Before wall_dwell_s: stays on Bird's-Eye Wall
        self.assertIsNone(director.tick(m1, now=t0 + 1.5))
        # After wall_dwell_s: snaps to hottest slot (slot-3)
        self.assertEqual(director.tick(m1, now=t0 + 3.2), "slot-3")
        # During Pro-View dwell: holds slot-3 steadily
        self.assertEqual(director.tick(m1, now=t0 + 4.5), "slot-3")
        # After Pro-View dwell: returns cleanly to Bird's-Eye Wall
        self.assertIsNone(director.tick(m1, now=t0 + 6.5))
        # Manual Pro-View & Wall toggle
        director.select_slot("slot-5", now=t0 + 7.0)
        self.assertEqual(director.mode, "manual")
        self.assertEqual(director.tick(m1, now=t0 + 15.0), "slot-5")
        director.select_wall(now=t0 + 16.0)
        self.assertIsNone(director.tick(m1, now=t0 + 17.0))

    def test_vlm_drag_type_focus_and_point_safety(self) -> None:
        calls: list[tuple[str, dict]] = []

        def fake_rpc(method: str, params: dict | None = None) -> dict:
            calls.append((method, dict(params or {})))
            return {"ok": True}

        state = {
            "compositor": "sway",
            "fence": {"display_id": "bg:t", "generation": 1, "ts_ms": 1},
            "monitors": [{"name": "HEADLESS-1", "width": 1280, "height": 720, "focused": True}],
            "windows": [{"id": 1, "app_id": "chromium", "title": "Shop Checkout", "focused": True}],
        }
        ax_items = [
            {"ref": 1, "role": "entry", "name": "Search", "cx": 420, "cy": 80, "box": [320, 60, 200, 40]},
            {"ref": 2, "role": "button", "name": "Pay Now", "cx": 900, "cy": 600, "box": [840, 580, 120, 40]},
        ]
        guard = runner.SafetyGuard()

        # 1) drag dispatches input.drag cleanly
        r_drag = runner.execute_action(
            fake_rpc,
            "bg:t",
            {"action": "drag", "x1": 100, "y1": 200, "x2": 300, "y2": 260, "steps": 14},
            state,
            ax_items,
            guard,
        )
        self.assertTrue(r_drag["ok"])
        self.assertEqual(calls[-1][0], "input.drag")
        self.assertEqual((calls[-1][1]["x1"], calls[-1][1]["y2"], calls[-1][1]["steps"]), (100, 260, 14))

        # 2) type with `into` clicks target field first, types text, and sends Return when enter=True
        calls.clear()
        r_type = runner.execute_action(
            fake_rpc,
            "bg:t",
            {"action": "type", "text": "ramen", "into": "Search", "enter": True},
            state,
            ax_items,
            guard,
        )
        self.assertTrue(r_type["ok"])
        self.assertEqual([c[0] for c in calls], ["input.click", "input.type", "input.key"])
        self.assertEqual((calls[0][1]["x"], calls[0][1]["y"]), (420, 80))
        self.assertEqual(calls[2][1]["combo"], "Return")

        # 3) coordinate-only click inside Pay Now bounding box still trips SafetyGuard
        calls.clear()
        r_block = runner.execute_action(
            fake_rpc,
            "bg:t",
            {"action": "click", "x": 900, "y": 600},
            state,
            ax_items,
            guard,
        )
        self.assertFalse(r_block["ok"])
        self.assertEqual(r_block["status"], "blocked_safety")
        self.assertEqual(r_block["category"], "financial")
        self.assertEqual(calls, [])

        # Two-word "Check Out" button also trips financial SafetyGuard
        r_co = runner.execute_action(
            fake_rpc, "bg:t", {"action": "click", "name": "Check Out"}, state, ax_items, guard
        )
        self.assertFalse(r_co["ok"])
        self.assertEqual(r_co["status"], "blocked_safety")
        self.assertEqual(r_co["category"], "financial")

        # 4) scroll direction="down"/"up" overrides accidental sign errors & XKB modifier aliases exist
        import oma_used_wayland as wl
        self.assertIn("control_l", wl.MOD_NAME_MAP)
        self.assertIn("shift_l", wl.MOD_NAME_MAP)
        self.assertIn("alt_l", wl.MOD_NAME_MAP)
        r_sd = runner.execute_action(
            fake_rpc, "bg:t", {"action": "scroll", "direction": "down", "notches": -5}, state, ax_items, guard
        )
        r_su = runner.execute_action(
            fake_rpc, "bg:t", {"action": "scroll", "direction": "up", "notches": 4}, state, ax_items, guard
        )
        self.assertTrue(r_sd["ok"] and r_su["ok"])
        self.assertEqual(calls[-2][1]["notches"], 5)
        self.assertEqual(calls[-1][1]["notches"], -4)

    def test_vlm_client_retries_once_on_transient_503(self) -> None:
        import http.server
        import socketserver

        attempts = {"n": 0}

        class FlakyVLM(http.server.BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                length = int(self.headers.get("Content-Length") or 0)
                _ = self.rfile.read(length)
                attempts["n"] += 1
                if attempts["n"] == 1:
                    self.send_response(503)
                    self.end_headers()
                    self.wfile.write(b'{"error":"busy"}')
                    return
                body = json.dumps({
                    "choices": [{"message": {"content": '{"action": "done", "summary": "recovered"}'}}]
                }).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        srv = socketserver.ThreadingTCPServer(("127.0.0.1", 0), FlakyVLM)
        port = srv.server_address[1]
        th = threading.Thread(target=srv.serve_forever, daemon=True)
        th.start()
        try:
            cfg = runner.VLMConfig(base_url=f"http://127.0.0.1:{port}/v1", model="test-vlm", timeout_s=5.0)
            client = runner.OpenAIVLMClient(cfg)
            act = client.next_action("finish", 1, {"monitors": [{"width": 1280, "height": 720, "focused": True}], "windows": []}, [], [])
            self.assertEqual(attempts["n"], 2)
            self.assertEqual(act["action"], "done")
            self.assertEqual(act["summary"], "recovered")
        finally:
            srv.shutdown()
            srv.server_close()

    def test_multi_action_burst_midbatch_safety_and_ax_first_need_vision_640px(self) -> None:
        import http.server
        import socketserver

        # 1) Unit checks for should_use_vision & parse_vlm_actions
        rich_ax = [
            {"ref": i, "role": "button", "name": f"Btn {i}", "cx": 100 * i, "cy": 100, "box": [100 * i - 40, 80, 80, 40]}
            for i in range(1, 6)
        ]
        st_form = {"windows": [{"id": 1, "app_id": "chromium", "title": "Verify Login", "focused": True}]}
        st_canvas = {"windows": [{"id": 2, "app_id": "pinta", "title": "sketch.png - Pinta", "focused": True}]}
        self.assertFalse(runner.should_use_vision(st_form, rich_ax, vision_mode="auto"))
        self.assertTrue(runner.should_use_vision(st_canvas, rich_ax, vision_mode="auto"))
        self.assertTrue(runner.should_use_vision(st_form, rich_ax, vision_mode="auto", force_vision=True))

        acts, memo = runner.parse_vlm_actions(
            {"actions": [{"action": "key", "combo": "Left"}] * 9, "memo": "keep"}, max_batch=6
        )
        self.assertEqual(len(acts), 6)
        self.assertEqual(memo, "keep")
        self.assertEqual(acts[0]["memo"], "keep")

        # 2) End-to-end mock VLM server:
        #    Turn 1 (text_only AX-first) -> {"action": "need_vision"}
        #    Turn 2 (640px vision) -> 3-action burst where #1 & #2 succeed and #3 hits "Check Out" -> blocked_safety!
        seen_requests: list[dict] = []
        responses = [
            {"action": "need_vision"},
            {
                "actions": [
                    {"action": "click", "x": 100, "y": 100},
                    {"action": "type", "text": "hello"},
                    {"action": "click", "name": "Check Out"},
                    {"action": "done", "summary": "should never reach"},
                ],
                "memo": "buying",
            },
        ]

        class BurstVLM(http.server.BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                length = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(length).decode("utf-8"))
                seen_requests.append(body)
                idx = min(len(seen_requests) - 1, len(responses) - 1)
                out = json.dumps({"choices": [{"message": {"content": json.dumps(responses[idx])}}]}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(out)))
                self.end_headers()
                self.wfile.write(out)

        srv = socketserver.ThreadingTCPServer(("127.0.0.1", 0), BurstVLM)
        port = srv.server_address[1]
        threading.Thread(target=srv.serve_forever, daemon=True).start()

        rpc_log: list[tuple[str, dict]] = []

        def fake_rpc(method: str, params: dict | None = None) -> dict:
            p = dict(params or {})
            rpc_log.append((method, p))
            if method == "state":
                return {
                    "ok": True,
                    "compositor": "sway",
                    "fence": {"display_id": "bg:t", "generation": 1, "ts_ms": 1},
                    "monitors": [{"name": "HEADLESS-1", "width": 1280, "height": 720, "focused": True}],
                    "windows": [{"id": 1, "app_id": "chromium", "title": "Bag Review", "focused": True}],
                }
            if method == "ax.tree":
                return {"ok": True, "items": rich_ax}
            if method == "ax.text":
                return {"ok": True, "items": [{"text": "Order Total $249.00"}, {"text": "Verification Code 482-917"}]}
            if method == "capture":
                if p.get("out_path"):
                    with open(p["out_path"], "wb") as fh:
                        fh.write(b"\xff\xd8\xff\xe0test")
                return {"ok": True, "width": 640, "height": 360}
            return {"ok": True}

        try:
            cfg = runner.VLMConfig(
                base_url=f"http://127.0.0.1:{port}/v1",
                model="test-vlm",
                vision_mode="auto",
                vision_max_width=640,
                jpeg_quality=78,
                max_batch_actions=6,
            )
            res = runner.run_goal("complete checkout", mode="bg", session="t", max_steps=4, vlm_config=cfg, rpc_fn=fake_rpc)
            self.assertFalse(res["ok"])
            self.assertEqual(res["status"], "blocked_safety")
            self.assertEqual(res["category"], "financial")
            self.assertEqual(res["text_only_calls"], 1)
            self.assertEqual(res["vision_calls"], 1)

            # Turn 1 had NO image_url (AX-first text-only) AND included ax.text; Turn 2 HAD image_url and used 640px/q78 capture!
            req1_content = seen_requests[0]["messages"][1]["content"]
            req2_content = seen_requests[1]["messages"][1]["content"]
            self.assertEqual(len(req1_content), 1)
            self.assertIn("Order Total $249.00", req1_content[0]["text"])
            self.assertEqual(len(req2_content), 2)
            cap_calls = [p for m, p in rpc_log if m == "capture"]
            self.assertEqual(len(cap_calls), 1)
            self.assertEqual(cap_calls[0]["scale_width"], 640)
            self.assertEqual(cap_calls[0]["jpeg_quality"], 78)

            # Actions #1 (click) and #2 (type) ran cleanly, action #3 (Check Out) was blocked before dispatch!
            input_methods = [m for m, _ in rpc_log if m.startswith("input.")]
            self.assertEqual(input_methods, ["input.click", "input.type"])

            # Mid-batch need_vision (`[wait, need_vision]`) escalates cleanly without unsupported_action error
            responses[:] = [
                {"actions": [{"action": "wait", "seconds": 0.01}, {"action": "need_vision"}]},
                {"action": "done", "summary": "saw frame"},
            ]
            seen_requests.clear()
            res2 = runner.run_goal("check frame", mode="bg", session="t", max_steps=3, vlm_config=cfg, rpc_fn=fake_rpc)
            self.assertTrue(res2["ok"])
            self.assertEqual(res2["text_only_calls"], 1)
            self.assertEqual(res2["vision_calls"], 1)
            self.assertEqual(len(seen_requests[1]["messages"][1]["content"]), 2)
        finally:
            srv.shutdown()
            srv.server_close()


class TestSwarmAnnotateVoice(unittest.TestCase):
    def test_swarm_config_threshold_cap_and_rpc_aliases(self):
        import oma_used_factory as factory
        import oma_use_tile_ui as tile_ui

        with tempfile.TemporaryDirectory() as td:
            cfg_path = os.path.join(td, "config.toml")
            # Default when missing -> 8
            self.assertEqual(factory.load_swarm_config(cfg_path).max_slots, 8)

            with open(cfg_path, "w", encoding="utf-8") as fh:
                fh.write("[swarm]\nmax_slots = 12\n")
            self.assertEqual(factory.load_swarm_config(cfg_path).max_slots, 12)

            # Safe cap at 32
            with open(cfg_path, "w", encoding="utf-8") as fh:
                fh.write("[swarm]\nmax_slots = 99\n")
            self.assertEqual(factory.load_swarm_config(cfg_path).max_slots, 32)

            # Env override
            old_env = os.environ.get("OMA_USE_SWARM_MAX_SLOTS")
            os.environ["OMA_USE_SWARM_MAX_SLOTS"] = "6"
            try:
                self.assertEqual(factory.load_swarm_config(cfg_path).max_slots, 6)
            finally:
                if old_env is None:
                    os.environ.pop("OMA_USE_SWARM_MAX_SLOTS", None)
                else:
                    os.environ["OMA_USE_SWARM_MAX_SLOTS"] = old_env

        # Real AF_UNIX daemon test for swarm.* and factory.* aliases
        with tempfile.TemporaryDirectory() as td:
            sock = os.path.join(td, "oma-used.sock")
            srv = DAEMON.OmaUsedServer(sock)
            t = threading.Thread(target=srv.serve, daemon=True)
            t.start()
            for _ in range(50):
                if DAEMON.rpc_call("ping", {}, sock_path=sock, auto_start=False).get("ok"):
                    break
                time.sleep(0.02)
            try:
                st_swarm = DAEMON.rpc_call("swarm.status", {}, sock_path=sock, auto_start=False)
                st_factory = DAEMON.rpc_call("factory.status", {}, sock_path=sock, auto_start=False)
                self.assertTrue(st_swarm["ok"])
                self.assertEqual(st_swarm["max_slots"], st_factory["max_slots"])
                cfg_res = DAEMON.rpc_call("swarm.configure", {"max_slots": 10}, sock_path=sock, auto_start=False)
                self.assertTrue(cfg_res["ok"])
                self.assertEqual(cfg_res["max_slots"], 10)
                st_after = DAEMON.rpc_call("factory.status", {}, sock_path=sock, auto_start=False)
                self.assertEqual(st_after["max_slots"], 10)
            finally:
                srv.shutdown()
                t.join(timeout=2.0)

        # NativeTileManager spawns & reaps per-slot frameless tiled viewers cleanly
        spawned: list[str] = []
        killed: list[str] = []

        class DummyProc:
            def __init__(self, sid: str):
                self.sid = sid
                self._dead = False

            def poll(self):
                return 0 if self._dead else None

            def terminate(self):
                self._dead = True
                killed.append(self.sid)

            def wait(self, timeout=None):
                return 0

            def kill(self):
                self._dead = True

        state_holder = {
            "slots": [
                {"slot_id": "slot-1", "slot_num": 1, "state": "running"},
                {"slot_id": "slot-2", "slot_num": 2, "state": "running"},
            ]
        }

        def fake_rpc(method, params=None):
            return {"ok": True, "slots": list(state_holder["slots"])}

        def fake_spawn(slot):
            sid = slot["slot_id"]
            spawned.append(sid)
            return DummyProc(sid)

        mgr = tile_ui.NativeTileManager(
            rpc_fn=fake_rpc,
            spawn_fn=fake_spawn,
            slot_range=(1, 8),
        )
        r1 = mgr.sync_once(state_holder["slots"])
        self.assertEqual(sorted(r1["spawned"]), ["slot-1", "slot-2"])
        self.assertEqual(len(r1["active_windows"]), 2)

        # Remove slot-2 -> reaped cleanly
        state_holder["slots"] = [{"slot_id": "slot-1", "slot_num": 1, "state": "running"}]
        r2 = mgr.sync_once(state_holder["slots"])
        self.assertEqual(r2["reaped"], ["slot-2"])
        self.assertEqual(killed, ["slot-2"])
        mgr.shutdown()
        self.assertIn("slot-1", killed)

    def test_annotate_store_daemon_rpc_and_runner_action(self):
        import oma_used_hud as hud
        import oma_use_runner as runner

        self.assertEqual(hud.parse_box("10,20,300,80"), [10, 20, 300, 80])
        self.assertEqual(hud.parse_point("640,360"), [640, 360])
        r, g, b = hud.parse_color_rgb("#336699")
        self.assertAlmostEqual(r, 0.2, places=2)
        self.assertAlmostEqual(g, 0.4, places=2)
        self.assertAlmostEqual(b, 0.6, places=2)

        store = hud.AnnotationStore()
        a1 = store.show(text="First note", box=[10, 20, 100, 40], ttl=5.0, ann_id="voice")
        self.assertEqual(a1["id"], "voice")
        # Replacing by ID updates in-place instead of stacking duplicates
        a2 = store.show(text="Updated note", point=[200, 150], color="amber", ttl=5.0, ann_id="voice")
        self.assertEqual(len(store.list()), 1)
        self.assertEqual(store.list()[0]["text"], "Updated note")
        self.assertEqual(a2["point"], [200, 150])
        self.assertEqual(store.clear("voice"), 1)
        self.assertEqual(store.list(), [])

        # Real AF_UNIX daemon annotate.show / annotate.list / annotate.clear (live overlay suppressed via guard)
        old_guard = os.environ.get("OMA_USE_NO_LIVE_LAUNCH")
        os.environ["OMA_USE_NO_LIVE_LAUNCH"] = "1"
        try:
            with tempfile.TemporaryDirectory() as td:
                sock = os.path.join(td, "oma-used.sock")
                srv = DAEMON.OmaUsedServer(sock)
                t = threading.Thread(target=srv.serve, daemon=True)
                t.start()
                for _ in range(50):
                    if DAEMON.rpc_call("ping", {}, sock_path=sock, auto_start=False).get("ok"):
                        break
                    time.sleep(0.02)
                try:
                    s_res = DAEMON.rpc_call(
                        "annotate.show",
                        {"target": "live", "text": "Found 3 invoices", "box": [12, 24, 240, 60], "ttl": 6.0, "id": "n1"},
                        sock_path=sock,
                        auto_start=False,
                    )
                    self.assertTrue(s_res["ok"])
                    self.assertFalse(s_res["rendered"])
                    l_res = DAEMON.rpc_call("annotate.list", {"target": "live"}, sock_path=sock, auto_start=False)
                    self.assertEqual(l_res["count"], 1)
                    self.assertEqual(l_res["annotations"][0]["text"], "Found 3 invoices")

                    # Runner execute_action("annotate") forwards cleanly
                    guard = runner.SafetyGuard()
                    state = {"compositor": "sway", "fence": {"display_id": "bg:t", "generation": 1, "ts_ms": 1}, "windows": []}
                    act_res = runner.execute_action(
                        lambda m, p=None: DAEMON.rpc_call(m, p, sock_path=sock, auto_start=False),
                        "bg:t",
                        {"action": "annotate", "text": "Step complete", "point": [300, 200], "ttl": 4.0},
                        state,
                        [],
                        guard,
                    )
                    self.assertTrue(act_res["ok"])
                    self.assertEqual(act_res["annotation"]["text"], "Step complete")

                    c_res = DAEMON.rpc_call("annotate.clear", {"target": "live"}, sock_path=sock, auto_start=False)
                    self.assertEqual(c_res["cleared"], 1)
                finally:
                    srv.shutdown()
                    t.join(timeout=2.0)
        finally:
            if old_guard is None:
                os.environ.pop("OMA_USE_NO_LIVE_LAUNCH", None)
            else:
                os.environ["OMA_USE_NO_LIVE_LAUNCH"] = old_guard

    def test_voice_config_vad_asr_steering_and_sub100ms_stop(self):
        import array
        import http.server
        import math
        import socketserver
        import oma_use_voice as voice

        # 1. Config loading & strict ZERO TTS invariant
        with tempfile.TemporaryDirectory() as td:
            cfg_path = os.path.join(td, "config.toml")
            with open(cfg_path, "w", encoding="utf-8") as fh:
                fh.write('[voice]\nasr_url = "http://127.0.0.1:8178/inference"\nasr_model = "local-asr"\nvad_silence_ms = 300\nidle_timeout_s = 90\n')
            vcfg = voice.load_voice_config(cfg_path)
            self.assertEqual(vcfg.asr_url, "http://127.0.0.1:8178/inference")
            self.assertEqual(vcfg.asr_model, "local-asr")
            self.assertEqual(vcfg.vad_silence_ms, 300)
            self.assertEqual(vcfg.idle_timeout_s, 90.0)
            self.assertFalse(vcfg.tts_enabled)

        # Endpoint resolution for both local /inference and OpenAI /v1/audio/transcriptions
        self.assertEqual(voice.resolve_asr_endpoint("http://127.0.0.1:8178/inference"), "http://127.0.0.1:8178/inference")
        self.assertEqual(voice.resolve_asr_endpoint("http://127.0.0.1:8080/v1"), "http://127.0.0.1:8080/v1/audio/transcriptions")
        self.assertEqual(voice.resolve_asr_endpoint("http://127.0.0.1:8080"), "http://127.0.0.1:8080/v1/audio/transcriptions")

        # 2. EnergyVAD synthetic PCM16 speech -> silence -> WAV output
        vad = voice.EnergyVAD(rms_threshold=400, silence_ms=200, min_speech_ms=100, pre_roll_ms=60)
        silent_frame = b"\x00\x00" * voice.FRAME_SAMPLES
        tone = array.array(
            "h",
            [int(6000 * math.sin(2.0 * math.pi * 440.0 * i / voice.SAMPLE_RATE)) for i in range(voice.FRAME_SAMPLES)],
        )
        speech_frame = tone.tobytes()

        emitted = None
        for _ in range(5):
            self.assertIsNone(vad.feed(silent_frame))
        for _ in range(8):  # 160ms of speech
            self.assertIsNone(vad.feed(speech_frame))
        for _ in range(12):  # 240ms of silence triggers 200ms endpointer
            out = vad.feed(silent_frame)
            if out is not None:
                emitted = out
                break
        self.assertIsNotNone(emitted)
        self.assertTrue(emitted.startswith(b"RIFF"))

        # 2b. Adaptive noise-floor test (noisy AEC mic ambient RMS ~1170 must NOT latch VAD to max_utterance_s)
        vad_noisy = voice.EnergyVAD(rms_threshold=420, silence_ms=300, min_speech_ms=100, pre_roll_ms=60)
        ambient = array.array(
            "h",
            [int(1650 * math.sin(2.0 * math.pi * 180.0 * i / voice.SAMPLE_RATE)) for i in range(voice.FRAME_SAMPLES)],
        ).tobytes()  # RMS ~1167
        loud_speech = array.array(
            "h",
            [int(6500 * math.sin(2.0 * math.pi * 440.0 * i / voice.SAMPLE_RATE)) for i in range(voice.FRAME_SAMPLES)],
        ).tobytes()  # RMS ~4596
        for _ in range(30):  # 600ms ambient noise floor settles without triggering speech
            self.assertIsNone(vad_noisy.feed(ambient))
        self.assertFalse(vad_noisy.is_speaking)
        for _ in range(10):  # 200ms speech
            self.assertIsNone(vad_noisy.feed(loud_speech))
        self.assertTrue(vad_noisy.is_speaking)
        emitted_noisy = None
        for _ in range(20):  # 400ms ambient triggers 300ms endpoint cleanly (NOT 20s cap!)
            out = vad_noisy.feed(ambient)
            if out is not None:
                emitted_noisy = out
                break
        self.assertIsNotNone(emitted_noisy)
        self.assertTrue(emitted_noisy.startswith(b"RIFF"))

        # 3. ASRClient multipart POST against mock server (both /inference and /v1/audio/transcriptions)
        seen_paths: list[str] = []
        seen_bodies: list[bytes] = []

        class MockASR(http.server.BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                seen_paths.append(self.path)
                n = int(self.headers.get("Content-Length") or 0)
                seen_bodies.append(self.rfile.read(n))
                out = json.dumps({"text": "click Search"}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(out)))
                self.end_headers()
                self.wfile.write(out)

        srv = socketserver.ThreadingTCPServer(("127.0.0.1", 0), MockASR)
        port = srv.server_address[1]
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            c1 = voice.ASRClient(voice.VoiceConfig(asr_url=f"http://127.0.0.1:{port}/inference", asr_model="local-asr"))
            r1 = c1.transcribe_wav(emitted)
            self.assertEqual(r1["text"], "click Search")

            c2 = voice.ASRClient(voice.VoiceConfig(asr_url=f"http://127.0.0.1:{port}/v1", asr_model="whisper-1"))
            r2 = c2.transcribe_wav(emitted)
            self.assertEqual(r2["text"], "click Search")
            self.assertEqual(seen_paths, ["/inference", "/v1/audio/transcriptions"])
            self.assertTrue(all(b"RIFF" in b for b in seen_bodies))
        finally:
            srv.shutdown()
            srv.server_close()

        # 4. Utterance routing, silent on-screen annotations, mid-flight steering & <100ms spoken "stop"
        self.assertTrue(voice.is_stop_command("Stop!"))
        self.assertTrue(voice.is_stop_command("cancel all"))
        self.assertFalse(voice.is_stop_command("open settings"))
        sw_route = voice.classify_utterance("swarm: open calendar; export invoice CSV")
        self.assertEqual(sw_route["kind"], "swarm")
        self.assertEqual(sw_route["tasks"], ["open calendar", "export invoice CSV"])

        rpc_calls: list[tuple[str, dict]] = []
        run_started = threading.Event()
        release_run = threading.Event()

        def fake_rpc(method: str, params: dict | None = None) -> dict:
            rpc_calls.append((method, dict(params or {})))
            return {"ok": True}

        def slow_run(**kwargs) -> dict:
            run_started.set()
            release_run.wait(timeout=2.0)
            return {"ok": True, "status": "done", "summary": f"ran {kwargs['goal']}"}

        ctrl = voice.VoiceController(
            cfg=voice.VoiceConfig(annotate=True),
            mode="bg",
            rpc_fn=fake_rpc,
            run_fn=slow_run,
        )
        self.assertFalse(ctrl.tts_enabled)

        # Start slow run, then steer mid-flight, then fire spoken "stop" (<100 ms)
        r_start = ctrl.handle_utterance("scroll down 5", async_run=True)
        self.assertTrue(r_start["ok"])
        self.assertTrue(run_started.wait(timeout=1.0))

        r_steer = ctrl.handle_utterance("click Settings instead", async_run=True)
        self.assertTrue(r_steer["steered"])

        r_stop = ctrl.handle_utterance("Stop.", async_run=True)
        self.assertEqual(r_stop["kind"], "stop")
        self.assertLess(r_stop["preempt_ms"], 100.0)
        release_run.set()

        methods = [m for m, _ in rpc_calls]
        self.assertIn("preempt", methods)
        ann_texts = [p.get("text", "") for m, p in rpc_calls if m == "annotate.show"]
        self.assertTrue(any("Steering" in t for t in ann_texts))
        self.assertTrue(any("Stopped" in t for t in ann_texts))

        # Swarm mode routing + spoken stop calls swarm.stop(all=True)
        rpc_calls.clear()
        ctrl_sw = voice.VoiceController(cfg=voice.VoiceConfig(annotate=True), mode="swarm", max_slots=8, rpc_fn=fake_rpc)
        rs = ctrl_sw.handle_utterance("open maps; check weather")
        self.assertEqual(rs["kind"], "swarm")
        self.assertEqual(sum(1 for m, _ in rpc_calls if m == "swarm.submit"), 2)
        rs_stop = ctrl_sw.handle_utterance("stop everything")
        self.assertLess(rs_stop["preempt_ms"], 100.0)
        self.assertTrue(any(m == "swarm.stop" and p.get("all") is True for m, p in rpc_calls))

    def test_pointer_aware_hover_routing_speech_onset_lock_and_global_overrides(self):
        import array
        import math
        import oma_use_tile_ui as tile_ui
        import oma_use_voice as voice

        # Deterministic GLib/D-Bus-valid per-slot app_id for --tile windows (no digit-leading segment!)
        self.assertEqual(tile_ui.slot_app_id("slot-3", 3), "dev.omause.slot3")
        self.assertEqual(tile_ui.slot_app_id("slot-12", 12, base_app_id="dev.omause.tile"), "dev.omause.slot12")
        for n in range(1, 17):
            aid = tile_ui.slot_app_id(f"slot-{n}", n)
            self.assertRegex(aid, r"^[a-zA-Z_][a-zA-Z0-9_-]*(\.[a-zA-Z_][a-zA-Z0-9_-]*)+$")

        swarm_st = {
            "ok": True,
            "slots": [
                {"slot_num": 1, "slot_id": "slot-1", "session": "swarm-slot-1", "target": "bg:swarm-slot-1", "name": "Desmos"},
                {"slot_num": 2, "slot_id": "slot-2", "session": "swarm-slot-2", "target": "bg:swarm-slot-2", "name": "Signed"},
                {"slot_num": 3, "slot_id": "slot-3", "session": "swarm-slot-3", "target": "bg:swarm-slot-3", "name": "Lichess"},
                {"slot_num": 4, "slot_id": "slot-4", "session": "swarm-slot-4", "target": "bg:swarm-slot-4", "name": "Pinta"},
            ],
        }

        # Case A: Hover over frameless --tile window dev.omause.slot3 (GLib-valid Wayland app_id)
        live_tile = {
            "ok": True,
            "monitors": [{"name": "DP-1", "activeWorkspace": {"id": 8}}],
            "cursor": {"x": 450, "y": 600},
            "windows": [
                {"address": "0x1", "workspace": {"id": 8}, "at": [0, 0], "size": [800, 500], "class": "dev.omause.slot1", "title": "oma-use-slot-1", "mapped": True, "hidden": False},
                {"address": "0x3", "workspace": {"id": 8}, "at": [0, 500], "size": [800, 500], "class": "dev.omause.slot3", "title": "oma-use-slot-3", "mapped": True, "hidden": False},
                {"address": "0x9", "workspace": {"id": 2}, "at": [0, 500], "size": [800, 500], "class": "dev.omause.slot4", "title": "oma-use-slot-4", "mapped": True, "hidden": False},
            ],
        }
        t0 = time.monotonic()
        hit_a = voice.resolve_pointer_target(live_tile, swarm_st)
        resolve_ms = (time.monotonic() - t0) * 1000.0
        self.assertIsNotNone(hit_a)
        self.assertEqual(hit_a["kind"], "swarm_slot")
        self.assertEqual(hit_a["source"], "tile_window")
        self.assertEqual(hit_a["slot_id"], "slot-3")
        self.assertEqual(hit_a["target"], "bg:swarm-slot-3")
        self.assertLess(resolve_ms, 5.0)

        # Case B: Hover over bottom-right cell of 2x2 single-window dev.omause.factory grid -> slot-4
        live_grid = {
            "ok": True,
            "monitors": [{"name": "DP-1", "activeWorkspace": {"id": 8}}],
            "cursor": {"x": 1400, "y": 820},
            "windows": [
                {"address": "0xf", "workspace": {"id": 8}, "at": [0, 0], "size": [1920, 1080], "class": "dev.omause.factory", "title": "Swarm", "mapped": True, "hidden": False},
            ],
        }
        hit_b = voice.resolve_pointer_target(live_grid, swarm_st)
        self.assertIsNotNone(hit_b)
        self.assertEqual(hit_b["kind"], "swarm_slot")
        self.assertEqual(hit_b["source"], "grid_cell")
        self.assertEqual(hit_b["slot_id"], "slot-4")
        self.assertEqual(hit_b["target"], "bg:swarm-slot-4")

        # Case C: Hover over regular live Hyprland desktop window
        live_reg = {
            "ok": True,
            "monitors": [{"name": "DP-1", "activeWorkspace": {"id": 1}}],
            "cursor": {"x": 300, "y": 300},
            "windows": [
                {"address": "0xabc", "workspace": {"id": 1}, "at": [0, 0], "size": [1200, 900], "class": "firefox", "title": "Quarterly Report", "mapped": True, "hidden": False},
            ],
        }
        hit_c = voice.resolve_pointer_target(live_reg, swarm_st)
        self.assertIsNotNone(hit_c)
        self.assertEqual(hit_c["kind"], "live_window")
        self.assertEqual(hit_c["address"], "0xabc")
        self.assertEqual(hit_c["title"], "Quarterly Report")

        # Speech-onset locking: hover over Tile 3 at onset -> cursor drifts to Tile 4 mid-sentence -> STILL targets Tile 3!
        cursor_pos = {"x": 450, "y": 600}  # Over slot-3
        rpc_calls: list[tuple[str, dict]] = []
        ran_calls: list[dict] = []

        def dyn_rpc(method: str, params: dict | None = None) -> dict:
            p = dict(params or {})
            rpc_calls.append((method, p))
            if method == "state":
                return {
                    "ok": True,
                    "monitors": [{"name": "DP-1", "activeWorkspace": {"id": 8}}],
                    "cursor": dict(cursor_pos),
                    "windows": [
                        {"address": "0x3", "workspace": {"id": 8}, "at": [0, 500], "size": [800, 500], "class": "dev.omause.slot.3", "title": "oma-use-slot-3", "mapped": True, "hidden": False},
                        {"address": "0x4", "workspace": {"id": 8}, "at": [800, 500], "size": [800, 500], "class": "dev.omause.slot.4", "title": "oma-use-slot-4", "mapped": True, "hidden": False},
                    ],
                }
            if method == "swarm.status":
                return swarm_st
            return {"ok": True}

        def fake_run(**kwargs) -> dict:
            ran_calls.append(kwargs)
            return {"ok": True, "status": "done", "summary": "done"}

        ctrl = voice.VoiceController(
            cfg=voice.VoiceConfig(annotate=True, pointer_aware=True),
            mode="swarm",
            rpc_fn=dyn_rpc,
            run_fn=fake_run,
        )

        vad = voice.EnergyVAD(rms_threshold=400, silence_ms=100, min_speech_ms=60, pre_roll_ms=40, on_onset=ctrl.lock_pointer_target)
        silent = b"\x00\x00" * voice.FRAME_SAMPLES
        speech = array.array(
            "h",
            [int(6000 * math.sin(2.0 * math.pi * 440.0 * i / voice.SAMPLE_RATE)) for i in range(voice.FRAME_SAMPLES)],
        ).tobytes()

        vad.feed(silent)
        vad.feed(speech)  # Fires on_onset -> locks slot-3!
        # Mid-sentence hand drift onto slot-4!
        cursor_pos["x"] = 1100
        cursor_pos["y"] = 600
        for _ in range(4):
            vad.feed(speech)
        wav = None
        for _ in range(8):
            out = vad.feed(silent)
            if out is not None:
                wav = out
                break
        self.assertIsNotNone(wav)

        # Utterance finishes while cursor is over slot-4 -> MUST still land on locked slot-3!
        r_locked = ctrl.handle_utterance("scroll down", async_run=False)
        self.assertEqual(r_locked["slot_id"], "slot-3")
        self.assertEqual(ran_calls[-1]["session"], "swarm-slot-3")
        self.assertTrue(any(m == "swarm.voice_focus" and p.get("slot_id") == "slot-3" and p.get("locked") is True for m, p in rpc_calls))

        # Global override verbs: "stop all" stops ALL slots even while hovering slot-4!
        rpc_calls.clear()
        r_stop_all = ctrl.handle_utterance("stop all", async_run=False)
        self.assertEqual(r_stop_all["scope"], "all")
        self.assertTrue(any(m == "swarm.stop" and p.get("all") is True for m, p in rpc_calls))

        # Slot-scoped "stop" while hovering slot-4 stops JUST slot-4
        rpc_calls.clear()
        r_stop_one = ctrl.handle_utterance("stop", async_run=False)
        self.assertEqual(r_stop_one["scope"], "slot")
        self.assertEqual(r_stop_one["slot_id"], "slot-4")
        self.assertTrue(any(m == "swarm.stop" and p.get("slot_id") == "slot-4" for m, p in rpc_calls))

        # Global override "open 2 more slots" submits globally even while hovering slot-4
        rpc_calls.clear()
        r_spawn = ctrl.handle_utterance("open 2 more slots check docs", async_run=False)
        self.assertEqual(r_spawn["kind"], "swarm")
        self.assertTrue(r_spawn["global_override"])
        self.assertEqual(sum(1 for m, _ in rpc_calls if m == "swarm.submit"), 2)

    def test_60fps_shm_ring_smooth_pointer_glide_and_fast_vlm_defaults(self):
        # 1. Double-buffered 60fps SHM frame ring write/read (<1ms) + in-place cursor update
        w, h = 640, 360
        stride = w * 4
        frame_a = bytes([10, 20, 30, 255]) * (w * h)
        frame_b = bytes([40, 50, 60, 255]) * (w * h)
        with tempfile.TemporaryDirectory() as td:
            shm_path = os.path.join(td, "slot-1.shm")
            writer = wl.ShmFrameWriter(shm_path, w, h, stride, wl.WL_SHM_FORMAT_XRGB8888)
            reader = wl.ShmFrameReader(shm_path)
            try:
                self.assertIsNone(reader.read_frame_if_new())
                t0 = time.monotonic()
                seq1 = writer.write_frame(frame_a)
                got1 = reader.read_frame_if_new()
                xfer_ms = (time.monotonic() - t0) * 1000.0
                self.assertEqual(seq1, 1)
                self.assertIsNotNone(got1)
                hdr1, buf1 = got1
                self.assertEqual(hdr1["width"], w)
                self.assertEqual(hdr1["height"], h)
                self.assertEqual(bytes(buf1[:4]), bytes([10, 20, 30, 255]))
                self.assertLess(xfer_ms, 25.0)
                # Idle read returns None without copying pixels
                self.assertIsNone(reader.read_frame_if_new())

                # Live 60fps cursor update without pixel copy
                writer.update_cursor(321, 145)
                hdr_c = reader.read_header()
                self.assertEqual((hdr_c["cursor_x"], hdr_c["cursor_y"]), (321, 145))

                # Second frame flips active_idx cleanly
                seq2 = writer.write_frame(frame_b)
                got2 = reader.read_frame_if_new()
                self.assertEqual(seq2, 2)
                self.assertIsNotNone(got2)
                self.assertNotEqual(got2[0]["active_idx"], hdr1["active_idx"])
                self.assertEqual(bytes(got2[1][:4]), bytes([40, 50, 60, 255]))
            finally:
                reader.close()
                writer.close(unlink=True)
                self.assertFalse(os.path.exists(shm_path))

        # 2. Cubic ease-out pointer glide curve & runner --smooth-cursor / --instant-cursor plumbing
        pts = wl.cubic_ease_out_path(0, 0, 600, 300, steps=6)
        self.assertEqual(len(pts), 6)
        self.assertEqual(pts[-1], (600, 300))
        # Ease-out moves faster initially than linear (first step > 100px out of 600px)
        self.assertGreater(pts[0][0], 150)
        self.assertEqual(wl.cubic_ease_out_path(100, 100, 103, 102, steps=6), [(103, 102)])

        seen_smooth: list[bool] = []

        def cap_rpc(method: str, params: dict | None = None) -> dict:
            p = dict(params or {})
            if method == "state":
                return {"ok": True, "compositor": "sway", "fence": {"display_id": "bg:t", "generation": 1, "ts_ms": 1}, "windows": []}
            if method == "input.click":
                seen_smooth.append(bool(p.get("smooth")))
            return {"ok": True}

        runner.run_goal("click 100 200", mode="bg", session="t", rpc_fn=cap_rpc, smooth_cursor=True)
        runner.run_goal("click 100 200", mode="bg", session="t", rpc_fn=cap_rpc, smooth_cursor=False)
        self.assertEqual(seen_smooth, [True, False])

        # 3. Fast VLM defaults (480px, Q75, max_tokens=256) & aggressive AX-first routing
        with tempfile.TemporaryDirectory() as td:
            vcfg = runner.load_vlm_config(config_path=os.path.join(td, "missing.toml"), env={})
            self.assertEqual(vcfg.vision_max_width, 480)
            self.assertEqual(vcfg.jpeg_quality, 75)
            self.assertEqual(vcfg.max_tokens, 256)
            self.assertEqual(vcfg.vision_mode, "auto")

        rich_ax = [{"ref": i, "role": "btn", "name": f"Button {i}", "cx": 50 * i, "cy": 100} for i in range(1, 6)]
        st_web = {"windows": [{"focused": True, "title": "Resy Reservations - Chromium", "class": "chromium"}]}
        st_canvas = {"windows": [{"focused": True, "title": "Pinta - Untitled", "class": "pinta"}]}
        self.assertFalse(runner.should_use_vision(st_web, rich_ax, vision_mode="auto"))
        self.assertTrue(runner.should_use_vision(st_canvas, rich_ax, vision_mode="auto"))

    def test_2tier_reflex_grounder_config_routing_and_escalation(self):
        import http.server
        import socketserver

        self.assertTrue(runner.is_reflex_goal("click Target 7"))
        self.assertTrue(runner.is_reflex_goal("tap the blue Save icon"))
        self.assertFalse(runner.is_reflex_goal("click Search then type hello and press Return"))
        self.assertFalse(runner.is_reflex_goal("extract total price and summarize"))

        # Config loading of [vlm].reflex_url & [vlm].reflex_model
        with tempfile.TemporaryDirectory() as td:
            cfg_p = os.path.join(td, "config.toml")
            with open(cfg_p, "w", encoding="utf-8") as fh:
                fh.write('[vlm]\nbase_url = "http://127.0.0.1:8000/v1"\nmodel = "planner"\nreflex_url = "http://127.0.0.1:8195/v1"\nreflex_model = "fast-gui"\n')
            vcfg = runner.load_vlm_config(config_path=cfg_p, env={})
            self.assertTrue(vcfg.reflex_configured)
            self.assertEqual(vcfg.reflex_url, "http://127.0.0.1:8195/v1")
            self.assertEqual(vcfg.reflex_model, "fast-gui")

        # Mock Reflex server (returns 0-1000 norm coords) + Mock Planner server (escalation check)
        calls: list[str] = []

        class ReflexHandler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                n = int(self.headers.get("Content-Length") or 0)
                self.rfile.read(n)
                calls.append("reflex")
                out = json.dumps({"choices": [{"message": {"content": '{"x": 500, "y": 250}'}}]}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(out)))
                self.end_headers()
                self.wfile.write(out)

        class PlannerHandler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                n = int(self.headers.get("Content-Length") or 0)
                self.rfile.read(n)
                calls.append("planner")
                out = json.dumps({"choices": [{"message": {"content": '{"action": "done", "summary": "planned"}'}}]}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(out)))
                self.end_headers()
                self.wfile.write(out)

        s_ref = socketserver.ThreadingTCPServer(("127.0.0.1", 0), ReflexHandler)
        s_pln = socketserver.ThreadingTCPServer(("127.0.0.1", 0), PlannerHandler)
        threading.Thread(target=s_ref.serve_forever, daemon=True).start()
        threading.Thread(target=s_pln.serve_forever, daemon=True).start()

        clicked: list[tuple[int, int]] = []

        def fake_rpc(method: str, params: dict | None = None) -> dict:
            p = dict(params or {})
            if method == "state":
                return {
                    "ok": True,
                    "compositor": "sway",
                    "fence": {"display_id": "bg:r", "generation": 1, "ts_ms": 1},
                    "monitors": [{"name": "HEADLESS-1", "width": 1000, "height": 800, "focused": True}],
                    "windows": [{"id": 1, "app_id": "pinta", "title": "Pinta Canvas", "focused": True}],
                }
            if method == "ax.tree":
                return {"ok": True, "items": []}
            if method == "capture":
                with open(p["out_path"], "wb") as fh:
                    fh.write(b"\xff\xd8\xff\xe0test")
                return {"ok": True, "width": 480, "height": 384}
            if method == "input.click":
                clicked.append((int(p["x"]), int(p["y"])))
                return {"ok": True}
            return {"ok": True}

        try:
            cfg = runner.VLMConfig(
                base_url=f"http://127.0.0.1:{s_pln.server_address[1]}/v1",
                model="planner",
                reflex_url=f"http://127.0.0.1:{s_ref.server_address[1]}/v1",
                reflex_model="fast-gui",
                vision_mode="always",
            )
            # 1) Direct visual reflex goal routes straight to Reflex grounder (500,250 of 1000x800 -> 500,200)
            r1 = runner.run_goal("tap the blue Target button", mode="bg", session="r", vlm_config=cfg, rpc_fn=fake_rpc, smooth_cursor=False)
            self.assertTrue(r1["ok"])
            self.assertEqual(r1.get("subtier"), "reflex")
            self.assertEqual(clicked[-1], (500, 200))
            self.assertEqual(calls, ["reflex"])

            # 2) Multi-step planning goal routes cleanly to primary Planner
            calls.clear()
            r2 = runner.run_goal("extract total price and summarize", mode="bg", session="r", vlm_config=cfg, rpc_fn=fake_rpc, smooth_cursor=False)
            self.assertTrue(r2["ok"])
            self.assertEqual(calls, ["planner"])
        finally:
            s_ref.shutdown()
            s_ref.server_close()
            s_pln.shutdown()
            s_pln.server_close()

    def test_nl_swarm_splitter_and_hold_tap_controller(self) -> None:
        """Verify NL swarm splitting (1 vs multi-site fan-out vs hovered steer vs stop/close all),
        HoldTapController hold>=250ms vs quick-tap<250ms, pre-press cancel hook, ASR fallback, and keep_open."""
        import http.server
        import oma_use_voice as voice
        import oma_used_factory as factory

        # 1. NL Swarm Task Splitter — single-site, multi-site fan-out (LLM + fallback), max_slots cap
        def fake_llm(text: str, cap: int):
            if "best buy" in text.lower():
                return {
                    "tasks": [
                        {"name": "Best Buy AirPods", "url": "https://www.bestbuy.com/", "goal": "Check AirPods Pro pickup at Best Buy"},
                        {"name": "Target AirPods", "url": "https://www.target.com/", "goal": "Check AirPods Pro pickup at Target"},
                        {"name": "Apple AirPods", "url": "https://www.apple.com/", "goal": "Check AirPods Pro pickup at Apple"},
                    ]
                }
            return {
                "tasks": [
                    {"name": "SeatGeek Lakers", "url": "https://seatgeek.com/", "goal": "Check Lakers tickets on SeatGeek"}
                ]
            }

        t_single = voice.plan_swarm_tasks("check Lakers tickets on SeatGeek", max_slots=8, llm_fn=fake_llm)
        self.assertEqual(len(t_single), 1)
        self.assertEqual(t_single[0]["url"], "https://seatgeek.com/")

        t_multi = voice.plan_swarm_tasks(
            "compare AirPods Pro 3 pickup at Best Buy, Target, and Apple", max_slots=8, llm_fn=fake_llm
        )
        self.assertEqual(len(t_multi), 3)
        self.assertEqual([x["url"] for x in t_multi], ["https://www.bestbuy.com/", "https://www.target.com/", "https://www.apple.com/"])

        # Respect max_slots ceiling
        t_capped = voice.plan_swarm_tasks(
            "compare AirPods Pro 3 pickup at Best Buy, Target, and Apple", max_slots=2, llm_fn=fake_llm
        )
        self.assertEqual(len(t_capped), 2)

        # Deterministic zero-network fallback handles multi-site fan-out cleanly too
        t_fb = voice._fallback_plan_swarm_tasks("compare headphones at Best Buy, Target, and Amazon", max_slots=8)
        self.assertEqual(len(t_fb), 3)
        self.assertEqual([x["url"] for x in t_fb], ["https://www.bestbuy.com/", "https://www.target.com/", "https://www.amazon.com/"])

        # 2. Swarm routing: close all / clear swarm -> global stop; non-slot live_window in swarm mode -> WS 8 swarm!
        self.assertEqual(voice.classify_utterance("close all", default_mode="swarm")["kind"], "stop")
        self.assertEqual(voice.classify_utterance("clear swarm", default_mode="swarm")["kind"], "stop")
        live_win = {"kind": "live_window", "class": "foot", "title": "terminal"}
        r_sw = voice.classify_utterance("check Lakers tickets on SeatGeek", default_mode="swarm", pointer_target=live_win)
        self.assertEqual(r_sw["kind"], "swarm")
        slot_hit = {"kind": "swarm_slot", "slot_id": "slot-2", "slot_num": 2, "session": "factory-slot-2", "target": "bg:factory-slot-2", "name": "SeatGeek"}
        r_steer = voice.classify_utterance("filter under 200 dollars", default_mode="swarm", pointer_target=slot_hit)
        self.assertEqual(r_steer["kind"], "run")
        self.assertEqual(r_steer["slot_id"], "slot-2")
        self.assertEqual(r_steer["session"], "factory-slot-2")

        # 3. ASRClient automatic fallback URL failover
        class _FallbackASR(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                n = int(self.headers.get("Content-Length") or "0")
                _ = self.rfile.read(n)
                raw = json.dumps({"text": "compare AirPods Pro 3 pickup at Best Buy, Target, and Apple"}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def log_message(self, *args):
                pass

        srv_asr = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _FallbackASR)
        threading.Thread(target=srv_asr.serve_forever, daemon=True).start()
        try:
            asr_cfg = voice.VoiceConfig(
                asr_url="http://127.0.0.1:1/inference",  # unreachable primary
                asr_fallback_url=f"http://127.0.0.1:{srv_asr.server_address[1]}/inference",
            )
            asr_res = voice.ASRClient(asr_cfg, timeout_s=2.0).transcribe_wav(voice.pcm16_to_wav(b"\x10\x00" * 3200))
            self.assertIn("Best Buy", asr_res["text"])
            self.assertTrue(asr_res.get("fallback_used"))
        finally:
            srv_asr.shutdown()
            srv_asr.server_close()

        # 4. HoldTapController: cancel hook, press-onset pointer lock, quick-tap (<250ms), hold (>=250ms)
        now = [500.0]
        cancelled = []
        toggled = []
        submitted_rpc = []
        steered_runs = []
        pills = []
        hover_mode = ["ws8"]

        def fake_rpc(method: str, params=None):
            p = params or {}
            if method == "state":
                if hover_mode[0] == "slot2":
                    return {
                        "ok": True,
                        "monitors": [{"name": "DP-1", "activeWorkspace": {"id": 8}}],
                        "cursor": {"x": 1200, "y": 200},
                        "windows": [
                            {"address": "0x2", "workspace": {"id": 8}, "at": [850, 0], "size": [840, 688], "class": "dev.omause.slot2", "title": "oma-use-slot-2", "mapped": True, "hidden": False},
                        ],
                    }
                return {
                    "ok": True,
                    "monitors": [{"name": "DP-2", "activeWorkspace": {"id": 2}}],
                    "cursor": {"x": 200, "y": 200},
                    "windows": [
                        {"address": "0x9", "workspace": {"id": 2}, "at": [0, 0], "size": [800, 600], "class": "foot", "title": "terminal", "mapped": True, "hidden": False},
                    ],
                }
            if method == "swarm.status":
                return {"ok": True, "slots": [{"slot_num": 2, "slot_id": "slot-2", "session": "factory-slot-2", "target": "bg:factory-slot-2", "name": "SeatGeek"}]}
            if method == "swarm.submit":
                submitted_rpc.append(p)
                return {"ok": True, "slot_id": f"slot-{len(submitted_rpc)}"}
            if method == "annotate.show":
                pills.append(p.get("text"))
                return {"ok": True}
            return {"ok": True}

        def fake_run(**kw):
            steered_runs.append(kw)
            return {"ok": True, "status": "done", "summary": "filtered"}

        class _StubASR:
            def __init__(self, text: str):
                self.text = text

            def transcribe_wav(self, wav_bytes: bytes) -> dict:
                return {"text": self.text, "asr_ms": 42.0}

        with tempfile.TemporaryDirectory() as td:
            vcfg = voice.VoiceConfig(hold_threshold_ms=250.0, pointer_aware=True, annotate=True)
            vctrl = voice.VoiceController(
                cfg=vcfg,
                mode="swarm",
                pointer_aware=True,
                keep_open=True,
                task_planner=lambda txt, cap: voice.plan_swarm_tasks(txt, max_slots=cap, llm_fn=fake_llm),
                rpc_fn=fake_rpc,
                run_fn=fake_run,
            )
            stub_asr = _StubASR("compare AirPods Pro 3 pickup at Best Buy, Target, and Apple")
            ht = voice.HoldTapController(
                cfg=vcfg,
                state_dir=td,
                clock=lambda: now[0],
                cancel_fn=lambda: (cancelled.append(True), True)[1],
                voice_controller=vctrl,
                asr_client=stub_asr,
                start_rec_fn=lambda: 999999,
                stop_rec_fn=lambda _pid: b"\x20\x00" * 6400,
                toggle_open_fn=lambda: (toggled.append("toggled"), {"ok": True, "action": "open_voice_started"})[1],
            )

            # 4a) Quick tap (<250ms) -> fires cancel hook + toggles continuous Open Voice Mode
            d1 = ht.down()
            self.assertTrue(d1["cancelled_external"])
            self.assertEqual(d1["pill"], "● SWARM · WS 8")
            now[0] += 0.12  # 120 ms
            u1 = ht.up()
            self.assertEqual(u1["mode"], "tap")
            self.assertEqual(len(toggled), 1)
            self.assertEqual(len(submitted_rpc), 0)

            # 4b) Hold (>=250ms) off-tile -> splits into 3 parallel WS 8 tasks with keep_open=True!
            d2 = ht.down()
            self.assertEqual(d2["pill"], "● SWARM · WS 8")
            now[0] += 0.85  # 850 ms
            u2 = ht.up()
            self.assertEqual(u2["mode"], "hold")
            self.assertEqual(len(submitted_rpc), 3)
            self.assertTrue(all(s.get("keep_open") is True for s in submitted_rpc))

            # 4c) Hold (>=250ms) while hovering dev.omause.slot2 -> pill 'SWARM · SLOT 2' & steers factory-slot-2!
            hover_mode[0] = "slot2"
            stub_asr.text = "sort by lowest price"
            d3 = ht.down()
            self.assertEqual(d3["pill"], "● SWARM · SLOT 2")
            now[0] += 0.60  # 600 ms
            u3 = ht.up()
            self.assertEqual(u3["mode"], "hold")
            self.assertEqual(len(steered_runs), 1)
            self.assertEqual(steered_runs[0]["session"], "factory-slot-2")
            self.assertEqual(steered_runs[0]["goal"], "sort by lowest price")
            self.assertEqual(len(cancelled), 3)

        # 5. FactoryManager keep_open=True keeps finished interactive slots open until stopped
        mgr = factory.FactoryManager(max_slots=4, job_runner=lambda _slot: {"ok": True, "status": "done", "summary": "ready"})
        try:
            sub = mgr.submit("check tickets", name="Tickets", keep_open=True, reap_delay_s=0.0)
            self.assertTrue(sub["ok"])
            time.sleep(0.15)
            st = mgr.status()
            self.assertEqual(st["active_count"], 1)
            self.assertEqual(st["slots"][0]["state"], "done")
            mgr.stop(stop_all=True)
            time.sleep(0.1)
            self.assertEqual(mgr.status()["active_count"], 0)
        finally:
            mgr.stop(stop_all=True)

    def test_telemetry_flight_recorder_snap_http_and_eviction(self):
        import urllib.request
        from PIL import Image
        import oma_use_telemetry as telem
        import oma_use_tile_ui as tile_ui
        import oma_use_voice as voice
        import oma_used_factory as factory

        # 1. Flight recorder JSONL write / filter / format + per-slot rolling log
        with tempfile.TemporaryDirectory() as td:
            telem.log_event("voice.trigger", state_root=td, action="down", hover_target="slot-1", pill="● SWARM · SLOT 1")
            telem.log_event("voice.asr", state_root=td, latency_ms=142.5, transcript="check wikipedia")
            telem.log_event("swarm.slot.action", state_root=td, slot_id="slot-1", step=1, subtier="reflex", raw_action="click", target_xy=[320, 240], latency_ms=265.0)
            telem.append_slot_log("slot-1", "viewer started", state_root=td)
            telem.append_slot_log("slot-1", "attached shm", state_root=td)

            all_evs = telem.read_events(last=10, state_root=td)
            self.assertEqual(len(all_evs), 3)
            voice_evs = telem.read_events(last=10, event_prefix="voice.", state_root=td)
            self.assertEqual(len(voice_evs), 2)
            slot_evs = telem.read_events(last=10, slot_id="slot-1", state_root=td)
            self.assertEqual(len(slot_evs), 1)
            formatted = telem.format_event_line(slot_evs[0])
            self.assertIn("[swarm.slot.action]", formatted)
            self.assertIn("slot-1", formatted)
            self.assertIn("265.0ms", formatted)

            tail = telem.read_slot_log_tail("slot-1", lines=5, state_root=td)
            self.assertIn("viewer started", tail)
            self.assertIn("attached shm", tail)

            # 2. Instant snap + composite labeled grid + loopback HTTP/SSE debug stream
            sample_jpg = os.path.join(td, "sample.jpg")
            Image.new("RGB", (320, 200), (24, 92, 160)).save(sample_jpg, format="JPEG")

            def fake_rpc(method, params=None):
                p = params or {}
                if method == "swarm.status":
                    return {
                        "ok": True,
                        "max_slots": 8,
                        "active_count": 1,
                        "queued_count": 0,
                        "total_actions": 3,
                        "slots": [{
                            "slot_num": 1,
                            "slot_id": "slot-1",
                            "session": "factory-slot-1",
                            "target": "bg:factory-slot-1",
                            "name": "Wikipedia",
                            "state": "running",
                            "actions_count": 3,
                            "elapsed_ms": 920,
                            "cursor": {"x": 160, "y": 90},
                            "color": "#38bdf8",
                        }],
                    }
                if method == "status":
                    return {"ok": True, "pid": 4242, "contexts": {}}
                if method == "capture":
                    Image.new("RGB", (320, 200), (24, 92, 160)).save(p["out_path"], format="JPEG")
                    return {"ok": True, "path": p["out_path"]}
                return {"ok": True}

            grid_p = os.path.join(td, "grid.png")
            out_dir = os.path.join(td, "snaps")
            sn = telem.snap_swarm(fake_rpc, snap_all=True, grid_path=grid_p, out_dir=out_dir)
            self.assertTrue(sn["ok"])
            self.assertTrue(os.path.isfile(grid_p))
            self.assertEqual(len(sn["snaps"]), 1)
            self.assertTrue(os.path.isfile(sn["snaps"][0]["path"]))

            srv, port = telem.serve_swarm_http(fake_rpc, host="127.0.0.1", port=0, fps=5.0, state_root=td)
            t_srv = threading.Thread(target=srv.serve_forever, daemon=True)
            t_srv.start()
            try:
                base = f"http://127.0.0.1:{port}"
                with urllib.request.urlopen(f"{base}/status.json", timeout=3.0) as r:
                    st_j = json.loads(r.read().decode("utf-8"))
                    self.assertTrue(st_j["ok"])
                    self.assertEqual(st_j["swarm"]["active_count"], 1)
                    self.assertGreaterEqual(len(st_j["recent_events"]), 3)
                with urllib.request.urlopen(f"{base}/grid.jpg", timeout=3.0) as r:
                    jpg_b = r.read()
                    self.assertEqual(r.headers.get("Content-Type"), "image/jpeg")
                    self.assertTrue(jpg_b.startswith(b"\xff\xd8"))
                with urllib.request.urlopen(f"{base}/slot/1.jpg", timeout=3.0) as r:
                    sjpg = r.read()
                    self.assertTrue(sjpg.startswith(b"\xff\xd8"))
                with urllib.request.urlopen(f"{base}/events?once=1&last=5", timeout=3.0) as r:
                    sse_txt = r.read().decode("utf-8")
                    self.assertIn("data: ", sse_txt)
                    self.assertIn("voice.asr", sse_txt)
            finally:
                srv._stop_event.set()
                srv.shutdown()
                srv.server_close()
                t_srv.join(timeout=2.0)

        # 3. Auto-evict oldest finished keep_open slot (prevents 8/8 queue deadlock!)
        mgr = factory.FactoryManager(max_slots=2, job_runner=lambda _slot: {"ok": True, "status": "done", "summary": "ok"})
        try:
            r1 = mgr.submit("open wikipedia", name="Wiki", keep_open=True, reap_delay_s=0.0)
            r2 = mgr.submit("open desmos", name="Desmos", keep_open=True, reap_delay_s=0.0)
            self.assertFalse(r1["queued"])
            self.assertFalse(r2["queued"])
            time.sleep(0.18)
            r3 = mgr.submit("open github", name="GitHub", keep_open=True, reap_delay_s=0.0)
            self.assertTrue(r3["ok"])
            self.assertFalse(r3["queued"])
            self.assertEqual(mgr.status()["queued_count"], 0)
            self.assertEqual(mgr.status()["active_count"], 2)
        finally:
            mgr.stop(stop_all=True)

        # 4. Balanced Hyprland grid arrange specs & empty-session Reflex/planner guards
        self.assertEqual(tile_ui.build_grid_arrange_spec(["0x1", "0x2"]), "0x1 | 0x2")
        self.assertEqual(tile_ui.build_grid_arrange_spec(["0x1", "0x2", "0x3", "0x4"]), "0x1/0x3 | 0x2/0x4")
        self.assertEqual(
            tile_ui.build_grid_arrange_spec([f"0x{i}" for i in range(1, 9)]),
            "0x1/0x5 | 0x2/0x6 | 0x3/0x7 | 0x4/0x8",
        )
        self.assertFalse(runner.is_reflex_goal("Open a new desktop session"))
        norm_empty = voice._normalize_planned_tasks(
            [{"name": "Session 1", "url": "", "cmd": [], "goal": "Open a new desktop session"}],
            "open a new desktop session",
            8,
        )
        self.assertEqual(norm_empty, [])
        norm_search = voice._normalize_planned_tasks(
            [{"name": "Weather", "url": "", "cmd": [], "goal": "Check San Francisco weather"}],
            "check San Francisco weather",
            8,
        )
        self.assertEqual(len(norm_search), 1)
        self.assertTrue(norm_search[0]["url"].startswith("https://"))
        salvaged = runner.extract_json_object('```json\n{"action": "done", "summary": "Explored Wikipedia homepage successfully')
        self.assertEqual(salvaged["action"], "done")
        self.assertIn("Wikipedia", salvaged["summary"])
        salvaged_batch = runner.extract_json_object(
            '```json\n{"actions": [{"action": "scroll", "direction": "down", "notches": 5, "x": 420, "y": 400}], "memo": "Browsing Qwen models...'
        )
        self.assertEqual(len(salvaged_batch["actions"]), 1)
        self.assertEqual(salvaged_batch["actions"][0]["action"], "scroll")
        self.assertEqual(
            voice._sanitize_planned_url("https://www.openstreetmap.org/search?query=Kyoto+Station"),
            "https://www.openstreetmap.org/",
        )
        self.assertEqual(
            voice._sanitize_planned_url("https://en.wikipedia.org/w/index.php?search=Shinjuku"),
            "https://en.wikipedia.org/",
        )
        self.assertEqual(
            voice._sanitize_planned_url("https://github.com/neovim/neovim/releases"),
            "https://github.com/neovim/neovim/releases",
        )

    def test_atomic_voice_tiling_layout_and_shm_dynamic_resize(self):
        import oma_use_tile_ui as tile_ui
        import oma_use_voice as voice
        import oma_used_wayland as wl

        # 1. Crisp 1:1 native Sway resolutions up to 4K (zero blurry upscaling, zero letterbox bars!)
        w1, h1 = tile_ui.compute_tile_sway_resolution(3416, 1390)
        self.assertEqual((w1, h1), (3416, 1390))
        w5k, h5k = tile_ui.compute_tile_sway_resolution(5120, 2160)
        self.assertEqual(w5k % 2, 0)
        self.assertEqual(h5k % 2, 0)
        self.assertLessEqual(w5k, 3840)
        self.assertAlmostEqual(w5k / h5k, 5120 / 2160, delta=0.02)
        self.assertEqual(tile_ui.compute_tile_sway_resolution(844, 688), (844, 688))

        # 2. Atomic layout spec builder (`grid`, `cols`, `rows`, `left_main`)
        self.assertEqual(tile_ui.build_layout_arrange_spec(["0x1", "0x2", "0x3"], mode="cols"), "0x1 | 0x2 | 0x3")
        self.assertEqual(tile_ui.build_layout_arrange_spec(["0x1", "0x2", "0x3"], mode="rows"), "0x1/0x2/0x3")
        self.assertEqual(tile_ui.build_layout_arrange_spec(["0x1", "0x2", "0x3", "0x4"], mode="left_main", primary_idx=1), "0x2 | 0x1/0x3/0x4")

        # 3. Voice atomic layout classification & dispatch (never spawns browsers!)
        self.assertEqual(voice.classify_utterance("tile windows grid", default_mode="swarm")["kind"], "layout")
        self.assertEqual(voice.classify_utterance("tile these in a grid", default_mode="swarm")["op"], "grid")
        sw_cmd = voice.classify_utterance("swap 1 and 4", default_mode="swarm")
        self.assertEqual((sw_cmd["kind"], sw_cmd["op"], sw_cmd["a"], sw_cmd["b"]), ("layout", "swap", 1, 4))
        lm_cmd = voice.classify_utterance("put slot 2 on the left half and stack the rest", default_mode="swarm")
        self.assertEqual((lm_cmd["kind"], lm_cmd["op"], lm_cmd["slot_num"]), ("layout", "left_main", 2))
        slot3 = {"kind": "swarm_slot", "slot_id": "slot-3", "slot_num": 3, "session": "factory-slot-3", "target": "bg:factory-slot-3"}
        fs_cmd = voice.classify_utterance("fullscreen this", default_mode="swarm", pointer_target=slot3)
        self.assertEqual((fs_cmd["kind"], fs_cmd["op"], fs_cmd["slot_num"]), ("layout", "fullscreen", 3))
        cl_cmd = voice.classify_utterance("close this", default_mode="swarm", pointer_target=slot3)
        self.assertEqual((cl_cmd["kind"], cl_cmd["scope"], cl_cmd["slot_id"]), ("stop", "slot", "slot-3"))

        layout_calls = []
        rpc_calls = []
        ctrl = voice.VoiceController(
            cfg=voice.VoiceConfig(annotate=True, pointer_aware=False),
            mode="swarm",
            layout_fn=lambda cmd: (layout_calls.append(cmd), {"ok": True, "op": cmd["op"], "ms": 8.4})[1],
            rpc_fn=lambda m, p=None: (rpc_calls.append((m, p)), {"ok": True})[1],
        )
        res = ctrl.handle_utterance("put slot 2 on the left half and stack the rest")
        self.assertTrue(res["ok"])
        self.assertEqual(res["kind"], "layout")
        self.assertEqual(len(layout_calls), 1)
        self.assertFalse(any(m == "swarm.submit" for m, _ in rpc_calls))

        # 4. ShmFrameReader seamlessly re-mmaps when Sway output resolution grows!
        with tempfile.TemporaryDirectory() as td:
            p = os.path.join(td, "ring.shm")
            w_small = wl.ShmFrameWriter(p, 160, 120, 160 * 4, wl.DRM_FORMAT_XBGR8888)
            w_small.write_frame(bytes([10, 20, 30, 255] * (160 * 120)), ts_ms=500)
            rd = wl.ShmFrameReader(p)
            try:
                f1 = rd.read_frame_if_new()
                self.assertIsNotNone(f1)
                self.assertEqual((f1[0]["width"], f1[0]["height"]), (160, 120))
                w_small.close(unlink=False)
                w_big = wl.ShmFrameWriter(p, 320, 240, 320 * 4, wl.DRM_FORMAT_XBGR8888)
                w_big.write_frame(bytes([40, 50, 60, 255] * (320 * 240)), ts_ms=600)
                f2 = rd.read_frame_if_new()
                self.assertIsNotNone(f2)
                self.assertEqual((f2[0]["width"], f2[0]["height"]), (320, 240))
                w_big.close(unlink=True)
            finally:
                rd.close()

            # 5. mute_check_cmd config loading & numbered spawn bypass
            cfg_p = os.path.join(td, "config.toml")
            with open(cfg_p, "w", encoding="utf-8") as fh:
                fh.write('[voice]\nmute_check_cmd = "/bin/false"\n')
            vcfg = voice.load_voice_config(cfg_p)
            self.assertEqual(vcfg.mute_check_cmd, "/bin/false")
            self.assertIsNone(
                voice._parse_global_spawn(
                    "Launch 8 mixed tasks: 1) open Wikipedia, 2) open Desmos, 3) open foot terminal"
                )
            )

        # 6. run_goal cancel_event aborts cleanly (including mid-wait!) without post-stop RPC errors
        ev_cancel = threading.Event()
        ev_cancel.set()
        res_cancel = runner.run_goal(
            goal="scroll down",
            mode="bg",
            session="cancel-test",
            rpc_fn=lambda m, p=None: {"ok": True},
            cancel_event=ev_cancel,
        )
        self.assertEqual(res_cancel["status"], "preempted")

        ev_wait = threading.Event()
        threading.Timer(0.05, ev_wait.set).start()
        t_w0 = time.monotonic()
        res_wait = runner.run_goal(
            goal="wait 5s",
            mode="bg",
            session="cancel-wait-test",
            rpc_fn=lambda m, p=None: {"ok": True, "monitors": [], "windows": []},
            cancel_event=ev_wait,
        )
        self.assertEqual(res_wait["status"], "preempted")
        self.assertLess(time.monotonic() - t_w0, 1.0)

        # 7. Fallback numbered-list splitter extracts mixed URL + native Linux app cmds cleanly
        fb_num = voice._fallback_plan_swarm_tasks(
            "Launch 4 mixed tasks: 1) open Wikipedia homepage, 2) open Desmos calculator, 3) open native foot terminal, and 4) open native omacalc calculator",
            max_slots=8,
        )
        self.assertEqual(len(fb_num), 4)
        self.assertEqual(fb_num[0]["url"], "https://en.wikipedia.org/")
        self.assertEqual(fb_num[1]["url"], "https://www.desmos.com/calculator")
        self.assertEqual(fb_num[2]["url"], "")
        self.assertIn("foot", fb_num[2]["goal"].lower())

        # 8. Auto-eviction pre-claims finalization under lock (zero queuing race under slow _stop_bg_session)
        import oma_used_factory as factory
        mgr_ev = factory.FactoryManager(
            max_slots=2,
            job_runner=lambda _slot: {"ok": True, "status": "done", "summary": "ok"},
        )
        orig_stop = mgr_ev._stop_bg_session
        def slow_stop(slot):
            time.sleep(0.08)
            return orig_stop(slot)
        mgr_ev._stop_bg_session = slow_stop
        try:
            a1 = mgr_ev.submit("task 1", name="T1", keep_open=True, reap_delay_s=0.0)
            a2 = mgr_ev.submit("task 2", name="T2", keep_open=True, reap_delay_s=0.0)
            self.assertFalse(a1["queued"])
            self.assertFalse(a2["queued"])
            time.sleep(0.12)
            # Burst 2 new Wave-2 jobs over open keep_open tiles: must evict atomically with ZERO queuing
            b1 = mgr_ev.submit("task 3", name="T3", keep_open=True, reap_delay_s=0.0)
            b2 = mgr_ev.submit("task 4", name="T4", keep_open=True, reap_delay_s=0.0)
            self.assertFalse(b1["queued"])
            self.assertFalse(b2["queued"])
            self.assertEqual(mgr_ev.status()["queued_count"], 0)
            self.assertEqual(mgr_ev.status()["active_count"], 2)
        finally:
            mgr_ev.stop(stop_all=True)

    def test_visual_done_verification_non_blank_and_keep_open_queue_drain(self):
        import http.server
        import socketserver
        from PIL import Image
        import oma_use_tile_ui as tile_ui
        import oma_used_factory as factory

        # 0. load_vlm_config() enables verify_done by default for real runs
        with tempfile.TemporaryDirectory() as td:
            vcfg_def = runner.load_vlm_config(os.path.join(td, "missing.toml"), env={})
            self.assertTrue(vcfg_def.verify_done)

        # 1. Non-blank SHM frame detector rejects uniform dark/blue shells and accepts rendered apps
        w, h = 64, 64
        blank_dark = bytes([0x18, 0x13, 0x11, 0xFF] * (w * h))
        blank_blue = bytes([0x7A, 0x35, 0x1D, 0xFF] * (w * h))
        self.assertFalse(tile_ui._frame_is_non_blank(blank_dark, w, h, w * 4))
        self.assertFalse(tile_ui._frame_is_non_blank(blank_blue, w, h, w * 4))
        rich = bytearray(blank_dark)
        for y in range(h):
            for x in range(w):
                off = (y * w + x) * 4
                rich[off] = (x * 4) & 0xFF
                rich[off + 1] = (y * 4) & 0xFF
                rich[off + 2] = ((x + y) * 2) & 0xFF
        self.assertTrue(tile_ui._frame_is_non_blank(rich, w, h, w * 4))

        # 2. Visual Done verification gate rejects premature done with open modal, passes feedback, then accepts!
        seen_hints: list[str] = []
        turn = [0]

        class _VerifyHandler(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                n = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(n).decode("utf-8"))
                sys_msg = body["messages"][0]["content"]
                if "visual QA verifier" in sys_msg:
                    if turn[0] <= 1:
                        reply = json.dumps({"verified": False, "issue": "Tip of the Day dialog is still open"})
                    else:
                        reply = json.dumps({"verified": True})
                else:
                    turn[0] += 1
                    u_parts = body["messages"][1]["content"]
                    u_txt = next(p["text"] for p in u_parts if p["type"] == "text")
                    u_obj = json.loads(u_txt)
                    if u_obj.get("hint"):
                        seen_hints.append(u_obj["hint"])
                    if turn[0] == 1:
                        reply = json.dumps({"action": "done", "summary": "premature"})
                    elif turn[0] == 2:
                        reply = json.dumps({"action": "key", "combo": "Escape"})
                    else:
                        reply = json.dumps({"action": "done", "summary": "dismissed modal and verified"})
                payload = json.dumps({"choices": [{"message": {"content": reply}}]}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def log_message(self, *args):
                pass

        with socketserver.TCPServer(("127.0.0.1", 0), _VerifyHandler) as srv:
            port = srv.server_address[1]
            th = threading.Thread(target=srv.serve_forever, daemon=True)
            th.start()
            try:
                def fake_rpc(m, p=None):
                    p = p or {}
                    if m == "state":
                        return {"ok": True, "monitors": [{"focused": True, "width": 844, "height": 688}], "windows": [{"id": 1, "focused": True, "title": "Calc"}], "fence": {"display_id": "bg:v", "generation": 1, "ts_ms": 500}}
                    if m == "ax.tree":
                        return {"ok": True, "items": []}
                    if m == "capture":
                        Image.new("RGB", (64, 64), (20, 40, 80)).save(p["out_path"], format="JPEG")
                        return {"ok": True, "path": p["out_path"]}
                    return {"ok": True}

                vcfg = runner.VLMConfig(base_url=f"http://127.0.0.1:{port}/v1", model="mock-vlm", vision_mode="always", verify_done=True)
                res = runner.run_goal("enter budget in calc", mode="bg", session="v", max_steps=6, vlm_config=vcfg, rpc_fn=fake_rpc)
                self.assertTrue(res["ok"])
                self.assertEqual(res["verify_rejects"], 1)
                self.assertIn("dismissed modal", res["summary"])
                self.assertTrue(any("Tip of the Day" in h for h in seen_hints))
            finally:
                srv.shutdown()
                th.join(timeout=2.0)

        # 3. Continuous 10-task / 4-slot keep_open factory queue drains all queued tasks cleanly!
        mgr = factory.FactoryManager(
            max_slots=4,
            job_runner=lambda _s: (time.sleep(0.05), {"ok": True, "status": "done", "summary": "ok"})[1],
        )
        try:
            for i in range(10):
                r = mgr.submit(f"task {i + 1}", name=f"T{i + 1}", keep_open=True, reap_delay_s=0.0)
                self.assertTrue(r["ok"])
            deadline = time.monotonic() + 8.0
            while time.monotonic() < deadline:
                st = mgr.status()
                if st["total_completed"] >= 10 and st["queued_count"] == 0:
                    break
                time.sleep(0.1)
            st = mgr.status()
            self.assertEqual(st["total_completed"], 10)
            self.assertEqual(st["queued_count"], 0)
            self.assertEqual(st["active_count"], 4)
        finally:
            mgr.stop(stop_all=True)

    def test_2tier_macro_reflex_warm_recycle_shm_settle_and_smooth_scroll(self):
        import base64 as _b64
        import hashlib as _hl
        import http.server
        import re as _re
        import socket as _sock
        import socketserver
        from PIL import Image
        import oma_use_tile_ui as tile_ui
        import oma_used_factory as factory
        import oma_used_wayland as wl

        # 1. Pillar 3: smooth ease-out scroll schedule & SHM frame-settle helper
        ticks = wl.smooth_scroll_ticks(5)
        self.assertGreaterEqual(len(ticks), 6)
        self.assertLessEqual(len(ticks), 10)
        self.assertAlmostEqual(sum(px for px, _ in ticks), 75.0, places=4)
        self.assertEqual(sum(d for _, d in ticks), 5)
        # Ease-out: first tick moves more pixels than last tick
        self.assertGreater(ticks[0][0], ticks[-1][0])

        with tempfile.TemporaryDirectory() as td:
            shm_p = os.path.join(td, "ring.shm")
            w, h = 64, 48
            writer = wl.ShmFrameWriter(shm_p, w, h, w * 4, wl.DRM_FORMAT_XBGR8888)
            try:
                frame_a = bytes([0x10, 0x20, 0x30, 0xFF] * (w * h))
                frame_b = bytes([0xE0, 0xD0, 0xC0, 0xFF] * (w * h))
                writer.write_frame(frame_a)
                base_sig = wl.read_shm_signature(shm_p)
                # Static screen -> early no-change wakeup
                s_unch = wl.wait_shm_settle(shm_p, baseline_sig=base_sig, quiet_ms=60.0, max_wait_s=0.6, no_change_timeout_s=0.10, poll_ms=15.0)
                self.assertFalse(s_unch["changed"])
                self.assertTrue(s_unch["shm"])
                self.assertLess(s_unch["waited_ms"], 280.0)

                # Changing then settling screen -> wakes right after quiet_ms with changed=True
                def _painter():
                    time.sleep(0.03)
                    writer.write_frame(frame_b)

                th_p = threading.Thread(target=_painter, daemon=True)
                th_p.start()
                s_chg = wl.wait_shm_settle(shm_p, baseline_sig=base_sig, quiet_ms=70.0, max_wait_s=0.8, no_change_timeout_s=0.25, poll_ms=15.0)
                th_p.join(timeout=1.0)
                self.assertTrue(s_chg["changed"])
                self.assertTrue(s_chg["settled"])
                self.assertLess(s_chg["waited_ms"], 450.0)
            finally:
                writer.close(unlink=True)

        # 2. Pillar 1: 2-tier macro-plan -> batched :8195 Reflex grounder + zero-VLM exec + :8198 zero-change recovery!
        with tempfile.TemporaryDirectory() as td:
            sock_p = os.path.join(td, "oma-used.sock")
            shm_target = wl.resolve_shm_path("bg:mtest", sock_path=sock_p)
            os.makedirs(os.path.dirname(shm_target), exist_ok=True)
            w, h = 64, 48
            writer = wl.ShmFrameWriter(shm_target, w, h, w * 4, wl.DRM_FORMAT_XBGR8888)
            frame_v = [0]

            def _bump_frame():
                frame_v[0] = (frame_v[0] + 67) % 250
                v = frame_v[0]
                writer.write_frame(bytes([v, (v + 40) % 255, (v + 90) % 255, 0xFF] * (w * h)))

            writer.write_frame(bytes([10, 20, 30, 0xFF] * (w * h)))
            planner_calls: list[str] = []
            reflex_prompts: list[str] = []
            rpc_events: list[tuple[str, dict]] = []
            step_subtiers: list[str] = []
            stall_click_once = [False]

            class MacroPlannerHandler(http.server.BaseHTTPRequestHandler):
                def log_message(self, *args):
                    pass

                def do_POST(self):
                    n = int(self.headers.get("Content-Length") or 0)
                    body = json.loads(self.rfile.read(n).decode("utf-8"))
                    sys_msg = (body.get("messages") or [{}])[0].get("content", "")
                    if "symbolic macro-planner" in sys_msg:
                        planner_calls.append("macro")
                        out_obj = {
                            "steps": [
                                {"action": "click_target", "target": "search input"},
                                {"action": "type", "text": "Shibuya", "submit": True},
                                {"action": "scroll", "dy": 450},
                                {"action": "click_target", "target": "first article link"},
                                {"action": "done", "summary": "Opened Shibuya"},
                            ]
                        }
                    else:
                        planner_calls.append("recover")
                        out_obj = {"action": "done", "summary": "Recovered after missed click"}
                    out = json.dumps({"choices": [{"message": {"content": json.dumps(out_obj)}}]}).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(out)))
                    self.end_headers()
                    self.wfile.write(out)

            class ReflexBatchHandler(http.server.BaseHTTPRequestHandler):
                def log_message(self, *args):
                    pass

                def do_POST(self):
                    n = int(self.headers.get("Content-Length") or 0)
                    body = json.loads(self.rfile.read(n).decode("utf-8"))
                    u_content = (body.get("messages") or [{}, {}])[1].get("content", [])
                    txt = next((c.get("text", "") for c in u_content if isinstance(c, dict) and c.get("type") == "text"), "")
                    reflex_prompts.append(txt)
                    out = json.dumps({"choices": [{"message": {"content": '{"x": 400, "y": 300}'}}]}).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(out)))
                    self.end_headers()
                    self.wfile.write(out)

            s_pln = socketserver.ThreadingTCPServer(("127.0.0.1", 0), MacroPlannerHandler)
            s_ref = socketserver.ThreadingTCPServer(("127.0.0.1", 0), ReflexBatchHandler)
            threading.Thread(target=s_pln.serve_forever, daemon=True).start()
            threading.Thread(target=s_ref.serve_forever, daemon=True).start()

            def fake_rpc(m: str, p: dict | None = None) -> dict:
                p = dict(p or {})
                rpc_events.append((m, p))
                if m == "state":
                    return {
                        "ok": True, "compositor": "sway",
                        "monitors": [{"focused": True, "width": 1000, "height": 800}],
                        "windows": [{"id": 1, "focused": True, "title": "Wikipedia", "app_id": "chromium"}],
                        "fence": {"display_id": "bg:mtest", "generation": 1, "ts_ms": 100},
                    }
                if m == "ax.tree":
                    return {"ok": True, "items": []}
                if m == "capture":
                    Image.new("RGB", (64, 48), (30, 50, 70)).save(p["out_path"], format="JPEG")
                    return {"ok": True, "path": p["out_path"]}
                if m == "input.click":
                    if not stall_click_once[0]:
                        _bump_frame()
                    return {"ok": True}
                if m in ("input.type", "input.key", "input.scroll"):
                    _bump_frame()
                    return {"ok": True}
                return {"ok": True}

            try:
                cfg = runner.VLMConfig(
                    base_url=f"http://127.0.0.1:{s_pln.server_address[1]}/v1",
                    model="planner",
                    reflex_url=f"http://127.0.0.1:{s_ref.server_address[1]}/v1",
                    reflex_model="fast-gui",
                    vision_mode="always",
                    verify_done=False,
                    macro_reflex=True,
                )
                # 2a) Happy path: 1 macro call -> 2 batched Reflex clicks -> zero-VLM type & smooth scroll -> done!
                r_ok = runner.run_goal(
                    "Search Wikipedia for Shibuya and open first result",
                    mode="bg", session="mtest", sock_path=sock_p, vlm_config=cfg, rpc_fn=fake_rpc,
                    on_step=lambda info: step_subtiers.append(str(info.get("subtier") or "")),
                )
                self.assertTrue(r_ok["ok"])
                self.assertEqual(planner_calls, ["macro"])
                self.assertEqual(len(reflex_prompts), 2)
                self.assertEqual(r_ok["reflex_ground_calls"], 2)
                self.assertIn("planner_macro", step_subtiers)
                self.assertIn("reflex_ground", step_subtiers)
                self.assertIn("reflex_exec", step_subtiers)
                scroll_calls = [p for m, p in rpc_events if m == "input.scroll"]
                self.assertEqual(len(scroll_calls), 1)
                self.assertTrue(scroll_calls[0].get("smooth"))
                self.assertEqual(scroll_calls[0].get("notches"), 5)

                # 2b) Zero-change click on SHM -> seamless escalation to :8198 planner_recover!
                planner_calls.clear()
                reflex_prompts.clear()
                step_subtiers.clear()
                stall_click_once[0] = True
                r_rec = runner.run_goal(
                    "Search Wikipedia for Shibuya and open first result",
                    mode="bg", session="mtest", sock_path=sock_p, vlm_config=cfg, rpc_fn=fake_rpc,
                    on_step=lambda info: step_subtiers.append(str(info.get("subtier") or "")),
                )
                self.assertTrue(r_rec["ok"])
                self.assertEqual(planner_calls, ["macro", "recover"])
                self.assertIn("planner_recover", step_subtiers)
                self.assertIn("Recovered", r_rec["summary"])
            finally:
                writer.close(unlink=True)
                s_pln.shutdown()
                s_pln.server_close()
                s_ref.shutdown()
                s_ref.server_close()

        # 3. Pillar 2: Warm in-place slot reuse (16 tasks / 4 slots -> 12 recycles, 0 tile respawns, 0 reaps!)
        spawned_tiles: list[str] = []
        reaped_tiles: list[str] = []

        class _FakeTileProc:
            def __init__(self, sid: str):
                self.sid = sid
                self._dead = False

            def poll(self):
                return 0 if self._dead else None

            def terminate(self):
                self._dead = True
                reaped_tiles.append(self.sid)

            def wait(self, timeout=None):
                return 0

        mgr = factory.FactoryManager(
            max_slots=4,
            job_runner=lambda _s: (time.sleep(0.03), {"ok": True, "status": "done", "summary": "ok"})[1],
        )
        tile_mgr = tile_ui.NativeTileManager(
            max_slots=4,
            spawn_fn=lambda slot: (spawned_tiles.append(slot["slot_id"]), _FakeTileProc(slot["slot_id"]))[1],
            auto_arrange=False,
        )
        try:
            for i in range(16):
                r = mgr.submit(f"warm job {i + 1}", name=f"W{i + 1}", keep_open=True, reap_delay_s=0.0)
                self.assertTrue(r["ok"])
            deadline = time.monotonic() + 8.0
            while time.monotonic() < deadline:
                st = mgr.status()
                tile_mgr.sync_once(st["slots"])
                if st["total_completed"] >= 16 and st["queued_count"] == 0:
                    break
                time.sleep(0.025)
            st = mgr.status()
            tile_mgr.sync_once(st["slots"])
            self.assertEqual(st["total_completed"], 16)
            self.assertEqual(st["total_recycles"], 12)
            self.assertEqual(st["queued_count"], 0)
            self.assertEqual(st["active_count"], 4)
            # ZERO tile-window respawns & ZERO reaps across all 12 in-place recycles!
            self.assertEqual(len(spawned_tiles), 4)
            self.assertEqual(len(reaped_tiles), 0)
        finally:
            mgr.stop(stop_all=True)

        # 4. Pillar 2: loopback _cdp_navigate RFC-6455 Page.navigate check
        nav_urls: list[str] = []
        srv_sock = _sock.socket(_sock.AF_INET, _sock.SOCK_STREAM)
        srv_sock.setsockopt(_sock.SOL_SOCKET, _sock.SO_REUSEADDR, 1)
        srv_sock.bind(("127.0.0.1", 0))
        cdp_port = srv_sock.getsockname()[1]
        srv_sock.listen(4)

        def _mock_cdp():
            # Connection 1: GET /json
            c1, _ = srv_sock.accept()
            c1.recv(4096)
            body = json.dumps([{"type": "page", "webSocketDebuggerUrl": f"ws://127.0.0.1:{cdp_port}/devtools/page/1"}]).encode()
            c1.sendall(b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: " + str(len(body)).encode() + b"\r\n\r\n" + body)
            c1.close()
            # Connection 2: WebSocket upgrade + masked Page.navigate frame
            c2, _ = srv_sock.accept()
            req = c2.recv(4096).decode("ascii", errors="replace")
            m_k = _re.search(r"Sec-WebSocket-Key:\s*(\S+)", req, _re.I)
            acc = _b64.b64encode(_hl.sha1(((m_k.group(1) if m_k else "") + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode()).digest()).decode()
            c2.sendall(f"HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Accept: {acc}\r\n\r\n".encode())
            for frame_i in range(3):
                raw = c2.recv(4096)
                if not raw:
                    break
                pos = 0
                while pos + 2 <= len(raw):
                    ln = raw[pos + 1] & 0x7F
                    off = pos + 2
                    if ln == 126:
                        ln = int.from_bytes(raw[pos + 2:pos + 4], "big")
                        off = pos + 4
                    if off + 4 + ln > len(raw):
                        break
                    mask = raw[off:off + 4]
                    payload = bytes(b ^ mask[i & 3] for i, b in enumerate(raw[off + 4:off + 4 + ln]))
                    msg = json.loads(payload.decode("utf-8"))
                    if msg.get("method") == "Page.navigate":
                        nav_urls.append(str((msg.get("params") or {}).get("url") or ""))
                        ack = b'{"id":3,"result":{"frameId":"1"}}'
                        c2.sendall(bytes([0x81, len(ack)]) + ack)
                    pos = off + 4 + ln
                if nav_urls:
                    break
            c2.close()

        th_cdp = threading.Thread(target=_mock_cdp, daemon=True)
        th_cdp.start()
        try:
            ok_nav = factory._cdp_navigate(cdp_port, "https://example.org/warm", timeout=2.0)
            self.assertTrue(ok_nav)
            th_cdp.join(timeout=2.0)
            self.assertEqual(nav_urls, ["https://example.org/warm"])
        finally:
            srv_sock.close()

    def test_fast_vision_zero_serial_calls_and_shm_capture(self):
        import http.server
        import socketserver
        from PIL import Image
        import oma_used_wayland as wl

        with tempfile.TemporaryDirectory() as td:
            cfg_p = os.path.join(td, "config.toml")
            with open(cfg_p, "w", encoding="utf-8") as fh:
                fh.write(
                    '[vlm]\n'
                    'base_url = "http://127.0.0.1:8999/v1"\n'
                    'model = "serial-planner"\n'
                    'fast_vision_url = "http://127.0.0.1:8195/v1"\n'
                    'fast_vision_model = "fast-vl"\n'
                    'fast_vision_max_tokens = 48\n'
                )
            vcfg = runner.load_vlm_config(config_path=cfg_p, env={})
            self.assertTrue(vcfg.fast_vision_configured)
            self.assertEqual(vcfg.fast_vision_url, "http://127.0.0.1:8195/v1")
            self.assertEqual(vcfg.fast_vision_model, "fast-vl")
            self.assertEqual(vcfg.fast_vision_max_tokens, 48)

            # Verify direct local SHM JPEG capture + 0 calls to serial base_url
            sock_p = os.path.join(td, "oma-used.sock")
            shm_p = wl.resolve_shm_path("bg:fvtest", sock_path=sock_p)
            os.makedirs(os.path.dirname(shm_p), exist_ok=True)
            writer = wl.ShmFrameWriter(shm_p, 80, 60, 80 * 4, wl.DRM_FORMAT_XBGR8888)
            writer.write_frame(bytes([40, 80, 140, 255] * (80 * 60)))

            serial_hits: list[int] = []
            fv_calls: list[str] = []
            rpc_captures: list[str] = []
            clicked_xy: list[tuple[int, int]] = []
            subtiers: list[str] = []

            class SerialTrapHandler(http.server.BaseHTTPRequestHandler):
                def log_message(self, *args):
                    pass

                def do_POST(self):
                    n = int(self.headers.get("Content-Length") or 0)
                    self.rfile.read(n)
                    serial_hits.append(1)
                    self.send_response(500)
                    self.end_headers()

            fv_turn = [0]

            class FastVisionHandler(http.server.BaseHTTPRequestHandler):
                def log_message(self, *args):
                    pass

                def do_POST(self):
                    n = int(self.headers.get("Content-Length") or 0)
                    body = json.loads(self.rfile.read(n).decode("utf-8"))
                    sys_msg = (body.get("messages") or [{}])[0].get("content", "")
                    if "Visual QA verifier" in sys_msg:
                        fv_calls.append("verify")
                        if fv_calls.count("verify") == 1:
                            out_obj = {"verified": False, "issue": "Need one scroll"}
                        else:
                            out_obj = {"verified": True}
                    else:
                        fv_calls.append("action")
                        fv_turn[0] += 1
                        if fv_turn[0] == 1:
                            out_obj = {"action": "click", "x": 500, "y": 250}
                        elif fv_turn[0] == 2:
                            out_obj = {"action": "done", "summary": "First attempt"}
                        else:
                            out_obj = {"action": "done", "summary": "Verified final"}
                    out = json.dumps({"choices": [{"message": {"content": json.dumps(out_obj)}}]}).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(out)))
                    self.end_headers()
                    self.wfile.write(out)

            s_ser = socketserver.ThreadingTCPServer(("127.0.0.1", 0), SerialTrapHandler)
            s_fv = socketserver.ThreadingTCPServer(("127.0.0.1", 0), FastVisionHandler)
            threading.Thread(target=s_ser.serve_forever, daemon=True).start()
            threading.Thread(target=s_fv.serve_forever, daemon=True).start()

            def fake_rpc(m: str, p: dict | None = None) -> dict:
                p = dict(p or {})
                if m == "state":
                    return {
                        "ok": True, "compositor": "sway",
                        "monitors": [{"focused": True, "width": 1000, "height": 800}],
                        "windows": [{"id": 1, "focused": True, "title": "Wiki", "app_id": "chromium"}],
                        "fence": {"display_id": "bg:fvtest", "generation": 1, "ts_ms": 100},
                    }
                if m == "capture":
                    rpc_captures.append(p.get("out_path", ""))
                    Image.new("RGB", (64, 48), (10, 20, 30)).save(p["out_path"], format="JPEG")
                    return {"ok": True}
                if m == "input.click":
                    clicked_xy.append((int(p["x"]), int(p["y"])))
                    writer.write_frame(bytes([220, 220, 220, 255] * (80 * 30) + [30, 40, 60, 255] * (80 * 30)))
                    return {"ok": True}
                return {"ok": True}

            try:
                cfg_run = runner.VLMConfig(
                    base_url=f"http://127.0.0.1:{s_ser.server_address[1]}/v1",
                    model="serial-planner",
                    fast_vision_url=f"http://127.0.0.1:{s_fv.server_address[1]}/v1",
                    fast_vision_model="fast-vl",
                    vision_mode="always",
                    verify_done=True,
                )
                res = runner.run_goal(
                    "Search and read Mount Fuji",
                    mode="bg", session="fvtest", sock_path=sock_p, max_steps=6,
                    vlm_config=cfg_run, rpc_fn=fake_rpc, smooth_cursor=False,
                    on_step=lambda info: subtiers.append(str(info.get("subtier") or "")),
                )
                self.assertTrue(res["ok"])
                self.assertEqual(res["serial_vision_calls"], 0)
                self.assertEqual(serial_hits, [])
                self.assertEqual(rpc_captures, [])  # 100% captured locally via SHM!
                self.assertEqual(clicked_xy, [(500, 200)])  # 0-1000 -> 1000x800
                self.assertEqual(fv_calls, ["action", "action", "verify", "action", "verify"])
                self.assertIn("fast_vision", subtiers)
                self.assertIn("fast_verify", subtiers)
            finally:
                writer.close(unlink=True)
                s_ser.shutdown()
                s_ser.server_close()
                s_fv.shutdown()
                s_fv.server_close()

    def test_fast_vision_click_type_streaming_and_safety(self) -> None:
        """Verify compound click_type runs smooth click + char_delay_ms typing + Enter and obeys SafetyGuard."""
        import http.server
        import socketserver
        import oma_use_runner as runner
        from oma_used_wayland import ShmFrameWriter

        # 1. SafetyGuard must still gate destructive/privilege text inside click_type
        guard = runner.SafetyGuard(confirm_irreversible=False)
        verdict = guard.check(
            {"action": "click_type", "x": 100, "y": 100, "text": "sudo rm -rf /", "submit": True},
            window_title="Terminal",
        )
        self.assertFalse(verdict.allowed)
        self.assertEqual(verdict.category, "privilege")

        # 2. Live fast_vision click_type -> smooth click + streaming char_delay_ms + Return -> done
        rpc_calls: list[tuple[str, dict]] = []
        turn = {"n": 0}

        class CTHandler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *args):
                return

            def do_POST(self):
                length = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(length).decode("utf-8"))
                sys_txt = str((body.get("messages") or [{}])[0].get("content") or "")
                if "visual qa verifier" in sys_txt.lower():
                    reply = json.dumps({"verified": True})
                else:
                    turn["n"] += 1
                    if turn["n"] == 1:
                        reply = json.dumps({"action": "click_type", "x": 500, "y": 100, "text": "Kyoto", "submit": True})
                    else:
                        reply = json.dumps({"action": "done", "summary": "Searched Kyoto"})
                data = json.dumps({"choices": [{"message": {"content": reply}}]}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        with tempfile.TemporaryDirectory(prefix="oma-ct-") as td:
            sock_p = os.path.join(td, "oma-used.sock")
            shm_p = os.path.join(td, "shm", "bg_cttest.shm")
            os.makedirs(os.path.dirname(shm_p), exist_ok=True)
            writer = ShmFrameWriter(shm_p, 80, 60, 80 * 4, 1)
            writer.write_frame(bytes([30, 40, 50, 255] * (80 * 60)))
            srv = socketserver.ThreadingTCPServer(("127.0.0.1", 0), CTHandler)
            threading.Thread(target=srv.serve_forever, daemon=True).start()

            def fake_rpc(m: str, p: dict | None = None) -> dict:
                p = dict(p or {})
                rpc_calls.append((m, p))
                if m == "state":
                    return {
                        "ok": True, "compositor": "sway",
                        "monitors": [{"focused": True, "width": 844, "height": 688}],
                        "windows": [{"id": 1, "focused": True, "title": "Wikipedia", "app_id": "chromium"}],
                        "fence": {"display_id": "bg:cttest", "generation": 1, "ts_ms": 100},
                    }
                if m == "input.type":
                    writer.write_frame(bytes([230, 230, 240, 255] * (80 * 30) + [25, 35, 55, 255] * (80 * 30)))
                return {"ok": True}

            try:
                cfg = runner.VLMConfig(
                    fast_vision_url=f"http://127.0.0.1:{srv.server_address[1]}/v1",
                    fast_vision_model="fast-vl",
                    vision_mode="always",
                    verify_done=True,
                )
                res = runner.run_goal(
                    "Search Wikipedia for Kyoto",
                    mode="bg", session="cttest", sock_path=sock_p, max_steps=5,
                    vlm_config=cfg, rpc_fn=fake_rpc, smooth_cursor=True,
                )
                self.assertTrue(res["ok"])
                self.assertEqual(res["serial_vision_calls"], 0)
                clicks = [p for m, p in rpc_calls if m == "input.click"]
                types = [p for m, p in rpc_calls if m == "input.type"]
                keys = [p for m, p in rpc_calls if m == "input.key"]
                self.assertEqual(len(clicks), 1)
                self.assertEqual((clicks[0]["x"], clicks[0]["y"]), (422, 69))
                self.assertTrue(clicks[0]["smooth"])
                self.assertEqual(len(types), 1)
                self.assertEqual(types[0]["text"], "Kyoto")
                self.assertGreater(types[0]["char_delay_ms"], 0.0)
                self.assertEqual([k["combo"] for k in keys], ["Return"])
                # Deterministic blank-frame guard catches flat solid screens without false-rejecting real pages
                blank_p = os.path.join(td, "blank.jpg")
                content_p = os.path.join(td, "content.jpg")
                from PIL import Image, ImageDraw
                Image.new("RGB", (80, 60), (255, 255, 255)).save(blank_p, format="JPEG")
                im_c = Image.new("RGB", (80, 60), (20, 24, 34))
                ImageDraw.Draw(im_c).rectangle([10, 10, 70, 50], fill=(230, 230, 240))
                im_c.save(content_p, format="JPEG")
                self.assertTrue(runner._is_blank_frame(blank_p))
                self.assertFalse(runner._is_blank_frame(content_p))
            finally:
                writer.close(unlink=True)
                srv.shutdown()
                srv.server_close()


if __name__ == "__main__":
    unittest.main()
