"""Voice knows what the mouse is over from the state the daemon really sends."""
import isolate  # noqa: F401  first: keeps logs out of ~/.local/state
import copy
import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "lib"))
import oma_use_voice as voice  # noqa: E402
import oma_used_compositor as comp  # noqa: E402


def client(addr, cls, title, at, size, ws=2, **more):
    """One window as `hyprctl clients -j` gives it."""
    return {"address": addr, "class": cls, "title": title, "at": at, "size": size, "workspace": {"id": ws, "name": str(ws)}, "monitor": 1, **more}


TERM = client("0xt", "foot", "Private notes", [3452, 38], [846, 688])
WEB = client("0xb", "brave-browser", "Alpha news - Brave", [4312, 38], [841, 1390])
SLOT = client("0xs", "dev.omause.slot3", "oma-use-slot-3", [5167, 38], [841, 1390])
AWAY = client("0xa", "foot", "Elsewhere", [3452, 38], [3400, 1390], ws=9)
OVER = {"term": (3500, 100), "web": (4400, 100), "slot": (5200, 100), "gap": (4303, 100)}


class Hypr:
    """The daemon's real Hyprland reader over canned answers, with its cache."""

    def __init__(self, *clients):
        self.clients, self.mouse = list(clients), OVER["term"]
        self.eng = comp.HyprlandStateClient(sock1=__file__)  # a path that exists; nothing is read from it
        self.eng._query_json = self.answer

    def answer(self, what, default=None):
        for key, val in {
            "monitors": [{"name": "B", "x": 3440, "y": 0, "width": 3440, "height": 1440, "activeWorkspace": {"id": 2}}],
            "clients": self.clients, "cursorpos": dict(zip("xy", self.mouse)), "activeworkspace": {"id": 2, "name": "2"},
        }.items():
            if key in what:
                return copy.deepcopy(val)
        return default

    def rpc(self, method, params=None):
        if method == "state":
            return {**self.eng.state(fresh=bool((params or {}).get("fresh"))), "ok": True}
        return {"ok": True, "slots": []}


class PointerTarget(unittest.TestCase):
    def setUp(self):
        self.hypr = Hypr(AWAY, TERM, WEB, SLOT)
        self.shown, self.ran, self.live = [], [], []

    def ctrl(self, mode="live", lane=True):
        done = lambda into: lambda **k: into.append(k) or {"ok": True, "status": "done"}  # noqa: E731
        c = voice.VoiceController(
            cfg=voice.VoiceConfig(annotate=False, pointer_aware=True), mode=mode, rpc_fn=self.hypr.rpc, asr_client=mock.Mock(),
            run_fn=done(self.ran), live_run_fn=done(self.live) if lane else None,
            find_tab_fn=lambda *a, **k: {"title": "Alpha news", "url": "https://news.example/", "screen_label": "Left screen"},
        )
        c.write_screen = lambda text, **k: self.shown.append(text)
        return c

    def test_follows_the_mouse_even_when_no_window_event_came(self):
        c = self.ctrl()
        for where, addr in (("term", "0xt"), ("web", "0xb"), ("term", "0xt")):
            self.hypr.mouse = OVER[where]
            self.assertEqual((c.probe_pointer_target() or {}).get("address"), addr, where)
        self.hypr.mouse = OVER["slot"]
        hit = c.probe_pointer_target()
        self.assertEqual((hit["kind"], hit["slot_id"]), ("swarm_slot", "slot-3"))
        self.hypr.mouse = OVER["gap"]
        self.assertIsNone(c.probe_pointer_target())

    def test_fullscreen_window_is_the_one_on_top(self):
        self.hypr.clients.append(client("0xf", "mpv", "Film", [3440, 0], [3440, 1440], fullscreen=2))
        self.assertEqual(self.ctrl().probe_pointer_target()["address"], "0xf")

    def test_a_window_title_reaches_only_a_run_on_that_desktop(self):
        for mode, lane, want in (("live", True, "Scroll down"), ("bg", False, "Scroll down"), ("live", False, "Scroll down (in window 'Private notes')")):
            self.ran.clear(), self.live.clear()
            self.ctrl(mode, lane).handle_utterance("Scroll down", async_run=False)
            self.assertEqual([k["goal"] for k in self.ran + self.live], [want], (mode, lane))

    def test_a_request_over_a_swarm_tile_goes_to_that_tile(self):
        self.hypr.mouse = OVER["slot"]
        self.ctrl().handle_utterance("Scroll down", async_run=False)
        self.assertEqual([(k["mode"], k["session"]) for k in self.ran], [("bg", "slot-3")])

    def test_listening_names_only_a_window_the_request_can_go_to(self):
        c = self.ctrl()
        c.lock_pointer_target()
        self.assertEqual(self.shown, [])
        self.hypr.mouse = OVER["web"]
        c.lock_pointer_target()
        self.assertEqual(self.shown, ["● Listening -> Alpha news - Brave"])


if __name__ == "__main__":
    unittest.main()
