#!/usr/bin/env python3
"""Slice 3 tests: CLI wiring, run_goal --workspaces routing, lease_busy handling, Supervisor Receipt, and ws-act zero-seat verbs."""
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
import time
import unittest
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "lib"))
sys.path.insert(0, os.path.join(ROOT, "test"))
import isolate  # noqa: F401, E402

import oma_use_runner as runner  # noqa: E402
from oma_use_ws_act import execute_ws_action  # noqa: E402
from test_workspace_cdp import _FakeHiddenWorkspaceCDP, _FakeVLM  # noqa: E402


def _load_oma_used():
    path = os.path.join(ROOT, "bin", "oma-used")
    loader = importlib.machinery.SourceFileLoader("oma_used_s3_mod", path)
    spec = importlib.util.spec_from_loader("oma_used_s3_mod", loader)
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


MOCK_LIVE_STATE = {
    "ok": True,
    "monitors": [
        {"name": "eDP-1", "x": 0, "y": 0, "width": 1600, "height": 1040, "activeWorkspace": 6, "focused": True},
    ],
    "windows": [
        {"address": "0x6", "class": "brave-browser", "title": "Pinterest - Brave", "workspace": 6, "pid": 100, "at": [0, 0], "size": [1600, 1040], "focused": True},
        {"address": "0x8", "class": "brave-browser", "title": "Configure Desktop - Brave", "workspace": 8, "pid": 100, "at": [800, 40], "size": [780, 980], "focused": False},
    ],
}


