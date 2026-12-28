"""What a small machine depends on: nothing runs, stays loaded or starts that nobody uses."""
import isolate  # noqa: F401  (first: keeps logs out of ~/.local/state)

import json
import os
import random
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import zlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "lib"))
import oma_use_bg_ax as AX  # noqa: E402
import oma_used_factory as F  # noqa: E402
import oma_used_wayland as W  # noqa: E402

BGRX, RGBX = W.WL_SHM_FORMAT_XRGB8888, W.DRM_FORMAT_XBGR8888


def unpng(path: str) -> tuple[int, int, bytes]:
    with open(path, "rb") as fh:
        data = fh.read()
    w, h = int.from_bytes(data[16:20], "big"), int.from_bytes(data[20:24], "big")
    at, idat = 8, b""
    while at < len(data):
        n = int.from_bytes(data[at : at + 4], "big")
        assert zlib.crc32(data[at + 4 : at + 8 + n]) == int.from_bytes(data[at + 8 + n : at + 12 + n], "big")
        if data[at + 4 : at + 8] == b"IDAT":
            idat += data[at + 8 : at + 8 + n]
        at += 12 + n
    raw = zlib.decompress(idat)
    return w, h, b"".join(raw[y * (w * 3 + 1) + 1 : (y + 1) * (w * 3 + 1)] for y in range(h))


class Pixels(unittest.TestCase):
    def test_png_without_pillow(self) -> None:
        r = random.Random(1)
        for w, h, pad, fmt in ((1, 1, 0, BGRX), (7, 5, 12, BGRX), (7, 5, 0, RGBX), (64, 33, 64, RGBX)):
            stride = w * 4 + pad
            raw = r.randbytes(stride * h)
            want = b"".join(raw[p : p + 3] if fmt == RGBX else raw[p : p + 3][::-1] for y in range(h) for p in range(y * stride, y * stride + w * 4, 4))
            with tempfile.TemporaryDirectory() as td, mock.patch.dict(sys.modules, {"PIL": None}):
                res = W.save_raw_frame(raw, w, h, stride, fmt, f"{td}/o.png")
                self.assertEqual(unpng(f"{td}/o.png"), (w, h, want))
                self.assertEqual(res["bytes"], os.path.getsize(f"{td}/o.png"))

    def test_grims_picture(self) -> None:
        rgb = random.Random(2).randbytes(31 * 17 * 3)
        ring = W.WaylandCaptureRing("/nonexistent.sock")
        for head in (b"P6\n31 17\n255\n", b"P6 31 17 255 ", b"P6\n# a comment\n31 17\n255\n"):
            with mock.patch.object(W.subprocess, "run", return_value=mock.Mock(returncode=0, stdout=head + rgb)):
                buf, w, h, stride, fmt = ring._capture_grim_fallback()
            self.assertEqual((w, h, stride, fmt), (31, 17, 31 * 4, RGBX))
            self.assertEqual(bytes(buf), b"".join(rgb[i : i + 3] + b"\xff" for i in range(0, len(rgb), 3)))
        with mock.patch.object(W.subprocess, "run", return_value=mock.Mock(returncode=0, stdout=b"P6\n31 17\n255\n" + rgb[:-1])), self.assertRaises(RuntimeError):
            ring._capture_grim_fallback()


