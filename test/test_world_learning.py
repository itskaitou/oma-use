#!/usr/bin/env python3
"""World model learning: who a correction is for, when to distill by itself, removing old rules, the command distiller."""
from __future__ import annotations

import isolate  # noqa: F401
import json
import os
import subprocess
import sys
import threading
import time
import unittest
from unittest import mock

from test_world_model import BASE, HOST, LIB, PATCH, WorldCase, step, world

OTHER = "feed.example.org"
EMPTY = {"views": [], "recipes": [], "prefs": []}


def run(rid, goal, *steps, status="done", said=None, url=BASE + "/"):
    """The events of one run. A step is (host, path, action[, more])."""
    out = [{"event": "voice.utterance", "transcript": said or goal, "route_kind": "run"}, {"event": "run.start", "run_id": rid, "goal": goal, "url": url}]
    for i, (host, path, action, *more) in enumerate(steps):
        ev = step(i + 1, path, action, **(more[0] if more else {}))
        out.append({**ev, "run_id": rid, "url": f"https://{host}{path}"})
    return [*out, {"event": "run.end", "run_id": rid, "status": status}]


def corrections(events):
    return {h: [ln for ln in b["lines"] if ln.startswith("USER CORRECTION")] for h, b in world.extract_events(events).items() if b["corrections"]}


CLAR = " — Clarification: "
SMOOTH = run(1, "open deals", (HOST, "/", "click"), (HOST, "/deals/5", "done"))


class TestAttribution(WorldCase):
    def test_correction_skips_a_tab_that_was_only_looked_at(self) -> None:
        text = "Not flats, just houses."
        ev = [*run(1, "find houses", (HOST, "/", "click"), (HOST, "/deals/1", "done")),
              *run(2, "This is no house", (OTHER, "/home", "done")),
              *run(3, "This is no house" + CLAR + text, (OTHER, "/home", "switch_tab"), (HOST, "/deals/1", "done"), said=text)]
        self.assertEqual(corrections(ev), {HOST: [f'USER CORRECTION: "{text}"']})
        got = world.extract_events(ev)
        self.assertFalse(got[OTHER]["signal"])
        self.assertTrue(got[HOST]["signal"])

    def test_correction_goes_to_the_site_the_corrected_run_acted_on(self) -> None:
        ev = [*run(1, "a", (OTHER, "/home", "click"), (HOST, "/", "click")), *run(2, "No, the left one", (OTHER, "/home", "click"))]
        self.assertEqual(list(corrections(ev)), [HOST])

    def test_after_an_idle_run_it_goes_to_where_the_next_run_acts(self) -> None:
        ev = [*run(1, "a", (HOST, "/", "click")), *run(2, "b", (OTHER, "/home", "wait"), (OTHER, "/home", "done")),
              *run(3, "b" + CLAR + "use the left tab", (OTHER, "/home", "click"), (HOST, "/", "click"), said="use the left tab")]
        self.assertEqual(list(corrections(ev)), [OTHER])

    def test_with_only_idle_runs_around_it_goes_to_the_latest_site(self) -> None:
        ev = [*run(1, "a", ("old.example.net", "/", "click")), *run(2, "b", (HOST, "/", "click")), *run(3, "c", (OTHER, "/home", "done")),
              *run(4, "No, not that", (OTHER, "/home", "done"))]
        self.assertEqual(list(corrections(ev)), [HOST])

    def test_no_site_acted_on_means_no_correction(self) -> None:
        idle = run(1, "a", *[(OTHER, "/home", a) for a in ("done", "wait", "switch_tab", "navigate", "back", "refuse")])
        ev = [*idle, {"event": "voice.utterance", "transcript": "No, stop that", "route_kind": "stop"}]
        self.assertEqual(corrections(ev), {})
        self.assertFalse(world.extract_events(ev)[OTHER]["signal"])

    def test_repeats_are_counted_once_per_time_said(self) -> None:
        ev = [*SMOOTH, *run(2, "Slower.", (HOST, "/", "click")), *run(3, "slower", (HOST, "/", "click")),
              *run(4, "slower" + CLAR + "No, too  far", (HOST, "/", "click"), said="No, too far"), *run(5, "You keep opening the same one", (HOST, "/", "click")),
              *run(6, "sort by price", (HOST, "/", "click"))]
        self.assertEqual(corrections(ev)[HOST], ['USER CORRECTION: "Slower." (said 2 times)', 'USER CORRECTION: "No, too far"', 'USER CORRECTION: "You keep opening the same one"'])

    def test_a_long_session_keeps_every_correction_and_its_end(self) -> None:
        ev = [*SMOOTH, *run(2, "No, houses only", (HOST, "/", "click"))]
        for i in range(400):
            ev += run(10 + i, f"look at number {i}", (HOST, f"/deals/{'x' * 40}", "click", {"title": f"Item {i}"}))
        b = world.extract_events(ev)[HOST]
        text = world._event_text(b)
        self.assertGreater(len("\n".join(b["lines"])), 2 * world.MAX_EVENT_CHARS)
        self.assertLessEqual(len(text), world.MAX_EVENT_CHARS + 1)
        self.assertTrue(text.startswith('USER CORRECTION: "No, houses only"\n'))
        self.assertIn("look at number 399", text)
        self.assertNotIn("look at number 0\"", text)

    def test_corrections_count_towards_the_limit(self) -> None:
        ev = []
        for i in range(60):
            ev += run(i, f"No, {i} " + "word " * 25, *[(HOST, f"/deals/{'x' * 40}", "click", {"title": f"Item {i} {j}"}) for j in range(5)])
        text = world._event_text(world.extract_events(ev)[HOST])
        self.assertEqual(text.count("USER CORRECTION"), world.MAX_CORRECTIONS)
        self.assertLessEqual(len(text), world.MAX_EVENT_CHARS + 1)

    def test_equal_steps_in_a_row_become_one_line(self) -> None:
        b = world.extract_events(run(1, "look", *[(HOST, "/", "scroll")] * 5, (HOST, "/", "done")))[HOST]
        self.assertEqual(world._event_text(b).split("\n"), ['RUN goal="look" result=done', "  / [Shop] scroll (x5)", "  / done"])

    def test_waiting_is_not_a_dead_click(self) -> None:
        for action, dead in (("wait", False), ("click", True)):
            b = world.extract_events(run(1, "x", (HOST, "/", action), (HOST, "/", "click", {"diff": 0.1})))[HOST]
            self.assertEqual(b["friction"], dead, action)

    def test_prompt_rules(self) -> None:
        for part in ("never the title or name of one item", "clearly meant for another website", '"remove":{"views":["id"]'):
            self.assertIn(part, world._SYSTEM)


