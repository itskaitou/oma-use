#!/usr/bin/env python3
"""Tests for Electron zero-seat CDP discovery, ws-act key verb, seat-leak guards, and launch --workspace/--cdp."""
from __future__ import annotations

import http.server
import json
import os
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "lib"))
sys.path.insert(0, os.path.join(ROOT, "test"))
import isolate  # noqa: F401, E402

from oma_use_cdp_live import (  # noqa: E402
    _cmdline_cdp_port,
    _parse_cmdline_cdp,
    find_live_cdp_tab,
)
from oma_use_ws_act import execute_ws_action  # noqa: E402
from oma_used_skydive import (  # noqa: E402
    WorkspaceContainmentGuard,
    _legacy_to_lua_dispatch,
    discover_hyprland_signature,
)


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


class _FakeElectronCDP:
    def __init__(self, ws_url: str) -> None:
        self.ws_url = ws_url
        self.calls: list[tuple[str, dict]] = []
        self.clicks: list[tuple[float, float]] = []
        self.focus_emulation: list[bool] = []

    def connect(self) -> None:
        pass

    def close(self) -> None:
        pass

    def set_focus_emulation(self, enabled: bool) -> bool:
        self.focus_emulation.append(bool(enabled))
        return True

    def page_map(self, **_kw):
        return {
            "url": "app://desktop/index.html",
            "title": "Desktop Studio",
            "vw": 900,
            "vh": 700,
            "chromeTop": 0,
            "visible": [
                {"id": 1, "name": "Custom frontend", "role": "menuitem", "x": 450, "y": 320, "w": 220, "h": 32},
            ],
            "text": "Desktop Studio",
        }

    def dispatch_click(self, x: float, y: float) -> None:
        self.clicks.append((x, y))

    def call(self, method: str, params: dict | None = None, timeout: float = 1.5):
        self.calls.append((method, dict(params or {})))
        return {}


