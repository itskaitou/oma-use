#!/usr/bin/env python3
"""Score the utterance router against the model in ~/.config/oma-use/config.toml. Not part of test/run.sh.

    python3 test/eval_understand.py [-v]

All phrases are made up. "base" was used while writing the prompt; "held-out" was written before its first run
and the prompt was not changed for it.
"""
from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "lib"))
import oma_use_understand as understand  # noqa: E402

GALLERY, SHIRT = "browse through the photo gallery", "click the blue shirt"
NOW = ("task", "replace")  # both start this request right away
# (words, running request, allowed kinds, count for step or None, pace that must be set)
BASE = [
    ("okay stop stop stop", GALLERY, ("stop",), None, ""), ("stop stop stop stop", GALLERY, ("stop",), None, ""),
    ("no no no wait stop", GALLERY, ("stop",), None, ""), ("alright that's enough", GALLERY, ("stop",), None, ""),
    ("okay so", GALLERY, ("ignore",), None, ""), ("um yeah", GALLERY, ("ignore",), None, ""),
    ("thanks that's great", "", ("ignore",), None, ""), ("mom I'll be there in a minute", "", ("ignore",), None, ""),
    ("I want you to", "", ("wait",), None, ""), ("search for", "", ("wait",), None, ""),
    ("slower", GALLERY, ("pace",), None, "slower"), ("okay a bit slower please", GALLERY, ("pace",), None, "slower"),
    ("you can go faster", GALLERY, ("pace",), None, "faster"), ("no, the other one", SHIRT, ("replace",), None, ""),
    ("actually make it the red one", SHIRT, ("replace",), None, ""), ("no I meant the green shirt", SHIRT, ("replace",), None, ""),
    ("and then open the cart", SHIRT, ("queue",), None, ""), ("after that go to checkout", SHIRT, ("queue",), None, ""),
    ("next", "", ("step",), 1, ""), ("okay so next", "", ("step",), 1, ""), ("next photo please", "", ("step",), 1, ""),
    ("zoom out", "", ("step",), 1, ""), ("go back twice", "", ("step",), 2, ""), ("click next three times", "", ("step",), 3, ""),
    ("stop the video", "", ("step",), 1, ""), ("close this tab", "", ("step",), 1, ""),
    ("browse through the photos slowly", "", ("task",), None, "slower"), ("find me a cheap flight to Osaka", "", ("task",), None, ""),
    ("go to the last slide", "", ("task",), None, ""), ("keep clicking next until you see a cat", "", ("task",), None, ""),
    ("go to the first one", "", ("task",), None, ""), ("go to the first photo", "", ("task",), None, ""), ("open the first one", "", ("step",), 1, ""),
    ("click into the top result", "", ("step",), 1, ""), ("one more", "", ("step",), 1, ""), ("go to page one", "", NOW + ("step",), None, ""),
]
ARTICLE, HOTEL = "read the comments on this article", "find a hotel in Lisbon under 200 euros"
HELD_OUT = [
    ("whoa whoa hold on", ARTICLE, ("stop",), None, ""), ("okay you can stop doing that", ARTICLE, ("stop",), None, ""),
    ("stop everything right now", HOTEL, ("stop",), None, ""), ("so yeah anyway", ARTICLE, ("ignore",), None, ""),
    ("hmm interesting", ARTICLE, ("ignore",), None, ""), ("can you pass me the salt", ARTICLE, ("ignore",), None, ""),
    ("could you go to the", "", ("wait",), None, ""), ("I'm looking for a", "", ("wait",), None, ""),
    ("take your time", ARTICLE, ("pace",), None, "slower"), ("hurry up a little", ARTICLE, ("pace",), None, "faster"),
    ("okay regular speed again", ARTICLE, ("pace",), None, "normal"), ("you're flying through these, ease off", GALLERY, ("pace",), None, "slower"),
    ("not Lisbon, Porto", HOTEL, ("replace",), None, ""), ("with a pool too", HOTEL, NOW, None, ""),
    ("when you're done, open the map", HOTEL, ("queue",), None, ""), ("then sort them by rating", HOTEL, ("queue",), None, ""),
    ("previous", "", ("step",), 1, ""), ("all right, now zoom in", "", ("step",), 1, ""), ("scroll down", ARTICLE, ("step",), 1, ""),
    ("hit play", "", ("step",), 1, ""), ("two pages forward", "", ("step",), 2, ""),
    ("cancel the upload on this page", "", ("step", "task"), None, ""), ("open the second result", "", ("step",), 1, ""),
    ("scroll all the way to the bottom", "", ("task",), None, ""), ("compare the first three laptops", "", ("task",), None, ""),
    ("fill in the form with my work address", "", ("task",), None, ""), ("walk me through the slides nice and slow", "", ("task",), None, "slower"),
    ("show me every review with one star", "", ("task",), None, ""), ("sign me up for the newsletter", "", ("task", "step"), None, ""),
]


def correct(got: "understand.Understood | None", kinds: tuple, count: int | None, pace: str) -> bool:
    return got is not None and got.kind in kinds and (count is None or got.count == count) and (not pace or got.pace == pace)


def main() -> int:
    ask = understand.Understander.from_config()
    if ask is None:
        print("No [vlm] model configured")
        return 2
    for name, cases in (("base", BASE), ("held-out", HELD_OUT)):
        good, ms = 0, []
        for words, running, kinds, count, pace in cases:
            got = understand.instant(words) or ask(words, {"running": bool(running), "active_goal": running})
            if got is not None and got.source == "model":
                ms.append(got.ms)
            ok = correct(got, kinds, count, pace)
            good += ok
            if not ok or "-v" in sys.argv:
                print("ok  " if ok else "MISS", repr(words), "wanted", kinds, count or "", pace, "got", got or ask.last_error)
        ms.sort()
        print(f"{name}: {good}/{len(cases)}, {len(ms)} model calls"
              + (f", median {ms[len(ms) // 2]:.0f} ms, p95 {ms[int(0.95 * (len(ms) - 1))]:.0f} ms" if ms else ""))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