class Rest(unittest.TestCase):
    def setUp(self) -> None:
        td = tempfile.TemporaryDirectory(prefix="oma-lean-")
        self.addCleanup(td.cleanup)
        self.td = td.name
        self.ring = W.WaylandCaptureRing("/nonexistent.sock")
        self.raw = b"\x10\x20\x30\xff" * (64 * 48)
        self.ring._capture_ext_once = lambda monitor="", force_fresh=False: (self.raw, 64, 48, 256, BGRX, [], True)

    def test_an_idle_ring_lets_its_pixels_go_and_still_knows_the_picture(self) -> None:
        self.assertTrue(self.ring.capture()["changed"])
        self.assertFalse(self.ring.rest())  # somebody asked just now
        self.assertTrue(self.ring.rest(idle_s=0))
        self.assertFalse(any(f.raw for f in self.ring._ring))
        self.assertFalse(self.ring.rest(idle_s=0))  # nothing left to let go
        again = self.ring.capture(out_path=f"{self.td}/a.png")
        self.assertFalse(again["changed"])
        self.assertEqual(unpng(f"{self.td}/a.png")[:2], (64, 48))
        self.assertTrue(self.ring._ring[-1].raw)
        self.ring.rest(idle_s=0)
        self.raw = b"\xf0\x20\x30\xff" * (64 * 48)
        self.assertTrue(self.ring.capture()["changed"])

    def test_a_stream_ends_with_its_viewer(self) -> None:
        path = f"{self.td}/frames"
        self.assertTrue(self.ring.start_shm_stream(path)["ok"])
        self.addCleanup(self.ring.stop_shm_stream)
        code = (f"import sys,time; sys.path.insert(0, {os.path.join(ROOT, 'lib')!r}); import oma_used_wayland as W\n"
                f"r = W.ShmFrameReader({path!r}); r.read_latest() if hasattr(r, 'read_latest') else None; print('up', flush=True); time.sleep(60)")
        foreign = f"import mmap,time; f = open({path!r}, 'rb'); m = mmap.mmap(f.fileno(), 0, prot=mmap.PROT_READ); print('up', flush=True); time.sleep(60)"
        for src in (code, foreign):  # one that holds the lock, one that never heard of it
            p = subprocess.Popen([sys.executable, "-c", src], stdout=subprocess.PIPE)
            self.addCleanup(p.stdout.close)
            self.addCleanup(p.wait)
            self.addCleanup(p.kill)
            p.stdout.readline()
            for _ in range(4):
                self.assertFalse(self.ring.rest(idle_s=0, unwatched_s=0))
            self.assertIsNotNone(self.ring._shm_writer)
            p.kill()
            p.wait()
        self.ring.rest(idle_s=0, unwatched_s=0)
        self.assertIsNotNone(self.ring._shm_writer)  # once can be a viewer that opens it again
        self.assertTrue(self.ring.rest(idle_s=0, unwatched_s=0))
        self.assertIsNone(self.ring._shm_writer)
        self.assertFalse(os.path.exists(path))


class Swarm(unittest.TestCase):
    def setUp(self) -> None:
        self.go = threading.Event()
        self.addCleanup(self.go.set)
        self.m = F.FactoryManager(max_slots=8, bg_bin="false", job_runner=lambda s: (self.go.wait(20), {"ok": True, "status": "done", "summary": ""})[1])
        self.addCleanup(self.m.shutdown)
        self.free = 0
        self.m._mem_fn = lambda: self.free

    def ask(self, **kw) -> dict:
        return self.m.submit(goal="look", **kw)

    def test_the_first_always_starts_the_next_waits_for_memory(self) -> None:
        self.free = 100
        self.assertFalse(self.ask().get("queued"))
        r = self.ask()
        self.assertEqual((r["queued"], r["waiting_for"]), (True, "memory"))
        self.assertFalse(self.ask(force=True).get("queued"))
        self.free = 60_000
        self.m.tend(lambda *_: True)  # nobody ended, memory came free
        self.assertEqual((len(self.m._slots), len(self.m._queue)), (3, 0))

    def test_slots_that_just_opened_are_counted_before_they_take_their_memory(self) -> None:
        self.free = F.MEMORY_KEEP_MB + 2 * F.SLOT_PEAK_MB + F.SLOT_MB  # stays the same: the kernel does not see them yet
        got = [bool(self.ask().get("queued")) for _ in range(6)]
        self.assertEqual(got, [False, False, False, True, True, True])
        for s in self.m._slots.values():
            s.opened_at -= F.SLOT_WARMUP_S + 1
        self.free = F.MEMORY_KEEP_MB + F.SLOT_MB
        self.m.tend(lambda *_: True)
        self.assertEqual((len(self.m._slots), len(self.m._queue)), (4, 2))
        self.assertEqual(self.m.configure()["fits_in_memory"], 5)

    def test_reading_the_kernels_number(self) -> None:
        with tempfile.NamedTemporaryFile("w") as fh, mock.patch.dict(os.environ, {"OMA_USE_MEMINFO": fh.name}):
            self.assertIsNone(F.memory_available_mb())
            fh.write("MemTotal: 4000000 kB\nMemAvailable:    2048000 kB\n")
            fh.flush()
            self.assertEqual(F.memory_available_mb(), 2000)
        with mock.patch.dict(os.environ, {"OMA_USE_MEMINFO": "/nonexistent"}):
            self.assertIsNone(F.memory_available_mb())


