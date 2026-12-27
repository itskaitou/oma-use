"""What must not stay behind: contexts of stopped displays, old frames, an idle daemon, temporary files and profiles."""
import isolate  # noqa: F401  (first: keeps logs out of ~/.local/state)

import importlib.machinery
import importlib.util
import json
import os
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import types
import unittest
import weakref
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "lib"))
_loader = importlib.machinery.SourceFileLoader("oma_used_cleanup", os.path.join(ROOT, "bin", "oma-used"))
D = importlib.util.module_from_spec(importlib.util.spec_from_loader("oma_used_cleanup", _loader))
_loader.exec_module(D)
import oma_use_mcp as M  # noqa: E402
import oma_use_shots as S  # noqa: E402
import oma_used_wayland as W  # noqa: E402
from oma_used_factory import FactoryJob, FactoryManager  # noqa: E402


def wait_for(fn, timeout: float = 5.0) -> bool:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if fn():
            return True
        time.sleep(0.02)
    return False


class Listener:
    def __init__(self, path: str) -> None:
        self.s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.s.bind(path)
        self.s.listen(8)


class Base(unittest.TestCase):
    def setUp(self) -> None:
        td = tempfile.TemporaryDirectory(prefix="oma-clean-")
        self.addCleanup(td.cleanup)
        self.td = td.name