class TestSmart(WorldCase):
    def why(self, events, stored=PATCH, pruned=()):
        return world.needs_distill(HOST, world.extract_events(events)[HOST], stored and world.merge_patch(HOST, None, stored), pruned)

    def test_triggers(self) -> None:
        self.assertEqual(self.why(SMOOTH), "")
        self.assertEqual(self.why(SMOOTH, None), "new_host")
        self.assertEqual(self.why(run(1, "x", (HOST, "/", "done")), None), "", "only looked at")
        self.assertEqual(self.why(run(1, "x", (HOST, "/account", "click"))), "novel_view")
        self.assertEqual(self.why(run(1, "x", (HOST, "/account", "done"))), "", "a page it only ended on")
        self.assertEqual(self.why(SMOOTH, pruned={HOST}), "pruned_rule")
        self.assertEqual(self.why(SMOOTH, pruned={OTHER}), "")
        self.assertEqual(self.why([*SMOOTH, *run(2, "No, the other one", (HOST, "/", "click"))]), "correction")
        dead = run(1, "x", (HOST, "/", "click"), (HOST, "/", "click", {"diff": 0.1}))
        stale = run(1, "x", (HOST, "/", "click", {"outcome": "ABORTED_STALE_CLICK"}))
        swing = run(1, "x", (HOST, "/", "click"), (HOST, "/", "click"))
        swing[3]["visual_pingpong"] = True
        for ev in (dead, stale, swing):
            self.assertEqual(self.why(ev), "friction")

    def auto(self, events, name, reply=PATCH):
        self.calls = []

        def model(user):
            self.calls.append(user)
            return json.dumps(reply)
        latest = os.path.join(self.td, "oma-use", "sessions", "latest")
        if os.path.islink(latest):
            os.unlink(latest)
        return world.auto_distill(self.session(events, name), call=model)

    def mode(self, value='"smart"'):
        with open(self.cfg, "w") as fh:
            fh.write(f"[world]\nauto_distill = {value}\n")

    def logged(self):
        with open(os.path.join(self.td, "oma-use", "events.jsonl")) as fh:
            return [json.loads(x) for x in fh]

    def test_a_smooth_repeat_costs_no_call(self) -> None:
        self.mode()
        first = self.auto(SMOOTH, "a")
        self.assertEqual((first["status"], first["hosts"][HOST], len(self.calls)), ("learned", {"status": "learned", "why": "new_host"}, 1))
        again = self.auto(SMOOTH, "b")
        self.assertEqual((again["ok"], again["status"], again["hosts"][HOST], self.calls), (True, "skipped_smooth", {"status": "skipped_smooth"}, []))
        self.assertEqual([(e["event"], e["session"], e["status"]) for e in self.logged()], [("world.distill_auto", "a", "learned"), ("world.distill_auto", "b", "skipped_smooth")])
        self.mode('"always"')
        self.assertEqual((self.auto(SMOOTH, "c")["status"], len(self.calls)), ("unchanged", 1))
        self.mode("true")
        self.assertEqual((self.auto(SMOOTH, "e")["mode"], self.calls), ("smart", []))
        self.mode("false")
        self.assertEqual((self.auto(SMOOTH, "d")["status"], self.calls), ("off", []))

    def test_a_page_without_a_view_is_asked_about_once(self) -> None:
        self.mode()
        odd = run(1, "x", (HOST, "/account", "click"))
        self.assertEqual(self.auto(odd, "a", {})["hosts"][HOST]["status"], "unchanged")
        self.assertEqual(world.load_world(HOST)["seen"], ["/account"])
        self.assertEqual(self.auto(odd, "b", {})["status"], "skipped_smooth")
        self.assertEqual(self.auto(run(1, "x", (HOST, "/help", "click")), "c", {"views": [{"id": "account", "url_pattern": "/*", "landmark": ""}]})["status"], "learned")
        self.assertNotIn('"seen"', self.calls[0])
        self.assertNotIn("seen", world.load_world(HOST), "both pages have a view now")

    def test_two_misses_cause_one_distill(self) -> None:
        self.mode()
        self.store()
        for _ in range(2):
            world.record_outcome(HOST, "transition", "Deals", "home", hit=False)
        self.assertEqual(world.load_world(HOST)["pruned"], ["transition: Deals"])
        got = self.auto(SMOOTH, "a", {})
        self.assertEqual(got["hosts"][HOST]["why"], "pruned_rule")
        self.assertIn("FAILED TWICE:\ntransition: Deals\n", self.calls[0])
        self.assertNotIn("pruned", world.load_world(HOST))
        self.assertEqual(self.auto(SMOOTH, "b", {})["status"], "skipped_smooth")

    def test_a_rule_pruned_during_the_call_is_kept_for_the_next_one(self) -> None:
        self.store()
        with mock.patch.object(world, "extract_json_object", lambda raw: [world.record_outcome(HOST, "transition", "Deals", "home", hit=False) for _ in range(2)] and {}):
            world.distill_session(self.session(SMOOTH), call=lambda u: "{}")
        self.assertEqual(world.load_world(HOST)["pruned"], ["transition: Deals"])

    def test_an_error_is_logged_and_may_be_tried_again(self) -> None:
        self.mode()
        d = self.session(SMOOTH, "a")
        bad = world.auto_distill(d, call=lambda u: "sorry")
        self.assertEqual((bad["ok"], bad["status"]), (False, "error"))
        self.assertFalse(world.auto_distill(os.path.join(self.td, "gone"))["ok"])
        self.assertEqual(world.auto_distill(d, call=lambda u: json.dumps(PATCH))["status"], "learned")
        self.assertEqual([e["status"] for e in self.logged()], ["error", "error", "learned"])

    def test_one_session_is_learned_from_once(self) -> None:
        self.mode()
        d, began, go, calls = self.session(SMOOTH, "a"), threading.Event(), threading.Event(), []

        def slow(user):
            calls.append(1)
            began.set()
            go.wait(10)
            return json.dumps(PATCH)
        got = []
        t = threading.Thread(target=lambda: got.append(world.auto_distill(d, call=slow)))
        t.start()
        began.wait(10)
        self.assertEqual(world.auto_distill(d, call=slow)["status"], "skipped_duplicate", "while the first one runs")
        os.unlink(os.path.join(os.path.dirname(d), "latest"))
        b = self.session(run(1, "x", (HOST, "/account", "click")), "b")
        t2 = threading.Thread(target=lambda: got.append(world.auto_distill(b, call=slow)))
        t2.start()
        time.sleep(0.4)
        self.assertEqual(len(calls), 1, "another session waits for its turn")
        go.set()
        t.join(10)
        t2.join(10)
        self.assertEqual([(g["session"], g["status"]) for g in got], [("a", "learned"), ("b", "unchanged")])
        for x in (d, b):
            self.assertEqual(world.auto_distill(x, call=slow)["status"], "skipped_duplicate", "and after it")
        self.assertEqual(len(calls), 2)

    def test_it_does_not_wait_for_ever(self) -> None:
        self.mode()
        a = self.session(SMOOTH, "a")
        with world._auto_turn("other"), mock.patch.object(world, "AUTO_WAIT_S", 0.0):
            got = world.auto_distill(a, call=lambda u: self.fail("not its turn"))
        self.assertEqual((got["status"], got["ok"]), ("error", False))

    def test_cli_auto(self) -> None:
        d = self.session(SMOOTH, "a")
        cmd = [sys.executable, os.path.join(LIB, "oma_use_world.py"), "distill", "--auto", d]
        self.assertEqual(subprocess.run(cmd, capture_output=True, text=True).stdout, "off: a\n")
        with open(self.cfg, "w") as fh:
            fh.write(f'[world]\nauto_distill = "smart"\ndistiller_cmd = ["{sys.executable}", "-c", "print({{}})"]\n')
        self.assertIn('"status": "unchanged"', subprocess.run([*cmd, "--dry-run", "--json"], capture_output=True, text=True).stdout)
        self.assertFalse(os.path.exists(world.world_dir()))
        self.assertEqual(subprocess.run(cmd, capture_output=True, text=True).stdout, "unchanged: a\n")
        self.assertEqual(self.logged()[-1]["hosts"], {HOST: {"status": "unchanged", "why": "new_host"}})


