#!/usr/bin/env python3
"""A 4 GB machine at its worst: hidden displays held to 1.2 GB together, no swap. Needs sway, chromium, zenity and systemd --user.

    test/stress_low_memory.py [--part one|swarm] [--high MB] [--browser 'PATH FLAGS'] [path of another checkout to compare with]

One display with a browser, a GTK, a Qt and an X11 app takes 100 shots, reads and clicks. Then the swarm is asked for six
browsers at once. From --high on (900) the kernel slows every allocation down, which is harder than a real machine;
--high 1200 leaves only the hard limit. The swarm is told that this much is all there is. The kernel must not kill anything, every click must land, and nothing may be left behind. Runs about
two minutes, never on the real display. A graphics driver that keeps 400 MB for each program (seen with Apple GPUs)
does not fit: there the first part needs a higher limit.
"""
from __future__ import annotations

import argparse
import http.server
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import threading
import time

_p = argparse.ArgumentParser()
_p.add_argument("--part", choices=("one", "swarm", "both"), default="both")
_p.add_argument("--high", type=int, default=900)
_p.add_argument("--browser", default="chromium")
_p.add_argument("root", nargs="?", default=os.path.join(os.path.dirname(__file__), ".."))
ARGS = _p.parse_args()
ROOT = os.path.abspath(ARGS.root)
HIGH_MB, MAX_MB = ARGS.high, 1200
REST_OF_THE_MACHINE_MB = 4096 - 1500 - HIGH_MB  # so that the memory kept free and our limit are reached together
TAG = f"lowmem{os.getpid()}"
RT = f"/run/user/{os.getuid()}"
SLICE = f"omause{TAG}.slice"
PAGE = """<!doctype html><title>Clicks 0</title><body style="font:14px sans-serif"><button onclick="document.title='Clicks '+(++window.n)">Press me</button>
<script>window.n=0;window.keep=[];for(let i=0;i<600;i++){const p=document.createElement('p');p.innerHTML='<a href="#'+i+'">Link number '+i+'</a> '+'lorem ipsum dolor '.repeat(12);document.body.append(p)}
for(let i=0;i<12;i++){const c=document.createElement('canvas');c.width=c.height=700;const x=c.getContext('2d');x.fillStyle='hsl('+i*30+' 80% 60%)';x.fillRect(0,0,700,700);document.body.append(c)}
for(let i=0;i<40;i++)window.keep.push(new Float64Array(65536).fill(Math.random()));</script>"""
QML = 'import QtQuick\nimport QtQuick.Controls\nimport QtQuick.Window\nWindow { visible: true; width: 300; height: 200; title: "Qt here"; Button { text: "Qt button"; onClicked: text = "Qt pressed" } }\n'

failed: list[str] = []


def check(ok: object, what: str) -> None:
    print(("ok    " if ok else "FAIL  ") + what, flush=True)
    if not ok:
        failed.append(what)


def ctl(*a: str) -> str:
    return subprocess.run(["systemctl", "--user", *a], capture_output=True, text=True).stdout.strip()


class Fence:
    """Every unit of our displays goes into one slice with a hard limit."""

    def __enter__(self) -> "Fence":
        self.dirs = [f"{RT}/systemd/user/{SLICE}.d", f"{RT}/systemd/user/oma-use-bg-{TAG}-.service.d"]
        for d, text in zip(self.dirs, (f"[Slice]\nMemoryAccounting=yes\nMemoryHigh={HIGH_MB}M\nMemoryMax={MAX_MB}M\nMemorySwapMax=0\n", f"[Service]\nSlice={SLICE}\n")):
            os.makedirs(d)
            with open(f"{d}/x.conf", "w") as fh:
                fh.write(text)
        ctl("daemon-reload")
        ctl("start", SLICE)
        self.cg = "/sys/fs/cgroup" + ctl("show", "-p", "ControlGroup", "--value", SLICE)
        return self

    def __exit__(self, *_: object) -> None:
        for d in self.dirs:
            shutil.rmtree(d, ignore_errors=True)
        ctl("stop", SLICE)
        ctl("daemon-reload")

    def num(self, name: str) -> int:
        try:
            with open(f"{self.cg}/{name}") as fh:
                return int(fh.read()) // 2**20
        except (OSError, ValueError):
            return 0

    def stat(self, name: str, *keys: str) -> int:
        with open(f"{self.cg}/{name}") as fh:
            d = dict(line.split() for line in fh)
        return sum(int(d.get(k, 0)) for k in keys)

    def pids(self) -> list[int]:
        out = []
        for dp, _, _ in os.walk(self.cg):
            try:
                with open(f"{dp}/cgroup.procs") as fh:
                    out += [int(x) for x in fh]
            except OSError:
                pass
        return out


