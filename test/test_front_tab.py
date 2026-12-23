"""Live mode drives the tab in front, never one hidden behind it."""
import isolate  # noqa: F401  first: keeps logs out of ~/.local/state
import json
import os
import sys
import tempfile
import time
import unittest
import urllib.parse
import urllib.request

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "lib"))
import oma_use_cdp_live as L  # noqa: E402
from test_skydive_stage import _headless_page  # noqa: E402


def tab(name, title, url="https://news.example/"):
    return {"type": "page", "url": url, "title": title, "webSocketDebuggerUrl": f"ws://127.0.0.1:9/{name}"}


def win(addr, title, ws=1, x=0, pid=100, cls="brave-browser", **more):
    """Shaped like the daemon's own state: rect, and the workspace as a number."""
    return {"address": addr, "class": cls, "title": title, "rect": [x, 0, 1700, 1400], "workspace": ws, "pid": pid, "focused": False, **more}


def desk(*wins, mouse=(4000, 500)):
    return {
        "monitors": [{"name": "A", "x": 0, "y": 0, "width": 3440, "height": 1440, "activeWorkspace": 1},
                     {"name": "B", "x": 3440, "y": 0, "width": 3440, "height": 1440, "activeWorkspace": 2}],
        "windows": list(wins), "cursor": {"x": mouse[0], "y": mouse[1]},
    }


TERM = win("0xt", "Agent TUI", ws=2, x=3440, pid=7, cls="foot", focused=True)
A, B = tab("a", "Alpha news"), tab("b", "It&#39;s Beta &amp; co", "https://beta.example/")