class TestRemove(WorldCase):
    def test_a_redesign_replaces_old_views_and_rules(self) -> None:
        old = self.store()
        new = world.merge_patch(HOST, old, {
            "remove": {"views": ["Deals"], "traps": ["chat bubble opens a sales bot!"], "recipes": ["Filter deals by price"], "prefs": ["not there"]},
            "views": [{"id": "offers", "url_pattern": "/offers", "landmark": "All offers"}, {"id": "home", "url_pattern": "/", "landmark": "Featured",
                       "transitions": [{"control": "Offers", "next_view": "offers"}]}],
        }, {"/", "/offers"})
        self.assertEqual([v["id"] for v in new["views"]], ["home", "offers"])
        home = new["views"][0]
        self.assertEqual(([t["control"] for t in home["transitions"]], home["traps"], new["recipes"]), (["Offers"], [], []), "the way to the old view goes too")
        self.assertEqual([p["rule"] for p in new["prefs"]], ["sort by lowest price first"])

    def test_removed_and_given_again_starts_over(self) -> None:
        old = self.store()
        old["recipes"][0]["hits"] = 5
        self.assertEqual(world.merge_patch(HOST, old, {**PATCH, "remove": {"recipes": ["filter deals by price"]}})["recipes"][0]["hits"], 0)

    def test_a_broken_remove_changes_nothing(self) -> None:
        old = self.store()
        for bad in (None, "all", ["home"], {"views": "home"}, {"views": [1, None, {"id": "home"}, ""], "traps": {}, "prefs": [""], "recipes": 3}, {"scope": ["x"]}):
            self.assertEqual(world.merge_patch(HOST, old, {"remove": bad}), old, bad)

    def test_typed_words_do_not_stop_a_removal(self) -> None:
        self.store({"prefs": [{"rule": "sort by price"}]})
        ev = run(1, "x", (HOST, "/", "click_type", {"text": "price"}), (HOST, "/", "done"))
        world.distill_session(self.session(ev), call=lambda u: '{"remove":{"prefs":["sort by price"]}}')
        self.assertEqual(world.load_world(HOST)["prefs"], [])


