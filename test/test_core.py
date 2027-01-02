"""The compiled core (src/oma-use-core.c) must answer exactly like the scripts it stands in for."""
import isolate  # noqa: F401  (first: keeps logs out of ~/.local/state)

import json
import os
import random
import re
import shutil
import signal
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CC = shutil.which("cc") or shutil.which("gcc") or shutil.which("clang")

HYPRCTL = """#!/usr/bin/env python3
import json, os, sys
a = [x for x in sys.argv[1:] if x != "-j"]
print(json.load(open(os.environ["FAKE_DESKTOP"]))[" ".join(a)])
"""


def wait_for(fn, timeout: float = 5.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if got := fn():
            return got
        time.sleep(0.02)
    return fn()


def desktop(seed: int, n: int) -> dict[str, str]:
    """hyprctl's answers for a desktop with n windows, among them everything that has ever upset a table or a parser."""
    r = random.Random(seed)
    titles = ["", "plain", 'quote " and \\ slash', "tab\there", "line\nbreak", "Ünïcödé — 日本語 🎉", "a" * 300, "\x1b[31mred", "\x7f", "100% | (x) : 50"]
    mons = [{"name": f"DP-{i}", "width": 2560, "height": 1440, "scale": r.choice([1, 1.5, 2]), "focused": i == 0, "x": -2560 * i, "y": 0,
             "activeWorkspace": {"id": i + 1, "name": str(i + 1)}} for i in range(3)]
    wins = []

    def split(x, y, w, h, k, ws):
        if k == 1 or w < 60 or h < 60:
            wins.append({"at": [x + 5, y + 5], "size": [w - 10, h - 10], "ws": ws})
            return
        cut, a = r.uniform(0.2, 0.8), r.randint(1, k - 1)
        if r.random() < 0.5:
            split(x, y, int(w * cut), h, a, ws)
            split(x + int(w * cut), y, w - int(w * cut), h, k - a, ws)
        else:
            split(x, y, w, int(h * cut), a, ws)
            split(x, y + int(h * cut), w, h - int(h * cut), k - a, ws)
    for ws in (1, 2, 3, 7, -98):
        split(-2560 * (ws % 3), 0, 2560, 1440, max(1, n // 5), ws)
    out = []
    for i, w in enumerate(wins):
        out.append({"address": f"0x{r.getrandbits(44):x}", "mapped": True, "hidden": False, "at": w["at"], "size": w["size"],
                    "workspace": {"id": w["ws"], "name": str(w["ws"]) if w["ws"] > 0 else "special:notes"}, "floating": r.random() < 0.15, "monitor": r.randint(0, 2),
                    "class": r.choice(["foot", "brave-browser", "", "odd class"]), "title": r.choice(titles), "pid": r.choice([os.getpid(), os.getppid(), 1, 999999999, -1]),
                    "pinned": r.random() < 0.1, "fullscreen": r.choice([0, 0, 1, 2]), "stableId": f"{i:x}"})
    r.shuffle(out)
    front = r.choice(out)
    dump = lambda v: json.dumps(v, indent=4, ensure_ascii=False)  # noqa: E731
    return {"monitors": dump(mons), "activeworkspace": dump({"id": 1, "name": "1", "monitor": "DP-0", "windows": n // 5, "lastwindow": front["address"]}),
            "activewindow": dump(front) if seed % 3 else "{}", "clients": dump(out), "cursorpos": dump({"x": -12, "y": 700}),
            "getoption general:layout": json.dumps({"option": "general:layout", "str": "dwindle" if seed % 4 else "scrolling", "set": True})}


@unittest.skipUnless(CC, "no C compiler")
class Core(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.dir = tempfile.mkdtemp(prefix="oma-core-")
        cls.addClassCleanup(shutil.rmtree, cls.dir, True)
        shutil.copytree(os.path.join(ROOT, "bin"), os.path.join(cls.dir, "bin"))
        shutil.copytree(os.path.join(ROOT, "lib"), os.path.join(cls.dir, "lib"))
        cls.core = os.path.join(cls.dir, "lib", "oma-use-core")
        subprocess.run([CC, "-std=c11", "-O1", "-g", "-Wall", "-Wextra", "-Werror", "-fsanitize=address,undefined", "-fno-sanitize-recover=all",
                        "-o", cls.core, os.path.join(ROOT, "src", "oma-use-core.c"), "-lm"], check=True)
        os.makedirs(os.path.join(cls.dir, "mock"))
        for name, text in (("hyprctl", HYPRCTL), ("omarchy", "#!/bin/sh\nexit 1\n")):
            with open(os.path.join(cls.dir, "mock", name), "w") as fh:
                fh.write(text)
            os.chmod(fh.name, 0o755)

    def setUp(self) -> None:
        self.rt = tempfile.mkdtemp(prefix="oma-rt-", dir="/tmp")
        self.addCleanup(shutil.rmtree, self.rt, True)
        self.hypr = os.path.join(self.rt, "hypr", "test")
        os.makedirs(self.hypr)
        self.env = {"PATH": f"{self.dir}/mock:/usr/bin:/bin", "HOME": self.rt, "XDG_RUNTIME_DIR": self.rt, "HYPRLAND_INSTANCE_SIGNATURE": "test",
                    "LANG": "C.UTF-8", "FAKE_DESKTOP": f"{self.rt}/desktop.json", "ASAN_OPTIONS": "detect_leaks=0"}

    def listen(self, name: str) -> socket.socket:
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.bind(os.path.join(self.hypr, name))
        s.listen(16)
        self.addCleanup(s.close)
        return s


class TestSameAnswers(Core):
    def serve(self) -> None:
        srv = self.listen(".socket.sock")

        def loop() -> None:
            while True:
                try:
                    c, _ = srv.accept()
                except OSError:
                    return
                with c:
                    ask = c.recv(4096).decode()
                    answers = [self.answers[q.strip().removeprefix("j/")] for q in ask.removeprefix("[[BATCH]]").split(";")]
                    c.sendall("\n\n\n".join(answers).encode())
        threading.Thread(target=loop, daemon=True).start()

    def both(self, *args: str) -> None:
        cmd = [f"{self.dir}/bin/oma-use", *args]
        old = subprocess.run(cmd, env={**self.env, "OMA_USE_CORE": "0"}, capture_output=True, text=True, timeout=60)
        new = subprocess.run([self.core, args[0].replace("ls", "windows"), *args[1:]], env=self.env, capture_output=True, text=True, timeout=60)
        self.assertEqual((new.returncode, new.stderr), (0, ""), args)
        if "--json" in args:
            self.assertEqual(json.loads(new.stdout), json.loads(old.stdout), args)
        self.assertEqual(new.stdout, old.stdout, args)

    def test_desktops(self) -> None:
        self.serve()
        for seed, n in enumerate((0, 5, 12, 30, 90)):
            self.answers = desktop(seed, n)
            with open(self.env["FAKE_DESKTOP"], "w") as fh:
                json.dump(self.answers, fh)
            for args in (("state", "--json"), ("state",), ("state", "-w", "all", "--json"), ("state", "--workspace=2"), ("windows",), ("windows", "--proc", "-w", "visible"),
                         ("windows", "--json", "-w", "special:notes"), ("windows", "-j", "-w", "active", "-p")):
                with self.subTest(seed=seed, args=args):
                    self.both(*args)

    def test_hands_over_to_the_script_before_it_says_anything(self) -> None:
        for args, env in ((["state"], {}), (["windows"], {"HYPRLAND_INSTANCE_SIGNATURE": ""}), (["state", "--help"], {}), (["windows", "--bogus"], {})):
            r = subprocess.run([self.core, *args], env={**self.env, **env}, capture_output=True, text=True, timeout=10)
            self.assertEqual((r.returncode, r.stdout, r.stderr), (75, "", ""), args)
        srv = self.listen(".socket.sock")

        def rubbish() -> None:
            for text in (b"", b"unknown request", b'[{"a":', b"[" * 5000, b'"\\ud800', b"null\n\n\nnull\n\n\nnull\n\n\nnull\n\n\nnull\n\n\nnull"):
                c, _ = srv.accept()
                with c:
                    c.recv(4096)
                    c.sendall(text)
        threading.Thread(target=rubbish, daemon=True).start()
        for _ in range(6):
            r = subprocess.run([self.core, "state"], env=self.env, capture_output=True, text=True, timeout=10)
            self.assertEqual((r.returncode, r.stdout, r.stderr), (75, "", ""))

    def test_the_command_falls_back_and_can_be_told_to(self) -> None:
        self.answers = desktop(1, 5)
        with open(self.env["FAKE_DESKTOP"], "w") as fh:
            json.dump(self.answers, fh)
        r = subprocess.run([f"{self.dir}/bin/oma-use", "ls"], env=self.env, capture_output=True, text=True, timeout=20)  # nobody at the socket
        self.assertEqual((r.returncode, len(r.stdout.splitlines())), (0, 5), r.stderr)
        r = subprocess.run([f"{self.dir}/bin/oma-use", "windows", "--help"], env=self.env, capture_output=True, text=True, timeout=20)
        self.assertIn("Usage:", r.stderr)


class TestWatch(Core):
    def start(self, debounce: float = 0.1) -> socket.socket:
        os.makedirs(f"{self.rt}/.config/oma-use")
        with open(f"{self.rt}/.config/oma-use/layout.json", "w") as fh:
            json.dump({"auto_save": True, "debounce_sec": debounce}, fh)
        self.log = f"{self.rt}/saves"
        with open(f"{self.rt}/save", "w") as fh:
            fh.write(f'#!/bin/sh\necho "$@" >>{self.log}\n')
        os.chmod(fh.name, 0o755)
        self.srv = self.listen(".socket2.sock")
        self.p = subprocess.Popen([self.core, "watch", "--", fh.name, "autosave"], env=self.env)
        self.addCleanup(lambda: (self.p.kill(), self.p.wait()))
        c, _ = self.srv.accept()
        self.addCleanup(c.close)
        return c

    def saves(self) -> list[str]:
        try:
            with open(self.log) as fh:
                return fh.read().splitlines()
        except FileNotFoundError:
            return []

    def test_a_storm_is_one_save_and_tells_when_windows_closed(self) -> None:
        c = self.start()
        c.sendall(b"focusedmon>>DP-1,1\nactivewindow>>foot," + b"x" * 9000 + b"\n")
        time.sleep(0.3)
        self.assertEqual(self.saves(), [])
        for i in range(300):
            c.sendall(b"openwindow>>a,1,foot,t\nclosewin" if i % 2 else b"dow>>a\nworkspacev2>>1,1\n")  # lines come in pieces
        self.assertTrue(wait_for(self.saves))
        time.sleep(0.4)
        self.assertEqual(len(self.saves()), 1)
        words = self.saves()[0].split()
        self.assertEqual(words[:2], ["autosave", "--close-ages"])
        ages = [float(a) for a in words[2].split(",")]
        self.assertEqual(len(ages), 32)
        self.assertTrue(all(0 <= a < 5 for a in ages))

    def test_titles_wait_and_a_restarted_hyprland_is_found_again(self) -> None:
        c = self.start()
        c.sendall(b"windowtitle>>a\n" * 50)
        time.sleep(0.5)
        self.assertEqual(self.saves(), [])  # after six seconds, not at once
        c.sendall(b"movewindow>>a,2\n")  # but a real change does not wait for that
        self.assertTrue(wait_for(self.saves))
        c.close()
        c2, _ = self.srv.accept()
        with c2:
            c2.sendall(b"openwindow>>b,1,foot,t\n")
            self.assertTrue(wait_for(lambda: len(self.saves()) == 2))
        self.p.send_signal(signal.SIGTERM)
        self.assertEqual(self.p.wait(3), 0)

    def test_one_save_from_the_python_side(self) -> None:
        env = {**self.env, "OMA_USE_LAYOUT_CONFIG": f"{self.rt}/layout.json", "OMA_USE_LAYOUT_DIR": f"{self.rt}/layouts"}
        run = lambda *a: subprocess.run([sys.executable, f"{ROOT}/lib/oma-use-layout.py", "autosave", *a], env=env, capture_output=True, text=True, timeout=20)  # noqa: E731
        self.assertEqual(run().stdout, "off\n")
        with open(f"{self.rt}/layout.json", "w") as fh:
            json.dump({"auto_save": True}, fh)
        with open(self.env["FAKE_DESKTOP"], "w") as fh:
            json.dump({**desktop(1, 10), "workspaces": "[]"}, fh)
        got = run("--close-ages", "0.2,0.4").stdout
        self.assertTrue(got.startswith("close_storm(2"), got)
        self.assertEqual(run("--close-ages", "").stdout, "saved\n")
        self.assertTrue(os.path.isfile(f"{self.rt}/layouts/last.json"))


class TestPointer(Core):
    def record(self, cmd: list[str]) -> list[tuple]:
        """What a client asks of a compositor, without the times."""
        srv = self.listen(f"wl-{time.monotonic_ns()}")
        got, name = bytearray(), srv.getsockname()

        def serve() -> None:
            c, _ = srv.accept()
            with c:
                seen = 0
                while data := c.recv(65536):
                    got.extend(data)
                    while seen + 8 <= len(got):
                        oid, word = struct.unpack_from("<II", got, seen)
                        if oid == 1 and word & 0xFFFF == 1:  # get_registry
                            for i, (iface, ver) in enumerate(((b"wl_seat\0", 7), (b"zwlr_virtual_pointer_manager_v1\0", 2), (b"wl_output\0", 4))):
                                body = struct.pack("<II", 10 + i, len(iface)) + iface + struct.pack("<I", ver)
                                c.sendall(struct.pack("<II", 2, 8 + len(body) << 16) + body)
                        if oid == 1 and word & 0xFFFF == 0:  # sync
                            cb = struct.unpack_from("<I", got, seen + 8)[0]
                            c.sendall(struct.pack("<III", cb, 12 << 16, 0))
                        seen += word >> 16
        t = threading.Thread(target=serve, daemon=True)
        t.start()
        r = subprocess.run(cmd, env={**self.env, "WAYLAND_DISPLAY": name}, capture_output=True, text=True, timeout=20)
        self.assertEqual((r.returncode, r.stderr), (0, ""), cmd)
        t.join(5)
        out, at = [], 0
        while at < len(got):
            oid, word = struct.unpack_from("<II", got, at)
            body = bytes(got[at + 8 : at + (word >> 16)])
            if oid == 5 and word & 0xFFFF in (1, 2, 7):
                body = body[4:]
            out.append((oid, word & 0xFFFF, body))
            at += word >> 16
        return out

    def test_same_requests_as_the_python_helper(self) -> None:
        size = ["--width", "1280", "--height", "720"]
        for args in (["move", "0", "0", *size], ["click", "0", "9", *size], ["click", "640", "360", *size, "--button", "right", "--double"], ["scroll", "-3", *size],
                     ["scroll", "0", *size], ["scroll", "5", *size, "--x", "9", "--y", "8"], ["drag", "10", "700", "1003", "7", *size, "--steps", "7", "--button", "middle"]):
            with self.subTest(args=args):
                self.assertEqual(self.record([self.core, "pointer", *args]), self.record([sys.executable, f"{ROOT}/lib/oma-use-bg-pointer.py", *args]))

    def test_mistakes(self) -> None:
        for args in ([], ["fly"], ["click", "1"], ["click", "1", "x", "--width", "9", "--height", "9"], ["click", "1", "2"], ["move", "1", "2", "--width"]):
            r = subprocess.run([self.core, "pointer", *args], env={**self.env, "WAYLAND_DISPLAY": "none"}, capture_output=True, text=True, timeout=10)
            self.assertEqual(r.returncode, 1, args)
            self.assertRegex(r.stderr, re.compile("^oma-use-core: "))


class WhichHyprland(unittest.TestCase):
    """Without HYPRLAND_INSTANCE_SIGNATURE the CLI finds the running Hyprland by its lock file."""

    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="oma use sig.")  # a space: paths must not be split
        self.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)
        for name in ("bin", "lib", "run"):
            os.mkdir(os.path.join(self.dir, name))
        shutil.copy(os.path.join(ROOT, "bin", "oma-use"), os.path.join(self.dir, "bin"))
        core = os.path.join(self.dir, "lib", "oma-use-core")
        with open(core, "w", encoding="utf-8") as fh:
            fh.write('#!/bin/bash\necho "$HYPRLAND_INSTANCE_SIGNATURE"\n')
        os.chmod(core, 0o755)

    def lock(self, sig: str, text: str, mtime: int) -> str:
        path = os.path.join(self.dir, "run", "hypr", sig, "hyprland.lock")
        os.makedirs(os.path.dirname(path))
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(text)
        os.utime(path, (mtime, mtime))
        return path

    def found(self, **extra: str) -> str:
        env = {k: v for k, v in os.environ.items() if k not in ("HYPRLAND_INSTANCE_SIGNATURE", "OMA_USE_CORE")}
        r = subprocess.run([os.path.join(self.dir, "bin", "oma-use"), "state"], capture_output=True, text=True, timeout=20,
                           env={**env, "XDG_RUNTIME_DIR": os.path.join(self.dir, "run"), **extra})
        self.assertEqual((r.returncode, r.stderr), (0, ""))
        return r.stdout.strip()

    def test_the_oldest_one_still_running(self):
        me = os.getpid()
        self.lock("a_newest", f"{me}\nwayland-3\n", 4000)
        self.lock("b_dead", f"{2 ** 22 + 1}\nwayland-1\n", 1000)
        self.lock("c_empty", "", 1500)
        self.lock("d_oldest", f"{me}\nwayland-1\n", 2000)
        self.lock("e_newer", f"{me}\nwayland-2\n", 3000)
        os.mkdir(os.path.join(self.dir, "run", "hypr", "f_no_lock"))
        self.assertEqual(self.found(), "d_oldest")
        self.assertEqual(self.found(HYPRLAND_INSTANCE_SIGNATURE="given"), "given")

    def test_a_lock_it_cannot_read_is_passed_over_quietly(self):
        os.chmod(self.lock("a_private", f"{os.getpid()}\n", 1000), 0)
        self.lock("b_mine", f"{os.getpid()}", 2000)  # no newline at the end
        self.assertEqual(self.found(), "b_mine")


if __name__ == "__main__":
    unittest.main()
