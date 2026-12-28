#!/usr/bin/env python3
"""Slice 6a tests: unfocused native app zero-seat AT-SPI2 lane + SafetyGuard + auth-window exclusion + workspace cursor."""
from __future__ import annotations

import os
import sys
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "lib"))
sys.path.insert(0, os.path.join(ROOT, "test"))
import isolate  # noqa: F401, E402

from oma_use_native_live import run_workspace_native_goal  # noqa: E402


NATIVE_WS8_STATE = {
    "monitors": [{"name": "eDP-1", "x": 0, "y": 0, "width": 1600, "height": 1040, "activeWorkspace": 6}],
    "windows": [
        {"address": "0x6", "class": "brave-browser", "title": "Social - Brave", "workspace": 6, "pid": 100, "at": [0, 0], "size": [1600, 1040], "focused": True},
        {"address": "0x8N", "class": "org.gnome.Nautilus", "title": "Downloads", "workspace": 8, "pid": 300, "at": [0, 40], "size": [1200, 900], "focused": False},
        {"address": "0x8A", "class": "polkit-gnome-authentication-agent-1", "title": "Authenticate", "workspace": 8, "pid": 301, "at": [400, 300], "size": [400, 200], "focused": False},
    ],
}


class TestWorkspaceNativeAtspi(unittest.TestCase):
    def test_unfocused_native_click_and_type_via_atspi_with_workspace_cursor(self) -> None:
        atspi_calls: list[dict] = []
        rpc_calls: list[tuple[str, dict]] = []

        def fake_atspi(win_q, name, *, action_kind="click", text="", windows=None):
            atspi_calls.append({"win_q": win_q, "name": name, "kind": action_kind, "text": text})
            return {"ok": True, "lane": "atspi", "action": action_kind, "name": name, "role": "push button", "box": [100, 200, 120, 36], "cx": 160, "cy": 218}

        def fake_rpc(m, p):
            if m.startswith("input."):
                raise AssertionError(f"forbidden physical seat0 call: {m}")
            rpc_calls.append((m, dict(p)))
            return {"ok": True}

        r_click = run_workspace_native_goal(
            'click "New Folder"',
            live_state=NATIVE_WS8_STATE,
            workspaces={8},
            rpc_fn=fake_rpc,
            agent_id="nat-1",
            atspi_act_fn=fake_atspi,
        )
        self.assertIsNotNone(r_click)
        self.assertTrue(r_click["ok"], r_click)
        self.assertEqual(r_click["lane"], "workspace_atspi")
        self.assertEqual(r_click["workspace"], 8)
        self.assertEqual(r_click["windows_touched"], ["0x8N"])
        self.assertEqual(atspi_calls[0]["name"], "New Folder")
        cur_updates = [p for m, p in rpc_calls if m == "cursor.update"]
        self.assertGreater(len(cur_updates), 0)
        self.assertTrue(all(p.get("workspace") == 8 for p in cur_updates))

        r_type = run_workspace_native_goal(
            'type "release-notes" into "Folder Name"',
            live_state=NATIVE_WS8_STATE,
            workspaces={8},
            rpc_fn=fake_rpc,
            agent_id="nat-1",
            atspi_act_fn=fake_atspi,
        )
        self.assertTrue(r_type["ok"], r_type)
        self.assertEqual(atspi_calls[1]["kind"], "type")
        self.assertEqual(atspi_calls[1]["text"], "release-notes")

    def test_auth_window_only_workspace_returns_none(self) -> None:
        auth_only = {
            "monitors": NATIVE_WS8_STATE["monitors"],
            "windows": [NATIVE_WS8_STATE["windows"][2]],  # polkit only
        }
        res = run_workspace_native_goal('click "Authenticate"', live_state=auth_only, workspaces={8}, atspi_act_fn=lambda *a, **k: {"ok": True})
        self.assertIsNone(res)

    def test_stop_before_and_safety_guard_and_yield(self) -> None:
        called = [0]

        def fail_if_called(*a, **k):
            called[0] += 1
            return {"ok": True}

        r_stop = run_workspace_native_goal(
            'click "Export Archive"',
            live_state=NATIVE_WS8_STATE,
            workspaces={8},
            stop_before="Export",
            atspi_act_fn=fail_if_called,
        )
        self.assertTrue(r_stop["ok"])
        self.assertEqual(r_stop["status"], "stopped_at_boundary")
        self.assertEqual(called[0], 0)

        r_del = run_workspace_native_goal(
            'click "Delete Permanently"',
            live_state=NATIVE_WS8_STATE,
            workspaces={8},
            atspi_act_fn=fail_if_called,
        )
        self.assertFalse(r_del["ok"])
        self.assertEqual(r_del["status"], "blocked_safety")
        self.assertEqual(called[0], 0)

        r_yield = run_workspace_native_goal(
            'click "New Folder"',
            live_state=NATIVE_WS8_STATE,
            workspaces={8},
            window_yield_fn=lambda: True,
            atspi_act_fn=fail_if_called,
        )
        self.assertFalse(r_yield["ok"])
        self.assertEqual(r_yield["status"], "yielded_to_user")
        self.assertEqual(called[0], 0)


if __name__ == "__main__":
    unittest.main()
