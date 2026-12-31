"""Typing into X11 windows of the hidden display: the keys land where a US keyboard has them, whatever table wtype last used."""
import isolate  # noqa: F401  first: keeps logs out of ~/.local/state
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
HELPER = os.path.join(ROOT, "lib", "oma-use-bg-keys.py")
NEEDS = ("sway", "swaymsg", "Xwayland", "xkbcli", "xkbcomp", "wtype", "jq")
EVERY = "".join(map(chr, range(32, 127)))

# An X11 window that reads keys with the table it saw at its start, as Wine does.
CLIENT = r'''
import ctypes as C, sys
X = C.CDLL("libX11.so.6"); P = C.c_void_p; U = C.c_ulong; I = C.c_int
for name, res, args in (("XOpenDisplay", P, [C.c_char_p]), ("XDefaultRootWindow", U, [P]), ("XKeycodeToKeysym", U, [P, C.c_ubyte, I]),
                        ("XCreateSimpleWindow", U, [P, U, I, I, C.c_uint, C.c_uint, C.c_uint, U, U]), ("XSelectInput", I, [P, U, C.c_long]),
                        ("XMapWindow", I, [P, U]), ("XNextEvent", I, [P, P])):
    f = getattr(X, name); f.restype, f.argtypes = res, args
class Key(C.Structure):
    _fields_ = [("type", I), ("serial", U), ("send", I), ("dpy", P), ("win", U), ("root", U), ("sub", U), ("time", U)] + [(n, I) for n in ("x", "y", "xr", "yr")] + [("state", C.c_uint), ("code", C.c_uint)]
d = X.XOpenDisplay(None); w = X.XCreateSimpleWindow(d, X.XDefaultRootWindow(d), 0, 0, 400, 300, 0, 0, 0)
table = {k: [X.XKeycodeToKeysym(d, k, i) for i in (0, 1)] for k in range(8, 256)}
X.XSelectInput(d, w, 1 | 1 << 21); X.XMapWindow(d, w)
out = open(sys.argv[1], "a", buffering=1); ev = C.create_string_buffer(256)
while True:
    X.XNextEvent(d, ev); e = C.cast(ev, C.POINTER(Key)).contents
    if e.type == 9: print("focus", file=out)
    if e.type == 2:
        s = table[e.code][e.state & 1]
        if not 0xffe1 <= s <= 0xffee: print(("ctrl+" if e.state & 4 else "") + (chr(s) if s < 256 else hex(s)), file=out)
'''


class Refuses(unittest.TestCase):
    """What a US keyboard does not have is left to wtype, before anything is sent (there is no display here)."""

    def test_exit_3(self):
        for args in (["type", "café"], ["key", "ctrl+XF86AudioPlay"], ["key", "Return", "hyper+a"]):
            self.assertEqual(subprocess.run([sys.executable, HELPER, *args], env={"PATH": os.environ["PATH"]}).returncode, 3, args)

    def test_usage(self):
        self.assertEqual(subprocess.run([sys.executable, HELPER, "type"], capture_output=True).returncode, 2)


@unittest.skipUnless(all(map(shutil.which, NEEDS)), "needs " + ", ".join(NEEDS))
class RealX11Window(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.td = tempfile.mkdtemp(prefix="oma-use-bg-keys.")
        cls.addClassCleanup(shutil.rmtree, cls.td, ignore_errors=True)
        cls.log, cfg, client, bg = (f"{cls.td}/{n}" for n in ("keys", "cfg", "client.py", "bg"))
        with open(client, "w") as fh:
            fh.write(CLIENT)
        with open(cfg, "w") as fh:
            fh.write(f"xwayland enable\nexec {sys.executable} {client} {cls.log}\n")
        env = {k: v for k, v in os.environ.items() if k not in ("WAYLAND_DISPLAY", "DISPLAY", "SWAYSOCK")}
        env |= {"XDG_RUNTIME_DIR": cls.td, "WLR_BACKENDS": "headless", "WLR_RENDERER": "pixman", "WLR_LIBINPUT_NO_DEVICES": "1"}
        sway = subprocess.Popen(["sway", "-c", cfg], env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        cls.addClassCleanup(lambda: (sway.terminate(), sway.wait(10)))
        if "focus" not in cls.said("focus", 15):
            raise unittest.SkipTest("sway did not show an X11 window here")
        names = os.listdir(cls.td)
        wl = next(n for n in names if n.startswith("wayland-") and not n.endswith(".lock"))
        sock = next(n for n in names if n.startswith("sway-ipc."))
        os.makedirs(bg)
        with open(f"{bg}/env", "w") as fh:
            fh.write(f"BG_WAYLAND_DISPLAY={wl}\nBG_SWAYSOCK={cls.td}/{sock}\nBG_RT_DIR={cls.td}\nBG_DISPLAY=\n")
        cls.env = env | {"OMA_USE_BG_STATE_DIR": bg, "OMA_USE_BG_RT_DIR": cls.td, "WAYLAND_DISPLAY": wl}

    @classmethod
    def said(cls, want, secs=5.0):
        """Every key the window has told so far, once `want` is among them or the time is up."""
        end, got = time.monotonic() + secs, ""
        while want not in got and time.monotonic() < end:
            time.sleep(0.03)
            if os.path.exists(cls.log):
                with open(cls.log) as fh:
                    got = fh.read().replace("\n", "")
        return got

    def bg(self, *args):
        open(self.log, "w").close()
        p = subprocess.run([f"{ROOT}/bin/oma-use-bg", *args], env=self.env, capture_output=True, text=True, timeout=60)
        self.assertEqual(p.returncode, 0, p.stderr)

    def test_every_character_and_chords(self):
        subprocess.run(["wtype", "zebra"], env=self.env, check=True)  # leaves its own table behind
        self.bg("type", "--", EVERY)
        self.assertEqual(self.said(EVERY), EVERY)
        self.bg("key", "ctrl+v", "Return", "ctrl+shift+a", "BackSpace")
        self.assertEqual(self.said("0xff08"), "ctrl+v0xff0dctrl+A0xff08")
        long = "Hello World 123 " * 40
        self.bg("type", "--enter", long)
        self.assertEqual(self.said("0xff0d", 20), long + "0xff0d")


if __name__ == "__main__":
    unittest.main()