class TestScope(WorldCase):
    def test_old_files_get_a_scope_and_others_keep_theirs(self) -> None:
        self.store()
        with open(world._path(HOST)) as fh:
            raw = json.load(fh)
        self.assertEqual(raw["scope"], f"web:{HOST}")
        for given, want in ((None, f"web:{HOST}"), ("app:org.example.Files", "app:org.example.Files"), ("https://x.example/a", f"web:{HOST}"), (5, f"web:{HOST}")):
            raw.pop("scope", None)
            if given is not None:
                raw["scope"] = given
            with open(world._path(HOST), "w") as fh:
                json.dump(raw, fh)
            got = world.load_world(HOST)
            self.assertEqual((got["scope"], [v["id"] for v in got["views"]]), (want, ["home", "deals"]))
        self.assertEqual(world.merge_patch(HOST, None, {**EMPTY, "scope": "app:evil"})["scope"], f"web:{HOST}", "a model does not choose it")


FAKE = """import json, os, sys
with open({log!r}, "w") as fh:
    json.dump({{"argv": sys.argv[1:], "stdin": sys.stdin.read(), "cwd": os.getcwd(), "files": os.listdir()}}, fh)
print({reply!r})
sys.stderr.write("token=abc123 went wrong")
sys.exit({code})
"""