class Pick(unittest.TestCase):
    def setUp(self):
        self.asked = []
        L._LAST_DRIVEN_TAB.update(ws_url="", window="", ts=0.0)

    def drove(self, t, window="", ago=5.0):
        L._LAST_DRIVEN_TAB.update(ws_url=t["webSocketDebuggerUrl"], window=window, ts=time.monotonic() - ago)

    def pick(self, goal, state, tabs, visible=None, **kw):
        def ask(some):
            self.asked.append([t["webSocketDebuggerUrl"][-1] for t in some])
            return {t["webSocketDebuggerUrl"]: "visible" if t in visible else "hidden" for t in some}
        hit = L.find_live_cdp_tab(goal, live_state=state, tabs=tabs, allow_active_fallback=True,
                                  visibility_fn=None if visible is None else ask, **kw)
        return hit and hit["tab"]

    def test_switched_tab_wins_over_the_one_driven_before(self):
        state = desk(win("0x1", "It's Beta & co - Brave"), TERM)
        for window in ("0x1", ""):
            self.drove(A, window)
            self.assertIs(self.pick("scroll down", state, [A, B]), B)              # by window title alone
            self.assertIs(self.pick("scroll down", state, [A, B], visible=[B]), B)  # and with the tabs' own word
            self.assertIs(self.pick("more alpha news", state, [A, B], visible=[B]), B)
        self.assertEqual(set(map(tuple, self.asked)), {("b",)})  # a clear title needs no other tab asked

    def test_only_front_tabs_are_offered_to_the_model(self):
        hit = L.find_live_cdp_tab("go", live_state=desk(win("0x1", "Alpha news - Brave"), TERM), tabs=[A, B], allow_active_fallback=True)
        self.assertEqual((hit["tabs"], hit["window"]["address"], hit["window_rect"]), ([A], "0x1", (0, 0, 1700, 1400)))

    def test_mouse_and_focus_on_the_other_monitor_keep_the_window(self):
        c = tab("c", "Gamma", "https://gamma.example/")
        wins = [win("0x1", "It's Beta & co - Brave"), win("0x2", "Gamma - Brave", x=1720)]
        for order in (wins, wins[::-1]):
            state = desk(*order, TERM)
            for addr, want in (("0x1", B), ("0x2", c)):
                self.drove(A, addr)  # A was in front of that window then
                self.assertIs(self.pick("scroll down", state, [A, B, c], visible=[B, c]), want)

    def test_mouse_or_focus_on_another_browser_window_moves_there(self):
        c = tab("c", "Gamma", "https://gamma.example/")
        self.drove(B, "0x1")
        one, two = win("0x1", "It's Beta & co - Brave"), win("0x2", "Gamma - Brave", ws=2, x=3440)
        self.assertIs(self.pick("scroll down", desk(one, two), [B, c]), c)                                   # mouse
        self.assertIs(self.pick("scroll down", desk(one, {**two, "focused": True}, mouse=(9000, 0)), [B, c]), c)  # keyboard
        self.assertIs(self.pick("scroll down", desk(one, two, mouse=(9000, 0)), [B, c]), B)                  # neither
        over = {"kind": "live_window", "class": "brave-browser", "title": "Gamma - Brave", "address": "0x2"}
        self.assertIs(self.pick("scroll down", desk(one, two, mouse=(9000, 0)), [B, c], pointer_target=over), c)
        # a window parked on a workspace that is not shown does not count
        away = win("0x3", "Notes", ws=9, x=3440, cls="foot", floating=True)
        self.assertIs(self.pick("scroll down", desk(one, away, two), [B, c]), c)
        # a terminal floating over it is what the mouse is on
        self.assertIs(self.pick("scroll down", desk(one, two, {**TERM, "floating": True, "focused": False}), [B, c]), B)

    def test_old_window_is_forgotten_after_90_s(self):
        c = tab("c", "Gamma", "https://gamma.example/")
        state = desk(win("0x2", "Gamma - Brave"), win("0x1", "It's Beta & co - Brave"), mouse=(9000, 0))
        self.drove(B, "0x1", ago=80)
        self.assertIs(self.pick("scroll", state, [c, B]), B)
        self.drove(B, "0x1", ago=100)
        self.assertIs(self.pick("scroll", state, [c, B]), c)

    def test_a_named_site_picks_the_window_but_not_a_hidden_tab(self):
        git = tab("g", "omarchy", "https://github.com/x/y")
        one = win("0x1", "Alpha news - Brave")
        self.drove(A, "0x1")
        self.assertIs(self.pick("on my github page scroll down", desk(one, TERM), [A, git], visible=[A]), A)
        self.assertIs(self.pick("on my github page scroll down", desk(one, win("0x2", "omarchy - Brave", x=1720), TERM), [A, git], visible=[A, git]), git)

    def test_same_title_twice_asks_the_tabs(self):
        a2 = tab("2", "Alpha news")
        self.drove(A, "0x1")
        self.assertIs(self.pick("scroll", desk(win("0x1", "Alpha news - Brave"), TERM), [A, a2], visible=[a2]), a2)

    def test_late_window_title_is_not_trusted(self):
        self.drove(A, "0x1")
        self.assertIs(self.pick("scroll", desk(win("0x1", "Alpha news - Brave"), TERM), [A, B], visible=[B]), B)
        self.assertEqual(self.asked, [["a"], ["b"]])

    def test_second_window_with_an_unknown_title_is_found(self):
        state = desk(win("0x1", "Alpha news - Brave"), win("0x2", "(3) Beta - Brave", x=1720), mouse=(1800, 10))
        self.assertIs(self.pick("scroll", state, [A, B], visible=[A, B]), B)
        self.asked.clear()  # the same window of another browser is no reason to ask every tab
        state["windows"][1]["pid"] = 555
        self.assertIs(self.pick("scroll", state, [A, B], visible=[A]), A)
        self.assertEqual(self.asked, [["a"]])

    def test_windows_in_view_come_before_other_workspaces(self):
        state = desk(win("0x9", "It's Beta & co - Brave", ws=5), win("0x1", "Alpha news - Brave"), TERM)
        self.drove(B, "0x9")
        self.assertIs(self.pick("beta", state, [B, A], visible=[A, B]), A)
        self.assertIs(self.pick("beta", desk(win("0x9", "It's Beta & co - Brave", ws=5), TERM), [A, B], visible=[B]), B)

    def test_nothing_in_front_means_no_tab(self):
        self.drove(A, "0x1")
        self.assertIsNone(self.pick("scroll", desk(win("0x1", "New Tab - Brave"), TERM), [A, B], visible=[]))

    def test_a_page_file_in_front_is_driven_when_it_is_all_there_is(self):
        art = tab("m", "Mockup", "file:///tmp/mockup.html")
        self.assertIs(self.pick("scroll", desk(win("0x1", "Mockup - Brave"), TERM), [A, art], visible=[art]), art)

    def test_without_any_facts_the_last_tab_is_kept(self):
        self.drove(B)
        self.assertIs(self.pick("houses only", None, [A, B]), B)


