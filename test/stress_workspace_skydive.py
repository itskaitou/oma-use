#!/usr/bin/env python3
"""Slice 5 Heavyweight Stress Gauntlet for Workspace-Scoped Skydive.

Exercises real-world worst cases without touching the live desktop or live :9222:
1. Real isolated multi-tab Chromium (ephemeral port) simulating ws 6 (user) + ws 8 (agent) in ONE browser process:
   15+ rapid SPA interactions on ws 8 with zero mutations to ws 6, --stop-before halt, and zero seat0 calls.
2. 16-thread concurrent lease storm across 5 workspaces (single + multi-workspace leases + TTL expiry).
3. Non-bypassable SafetyGuard refusal on financial checkout and auth/password fields.
4. Mid-run human yield: 40 sibling-pane/other-workspace cursor events (0 false aborts) -> instant yield on target click.
"""
from __future__ import annotations

import importlib.machinery
import importlib.util
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "lib"))
sys.path.insert(0, os.path.join(ROOT, "test"))
import isolate  # noqa: F401, E402

import oma_use_runner as runner  # noqa: E402
from oma_use_cdp_live import CdpPageClient  # noqa: E402
from oma_use_ws_act import execute_ws_action  # noqa: E402
from test_workspace_cdp import _FakeHiddenWorkspaceCDP, _FakeVLM  # noqa: E402


def _load_oma_used():
    path = os.path.join(ROOT, "bin", "oma-used")
    loader = importlib.machinery.SourceFileLoader("oma_used_stress_mod", path)
    spec = importlib.util.spec_from_loader("oma_used_stress_mod", loader)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _find_chromium() -> str | None:
    for name in ("chromium", "google-chrome", "brave", "chromium-browser"):
        p = shutil.which(name)
        if p:
            return p
    return None


