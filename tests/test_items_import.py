"""Tests for the components CSV import (db.products_catalog.import_items_csv).

Run from the repo root:  python3 -m unittest tests.test_items_import

A row matches its part_id, or — with no part_id — its name, only when exactly
one component has that name; an empty cell keeps what the component has.
Synthetic components on a temporary DB; the app's own DB file is never opened.
"""
import io
import os
import tempfile
import unittest
from unittest import mock

import streamlit.logger
streamlit.logger.set_log_level("error")

from db import database                       # noqa: E402
from db import products_catalog as pc         # noqa: E402


class ItemsImport(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self._db = mock.patch.object(database, "DB_PATH",
                                     os.path.join(self.tmp.name, "t.db"))
        self._db.start()
        database.init_db()
        self.conn = database.get_conn()
        self.conn.execute("DELETE FROM items")
        self.conn.execute("INSERT INTO suppliers (name) VALUES ('Maker A')")
        self.conn.commit()
        self.sup = self.conn.execute("SELECT id FROM suppliers WHERE name='Maker A'").fetchone()[0]

    def tearDown(self):
        self.conn.close()
        self._db.stop()
        self.tmp.cleanup()

    def item(self, part_id, name, mfg, svc, supplier=None, item_type="part", currency="USD"):
        self.conn.execute(
            "INSERT INTO items (part_id, name, item_type, supplier_id, manufacturer_cost, "
            "service_cost, currency) VALUES (?,?,?,?,?,?,?)",
            (part_id, name, item_type, supplier, mfg, svc, currency))
        self.conn.commit()

    def get(self, part_id):
        return dict(self.conn.execute("SELECT * FROM items WHERE part_id=?", (part_id,)).fetchone())

    def run_csv(self, text):
        return pc.import_items_csv(io.StringIO(text))

    # ── matching ──
    def test_shared_name_without_part_id_is_skipped(self):
        self.item("P1", "Mug", 1.0, 0.2)
        self.item("P2", "Mug", 3.0, 0.4)
        n, warns = self.run_csv("name,manufacturer_cost\nMug,9\n")
        self.assertEqual(n, 0)
        self.assertTrue(any("2 components have this name" in w for w in warns))
        self.assertEqual(self.get("P1")["manufacturer_cost"], 1.0)
        self.assertEqual(self.get("P2")["manufacturer_cost"], 3.0)

    def test_unique_name_without_part_id_updates_it(self):
        self.item("P1", "Mug", 1.0, 0.2)
        n, _ = self.run_csv("name,manufacturer_cost\nmug ,1.5\n")
        self.assertEqual(n, 1)
        self.assertEqual(self.get("P1")["manufacturer_cost"], 1.5)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM items").fetchone()[0], 1)

    def test_part_id_picks_the_one_of_a_shared_name(self):
        self.item("P1", "Mug", 1.0, 0.2)
        self.item("P2", "Mug", 3.0, 0.4)
        n, _ = self.run_csv("part_id,name,manufacturer_cost\nP2,Mug,3.5\n")
        self.assertEqual(n, 1)
        self.assertEqual(self.get("P1")["manufacturer_cost"], 1.0)
        self.assertEqual(self.get("P2")["manufacturer_cost"], 3.5)

    def test_unknown_part_id_is_a_new_item(self):
        self.item("P1", "Mug", 1.0, 0.2)
        self.run_csv("part_id,name,manufacturer_cost\nP9,Mug,2\n")
        self.assertEqual(self.get("P1")["manufacturer_cost"], 1.0)
        new = self.get("P9")
        self.assertEqual(new["manufacturer_cost"], 2.0)
        self.assertEqual(new["service_cost"], 0.0)
        self.assertEqual(new["item_type"], "other")
        self.assertEqual(new["currency"], "USD")

    # ── empty cells keep the item's values ──
    def test_blank_costs_keep_the_costs(self):
        self.item("P1", "Mug", 1.0, 0.2, supplier=self.sup, item_type="part", currency="USD")
        n, _ = self.run_csv("part_id,name,manufacturer_cost,service_cost,supplier_name,notes\n"
                            "P1,Mug,,,,a note\n")
        self.assertEqual(n, 1)
        r = self.get("P1")
        self.assertEqual(r["manufacturer_cost"], 1.0)
        self.assertEqual(r["service_cost"], 0.2)
        self.assertEqual(r["supplier_id"], self.sup)
        self.assertEqual(r["item_type"], "part")
        self.assertEqual(r["notes"], "a note")

    def test_columns_the_file_lacks_are_kept(self):
        self.item("P1", "Mug", 1.0, 0.2, supplier=self.sup)
        self.run_csv("part_id,name\nP1,Mug renamed\n")
        r = self.get("P1")
        self.assertEqual(r["name"], "Mug renamed")
        self.assertEqual((r["manufacturer_cost"], r["service_cost"]), (1.0, 0.2))
        self.assertEqual(r["supplier_id"], self.sup)

    def test_an_explicit_zero_is_set(self):
        self.item("P1", "Mug", 1.0, 0.2)
        self.run_csv("part_id,name,service_cost\nP1,Mug,0\n")
        self.assertEqual(self.get("P1")["service_cost"], 0.0)

    def test_unknown_supplier_keeps_the_supplier(self):
        self.item("P1", "Mug", 1.0, 0.2, supplier=self.sup)
        n, warns = self.run_csv("part_id,name,supplier_name\nP1,Mug,Nobody\n")
        self.assertEqual(n, 1)
        self.assertEqual(self.get("P1")["supplier_id"], self.sup)
        self.assertTrue(any("supplier was ignored" in w for w in warns))

    def test_a_cost_that_is_not_a_number_is_kept(self):
        self.item("P1", "Mug", 1.0, 0.2)
        n, warns = self.run_csv("part_id,name,manufacturer_cost\nP1,Mug,abc\n")
        self.assertEqual(n, 1)
        self.assertEqual(self.get("P1")["manufacturer_cost"], 1.0)
        self.assertTrue(any("not a number" in w for w in warns))

    # ── rows of one file that would write the same component ──
    def test_a_name_repeated_without_part_id_is_skipped_on_an_empty_db(self):
        n, warns = self.run_csv("name,manufacturer_cost\nMug,1.1\nMug,1.3\nMug,1.5\n")
        self.assertEqual(n, 0)
        self.assertEqual(len(warns), 3)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM items").fetchone()[0], 0)

    def test_a_name_repeated_without_part_id_leaves_the_one_item_alone(self):
        self.item("P1", "Mug", 9.0, 0.9)
        n, _ = self.run_csv("name,manufacturer_cost\nMug,1.1\nMug,1.5\n")
        self.assertEqual(n, 0)
        self.assertEqual(self.get("P1")["manufacturer_cost"], 9.0)

    def test_a_part_id_repeated_is_skipped(self):
        n, warns = self.run_csv("part_id,name,manufacturer_cost\nP9,Mug,1\nP9,Mug,2\n")
        self.assertEqual(n, 0)
        self.assertTrue(all("2 times" in w for w in warns))
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM items").fetchone()[0], 0)

    def test_a_name_row_cannot_rewrite_what_a_part_id_row_just_wrote(self):
        n, warns = self.run_csv("part_id,name,manufacturer_cost\nP9,Mug,1\n,Mug,5\n")
        self.assertEqual(n, 1)
        self.assertEqual(self.get("P9")["manufacturer_cost"], 1.0)
        self.assertTrue(any("already changed" in w for w in warns))

    # ── a known part_id, an empty name ──
    def test_blank_name_with_a_known_part_id_keeps_the_name(self):
        self.item("P1", "Mug", 1.0, 0.2)
        n, warns = self.run_csv("part_id,name,manufacturer_cost\nP1,,8\n")
        self.assertEqual((n, warns), (1, []))
        r = self.get("P1")
        self.assertEqual((r["name"], r["manufacturer_cost"]), ("Mug", 8.0))

    def test_blank_name_with_a_new_part_id_is_skipped(self):
        n, warns = self.run_csv("part_id,name,manufacturer_cost\nP9,,8\n")
        self.assertEqual(n, 0)
        self.assertTrue(any("needs a name" in w for w in warns))

    def test_a_row_with_neither_name_nor_part_id_warns(self):
        n, warns = self.run_csv("part_id,name,manufacturer_cost\n,,8\n,,\n")
        self.assertEqual(n, 0)
        self.assertEqual(len(warns), 1)                # the empty row passes silently

    # ── weight ──
    def test_a_zero_weight_clears_it_and_a_blank_one_keeps_it(self):
        self.item("P1", "Mug", 1.0, 0.2)
        self.item("P2", "Bowl", 1.0, 0.2)
        self.conn.execute("UPDATE items SET net_weight_grams = 300")
        self.conn.commit()
        self.run_csv("part_id,name,net_weight_grams\nP1,Mug,0\nP2,Bowl,\n")
        self.assertIsNone(self.get("P1")["net_weight_grams"])
        self.assertEqual(self.get("P2")["net_weight_grams"], 300)

    # ── a new part_id next to a same-named component without one ──
    def test_new_part_id_warns_about_a_same_named_one_without_part_id(self):
        self.item(None, "Lid", 0.3, 0.0)
        n, warns = self.run_csv("part_id,name,manufacturer_cost\nL1,Lid,0.3\n")
        self.assertEqual(n, 1)
        self.assertTrue(any("without a part_id" in w for w in warns))

    def test_export_round_trip_changes_nothing(self):
        self.item("P1", "Mug", 1.0, 0.2, supplier=self.sup)
        self.item("P2", "Mug", 3.0, 0.4)
        before = [dict(r) for r in self.conn.execute(
            "SELECT part_id, name, item_type, supplier_id, manufacturer_cost, service_cost, "
            "currency FROM items ORDER BY part_id")]
        n, warns = self.run_csv("part_id,name,supplier_name,manufacturer_cost,service_cost,"
                                "net_weight_grams,hst_code_na,hst_code_uk,currency,notes\n"
                                "P1,Mug,Maker A,1.0,0.2,,,,USD,\n"
                                "P2,Mug,,3.0,0.4,,,,USD,\n")
        self.assertEqual((n, warns), (2, []))
        after = [dict(r) for r in self.conn.execute(
            "SELECT part_id, name, item_type, supplier_id, manufacturer_cost, service_cost, "
            "currency FROM items ORDER BY part_id")]
        self.assertEqual(before, after)


if __name__ == "__main__":
    unittest.main()