class TestApps(WorldCase):
    """Android apps and desktop windows beside websites."""

    def test_places(self) -> None:
        self.assertEqual(world.android_url("com.example.app", ".ui.NoteListActivity"), "android://com.example.app/note-list-activity")
        for given, want in (("android://com.example.app/note-list", "android:com.example.app"), ("android:com.example.app", "android:com.example.app"), ("app:org.gnome.Nautilus", "app:org.gnome.nautilus"),
                            ("https://www.example.com/a", "example.com")):
            self.assertEqual(world.normalize_host(given), want)
        self.assertEqual(world.url_path("android://com.example.app/note-list"), "/note-list")

    def test_each_has_its_own_file_and_scope(self) -> None:
        for host in ("android:com.example.app", "app:foot", HOST):
            self.store(host=host)
        self.assertEqual(sorted(world.list_hosts()), sorted(["android:com.example.app", "app:foot", HOST]))
        self.assertEqual([world.load_world(h)["scope"] for h in ("android:com.example.app", "app:foot", HOST)], ["android:com.example.app", "app:foot", f"web:{HOST}"])

    def test_a_desktop_app_is_learned_by_its_control_and_not_by_what_changed(self) -> None:
        ev = run(1, "open downloads", (HOST, "/", "click", {"control": "Downloads", "outcome": "clicked Downloads changed: private-file.pdf"}), (HOST, "/", "done"))
        for e in ev:
            if e["event"] == "run.step":
                e["url"] = "app:org.gnome.nautilus"
        said = repr(world.extract_events(ev))
        self.assertIn("Downloads", said)
        self.assertNotIn("private-file", said)

    def test_the_distiller_is_told_what_it_looks_at(self) -> None:
        self.assertEqual(world._system_for(HOST), world._SYSTEM)
        self.assertNotEqual(world._system_for("android:com.example.app"), world._SYSTEM)


