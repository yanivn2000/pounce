"""Tests for the unit cost in the Ads analyzer's break-even ROAS
(products.get_ads_cost_map, analyzer.analyze_with_products).

Run from the repo root:  python3 -m unittest tests.test_ads_unit_cost

The product_costs view sums product_components, which nothing fills since the
BOM moved to the catalog's part_id_1 / part_id_2, so its landed_cost is 0 and
the break-even left product cost out. The Ads map takes the app-wide unit cost
(db.productions.get_unified_unit_cost_map) instead. Synthetic products, parts
and reports on a temporary DB; the app's own DB file is never opened.
"""
import os
import tempfile
import unittest
from unittest import mock

import pandas as pd
import streamlit.logger
streamlit.logger.set_log_level("error")   # st.cache_data warns outside `streamlit run`

from db import database                   # noqa: E402
from db import productions as prod        # noqa: E402
import products                           # noqa: E402
import analyzer                           # noqa: E402

A1, A2, A3, A4 = "B0TEST0001", "B0TEST0002", "B0TEST0003", "B0TEST0004"


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self._db = mock.patch.object(database, "DB_PATH",
                                     os.path.join(self.tmp.name, "t.db"))
        self._db.start()
        database.init_db()
        self.conn = database.get_conn()
        self.conn.execute("DELETE FROM sellerboard_cogs")   # init_db seeds its own
        self.conn.commit()
        # cached per cost fingerprint: another test's DB can share one
        prod._asin_cost_map_cached.clear()
        prod._unified_unit_cost_map_cached.clear()

    def tearDown(self):
        self.conn.close()
        self._db.stop()
        self.tmp.cleanup()

    # ── helpers ──
    def part(self, part_id, mfg, svc=0.0):
        self.conn.execute("INSERT INTO items (name, item_type, part_id, manufacturer_cost, "
                          "service_cost) VALUES (?, 'part', ?, ?, ?)",
                          (part_id, part_id, mfg, svc))
        self.conn.commit()

    def product(self, asin, p1=None, p2=None, fba=0.0, new=0, shipping=None):
        self.conn.execute("INSERT INTO products_catalog (asin, sku, name, part_id_1, part_id_2, "
                          "fba_fee, is_new_product, shipping_cost) VALUES (?,?,?,?,?,?,?,?)",
                          (asin, "SKU-" + asin, "Product " + asin, p1, p2, fba, new, shipping))
        self.conn.commit()

    def sellerboard(self, asin, cost):
        self.conn.execute("INSERT INTO sellerboard_cogs (asin, cost_usd) VALUES (?, ?)",
                          (asin, cost))
        self.conn.commit()


class AdsCostMap(Base):
    """landed_cost is the unit cost the stock value uses; the fees stay the catalog's."""

    def test_bom_parts_are_the_landed_cost(self):
        self.part("P1", 3.0, 1.0)
        self.part("P2", 0.5)
        self.product(A1, "P1", "P2", fba=5.0, new=1)
        self.assertEqual(products.get_cost_map_db()[A1]["landed_cost"], 0.0)   # the view
        e = products.get_ads_cost_map()[A1]
        self.assertAlmostEqual(e["landed_cost"], 4.5)
        self.assertAlmostEqual(e["product_cost"], 4.5)
        self.assertEqual(e["fba_fee"], 5.0)
        self.assertTrue(e["is_new_product"])

    def test_sellerboard_when_there_is_no_bom(self):
        self.product(A1, fba=4.0)
        self.sellerboard(A1, 2.0)
        e = products.get_ads_cost_map()[A1]
        self.assertAlmostEqual(e["landed_cost"], 2.0)
        self.assertEqual(e["fba_fee"], 4.0)

    def test_bom_wins_over_sellerboard(self):
        self.part("P1", 3.0)
        self.product(A1, "P1")
        self.sellerboard(A1, 9.0)
        self.assertAlmostEqual(products.get_ads_cost_map()[A1]["landed_cost"], 3.0)

    def test_sellerboard_only_asin_is_in_the_map(self):
        self.sellerboard(A2, 2.5)
        e = products.get_ads_cost_map()[A2]
        self.assertAlmostEqual(e["landed_cost"], 2.5)
        self.assertEqual(e["fba_fee"], 0.0)
        self.assertFalse(e["is_new_product"])

    def test_zero_sellerboard_cost_alone_is_left_out(self):
        self.sellerboard(A2, 0.0)
        self.assertNotIn(A2, products.get_ads_cost_map())

    def test_freight_adds_and_the_parts_add_up(self):
        self.part("P1", 4.0)
        self.product(A1, "P1", shipping=0.5)
        e = products.get_ads_cost_map()[A1]
        self.assertAlmostEqual(e["landed_cost"], 4.5)
        self.assertAlmostEqual(e["product_cost"], 4.0)
        self.assertAlmostEqual(e["shipping_cost"], 0.5)

    def test_freight_alone_is_no_unit_cost(self):
        self.product(A1, shipping=0.5)
        e = products.get_ads_cost_map()[A1]
        self.assertEqual(e["landed_cost"], 0.0)
        self.assertEqual(e["product_cost"] + e["shipping_cost"] + e["customs_cost"], 0.0)

    def test_keys_are_upper_case(self):
        self.part("P1", 2.0)
        self.product(A3.lower(), "P1", fba=3.0)
        m = products.get_ads_cost_map()
        self.assertEqual(m[A3]["fba_fee"], 3.0)
        self.assertAlmostEqual(m[A3]["landed_cost"], 2.0)
        self.assertNotIn(A3.lower(), m)

    def test_same_unit_cost_as_the_stock_value(self):
        self.part("P1", 3.0, 1.0)
        self.product(A1, "P1", shipping=0.25)
        self.product(A2)
        self.sellerboard(A2, 1.5)
        self.sellerboard(A4, 6.0)
        unit = prod.get_unified_unit_cost_map()
        m = products.get_ads_cost_map()
        self.assertEqual(set(m), {A1, A2, A4})
        for a, e in m.items():
            self.assertAlmostEqual(e["product_cost"], unit[a])
            self.assertAlmostEqual(e["product_cost"] + e["shipping_cost"] + e["customs_cost"],
                                   e["landed_cost"])
        # the shipping set on A1 is in the Ads landed cost, not in the unit cost
        self.assertAlmostEqual(unit[A1], 4.0)
        self.assertAlmostEqual(m[A1]["landed_cost"], 4.25)