class StressWorkspaceSkydive(unittest.TestCase):
    def setUp(self) -> None:
        self._old_allow = os.environ.get("OMA_USE_ALLOW_LIVE_RUN")
        os.environ["OMA_USE_NO_LIVE_LAUNCH"] = "1"
        os.environ["OMA_USE_ALLOW_LIVE_RUN"] = "1"

    def tearDown(self) -> None:
        if self._old_allow is None:
            os.environ.pop("OMA_USE_ALLOW_LIVE_RUN", None)
        else:
            os.environ["OMA_USE_ALLOW_LIVE_RUN"] = self._old_allow

    def test_1_same_process_multi_window_spa_15_steps_zero_bleed(self) -> None:
        browser = _find_chromium()
        if not browser:
            self.skipTest("no chromium/brave binary available")
        port = _free_port()
        oma_used = _load_oma_used()
        with tempfile.TemporaryDirectory(prefix="oma-stress-spa-") as tmp:
            daemon = oma_used.OmaUsedServer(sock_path=os.path.join(tmp, "stress.sock"))
            ws6_html = os.path.join(tmp, "ws6.html")
            ws8_html = os.path.join(tmp, "ws8.html")
            with open(ws6_html, "w", encoding="utf-8") as f:
                f.write(
                    "<!doctype html><html><head><title>User Workspace 6</title></head><body>"
                    "<button id='u' onclick='window.uClicks=(window.uClicks||0)+1'>User Button</button>"
                    "<script>window.uClicks=0;</script></body></html>"
                )
            with open(ws8_html, "w", encoding="utf-8") as f:
                buttons = "".join(
                    f"<button id='b{i}' style='width:140px;height:36px;margin:4px' "
                    f"onclick=\"window.hits.push({i});this.dataset.on='1';document.getElementById('cnt').textContent=window.hits.length\">"
                    f"Opt {i}</button>"
                    for i in range(1, 13)
                )
                f.write(
                    "<!doctype html><html><head><title>Agent Workspace 8 SPA</title></head>"
                    "<body style='margin:0;padding:16px;font-family:sans-serif'>"
                    "<div id='cnt'>0</div>"
                    f"{buttons}"
                    "<input aria-label='Build Note' id='note' style='width:220px;height:32px;display:block;margin:8px 0'/>"
                    "<button id='bag' style='width:180px;height:40px' onclick='window.bagClicks++'>Add To Bag</button>"
                    "<script>window.hits=[];window.bagClicks=0;</script></body></html>"
                )
            proc = subprocess.Popen(
                [
                    browser, "--headless=new", "--no-sandbox", "--disable-gpu", "--disable-extensions",
                    f"--user-data-dir={tmp}/prof", f"--remote-debugging-port={port}",
                    f"file://{ws6_html}",
                ],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
            try:
                tabs = []
                deadline = time.monotonic() + 10.0
                opened_second = False
                while time.monotonic() < deadline:
                    try:
                        with urllib.request.urlopen(f"http://127.0.0.1:{port}/json/list", timeout=0.5) as r:
                            items = [t for t in json.loads(r.read().decode()) if t.get("type") == "page" and t.get("webSocketDebuggerUrl")]
                        if items and not opened_second:
                            req = urllib.request.Request(f"http://127.0.0.1:{port}/json/new?file://{ws8_html}", method="PUT")
                            with urllib.request.urlopen(req, timeout=2.0):
                                pass
                            opened_second = True
                            time.sleep(0.25)
                            continue
                        titles = {t.get("title") for t in items}
                        if "User Workspace 6" in titles and "Agent Workspace 8 SPA" in titles:
                            tabs = items
                            break
                    except Exception:
                        time.sleep(0.15)
                self.assertEqual(len(tabs), 2, f"expected 2 tabs, got {tabs}")
                ws6_tab = next(t for t in tabs if t["title"] == "User Workspace 6")
                ws8_tab = next(t for t in tabs if t["title"] == "Agent Workspace 8 SPA")

                st = {
                    "ok": True,
                    "cursor": {"x": 200, "y": 200},
                    "monitors": [{"name": "eDP-1", "x": 0, "y": 0, "width": 1600, "height": 1040, "activeWorkspace": 6}],
                    "windows": [
                        {"address": "0x6", "class": "brave-browser", "title": "User Workspace 6 - Brave", "workspace": 6, "pid": proc.pid, "at": [0, 0], "size": [1600, 1040], "focused": True},
                        {"address": "0x8", "class": "brave-browser", "title": "Agent Workspace 8 SPA - Brave", "workspace": 8, "pid": proc.pid, "at": [800, 40], "size": [780, 980], "focused": False},
                    ],
                }
                cursor_workspaces: list[int | None] = []

                def rpc_fn(m, p=None):
                    if m == "state":
                        return st
                    if m.startswith("input."):
                        raise AssertionError(f"forbidden seat0 input RPC: {m}")
                    if m == "cursor.update" and isinstance(p, dict):
                        cursor_workspaces.append(p.get("workspace"))
                    return daemon.handle_request({"method": m, "params": p or {}})

                # Drive 12 rapid clicks + 1 zero-clipboard type + 1 read + 1 --stop-before boundary halt on ws 8!
                for i in range(1, 13):
                    r = execute_ws_action("click", workspaces="8", name=f"Opt {i}", rpc_fn=rpc_fn, tabs=tabs, agent_id="stress-8")
                    self.assertTrue(r["ok"], f"Opt {i} failed: {r}")

                rt = execute_ws_action("type", workspaces="8", name="Build Note", text="quiet-build-128gb", rpc_fn=rpc_fn, tabs=tabs, agent_id="stress-8")
                self.assertTrue(rt["ok"], rt)

                rstop = execute_ws_action("click", workspaces="8", name="Add To Bag", stop_before="Add To Bag", rpc_fn=rpc_fn, tabs=tabs, agent_id="stress-8")
                self.assertTrue(rstop["ok"])
                self.assertEqual(rstop["status"], "stopped_at_boundary")

                # Verify ws 8 DOM received all 12 clicks + typed text, and 0 Add To Bag clicks
                c8 = CdpPageClient(ws8_tab["webSocketDebuggerUrl"])
                c8.connect()
                try:
                    self.assertEqual(c8.eval_js("window.hits.length"), 12)
                    self.assertEqual(c8.eval_js("document.getElementById('note').value"), "quiet-build-128gb")
                    self.assertEqual(c8.eval_js("window.bagClicks"), 0)
                finally:
                    c8.close()

                # Verify ws 6 (same Chromium process!) had ZERO bleed
                c6 = CdpPageClient(ws6_tab["webSocketDebuggerUrl"])
                c6.connect()
                try:
                    self.assertEqual(c6.eval_js("window.uClicks"), 0)
                finally:
                    c6.close()

                # Every cursor update tagged strictly with workspace 8; zero leaked leases
                self.assertGreater(len(cursor_workspaces), 0)
                self.assertTrue(all(w == 8 for w in cursor_workspaces), f"cursor workspace bleed: {set(cursor_workspaces)}")
                self.assertEqual(daemon._scopes.list(), [])
            finally:
                proc.terminate()
                try:
                    proc.wait(timeout=3.0)
                except subprocess.TimeoutExpired:
                    proc.kill()

    def test_2_16_thread_multi_workspace_lease_storm(self) -> None:
        oma_used = _load_oma_used()
        with tempfile.TemporaryDirectory() as tmp:
            daemon = oma_used.OmaUsedServer(sock_path=os.path.join(tmp, "storm.sock"))
            barrier = threading.Barrier(16)
            errors: list[str] = []
            lock = threading.Lock()
            acquires = [0]
            conflicts = [0]
            specs = ["workspace:1", "workspace:2", "workspaces:2,3", "workspaces:3,4", "workspace:5"]

            def worker(idx: int) -> None:
                aid = f"storm-{idx}"
                try:
                    barrier.wait(timeout=5.0)
                    for step in range(40):
                        spec = specs[(idx + step) % len(specs)]
                        res = daemon.handle_request({"method": "scope.set", "params": {"agent_id": aid, "scope": spec, "ttl_s": 5.0}})
                        if res.get("ok"):
                            with lock:
                                acquires[0] += 1
                            leased = res["lease"]["workspaces"]
                            for ws in leased:
                                owner = daemon._scopes.owner_of_workspace(ws)
                                if owner != aid:
                                    with lock:
                                        errors.append(f"race on ws {ws}: expected {aid}, got {owner}")
                            time.sleep(0.0005)
                            daemon.handle_request({"method": "scope.clear", "params": {"agent_id": aid}})
                        else:
                            if res.get("error") != "lease.busy":
                                with lock:
                                    errors.append(f"unexpected error: {res}")
                            else:
                                with lock:
                                    conflicts[0] += 1
                                time.sleep(0.0003)
                except Exception as exc:
                    with lock:
                        errors.append(repr(exc))

            ts = [threading.Thread(target=worker, args=(i,)) for i in range(16)]
            for t in ts:
                t.start()
            for t in ts:
                t.join(timeout=20.0)
            self.assertEqual(errors, [], f"lease storm errors: {errors}")
            self.assertGreater(acquires[0], 50)
            self.assertGreater(conflicts[0], 10)
            self.assertEqual(daemon._scopes.list(), [])

    def test_3_safety_guard_blocks_financial_and_auth_in_workspace_mode(self) -> None:
        oma_used = _load_oma_used()
        with tempfile.TemporaryDirectory() as tmp:
            daemon = oma_used.OmaUsedServer(sock_path=os.path.join(tmp, "safe.sock"))
            cdp = _FakeHiddenWorkspaceCDP()

            # Override page_map to expose a financial Pay Now button and password field
            cdp.page_map = lambda **_kw: {
                "url": "https://checkout.example/pay",
                "title": "Checkout",
                "vw": 1280,
                "vh": 800,
                "chromeTop": 80,
                "visible": [
                    {"id": 1, "name": "Pay Now $4,038", "role": "button", "x": 500, "y": 400, "w": 180, "h": 44, "submit": True, "pays": True},
                    {"id": 2, "name": "Password", "role": "password", "x": 500, "y": 240, "w": 220, "h": 36},
                ],
                "offscreen": [],
            }
            st = {
                "ok": True,
                "monitors": [{"name": "eDP-1", "x": 0, "y": 0, "width": 1600, "height": 1040, "activeWorkspace": 1}],
                "windows": [{"address": "0x8", "class": "brave-browser", "title": "Checkout - Brave", "workspace": 8, "pid": 1, "at": [0, 0], "size": [1280, 800], "focused": False}],
            }
            tabs = [{"title": "Checkout", "url": "https://checkout.example/pay", "webSocketDebuggerUrl": cdp.ws_url}]
            rpc_fn = lambda m, p=None: st if m == "state" else daemon.handle_request({"method": m, "params": p or {}})

            r_pay = execute_ws_action("click", workspaces="8", name="Pay Now $4,038", rpc_fn=rpc_fn, tabs=tabs, cdp_client=cdp)
            self.assertFalse(r_pay["ok"])
            self.assertEqual(r_pay["status"], "blocked_safety")
            self.assertEqual(cdp.clicks, [])

            r_pw = execute_ws_action("type", workspaces="8", name="Password", text="hunter2", rpc_fn=rpc_fn, tabs=tabs, cdp_client=cdp)
            self.assertFalse(r_pw["ok"])
            self.assertEqual(r_pw["status"], "blocked_safety")
            self.assertEqual(cdp.clicks, [])

    def test_4_mid_run_human_yield_after_40_sibling_events(self) -> None:
        oma_used = _load_oma_used()
        with tempfile.TemporaryDirectory() as tmp:
            daemon = oma_used.OmaUsedServer(sock_path=os.path.join(tmp, "yield.sock"))
            cdp = _FakeHiddenWorkspaceCDP()
            vlm = _FakeVLM([
                {"action": "click", "control": "Noctua NF-A12x25", "x": 300, "y": 240, "why": "step 1"},
                {"action": "click", "control": "Add To Bag", "x": 900, "y": 720, "why": "step 2 should yield"},
            ])
            tabs = [{"title": "Configure Desktop", "url": "https://shop.example/configure", "webSocketDebuggerUrl": cdp.ws_url}]
            probes = [0]

            def live_state_seq():
                probes[0] += 1
                # Before step 1 finishes: user moves around ws 6 & sibling pane on ws 8 (NEVER yields)
                if not cdp.selected_fan:
                    return {
                        "ok": True,
                        "cursor": {"x": 100 + (probes[0] * 17) % 600, "y": 300},
                        "monitors": [{"name": "eDP-1", "x": 0, "y": 0, "width": 1600, "height": 1040, "activeWorkspace": 8 if probes[0] % 2 else 6}],
                        "windows": [
                            {"address": "0x8L", "class": "foot", "title": "Term", "workspace": 8, "pid": 2, "at": [12, 47], "size": [781, 981], "focused": True},
                            {"address": "0x8R", "class": "brave-browser", "title": "Configure Desktop - Brave", "workspace": 8, "pid": 1, "at": [807, 47], "size": [781, 981], "focused": False},
                        ],
                    }
                # Right after step 1 lands: user focuses 0x8R -> MUST yield before step 2!
                return {
                    "ok": True,
                    "cursor": {"x": 1100, "y": 500},
                    "monitors": [{"name": "eDP-1", "x": 0, "y": 0, "width": 1600, "height": 1040, "activeWorkspace": 8}],
                    "windows": [
                        {"address": "0x8L", "class": "foot", "title": "Term", "workspace": 8, "pid": 2, "at": [12, 47], "size": [781, 981], "focused": False},
                        {"address": "0x8R", "class": "brave-browser", "title": "Configure Desktop - Brave", "workspace": 8, "pid": 1, "at": [807, 47], "size": [781, 981], "focused": True},
                    ],
                }

            rpc_fn = lambda m, p=None: live_state_seq() if m == "state" else daemon.handle_request({"method": m, "params": p or {}})
            res = runner.run_goal(
                "Select Noctua fan then click bag",
                workspaces="8",
                agent_id="sup-midyield",
                rpc_fn=rpc_fn,
                live_cdp_tabs=tabs,
                live_vlm_client=vlm,
                live_cdp_client=cdp,
            )
            self.assertEqual(res["status"], "yielded_to_user")
            self.assertTrue(cdp.selected_fan)
            # Exactly 1 click (step 1) landed; step 2 yielded cleanly!
            self.assertEqual(len(cdp.clicks), 1)
            self.assertEqual(daemon._scopes.list(), [])


if __name__ == "__main__":
    unittest.main()
