#!/usr/bin/env python3
"""Slice 2 tests: unfocused-workspace CDP targeting, background focus emulation, --stop-before, and real headless browser test."""
from __future__ import annotations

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

from oma_use_cdp_live import (  # noqa: E402
    CdpPageClient,
    _matches_stop_before,
    find_live_cdp_tab,
    run_live_cdp_goal,
)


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


class _FakeVLM:
    """Deterministic scripted VLM supporting both text_fast_lane and vision fallback."""

    text_only = True

    def __init__(self, replies: list[dict]) -> None:
        self._replies = list(replies)
        self.calls: list[dict] = []

    def next_action(self, *args, **kwargs):
        self.calls.append({"args": len(args), "kwargs": sorted(kwargs.keys())})
        if not self._replies:
            return {"action": "done", "summary": "finished"}
        return self._replies.pop(0)

    def next_text_action(self, *args, **kwargs):
        self.calls.append({"text_fast": True})
        if not self._replies:
            return {"action": "done", "summary": "finished"}
        return self._replies.pop(0)

    def close(self) -> None:
        pass


class _FakeHiddenWorkspaceCDP:
    """Simulates a Chromium tab on an unfocused workspace (visibilityState='hidden') without touching live :9222."""

    def __init__(self) -> None:
        self.ws_url = "ws://127.0.0.1:19999/devtools/page/WS8"
        self.focus_emulation_calls: list[bool] = []
        self.clicks: list[tuple[float, float]] = []
        self.selected_fan = False
        self.gate = None

    def connect(self) -> None:
        pass

    def close(self) -> None:
        pass

    def set_focus_emulation(self, enabled: bool) -> bool:
        self.focus_emulation_calls.append(bool(enabled))
        return True

    def is_hidden(self) -> bool:
        # Unfocused workspace reports hidden! Slice 2 must NOT abort with BEHIND.
        return True

    def load_state(self):
        return ("https://shop.example/configure", False, 120)

    def quick_sig(self):
        return ("https://shop.example/configure", 0, 140 if self.selected_fan else 120, 1 if self.selected_fan else 0)

    def page_text(self):
        return ["Configure Desktop", "Noctua Selected" if self.selected_fan else "Choose CPU Fan", "Est. Price $4,038", "Add To Bag"]

    def page_map(self, **_kw):
        return {
            "url": "https://shop.example/configure",
            "title": "Configure Desktop",
            "vw": 1280,
            "vh": 800,
            "dpr": 1.0,
            "chromeTop": 80,
            "chromeLeft": 0,
            "pwRects": [],
            "visible": [
                {"id": 1, "name": "Noctua NF-A12x25", "role": "radio", "x": 300, "y": 240, "w": 220, "h": 40},
                {"id": 2, "name": "Add To Bag", "role": "button", "x": 900, "y": 720, "w": 180, "h": 44},
            ],
            "offscreen": [],
            "sections": [],
            "scrollables": [],
            "text": "Configure Desktop\nEst. Price $4,038",
        }

    def screenshot_jpeg(self, **_kw):
        from PIL import Image
        import io
        buf = io.BytesIO()
        Image.new("RGB", (640, 400), (240, 240, 240)).save(buf, format="JPEG")
        return buf.getvalue(), 640, 400

    def secret_rects(self):
        return []

    def action_target(self, x, y):
        if x is not None and abs(x - 900) < 100:
            return {"name": "Add To Bag", "role": "button", "submit": True, "pays": False}
        return {"name": "Noctua NF-A12x25", "role": "radio"}

    def enter_target(self, x, y):
        return None

    def answers_human_check(self, x, y):
        return False

    def human_check(self):
        return False

    def page_stamp(self):
        return f"stamp:{self.selected_fan}"

    def link_at(self, x, y):
        return False

    def opened_tabs(self):
        return set()

    def dispatch_click(self, x, y):
        self.clicks.append((x, y))
        if abs(x - 300) < 80:
            self.selected_fan = True

    def eval_js(self, expr, timeout=1.0):
        return None