class BreakEven(Base):
    """The analyzer's break-even ROAS takes the unit cost off the margin."""

    PRICE, ORDERS, FBA = 20.0, 10, 5.0

    def report(self, campaigns):
        rows = []
        for camp in campaigns:
            rows.append({"Campaign Name": camp, "Placement": "Top of Search on Amazon",
                         "Impressions": 1000, "Clicks": 50, "Spend": 40.0,
                         "7 Day Total Sales": self.PRICE * self.ORDERS,
                         "7 Day Total Orders (#)": self.ORDERS})
        path = os.path.join(self.tmp.name, "sp.xlsx")
        pd.DataFrame(rows).to_excel(path, index=False)
        return path

    def run_report(self, campaigns, fx=1.0):
        res = analyzer.analyze_with_products(
            self.report(campaigns), None, cost_map=products.get_ads_cost_map(),
            fba_fees_map={}, fx_rate=fx)
        return {r.campaign: r for r in res}

    @staticmethod
    def be(price, *costs):
        return round(price / (price - sum(costs)), 2)

    def test_break_even_includes_the_unit_cost(self):
        self.part("P1", 3.0, 1.0)
        self.product(A1, "P1", fba=self.FBA)
        r = self.run_report([f"Gift {A1} Manual"])[f"Gift {A1} Manual"]
        referral = self.PRICE * 0.15
        self.assertAlmostEqual(r.breakeven_roas, self.be(self.PRICE, 4.0, self.FBA, referral))
        self.assertGreater(r.breakeven_roas, self.be(self.PRICE, self.FBA, referral))

    def test_unit_cost_is_converted_to_the_marketplace_currency(self):
        self.part("P1", 4.0)
        self.product(A1, "P1", fba=self.FBA)
        r = self.run_report([f"Gift {A1} Auto"], fx=1.5)[f"Gift {A1} Auto"]
        referral = self.PRICE * 0.15
        self.assertAlmostEqual(r.breakeven_roas, self.be(self.PRICE, 4.0 * 1.5, self.FBA, referral))
        debug = r.bid_recs_data[0]["debug"]
        self.assertAlmostEqual(debug["landed_cost_usd"], 4.0)
        self.assertAlmostEqual(debug["landed_local"], 6.0)
        self.assertAlmostEqual(debug["product_cost_usd"], 4.0)

    def test_campaign_of_a_sellerboard_only_asin(self):
        self.sellerboard(A4, 2.0)
        r = self.run_report([f"Gift {A4}"])[f"Gift {A4}"]
        self.assertAlmostEqual(r.breakeven_roas,
                               self.be(self.PRICE, 2.0, self.PRICE * 0.15))

    def test_campaign_with_no_asin_keeps_the_target(self):
        self.part("P1", 4.0)
        self.product(A1, "P1", fba=self.FBA)
        r = self.run_report(["Brand words"])["Brand words"]
        self.assertEqual(r.breakeven_roas, analyzer.TARGET_ROAS)


if __name__ == "__main__":
    unittest.main()
