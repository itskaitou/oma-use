#!/usr/bin/env python3
"""Which running process opens a command's window, which workspace is the caller's own, and a launch that names none."""
from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "lib"))
sys.path.insert(0, os.path.join(ROOT, "test"))
import isolate  # noqa: F401, E402
import oma_use_place as place  # noqa: E402


class Takers(unittest.TestCase):
    def test_a_browser_is_the_one_its_profile_names(self) -> None:
        with tempfile.TemporaryDirectory() as home, mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": home}):
            profile = os.path.join(home, "BraveSoftware/Brave-Browser")
            os.makedirs(profile)
            self.assertEqual(place.takers("brave --new-window https://a.example", []), set())
            os.symlink(f"some-host-{os.getpid()}", os.path.join(profile, "SingletonLock"))
            for command in ("brave --new-window https://a.example", "setsid -f env A=1 /usr/bin/brave '--app=https://a.example'"):
                self.assertEqual(place.takers(command, []), {os.getpid()})
            # A profile of its own is a browser of its own.
            self.assertEqual(place.takers(f"brave --user-data-dir={home}/other https://a.example", []), set())
            os.remove(os.path.join(profile, "SingletonLock"))
            os.symlink("some-host-999999999", os.path.join(profile, "SingletonLock"))
            self.assertEqual(place.takers("brave https://a.example", []), set())

    def test_any_other_app_by_its_program(self) -> None:
        mine = next(iter(place.program_of(os.getpid())))
        self.assertEqual(place.takers(f"/usr/bin/{mine} x", [{"pid": os.getpid()}, {"pid": 1}]), {os.getpid()})
        self.assertEqual(place.takers("something-else x", [{"pid": os.getpid()}]), set())


    def test_one_version_in_both_files(self) -> None:
        with open(os.path.join(ROOT, "lib/oma-use-place.lua"), encoding="utf-8") as f:
            self.assertIn(f"local VERSION = {place.VERSION} ", f.read())


class Where(unittest.TestCase):
    def where(self, windows=(), **env) -> str:
        keep = {k: v for k, v in os.environ.items() if not k.startswith("OMA_USE_WORKSPACE")}
        with mock.patch.dict(os.environ, {**keep, **env}, clear=True), mock.patch.object(place, "clients", return_value=list(windows)):
            return place.where()

    def test_what_says_so_first_then_the_terminal(self) -> None:
        terminal = [{"pid": place.parent(os.getppid()) or os.getppid(), "focusHistoryID": 3, "workspace": {"id": 4, "name": "4"}},
                    {"pid": 999999999, "focusHistoryID": 0, "workspace": {"id": 1, "name": "1"}}]
        self.assertEqual(self.where(terminal), "4")
        self.assertEqual(self.where(terminal, OMA_USE_WORKSPACE="7"), "7")
        self.assertEqual(self.where(terminal, OMA_USE_WORKSPACE="7", OMA_USE_WORKSPACE_CMD="echo 5"), "5")
        self.assertEqual(self.where(terminal, OMA_USE_WORKSPACE_CMD="false"), "4")
        self.assertEqual(self.where(terminal, OMA_USE_WORKSPACE='7", evil = "'), "4")
        self.assertEqual(self.where(), "")

    def test_names(self) -> None:
        self.assertEqual([place.rule_name(w) for w in ({"id": 3, "name": "3"}, {"name": "special:scratchpad"}, {"id": -1337, "name": "web"}, None)],
                         ["3", "special:scratchpad", "name:web", ""])


class Launch(unittest.TestCase):
    def test_an_agent_with_no_workspace_is_asked_for_one(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            log = os.path.join(tmp, "log")
            with open(os.path.join(tmp, "hyprctl"), "w", encoding="utf-8") as f:
                f.write(f'#!/bin/sh\necho "$@" >> {log}\n[ "$1" = clients ] && echo "[]" || echo ok\n')
            os.chmod(os.path.join(tmp, "hyprctl"), 0o755)
            env = {k: v for k, v in os.environ.items() if k not in (*place.AGENT_MARKERS, "OMA_USE_WORKSPACE", "SSH_CONNECTION")}
            env.update(PATH=f"{tmp}:{env['PATH']}", OMA_ALLOW_LIVE_DISPLAY="1")

            def launch(**more):
                return subprocess.run([os.path.join(ROOT, "bin/oma-use"), "launch", "some-app"], env={**env, **more}, capture_output=True, text=True)

            for caller in ({"CLAUDECODE": "1"}, {"SSH_CONNECTION": "192.0.2.1 5 192.0.2.2 22"}):
                asked = launch(**caller)
                self.assertEqual(asked.returncode, 2, caller)
                self.assertIn("--workspace N", asked.stderr)
            with open(log, encoding="utf-8") as f:
                self.assertNotIn("exec_cmd", f.read())
            person = launch()
            self.assertEqual((person.returncode, person.stdout), (0, "launched\n"), person.stderr)


if __name__ == "__main__":
    unittest.main()
