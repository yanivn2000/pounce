"""Tests for db.products_catalog.gtin14 — the Product ID sent in the Walmart
WFS box-content file.

Run from the repo root:  python3 -m unittest tests.test_gtin14

The export used to prepend "00" to whatever the catalog held, so the car-mat
coasters' EAN-13 (7290013682222) went out as 15 digits. Every code must come
out as exactly 14 digits with a valid check digit, or as "" (no number) —
never as a wrong number.
"""
import unittest

import streamlit.logger
streamlit.logger.set_log_level("error")

from db.products_catalog import gtin14   # noqa: E402


class Gtin14(unittest.TestCase):
    def test_upc_a_is_padded_to_14(self):
        self.assertEqual(gtin14("859123007874"), "00859123007874")   # GIFFTED_062
        self.assertEqual(gtin14("860016824409"), "00860016824409")   # GIFFTED_2705

    def test_ean13_is_padded_once_not_twice(self):
        self.assertEqual(gtin14("7290013682222"), "07290013682222")   # car coasters

    def test_gtin14_and_gtin8_pass_through(self):
        self.assertEqual(gtin14("00627843804925"), "00627843804925")
        self.assertEqual(gtin14("96385074"), "00000096385074")

    def test_separators_and_spaces_are_dropped(self):
        self.assertEqual(gtin14(" 8 60014 86375 2 "), "00860014863752")
        self.assertEqual(gtin14("859123-007874"), "00859123007874")

    def test_numbers_read_back_from_a_spreadsheet(self):
        self.assertEqual(gtin14(859123007874), "00859123007874")

    def test_wrong_check_digit_gives_nothing(self):
        self.assertEqual(gtin14("859123007875"), "")

    def test_empty_or_wrong_length_gives_nothing(self):
        for code in (None, "", "   ", "12345", "85912300787", "123456789012345"):
            with self.subTest(code=code):
                self.assertEqual(gtin14(code), "")


if __name__ == "__main__":
    unittest.main()
