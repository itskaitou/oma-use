#!/usr/bin/env python3
"""Score the utterance router against the model in ~/.config/oma-use/config.toml. Not part of test/run.sh.

    python3 test/eval_understand.py [-v]

All phrases are made up. "base" was used while writing the prompt; "held-out" was written before its first run
and the prompt was not changed for it.
"""
from __future__ import annotations

import os
import re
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


# On a phone: (words, app on the screen, running request, lanes that are right). Written like BASE and HELD_OUT.
NEWS, CHAT, MUSIC, SHOP, SOCIAL = "News", "Messages", "Music", "Shop", "Social"
PHONE_BASE = [
    ("Is what this person wrote true?", SOCIAL, "", ("ask",)), ("Summarize this thread", SOCIAL, "", ("ask",)), ("What song is this?", MUSIC, "", ("ask",)),
    ("how much is the second one", SHOP, "", ("ask",)), ("what does this mean in English", CHAT, "", ("ask",)),
    ("Scroll down", SOCIAL, "", ("phone_live",)), ("Open the second one", NEWS, "", ("phone_live",)), ("Tap back", SHOP, "", ("phone_live",)),
    ("okay now like this post", SOCIAL, "", ("phone_live",)), ("find the size chart", SHOP, "", ("phone_live",)), ("skip this song", MUSIC, "", ("phone_live",)),
    ("Check my delivery order", SOCIAL, "", ("phone_bg",)), ("Open music and queue some jazz", NEWS, "", ("phone_bg",)),
    ("what's my next meeting", NEWS, "", ("phone_bg",)), ("set a timer for ten minutes", SOCIAL, "", ("phone_bg",)),
    ("On my computer, compare 3 flights to Tokyo", SOCIAL, "", ("remote",)), ("In the background on my PC, check the weather in Oslo for next week", CHAT, "", ("remote",)),
    ("have the desktop download the report", NEWS, "", ("remote",)),
    ("Slower", SOCIAL, "keep scrolling", ("",)), ("Okay stop stop stop", SOCIAL, "keep scrolling", ("",)), ("okay so", NEWS, "", ("",)), ("search for", SHOP, "", ("",)),
]
PHONE_HELD_OUT = [
    ("wait, did she really say that?", NEWS, "", ("ask",)), ("give me the short version of this article", NEWS, "", ("ask",)), ("who is the guy in this picture talking about", SOCIAL, "", ("ask",)),
    ("is this a good price", SHOP, "", ("ask",)), ("translate that last message for me", CHAT, "", ("ask",)), ("which of these is the cheapest", SHOP, "", ("ask",)),
    ("go back", NEWS, "", ("phone_live",)), ("keep scrolling until you see the comments", NEWS, "", ("phone_live",)), ("put the blue one in my cart", SHOP, "", ("phone_live",)),
    ("turn on dark mode in here", SOCIAL, "", ("phone_live",)), ("play the next track", MUSIC, "", ("phone_live",)), ("um, open his profile", SOCIAL, "", ("phone_live",)),
    ("no, the one below it", NEWS, "open the first article", ("phone_live",)), ("queue some jazz", MUSIC, "", ("phone_live",)),
    ("did my package arrive yet", NEWS, "", ("phone_bg",)), ("add milk to my shopping list", SOCIAL, "", ("phone_bg",)), ("put on my workout playlist while I read this", NEWS, "", ("phone_bg",)),
    ("see if there's a table free tonight in the restaurant app", CHAT, "", ("phone_bg",)),
    ("on my laptop, find the cheapest hotel in Porto for May", SOCIAL, "", ("remote",)), ("tell my computer to look up train times to Berlin", CHAT, "", ("remote",)),
    ("use the PC at home to compare these three laptops", SHOP, "", ("remote",)), ("could you do the flight search on my desktop instead", CHAT, "", ("remote",)),
    ("whoa hang on a second", SOCIAL, "open the first post", ("",)), ("a bit faster please", SOCIAL, "keep scrolling", ("",)), ("thanks, that's perfect", CHAT, "", ("",)), ("can you find me", SHOP, "", ("",)),
]


# Spoken corrections: (words, page in front, what goal must have, what it must not have). The first is how a real request for a change went wrong.
TRIPS = "Oslo to Lima | Flights"
CORRECTED = [
    ("hey change it from Rome I mean Oslo to Lima to change it to Rome to Oslo", TRIPS, r"Rome\b.* Oslo", r"\bor\b|, then|and then"),
    ("hey change it from Rome I mean Oslo to Lima to change it to Rome to Oslo", "", r"Rome\b.* Oslo", r"\bor\b|, then|and then"),
    ("change my flight to Rome to Oslo", TRIPS, r"Rome\b.* Oslo", r"\bor\b"), ("make it Paris no wait Bergen to Madrid", TRIPS, r"Bergen\b.* Madrid", r"\bor\b|Paris"),
    ("set the date to March third, sorry, March fifth", "Hotels", r"fifth|5", r"\bor\b|third"), ("search for red shoes I mean blue shoes", "Shop", r"blue", r"\bor\b|\bred\b"),
    ("book a table for two actually four people at seven", "Restaurant", r"four|4", r"\bor\b|\btwo\b"), ("sort it by price or rather by rating", "Shop", r"rating", r"\bor\b|by price"),
    ("send it to Anna I mean Maria", "Mail", r"Maria", r"\bor\b|Anna"), ("find a hotel in Berlin or Hamburg", "Hotels", r"Berlin or Hamburg", r"(?!)"),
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
    good = 0
    for words, page, must, never in CORRECTED:
        got = ask(words, {"running": False, "page_title": page})
        ok = got is not None and bool(re.search(must, got.goal, re.I)) and not re.search(never, got.goal, re.I)
        good += ok
        if not ok or "-v" in sys.argv:
            print("ok  " if ok else "MISS", repr(words), f"on {page!r}, got", got or ask.last_error)
    print(f"corrected: {good}/{len(CORRECTED)}")
    for name, cases in (("phone base", PHONE_BASE), ("phone held-out", PHONE_HELD_OUT)):
        good, ms, lanes = 0, [], {}
        for words, app, running, wanted in cases:
            got = understand.instant(words) or ask(words, {"surface": "android", "current_app": app, "running": bool(running), "active_goal": running})
            if got is not None and got.source == "model":
                ms.append(got.ms)
            ok = got is not None and got.lane in wanted
            good += ok
            hit = lanes.setdefault(wanted[0] or "none", [0, 0])
            hit[0], hit[1] = hit[0] + ok, hit[1] + 1
            if not ok or "-v" in sys.argv:
                print("ok  " if ok else "MISS", repr(words), f"in {app}, wanted", wanted, "got", got or ask.last_error)
        ms.sort()
        print(f"{name}: {good}/{len(cases)} ({', '.join(f'{k} {a}/{b}' for k, (a, b) in lanes.items())}), {len(ms)} model calls, median {ms[len(ms) // 2]:.0f} ms, p95 {ms[int(0.95 * (len(ms) - 1))]:.0f} ms")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