class RealTabs(unittest.TestCase):
    """Two real tabs in one isolated headless Chromium window."""

    def test_hidden_tab_is_never_picked_nor_clicked(self):
        page = "<title>{0}</title><body style='height:4000px'><button style='position:fixed;left:0;top:0;width:300px;height:300px' onclick='window.n=(window.n||0)+1'>{0}</button>"
        with tempfile.TemporaryDirectory() as td:
            for n in "AB":
                with open(f"{td}/{n}.html", "w", encoding="utf-8") as fh:
                    fh.write(page.format(n))
            with _headless_page(self, td, f"file://{td}/A.html") as (a, ws_a):
                base = "http://" + urllib.parse.urlparse(ws_a).netloc
                new = urllib.request.Request(f"{base}/json/new?file://{td}/B.html", method="PUT")
                ws_b = json.load(urllib.request.urlopen(new, timeout=5))["webSocketDebuggerUrl"]
                b = L.CdpPageClient(ws_b)
                b.connect()
                self.addCleanup(b.close)
                old = os.environ.get("OMA_USE_LIVE_CDP_URL")
                os.environ["OMA_USE_LIVE_CDP_URL"] = base
                self.addCleanup(lambda: os.environ.pop("OMA_USE_LIVE_CDP_URL") if old is None else os.environ.update(OMA_USE_LIVE_CDP_URL=old))

                def front(c, other):
                    c.call("Page.bringToFront", {})
                    end = time.monotonic() + 5
                    while c.is_hidden() or not other.is_hidden():
                        self.assertLess(time.monotonic(), end, "the tabs did not swap")
                        time.sleep(0.02)

                state = desk(win("0x1", "?"), TERM)
                for c, other, ws, old_ws, name in ((b, a, ws_b, ws_a, "B"), (a, b, ws_a, ws_b, "A")):
                    front(c, other)
                    # driven 5 s ago: the tab that is now hidden; with and without a window title to go by
                    for title in (f"{name} - Chromium", "late title"):
                        L._LAST_DRIVEN_TAB.update(ws_url=old_ws, window="0x1", ts=time.monotonic() - 5)
                        state["windows"][0]["title"] = title
                        hit = L.find_live_cdp_tab("press the button", live_state=state, allow_active_fallback=True)
                        self.assertEqual((hit["ws_url"], len(hit["tabs"])), (ws, 1))
                    L._LAST_DRIVEN_TAB["window"] = ""
                    res, took = self.run_click(hit)
                    self.assertEqual((res["status"], c.eval_js("window.n")), ("done", 1), res)
                    self.assertLess(took, 3.5)
                    self.assertEqual((L._LAST_DRIVEN_TAB["window"], L._LAST_DRIVEN_TAB["ws_url"]), ("0x1", ws))

                # The person switches tab while the model is thinking: nothing is pressed, and it says so at once
                res, took = self.run_click(hit, before=lambda: front(b, a))
                self.assertEqual((res["status"], res["ok"], a.eval_js("window.n"), b.eval_js("window.n")), ("tab_hidden", False, 1, 1), res)
                self.assertLess(took, 3.5)

    def run_click(self, hit, before=lambda: None):
        class Model:
            turn = 0

            def next_action(self, *_a, **_k):
                self.turn += 1
                if self.turn > 1:
                    return {"action": "done", "summary": "pressed"}
                before()
                return {"action": "click", "x": 100, "y": 100, "why": "press"}

        t = time.monotonic()
        return L.run_live_cdp_goal("press the button", hit, vlm_client=Model(), max_steps=3), time.monotonic() - t


if __name__ == "__main__":
    unittest.main()
