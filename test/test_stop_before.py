"""--stop-before in hidden runs without a page: plain commands and native apps (run_goal with a made-up daemon)."""
import isolate  # noqa: F401  first: logs of the code under test go to a temporary folder
import json
import os
import sys
import tempfile
import threading
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "lib"))
import oma_use_runner as runner  # noqa: E402

ITEMS = [
    {"ref": 1, "role": "button", "name": "Open", "cx": 50, "cy": 20, "box": [10, 10, 80, 20], "focused": False},
    {"ref": 2, "role": "button", "name": "Save", "cx": 150, "cy": 20, "box": [110, 10, 80, 20], "focused": False},
    {"ref": 3, "role": "image", "name": "disk", "cx": 120, "cy": 20, "box": [112, 12, 16, 16], "focused": False},
    {"ref": 4, "role": "text", "name": "Title", "cx": 100, "cy": 80, "box": [10, 70, 180, 20], "focused": True},
    {"ref": 5, "role": "panel", "name": "Save changes?", "cx": 200, "cy": 150, "box": [0, 0, 400, 300], "focused": False},
]


class StopBefore(unittest.TestCase):
    def setUp(self):
        self.items = [dict(it) for it in ITEMS]
        self.sent = []

    def rpc(self, method, params=None):
        if method == "state":
            return {"ok": True, "compositor": "sway", "monitors": [{"focused": True, "width": 400, "height": 300}],
                    "windows": [{"id": 1, "focused": True, "title": "Notes", "app_id": "notes"}], "fence": {"display_id": "bg:sb", "generation": 1, "ts_ms": 1}}
        if method == "ax.tree":
            return {"ok": True, "items": self.items}
        if method.startswith("input."):
            self.sent.append((method, dict(params or {})))
        return {"ok": True}

    def run_goal(self, goal, stop="Save", **kw):
        return runner.run_goal(goal, mode="bg", session="sb", rpc_fn=self.rpc, smooth_cursor=False, stop_before=stop, vlm_config=kw.pop("cfg", runner.VLMConfig()), **kw)

    def stopped(self, res, label="Save"):
        self.assertTrue(res["ok"], res)
        self.assertEqual(("stopped_at_boundary", label), (res["status"], res.get("target_label")))
        self.assertEqual("Save", res["stopped_before"])

    def test_plain_commands(self):
        for goal in ('click "Save"', "double click Save", "click 150 20"):
            with self.subTest(goal):
                self.sent.clear()
                self.stopped(self.run_goal(goal))
                self.assertEqual([], self.sent)

    def test_what_came_before_it_is_done(self):
        res = self.run_goal('click "Open" then click "Save" then click "Open"')
        self.stopped(res)
        self.assertEqual([(50, 20)], [(p["x"], p["y"]) for _, p in self.sent])
        self.assertEqual(1, len(res["steps"]))

    def test_other_controls_are_still_pressed(self):
        for goal, stop in (('click "Open"', "Save"), ('click "Save"', ""), ("click 50 20", "Save"), ("press Return", "Save"), ("type hello", "Save")):
            with self.subTest(goal=goal, stop=stop):
                self.sent.clear()
                res = self.run_goal(goal, stop=stop)
                self.assertEqual((True, "done"), (res["ok"], res["status"]), res)
                self.assertTrue(self.sent)

    def test_enter_and_space_on_the_focused_control(self):
        self.items[3]["focused"], self.items[1]["focused"] = False, True
        for goal in ("press Return", "press space"):
            self.sent.clear()
            self.stopped(self.run_goal(goal))
            self.assertEqual([], self.sent)
        self.assertEqual("done", self.run_goal("press Tab")["status"], "leaving the control is no press")

    def test_a_point_inside_the_button_counts_even_on_its_icon(self):
        g = runner.SafetyGuard()
        g.stop_before = "Save"
        for act in ({"action": "click", "x": 120, "y": 20}, {"action": "click", "ref": 2}, {"action": "click", "x": 50, "y": 20, "target": "the Save button"}):
            with self.subTest(act=act), self.assertRaises(runner.StopBoundary):
                runner.execute_action(self.rpc, "bg:sb", act, self.rpc("state"), self.items, g)
        self.assertEqual([], self.sent)
        runner.execute_action(self.rpc, "bg:sb", {"action": "click", "x": 300, "y": 250}, self.rpc("state"), [], g)
        self.assertEqual(1, len(self.sent), "a big panel named like it is not the control")

    def test_fast_vision_in_a_native_app(self):
        import http.server
        import socketserver
        from oma_used_wayland import ShmFrameWriter

        class Model(http.server.BaseHTTPRequestHandler):
            def log_message(self, *args):
                return

            def do_POST(self):
                self.rfile.read(int(self.headers.get("Content-Length") or 0))
                reply = json.dumps({"action": "click", "x": 375, "y": 66})  # 0-1000, so 150,20: Save
                data = json.dumps({"choices": [{"message": {"content": reply}}]}).encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        with tempfile.TemporaryDirectory(prefix="oma-sb-") as td, socketserver.ThreadingTCPServer(("127.0.0.1", 0), Model) as srv:
            os.makedirs(os.path.join(td, "shm"))
            w = ShmFrameWriter(os.path.join(td, "shm", "bg_sb.shm"), 80, 60, 320, 1)
            w.write_frame(bytes([30, 40, 50, 255] * 2400 + [200, 210, 220, 255] * 2400))
            threading.Thread(target=srv.serve_forever, daemon=True).start()
            cfg = runner.VLMConfig(fast_vision_url=f"http://127.0.0.1:{srv.server_address[1]}/v1", fast_vision_model="m", vision_mode="always")
            try:
                self.stopped(self.run_goal("Keep my changes in the notes file", cfg=cfg, max_steps=3, sock_path=os.path.join(td, "oma-used.sock")))
                self.assertEqual([], self.sent)
            finally:
                w.close(unlink=True)
                srv.shutdown()


if __name__ == "__main__":
    unittest.main()
