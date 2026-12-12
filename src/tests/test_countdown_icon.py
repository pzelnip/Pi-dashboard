"""Tests for the optional per-event countdown icon helper."""

import unittest

from tests import helpers  # ensures repo root is on sys.path

from countdowns import MAX_ICON_LEN, clean_icon


class CleanCountdownIconTests(unittest.TestCase):
    def test_simple_emoji_kept(self):
        self.assertEqual(clean_icon("🎄"), "🎄")

    def test_whitespace_stripped(self):
        self.assertEqual(clean_icon("  🎂 "), "🎂")

    def test_blank_becomes_empty(self):
        self.assertEqual(clean_icon("   "), "")

    def test_empty_string(self):
        self.assertEqual(clean_icon(""), "")

    def test_none_becomes_empty(self):
        self.assertEqual(clean_icon(None), "")

    def test_non_string_becomes_empty(self):
        self.assertEqual(clean_icon(123), "")

    def test_zwj_sequence_within_limit(self):
        # A family emoji (ZWJ sequence) is several code points but still one glyph.
        family = "👨‍👩‍👧"
        self.assertLessEqual(len(family), MAX_ICON_LEN)
        self.assertEqual(clean_icon(family), family)


if __name__ == "__main__":
    unittest.main()
