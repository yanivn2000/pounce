"""Tests for the Stock overview's production / draft columns with products
that have no ASIN yet (db/shipments.get_overview_shipment_data,
db/productions.get_sku_unit_cost_map) and for money in Streamlit text
(ui_money: a pair of "$" must not turn into a LaTeX formula).

Run from the repo root:  python3 -m unittest tests.test_overview_new_products

Synthetic products on a temporary DB (tests.test_shipments_on_the_way.Base);
the app's own DB file is never opened.
"""
import unittest

from db import productions as prod             # noqa: E402
from db import shipments as shp                # noqa: E402
from tests.test_shipments_on_the_way import Base   # noqa: E402
import ui_money                                # noqa: E402


class NewProducts(Base):
    def setUp(self):
        super().setUp()
        self.conn.execute("INSERT INTO products_catalog (sku, asin, name, carton_units) "
                          "VALUES ('S3', NULL, 'New one', 48)")
        cur = self.conn.execute("INSERT INTO productions (name) VALUES ('P1')")
        for sku, n in (("S3", 5), ("S1", 2)):
            self.conn.execute("INSERT INTO production_lines (production_id, sku, num_cartons) "
                              "VALUES (?, ?, ?)", (cur.lastrowid, sku, n))
        self.conn.commit()
        self.shipment("Draft one", "US", "2031-03-01", {"S3": 1})

    def test_no_asin_shows_by_sku(self):
        d = shp.get_overview_shipment_data()
        self.assertEqual(d["stock_to_ship"], {"A1": 20, "S3": (5 - 1) * 48})
        self.assertEqual(d["shipments"][0]["units"], {"S3": 48})
        self.assertEqual(d["no_asin"], {"S3": "New one"})

    def test_bom_cost_by_sku(self):
        cols = {r[1] for r in self.conn.execute("PRAGMA table_info(items)")}
        self.assertIn("part_id", cols)
        self.conn.execute("INSERT INTO items (name, item_type, manufacturer_cost, service_cost, "
                          "part_id) VALUES ('Mug', 'mug', 1.5, 0.25, 'P-3')")
        self.conn.execute("UPDATE products_catalog SET part_id_1 = 'P-3' WHERE sku = 'S3'")
        self.conn.commit()
        self.assertAlmostEqual(prod.get_sku_unit_cost_map()["S3"], 1.75)
        self.assertNotIn("S1", prod.get_sku_unit_cost_map())      # no BOM: not priced


class MoneyText(unittest.TestCase):
    def test_escape(self):
        self.assertEqual(ui_money.escape_dollars("$5 and $6"), r"\$5 and \$6")
        self.assertEqual(ui_money.escape_dollars(r"\$5 and $6"), r"\$5 and \$6")
        self.assertEqual(ui_money.escape_dollars("no money"), "no money")

    def test_text_elements_escape(self):
        from streamlit.testing.v1 import AppTest

        def page():
            import streamlit as st
            import ui_money
            ui_money.install()
            st.caption("Value $ here: $5 ($6)")
            st.markdown("<b>$7</b> and $8", unsafe_allow_html=True)
            st.columns(2)[0].info("$9 and $10")
            st.warning(r"already \$11")

        at = AppTest.from_function(page).run()
        self.assertFalse(at.exception)
        self.assertEqual(at.caption[0].value, r"Value \$ here: \$5 (\$6)")
        self.assertEqual(at.markdown[0].value, "<b>$7</b> and $8")
        self.assertEqual(at.info[0].value, r"\$9 and \$10")
        self.assertEqual(at.warning[0].value, r"already \$11")


if __name__ == "__main__":
    unittest.main()