class TestElectronZeroSeatDiscovery(unittest.TestCase):
    def test_discovers_electron_cdp_port_and_isolates_workspace(self) -> None:
        port_ws5 = _free_port()
        port_ws3 = _free_port()

        def _make_server(port: int, title: str, url: str):
            payload = json.dumps([
                {
                    "id": f"PAGE-{port}",
                    "type": "page",
                    "title": title,
                    "url": url,
                    "webSocketDebuggerUrl": f"ws://127.0.0.1:{port}/devtools/page/PAGE-{port}",
                }
            ]).encode("utf-8")

            class Handler(http.server.BaseHTTPRequestHandler):
                def do_GET(self):
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.end_headers()
                    self.wfile.write(payload)

                def log_message(self, *_args):
                    pass

            srv = http.server.ThreadingHTTPServer(("127.0.0.1", port), Handler)
            th = threading.Thread(target=srv.serve_forever, daemon=True)
            th.start()
            return srv

        s5 = _make_server(port_ws5, "Electron App HTML Title", "app://desktop/index.html")
        s3 = _make_server(port_ws3, "Other Electron App", "app://other/index.html")
        try:
            live_state = {
                "monitors": [{"name": "eDP-1", "activeWorkspace": {"id": 3}}],
                "windows": [
                    {
                        "address": "0x5555",
                        "class": "com.example.ElectronApp",
                        "title": "Workspace Five Window (Different Title)",
                        "workspace": {"id": 5},
                        "at": [800, 40],
                        "size": [780, 980],
                        "cdp_port": port_ws5,
                    },
                    {
                        "address": "0x3333",
                        "class": "com.example.OtherApp",
                        "title": "Other Electron App",
                        "workspace": {"id": 3},
                        "at": [10, 40],
                        "size": [780, 980],
                        "cdp_port": port_ws3,
                        "focused": True,
                    },
                ],
            }
            tab = find_live_cdp_tab(
                "read",
                live_state=live_state,
                workspaces={5},
                visibility_fn=lambda tabs: {str(t["webSocketDebuggerUrl"]): "hidden" for t in tabs},
            )
            self.assertIsNotNone(tab)
            assert tab is not None
            self.assertEqual(tab["workspace"], 5)
            self.assertIn(f":{port_ws5}/", tab["ws_url"])
            self.assertEqual(tab["window"]["address"], "0x5555")
        finally:
            s5.shutdown()
            s5.server_close()
            s3.shutdown()
            s3.server_close()

    def test_parse_space_joined_electron_cmdline(self) -> None:
        raw = b"/opt/app/desktop --ozone-platform=wayland --remote-debugging-port=52341 --user-data-dir=/tmp/prof\x00"
        port, udir = _parse_cmdline_cdp(raw)
        self.assertEqual(port, 52341)
        self.assertEqual(udir, "/tmp/prof")

    def test_cmdline_cdp_port_from_real_process(self) -> None:
        port = _free_port()
        proc = subprocess.Popen(
            [sys.executable, "-u", "-c", "import time; print('ready', flush=True); time.sleep(30)", f"--remote-debugging-port={port}"],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
        )
        try:
            assert proc.stdout is not None
            self.assertEqual(proc.stdout.readline().strip(), "ready")
            self.assertEqual(_cmdline_cdp_port(proc.pid), port)
        finally:
            proc.terminate()
            proc.wait(timeout=5)
            if proc.stdout:
                proc.stdout.close()

    def test_ws_act_key_and_focused_type_zero_seat(self) -> None:
        cdp = _FakeElectronCDP("ws://127.0.0.1:19876/devtools/page/EL5")
        live_state = {
            "ok": True,
            "monitors": [{"name": "eDP-1", "activeWorkspace": {"id": 5}}],
            "windows": [
                {
                    "address": "0x5555",
                    "class": "com.example.ElectronApp",
                    "title": "Desktop Studio",
                    "workspace": {"id": 5},
                    "at": [800, 40],
                    "size": [780, 980],
                    "cdp_port": 19876,
                }
            ],
        }
        tabs = [
            {
                "id": "EL5",
                "type": "page",
                "title": "Desktop Studio",
                "url": "app://desktop/index.html",
                "webSocketDebuggerUrl": cdp.ws_url,
                "_owner_window_addr": "0x5555",
            }
        ]
        rpc = lambda m, _p=None: live_state if m == "state" else {"ok": True}

        r_key = execute_ws_action("key", workspaces="5", name="ctrl+k", rpc_fn=rpc, tabs=tabs, cdp_client=cdp)
        self.assertTrue(r_key["ok"], r_key)
        key_calls = [p for m, p in cdp.calls if m == "Input.dispatchKeyEvent"]
        self.assertEqual(len(key_calls), 2)
        self.assertEqual(key_calls[0]["type"], "rawKeyDown")
        self.assertEqual(key_calls[0]["modifiers"], 2)
        self.assertEqual(key_calls[0]["key"], "k")
        self.assertEqual(key_calls[0]["code"], "KeyK")
        self.assertEqual(key_calls[0]["windowsVirtualKeyCode"], 75)
        self.assertEqual(key_calls[1]["type"], "keyUp")

        cdp.calls.clear()
        cdp.clicks.clear()
        r_type = execute_ws_action("type", workspaces="5", text="Custom frontend", enter=True, rpc_fn=rpc, tabs=tabs, cdp_client=cdp)
        self.assertTrue(r_type["ok"], r_type)
        # No blind center click when typing into already-focused CDP input!
        self.assertEqual(cdp.clicks, [])
        self.assertTrue(any(m == "Input.insertText" and p.get("text") == "Custom frontend" for m, p in cdp.calls))
        self.assertTrue(any(m == "Input.dispatchKeyEvent" and p.get("key") == "Enter" for m, p in cdp.calls))


class TestAppWithoutDebuggingPort(unittest.TestCase):
    def test_refusals_say_how_to_start_it(self) -> None:
        import oma_use_native_live as native_live

        win = {"address": "0x5", "class": "com.example.App", "title": "App", "workspace": {"id": 5}, "at": [0, 0], "size": [800, 900]}
        state = {"windows": [win], "monitors": []}
        with mock.patch.dict(os.environ, {"OMA_USE_LIVE_CDP_URL": "http://127.0.0.1:1"}):
            read = execute_ws_action("read", workspaces="5", rpc_fn=lambda m, _p=None: state if m == "state" else {"ok": True})
        self.assertEqual(read["status"], "no_zero_seat_target")
        run = native_live.run_workspace_native_goal("tidy up the sidebar", live_state=state, workspaces={5}, rpc_fn=lambda m, _p=None: {"ok": True})
        self.assertEqual(run["status"], "no_zero_seat_plan")
        for res in (read, run):
            self.assertIn("oma-use launch --workspace 5 --cdp", res["reason"])


