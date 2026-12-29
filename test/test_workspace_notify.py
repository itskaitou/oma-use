#!/usr/bin/env python3
"""Unit tests for high-signal Omarchy push notifications on unfocused workspace Skydive runs."""
from __future__ import annotations

import os
import sys
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "lib"))
sys.path.insert(0, os.path.join(ROOT, "test"))
import isolate  # noqa: F401, E402

import oma_use_notify as notify  # noqa: E402


def _state_with_active(active_ws: int) -> dict:
    return {
        "ok": True,
        "monitors": [{"name": "eDP-1", "x": 0, "y": 0, "width": 1600, "height": 1040, "activeWorkspace": active_ws}],
        "windows": [],
    }


class TestWorkspaceNotifications(unittest.TestCase):
    def test_classify_only_high_signal_states(self) -> None:
        # 1. done -> notifies (non-sticky)
        spec_done = notify.classify_receipt_notification({
            "ok": True,
            "status": "done",
            "agent_id": "Qwen4",
            "workspaces": [8],
            "summary": "Configured Framework Desktop ($4,038)",
        })
        self.assertIsNotNone(spec_done)
        self.assertEqual(spec_done["kind"], "done")
        self.assertFalse(spec_done["sticky"])
        self.assertEqual(spec_done["workspace"], 8)
        self.assertIn("Workspace 8", spec_done["headline"])

        # 2. stopped_at_boundary / blocked_safety -> approval (sticky)
        spec_app = notify.classify_receipt_notification({
            "ok": True,
            "status": "stopped_at_boundary",
            "agent_id": "Qwen4",
            "workspaces": [8],
            "stopped_before": "Add To Bag",
        })
        self.assertIsNotNone(spec_app)
        self.assertEqual(spec_app["kind"], "approval")
        self.assertTrue(spec_app["sticky"])
        self.assertIn("Add To Bag", spec_app["body"])

        # 3. human_check / cannot -> take a look (sticky)
        spec_look = notify.classify_receipt_notification({
            "ok": False,
            "status": "human_check",
            "agent_id": "Qwen4",
            "workspaces": [8],
            "error": "A human check is in the way.",
        })
        self.assertIsNotNone(spec_look)
        self.assertEqual(spec_look["kind"], "look")
        self.assertTrue(spec_look["sticky"])
        self.assertIn("Take a look", spec_look["headline"])

        # 4. preempted / lease_busy -> strictly silent (None)
        self.assertIsNone(notify.classify_receipt_notification({"ok": False, "status": "preempted", "workspaces": [8]}))
        self.assertIsNone(notify.classify_receipt_notification({"ok": False, "status": "lease_busy", "workspaces": [8]}))

    def test_silent_when_workspace_visible_and_fires_when_unfocused(self) -> None:
        sent_cmds: list[list[str]] = []
        old_allow = os.environ.get("OMA_ALLOW_LIVE_DISPLAY")
        os.environ["OMA_ALLOW_LIVE_DISPLAY"] = "1"
        try:
            receipt = {
                "ok": True,
                "status": "stopped_at_boundary",
                "agent_id": "Qwen4",
                "workspaces": [8],
                "stopped_before": "Add To Bag",
            }
            # User is ALREADY looking at workspace 8 -> silent!
            r_vis = notify.maybe_notify_workspace_receipt(
                receipt,
                live_state=_state_with_active(8),
                run_fn=lambda cmd: sent_cmds.append(cmd),
                omarchy_bin="/usr/bin/omarchy-notification-send",
            )
            self.assertFalse(r_vis["sent"])
            self.assertEqual(r_vis["reason"], "workspace_already_visible")
            self.assertEqual(sent_cmds, [])

            # User is on workspace 6 -> fires native Omarchy notification with 1-click WS 8 jump!
            r_bg = notify.maybe_notify_workspace_receipt(
                receipt,
                live_state=_state_with_active(6),
                run_fn=lambda cmd: sent_cmds.append(cmd),
                omarchy_bin="/usr/bin/omarchy-notification-send",
            )
            self.assertTrue(r_bg["sent"])
            self.assertEqual(len(sent_cmds), 1)
            cmd = sent_cmds[0]
            self.assertEqual(cmd[0], "/usr/bin/omarchy-notification-send")
            self.assertIn("--sticky", cmd)
            self.assertIn("--action", cmd)
            self.assertIn("Open WS 8", cmd)
            self.assertNotIn("--exec", cmd)
            self.assertEqual(cmd[-4:], ["hyprctl", "dispatch", "workspace", "8"])
        finally:
            if old_allow is None:
                os.environ.pop("OMA_ALLOW_LIVE_DISPLAY", None)
            else:
                os.environ["OMA_ALLOW_LIVE_DISPLAY"] = old_allow

    def test_fallback_to_notify_send_on_non_omarchy(self) -> None:
        cmd = notify.build_notification_cmd(
            "Qwen4 done · Workspace 8",
            "Finished task",
            kind="done",
            workspace=8,
            omarchy_bin="",
            notify_send_bin="/usr/bin/notify-send",
        )
        self.assertEqual(cmd, ["/usr/bin/notify-send", "-a", "oma-use", "-u", "normal", "Qwen4 done · Workspace 8", "Finished task"])


if __name__ == "__main__":
    unittest.main()
