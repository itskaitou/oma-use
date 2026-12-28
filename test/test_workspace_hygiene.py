#!/usr/bin/env python3
"""Slice 4 tests: per-window human yield (zero false aborts on other workspaces/sibling panes) & popup/window hygiene."""
from __future__ import annotations

import importlib.machinery
import importlib.util
import os
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "lib"))
sys.path.insert(0, os.path.join(ROOT, "test"))
import isolate  # noqa: F401, E402

import oma_use_runner as runner  # noqa: E402
from oma_used_skydive import (  # noqa: E402
    WindowYieldMonitor,
    build_silent_launch_cmd,
    build_silent_move_cmd,
    classify_spawned_window,
)
from test_workspace_cdp import _FakeHiddenWorkspaceCDP, _FakeVLM  # noqa: E402


def _load_oma_used():
    path = os.path.join(ROOT, "bin", "oma-used")
    loader = importlib.machinery.SourceFileLoader("oma_used_s4_mod", path)
    spec = importlib.util.spec_from_loader("oma_used_s4_mod", loader)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _state(active_ws: int, cursor_xy: tuple[int, int], focused_addr: str = "0x8L") -> dict:
    return {
        "ok": True,
        "cursor": {"x": cursor_xy[0], "y": cursor_xy[1]},
        "monitors": [{"name": "eDP-1", "x": 0, "y": 0, "width": 1600, "height": 1040, "activeWorkspace": active_ws}],
        "windows": [
            {"address": "0x6A", "class": "brave-browser", "title": "Social - Brave", "workspace": 6, "pid": 100, "at": [0, 0], "size": [1600, 1040], "focused": focused_addr == "0x6A"},
            {"address": "0x8L", "class": "foot", "title": "Terminal", "workspace": 8, "pid": 200, "at": [12, 47], "size": [781, 981], "focused": focused_addr == "0x8L"},
            {"address": "0x8R", "class": "brave-browser", "title": "Configure Desktop - Brave", "workspace": 8, "pid": 100, "at": [807, 47], "size": [781, 981], "focused": focused_addr == "0x8R"},
        ],
    }


class TestWorkspaceHygieneAndYield(unittest.TestCase):
    def test_window_yield_ignores_other_workspaces_and_sibling_pane_but_yields_on_target_window(self) -> None:
        cur = [_state(active_ws=8, cursor_xy=(300, 400), focused_addr="0x8L")]
        ym = WindowYieldMonitor("0x8R", 8, state_fn=lambda: cur[0], initial_state=cur[0])

        # 1. Heavy cursor movement inside sibling terminal pane (x=12..793) on SAME workspace 8 -> NEVER yields!
        for x in range(100, 750, 25):
            cur[0] = _state(active_ws=8, cursor_xy=(x, 500), focused_addr="0x8L")
            self.assertFalse(ym.should_yield(), f"false yield on sibling pane x={x}")

        # 2. User switches to workspace 6 and moves mouse right over x=1100, y=500 (same coords as 0x8R, wrong ws!) -> NEVER yields!
        cur[0] = _state(active_ws=6, cursor_xy=(1100, 500), focused_addr="0x6A")
        self.assertFalse(ym.should_yield(), "false yield when active workspace is 6")

        # 3. User switches back to workspace 8 and actively moves mouse INTO target window 0x8R -> MUST yield!
        cur[0] = _state(active_ws=8, cursor_xy=(1200, 520), focused_addr="0x8L")
        self.assertTrue(ym.should_yield(), "must yield when user moves mouse into target window on visible workspace")

        # 4. Separate monitor: user newly clicks/focuses target window 0x8R -> MUST yield!
        st2 = [_state(active_ws=8, cursor_xy=(300, 400), focused_addr="0x8L")]
        ym2 = WindowYieldMonitor("0x8R", 8, state_fn=lambda: st2[0], initial_state=st2[0])
        st2[0] = _state(active_ws=8, cursor_xy=(300, 400), focused_addr="0x8R")
        self.assertTrue(ym2.should_yield())

    def test_silent_launch_move_and_popup_classification(self) -> None:
        self.assertEqual(
            build_silent_launch_cmd(8, "chromium https://example.com"),
            ["hyprctl", "dispatch", "exec", "[workspace 8 silent] chromium https://example.com"],
        )
        self.assertEqual(
            build_silent_move_cmd("0xbeef", 8),
            ["hyprctl", "dispatch", "movetoworkspacesilent", "8,address:0xbeef"],
        )
        # Child popup from leased PID leaking onto workspace 6 -> pin back silently
        self.assertEqual(
            classify_spawned_window(
                {"address": "0x9", "pid": 500, "class": "brave-browser", "title": "Preview Popup", "workspace": 6},
                leased_workspaces={8},
                leased_pids={500},
            ),
            "pin_to_leased_workspace",
        )
        # Auth / OAuth / file-picker dialog -> pause_for_user
        self.assertEqual(
            classify_spawned_window(
                {"address": "0xa", "pid": 500, "class": "xdg-desktop-portal-gtk", "title": "Open File", "workspace": 6},
                leased_workspaces={8},
                leased_pids={500},
            ),
            "pause_for_user",
        )
        self.assertEqual(
            classify_spawned_window(
                {"address": "0xb", "pid": 500, "class": "brave-browser", "title": "Sign in - Google OAuth", "workspace": 8},
                leased_workspaces={8},
                leased_pids={500},
            ),
            "pause_for_user",
        )
        # Unrelated user app on workspace 6 -> ignore
        self.assertEqual(
            classify_spawned_window(
                {"address": "0xc", "pid": 999, "class": "foot", "title": "User Shell", "workspace": 6},
                leased_workspaces={8},
                leased_pids={500},
            ),
            "ignore",
        )

    def test_end_to_end_default_yield_monitor_in_run_goal(self) -> None:
        os.environ["OMA_USE_NO_LIVE_LAUNCH"] = "1"
        os.environ["OMA_USE_ALLOW_LIVE_RUN"] = "1"
        oma_used = _load_oma_used()
        with tempfile.TemporaryDirectory() as tmp:
            daemon = oma_used.OmaUsedServer(sock_path=os.path.join(tmp, "s4.sock"))
            state_calls = [0]

            def rpc_fn(method: str, params=None):
                if method == "state":
                    state_calls[0] += 1
                    # First 2 calls: user in sibling pane; 3rd call: user clicks into 0x8R!
                    if state_calls[0] <= 2:
                        return _state(active_ws=8, cursor_xy=(250, 400), focused_addr="0x8L")
                    return _state(active_ws=8, cursor_xy=(1100, 500), focused_addr="0x8R")
                return daemon.handle_request({"method": method, "params": params or {}})

            cdp = _FakeHiddenWorkspaceCDP()
            vlm = _FakeVLM([
                {"action": "click", "control": "Noctua NF-A12x25", "x": 300, "y": 240, "why": "select quiet fan"},
            ])
            tabs = [{"title": "Configure Desktop", "url": "https://shop.example/configure", "webSocketDebuggerUrl": cdp.ws_url}]
            res = runner.run_goal(
                "Select Noctua fan",
                workspaces="8",
                agent_id="sup-yield",
                rpc_fn=rpc_fn,
                live_cdp_tabs=tabs,
                live_vlm_client=vlm,
                live_cdp_client=cdp,
            )
            self.assertFalse(res["ok"])
            self.assertEqual(res["status"], "yielded_to_user")
            self.assertEqual(cdp.clicks, [])
            self.assertEqual(daemon._scopes.list(), [])


if __name__ == "__main__":
    unittest.main()
