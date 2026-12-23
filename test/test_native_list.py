#!/usr/bin/env python3
"""The browser's own drop-down list: its popup is in no picture, so the loop tells its choices and picks one itself."""
from __future__ import annotations

import os
import sys
import threading
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import isolate  # noqa: E402,F401
import test_harness_steps as H  # noqa: E402

L, W = H.L, H.W

SEASONS = """<style>*{margin:0} select{position:absolute;left:60px;top:80px;width:200px;height:40px} #out{position:absolute;top:300px}</style>
<label for=s>Season</label><select id=s name=s><option value=27>2026-27</option><option value=26>2025-26</option>
<option value=25 disabled>2024-25</option><option value=24>2023-24</option></select><p id=out>schedule 2026-27</p>"""
GAMES = "s.onchange = (e) => { window.n = (window.n || 0) + 1; out.textContent = 'schedule ' + s.selectedOptions[0].text + ' ' + e.bubbles; }"


class Choose(unittest.TestCase):
    def test_which_choice_is_meant(self):
        opts = [{"text": t, "off": t == "Off"} for t in ("Any", "2026-27", "2025-26 Regular", "2025-26 Playoffs", "New York", "York", "Off", "10", "100")]
        for text, want in {"york": 5, "New  York": 4, "2026": 1, "2025-26": None, "Playoffs": 3, "Off": None, "": None, "1": None, "10": 7, "Paris": None, "yor": 5, "play": 3, "layoffs": None}.items():
            self.assertEqual(L._find_choice(opts, text), want, text)

    def test_the_text_counts_before_the_value_and_numbers_count_whole(self):
        def opts(*o):
            return [{"text": t, "value": v, "off": off} for t, v, *off in o]
        months = opts(("January", "1"), ("February", "2"), ("1", "x"))
        self.assertEqual([L._find_choice(months, t) for t in ("1", "2", "X", "feb")], [2, 1, 2, 1])
        for text in ("1", "2", "0", "5", "50"):
            self.assertIsNone(L._find_choice(opts(("10 items", "a"), ("20.5 items", "b"), ("1.50 items", "c")), text), text)
        self.assertEqual(L._find_choice(opts(("10 items", "a"), ("20.5 items", "b")), "10"), 0)
        self.assertEqual(L._find_choice(opts(("France", "FR"), ("Spain", "ES"), ("France", "FR")), "france"), 0)  # also under "often used"
        self.assertIsNone(L._find_choice(opts(("Room", "a"), ("Room", "b")), "Room"))
        self.assertIsNone(L._find_choice([{"text": "Blue", "value": "b", "off": True}, {"text": "Blue dark", "value": "d", "off": False}], "Blue"))
        self.assertEqual(L._find_choice([{"text": "Blue", "value": "b", "off": True}, {"text": "Blue dark", "value": "d", "off": False}], "Blu"), 1)
        self.assertIsNone(L._find_choice(opts(("Woman", "f"),), "man"))

    def test_a_long_list_is_cut_and_says_so(self):
        said = L._choices([{"text": f"Choice number {i}"} for i in range(200)])
        self.assertLessEqual(len(said), L.CHOICES_MAX + 20)
        self.assertRegex(said, r"\| and \d+ more$")

    def test_the_prompt_marks_a_list(self):
        page = {"vw": 100, "vh": 100, "visible": [{"name": "Season", "x": 1, "y": 1, "role": "input", "list": True}], "offscreen": [{"id": 3, "name": "Year", "role": "input", "list": True}]}
        said = L._live_prompt("g", 1, 2, page, [], [], [])
        self.assertIn("[list]Season", said)
        self.assertIn("[3][list]Year", said)

    def test_an_action_written_another_way_keeps_its_choice(self):
        self.assertEqual(L._read_action('action: select\nid: 7\noption: 007'), {"action": "select", "id": 7, "option": "007"})
        self.assertEqual(L._read_action("<function=select><parameter=id>7</parameter><parameter=value>007</parameter></function>"), {"action": "select", "id": 7, "value": "007"})

    def test_what_is_learned_and_told_names_the_list(self):
        import oma_use_turns
        from oma_use_runner import SafetyGuard
        ev = {"outcome": "picked '2025-26' in 'Season'", "action": {"action": "select", "id": 2}}
        self.assertEqual(W._step_label(ev), "Season")
        near = {"outcome": "", "action": {"x": 5, "y": 5}, "vw": 10, "vh": 10, "prompt_text": 'UI: Far(1,1) | [2][list]Season(500,500)="2026-27" {2026-27; 2025-26}'}
        self.assertEqual(W._step_label(near), "Season")
        self.assertTrue(W._harness_fault("select", "NO_CHANGE (the list changed meanwhile, look again)"))
        self.assertEqual(oma_use_turns.describe_action({"kind": "select", "label": "Season"}), 'chose in "Season"')
        self.assertEqual(SafetyGuard().check({"action": "select"}, {"name": "Buy now", "role": "option"}, "Shop", "brave-browser", "https://x.example/").category, "financial")


