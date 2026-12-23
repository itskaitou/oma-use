#!/usr/bin/env python3
"""`bg read` must return the text of unnamed text widgets (a GTK3 TextView).

With the GI AT-SPI bindings, get_text_iface() returns the Accessible itself, and
Accessible's own deprecated get_text() takes no range. Calling ti.get_text(0, n)
raised TypeError, was swallowed, and a TextView (no accessible name) read as
nothing. These fakes copy that shape exactly.
"""
from __future__ import annotations

import isolate  # noqa: F401
import importlib.util
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("oma_use_a11y", ROOT / "lib" / "oma-use-a11y.py")
a11y = importlib.util.module_from_spec(spec)
spec.loader.exec_module(a11y)


class FakeStates:
    def contains(self, _state):
        return True


class FakeNode:
    def __init__(self, role, name="", text=None, children=()):
        self.role, self.name, self.text, self.children = role, name, text, list(children)

    def get_role_name(self):
        return self.role

    def get_name(self):
        return self.name

    def get_state_set(self):
        return FakeStates()

    def get_child_count(self):
        return len(self.children)

    def get_child_at_index(self, i):
        return self.children[i]

    def get_component_iface(self):
        return None

    def get_text_iface(self):
        return self if self.text is not None else None

    def get_text(self):  # Atspi.Accessible.get_text: deprecated, takes no range
        raise AssertionError("Accessible.get_text() is not the Text interface")


class FakeText:
    @staticmethod
    def get_character_count(node):
        return len(node.text)

    @staticmethod
    def get_text(node, start, end):
        return node.text[start:end]


class FakeAtspi:
    Text = FakeText

    class StateType:
        SHOWING = "showing"
        VISIBLE = "visible"

    def __init__(self, desktop):
        self.desktop = desktop

    def get_desktop(self, _n):
        return self.desktop


def read(app):
    desktop = FakeNode("desktop frame", children=[app])
    with mock.patch.object(a11y, "_load_atspi", return_value=FakeAtspi(desktop)):
        return a11y.collect_text("", windows=[])


class ReadTextView(unittest.TestCase):
    def test_unnamed_textview_text_is_read(self):
        view = FakeNode("text", name="", text="Alpha line one\nBravo line two")
        app = FakeNode("application", name="tv.py", children=[FakeNode("frame", name="TV", children=[view])])
        self.assertEqual([c["text"] for c in read(app)], ["Alpha line one Bravo line two"])

    def test_label_still_falls_back_to_name(self):
        label = FakeNode("label", name="Just a label")
        app = FakeNode("application", name="lbl", children=[FakeNode("frame", name="L", children=[label])])
        self.assertEqual([c["text"] for c in read(app)], ["Just a label"])

    def test_oversized_text_is_skipped_not_raised(self):
        big = FakeNode("text", name="", text="x" * 3000)
        self.assertEqual(a11y.read_text_iface(FakeAtspi(None), big), "")


if __name__ == "__main__":
    unittest.main()