class TestWorkspaceRunnerAndCli(unittest.TestCase):
    def setUp(self) -> None:
        self._old_allow = os.environ.get("OMA_USE_ALLOW_LIVE_RUN")
        os.environ["OMA_USE_NO_LIVE_LAUNCH"] = "1"
        os.environ["OMA_USE_ALLOW_LIVE_RUN"] = "1"

    def tearDown(self) -> None:
        if self._old_allow is None:
            os.environ.pop("OMA_USE_ALLOW_LIVE_RUN", None)
        else:
            os.environ["OMA_USE_ALLOW_LIVE_RUN"] = self._old_allow

    def test_run_goal_workspaces_returns_supervisor_receipt_and_never_touches_seat0(self) -> None:
        oma_used = _load_oma_used()
        with tempfile.TemporaryDirectory() as tmp:
            daemon = oma_used.OmaUsedServer(sock_path=os.path.join(tmp, "s3.sock"))
            rpc_log: list[str] = []

            def rpc_fn(method: str, params=None):
                rpc_log.append(method)
                if method == "state":
                    return MOCK_LIVE_STATE
                if method.startswith("input."):
                    raise AssertionError(f"forbidden physical seat0 input RPC called: {method}")
                return daemon.handle_request({"method": method, "params": params or {}})

            cdp = _FakeHiddenWorkspaceCDP()
            vlm = _FakeVLM([
                {"action": "click", "control": "Noctua NF-A12x25", "x": 300, "y": 240, "why": "select quiet fan"},
                {"action": "click", "control": "Add To Bag", "x": 900, "y": 720, "why": "add to bag"},
            ])
            tabs = [
                {"title": "Pinterest", "url": "https://pinterest.com/", "webSocketDebuggerUrl": "ws://127.0.0.1:19999/devtools/page/WS6"},
                {"title": "Configure Desktop", "url": "https://shop.example/configure", "webSocketDebuggerUrl": cdp.ws_url},
            ]
            res = runner.run_goal(
                "Select Noctua fan then stop before Add To Bag",
                mode="live",
                workspaces="8",
                stop_before="Add To Bag",
                agent_id="sup-1",
                rpc_fn=rpc_fn,
                live_cdp_tabs=tabs,
                live_vlm_client=vlm,
                live_cdp_client=cdp,
            )
            self.assertTrue(res["ok"], res)
            self.assertEqual(res["receipt_version"], 1)
            self.assertEqual(res["status"], "stopped_at_boundary")
            self.assertEqual(res["workspaces"], [8])
            self.assertEqual(res["agent_id"], "sup-1")
            self.assertEqual(res["windows_touched"], ["0x8"])
            self.assertEqual(res["stopped_before"], "Add To Bag")
            self.assertEqual(res["step_count"], 1)
            # Lease was acquired and cleanly released after run
            self.assertIn("scope.set", rpc_log)
            self.assertIn("scope.clear", rpc_log)
            self.assertEqual(daemon._scopes.list(), [])

    def test_run_goal_workspaces_rejects_lease_conflict_and_empty_workspace(self) -> None:
        oma_used = _load_oma_used()
        with tempfile.TemporaryDirectory() as tmp:
            daemon = oma_used.OmaUsedServer(sock_path=os.path.join(tmp, "s3b.sock"))
            daemon.handle_request({"method": "scope.set", "params": {"agent_id": "holder-1", "scope": "workspace:8", "state": MOCK_LIVE_STATE}})

            def rpc_fn(method: str, params=None):
                if method == "state":
                    return MOCK_LIVE_STATE
                return daemon.handle_request({"method": method, "params": params or {}})

            busy = runner.run_goal("configure", workspaces="8", agent_id="sup-2", rpc_fn=rpc_fn)
            self.assertFalse(busy["ok"])
            self.assertEqual(busy["status"], "lease_busy")
            self.assertEqual(busy["holder"], "holder-1")

            # Workspace 9 has no browser window -> must refuse with no_zero_seat_target (never hijack seat0!)
            empty = runner.run_goal("configure", workspaces="9", agent_id="sup-2", rpc_fn=rpc_fn, live_cdp_tabs=[])
            self.assertFalse(empty["ok"])
            self.assertEqual(empty["status"], "no_zero_seat_target")
            self.assertEqual(empty["workspaces"], [9])

    def test_ws_act_real_headless_browser_zero_clipboard_type_and_stop_before(self) -> None:
        browser = _find_chromium()
        if not browser:
            self.skipTest("no chromium/brave binary available")
        port = _free_port()
        oma_used = _load_oma_used()
        with tempfile.TemporaryDirectory(prefix="oma-ws-act-") as tmp:
            daemon = oma_used.OmaUsedServer(sock_path=os.path.join(tmp, "wsact.sock"))
            html_path = os.path.join(tmp, "form.html")
            with open(html_path, "w", encoding="utf-8") as fh:
                fh.write(
                    "<!doctype html><html><body style='margin:0;padding:24px;font-family:sans-serif'>"
                    "<input aria-label='Search Notes' id='q' style='width:240px;height:36px' />"
                    "<button id='bag' style='width:180px;height:40px'>Add To Bag</button>"
                    "</body></html>"
                )
            proc = subprocess.Popen(
                [
                    browser, "--headless=new", "--no-sandbox", "--disable-gpu", "--disable-extensions",
                    f"--user-data-dir={tmp}/prof", f"--remote-debugging-port={port}", f"file://{html_path}",
                ],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
            try:
                tab_item = None
                deadline = time.monotonic() + 8.0
                while time.monotonic() < deadline:
                    try:
                        with urllib.request.urlopen(f"http://127.0.0.1:{port}/json/list", timeout=0.5) as r:
                            items = json.loads(r.read().decode())
                        tab_item = next((t for t in items if t.get("type") == "page" and t.get("webSocketDebuggerUrl")), None)
                        if tab_item:
                            break
                    except Exception:
                        time.sleep(0.15)
                self.assertIsNotNone(tab_item)
                st = {
                    "ok": True,
                    "monitors": [{"name": "eDP-1", "x": 0, "y": 0, "width": 1600, "height": 1040, "activeWorkspace": 1}],
                    "windows": [
                        {"address": "0x8", "class": "brave-browser", "title": f"{tab_item['title']} - Brave", "workspace": 8, "pid": 1, "at": [0, 0], "size": [1280, 800], "focused": False},
                    ],
                }
                rpc_fn = lambda m, p=None: st if m == "state" else daemon.handle_request({"method": m, "params": p or {}})

                r_read = execute_ws_action("read", workspaces="8", rpc_fn=rpc_fn, tabs=[tab_item], agent_id="act-1")
                self.assertTrue(r_read["ok"], r_read)
                self.assertEqual(r_read["workspace"], 8)

                r_type = execute_ws_action("type", workspaces="8", name="Search Notes", text="noctua fan", rpc_fn=rpc_fn, tabs=[tab_item], agent_id="act-1")
                self.assertTrue(r_type["ok"], r_type)

                # Verify value landed in real DOM via CDP without clipboard
                from oma_use_cdp_live import CdpPageClient
                c = CdpPageClient(tab_item["webSocketDebuggerUrl"])
                c.connect()
                try:
                    self.assertEqual(c.eval_js("document.getElementById('q').value"), "noctua fan")
                finally:
                    c.close()

                r_stop = execute_ws_action("click", workspaces="8", name="Add To Bag", stop_before="Add To Bag", rpc_fn=rpc_fn, tabs=[tab_item], agent_id="act-1")
                self.assertTrue(r_stop["ok"])
                self.assertEqual(r_stop["status"], "stopped_at_boundary")
                self.assertEqual(daemon._scopes.list(), [])
            finally:
                proc.terminate()
                try:
                    proc.wait(timeout=3.0)
                except subprocess.TimeoutExpired:
                    proc.kill()

    def test_open_tab_in_same_window_verifies_window_id_and_aborts_on_mismatch(self) -> None:
        import oma_use_ws_act as ws_act

        class _FakeClient:
            def __init__(self, win_map: dict[str, int]):
                self.win_map = win_map
                self.calls: list[tuple[str, dict]] = []

            def call(self, method: str, params=None, timeout=1.0):
                self.calls.append((method, dict(params or {})))
                if method == "Browser.getWindowForTarget":
                    return {"windowId": self.win_map.get(params["targetId"])}
                return {"result": {"type": "boolean", "value": True}}

            def close(self):
                pass

        # 1. Happy path: new tab opens in exact same browser window as anchor tab
        bc_ok = _FakeClient({"ANCHOR": 1001, "NEW1": 1001})
        ac_ok = _FakeClient({})
        nav_ok = _FakeClient({})
        polls = [0]

        def list_ok():
            polls[0] += 1
            if polls[0] == 1:
                return [{"id": "ANCHOR", "webSocketDebuggerUrl": "ws://127.0.0.1:9222/devtools/page/ANCHOR"}]
            return [
                {"id": "ANCHOR", "webSocketDebuggerUrl": "ws://127.0.0.1:9222/devtools/page/ANCHOR"},
                {"id": "NEW1", "webSocketDebuggerUrl": "ws://127.0.0.1:9222/devtools/page/NEW1"},
            ]

        res = ws_act._open_tab_in_same_window(
            {"id": "ANCHOR", "ws_url": "ws://127.0.0.1:9222/devtools/page/ANCHOR"},
            "file:///tmp/example.html",
            cdp_client=ac_ok,
            browser_client=bc_ok,
            list_tabs_fn=list_ok,
            connect_tab_fn=lambda _u: nav_ok,
        )
        self.assertTrue(res["ok"], res)
        self.assertTrue(res["same_window"])
        self.assertEqual(res["window_id"], 1001)
        self.assertTrue(any(m == "Runtime.evaluate" and p.get("userGesture") is True for m, p in ac_ok.calls))
        self.assertFalse(any(m == "Target.createTarget" for m, _ in bc_ok.calls))
        self.assertTrue(any(m == "Page.navigate" and p.get("url") == "file:///tmp/example.html" for m, p in nav_ok.calls))

        # 2. Containment guard: if new tab lands in another browser window (2002 != 1001), close immediately!
        bc_bad = _FakeClient({"ANCHOR": 1001, "STRAY": 2002})
        ac_bad = _FakeClient({})
        polls2 = [0]

        def list_bad():
            polls2[0] += 1
            if polls2[0] == 1:
                return [{"id": "ANCHOR", "webSocketDebuggerUrl": "ws://127.0.0.1:9222/devtools/page/ANCHOR"}]
            return [
                {"id": "ANCHOR", "webSocketDebuggerUrl": "ws://127.0.0.1:9222/devtools/page/ANCHOR"},
                {"id": "STRAY", "webSocketDebuggerUrl": "ws://127.0.0.1:9222/devtools/page/STRAY"},
            ]

        res_bad = ws_act._open_tab_in_same_window(
            {"id": "ANCHOR", "ws_url": "ws://127.0.0.1:9222/devtools/page/ANCHOR"},
            "https://example.com/",
            cdp_client=ac_bad,
            browser_client=bc_bad,
            list_tabs_fn=list_bad,
            connect_tab_fn=lambda _u: _FakeClient({}),
        )
        self.assertFalse(res_bad["ok"])
        self.assertEqual(res_bad["status"], "wrong_window_aborted")
        self.assertTrue(any(m == "Target.closeTarget" and p.get("targetId") == "STRAY" for m, p in bc_bad.calls))


if __name__ == "__main__":
    unittest.main()