class InPage(H.Browser):
    def setUp(self):
        self.open("/")
        self.js(f"document.body.innerHTML = {SEASONS!r}; {GAMES}")

    def go_on(self, *acts, **kw):
        res, vlm = self.go("show last season", *acts, path=None, **kw)
        return res, [h for h in vlm.prompts]

    def test_a_click_tells_the_choices_and_typing_one_picks_it(self):
        res, seen = self.go_on(H.click(100), {"action": "click_type", "x": 100, "y": 100, "text": "2025-26", "submit": True, "why": "last season"}, H.DONE)
        self.assertEqual(res["status"], "done")
        self.assertIn("[list]", seen[0])
        self.assertIn("'Season' is a list, now '2026-27'. Its choices: 2026-27 | 2025-26 | 2023-24", seen[1])
        self.assertIn("picked '2025-26' in 'Season' changed:", seen[2])
        self.assertEqual(self.js("[s.value, out.textContent, window.n]"), ["26", "schedule 2025-26 true", 1])

    def test_a_page_that_shows_nothing_still_counts_as_changed(self):
        self.js("s.onchange = null")
        _, seen = self.go_on({"action": "click_type", "x": 100, "y": 100, "text": "2025-26"}, H.DONE)
        self.assertIn("picked '2025-26' in 'Season' changed: it now says '2025-26'", seen[1])

    def test_no_such_choice_picks_nothing(self):
        _, seen = self.go_on({"action": "click_type", "x": 100, "y": 100, "text": "1999"}, {"action": "click_type", "x": 100, "y": 100, "text": "2026-27"}, H.DONE)
        self.assertIn("no single choice matches: '1999'. 'Season' is a list, now '2026-27'. Its choices: 2026-27 | 2025-26 | 2023-24", seen[1])
        self.assertIn("already is '2026-27'", seen[2])
        self.assertIsNone(self.js("window.n || null"))

    def test_a_choice_falls_under_the_safety_rules(self):
        from oma_use_runner import SafetyPolicy
        # Past where the list's own name is cut, so only the check of the choice itself can stop it
        self.js("for (let i = 0; i < 20; i++) s.add(new Option('An older season ' + i)); s.add(new Option('Buy tickets now'))")
        self.assertEqual(self.cdp.action_target(100, 100)["name"], "Season")
        with H.mock.patch.object(L, "load_safety_policy", lambda *a, **k: SafetyPolicy.default()):
            res, _ = self.go_on({"action": "click_type", "x": 100, "y": 100, "text": "Buy tickets now"}, H.DONE)
            self.assertEqual((res["status"], self.js("window.n || null")), ("blocked_safety", None))
            for by in ({"id": 1}, {"x": 100, "y": 100}):
                res, _ = self.go_on({"action": "select", **by, "option": "Buy tickets now"}, H.DONE)
                self.assertEqual((res["status"], res["category"], self.js("window.n || null")), ("blocked_safety", "financial", None), by)
            asked = []
            res, _ = self.go_on({"action": "select", "id": 1, "option": "Buy tickets now"}, H.DONE, approval_fn=lambda i: asked.append((i["action"], i["label"])) or "once")
            self.assertEqual((asked, self.js("window.n")), ([("select", "Buy tickets now (Season)")], 1))
            # That such a choice is there stops nobody from picking another one
            res, _ = self.go_on({"action": "select", "id": 1, "option": "2023-24"}, H.DONE)
            self.assertEqual((res["status"], self.js("s.value")), ("done", "24"))

    def test_a_secret_list_and_one_shown_in_the_page_are_left_alone(self):
        self.assertIsNotNone(self.cdp.native_list(100, 100))
        for change in ("s.size = 4", "s.size = 0; s.multiple = true", "s.multiple = false; s.autocomplete = 'cc-exp-year'", "s.autocomplete = ''; s.disabled = true"):
            self.js(change)
            self.assertIsNone(self.cdp.native_list(100, 100), change)

    def test_a_private_value_is_not_told(self):
        self.js("s.name = 'salary'")
        self.assertFalse(self.cdp.native_list(100, 100)["open"])
        _, seen = self.go_on(H.click(100), H.DONE)
        self.assertIn("is a list. Its choices", seen[1])

    def test_a_list_that_changed_is_not_picked_from(self):
        self.assertIsNone(self.cdp.choose_option(100, 100, 1, "1999-00"))
        self.assertIsNone(self.cdp.choose_option(100, 100, 2, "2024-25"))  # switched off by now
        real, looked = L.CdpPageClient.native_list, []

        def changing(cdp, *a):  # after the safety rules saw the choice
            got = real(cdp, *a)
            if not looked:
                self.js("s.options[1].textContent = '2025-26 Buy now'")
            looked.append(1)
            return got
        with H.mock.patch.object(L.CdpPageClient, "native_list", changing):
            _, seen = self.go_on(pick("2025-26"), H.DONE)
        self.assertIn("the list changed meanwhile", seen[1])
        self.assertEqual(self.js("s.value"), "27")

    def test_one_asked_for_click_opens_the_list_for_the_person(self):
        pressed = []
        with H.mock.patch.object(L.CdpPageClient, "dispatch_click", lambda self, x, y, *a, **k: pressed.append((x, y))):
            self.go_on(H.click(100), H.DONE, step_count=1)
        self.assertTrue(pressed)


