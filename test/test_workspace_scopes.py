#!/usr/bin/env python3
"""Slice 1 tests + concurrency stress gauntlet for workspace scopes, leases, and workspace-filtered HUD."""
from __future__ import annotations

import importlib.machinery
import importlib.util
import os
import sys
import tempfile
import threading
import time
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "lib"))

from oma_used_hud import (
    AnnotationStore,
    CursorStore,
    FenceOverlayStore,
    workspace_visible_on_monitor,
)
from oma_used_skydive import (
    LeaseConflictError,
    ScopeManager,
    parse_workspaces,
    select_execution_lane,
)


def _load_oma_used():
    path = os.path.join(ROOT, "bin", "oma-used")
    loader = importlib.machinery.SourceFileLoader("oma_used_ws_test_mod", path)
    spec = importlib.util.spec_from_loader("oma_used_ws_test_mod", loader)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


MOCK_STATE = {
    "monitors": [
        {"id": 0, "name": "eDP-1", "x": 0, "y": 0, "width": 1600, "height": 1040, "activeWorkspace": 6, "focused": True},
        {"id": 1, "name": "HDMI-A-1", "x": 1600, "y": 0, "width": 1920, "height": 1080, "activeWorkspace": 8, "focused": False},
    ],
    "windows": [
        {"address": "0x111", "workspace": 6, "monitor": 0, "at": [0, 0], "size": [1600, 1040], "focused": True},
        {"address": "0x888", "workspace": 8, "monitor": 1, "at": [1600, 0], "size": [1920, 1080], "focused": False},
    ],
}