class TestDaemonLetsGo(Base):
    def server(self) -> "D.OmaUsedServer":
        return D.OmaUsedServer(os.path.join(self.td, "used.sock"))

    def ctx(self, srv, name: str, sway: str) -> "D.TargetContext":
        c = D.TargetContext(f"bg:{name}")
        c.compositor = types.SimpleNamespace(swaysock=sway, stop=mock.Mock())
        c._initialized = True
        srv._contexts[c.target] = c
        return c

    def test_only_displays_that_are_gone_are_dropped(self) -> None:
        srv = self.server()
        alive, dead = os.path.join(self.td, "a.sock"), os.path.join(self.td, "d.sock")
        keep = Listener(alive)
        killed = Listener(dead)
        killed.s.close()  # a killed compositor leaves the socket file
        self.assertTrue(os.path.exists(dead))
        a, d = self.ctx(srv, "a", alive), self.ctx(srv, "d", dead)
        m = self.ctx(srv, "m", os.path.join(self.td, "missing.sock"))
        srv._get_annotation_store("bg:d")
        srv._drop_gone_displays()
        self.assertEqual(list(srv._contexts), ["bg:a"])
        self.assertNotIn("bg:d", srv._annotations)
        self.assertFalse(a.retired)
        for c in (d, m):
            self.assertTrue(c.retired)
            c.compositor.stop.assert_called_once()
        keep.s.close()

    def test_the_daemon_holds_no_part_of_a_dropped_display(self) -> None:
        srv, _ = self.run_server("0")
        with mock.patch.object(threading.Event, "wait", lambda ev, timeout=None, _w=threading.Event.wait: _w(ev, 0.05 if timeout == 5.0 else timeout)):
            path = os.path.join(self.td, "s.sock")
            sway = Listener(path)
            srv._stop.set()
            srv._stop = threading.Event()
            c = weakref.ref(self.ctx(srv, "s", path))
            th = threading.Thread(target=srv._housekeep, daemon=True)
            th.start()
            time.sleep(0.3)
            self.assertIsNotNone(c())
            sway.s.close()
            self.assertTrue(wait_for(lambda: c() is None))
            self.assertTrue(th.is_alive())
            srv._stop.set()
            th.join(2)

    def test_a_name_that_never_ran_leaves_no_context(self) -> None:
        srv = self.server()
        with mock.patch.dict(os.environ, {"OMA_USE_BG_STATE_DIR": self.td}):
            self.assertFalse(srv.handle_request({"method": "state", "params": {"target": "bg:nobody"}})["ok"])
        srv._drop_gone_displays()
        self.assertEqual(srv._contexts, {})

    def test_a_request_never_ends_up_on_a_dropped_context(self) -> None:
        srv = self.server()
        old = D.TargetContext("bg:x")
        old.retired = True
        srv._contexts["bg:x"] = old
        threading.Timer(0.1, lambda: srv._contexts.pop("bg:x")).start()
        with mock.patch.object(D.TargetContext, "_ensure_ready_locked"):
            got = srv._get_ctx("bg:x")
        self.assertIsNot(got, old)
        self.assertIs(srv._contexts["bg:x"], got)

    def test_use_resets_the_idle_count_and_never_creates_it(self) -> None:
        c = D.TargetContext("bg:x")
        c.env = {"XDG_RUNTIME_DIR": self.td}
        c.mark_used()
        self.assertEqual(os.listdir(self.td), [])  # --keep: no count
        with open(os.path.join(self.td, "idle"), "w") as fh:
            fh.write("...")
        c._marked_at = 0.0
        c.mark_used()
        self.assertEqual(os.path.getsize(os.path.join(self.td, "idle")), 0)

    def run_server(self, idle: str) -> "tuple[D.OmaUsedServer, threading.Thread]":
        with mock.patch.dict(os.environ, {"OMA_USED_IDLE_EXIT_S": idle}):
            srv = self.server()
        th = threading.Thread(target=srv.serve, daemon=True)
        th.start()
        self.assertTrue(wait_for(lambda: os.path.exists(srv.sock_path)))
        self.addCleanup(lambda: (srv._stop.set(), th.join(5)))
        return srv, th

    def test_exits_when_idle_although_it_is_asked_whether_it_runs(self) -> None:
        srv, th = self.run_server("0.6")
        while th.is_alive() and srv._req_count < 200:
            D.rpc_call("ping", sock_path=srv.sock_path, auto_start=False)
            time.sleep(0.05)
        th.join(3)
        self.assertFalse(th.is_alive())
        self.assertFalse(os.path.exists(srv.sock_path))

    def test_stays_for_what_would_be_lost(self) -> None:
        srv, th = self.run_server("0.3")
        srv._scopes.parse_and_set("agent", "bg")  # a fence that vanished would let the agent out
        time.sleep(1.2)
        self.assertTrue(th.is_alive())
        srv._scopes.clear()
        th.join(3)
        self.assertFalse(th.is_alive())

    def test_zero_stays(self) -> None:
        srv, th = self.run_server("0")
        srv._last_used -= 1e6
        time.sleep(0.8)
        self.assertTrue(th.is_alive())

    def test_a_call_during_the_exit_gets_a_new_daemon(self) -> None:
        srv, th = self.run_server("0.2")
        slow = threading.Event()
        srv.factory.shutdown = lambda: slow.wait(1.5)  # still closing things, holding the lock
        self.assertTrue(wait_for(lambda: not os.path.exists(srv.sock_path)))
        self.assertTrue(th.is_alive())
        got = D.rpc_call("ping", sock_path=srv.sock_path)
        try:
            self.assertTrue(got.get("ok"), got)
            self.assertNotEqual(got["pid"], os.getpid())
        finally:
            D.rpc_call("shutdown", sock_path=srv.sock_path, auto_start=False)


class TestFrames(unittest.TestCase):
    def test_only_the_newest_frame_is_kept(self) -> None:
        ring = W.WaylandCaptureRing("/nonexistent.sock")
        with mock.patch.object(ring, "_capture_ext_once", side_effect=[(bytes([i]) * 64 * 64 * 4, 64, 64, 256, 1, [], True) for i in range(1, 6)]):
            for _ in range(5):
                self.assertTrue(ring.capture(force=True)["ok"])
        self.assertEqual(len(ring._ring), 1)
        self.assertEqual(ring._ring[-1].raw[0], 5)


    def test_every_pixel_format_is_written_by_pillow(self) -> None:
        try:
            from PIL import Image
        except ImportError:
            self.skipTest("no Pillow")
        with tempfile.TemporaryDirectory() as td, mock.patch.object(W, "_encode_png_stdlib", side_effect=AssertionError("slow way taken")):
            for fmt, px in ((1, b"\3\2\1\0"), (W.DRM_FORMAT_XBGR8888, b"\1\2\3\0"), (W.DRM_FORMAT_ABGR8888, b"\1\2\3\0")):
                out = os.path.join(td, "a.png")
                W.save_raw_frame(px * 16, 4, 4, 16, fmt, out)
                with Image.open(out) as im:
                    self.assertEqual((im.mode, im.getpixel((2, 2))), ("RGB", (1, 2, 3)))