def main() -> int:
    # A name of ours in the temporary folder's place: what stays there is what we left
    tmp = tempfile.mkdtemp(prefix="oma-low-", dir=os.path.expanduser("~/.cache"))
    meminfo = f"{tmp}/meminfo"
    env = {k: v for k, v in os.environ.items() if not k.startswith(("OMA_", "HYPR", "SWAY")) and k not in ("DISPLAY", "WAYLAND_DISPLAY")}
    for d in ("state", "tmp", "out"):
        os.makedirs(f"{tmp}/{d}")
    env.update(XDG_STATE_HOME=f"{tmp}/state", TMPDIR=f"{tmp}/tmp", OMA_USE_MEMINFO=meminfo, PATH=f"{ROOT}/bin:/usr/bin:/bin")
    os.environ.clear()
    os.environ.update(env)
    sys.path.insert(0, f"{ROOT}/lib")
    import oma_used_factory as F

    def bg(s: str, *a: str, t: float = 60) -> subprocess.CompletedProcess[str]:
        try:
            return subprocess.run([f"{ROOT}/bin/oma-use", "bg", "--session", f"{TAG}-{s}", *a], capture_output=True, text=True, timeout=t)
        except subprocess.TimeoutExpired:
            return subprocess.CompletedProcess(a, 124, "", "timeout")

    class H(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.end_headers()
            self.wfile.write(PAGE.encode())

        def log_message(self, *_: object) -> None:
            pass
    web = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=web.serve_forever, daemon=True).start()

    def url(i: int) -> str:
        return f"http://{'abcdefgh'[i]}.localhost:{web.server_port}/"
    with open(f"{tmp}/a.qml", "w") as fh:
        fh.write(QML)
    daemon = None
    with Fence() as f:
        done = threading.Event()
        top = [0, 0]  # memory that cannot be dropped: all, and what the swarm phase reached

        def follow() -> None:
            while not done.is_set():
                used = f.num("memory.current") - (f.stat("memory.stat", "file") - f.stat("memory.stat", "shmem")) // 2**20  # with what drivers keep in the kernel
                top[0], top[1] = max(top[0], used), max(top[1], used)
                free = max(0, 4096 - REST_OF_THE_MACHINE_MB - used)
                with open(meminfo + ".new", "w") as fh:
                    fh.write(f"MemTotal: {4096 * 1024} kB\nMemAvailable: {free * 1024} kB\n")
                os.replace(meminfo + ".new", meminfo)
                done.wait(0.1)
        threading.Thread(target=follow, daemon=True).start()
        while not os.path.exists(meminfo):
            time.sleep(0.05)
        try:
            if ARGS.part != "swarm":
                print("-- one display, 100 rounds", flush=True)
                r = bg("one", "start")
                check(r.returncode == 0, "the display starts")
                print("      " + (bg("one", "status").stdout.strip().splitlines() or ["?"])[0], flush=True)
                r = bg("one", "run", "--wait", "--timeout", "30", "--", *shlex.split(ARGS.browser), url(0), url(1))
                check(r.returncode == 0, "chromium opens " + r.stderr.strip()[-200:])
                sock = f"{tmp}/used.sock"
                daemon = subprocess.Popen(["systemd-run", "--user", "--scope", "-q", f"--slice={SLICE}", sys.executable, f"{ROOT}/bin/oma-used", "serve", "--socket", sock])

                def rpc(method: str, **p: object) -> dict:
                    r = subprocess.run([sys.executable, f"{ROOT}/bin/oma-used", "rpc", method, "--params", json.dumps(p), "--socket", sock], capture_output=True, text=True, timeout=60)
                    try:
                        return json.loads(r.stdout)
                    except ValueError:
                        return {"ok": False, "error": (r.stdout + r.stderr)[-200:]}

                def clicks() -> int:
                    m = re.search(r"Clicks (\d+)", bg("one", "windows").stdout)
                    return int(m[1]) if m else -1
                time.sleep(2)
                shots = reads = hits = landed = 0
                slow = []
                before = clicks()
                for i in range(34):
                    t = time.monotonic()
                    shots += bool(rpc("capture", target=f"bg:{TAG}-one", out_path=f"{tmp}/out/s.png", force=True).get("ok")) if i % 2 else bg("one", "shot", "-o", f"{tmp}/out/t.png").returncode == 0
                    r = bg("one", "read")
                    reads += "Link number 1" in r.stdout
                    hits += bg("one", "click", "--name", "Press me").returncode == 0
                    slow.append(time.monotonic() - t)
                time.sleep(0.5)
                landed = clicks() - before
                slow.sort()
                print(f"      a round took {slow[17]:.2f} s (median), {slow[-1]:.2f} s at most", flush=True)
                check((shots, reads, hits, landed) == (34, 34, 34, 34), f"shots {shots}, reads {reads}, clicks sent {hits}, clicks the page saw {landed}, of 34 each")
                for name, cmd, title, button in (("GTK", ["zenity", "--question", "--text=hello", "--title=GTK here"], "GTK here", "Yes"),
                                                 ("X11", ["env", "GDK_BACKEND=x11", "zenity", "--question", "--text=hello", "--title=X11 here"], "X11 here", "Yes"),
                                                 ("Qt", ["env", "QT_LINUX_ACCESSIBILITY_ALWAYS_ON=1", "/usr/lib/qt6/bin/qml", f"{tmp}/a.qml"], "Qt here", "Qt button")):
                    r = bg("one", "run", "--wait", "--timeout", "30", "--", *cmd)
                    up = title in bg("one", "windows").stdout
                    time.sleep(1)
                    bg("one", "shot", "-o", f"{tmp}/out/{name}.png")
                    c = bg("one", "click", "--window", title, "--name", button)
                    time.sleep(1)
                    gone = title not in bg("one", "windows").stdout if name != "Qt" else "Qt pressed" in bg("one", "tree", "--window", title).stdout
                    check(up and gone and c.returncode == 0, f"{name} app opens and its button works {c.stderr.strip()[-160:]}")
                print(f"      held at most {top[0]} MB", flush=True)
                bg("one", "stop")
            if ARGS.part != "one":
                print("-- six browsers asked for at once", flush=True)
                time.sleep(1)
                top[1] = 0
                opened, again, peak, lock = [], [], [0, 0], threading.Lock()

                def work(slot: object) -> dict:
                    n = str(slot.slot_id)
                    with lock:
                        peak[0] += 1
                        peak[1] = max(peak)
                    try:
                        a = bg(n, "start")
                        b = bg(n, "run", "--wait", "--timeout", "30", "--", *shlex.split(ARGS.browser), url(len(opened) % 8))
                        time.sleep(4)
                        for tries in range(1, 4):  # as an agent would that is told to try again
                            r = bg(n, "read")
                            if "Link number 1" in r.stdout:
                                break
                            again.append((n, tries, r.stderr.strip()[-60:]))
                            time.sleep(1)
                        c = "Link number 1" in r.stdout or (r.stdout + r.stderr)[-300:] or "nothing"
                        opened.append((a.returncode, b.returncode, c))
                        slot._stop_event.wait(4)
                        bg(n, "stop")
                    finally:
                        with lock:
                            peak[0] -= 1
                    return {"ok": True, "status": "done", "summary": ""}
                m = F.FactoryManager(max_slots=6, bg_bin="false", job_runner=work)
                if hasattr(F, "memory_available_mb"):
                    m._mem_fn = F.memory_available_mb
                for i in range(6):
                    m.submit(goal=f"look {i}", reap_delay_s=0.1)
                end = time.monotonic() + 150
                while len(opened) < 6 and time.monotonic() < end:
                    time.sleep(1)
                    m.tend(lambda *_: True)
                check([x for x in opened if x == (0, 0, True)] == opened and len(opened) == 6, f"all six got their page: {opened}")
                print(f"      {peak[1]} at a time, held at most {top[1]} MB; reads that had to be repeated: {again}", flush=True)
                m.shutdown()
        finally:
            for s in ["one", *os.listdir(f"{tmp}/state/oma-use/bg/sessions")] if os.path.isdir(f"{tmp}/state/oma-use/bg/sessions") else ["one"]:
                bg(s.removeprefix(f"{TAG}-"), "stop")
            if daemon is not None:
                daemon.terminate()
                daemon.wait(10)
            kills = f.stat("memory.events", "oom_kill"), f.stat("memory.events.local", "oom_kill") if os.path.exists(f"{f.cg}/memory.events.local") else 0
            print(f"      memory.peak {f.num('memory.peak')} MB of {MAX_MB}, held back {f.stat('memory.events', 'high')} times, at the limit {f.stat('memory.events', 'max')} times", flush=True)
            check(kills[0] == 0, f"the kernel killed nothing ({kills[0]})")
            end = time.monotonic() + 8
            while f.pids() and time.monotonic() < end:
                time.sleep(0.2)
            check(not f.pids(), f"no process left ({len(f.pids())})")
            done.set()
            left = [os.path.join(dp, x) for dp, dn, fn in os.walk(f"{tmp}/tmp") for x in dn + fn]
            check(not left, f"no temporary file left {left[:4]}")
            prof = [dp for dp, dn, _ in os.walk(f"{tmp}/state") if "Default" in dn]
            check(not prof, f"no browser profile left {prof[:3]}")
            check(not [x for x in os.listdir(RT) if TAG in x], "no runtime folder left")
    web.shutdown()
    shutil.rmtree(tmp, ignore_errors=True)
    print("FAILED: " + "; ".join(failed) if failed else "PASSED")
    return bool(failed)


if __name__ == "__main__":
    sys.exit(main())