class TestSeatLeakGuardsAndWorkspaceLaunch(unittest.TestCase):
    def _make_mock_bin(self, tmp: str, *, active_addr: str = "0x9999", launch_lands_ws: int = 3) -> tuple[dict[str, str], str, str]:
        wtype_log = os.path.join(tmp, "wtype.log")
        hypr_log = os.path.join(tmp, "hypr.log")
        state_file = os.path.join(tmp, "launched")

        hyprctl = os.path.join(tmp, "hyprctl")
        with open(hyprctl, "w", encoding="utf-8") as f:
            f.write(
                f"""#!/usr/bin/env bash
echo "$@" >> "{hypr_log}"
if [[ "$1" == "clients" && "$2" == "-j" ]]; then
  if [[ -f "{state_file}" ]]; then
    ws=$(cat "{state_file}")
    echo '[{{"address":"0x9999","class":"foot","title":"term","workspace":{{"id":3}},"at":[0,0],"size":[800,900],"pid":100}},{{"address":"0x1234","class":"com.example.App","title":"App","workspace":{{"id":'"$ws"'}},"at":[800,0],"size":[800,900],"pid":200}}]'
  else
    echo '[{{"address":"0x9999","class":"foot","title":"term","workspace":{{"id":3}},"at":[0,0],"size":[800,900],"pid":100}},{{"address":"0x1234","class":"com.example.App","title":"App","workspace":{{"id":5}},"at":[800,0],"size":[800,900],"pid":200}}]'
  fi
  exit 0
fi
if [[ "$1" == "activewindow" && "$2" == "-j" ]]; then
  echo '{{"address":"{active_addr}","class":"foot","title":"term"}}'
  exit 0
fi
if [[ "$1" == "activeworkspace" && "$2" == "-j" ]]; then
  echo '{{"id":3}}'
  exit 0
fi
if [[ "$1" == "dispatch" ]]; then
  if [[ "$2" == hl.dsp.exec_cmd* ]]; then
    echo "{launch_lands_ws}" > "{state_file}"
    echo "ok"
    exit 0
  fi
  if [[ "$2" == hl.dsp.window.move* ]]; then
    echo "5" > "{state_file}"
    echo "ok"
    exit 0
  fi
  # Simulate Lua Hyprland printing error: with exit code 0!
  echo "error: mock dispatch failed"
  exit 0
fi
echo "ok"
"""
            )
        os.chmod(hyprctl, os.stat(hyprctl).st_mode | stat.S_IEXEC)

        wtype = os.path.join(tmp, "wtype")
        with open(wtype, "w", encoding="utf-8") as f:
            f.write(f'#!/usr/bin/env bash\necho "$@" >> "{wtype_log}"\n')
        os.chmod(wtype, os.stat(wtype).st_mode | stat.S_IEXEC)

        env = dict(os.environ)
        env["PATH"] = f"{tmp}:{env.get('PATH', '')}"
        env["OMA_ALLOW_LIVE_DISPLAY"] = "1"
        env["XDG_RUNTIME_DIR"] = tmp  # its launch lock and lookups stay off the machine it runs on
        return env, wtype_log, hypr_log

    def test_key_and_type_with_window_never_leak_to_wtype(self) -> None:
        with tempfile.TemporaryDirectory(prefix="oma-guard-") as tmp:
            env, wtype_log, _hypr_log = self._make_mock_bin(tmp, active_addr="0x9999")
            oma_use = os.path.join(ROOT, "bin", "oma-use")

            r_key = subprocess.run([oma_use, "key", "ctrl+k", "--window", "0x1234"], env=env, capture_output=True, text=True)
            self.assertNotEqual(r_key.returncode, 0, "key --window must fail when targeted dispatch fails")
            self.assertFalse(os.path.exists(wtype_log), "key --window must NEVER leak into wtype!")

            r_type = subprocess.run([oma_use, "type", "--window", "0x1234", "secret"], env=env, capture_output=True, text=True)
            self.assertNotEqual(r_type.returncode, 0, "type --window must refuse when focus stays on 0x9999")
            self.assertFalse(os.path.exists(wtype_log), "type --window must NEVER leak into unfocused composer!")

    def test_launch_workspace_and_cdp_opens_there_and_leaves_other_windows_alone(self) -> None:
        with tempfile.TemporaryDirectory(prefix="oma-launch-") as tmp:
            env, _wtype_log, hypr_log = self._make_mock_bin(tmp, active_addr="0x9999", launch_lands_ws=5)
            # Initially only 0x9999 exists; exec_cmd opens 0x1234 on ws 5.
            hyprctl = os.path.join(tmp, "hyprctl")
            with open(hyprctl, encoding="utf-8") as fh:
                txt = fh.read().replace(
                    'echo \'[{"address":"0x9999","class":"foot","title":"term","workspace":{"id":3},"at":[0,0],"size":[800,900],"pid":100},{"address":"0x1234","class":"com.example.App","title":"App","workspace":{"id":5},"at":[800,0],"size":[800,900],"pid":200}]\'',
                    'echo \'[{"address":"0x9999","class":"foot","title":"term","workspace":{"id":3},"at":[0,0],"size":[800,900],"pid":100}]\'',
                )
            with open(hyprctl, "w", encoding="utf-8") as fh:
                fh.write(txt)

            oma_use = os.path.join(ROOT, "bin", "oma-use")
            r = subprocess.run(
                [oma_use, "launch", "--workspace", "5", "--cdp", "--json", "my-electron-app"],
                env=env,
                capture_output=True,
                text=True,
            )
            self.assertEqual(r.returncode, 0, r.stderr + r.stdout)
            data = json.loads(r.stdout)
            self.assertEqual(data["workspace"], 5)
            with open(hypr_log, encoding="utf-8") as fh:
                launched = next(ln for ln in fh if "hl.dsp.exec_cmd" in ln)
            # Placed by the compositor as it opens, not opened on the user's workspace and moved after.
            self.assertIn('{ workspace = "5 silent", no_initial_focus = true }', launched)
            self.assertTrue(isinstance(data.get("cdp_port"), int) and data["cdp_port"] > 0)
            with open(hypr_log, encoding="utf-8") as fh:
                log = fh.read()
            self.assertIn(f"--remote-debugging-port={data['cdp_port']}", log)
            self.assertNotIn("hl.dsp.window.move", log)
            self.assertNotIn("hl.dsp.focus", log)

            # A window that opens elsewhere meanwhile and is not this command's is the user's own: never moved.
            with open(hyprctl, encoding="utf-8") as fh:
                txt = fh.read()
            os.remove(os.path.join(tmp, "launched"))
            with open(hyprctl, "w", encoding="utf-8") as fh:
                fh.write(txt.replace(f'echo "5" > "{tmp}/launched"', f'echo "3" > "{tmp}/launched"', 1))
            r = subprocess.run([oma_use, "launch", "--workspace", "5", "--timeout", "1", "my-electron-app"], env=env, capture_output=True, text=True)
            self.assertEqual((r.returncode, r.stdout), (1, ""), r.stderr)
            with open(hypr_log, encoding="utf-8") as fh:
                self.assertNotIn("hl.dsp.window.move", fh.read())

    def test_containment_guard_lua_dispatch_catches_folder_picker_and_electron_child_class(self) -> None:
        self.assertEqual(
            _legacy_to_lua_dispatch("movetoworkspacesilent 5,address:0xabc1"),
            'hl.dsp.window.move({ workspace = "5", follow = false, window = "address:0xabc1" })',
        )
        self.assertEqual(
            _legacy_to_lua_dispatch("focuswindow address:0x9999"),
            'hl.dsp.focus({ window = "address:0x9999" })',
        )

        # Verify real _default_dispatch hits Lua Hyprland batch (no legacy syntax error!)
        with tempfile.TemporaryDirectory(prefix="oma-lua-contain-") as tmp:
            hypr_log = os.path.join(tmp, "hypr.log")
            hyprctl = os.path.join(tmp, "hyprctl")
            with open(hyprctl, "w", encoding="utf-8") as fh:
                fh.write(f'#!/usr/bin/env bash\necho "$@" >> "{hypr_log}"\necho "ok"\n')
            os.chmod(hyprctl, os.stat(hyprctl).st_mode | stat.S_IEXEC)

            old_path = os.environ.get("PATH", "")
            os.environ["PATH"] = f"{tmp}:{old_path}"
            try:
                guard = WorkspaceContainmentGuard(
                    {5},
                    target_workspace=5,
                    initial_state={
                        "windows": [
                            {"address": "0x5555", "class": "com.example.ElectronApp", "title": "Studio", "workspace": {"id": 5}, "pid": 500},
                            {"address": "0x9999", "class": "brave-browser", "title": "Feed", "workspace": {"id": 3}, "pid": 300, "focused": True},
                        ]
                    },
                    lookup_pid_fn=lambda _a: 9999,  # Different child PID!
                )
                # 1. Modal child of leased Electron class on ws 3 -> caught by leased_class!
                ev1 = guard.handle_event_line("openwindow>>aaaa,3,com.example.ElectronApp,Custom frontend")
                self.assertIsNotNone(ev1)
                assert ev1 is not None
                self.assertEqual(ev1["to_workspace"], 5)
                self.assertIn("leased_class", ev1["reason"])

                # 2. Folder picker portal on ws 3 -> caught by _CONTAINABLE_POPUP_RE!
                ev2 = guard.handle_event_line("openwindow>>bbbb,3,org.example.FileManager,Select Folder")
                self.assertIsNotNone(ev2)
                assert ev2 is not None
                self.assertEqual(ev2["to_workspace"], 5)
                self.assertEqual(ev2["reason"], "portal_or_dialog_popup")

                # 3. Web-app portal picker (?mode=picker) on ws 3 -> caught immediately!
                ev3 = guard.handle_event_line("openwindow>>cccc,3,chrome-127.0.0.1__-Default,127.0.0.1:8080/?mode=picker&session=abc")
                self.assertIsNotNone(ev3)
                assert ev3 is not None
                self.assertEqual(ev3["to_workspace"], 5)
                self.assertEqual(ev3["reason"], "portal_or_dialog_popup")

                # 4. Unrelated user browser window on ws 3 (shared class, different PID) is NOT hijacked!
                guard_shared = WorkspaceContainmentGuard(
                    {5},
                    target_workspace=5,
                    initial_state={
                        "windows": [
                            {"address": "0x5556", "class": "brave-browser", "title": "Agent Tab", "workspace": {"id": 5}, "pid": 501},
                            {"address": "0x9999", "class": "brave-browser", "title": "User Tab", "workspace": {"id": 3}, "pid": 300, "focused": True},
                        ]
                    },
                    lookup_pid_fn=lambda _a: 300,
                )
                self.assertIsNone(guard_shared.handle_event_line("openwindow>>dddd,3,brave-browser,User New Window"))

                with open(hypr_log, encoding="utf-8") as fh:
                    log = fh.read()
                self.assertIn('hl.dsp.window.move({ workspace = "5", follow = false, window = "address:0xaaaa" })', log)
                self.assertIn('hl.dsp.window.move({ workspace = "5", follow = false, window = "address:0xbbbb" })', log)
                self.assertIn('hl.dsp.window.move({ workspace = "5", follow = false, window = "address:0xcccc" })', log)
                self.assertIn('hl.dsp.focus({ window = "address:0x9999" })', log)
                self.assertNotIn("movetoworkspacesilent", log)
            finally:
                os.environ["PATH"] = old_path

    def test_discover_hyprland_signature_without_env(self) -> None:
        with tempfile.TemporaryDirectory(prefix="oma-hypr-sig-") as tmp:
            sig_dir = os.path.join(tmp, "hypr", "mock_sig_12345")
            os.makedirs(sig_dir, exist_ok=True)
            sock_path = os.path.join(sig_dir, ".socket2.sock")
            with open(sock_path, "w", encoding="utf-8") as fh:
                fh.write("")
            old_sig = os.environ.pop("HYPRLAND_INSTANCE_SIGNATURE", None)
            old_rt = os.environ.get("XDG_RUNTIME_DIR")
            os.environ["XDG_RUNTIME_DIR"] = tmp
            try:
                self.assertEqual(discover_hyprland_signature(), "mock_sig_12345")
            finally:
                if old_sig is not None:
                    os.environ["HYPRLAND_INSTANCE_SIGNATURE"] = old_sig
                if old_rt is not None:
                    os.environ["XDG_RUNTIME_DIR"] = old_rt
                else:
                    os.environ.pop("XDG_RUNTIME_DIR", None)


if __name__ == "__main__":
    unittest.main()