class TestSwarmSlots(unittest.TestCase):
    def test_busy_and_gone(self) -> None:
        f = FactoryManager(max_slots=8, bg_bin="/bin/false")
        with mock.patch.object(threading.Thread, "start"):
            slots = [f._allocate_slot_locked(i, FactoryJob(job_id=str(i), goal="g", mode="attach" if i == 4 else "run")) for i in range(1, 6)]
        run, done, asks, attached, young = slots
        for s in slots:
            s.ready = s is not young
        run.state, done.state, asks.state, attached.state = "running", "done", "safety_paused", "running"
        asks.gate_id = "g1"
        stopped = []
        with mock.patch("oma_used_factory._bg_swaysock", return_value=""), mock.patch.object(f, "stop", lambda slot_id: stopped.append(slot_id)):
            busy = f.tend(lambda p: False)
        self.assertEqual(busy, {run.target, asks.target, young.target})
        self.assertEqual(stopped, [done.slot_id, attached.slot_id])
        with mock.patch("oma_used_factory._bg_swaysock", return_value="/s"), mock.patch.object(f, "stop", self.fail):
            f.tend(lambda p: True)


class TestShots(Base):
    def setUp(self) -> None:
        super().setUp()
        p = mock.patch.object(tempfile, "tempdir", self.td)
        p.start()
        self.addCleanup(p.stop)

    def test_count_age_and_other_files(self) -> None:
        for name in ("mine-notes.png", "mine-shot-abc.png", "other.png"):
            open(os.path.join(self.td, name), "w").close()
        old = S.new_shot("mine-shot-")
        os.utime(old, (1, 1))
        got = []
        for _ in range(12):
            got.append(S.new_shot("mine-shot-", keep=5))
            time.sleep(0.02)  # file times are coarse
        self.assertFalse(os.path.exists(old))
        self.assertEqual([os.path.exists(p) for p in got], [False] * 7 + [True] * 5)
        self.assertEqual(len(os.listdir(self.td)), 8)

    def test_mcp_keeps_thirty_and_removes_them_at_its_end(self) -> None:
        paths = [a[a.index("--out") + 1] for a in (M._shot({}) for _ in range(45))]
        self.assertEqual([os.path.exists(p) for p in paths], [False] * 15 + [True] * 30)
        M._drop_shots()
        self.assertEqual(os.listdir(self.td), [])

    def test_mcp_ended_by_signal_or_end_of_input(self) -> None:
        fake = os.path.join(self.td, "oma-use")
        with open(fake, "w") as fh:
            fh.write('#!/bin/bash\nwhile [[ $1 != --out ]]; do shift; done\nprintf x >"$2"\necho "{\\"path\\": \\"$2\\", \\"width\\": 1}"\n')
        os.chmod(fake, 0o755)
        ask = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "oma_shot"}}).encode() + b"\n"
        for sig in (signal.SIGTERM, signal.SIGHUP, signal.SIGINT, None):
            p = subprocess.Popen([sys.executable, os.path.join(ROOT, "lib", "oma_use_mcp.py")], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                 env={**os.environ, "TMPDIR": self.td, "OMA_USE_BIN": fake})
            p.stdin.write(ask)
            p.stdin.flush()
            path = json.loads(p.stdout.readline())["result"]["structuredContent"]["path"]
            self.assertTrue(os.path.exists(path))
            p.send_signal(sig) if sig else p.stdin.close()
            p.wait(10)
            self.assertFalse(os.path.exists(path), sig)
            p.stdout.close()
            p.stdin.close()


