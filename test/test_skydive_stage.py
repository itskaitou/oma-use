#!/usr/bin/env python3
"""Unit & integration tests for Slice 2 (Multi-Monitor N-Cursor Stage) and Slice 3 (Spatial Scopes, Arbiter, Router)."""
from __future__ import annotations

import isolate  # noqa: F401
import contextlib
import importlib.machinery
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

REPO = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
LIB = os.path.join(REPO, "lib")
if LIB not in sys.path:
    sys.path.insert(0, LIB)

from blank_page import BlankPage  # noqa: E402
import oma_used_hud as hud  # noqa: E402
import oma_used_skydive as sky  # noqa: E402


@contextlib.contextmanager
def _headless_page(test: unittest.TestCase, td: str, url: str, *flags: str):
    """Open url in an isolated headless Chromium (own profile, random port); yields (CdpPageClient, ws_url)."""
    import json
    import shutil
    import signal
    import subprocess
    import time
    import urllib.request
    import oma_use_cdp_live as cdp_live

    browser = shutil.which("chromium") or shutil.which("google-chrome")
    try:
        import PIL  # noqa: F401
    except ImportError:
        browser = None
    if not browser:
        test.skipTest("needs chromium and PIL")
    env = {k: v for k, v in os.environ.items() if k not in ("WAYLAND_DISPLAY", "DISPLAY")}
    # The browser ends with the test process even when that is killed: Chromium leaves the test's session and systemd scope,
    # so nothing else would ever stop it
    tied = ["setpriv", "--pdeathsig", "TERM"] if shutil.which("setpriv") else []
    proc = subprocess.Popen(
        [*tied, browser, "--headless=new", f"--user-data-dir={td}/prof", "--remote-debugging-port=0",
         "--no-first-run", "--window-size=900,700",
         # Without these a headless browser stops answering input after some 15 seconds
         "--disable-background-networking", "--disable-gpu-sandbox", "--disable-renderer-backgrounding", *flags, url],
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=env, start_new_session=True,
    )
    cdp = None
    try:
        ws = ""
        deadline = time.monotonic() + 15
        while not ws and time.monotonic() < deadline and proc.poll() is None:
            time.sleep(0.1)
            try:
                with open(f"{td}/prof/DevToolsActivePort", encoding="utf-8") as fh:
                    port = int(fh.readline())
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/json/list", timeout=1) as resp:
                    ws = next((t["webSocketDebuggerUrl"] for t in json.load(resp) if t["type"] == "page" and t["url"] == url), "")
            except (OSError, ValueError):
                pass
        if not ws:
            test.skipTest("headless chromium did not start")
        cdp = cdp_live.CdpPageClient(ws)
        cdp.connect()
        # The tab can report its URL while the initial blank document is still the live one
        while not cdp.eval_js(f"document.readyState === 'complete' && location.href === {json.dumps(url)}"):
            test.assertLess(time.monotonic(), deadline)
            time.sleep(0.05)
        yield cdp, ws
    finally:
        if cdp is not None:
            cdp.close()
        try:
            os.killpg(proc.pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
        proc.wait(timeout=10)


def _load_oma_used():
    path = os.path.join(REPO, "bin", "oma-used")
    loader = importlib.machinery.SourceFileLoader("oma_used_bin_skydive", path)
    spec = importlib.util.spec_from_loader("oma_used_bin_skydive", loader)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class TestMultiMonitorCursorStage(unittest.TestCase):
    def test_cursor_store_n_agents_ttl_and_hide(self) -> None:
        cs = hud.CursorStore(max_cursors=16)
        c1 = cs.update("fable", 400, 300, label="Fable", color="violet", action="move", ttl_ms=5000, now_mono=100.0)
        c2 = cs.update("neon", 3900, 500, label="Neon", action="point", ttl_ms=2000, now_mono=100.0)
        c3 = cs.update("opus-2", 800, 900, action="click", ttl_ms=5000, now_mono=100.0)
        self.assertEqual(c1["color"], "violet")
        self.assertEqual(c2["label"], "Neon")
        self.assertEqual(c3["label"], "opus-2")
        self.assertEqual(len(cs.list(now_mono=101.0)), 3)

        # After 2.5s, neon expires while fable & opus-2 stay active
        rem = cs.list(now_mono=102.5)
        self.assertEqual([c["agent_id"] for c in rem], ["fable", "opus-2"])

        # action='hide' removes single cursor
        res = cs.update("fable", 0, 0, action="hide", now_mono=102.5)
        self.assertTrue(res["hidden"])
        self.assertEqual([c["agent_id"] for c in cs.list(now_mono=102.5)], ["opus-2"])

        # hide() clears remaining
        self.assertEqual(cs.hide(), 1)
        self.assertEqual(cs.list(now_mono=102.5), [])

    def test_project_to_monitor_dual_34_inch(self) -> None:
        left = (0, 0, 3440, 1440)
        right = (3440, 0, 3440, 1440)
        lx, ly, in_l = hud.project_to_monitor(1200, 600, left)
        self.assertEqual((lx, ly, in_l), (1200, 600, True))
        _, _, in_r = hud.project_to_monitor(1200, 600, right)
        self.assertFalse(in_r)

        rx, ry, in_r2 = hud.project_to_monitor(4000, 700, right)
        self.assertEqual((rx, ry, in_r2), (560, 700, True))

    def test_fence_overlay_store(self) -> None:
        fs = hud.FenceOverlayStore()
        f = fs.set("agent-1", [0, 0, 1720, 1440], label="Left Half", color="cyan")
        self.assertEqual(f["box"], [0, 0, 1720, 1440])
        self.assertEqual(len(fs.list()), 1)
        self.assertEqual(fs.clear("agent-1"), 1)
        self.assertEqual(fs.list(), [])

    def test_live_guard_is_the_callers_not_the_daemons(self) -> None:
        """A daemon an agent started must still draw for the person, and one the person started must not draw for an agent."""
        mod = _load_oma_used()
        drawn: list[dict] = []
        made: list[dict] = []

        class FakeHud:
            def __init__(self, enabled=False, env=None):
                made.append(env)

            def show_annotation(self, ann, force_enable=True):
                drawn.append(ann)
                return True

            def update_cursor(self, cur, force_enable=True):
                return True

            def close(self):
                pass

        guarded = {"OMA_USE_NO_LIVE_LAUNCH": "1", "OMA_USE_ALLOW_LIVE_RUN": "", "WAYLAND_DISPLAY": ""}
        person = {"OMA_USE_NO_LIVE_LAUNCH": "", "OMA_USE_ALLOW_LIVE_RUN": "", "WAYLAND_DISPLAY": "wayland-t"}
        note = {"target": "live", "text": "hi", "id": "n"}
        cur = {"agent_id": "a", "x": 1, "y": 2}
        raw = ("import json,socket,sys; s=socket.socket(socket.AF_UNIX); s.connect(sys.argv[1]); "
               "s.sendall((json.dumps({'method':'annotate.show','params':{'target':'live','text':'raw'}})+chr(10)).encode()); "
               "print(s.makefile().readline())")
        for daemon_env in (guarded, person):
            with self.subTest(daemon=daemon_env), tempfile.TemporaryDirectory() as td, \
                    mock.patch.object(mod, "HudController", FakeHud), mock.patch.dict(os.environ, {**daemon_env, "XDG_RUNTIME_DIR": td}):
                sock = os.path.join(td, "u.sock")
                srv = mod.OmaUsedServer(sock)
                t = threading.Thread(target=srv.serve, daemon=True)
                t.start()
                payloads = {}
                for name, env in (("agent", guarded), ("person", person)):
                    with mock.patch.dict(os.environ, env):
                        payloads[name] = mod._caller_info(os.environ)
                try:
                    for _ in range(100):
                        if mod.rpc_call("ping", sock_path=sock, auto_start=False).get("ok"):
                            break
                        time.sleep(0.02)
                    for name, want in (("agent", False), ("person", True)):
                        for method, params in (("annotate.show", note), ("cursor.update", cur)):
                            res = srv.handle_request({"method": method, "params": params}, payloads[name])
                            self.assertEqual((res["ok"], res["rendered"]), (True, want), (name, method))
                        # Through the real client, and through one that says nothing about itself (judged by its environment)
                        for argv in ([os.path.join(REPO, "bin", "oma-used"), "rpc", "annotate.show", "--params", json.dumps(note), "--socket", sock],
                                     ["-c", raw, sock]):
                            out = subprocess.run([sys.executable, *argv], capture_output=True, text=True, timeout=20,
                                                 env={**os.environ, **(guarded if name == "agent" else person)})
                            self.assertEqual(json.loads(out.stdout)["rendered"], want, (name, argv[0], out.stderr))
                    self.assertEqual(made[-1]["WAYLAND_DISPLAY"], "wayland-t")
                finally:
                    srv.shutdown()
                    t.join(timeout=2)

    def test_oma_used_cursor_rpcs_headless(self) -> None:
        old = os.environ.get("OMA_USE_NO_LIVE_LAUNCH")
        os.environ["OMA_USE_NO_LIVE_LAUNCH"] = "1"
        try:
            mod = _load_oma_used()
            with tempfile.TemporaryDirectory() as td:
                srv = mod.OmaUsedServer(os.path.join(td, "test.sock"))
                r1 = srv.handle_request({
                    "method": "cursor.update",
                    "params": {"agent_id": "fable", "label": "Fable", "color": "violet", "x": 500, "y": 400, "action": "move"},
                })
                self.assertTrue(r1["ok"])
                self.assertEqual(r1["count"], 1)
                self.assertFalse(r1["rendered"])  # headless test guard respected

                r2 = srv.handle_request({
                    "method": "cursor.update",
                    "params": {"agent_id": "neon", "label": "Neon", "x": 4200, "y": 500, "action": "click"},
                })
                self.assertTrue(r2["ok"])
                self.assertEqual(r2["count"], 2)

                rl = srv.handle_request({"method": "cursor.list", "params": {}})
                self.assertEqual(rl["count"], 2)
                self.assertEqual({c["agent_id"] for c in rl["cursors"]}, {"fable", "neon"})

                rh = srv.handle_request({"method": "cursor.hide", "params": {"agent_id": "fable"}})
                self.assertEqual(rh["cleared"], 1)
                self.assertEqual(rh["count"], 1)

                rh_all = srv.handle_request({"method": "cursor.hide", "params": {}})
                self.assertEqual(rh_all["cleared"], 1)
                self.assertEqual(rh_all["count"], 0)
        finally:
            if old is None:
                os.environ.pop("OMA_USE_NO_LIVE_LAUNCH", None)
            else:
                os.environ["OMA_USE_NO_LIVE_LAUNCH"] = old


class TestSpatialScopesArbiterAndRouter(unittest.TestCase):
    def setUp(self) -> None:
        self.state = {
            "monitors": [
                {"name": "HDMI-A-1", "x": 3440, "y": 0, "width": 3440, "height": 1440, "focused": True},
                {"name": "HDMI-A-2", "x": 0, "y": 0, "width": 3440, "height": 1440, "focused": False},
            ],
            "windows": [
                {"address": "0xabc", "class": "brave-browser", "title": "UI Coloring Book - Brave", "at": [100, 40], "size": [1500, 1200]},
            ],
        }

    def test_spatial_fence_half_window_bg_and_full(self) -> None:
        sm = sky.ScopeManager()

        # Left half of non-focused monitor (HDMI-A-2: 0..1720)
        l_half = sm.parse_and_set("fable", "half:left", state=self.state)
        self.assertEqual(l_half["box"], [0, 0, 1720, 1440])
        self.assertTrue(sm.validate_point("fable", 500, 500, self.state)[0])
        ok_out, reason_out, _ = sm.validate_point("fable", 2500, 500, self.state)
        self.assertFalse(ok_out)
        self.assertIn("fence.out_of_bounds", reason_out)

        # Dynamic window fence tracks moved window automatically!
        sm.parse_and_set("neon", "window:coloring book", state=self.state)
        self.assertTrue(sm.validate_point("neon", 800, 600, self.state)[0])
        self.assertFalse(sm.validate_point("neon", 2000, 600, self.state)[0])
        moved_state = dict(self.state, windows=[{"address": "0xabc", "class": "brave-browser", "title": "UI Coloring Book - Brave", "at": [1800, 40], "size": [1500, 1200]}])
        self.assertFalse(sm.validate_point("neon", 800, 600, moved_state)[0])
        self.assertTrue(sm.validate_point("neon", 2200, 600, moved_state)[0])

        # bg scope denies live desktop clicks
        sm.parse_and_set("worker", "bg", state=self.state)
        ok_bg, r_bg, _ = sm.validate_point("worker", 100, 100, self.state)
        self.assertFalse(ok_bg)
        self.assertIn("scope.bg_only", r_bg)

        # full scope covers union of both 34" monitors (0..6880)
        l_full = sm.parse_and_set("copilot", "full", state=self.state)
        self.assertEqual(l_full["box"], [0, 0, 6880, 1440])
        self.assertTrue(sm.validate_point("copilot", 6000, 1000, self.state)[0])

    def test_arbiter_human_preemption_and_cursor_focus_restore(self) -> None:
        sm = sky.ScopeManager()
        sm.parse_and_set("fable", "half:left", state=self.state)
        arb = sky.LiveSeatArbiter(sm, human_guard_ms=500.0)

        # Recent human mouse activity within 500ms -> input.nack without clicking!
        clicked = []
        arb.record_human_activity(now_mono=100.0)
        nack = arb.execute_click_tx(
            agent_id="fable",
            x=400,
            y=400,
            action_fn=lambda: clicked.append(1),
            state_fn=lambda: self.state,
            now_mono=100.2,
        )
        self.assertFalse(nack["ok"])
        self.assertEqual(nack["error"], "input.nack")
        self.assertEqual(nack["reason"], "human_active")
        self.assertEqual(clicked, [])

        # After 500ms guard expires -> executes inside fence AND restores the user's cursor + TUI focus!
        restored_cur = []
        restored_win = []
        ok_tx = arb.execute_click_tx(
            agent_id="fable",
            x=400,
            y=400,
            action_fn=lambda: clicked.append("ok"),
            state_fn=lambda: self.state,
            cursor_probe_fn=lambda: (4100, 900),
            active_window_fn=lambda: "0xtui",
            restore_cursor_fn=lambda rx, ry: restored_cur.append((rx, ry)),
            restore_focus_fn=lambda addr: restored_win.append(addr),
            now_mono=100.8,
        )
        self.assertTrue(ok_tx["ok"])
        self.assertEqual(ok_tx["lane"], "live_seat")
        self.assertTrue(ok_tx["restored_cursor"])
        self.assertTrue(ok_tx["restored_focus"])
        self.assertEqual(restored_cur, [(4100, 900)])
        self.assertEqual(restored_win, ["0xtui"])

        # Out-of-bounds click rejected before touching pointer
        oob = arb.execute_click_tx(
            agent_id="fable",
            x=3000,
            y=400,
            action_fn=lambda: clicked.append("bad"),
            state_fn=lambda: self.state,
            now_mono=102.0,
        )
        self.assertFalse(oob["ok"])
        self.assertEqual(oob["error"], "fence.out_of_bounds")
        self.assertEqual(clicked, ["ok"])

    def test_lane_router_prefers_zero_seat_lanes_first(self) -> None:
        sm = sky.ScopeManager()
        sm.parse_and_set("bg-worker", "bg", state=self.state)
        sm.parse_and_set("live-worker", "half:left", state=self.state)
        self.assertEqual(sky.select_execution_lane({"kind": "media", "media_cmd": "pause"}, sm.get("live-worker")), "mpris")
        self.assertEqual(sky.select_execution_lane({"kind": "coloring_book"}, sm.get("live-worker")), "coloring_book")
        self.assertEqual(sky.select_execution_lane({"kind": "browser_cdp"}, sm.get("live-worker")), "cdp")
        self.assertEqual(sky.select_execution_lane({"kind": "click"}, sm.get("bg-worker")), "bg")
        self.assertEqual(sky.select_execution_lane({"kind": "click"}, sm.get("live-worker")), "live_seat")

    def test_oma_used_scope_show_me_back_to_bg_and_dry_run_act(self) -> None:
        old = os.environ.get("OMA_USE_NO_LIVE_LAUNCH")
        os.environ["OMA_USE_NO_LIVE_LAUNCH"] = "1"
        try:
            mod = _load_oma_used()
            with tempfile.TemporaryDirectory() as td:
                srv = mod.OmaUsedServer(os.path.join(td, "test.sock"))
                s1 = srv.handle_request({
                    "method": "scope.show_me",
                    "params": {"agent_id": "fable", "scope": "half:left", "state": self.state},
                })
                self.assertTrue(s1["ok"])
                self.assertTrue(s1["lease"]["is_live"])
                self.assertEqual(s1["lease"]["box"], [0, 0, 1720, 1440])

                # Inside fence dry-run click succeeds and updates cursor
                a_ok = srv.handle_request({
                    "method": "skydive.act",
                    "params": {"agent_id": "fable", "kind": "click", "x": 600, "y": 500, "dry_run": True, "state": self.state},
                })
                self.assertTrue(a_ok["ok"])
                self.assertEqual(a_ok["lane"], "live_seat")
                self.assertEqual(srv.handle_request({"method": "cursor.list", "params": {}})["count"], 1)

                # Outside fence rejected
                a_oob = srv.handle_request({
                    "method": "skydive.act",
                    "params": {"agent_id": "fable", "kind": "click", "x": 2800, "y": 500, "dry_run": True, "state": self.state},
                })
                self.assertFalse(a_oob["ok"])
                self.assertEqual(a_oob["error"], "fence.out_of_bounds")

                # Back to background clears fence + hides cursor
                b1 = srv.handle_request({"method": "scope.back_to_bg", "params": {"agent_id": "fable"}})
                self.assertTrue(b1["ok"])
                self.assertFalse(b1["lease"]["is_live"])
                self.assertEqual(srv.handle_request({"method": "cursor.list", "params": {}})["count"], 0)
        finally:
            if old is None:
                os.environ.pop("OMA_USE_NO_LIVE_LAUNCH", None)
            else:
                os.environ["OMA_USE_NO_LIVE_LAUNCH"] = old


class TestZeroSeatLiveCdp(unittest.TestCase):
    def test_find_live_cdp_tab_matches_zillow_across_dual_monitors(self) -> None:
        import oma_use_cdp_live as cdp_live

        state = {
            "monitors": [
                {"name": "HDMI-A-2", "x": 0, "y": 0, "width": 3440, "height": 1440, "focused": False, "activeWorkspace": {"id": 1}},
                {"name": "HDMI-A-1", "x": 3440, "y": 0, "width": 3440, "height": 1440, "focused": True, "activeWorkspace": {"id": 2}},
            ],
            "windows": [
                {"address": "0x1", "class": "brave-browser", "title": "Real Estate & Homes For Sale - Brave", "rect": [10, 36, 1700, 1394], "workspace": {"id": 1}},
                {"address": "0x2", "class": "brave-browser", "title": "Example (@example) / X - Brave", "rect": [5100, 36, 1000, 1394], "workspace": {"id": 2}},
            ],
        }
        tabs = [
            {"type": "page", "url": "https://x.com/example", "title": "Example (@example) / X", "webSocketDebuggerUrl": "ws://127.0.0.1:9222/devtools/page/x"},
            {"type": "page", "url": "https://www.zillow.com/homes/for_sale/", "title": "Real Estate & Homes For Sale", "webSocketDebuggerUrl": "ws://127.0.0.1:9222/devtools/page/z"},
        ]
        hit = cdp_live.find_live_cdp_tab(
            "Look at my Zillow screen and find more houses with a beach view",
            live_state=state,
            tabs=tabs,
        )
        self.assertIsNotNone(hit)
        assert hit is not None
        self.assertEqual(hit["ws_url"], "ws://127.0.0.1:9222/devtools/page/z")
        self.assertEqual(hit["screen_label"], "Left screen")
        self.assertEqual(hit["window_rect"], (10, 36, 1700, 1394))

    def test_run_live_cdp_goal_uses_own_overlay_cursor_and_zero_live_mouse(self) -> None:
        import oma_use_cdp_live as cdp_live

        rpc_calls: list[tuple[str, dict]] = []
        cdp_actions: list[tuple] = []

        class _FakeCdp(BlankPage):
            def call(self, method, params=None, timeout=None):
                return {"ok": True}

            def page_map(self):
                return {
                    "url": "https://www.zillow.com/homes/for_sale/",
                    "host": "www.zillow.com",
                    "title": "Zillow Playa Del Rey",
                    "vw": 1700,
                    "vh": 1300,
                    "chromeTop": 90,
                    "chromeLeft": 0,
                    "visible": [{"name": "More", "x": 850, "y": 130, "role": "btn"}],
                    "offscreen": [],
                }

            def screenshot_jpeg(self, max_width=1024, quality=70):
                return b"\xff\xd8\xff\xd9", 1700, 1300

            def dispatch_click(self, vx, vy, button="left", double=False):
                cdp_actions.append(("click", round(vx), round(vy)))

        class _FakeVlm:
            def __init__(self):
                self.n = 0

            def next_action(self, **kwargs):
                self.n += 1
                if self.n == 1:
                    # Match real FastVisionClient.next_action() flat dict return shape
                    return {"action": "click", "x": 850, "y": 130, "_vlm_ms": 120.0}
                return {"action": "done", "summary": "Filtered beach view homes"}

        tab_match = {
            "ws_url": "ws://127.0.0.1:9222/devtools/page/z",
            "url": "https://www.zillow.com/homes/for_sale/",
            "title": "Zillow Playa Del Rey",
            "window_rect": (10, 36, 1700, 1394),
            "screen_label": "Left screen",
        }
        res = cdp_live.run_live_cdp_goal(
            "Click More filters on Zillow",
            tab_match,
            rpc_fn=lambda m, p=None: (rpc_calls.append((m, dict(p or {}))), {"ok": True})[1],
            max_steps=4,
            vlm_client=_FakeVlm(),
            cdp_client=_FakeCdp(),
        )
        self.assertTrue(res["ok"])
        self.assertEqual(res["lane"], "live_cdp")
        self.assertEqual(cdp_actions, [("click", 850, 130)])
        methods = [m for m, _ in rpc_calls]
        self.assertIn("cursor.update", methods)
        self.assertIn("cursor.hide", methods)
        # Strictly ZERO live physical mouse input calls!
        self.assertNotIn("input.click", methods)
        self.assertNotIn("input.move", methods)

    def test_live_cua_vlm_client_prunes_images_strips_think_and_resolves_live_cfg(self) -> None:
        import json
        import oma_use_cdp_live as cdp_live
        import oma_use_runner as runner

        posted: list[dict] = []

        class _StubLiveVlm(cdp_live.LiveCuaVlmClient):
            def _post_chat(self, body):
                posted.append(json.loads(json.dumps(body)))
                n = len(posted)
                if n == 1:
                    txt = '<think>need to close modal</think>\n{"action":"click","x":500,"y":250,"why":"close"}'
                elif n == 2:
                    txt = '{"action":"back","why":"go back"}'
                else:
                    txt = '{"action":"done","summary":"ok"}'
                return {"choices": [{"message": {"content": txt}}]}, 42.5

        vlm = _StubLiveVlm("http://127.0.0.1:8199/v1", "holo-3.1-35b-a3b", reasoning_effort="none")
        a1 = vlm.next_action("Step 1", b"\xff\xd8\xff\xd9", 1000, 800)
        self.assertEqual(a1["action"], "click")
        self.assertEqual(a1["x"], 500)
        self.assertEqual(a1["y"], 200)
        self.assertEqual(posted[0]["chat_template_kwargs"], {"enable_thinking": False})

        a2 = vlm.next_action("Step 2", b"\xff\xd8\xff\xd9", 1000, 800)
        self.assertEqual(a2["action"], "back")

        a3 = vlm.next_action("Step 3", b"\xff\xd8\xff\xd9", 1000, 800)
        self.assertEqual(a3["action"], "done")
        self.assertNotIn("response_format", posted[2])
        self.assertEqual(len(posted[2]["messages"]), 2)
        u_txt = posted[2]["messages"][1]["content"][0]["text"]
        self.assertEqual(u_txt, "Step 3")

        # Config override resolution for live_vision_*
        cfg = runner.VLMConfig(
            base_url="http://192.0.2.10:8198/v1",
            model="qwen4-35b-a3b",
            fast_vision_url="http://192.0.2.10:8198/v1",
            fast_vision_model="qwen4-35b-a3b",
            live_vision_url="http://192.0.2.10:8199/v1",
            live_vision_model="holo-3.1-35b-a3b",
            live_reasoning_effort="low",
        )
        u, m, _, r = cdp_live._resolve_live_vlm_endpoint(cfg)
        self.assertEqual((u, m, r), ("http://192.0.2.10:8199/v1", "holo-3.1-35b-a3b", "low"))

    def test_live_session_recorder_captures_keyframes_trace_and_audio(self) -> None:
        import io
        import json
        import tempfile
        import oma_use_cdp_live as cdp_live
        import oma_use_recorder as rec_mod

        try:
            from PIL import Image
            buf = io.BytesIO()
            Image.new("RGB", (640, 400), (240, 245, 250)).save(buf, format="JPEG", quality=75)
            sample_jpg = buf.getvalue()
        except Exception:
            sample_jpg = b"\xff\xd8\xff\xd9"

        with tempfile.TemporaryDirectory() as td:
            rec = rec_mod.LiveSessionRecorder(root_dir=td, record_video=False, max_sessions=5)
            sdir = rec.start()
            self.assertTrue(os.path.isdir(sdir))
            self.assertTrue(os.path.islink(os.path.join(td, "latest")))
            wav_rel = rec.record_utterance(b"RIFFtest", transcript="go right one", asr_ms=210.5, rms=3200.0, route_kind="run")
            self.assertTrue(os.path.isfile(os.path.join(sdir, wav_rel)))

            class _FakeCdp(BlankPage):
                def call(self, m, p=None, timeout=None): return {"ok": True}
                def page_map(self):
                    return {"url": "https://example.com", "host": "example.com", "title": "Example", "vw": 640, "vh": 400, "chromeTop": 80, "chromeLeft": 0, "visible": [{"name": "Next", "x": 580, "y": 200, "role": "btn"}], "offscreen": []}
                def screenshot_jpeg(self, max_width=1024, quality=70): return sample_jpg, 640, 400
                def dispatch_click(self, vx, vy, button="left", double=False): pass

            class _FakeVlm:
                def __init__(self): self.n = 0
                def next_action(self, **kwargs):
                    self.n += 1
                    if self.n == 1:
                        return {"action": "click", "x": 580, "y": 200, "why": "next item", "_vlm_ms": 180.0, "_raw_vlm": '{"action":"click"}'}
                    return {"action": "done", "summary": "moved right once", "_vlm_ms": 150.0, "_raw_vlm": '{"action":"done"}'}

            res = cdp_live.run_live_cdp_goal(
                "go right one",
                {"ws_url": "ws://127.0.0.1:9222/p/1", "url": "https://example.com", "title": "Example", "window_rect": None},
                max_steps=4,
                vlm_client=_FakeVlm(),
                cdp_client=_FakeCdp(),
                recorder=rec,
            )
            self.assertTrue(res["ok"])
            summary = rec.stop()
            self.assertEqual(summary["runs"], 1)
            self.assertEqual(summary["steps"], 2)
            self.assertEqual(summary["utterances"], 1)
            self.assertTrue(os.path.isfile(os.path.join(sdir, "frames/run-01-step-01-raw.jpg")))
            self.assertTrue(os.path.isfile(os.path.join(sdir, "frames/run-01-step-01-click.jpg")))
            with open(os.path.join(sdir, "trace.jsonl"), encoding="utf-8") as fh:
                events = [json.loads(ln) for ln in fh if ln.strip()]
            kinds = [e["event"] for e in events]
            self.assertIn("session.start", kinds)
            self.assertIn("voice.utterance", kinds)
            self.assertIn("run.start", kinds)
            self.assertIn("run.step", kinds)
            self.assertIn("run.end", kinds)
            self.assertIn("session.end", kinds)

    def _run_guarded(self, decision, *, offscreen=(), located=(), cancel=None, vlm_error=None, cancel_on_wheel=None):
        """Drive one decision through run_live_cdp_goal; returns (result, cdp side effects, end_run kwargs)."""
        import oma_use_cdp_live as cdp_live
        import oma_use_runner as runner

        effects: list[str] = []
        ended: list[dict] = []
        self_paused = self._paused = []
        locs = list(located)

        class _FakeCdp(BlankPage):
            def page_map(self):
                return {"url": "https://example.com/p", "title": "Example", "vw": 640, "vh": 400, "visible": [], "offscreen": list(offscreen)}
            def screenshot_jpeg(self, max_width=1024, quality=70): return b"\xff\xd8\xff\xd9", 640, 400
            def locate_offscreen(self, el_id): return locs.pop(0) if len(locs) > 1 else (locs[0] if locs else None)
            def dispatch_wheel(self, *a):
                effects.append("wheel")
                if cancel_on_wheel is not None:
                    cancel_on_wheel.set()
            def dispatch_click(self, *a, **k): effects.append("click")

        class _FakeVlm:
            n = 0
            def next_action(self, **kwargs):
                self.n += 1
                if vlm_error is not None:
                    raise vlm_error
                if cancel is not None:
                    cancel.set()
                return dict(decision) if self.n == 1 else {"action": "done", "summary": "ok"}

        class _FakeRec:
            def begin_run(self, **k): return 1
            def record_step(self, **k): pass
            def end_run(self, **k): ended.append(k)
            def pause_video_sensitive(self, reason=""): self_paused.append(reason)

        # Pin the default policy so the machine's own policy file cannot change the outcome
        real_load = cdp_live.load_safety_policy
        cdp_live.load_safety_policy = runner.SafetyPolicy.default
        try:
            try:
                res = cdp_live.run_live_cdp_goal(
                    "do it", {"ws_url": "ws://127.0.0.1:1/p", "url": "https://example.com/p", "title": "Example"},
                    max_steps=2, vlm_client=_FakeVlm(), cdp_client=_FakeCdp(), recorder=_FakeRec(), cancel_event=cancel or cancel_on_wheel,
                )
            except RuntimeError:
                res = None
        finally:
            cdp_live.load_safety_policy = real_load
        self.assertEqual(len(ended), 1)
        return res, effects, ended[0]

    @staticmethod
    def _loc(label, in_view=False, role="button"):
        return {"cx": 100, "cy": 200 if in_view else 1500, "inView": in_view, "label": label, "role": role}

    def test_scroll_click_fails_closed_like_click(self) -> None:
        import oma_use_runner as runner

        guard = runner.SafetyGuard(policy=runner.SafetyPolicy.default())
        for name in ("Delete account", "Place order", "Publish", "Enter verification code", "More filters"):
            el = {"name": name, "role": "btn"}
            a = guard.check({"action": "click"}, target_element=el)
            b = guard.check({"action": "scroll_click", "id": 3}, target_element=el)
            self.assertEqual((a.allowed, a.category), (b.allowed, b.category), name)
            self.assertEqual(a.allowed, name == "More filters", name)

        act = {"action": "scroll_click", "id": 3}
        listed = [{"id": 3, "name": "Delete account", "dy": 1300, "role": "btn"}]
        benign = [{"id": 3, "name": "Show more", "dy": 1300, "role": "btn"}]
        cases = {
            "listed label": (listed, [self._loc("Delete account")]),
            "id now resolves to a different element": (benign, [self._loc("Delete account")]),
            "listed label only": (listed, [None]),
            "password field": (benign, [self._loc("", role="password")]),
        }
        for why, (off, locs) in cases.items():
            res, effects, end = self._run_guarded(act, offscreen=off, located=locs)
            self.assertEqual(res["status"], "blocked_safety", why)
            self.assertEqual(effects, [], why)  # refused before any scroll or click
            self.assertEqual(end["status"], "blocked_safety", why)

        for label, role, want in (("Place order", "button", ["safety_financial"]), ("", "password", ["safety_auth"]), ("Delete account", "button", [])):
            self._run_guarded(act, offscreen=benign, located=[self._loc(label, role=role)])
            self.assertEqual(self._paused, want, label)

        # Node relabelled while scrolling: may have scrolled, must never click
        res, effects, _ = self._run_guarded(act, offscreen=benign, located=[self._loc("Show more"), self._loc("Delete account", True)])
        self.assertEqual((res["status"], effects), ("blocked_safety", ["wheel"]))

        res, effects, end = self._run_guarded(act, offscreen=benign, located=[self._loc("Show more"), self._loc("Show more", True)])
        self.assertEqual((res["status"], effects, end["status"]), ("done", ["wheel", "click"], "done"))

    def test_recorder_end_run_gets_exact_early_return_status(self) -> None:
        import threading

        res, _, end = self._run_guarded({"action": "refuse", "reason": "not possible"})
        self.assertEqual((res["status"], end["status"], end["summary"]), ("cannot", "cannot", "Can't do that here: not possible"))

        # Cancelled while the VLM was thinking
        res, effects, end = self._run_guarded({"action": "click", "x": 5, "y": 5}, cancel=threading.Event())
        self.assertEqual((res["status"], end["status"], effects), ("preempted", "preempted", []))

        # Stopped while scroll_click is still scrolling towards its target: must not click
        res, effects, end = self._run_guarded(
            {"action": "scroll_click", "id": 3}, cancel_on_wheel=threading.Event(),
            offscreen=[{"id": 3, "name": "Show more", "dy": 1300, "role": "btn"}],
            located=[self._loc("Show more"), self._loc("Show more", True)],
        )
        self.assertEqual((res["status"], end["status"], effects), ("preempted", "preempted", ["wheel"]))

        # Cancelled at the top of the next step
        class _CancelOnThirdPoll(threading.Event):
            polls = 0
            def is_set(self):
                self.polls += 1
                return self.polls >= 3
        res, _, end = self._run_guarded({"action": "wait", "seconds": 0.5}, cancel=_CancelOnThirdPoll())
        self.assertEqual((res["status"], end["status"], len(res["steps"])), ("preempted", "preempted", 1))

        _, _, end = self._run_guarded({}, vlm_error=RuntimeError("vlm down"))
        self.assertEqual((end["status"], end["summary"]), ("error", "vlm down"))

    def test_hud_broken_pipe_closes_without_deadlock(self) -> None:
        import threading

        calls: list[str] = []

        class _BrokenStdin:
            def write(self, _): raise BrokenPipeError
            def flush(self): pass

        class _Proc:
            stdin = _BrokenStdin()
            def poll(self): return None
            def terminate(self): calls.append("terminate")
            def wait(self, timeout=None): return 0
            def kill(self): calls.append("kill")

        ctl = hud.HudController(enabled=True)
        ctl._proc = _Proc()
        out: list[bool] = []
        t = threading.Thread(target=lambda: out.append(ctl.show_ripple(1, 1)), daemon=True)
        t.start()
        t.join(3.0)
        self.assertFalse(t.is_alive(), "HudController._send deadlocked on a broken pipe")
        self.assertEqual((out, calls, ctl._proc), ([False], ["terminate"], None))
        ctl.close()  # lock was released and close() stays idempotent

    def test_mask_secret_pixels_scales_and_fails_closed(self) -> None:
        import io
        import oma_use_cdp_live as cdp_live

        try:
            from PIL import Image
        except ImportError:
            self.skipTest("PIL not installed")
        buf = io.BytesIO()
        Image.new("RGB", (500, 400), (255, 255, 255)).save(buf, format="JPEG")
        white = buf.getvalue()
        # Viewport is 1000x800, image is half that size
        im = Image.open(io.BytesIO(cdp_live._mask_secret_pixels(white, [[200, 100, 300, 40]], 1000, 800))).convert("L")
        self.assertLess(max(im.crop((100, 50, 250, 70)).getdata()), 60)
        self.assertGreater(min(im.crop((0, 0, 500, 40)).getdata()), 230)
        self.assertGreater(min(im.crop((270, 40, 500, 400)).getdata()), 230)

        self.assertEqual(cdp_live._mask_secret_pixels(white, [], 1000, 800), white)
        blank = cdp_live._WITHHELD_FRAME
        self.assertEqual(Image.open(io.BytesIO(blank)).size, (64, 64))
        self.assertEqual(cdp_live._mask_secret_pixels(white, None, 1000, 800), blank)
        self.assertEqual(cdp_live._mask_secret_pixels(b"not a jpeg", [[1, 1, 5, 5]], 1000, 800), blank)

    def test_secret_fields_never_reach_prompt_trace_or_frames_in_real_browser(self) -> None:
        import html
        import io
        import json
        import oma_use_cdp_live as cdp_live
        import oma_use_recorder as rec_mod

        try:
            from PIL import Image
        except ImportError:
            self.skipTest("PIL not installed")

        st = "position:absolute;left:20px;width:300px;height:40px;background:#fff;border:0;"
        frame = f"<body style='margin:0'><input type=password value=FrameSecret5 style='{st}top:0'>"
        page = f"""<!doctype html><title>Login EchoSecret1</title><body style="margin:0;background:#fff;height:4000px">
          <input type=password value=EchoSecret1 style="{st}top:20px">
          <input id=shown type=password value=ShownSecret2 style="{st}top:80px">
          <input autocomplete="section-a cc-number" value=4111222233334444 style="{st}top:140px">
          <input autocomplete=one-time-code value=OtpSecret4 style="{st}top:200px">
          <iframe srcdoc="{html.escape(frame)}" style="position:absolute;left:0;top:260px;width:400px;height:50px;border:0"></iframe>
          <div id=host style="position:absolute;left:0;top:320px"></div>
          <input value=PlainSearchText style="{st}top:400px">
          <p style="position:absolute;top:460px">You typed EchoSecret1 here</p>
          <input type=password value=OffSecret7 style="{st}top:3000px">
          <script>host.attachShadow({{mode:'open'}}).innerHTML =
            '<input type=password value=ShadowSecret6 style="{st}top:0">';</script>"""
        secrets = ("EchoSecret1", "ShownSecret2", "4111222233334444", "OtpSecret4", "FrameSecret5", "ShadowSecret6", "OffSecret7")

        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
            path = os.path.join(td, "p.html")
            with open(path, "w", encoding="utf-8") as fh:
                fh.write(page)
            with _headless_page(self, td, f"file://{path}") as (cdp, ws):
                cdp.eval_js("document.documentElement.setAttribute('data-oma-watched', '1')")  # as if loaded while connected
                cdp.page_map()
                cdp.eval_js("shown.type = 'text'")  # "show password" toggle: must stay secret

                sent: list[tuple[str, bytes]] = []

                class _Vlm:
                    def next_action(self, **k):
                        sent.append((k["prompt_text"], k["image_bytes"]))
                        return {"action": "done", "summary": "ok"}

                pmap = cdp.page_map()
                raw, _, _ = cdp.screenshot_jpeg()
                rec = rec_mod.LiveSessionRecorder(root_dir=os.path.join(td, "rec"), record_video=False)
                sdir = rec.start()
                res = cdp_live.run_live_cdp_goal(
                    "look", {"ws_url": ws, "url": "file:///p.html", "title": "T"},
                    max_steps=1, vlm_client=_Vlm(), cdp_client=cdp, recorder=rec,
                )
                rec.stop()
                off_id = next(o["id"] for o in pmap["offscreen"] if o["role"] == "password")
                located = cdp.locate_offscreen(off_id)

            self.assertTrue(res["ok"])
            with open(os.path.join(sdir, "trace.jsonl"), encoding="utf-8") as fh:
                trace = fh.read()
            prompt, vlm_img = sent[0]
            for where, text in {"page_map": json.dumps(pmap), "prompt": prompt, "trace": trace, "locate": json.dumps(located)}.items():
                for secret in secrets:
                    self.assertNotIn(secret, text, where)
            self.assertIn("[pw]password", prompt)
            self.assertIn("sensitive input", prompt)
            self.assertIn("PlainSearchText", prompt)  # ordinary fields keep their value
            self.assertIn("You typed [hidden] here", pmap["excerpt"])
            self.assertEqual((located["label"], located["role"]), ("password", "password"))
            self.assertEqual(sorted(round(r[1]) for r in pmap["pwRects"]), [20, 80, 140, 200, 260, 320])

            def brightest(img: bytes, top: int, left: int = 20) -> int:
                im = Image.open(io.BytesIO(img)).convert("L")
                fx, fy = im.width / pmap["vw"], im.height / pmap["vh"]
                return max(im.crop((int(left * fx) + 1, int(top * fy) + 1, int((left + 300) * fx) - 1, int((top + 40) * fy) - 1)).getdata())

            frames = {"vlm": vlm_img}
            for kind in ("raw", "click"):
                with open(os.path.join(sdir, f"frames/run-01-step-01-{kind}.jpg"), "rb") as fh:
                    frames[kind] = fh.read()
            self.assertEqual(frames["raw"], vlm_img)
            for top in (20, 80, 140, 200, 260, 320):
                self.assertGreater(brightest(raw, top), 200)  # control: readable before masking
                for name, img in frames.items():
                    if name == "click" and top == 20:
                        continue  # the recorder's own banner text overlaps this box
                    self.assertLess(brightest(img, top), 60, (name, top))
            self.assertGreater(brightest(vlm_img, 400), 200)

    @staticmethod
    @contextlib.contextmanager
    def _fake_wf_recorder(td):
        """Put a stand-in wf-recorder first on PATH; never touches a real screen."""
        from unittest import mock
        import oma_use_recorder as rec_mod

        bindir = os.path.join(td, "bin")
        os.makedirs(bindir)
        exe = os.path.join(bindir, "wf-recorder")
        with open(exe, "w", encoding="utf-8") as fh:
            fh.write(f"""#!{sys.executable}
import signal, sys, time
out = sys.argv[sys.argv.index("-f") + 1]
signal.signal(signal.SIGINT, lambda *a: (open(out, "a").write("finalized"), sys.exit(0)))
open(out, "w").write("rec ")
while True: time.sleep(0.05)
""")
        os.chmod(exe, 0o755)
        with mock.patch.dict(os.environ, {"PATH": bindir + os.pathsep + os.environ["PATH"]}), \
                mock.patch.object(rec_mod, "_pick_record_monitor", lambda: ""):
            yield

    @staticmethod
    def _started_recorder(td):
        import time
        import oma_use_recorder as rec_mod

        rec = rec_mod.LiveSessionRecorder(root_dir=os.path.join(td, "rec"), record_video=True)
        rec.start()
        deadline = time.monotonic() + 5
        while not (os.path.exists(rec.video_path) and os.path.getsize(rec.video_path)) and time.monotonic() < deadline:
            time.sleep(0.02)
        return rec

    @staticmethod
    def _trace(rec):
        import json

        with open(rec.trace_path, encoding="utf-8") as fh:
            return [json.loads(ln) for ln in fh]

    def test_changed_lines_names_the_change_and_ignores_clocks(self) -> None:
        import oma_use_cdp_live as L

        before = ["Guests", "Adults - 2 +", "Offer ends in 09:41"]
        ticking = {L._line_kind("Offer ends in 09:40")}
        after = ["Guests", "Adults - 3 +", "Offer ends in 09:40"]
        self.assertEqual(L._describe_change(L._changed_lines(before, after, ticking)), '"Adults - 2 +" became "Adults - 3 +"')
        self.assertEqual(L._changed_lines(before, before[:2] + after[2:], ticking), [])
        self.assertEqual(L._describe_change(L._changed_lines(["Sort"], ["Sort", "Newest", "Price"], set())), 'now shows "Newest", "Price"')
        self.assertEqual(L._describe_change(L._changed_lines(["a", "\0x1"], ["a", "\0x2"], set())), "the picture changed")
        self.assertEqual(L._changed_lines(None, after, set()), [])  # unknown is not a change

    def test_tool_call_markup_is_read_as_an_action(self) -> None:
        # Real reply that ended a run with "LiveCuaVLM returned non-JSON"
        import oma_use_cdp_live as L

        reply = ("<tool_call>\n<function=click>\n<parameter=x>\n500\n</parameter>\n<parameter=y>\n250\n</parameter>\n"
                 "<parameter=why>\nOpen filters panel\n</parameter>\n</function>\n</tool_call>")
        chats = []

        def _chat(client, body):
            chats.append(body)
            return {"choices": [{"message": {"content": reply}}]}, 1.0

        vlm = L.LiveCuaVlmClient("http://127.0.0.1:9", "m")
        with mock.patch.object(L.LiveCuaVlmClient, "_post_chat", _chat):
            act = vlm.next_action("Goal: x", b"jpg", 1000, 800)
        self.assertEqual((act["action"], act["x"], act["y"], act["why"], len(chats)), ("click", 500, 200, "Open filters panel", 1))
        typed = L._parse_tool_call("<function=click_type><parameter=text>2027</parameter><parameter=submit>false</parameter></function>")
        self.assertEqual(typed, {"action": "click_type", "text": "2027", "submit": False})
        self.assertIsNone(L._parse_tool_call("no action here"))

    def _stepper_run(self, goal, needed, answers=None, page=None):
        """Real headless browser + the real client, with a scripted model that never stops pressing +."""
        import http.server
        import json
        import threading
        from unittest import mock
        import oma_use_cdp_live as L

        html = page or """<!doctype html><title>Stay</title><body style="margin:0"><h1>Guests</h1>
            <p>Adults <b id=n>2</b></p><p id=t>0 s</p><button style="position:absolute;left:300px;top:300px;width:80px;height:40px"
            onclick="n.textContent=+n.textContent+1">+</button><script>let k=0;setInterval(()=>t.textContent=(++k)+' s',30)</script>"""

        class _H(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.end_headers()
                self.wfile.write(html.encode())

            def log_message(self, *a):
                pass

        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _H)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        asked, prompts = [], []
        script = list(answers or [])

        def _chat(client, body):
            content = body["messages"][-1]["content"]
            if isinstance(content, str):
                asked.append(content)
                if isinstance(needed, Exception):
                    raise needed
                out = {"needed": needed}
            else:
                prompts.append(content[0]["text"])
                time.sleep(0.12)  # a model takes time: long enough to see the clock tick
                x, y = client._test_xy
                out = script.pop(0) if script else {"action": "click", "x": x, "y": y, "why": "press +"}
            return {"choices": [{"message": {"content": json.dumps(out)}}]}, 1.0

        url = f"http://127.0.0.1:{srv.server_port}/"
        clean_env = {k: v for k, v in os.environ.items() if k != "HYPRLAND_INSTANCE_SIGNATURE"}
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td, \
                mock.patch.dict(os.environ, clean_env, clear=True), _headless_page(self, td, url) as (cdp, ws):
            xy = (round(340 * 1000 / cdp.eval_js("innerWidth")), round(320 * 1000 / cdp.eval_js("innerHeight")))
            with mock.patch.object(L.LiveCuaVlmClient, "_post_chat", _chat), \
                    mock.patch.object(L.LiveCuaVlmClient, "_test_xy", xy, create=True):
                res = L.run_live_cdp_goal(goal, {"ws_url": ws, "url": url, "title": "Stay"}, max_steps=5,
                                          live_vlm_url="http://127.0.0.1:9", live_vlm_model="m", live_reasoning_effort="none")
            value = cdp.eval_js("document.getElementById('n').textContent")
        return res, value, prompts, asked

    def test_dead_button_is_still_reported_beside_a_clock_in_real_browser(self) -> None:
        dead = """<!doctype html><title>Stay</title><body style="margin:0"><b id=n>2</b><p id=t>0 s</p>
            <button style="position:absolute;left:300px;top:300px;width:80px;height:40px">+</button>
            <script>let k=0;setInterval(()=>t.textContent=(++k)+' s',30)</script>"""
        res, _, prompts, asked = self._stepper_run("add one more adult", 1, page=dead)
        self.assertFalse(res["steps"][0]["result"]["changed"])
        self.assertNotIn("changed:", prompts[1])
        self.assertIn("PrevResult: clicked + -> NO_CHANGE", prompts[-1])
        self.assertEqual(asked, [])

    def test_ticked_box_scrolled_out_of_view_keeps_its_mark(self) -> None:
        # Real case: Cedar was ticked, scrolled away, listed without its state, and unticked again
        boxes = "".join(f"<label style='display:block;height:90px'><input type=checkbox {'checked' if i == 0 else ''}>Brand{i}</label>" for i in range(40))
        page = f"<!doctype html><title>Stay</title><b id=n>2</b><p>Brands</p>{boxes}"
        _, _, prompts, _ = self._stepper_run("x", 99, page=page, answers=[
            {"action": "scroll", "direction": "down", "notches": 12}, {"action": "done", "summary": "ok"}])
        self.assertIn("[chk:on]Brand0(", prompts[0])
        self.assertRegex(prompts[1], r"Offscreen: .*\]\[chk:on\]Brand0\b")

    def test_wf_recorder_command_and_environment(self) -> None:
        # Real wf-recorder: "-a DEVICE" as two words records the default mic, and without -D a still screen
        # never answers SIGINT, so stopping took 6 s and killed the file.
        import json
        from unittest import mock
        import oma_use_recorder as rec_mod

        with tempfile.TemporaryDirectory() as td, self._fake_wf_recorder(td):
            exe = os.path.join(td, "bin", "wf-recorder")
            with open(exe, encoding="utf-8") as fh:
                code = fh.read()
            with open(exe, "w", encoding="utf-8") as fh:
                fh.write(code.replace('open(out, "w").write("rec ")',
                                      'import json, os; open(out + ".tmp", "w").write(json.dumps([sys.argv, os.environ.get("WAYLAND_DISPLAY")])); os.rename(out + ".tmp", out)'))
            open(os.path.join(td, "wayland-1"), "w").close()
            for inherited, want in (("", "wayland-1"), ("wayland-7", "wayland-7")):
                with self.subTest(inherited), mock.patch.dict(os.environ, {"XDG_RUNTIME_DIR": td, "WAYLAND_DISPLAY": inherited}):
                    rec = rec_mod.LiveSessionRecorder(root_dir=os.path.join(td, "rec" + inherited), mic_device="my_mic", record_video=True)
                    rec.start()
                    self.addCleanup(rec.stop)
                    end = time.monotonic() + 5
                    while not os.path.exists(rec.video_path) and time.monotonic() < end:
                        time.sleep(0.02)
                    with open(rec.video_path, encoding="utf-8") as fh:
                        argv, display = json.load(fh)
                    self.assertIn("--audio=my_mic", argv)
                    self.assertIn("-D", argv)
                    self.assertEqual(display, want)
                    rec.stop()

    def test_pause_video_sensitive_stops_only_the_video(self) -> None:
        with tempfile.TemporaryDirectory() as td, self._fake_wf_recorder(td):
            rec = self._started_recorder(td)
            proc = rec._video_proc
            self.assertIsNone(proc.poll())
            self.assertTrue(rec.pause_video_sensitive(reason="secret_field_visible"))
            self.assertEqual(proc.returncode, 0)  # SIGINT let it finalize the file
            self.assertFalse(rec.pause_video_sensitive(reason="again"))
            rec.record_utterance(b"RIFFtest", transcript="still here")
            rec.record_step(run_id=1, step=1, url="u", vw=10, vh=10, prompt_text="p", raw_vlm="", action={"action": "wait"}, img_bytes=b"x")
            summary = rec.stop()
            with open(rec.video_path, encoding="utf-8") as fh:
                self.assertEqual(fh.read(), "rec finalized")
            events = self._trace(rec)
            stops = [e for e in events if e["event"] == "video.stopped_sensitive"]
            self.assertEqual([(e["reason"], e["stopped"]) for e in stops], [("secret_field_visible", True)])
            self.assertEqual([e["event"] for e in events][-3:], ["voice.utterance", "run.step", "session.end"])
            self.assertEqual(summary["video_stopped_sensitive"], "secret_field_visible")

    def test_drawer_scroll_and_cross_origin_frame_masking_in_real_browser(self) -> None:
        import http.server
        import io
        import re
        import threading
        from unittest import mock
        import oma_use_cdp_live as cdp_live

        try:
            from PIL import Image
        except ImportError:
            self.skipTest("PIL not installed")

        main = """<!doctype html><title>Shop</title><body style="margin:0;height:3000px">
          <iframe id=a src="http://localhost:PORT/card-entry" style="position:absolute;left:20px;top:100px;width:300px;height:60px;border:0"></iframe>
          <iframe id=b src="http://localhost:PORT/widget" style="position:absolute;left:20px;top:200px;width:300px;height:60px;border:0"></iframe>
          <iframe id=c src="http://localhost:PORT/card-ping" style="position:absolute;left:20px;top:300px;width:1px;height:1px;border:0"></iframe>
          <div style="position:fixed;left:500px;top:50px;width:300px;height:400px;overflow-y:auto;background:#eee" aria-label="Filters">
            <div style="height:2000px;position:relative">
              <button style="position:absolute;top:10px">Top option</button>
              <button style="position:absolute;top:1500px" onclick="hits.push('buried')">Buried option</button></div></div>
          <div style="position:absolute;left:20px;top:1600px;width:300px;height:300px;overflow-y:scroll">
            <div style="height:1500px;position:relative"><button style="position:absolute;top:1200px" onclick="hits.push('deep')">Deep option</button></div></div>
          <script>var hits = [];</script>"""

        class _H(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                body = main.replace("PORT", str(self.server.server_port)) if self.path in ("/shop", "/login") else "<body style='background:#fff'>4111"
                self.send_response(200)
                self.send_header("Content-Type", "text/html")
                self.end_headers()
                self.wfile.write(body.encode())
            def log_message(self, *a): pass

        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _H)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        base = f"http://127.0.0.1:{srv.server_port}"

        # No Hyprland signature: the run must not reach the real compositor
        clean_env = {k: v for k, v in os.environ.items() if k != "HYPRLAND_INSTANCE_SIGNATURE"}
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td, \
                mock.patch.dict(os.environ, clean_env, clear=True), self._fake_wf_recorder(td), \
                _headless_page(self, td, base + "/shop") as (cdp, ws):
            pmap = cdp.page_map()
            self.assertEqual(len(pmap["scrollables"]), 1)
            pane = pmap["scrollables"][0]
            self.assertEqual((pane["name"], pane["scrollTop"], pane["maxScrollTop"]), ("Filters", 0, 1600))
            self.assertTrue(500 < pane["x"] < 800 and 50 < pane["y"] < 450)
            self.assertIn("Top option", [v["name"] for v in pmap["visible"]])
            self.assertIn("Buried option", [o["name"] for o in pmap["offscreen"]])
            # Card frame only: not the plain widget, not the 1px helper
            self.assertEqual([[round(v) for v in b] for b in pmap["pwRects"]], [[20, 100, 300, 60]])

            seen: list[tuple[str, bytes, int, str]] = []

            class _Vlm:
                def next_action(self, **k):
                    text = k["prompt_text"]
                    seen.append((text, k["image_bytes"], cdp.eval_js("scrollY"), cdp.eval_js("hits.join()")))
                    n = len(seen)
                    if n == 1:
                        return {"action": "scroll", "direction": "down", "x": pane["x"], "y": pane["y"], "notches": 2}
                    if n in (2, 3):
                        name = "Buried" if n == 2 else "Deep"
                        return {"action": "scroll_click", "id": int(re.search(rf"\[(\d+)\]{name} option", text).group(1))}
                    return {"action": "done", "summary": "ok"}

            rec = self._started_recorder(td)
            res = cdp_live.run_live_cdp_goal(
                "pick", {"ws_url": ws, "url": base + "/shop", "title": "Shop"}, max_steps=5, vlm_client=_Vlm(), recorder=rec,
            )
            rec.stop()
            self.assertEqual((res["status"], len(res["steps"])), ("done", 3))
            self.assertRegex(seen[0][0], r"Scrollables: Filters\(\d+,\d+\) 0/1600")
            self.assertRegex(seen[1][0], r"PrevResult: scrolled down 240 px\n")
            self.assertNotIn(" 0/1600", seen[1][0])
            self.assertEqual(seen[2][2:], (0, "buried"))  # drawer scrolled, page did not
            self.assertEqual(seen[3][3], "buried,deep")  # page first, then the pane inside it
            self.assertGreater(seen[3][2], 0)

            im = Image.open(io.BytesIO(seen[0][1])).convert("L")
            fx, fy = im.width / pmap["vw"], im.height / pmap["vh"]
            card = im.crop((int(22 * fx), int(102 * fy), int(318 * fx), int(158 * fy)))
            widget = im.crop((int(22 * fx), int(202 * fy), int(318 * fx), int(258 * fy)))
            self.assertLess(max(card.getdata()), 60)
            self.assertGreater(max(widget.getdata()), 200)
            with open(os.path.join(rec.session_dir, "frames/run-01-step-01-raw.jpg"), "rb") as fh:
                self.assertEqual(fh.read(), seen[0][1])

            events = [e["event"] for e in self._trace(rec)]
            self.assertEqual(events.count("video.stopped_sensitive"), 1)
            self.assertLess(events.index("video.stopped_sensitive"), events.index("run.step"))

            # On a sign-in page every visible cross-origin frame is covered
            cdp.dispatch_navigate(base + "/login")
            for _ in range(60):
                rects = cdp.secret_rects() or []
                if len(rects) == 2:
                    break
            self.assertEqual([round(b[1]) for b in rects], [100, 200])

    def test_secret_field_inside_unnamed_cross_origin_frame_in_real_browser(self) -> None:
        import http.server
        import threading

        card = "<input autocomplete=cc-number value=4111111111111111>"
        frame = "<iframe src='http://%s:PORT/%s' style='position:absolute;left:20px;top:%dpx;width:300px;height:60px;border:0'></iframe>"
        pages = {
            "/shop": "<title>Shop</title><body style='margin:0'>" + frame % ("localhost", "x1", 100) + frame % ("localhost", "x2", 200)
                     + frame % ("localhost", "x3", 300) + frame % ("localhost", "x5", 400),
            "/x1": card,
            "/x2": "<p>plain widget</p><input value=hello>",
            "/x3": "<body style='margin:0'>" + (frame % ("127.0.0.1", "x4", 0)),  # one more origin down
            "/x4": card,
            "/x5": "<iframe srcdoc='" + card.replace("'", "") + "'></iframe>",
            "/plain": "<title>Shop</title><body style='margin:0'>" + frame % ("localhost", "x2", 200),
        }

        class _H(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(200)
                self.send_header("Content-Type", "text/html")
                self.end_headers()
                self.wfile.write(pages.get(self.path, "").replace("PORT", str(self.server.server_port)).encode())
            def log_message(self, *a): pass

        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _H)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        base = f"http://127.0.0.1:{srv.server_port}"
        for isolation in ([], ["--disable-site-isolation-trials", "--disable-features=IsolateOrigins,site-per-process"]):
            with self.subTest(isolation=isolation), tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td, \
                    _headless_page(self, td, base + "/shop", *isolation) as (cdp, _ws):
                # The frame one origin down: covered by the outer one, or exactly when both share the page's process
                want = [[20, 100, 300, 60], [20, 400, 300, 60], [40, 300, 300, 60]] if isolation else \
                    [[20, 100, 300, 60], [20, 300, 300, 60], [20, 400, 300, 60]]
                def tops(rects): return sorted([round(v) for v in b] for b in rects)
                self.assertEqual(tops(cdp.page_map()["pwRects"]), want)
                self.assertEqual(tops(cdp.secret_rects()), want)
                # A frame that cannot be looked into is covered along with every other one
                real = cdp.call
                cdp.call = lambda method, *a, **k: {"ok": False} if method == "Page.createIsolatedWorld" else real(method, *a, **k)
                self.assertEqual(len(cdp.secret_rects()), 4)
                cdp.call = real
                cdp.dispatch_navigate(base + "/plain")
                for _ in range(60):
                    if cdp.eval_js("location.pathname + document.readyState") == "/plaincomplete":
                        break
                self.assertEqual(cdp.secret_rects(), [])

    def test_find_live_cdp_tab_deprioritizes_static_artifacts(self) -> None:
        import oma_use_cdp_live as cdp_live

        tabs = [
            {"type": "page", "url": "https://files.example/f/mockup-v3.html", "title": "Mockup Center Bar", "webSocketDebuggerUrl": "ws://127.0.0.1:9222/devtools/page/art"},
            {"type": "page", "url": "https://www.zillow.com/homedetails/123/", "title": "123 Beach St - Zillow", "webSocketDebuggerUrl": "ws://127.0.0.1:9222/devtools/page/z"},
        ]
        state = {
            "monitors": [{"name": "HDMI-A-2", "x": 0, "y": 0, "width": 3440, "height": 1440, "activeWorkspace": {"id": 1}}],
            "windows": [
                {"address": "0x1", "class": "brave-browser", "title": "Mockup Center Bar - Brave", "rect": [0, 0, 1700, 1400], "workspace": {"id": 1}},
                {"address": "0x2", "class": "brave-browser", "title": "123 Beach St - Zillow - Brave", "rect": [1700, 0, 1700, 1400], "workspace": {"id": 1}},
            ],
        }
        hit = cdp_live.find_live_cdp_tab(
            "find more houses like this",
            live_state=state,
            pointer_target={"kind": "live_window", "class": "brave-browser", "title": "Mockup Center Bar - Brave", "address": "0x1"},
            tabs=tabs,
        )
        self.assertIsNotNone(hit)
        assert hit is not None
        self.assertEqual(hit["ws_url"], "ws://127.0.0.1:9222/devtools/page/z")


if __name__ == "__main__":
    unittest.main(verbosity=2)