class Flags(unittest.TestCase):
    def flags(self, *args: str, kb: int = 32_000_000, **env: str) -> list[str]:
        with tempfile.NamedTemporaryFile("w") as fh:
            fh.write(f"MemTotal:       {kb} kB\nMemFree: 1 kB\n")
            fh.flush()
            src = f"source <(sed -n '/^bg_low_mem()/,/^}}/p;/^bg_lean_flags()/,/^}}/p' {ROOT}/bin/oma-use-bg); bg_lean_flags \"$@\""
            return subprocess.run(["bash", "-euc", src, "_", *args], env={"PATH": os.environ["PATH"], "OMA_USE_MEMINFO": fh.name, **env},
                                  capture_output=True, text=True, check=True).stdout.split()

    def test_flags(self) -> None:
        ext = ["--disable-extensions", "--disable-component-extensions-with-background-pages"]
        small = ["--renderer-process-limit=2", "--disk-cache-size=33554432"]
        force = ["--force-renderer-accessibility"]
        self.assertEqual(self.flags("https://example.com"), ext)
        self.assertEqual(self.flags(kb=6 * 1024 * 1024), ext + small)
        self.assertEqual(self.flags(kb=6 * 1024 * 1024 + 1), ext)
        self.assertEqual(self.flags(OMA_USE_LOW_MEM="1"), ext + small)
        self.assertEqual(self.flags(kb=1000, OMA_USE_LOW_MEM="0"), ext)
        self.assertEqual(self.flags("--renderer-process-limit=5", "--disk-cache-size=1", kb=1000), ext)
        self.assertEqual(self.flags("--load-extension=/x"), [])
        self.assertEqual(self.flags(OMA_USE_BG_EXTENSIONS="1"), [])
        for args, env in (([], {"OMA_USE_BG_CDP": "0"}), (["--remote-debugging-pipe"], {}), ([], {"OMA_USE_BG_FORCE_A11Y": "1"})):  # nobody could switch it on later
            self.assertEqual(self.flags(*args, **env), force + ext)
        self.assertEqual(self.flags("--force-renderer-accessibility", OMA_USE_BG_CDP="0"), ext)


class Waking(unittest.TestCase):
    def test_who_is_woken(self) -> None:
        w, on = AX.Waker(), []
        cmd = {11: ["chromium", "--remote-debugging-port=0"], 12: ["foot"], 13: ["chromium", "--force-renderer-accessibility", "--remote-debugging-port=0"],
               os.getpid(): ["old", "--remote-debugging-port=0"]}

        def switch(port: int):
            on.append(port)
            if port == os.getpid():
                raise OSError("too old")
            return mock.Mock(gone=lambda: False)
        with mock.patch.multiple(AX, browser_args=cmd.get, process_port=lambda pid, args, timeout: pid, switch_on=switch):
            self.assertEqual(w.wake([11, 12, 13, os.getpid()]), [11])
            self.assertEqual(w.wake([11, 12, 13, os.getpid()]), [])  # neither again nor in vain
            self.assertEqual(on, [11, os.getpid()])
            self.assertTrue(w.awake and w.unreadable([os.getpid()]))
            w._on[11].gone = lambda: True  # crashed or started again
            self.assertEqual(w.wake([11]), [11])
            w.rest()
            self.assertFalse(w.awake or w.unreadable([os.getpid()]))

    def test_plain_http(self) -> None:
        class H(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def do_GET(self) -> None:
                body = json.dumps({"path": self.path, "ü": "ß"}, ensure_ascii=False).encode()
                self.send_response(200 if self.path != "/no" else 404)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *_: object) -> None:
                pass
        s = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.addCleanup(s.server_close)
        self.addCleanup(s.shutdown)
        threading.Thread(target=s.serve_forever, daemon=True).start()
        t = time.monotonic()
        self.assertEqual(AX.http_json(s.server_port, "/json"), {"path": "/json", "ü": "ß"})
        self.assertLess(time.monotonic() - t, 0.4)  # does not wait for the connection to close
        with self.assertRaises(OSError):
            AX.http_json(s.server_port, "/no")

    def test_the_daemon_starts_without_urllib_request(self) -> None:
        code = f"import sys; sys.path.insert(0, {ROOT + '/lib'!r}); import oma_used_factory, oma_used_wayland; print('urllib.request' in sys.modules)"
        self.assertEqual(subprocess.run([sys.executable, "-c", code], capture_output=True, text=True).stdout, "False\n")


if __name__ == "__main__":
    unittest.main()