class TestBgCommand(Base):
    """bin/oma-use-bg with a pretend systemd and compositor."""

    def setUp(self) -> None:
        super().setUp()
        self.bin, self.rt, self.state, self.tmp = (os.path.join(self.td, d) for d in ("bin", "run", "state", "tmp"))
        self.sess, self.srt = os.path.join(self.state, "sessions", "s.1"), os.path.join(self.rt, "oma-use-bg-s.1")
        for d in (self.bin, self.tmp, self.sess, self.srt):
            os.makedirs(d)
        self.sway = Listener(os.path.join(self.srt, "sway.sock"))
        self.addCleanup(self.sway.s.close)
        with open(os.path.join(self.sess, "env"), "w") as fh:
            fh.write(f"BG_RT_DIR='{self.srt}'\nBG_WAYLAND_DISPLAY='w'\nBG_SWAYSOCK='{self.srt}/sway.sock'\n")
        self.log = os.path.join(self.td, "log")
        self.fake("systemctl", '[[ $* != *is-active* ]] || { [[ -n ${ACTIVE:-} && $* == *$ACTIVE* ]]; exit; }')
        self.fake("systemd-run", "")
        self.fake("sway", "")
        self.fake("swaymsg", """[[ $* != *get_outputs* ]] || echo '[{"current_mode":{"width":1280,"height":720}}]'
[[ $* != *get_tree* ]] || echo '{}'""")
        self.fake("grim", 'printf png >"${@: -1}"; [[ -z ${SLOW:-} ]] || { touch "$SLOW"; sleep 20; }')
        self.env = {**{k: v for k, v in os.environ.items() if not k.startswith("OMA_")}, "PATH": f"{self.bin}:{os.environ['PATH']}", "XDG_RUNTIME_DIR": self.rt,
                    "OMA_USE_BG_STATE_DIR": self.state, "TMPDIR": self.tmp}

    def fake(self, name: str, body: str) -> None:
        path = os.path.join(self.bin, name)
        with open(path, "w") as fh:
            fh.write(f'#!/bin/bash\necho "{name} $*" >>{self.log}\n{body}\n')
        os.chmod(path, 0o755)

    def bg(self, *args: str, rc: int = 0, **env: str) -> str:
        p = subprocess.run([os.path.join(ROOT, "bin", "oma-use-bg"), "--session", "s.1", *args], env={**self.env, **env}, capture_output=True, text=True, timeout=30)
        self.assertEqual(p.returncode, rc, p.stdout + p.stderr)
        return p.stdout + p.stderr

    def count(self) -> int:
        return os.path.getsize(os.path.join(self.srt, "idle"))

    def calls(self) -> str:
        with open(self.log) as fh:
            return fh.read()

    def test_idle_stop_counts_checks_and_use_resets_them(self) -> None:
        self.bg("start", "--idle-stop", "60m")
        self.assertIn("--unit=oma-use-bgidle-s.1 --on-active=300s --on-unit-inactive=300s", self.calls())
        self.assertEqual(json.loads(self.bg("status", "--json"))["idleStopSec"], 3600)
        for _ in range(11):
            self.bg("idle-check")
        self.assertEqual(self.count(), 11)
        self.assertEqual(json.loads(self.bg("status", "--json"))["unusedSec"], 3300)
        self.bg("sessions")
        self.assertEqual(self.count(), 11)  # looking is not using
        self.bg("windows")
        self.assertEqual(self.count(), 0)
        self.bg("idle-check", ACTIVE="record")
        self.assertEqual(self.count(), 0)
        for _ in range(12):
            self.assertTrue(os.path.isdir(self.srt))
            self.bg("idle-check")
        self.assertFalse(os.path.exists(self.srt))
        self.assertIn("stopped after 1h without use", self.bg("windows", rc=1))

    def test_a_stop_that_was_cut_off_is_finished(self) -> None:
        p = self.profile()
        self.bg("idle-check")  # no idle-stop file any more
        self.assertFalse(os.path.exists(self.srt))
        self.assertFalse(os.path.exists(p))
        self.assertIn("stop oma-use-bgidle-s.1.timer", self.calls())

    def test_something_attached_makes_it_wait_longer_but_not_for_ever(self) -> None:
        self.bg("start", "--idle-stop", "12s")
        other = subprocess.Popen(["sleep", "60"], env={**self.env, "XDG_RUNTIME_DIR": self.srt})
        self.addCleanup(lambda: (other.kill(), other.wait()))
        for _ in range(13):  # past the 12 that end an unattached one
            self.bg("idle-check")
        self.assertTrue(os.path.isdir(self.srt))
        with open(os.path.join(self.srt, "idle"), "a") as fh:
            fh.write("." * 57)
        self.bg("idle-check")
        self.assertTrue(os.path.isdir(self.srt))
        self.bg("idle-check")  # the 72nd
        self.assertFalse(os.path.isdir(self.srt))

    def test_keep_and_defaults(self) -> None:
        self.bg("start", "--keep")
        self.assertNotIn("systemd-run", self.calls())
        self.assertIn("idle-stop:never", self.bg("status"))
        self.bg("start")  # running: a plain start does not take the wish back
        self.assertIn("idle-stop:never", self.bg("status"))
        self.assertFalse(os.path.exists(os.path.join(self.srt, "idle")))
        self.bg("start", "--idle-stop", "2h")
        self.assertIn("idle-stop:2h", self.bg("status"))
        os.unlink(os.path.join(self.srt, "idle-stop"))  # as an older version left it
        self.bg("start")
        self.assertIn("idle-stop:4h", self.bg("status"))
        for bad in ("5x", "-1", "1.5h", ""):
            self.bg("start", f"--idle-stop={bad}" if bad else "--idle-stop", rc=1)

    def profile(self) -> str:
        p = os.path.join(self.sess, "chromium-profile", "Default")
        os.makedirs(p, exist_ok=True)
        os.makedirs(os.path.join(self.sess, "firefox-profile"), exist_ok=True)
        return p

    def test_profile_goes_unless_kept(self) -> None:
        p = self.profile()
        self.bg("stop", "--what", rc=1)
        self.bg("stop", "--keep-profile")
        self.assertTrue(os.path.isdir(p))
        self.bg("stop", OMA_USE_BG_KEEP_PROFILE="1")
        self.assertTrue(os.path.isdir(p))
        self.bg("stop")
        self.assertFalse(os.path.exists(os.path.dirname(p)))
        self.assertFalse(os.path.exists(os.path.join(self.sess, "firefox-profile")))

    def test_keep_profile_holds_for_the_session(self) -> None:
        self.bg("start", "--keep-profile")
        p = self.profile()
        self.bg("stop")
        self.bg("stop")
        self.assertTrue(os.path.isdir(p))
        self.bg("stop", "--delete-profile")
        self.assertFalse(os.path.exists(p))

    def test_a_linked_profile_only_loses_the_link(self) -> None:
        real = os.path.join(self.td, "real")
        os.makedirs(real)
        open(os.path.join(real, "f"), "w").close()
        os.symlink(real, os.path.join(self.sess, "chromium-profile"))
        self.bg("stop")
        self.assertEqual(os.listdir(real), ["f"])

    def test_unnamed_shots(self) -> None:
        other = os.path.join(self.tmp, "oma-use-bg-shot-sx1-20260101-000000-abcdef.png")  # '.' in the name is not a wildcard
        open(other, "w").close()
        got = [self.bg("shot").strip() for _ in range(33)]
        self.assertEqual(len(set(got)), 33)
        self.assertEqual([os.path.exists(p) for p in got], [False] * 3 + [True] * 30)
        self.assertTrue(os.path.exists(other))
        os.utime(got[-1], (1, 1))
        self.bg("shot", "--out", os.path.join(self.td, "x.png"))  # a named one cleans nothing
        self.assertTrue(os.path.exists(got[-1]))

    def test_interrupted_commands_leave_nothing(self) -> None:
        for args in (["shot"], ["wait", "--idle"], ["read", "--ocr"]):
            for sig in (signal.SIGINT, signal.SIGTERM):
                mark = os.path.join(self.td, "slow")
                p = subprocess.Popen([os.path.join(ROOT, "bin", "oma-use-bg"), "--session", "s.1", *args], env={**self.env, "SLOW": mark},
                                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True,
                                     preexec_fn=lambda: signal.signal(signal.SIGINT, signal.default_int_handler))
                self.assertTrue(wait_for(lambda: os.path.exists(mark)))
                os.killpg(p.pid, sig)
                p.wait(10)
                os.unlink(mark)
                self.assertEqual(os.listdir(self.tmp), [], (args, sig))
                self.assertEqual([f for f in os.listdir(self.srt) if f.startswith("oma-bg-")], [], (args, sig))


if __name__ == "__main__":
    unittest.main()
