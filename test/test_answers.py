"""An answer is kept and shown whole, and a model that only thinks aloud ends a run without a crash."""
import isolate  # noqa: F401  first: keeps logs out of ~/.local/state
import os
import subprocess
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "lib"))
import oma_use_cdp_live as L  # noqa: E402
import oma_use_voice as voice  # noqa: E402
import oma_used_hud as hud  # noqa: E402
import test_harness_steps as H  # noqa: E402

ANSWER = "The five highest-grossing animated films are: " + "; ".join(f"{n}) Film number {n} (20{10 + n}), about ${n}.1 billion" for n in range(1, 10)) + ". END"
PROSE = "I need to go back many months to reach March 2024. Let me click the back arrow repeatedly."


class Note(unittest.TestCase):
    def test_a_long_note_wraps_and_loses_nothing(self):
        def wide(t):
            return len(t) * 8.0
        for canvas in (3440, 500):
            lines, w, h = hud.note_layout(ANSWER, wide, canvas)
            self.assertEqual(" ".join(lines), ANSWER)
            self.assertLessEqual(max(map(wide, lines)) + 42, w)
            self.assertLessEqual(w, min(hud.NOTE_WIDTH, canvas - 40))
            self.assertEqual(h, 32 + 20 * (len(lines) - 1))
        self.assertEqual(hud.note_layout("Done", wide, 3440), (["Done"], 80.0, 32.0))
        url = "https://example.com/" + "a" * 400
        self.assertEqual("".join(hud.note_layout(url, wide, 1000)[0]), url)

    def test_the_marks_before_a_note_are_drawn_not_boxed(self):
        try:
            import cairo
            import gi
            gi.require_version("PangoCairo", "1.0")
            from gi.repository import PangoCairo
        except (ImportError, ValueError):
            self.skipTest("no Pango here")
        cr = cairo.Context(cairo.ImageSurface(cairo.FORMAT_ARGB32, 40, 40))
        for mark in "✓▶↻⚠":
            if not subprocess.run(["fc-list", f":charset={ord(mark):x}", "family"], capture_output=True, text=True).stdout:
                continue  # no font here has it
            layout = hud._text_layout(PangoCairo.create_context(cr), mark, 14)
            self.assertEqual(layout.get_unknown_glyphs_count(), 0, mark)

    def test_drawn_text_starts_on_its_baseline_and_is_as_wide_as_measured(self):
        try:
            import cairo
            surf = cairo.ImageSurface(cairo.FORMAT_A8, 300, 60)
            hud.draw_text(cairo.Context(surf), "Hello", 20, 40, 14)
        except (ImportError, ValueError):
            self.skipTest("no Pango here")
        surf.flush()
        data, stride = surf.get_data(), surf.get_stride()
        inked = [(x, y) for y in range(60) for x in range(300) if data[y * stride + x]]
        xs, ys = [x for x, _ in inked], [y for _, y in inked]
        self.assertGreaterEqual(min(xs), 19)
        self.assertLessEqual(max(xs), 21 + hud.text_width("Hello", 14))
        self.assertGreater(min(ys), 25)
        self.assertLessEqual(max(ys), 41)

    def test_voice_shows_the_whole_answer_long_enough_to_read(self):
        shown = []
        for summary in (ANSWER, "ok"):
            voice.VoiceController(
                cfg=voice.VoiceConfig(annotate=True, pointer_aware=False), mode="live", asr_client=mock.Mock(),
                rpc_fn=lambda m, p=None: shown.append(p) if m == "annotate.show" else {"ok": True},
                live_run_fn=lambda **k: {"ok": True, "status": "done", "summary": summary}, find_tab_fn=lambda *a, **k: {"title": "T", "url": "u", "screen_label": ""},
            ).handle_utterance("Which films", async_run=False)
        full, short = [p for p in shown if p["text"].startswith("✓")]
        self.assertEqual(full["text"], "✓ " + ANSWER)
        self.assertEqual(hud.AnnotationStore().show(text=full["text"], ttl=full["ttl"])["text"], full["text"])
        self.assertGreater(full["ttl"], 15)
        self.assertEqual(short["ttl"], 5.0)


class Prose(unittest.TestCase):
    def ask(self, *replies):
        bodies = []

        def chat(client, body):
            bodies.append(body)
            reply = replies[len(bodies) - 1]
            if isinstance(reply, Exception):
                raise reply
            return {"choices": [{"message": {"content": reply}}]}, 1.0
        with mock.patch.object(L.LiveCuaVlmClient, "_post_chat", chat):
            try:
                return L.LiveCuaVlmClient("http://127.0.0.1:9", "m").next_action("Goal", b"x", 800, 600), bodies
            except Exception as exc:
                return exc, bodies

    def test_the_second_try_is_held_to_json(self):
        got, bodies = self.ask(PROSE, '{"action":"back"}')
        self.assertEqual(got["action"], "back")
        self.assertEqual([b.get("response_format") for b in bodies], [None, {"type": "json_object"}])
        # A server without JSON mode: refused, tried without the `reasoning` field in case that was it, then without JSON mode.
        no_json = RuntimeError("HTTP 400: no json mode")
        got, bodies = self.ask(PROSE, no_json, no_json, '{"action":"back"}')
        self.assertEqual((got["action"], ["response_format" in b for b in bodies]), ("back", [False, True, True, False]))
        got, bodies = self.ask(PROSE, ConnectionError("gone"))
        self.assertEqual((type(got), len(bodies)), (ConnectionError, 2))
        self.assertIsInstance(self.ask(PROSE, PROSE)[0], L.NoAction)


class LongGoal(unittest.TestCase):
    def test_the_checks_see_every_part_of_a_long_goal(self):
        goal = "Find these six facts. " + " ".join(f"{n}) the full name, version and release date of project number {n}, only if it is still maintained in this year;" for n in range(1, 7)) + " Report ALL SIX."
        self.assertGreater(len(goal), 600)
        asked = []

        def chat(client, body):
            content = body["messages"][0]["content"]
            asked.append(content if isinstance(content, str) else content[0]["text"])
            return {"choices": [{"message": {"content": '{"asked":"six facts","missing":"none","carried_out":true}'}}]}, 1.0
        with mock.patch.object(L.LiveCuaVlmClient, "_post_chat", chat):
            vlm = L.LiveCuaVlmClient("http://127.0.0.1:9", "m")
            self.assertEqual(vlm.still_missing(goal, "1) ... 6)", "s", "p", "t", b"x"), (True, ""))
            self.assertTrue(vlm.carried_out(goal, "clicked"))
        for prompt in asked:
            self.assertIn(f'"{goal}"', prompt)
        self.assertEqual(len(asked), 2)


class InBrowser(H.Browser):
    def test_the_result_has_the_whole_answer(self):
        res, _ = self.go("which films", {"action": "done", "summary": ANSWER})
        self.assertEqual((res["ok"], res["summary"]), (True, ANSWER))

    def test_prose_twice_ends_the_run_and_keeps_its_steps(self):
        def lost(prompt):
            raise L.NoAction(f"LiveCuaVLM returned non-JSON: {PROSE!r}")
        res, _ = self.go("find a hotel", H.click(40), lost)
        self.assertEqual((res["ok"], res["status"], len(res["steps"])), (False, "error", 1))
        self.assertEqual(res["error"], "The model did not say what to do next")


if __name__ == "__main__":
    unittest.main()