class TestCommand(WorldCase):
    def setUp(self) -> None:
        super().setUp()
        self.log, self.bin = os.path.join(self.td, "log"), os.path.join(self.td, "bin")
        os.mkdir(self.bin)

    def fake(self, reply=json.dumps(PATCH), code=0, name="fake"):
        path = os.path.join(self.bin, name)
        with open(path, "w") as fh:
            fh.write(f"#!{sys.executable}\n" + FAKE.format(log=self.log, reply=reply, code=code))
        os.chmod(path, 0o755)
        return path

    def config(self, cmd, more=""):
        with open(self.cfg, "w") as fh:
            fh.write(f"[world]\ndistiller_cmd = {json.dumps(cmd)}\n{more}\n")

    def distill(self, **kw):
        latest = os.path.join(self.td, "oma-use", "sessions", "a")
        d = latest if os.path.isdir(latest) else self.session(SMOOTH, "a")
        return world.distill_session(d, dry_run=True, **kw)

    def ran(self):
        with open(self.log) as fh:
            return json.load(fh)

    def test_arguments_are_never_read_by_a_shell(self) -> None:
        nasty = f"$(touch {self.td}/pwned); `id` | x"
        self.config([self.fake(), nasty, "--m={model}"], 'distiller_model = "big; touch pwned"')
        res = self.distill()
        self.assertEqual((res["ok"], res["model"], res["hosts"][HOST]["status"]), (True, "big; touch pwned", "would_learn"))
        got = self.ran()
        self.assertEqual(got["argv"], [nasty, "--m=big; touch pwned", "--system-prompt", world._SYSTEM])
        self.assertTrue(got["stdin"].startswith("CURRENT MODEL:\n"))
        self.assertIn('RUN goal="open deals"', got["stdin"])
        self.assertEqual(got["files"], [], "an empty folder of its own")
        self.assertFalse(os.path.exists(got["cwd"]))
        self.assertFalse(os.path.exists(os.path.join(self.td, "pwned")))
        self.config([self.fake(), "-s", "{system}"], 'distiller_model = "m"')
        self.distill(distiller_model="other")
        self.assertEqual(self.ran()["argv"], ["-s", world._SYSTEM, "--model", "other"])

    def test_claude_preset_has_no_tools_or_user_settings(self) -> None:
        self.fake(name="claude")
        self.config("claude-cli", 'distiller_model = "some-model"')
        with mock.patch.dict(os.environ, {"PATH": self.bin}):
            self.assertTrue(self.distill()["ok"])
        argv = self.ran()["argv"]
        for flag, value in (("--tools", ""), ("--setting-sources", ""), ("--model", "some-model"), ("--effort", "low"), ("--system-prompt", world._SYSTEM)):
            self.assertEqual(argv[argv.index(flag) + 1], value, flag)
        for flag in ("-p", "--strict-mcp-config", "--no-session-persistence", "--disable-slash-commands"):
            self.assertIn(flag, argv)
        self.assertNotIn("--effort", world._distiller_argv(("claude-cli",), "", "none"))
        self.assertNotIn("--model", world._distiller_argv(("claude-cli",), "", "none"))

    def test_failures_are_reported_and_save_nothing(self) -> None:
        cases = [([self.fake(code=3)], "ended with code 3: <secret>"), ([os.path.join(self.td, "nope")], "cannot run the distiller nope"),
                 ([self.bin], "cannot run"), ([self.fake("", name="quiet")], "did not return JSON"), (["a\0b"], "bad argument")]
        for cmd, want in cases:
            self.config(cmd)
            res = self.distill()
            self.assertFalse(res["ok"])
            self.assertIn(want, res["hosts"][HOST]["error"])
            self.assertNotIn("abc123", json.dumps(res))
        self.assertEqual(world.list_hosts(), [])

    def test_a_hanging_command_is_stopped_with_its_children(self) -> None:
        pidfile = os.path.join(self.td, "pid")
        self.config(["/bin/sh", "-c", f"sleep 60 & echo $! > {pidfile}; wait", "x"], "distiller_timeout_s = 1")
        t0 = time.monotonic()
        res = self.distill()
        self.assertLess(time.monotonic() - t0, 10)
        self.assertIn("took longer than 1 s", res["hosts"][HOST]["error"])
        with open(pidfile) as fh:
            pid = int(fh.read())
        for _ in range(50):
            try:
                with open(f"/proc/{pid}/stat") as fh:
                    if fh.read().rsplit(")", 1)[1].split()[0] == "Z":
                        break
            except OSError:
                break
            time.sleep(0.05)
        else:
            self.fail("its child still runs")

    def test_a_bad_setting_does_not_fall_back_to_another_model(self) -> None:
        for bad in ("claude -p", [""], ["x", 5], 7, True):
            self.config(bad)
            with self.assertRaisesRegex(RuntimeError, "distiller_cmd must be"):
                self.distill()
        for none in ("", []):
            self.config(none)
            self.assertEqual(world.load_world_config().distiller_cmd_error, "")

    def test_a_server_given_by_hand_wins(self) -> None:
        self.config([self.fake()])
        res = self.distill(distiller_url="http://127.0.0.1:9/v1", distiller_model="m")
        self.assertFalse(res["ok"])
        self.assertFalse(os.path.exists(self.log))

    def test_timeout_setting(self) -> None:
        for given, want in (("5", 5.0), ("0", 1.0), ("99999", 1800.0), ('"x"', 240.0), ("true", 240.0)):
            self.config([], f"distiller_timeout_s = {given}")
            self.assertEqual(world.load_world_config().distiller_timeout_s, want)


if __name__ == "__main__":
    unittest.main()