class TestWorkspaceCdp(unittest.TestCase):
    def test_find_live_cdp_tab_strictly_scoped_to_leased_workspaces(self) -> None:
        live_state = {
            "monitors": [{"name": "eDP-1", "x": 0, "y": 0, "width": 1600, "height": 1040, "activeWorkspace": 6}],
            "windows": [
                {"address": "0x1", "class": "brave-browser", "title": "Home / X - Brave", "workspace": 1, "pid": 100, "at": [0, 0], "size": [1600, 1040], "focused": False},
                {"address": "0x6", "class": "brave-browser", "title": "Pinterest - Brave", "workspace": 6, "pid": 100, "at": [0, 0], "size": [1600, 1040], "focused": True},
                {"address": "0x8", "class": "brave-browser", "title": "Configure Desktop - Brave", "workspace": 8, "pid": 100, "at": [800, 40], "size": [780, 980], "focused": False},
            ],
        }
        tabs = [
            {"title": "Home / X", "url": "https://x.com/home", "webSocketDebuggerUrl": "ws://127.0.0.1:9222/devtools/page/T1"},
            {"title": "Pinterest", "url": "https://pinterest.com/", "webSocketDebuggerUrl": "ws://127.0.0.1:9222/devtools/page/T6"},
            {"title": "Configure Desktop", "url": "https://shop.example/configure", "webSocketDebuggerUrl": "ws://127.0.0.1:9222/devtools/page/T8"},
            {"title": "Background Tab", "url": "https://other.example/", "webSocketDebuggerUrl": "ws://127.0.0.1:9222/devtools/page/T8B"},
        ]
        # On Wayland/Hyprland, ws 8 is hidden while ws 6 is active, so visibilityState returns hidden for T8!
        vis = lambda ts: {t["webSocketDebuggerUrl"]: ("visible" if t["webSocketDebuggerUrl"].endswith("T6") else "hidden") for t in ts}

        hit = find_live_cdp_tab("configure desktop", live_state=live_state, tabs=tabs, visibility_fn=vis, workspaces={8}, allow_active_fallback=True)
        self.assertIsNotNone(hit)
        self.assertEqual(hit["ws_url"], "ws://127.0.0.1:9222/devtools/page/T8")
        self.assertEqual(hit["workspace"], 8)

        # Leasing workspace 9 (no browser window there) MUST return None — never leak into ws 6!
        miss = find_live_cdp_tab("configure desktop", live_state=live_state, tabs=tabs, visibility_fn=vis, workspaces={9}, allow_active_fallback=True)
        self.assertIsNone(miss)

    def test_unfocused_workspace_run_focus_emulation_stop_before_and_cursor_ws_tag(self) -> None:
        cdp = _FakeHiddenWorkspaceCDP()
        vlm = _FakeVLM([
            {"action": "click", "control": "Noctua NF-A12x25", "x": 300, "y": 240, "why": "select quiet fan"},
            {"action": "click", "control": "Add To Bag", "x": 900, "y": 720, "why": "add to bag"},
        ])
        rpc_calls: list[tuple[str, dict]] = []

        def fake_rpc(method: str, params: dict) -> dict:
            rpc_calls.append((method, dict(params)))
            return {"ok": True}

        tab_match = {
            "ws_url": cdp.ws_url,
            "url": "https://shop.example/configure",
            "title": "Configure Desktop",
            "window": {"address": "0x8", "workspace": 8},
            "window_rect": (800, 40, 780, 980),
            "workspace": 8,
            "tabs": [],
        }
        res = run_live_cdp_goal(
            "Select Noctua fan then stop before Add To Bag",
            tab_match,
            rpc_fn=fake_rpc,
            vlm_client=vlm,
            cdp_client=cdp,
            workspaces={8},
            stop_before="Add To Bag",
            agent_id="sup-ws8",
            live_reasoning_effort="none",
        )
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["status"], "stopped_at_boundary")
        self.assertEqual(res["lane"], "workspace_cdp")
        self.assertEqual(res["workspace"], 8)
        self.assertEqual(res["stopped_before"], "Add To Bag")
        self.assertEqual(res["target_label"], "Add To Bag")
        # Only the Noctua click went through — Add To Bag was NEVER clicked!
        self.assertEqual(len(cdp.clicks), 1)
        self.assertTrue(cdp.selected_fan)
        # Focus emulation turned ON at start and cleanly OFF in finally
        self.assertEqual(cdp.focus_emulation_calls, [True, False])
        # Every cursor.update carried workspace=8 and agent_id='sup-ws8'
        cur_updates = [p for m, p in rpc_calls if m == "cursor.update"]
        self.assertGreater(len(cur_updates), 0)
        for p in cur_updates:
            self.assertEqual(p.get("workspace"), 8)
            self.assertEqual(p.get("agent_id"), "sup-ws8")
        self.assertTrue(any(m == "cursor.hide" and p.get("agent_id") == "sup-ws8" for m, p in rpc_calls))

    def test_window_yield_stops_immediately(self) -> None:
        cdp = _FakeHiddenWorkspaceCDP()
        vlm = _FakeVLM([{"action": "click", "control": "Noctua NF-A12x25", "x": 234, "y": 300, "why": "click"}])
        tab_match = {"ws_url": cdp.ws_url, "url": "https://shop.example/configure", "title": "Configure Desktop", "workspace": 8, "tabs": []}
        res = run_live_cdp_goal(
            "Select Noctua",
            tab_match,
            vlm_client=vlm,
            cdp_client=cdp,
            workspaces={8},
            window_yield_fn=lambda: True,
        )
        self.assertFalse(res["ok"])
        self.assertEqual(res["status"], "yielded_to_user")
        self.assertEqual(cdp.clicks, [])

    def test_matches_stop_before(self) -> None:
        self.assertEqual(_matches_stop_before("Add To Bag", ["Noctua", "Add To Bag"]), "Add To Bag")
        self.assertEqual(_matches_stop_before("checkout|purchase", ["Proceed to Checkout"]), "Proceed to Checkout")
        self.assertIsNone(_matches_stop_before("Add To Bag", ["Noctua NF-A12x25"]))

    def test_real_isolated_headless_browser_cdp_focus_emulation_and_click(self) -> None:
        """Real headless Chromium on an ephemeral port (never touches live :9222): verify Emulation + real DOM click."""
        browser = _find_chromium()
        if not browser:
            self.skipTest("no chromium/brave binary available")
        port = _free_port()
        with tempfile.TemporaryDirectory(prefix="oma-ws-cdp-test-") as profile:
            html_path = os.path.join(profile, "config.html")
            with open(html_path, "w", encoding="utf-8") as fh:
                fh.write(
                    "<!doctype html><html><body style='margin:0;padding:24px;font-family:sans-serif'>"
                    "<h1 id='h'>Configure Desktop</h1>"
                    "<button id='fan' style='width:200px;height:50px' onclick=\"this.dataset.on='1';document.getElementById('price').textContent='$4,038'\">Noctua Fan</button>"
                    "<button id='bag' style='width:200px;height:50px' onclick=\"document.getElementById('h').textContent='ADDED'\">Add To Bag</button>"
                    "<div id='price'>$4,009</div>"
                    "</body></html>"
                )
            proc = subprocess.Popen(
                [
                    browser,
                    "--headless=new",
                    "--no-sandbox",
                    "--disable-gpu",
                    "--disable-extensions",
                    f"--user-data-dir={profile}",
                    f"--remote-debugging-port={port}",
                    f"file://{html_path}",
                ],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            try:
                ws_url = ""
                deadline = time.monotonic() + 8.0
                while time.monotonic() < deadline:
                    try:
                        with urllib.request.urlopen(f"http://127.0.0.1:{port}/json/list", timeout=0.5) as r:
                            items = json.loads(r.read().decode())
                        page = next((t for t in items if t.get("type") == "page" and t.get("webSocketDebuggerUrl")), None)
                        if page:
                            ws_url = str(page["webSocketDebuggerUrl"])
                            break
                    except Exception:
                        time.sleep(0.15)
                self.assertTrue(ws_url, "headless browser CDP did not come up")
                cdp = CdpPageClient(ws_url)
                cdp.connect()
                try:
                    self.assertTrue(cdp.set_focus_emulation(True))
                    # Click Noctua Fan via real CDP Input.* and verify DOM state updated!
                    pm = cdp.page_map()
                    fan_el = next((el for el in pm.get("visible") or [] if "noctua" in str(el.get("name") or "").lower()), None)
                    self.assertIsNotNone(fan_el, f"Noctua button missing in page_map: {pm.get('visible')}")
                    cdp.dispatch_click(float(fan_el["x"]), float(fan_el["y"]))
                    time.sleep(0.15)
                    price = cdp.eval_js("document.getElementById('price').textContent")
                    self.assertEqual(price, "$4,038")
                    self.assertTrue(cdp.set_focus_emulation(False))
                finally:
                    cdp.close()
            finally:
                proc.terminate()
                try:
                    proc.wait(timeout=3.0)
                except subprocess.TimeoutExpired:
                    proc.kill()


if __name__ == "__main__":
    unittest.main()