def pick(option, key="option", **where):
    return {"action": "select", **(where or {"id": 1}), key: option, "why": "that season"}


class Select(InPage):
    def picked(self):
        return self.js("[s.value, window.n || 0]")

    def test_by_id_or_place_and_by_text_value_or_part(self):
        for act, want in ((pick("2025-26"), "26"), (pick("24", "value"), "24"), (pick("2025", "text"), "26"), (pick(24), "24"), (pick("2025-26", x=100, y=100), "26"), (pick("2023-24", id="[1]"), "24")):
            self.setUp()
            if isinstance(act.get("id"), str):
                act["id"] = int(act["id"].strip("[]"))
            _, seen = self.go_on(act, H.DONE)
            self.assertEqual(self.js("[s.value, window.n]"), [want, 1], act)
            self.assertRegex(seen[1], r"picked '\d{4}-\d\d' in 'Season' changed: \"schedule 2026-27\" became")

    def test_the_page_map_tells_what_a_list_says_and_its_first_choices(self):
        _, seen = self.go_on(H.DONE)
        self.assertRegex(seen[0], r'\[1\]\[list\]Season\(\d+,\d+\)="2026-27" \{2026-27; 2025-26; 2023-24\}')
        self.js("s.innerHTML = ''; for (let y = 2026; y > 2000; y--) s.add(new Option(`${y}-${String(y + 1).slice(2)}`))")
        _, seen = self.go_on(H.DONE)
        self.assertRegex(seen[0], r'="2026-27" \{2026-27; 2025-26; [^}]*; and \d+ more\}')
        self.assertNotIn("<secret>", seen[0])
        self.js("document.body.innerHTML = '<label>Season ' + s.outerHTML + '</label>'; document.body.style.padding = '50px'")
        self.assertEqual([v["name"] for v in self.cdp.page_map()["visible"]], ["Season"])
        self.js("s.style.cssText = 'width:0;height:0;min-width:0;padding:0;border:0'; document.querySelector('label').style.cssText = 'display:block;width:90px;height:30px'")
        self.assertTrue(self.cdp.page_map()["visible"])  # drawn by the page itself: then its label is what one sees
        self.setUp()
        self.js("s.innerHTML = ''; for (let y = 2026; y > 2000; y--) s.add(new Option(`${y}-${String(y + 1).slice(2)}`))")
        _, seen = self.go_on(H.DONE)
        shown = seen[0].split("{")[1].split("}")[0].split("; ")
        self.assertEqual(len(shown) - 1 + int(shown[-1].split()[1]), 26)

    def test_two_lists_with_one_name_or_none_are_both_there(self):
        self.js("""document.body.innerHTML = [0, 1, 2, 3].map((i) => `<select ${i < 2 ? 'aria-label=Amount' : ''} style="position:absolute;top:${60 * i}px;width:90px;height:30px"><option>1<option>2</select>`).join('')""")
        self.assertEqual([(v["name"], v["id"]) for v in self.cdp.page_map()["visible"]], [("Amount", 1), ("Amount", 2), ("1", 3), ("1", 4)])
        self.go_on(pick("2", id=2), H.DONE)
        self.assertEqual(self.js("[...document.querySelectorAll('select')].map((s) => s.value)"), ["1", "2", "1", "1"])
        self.js("document.querySelectorAll('select')[1].add(new Option('Only here'))")
        self.go_on(pick("Only here", id=2), H.DONE)
        self.assertEqual(self.js("[...document.querySelectorAll('select')].map((s) => s.value)"), ["1", "Only here", "1", "1"])

    def test_secret_lists_and_choices_stay_out(self):
        self.js("s.add(new Option('4111 1111 1111 1111', 'c')); s.add(new Option('sk-abcdefghijklmnop1234', 'k'))")
        self.assertNotRegex(str(self.cdp.page_map()), "4111|sk-abc")
        _, seen = self.go_on(H.click(100), pick("nothing"), pick("c"), H.DONE)
        self.assertEqual(self.js("s.value"), "c")
        for said in seen:
            self.assertNotRegex(said, "4111|sk-abc")
        self.assertIn("<secret>", seen[1])
        self.setUp()
        for hide in ("s.autocomplete = 'cc-exp-year'", "s.autocomplete = ''; s.name = 'salary'", "s.name = 'card'", "s.name = 's'; history.replaceState(0, '', '/login')"):
            self.js(hide)
            _, seen = self.go_on(H.DONE)
            self.assertNotIn("2025-26", seen[0].split("\nUI: ")[1], hide)  # the page's own text has every choice, never which one is on
            self.assertNotIn("2025-26", str([v for v in self.cdp.page_map()["visible"]]), hide)
        self.js("history.replaceState(0, '', '/'); s.autocomplete = 'cc-exp-year'")
        _, seen = self.go_on(pick("2025-26", x=100, y=100), H.DONE)
        self.assertIn("there is no [list] that can be used", seen[1])
        self.assertEqual(self.picked(), ["27", 0])

    def test_seasons_are_no_card_number_and_a_card_beside_them_is(self):
        row = "2026-27 2025-26 2024-25 2023-24 1999-00"
        self.assertEqual(W.scrub_secrets(row), row)
        for card in ("4111 1111 1111 1111", "4111-1111-1111-1111", "4111111111111111", "2012 3456 7890 1234", "2221-0012-3412-3456"):
            self.assertEqual(W.scrub_secrets(f"2026-27 {card} 2025-26"), "2026-27 <secret> 2025-26", card)
            self.assertNotRegex(W.scrub_secrets(f"x {card}"), r"\d")

    def test_a_choice_that_is_off_or_a_list_that_is_gone(self):
        def gone(_):
            self.js("s.remove()")
            return pick("2025-26")
        _, seen = self.go_on(pick("2024-25"), pick("25", "value"), pick(""), gone, H.DONE)
        for i in (1, 2):
            self.assertRegex(seen[i], r"NO_CHANGE \(that choice is switched off here, and another one is not what was wanted: '\S+'\. 'Season' is a list, now '2026-27'\. Its choices: 2026-27 \| 2025-26 \| 2023-24\)")
        self.assertIn("no single choice matches: ''", seen[3])
        self.assertIn("NO_CHANGE (list [1] not found)", seen[4])
        self.setUp()
        self.js("s.innerHTML = '<optgroup label=Old disabled><option value=o>1999-00</optgroup><option value=n>2026-27'; s.disabled = false")
        _, seen = self.go_on(pick("1999-00"), H.DONE)
        self.assertIn("switched off", seen[1])
        self.assertEqual(self.picked(), ["n", 0])
        self.js("s.disabled = true")
        _, seen = self.go_on(pick("2026-27", x=100, y=100), {"action": "select", "option": "x"}, H.DONE)
        self.assertIn("there is no [list] that can be used", seen[1])
        self.assertIn("give the id of a [list]", seen[2])

    def test_one_that_a_framework_controls(self):
        # As React does it: an own value setter on the element, one listener at the root, and the state written back after every event
        self.js("""(() => { let state = '27'; const own = Object.getOwnPropertyDescriptor(HTMLSelectElement.prototype, 'selectedIndex');
          window.keep = true; window.seen = [];
          Object.defineProperty(s, 'selectedIndex', { configurable: true, get() { return own.get.call(this); }, set() { seen.push('own setter'); } });
          s.onchange = null;
          for (const type of ['input', 'change']) document.addEventListener(type, (e) => { seen.push(type); if (type === 'input') return; if (keep) state = e.target.value;
            Object.getOwnPropertyDescriptor(HTMLSelectElement.prototype, 'value').set.call(s, state); out.textContent = 'state ' + state; }); })()""")
        _, seen = self.go_on(pick("2023-24"), H.DONE)
        self.assertEqual(self.js("[s.value, out.textContent, seen.join()]"), ["24", "state 24", "input,change"])
        self.assertIn("picked '2023-24' in 'Season' changed:", seen[1])
        self.js("keep = false")
        _, seen = self.go_on(pick("2025-26"), H.DONE)  # it does not take the choice: then nothing was picked
        self.assertEqual(self.js("s.value"), "24")
        self.assertIn("picked '2025-26' in 'Season' -> NO_CHANGE", seen[1])

    def test_two_choices_with_the_same_value(self):
        self.js("s.innerHTML = '<option value=0>Any<option value=0>Red<option value=0>Blue'")
        self.go_on(pick("Blue"), H.DONE)
        self.assertEqual(self.js("s.selectedIndex"), 2)

    def test_a_stop_right_before_it_leaves_the_list_as_it_was(self):
        for where in ("glide", "gate"):
            stop, real = threading.Event(), L.CdpPageClient.is_hidden if where == "glide" else L.CdpPageClient.choose_option

            def late(cdp, *a, real=real, stop=stop):
                stop.set()
                return real(cdp, *a)
            with H.mock.patch.object(L.CdpPageClient, real.__name__, late):
                res, _ = self.go_on(pick("2025-26"), H.DONE, cancel_event=stop)
            self.assertEqual((res["status"], self.picked()), ("preempted", ["27", 0]), where)

    def test_nothing_is_picked_where_nothing_may_be_pressed(self):
        res, _ = self.go_on(pick("2025-26"), H.DONE, safety_mode_fn=lambda: "read_only")
        self.assertEqual((res["status"], res["category"], self.picked()), ("blocked_safety", "read_only", ["27", 0]))

    def test_one_asked_for_choice_is_one_step(self):
        asked = []
        res, vlm = self.go("choose the season 2025-26", pick("2025-26"), pick("2023-24"), H.DONE, path=None, step_count=1, says={"carried_out": lambda *a: asked.append(a) or True})
        self.assertEqual(asked, [])  # plain from the words
        self.assertEqual((res["status"], res.get("ended_by"), len(vlm.prompts), self.picked()), ("done", "step_count", 1, ["26", 1]))
        self.js("s.onchange = null")
        res, vlm = self.go("choose the season 2023-24", pick("2023-24"), H.DONE, path=None, step_count=1)  # nothing else on the page tells of it
        self.assertEqual((res["status"], len(vlm.prompts), self.js("s.value")), ("done", 1, "24"))
        res, vlm = self.go("choose the season 2023-24", pick("2023-24"), pick("2025-26"), H.DONE, path=None, step_count=1)
        self.assertEqual((res["ok"], len(vlm.prompts), self.js("s.value")), (True, 1, "24"))
        self.assertIn("already is '2023-24'", str(res))
        res, vlm = self.go("choose 1999", pick("1999"), {"action": "cannot", "why": "no such season"}, path=None, step_count=1)
        self.assertEqual((res["ok"], res["status"], self.js("s.value")), (False, "cannot", "24"))

    def test_one_further_down_is_brought_into_view_and_picked(self):
        self.js("document.body.innerHTML = document.body.innerHTML.replace('</style>', '#s{top:2500px !important}</style>'); document.body.style.height = '4000px'; " + GAMES)
        far = self.cdp.page_map()["offscreen"]
        at = next(i for i in far if i.get("list"))
        _, seen = self.go_on(lambda _: pick("2025-26", id=next(i["id"] for i in self.cdp.page_map()["offscreen"] if i.get("list"))), H.DONE)
        self.assertRegex(seen[0], r'Offscreen: .*\[\d+\]\[list\]Season="2026-27" \{2026-27; ' if at.get("value") else r"Offscreen: .*\[\d+\]\[list\]Season \{2026-27; ")
        self.assertEqual(self.picked(), ["26", 1])
        self.assertGreater(self.js("scrollY"), 1000)


if __name__ == "__main__":
    unittest.main()
