#!/usr/bin/env python3
"""Unit tests for high-signal Omarchy push notifications on unfocused workspace Skydive runs."""
from __future__ import annotations

import os
import subprocess
import sys
import tempfile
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
            self.assertEqual(cmd[-4:], [os.path.join(ROOT, "bin", "oma-use"), "workspace", "focus", "8"])
        finally:
            if old_allow is None:
                os.environ.pop("OMA_ALLOW_LIVE_DISPLAY", None)
            else:
                os.environ["OMA_ALLOW_LIVE_DISPLAY"] = old_allow

    def test_the_click_switches_workspace_in_either_dispatch_language(self) -> None:
        """Runs the button's command with the bare environment the shell gives it, against a hyprctl that takes only one language."""
        cmd = notify.build_notification_cmd("A done", kind="done", workspace=8, omarchy_bin="/usr/bin/omarchy-notification-send")
        argv = cmd[cmd.index("--action") + 2:]
        self.assertTrue(os.path.isabs(argv[0]), argv)
        for takes, refused, want in (
            ("hl.dsp.*", "error: 3 ')' expected near '8'", 'dispatch hl.dsp.focus({ workspace = "8" })'),
            ("workspace*", "Invalid dispatcher", "dispatch workspace 8"),
        ):
            with tempfile.TemporaryDirectory() as tmp:
                log = os.path.join(tmp, "log")
                with open(os.path.join(tmp, "hyprctl"), "w") as f:
                    f.write(f'#!/bin/bash\ncase "$2" in {takes}) echo "$*" >>"{log}"; echo ok ;; *) echo "{refused}"; exit 7 ;; esac\n')
                os.chmod(os.path.join(tmp, "hyprctl"), 0o755)
                env = {"PATH": f"{tmp}:/usr/bin:/bin", "HOME": tmp, "HYPRLAND_INSTANCE_SIGNATURE": "test"}
                res = subprocess.run(argv, env=env, capture_output=True, text=True, timeout=10)
                self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
                with open(log) as f:
                    self.assertEqual(f.read().split("\n"), [want, ""])

    def test_a_test_run_never_puts_a_card_on_the_real_desktop(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sender = os.path.join(tmp, "send")
            with open(sender, "w") as f:
                f.write(f'#!/bin/sh\necho sent >>"{tmp}/log"\n')
            os.chmod(sender, 0o755)
            res = notify.send_notification("sup-1 needs approval", workspace=8, always=True, omarchy_bin=sender)
            self.assertEqual((res["sent"], res["reason"]), (False, "notifications_off"))
            self.assertFalse(os.path.exists(os.path.join(tmp, "log")))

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
