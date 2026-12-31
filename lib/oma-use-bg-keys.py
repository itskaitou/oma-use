#!/usr/bin/env python3
"""Type into an X11 window of the hidden display with a plain US keyboard.

wtype makes up a key table for each call ("V" is key 9, "R" key 10, ...). Wayland apps follow it; Wine, Proton and
many games keep reading keys by their usual place, so they see Escape and digits. Here every key keeps its usual place.

  oma-use-bg-keys.py type TEXT
  oma-use-bg-keys.py key COMBO...
Exit 3: something here is not on a US keyboard, nothing was sent, use wtype.
"""
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import oma_used_wayland as W  # noqa: E402

NOT_HERE = 3


def known(combo: str) -> bool:
    *mods, key = [p.strip() for p in combo.split("+")]
    return all(m.lower() in W.MOD_NAME_MAP for m in mods) and (
        key in W.ASCII_KEYMAP or key.lower() in W.SPECIAL_KEYS or key.lower() in W.MOD_NAME_MAP)


def main(argv: list[str]) -> int:
    what, args = (argv[0] if argv else ""), argv[1:]
    if what not in ("type", "key") or not args:
        print(__doc__, file=sys.stderr)
        return 2
    text = " ".join(args)
    if not (all(c in W.ASCII_KEYMAP for c in text) if what == "type" else all(map(known, args))):
        return NOT_HERE
    if W._resolve_xkb_keymap_bytes() == W._MINIMAL_US_XKB.encode() + b"\0":
        return NOT_HERE  # xkbcli or xkbcomp is missing, and Xwayland can crash on the short table
    keys = W.WaylandVirtualInput(os.path.join(os.environ["XDG_RUNTIME_DIR"], os.environ["WAYLAND_DISPLAY"]))
    try:
        keys.connect()
        if not keys.has_virtual_keyboard:
            return NOT_HERE
        time.sleep(0.04)  # the app hears of the new keyboard first
        if what == "type":
            keys.type_text(text, char_delay_ms=4)
        else:
            for combo in args:
                keys.key(combo)
                time.sleep(0.04)
    finally:
        keys.close()
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