class TestWorkspaceScopes(unittest.TestCase):
    def test_parse_workspaces_variants(self) -> None:
        self.assertEqual(parse_workspaces(8), (8,))
        self.assertEqual(parse_workspaces("8"), (8,))
        self.assertEqual(parse_workspaces("6, 8, 6"), (6, 8))
        self.assertEqual(parse_workspaces("workspace:8"), (8,))
        self.assertEqual(parse_workspaces("workspaces:3,8,9"), (3, 8, 9))
        self.assertEqual(parse_workspaces([8, "6", 8]), (8, 6))
        with self.assertRaises(ValueError):
            parse_workspaces("workspace:0")
        with self.assertRaises(ValueError):
            parse_workspaces("workspace:abc")

    def test_exclusive_lease_and_ttl_expiry(self) -> None:
        sm = ScopeManager()
        t0 = 1000.0
        d = sm.parse_and_set("agent-a", "workspaces:6,8", ttl_s=10.0, now_mono=t0, state=MOCK_STATE)
        self.assertEqual(d["scope"], "workspaces")
        self.assertEqual(d["workspaces"], [6, 8])
        self.assertTrue(d["is_workspace_scoped"])
        self.assertFalse(d["allow_seat_borrow"])

        # Same agent can renew/update its own lease cleanly
        d2 = sm.parse_and_set("agent-a", "workspaces:6,8,9", ttl_s=10.0, now_mono=t0 + 2.0, state=MOCK_STATE)
        self.assertEqual(d2["workspaces"], [6, 8, 9])

        # Second agent overlapping workspace 8 must fail with LeaseConflictError
        with self.assertRaises(LeaseConflictError) as ctx:
            sm.parse_and_set("agent-b", "workspaces:8,10", ttl_s=10.0, now_mono=t0 + 3.0, state=MOCK_STATE)
        self.assertEqual(ctx.exception.holder, "agent-a")
        self.assertEqual(ctx.exception.workspaces, [8])

        # Non-overlapping workspace succeeds
        sm.parse_and_set("agent-b", "workspace:2", ttl_s=10.0, now_mono=t0 + 3.0, state=MOCK_STATE)
        self.assertEqual(sm.owner_of_workspace(2, now_mono=t0 + 4.0), "agent-b")

        # After TTL expiry, agent-a's lease is automatically reaped and agent-b can claim ws 8
        self.assertIsNone(sm.owner_of_workspace(8, now_mono=t0 + 13.0))
        d3 = sm.parse_and_set("agent-b", "workspace:8", ttl_s=10.0, now_mono=t0 + 13.0, state=MOCK_STATE)
        self.assertEqual(d3["workspaces"], [8])

    def test_workspace_forbids_physical_seat_borrow_by_default(self) -> None:
        sm = ScopeManager()
        sm.parse_and_set("agent-a", "workspace:8", state=MOCK_STATE)
        lease = sm.get("agent-a")
        self.assertEqual(select_execution_lane({"kind": "browser_cdp"}, lease), "cdp")
        self.assertEqual(select_execution_lane({"kind": "atspi"}, lease), "atspi")
        self.assertEqual(select_execution_lane({"kind": "oma_seat"}, lease), "oma_seat")
        self.assertEqual(select_execution_lane({"kind": "click"}, lease), "workspace_denied_seat")
        self.assertEqual(select_execution_lane({"kind": "click", "allow_seat_borrow": True}, lease), "live_seat")

    def test_validate_point_workspace_boundary(self) -> None:
        sm = ScopeManager()
        sm.parse_and_set("agent-a", "workspace:8", state=MOCK_STATE)
        ok, reason, _ = sm.validate_point("agent-a", 1800, 300, MOCK_STATE, workspace=8)
        self.assertTrue(ok, reason)
        ok2, reason2, _ = sm.validate_point("agent-a", 400, 300, MOCK_STATE, workspace=6)
        self.assertFalse(ok2)
        self.assertIn("scope.workspace_denied", reason2)

    def test_hud_workspace_filtering(self) -> None:
        # Global items (workspace=None) always visible
        self.assertTrue(workspace_visible_on_monitor(None, 6))
        self.assertTrue(workspace_visible_on_monitor(None, None))
        # Workspace-tagged items visible ONLY when monitor shows that workspace
        self.assertTrue(workspace_visible_on_monitor(8, 8))
        self.assertFalse(workspace_visible_on_monitor(8, 6))
        self.assertFalse(workspace_visible_on_monitor(8, None))

        cs = CursorStore()
        cur = cs.update("skydive-1", 100, 200, workspace=8)
        self.assertEqual(cur["workspace"], 8)
        anns = AnnotationStore()
        ann = anns.show(text="ws8 note", workspace=8)
        self.assertEqual(ann["workspace"], 8)
        fs = FenceOverlayStore()
        fn = fs.set("skydive-1", [0, 0, 800, 600], workspace=8)
        self.assertEqual(fn["workspace"], 8)

    def test_daemon_rpcs_and_conflict_stress(self) -> None:
        """Heavyweight stress: 12 threads contending across 4 workspaces + daemon RPC verification."""
        oma_used = _load_oma_used()
        os.environ["OMA_USE_NO_LIVE_LAUNCH"] = "1"
        os.environ["OMA_USE_BAR_STATUS_TEST"] = "1"
        with tempfile.TemporaryDirectory() as tmp:
            os.environ["XDG_STATE_HOME"] = tmp
            daemon = oma_used.OmaUsedServer(sock_path=os.path.join(tmp, "test.sock"))

            # Direct RPC test: claim workspace 8, verify conflict, verify seat.denied, verify cursor workspace tag
            r1 = daemon.handle_request({
                "method": "scope.set",
                "params": {"agent_id": "sup-1", "scope": "workspace:8", "state": MOCK_STATE, "ttl_s": 30},
            })
            self.assertTrue(r1["ok"])
            self.assertEqual(r1["lease"]["workspaces"], [8])

            r_conflict = daemon.handle_request({
                "method": "scope.set",
                "params": {"agent_id": "sup-2", "scope": "workspaces:6,8", "state": MOCK_STATE},
            })
            self.assertFalse(r_conflict["ok"])
            self.assertEqual(r_conflict["error"], "lease.busy")
            self.assertEqual(r_conflict["holder"], "sup-1")
            self.assertEqual(r_conflict["workspaces"], [8])

            r_seat = daemon.handle_request({
                "method": "skydive.act",
                "params": {"agent_id": "sup-1", "kind": "click", "x": 1800, "y": 400},
            })
            self.assertFalse(r_seat["ok"])
            self.assertEqual(r_seat["error"], "seat.denied")

            # Direct live input.* (including keyboard input.key / input.type with no x/y) must also be seat.denied
            for meth, extra in (
                ("input.type", {"text": "should not leak"}),
                ("input.key", {"combo": "Left"}),
                ("input.click", {"x": 1800, "y": 400}),
                ("input.move", {"x": 1800, "y": 400}),
            ):
                r_inp = daemon.handle_request({
                    "method": meth,
                    "params": {"target": "live", "agent_id": "sup-1", **extra},
                })
                self.assertFalse(r_inp["ok"], f"{meth} should be denied")
                self.assertEqual(r_inp["error"], "seat.denied", f"{meth} wrong error: {r_inp}")

            r_cdp = daemon.handle_request({
                "method": "skydive.act",
                "params": {"agent_id": "sup-1", "kind": "browser_cdp", "x": 1800, "y": 400},
            })
            self.assertTrue(r_cdp["ok"])
            self.assertEqual(r_cdp["lane"], "cdp")
            self.assertEqual(r_cdp["workspace"], 8)

            r_cur = daemon.handle_request({"method": "cursor.list", "params": {}})
            self.assertEqual(r_cur["count"], 1)
            self.assertEqual(r_cur["cursors"][0]["workspace"], 8)

            # Clear sup-1 and run a 12-thread contention storm over workspaces 1..4
            daemon.handle_request({"method": "scope.clear", "params": {"agent_id": "sup-1"}})

            barrier = threading.Barrier(12)
            wins: dict[int, list[str]] = {ws: [] for ws in (1, 2, 3, 4)}
            lock = threading.Lock()
            errors: list[str] = []

            def worker(idx: int) -> None:
                ws = (idx % 4) + 1
                aid = f"contender-{idx}"
                try:
                    barrier.wait(timeout=5.0)
                    for _ in range(25):
                        res = daemon.handle_request({
                            "method": "scope.set",
                            "params": {"agent_id": aid, "scope": f"workspace:{ws}", "state": MOCK_STATE},
                        })
                        if res.get("ok"):
                            with lock:
                                wins[ws].append(aid)
                            # Verify exclusive ownership right while held
                            owner = daemon._scopes.owner_of_workspace(ws)
                            if owner != aid:
                                with lock:
                                    errors.append(f"ownership race on ws {ws}: expected {aid}, got {owner}")
                            time.sleep(0.001)
                            daemon.handle_request({"method": "scope.clear", "params": {"agent_id": aid}})
                        else:
                            if res.get("error") != "lease.busy":
                                with lock:
                                    errors.append(f"unexpected error: {res}")
                except Exception as exc:
                    with lock:
                        errors.append(repr(exc))

            threads = [threading.Thread(target=worker, args=(i,)) for i in range(12)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(timeout=15.0)

            self.assertEqual(errors, [], f"race errors: {errors}")
            for ws in (1, 2, 3, 4):
                self.assertGreater(len(wins[ws]), 0, f"no winner on ws {ws}")
            # All leases cleaned up
            self.assertEqual(daemon._scopes.list(), [])

    def test_cursor_sprite_pack_loader_and_vector_fallback(self) -> None:
        import json as _json
        import struct, zlib
        import oma_used_hud as hud

        def _tiny_png(path: str) -> None:
            def chunk(tag: bytes, data: bytes) -> bytes:
                return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)
            raw = b"".join(b"\x00" + b"\xff\x00\x00\xff" * 4 for _ in range(4))
            png = b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", 4, 4, 8, 6, 0, 0, 0)) + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b"")
            with open(path, "wb") as fh:
                fh.write(png)

        with tempfile.TemporaryDirectory() as tmp:
            old_env = os.environ.get("OMA_USE_CURSOR_PACK")
            try:
                # 1. Explicitly disabled -> returns None (vector fallback)
                os.environ["OMA_USE_CURSOR_PACK"] = "vector"
                pack = hud._CursorSpritePack()
                self.assertIsNone(pack.get("blue", "move", "a1", now=10.0))

                # 2. Valid local sprite pack -> loads cairo ImageSurface with hotspot & scale
                pdir = os.path.join(tmp, "demo-pack")
                os.makedirs(pdir)
                _tiny_png(os.path.join(pdir, "p1.png"))
                with open(os.path.join(pdir, "pack.json"), "w", encoding="utf-8") as fh:
                    _json.dump({"name": "Demo", "scale": 0.65, "hotspot": [2, 1], "colors": {"blue": {"idle": "p1.png"}}, "default": "p1.png"}, fh)
                os.environ["OMA_USE_CURSOR_PACK"] = pdir
                got = pack.get("blue", "move", "a1", now=15.0)
                self.assertIsNotNone(got)
                surf, hx, hy, sc = got
                self.assertEqual((surf.get_width(), surf.get_height()), (4, 4))
                self.assertEqual((hx, hy, sc), (2.0, 1.0, 0.65))
            finally:
                if old_env is None:
                    os.environ.pop("OMA_USE_CURSOR_PACK", None)
                else:
                    os.environ["OMA_USE_CURSOR_PACK"] = old_env


if __name__ == "__main__":
    unittest.main()
