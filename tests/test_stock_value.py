"""Tests for what the Cash forecast's stock value counts: FBA 'reserved' left
out, the parts by location, today's value and the unit cost with freight
(db/cashflow_module.py, db/occasions.py, db/productions.py).

Run from the repo root:  python3 -m unittest tests.test_stock_value

Synthetic products on a temporary DB (tests.test_shipments_on_the_way.Base);
the app's own DB file is never opened.
"""
import unittest
from datetime import date, timedelta
from unittest import mock

from db import occasions as oc                 # noqa: E402
from db import productions as prod             # noqa: E402
from tests.test_shipments_on_the_way import Base, COST   # noqa: E402
from tests.test_remote_fulfillment import Orders, ago    # noqa: E402


class Reserved(Base):
    """FBA reserved is mostly customer orders placed before the report day:
    sold already, so not stock."""

    def test_reserved_is_left_out(self):
        self.report("FBA_US", "2031-03-10", {"A1": (100, 10, 20)})
        self.report("FBA_UK", "2031-03-10", {"A2": (40, 0, 5)})
        b = self.basis()
        self.assertEqual(b["units_by_asin"], {"A1": 110, "A2": 40})
        self.assertEqual(b["onhand_units"], 150)
        self.assertAlmostEqual(b["onhand_value"], 110 * COST["A1"] + 40 * COST["A2"])
        self.assertEqual(b["reserved"]["units"], 25)
        self.assertAlmostEqual(b["reserved"]["value"], 20 * COST["A1"] + 5 * COST["A2"])
        self.assertEqual(b["by_location_parts"]["FBA_US"],
                         {"available": 100 * COST["A1"], "inbound": 10 * COST["A1"],
                          "reserved": 20 * COST["A1"]})

    def test_copies_count_the_same_way(self):
        self.report("FBA_US", "2031-03-10", {"A1": (100, 10, 20)})
        self.report("FBA_CA", "2031-03-10", {"A1": (100, 10, 20)})     # a copy
        b = self.basis()
        self.assertEqual(b["narf"]["units"], 110)
        self.assertEqual(b["reserved"]["units"], 20)                   # not the copy's

    def test_stale_reports_count_the_same_way(self):
        self.report("FBA_US", "2031-03-10", {"A1": (100, 0, 0)})
        self.report("AWD_US", "2031-03-10", {"A1": (50, 0, 0)})
        self.report("FBA_UK", "2031-01-10", {"A2": (40, 2, 9)})         # stale
        b = self.basis()
        self.assertEqual([(s["location"], s["units"]) for s in b["stale"]], [("FBA_UK", 42)])
        self.assertAlmostEqual(b["stale"][0]["value"], 42 * COST["A2"])
        self.assertEqual(b["reserved"]["units"], 0)


class ValueNow(Orders):
    """Today's value: the start less what was ordered since, at unit cost."""

    def test_now_takes_off_what_sold(self):
        for loc, rows in (("FBA_US", {"A1": (100, 0, 7)}), ("AWD_US", {"A1": (50, 0, 0)}),
                          ("FBA_UK", {"A2": (40, 0, 0)}), ("FBA_CA", {"A2": (30, 0, 0)})):
            self.report(loc, ago(5), rows)
        self.shipment("UK one", "UK", ago(20), {"S2": 2}, status="shipped", shipped=ago(6))
        self.order(ago(4), "A1", "amazon.com", 12)
        self.order(ago(3), "A2", "amazon.co.uk", 5)
        self.order(ago(1), "A2", "amazon.co.uk", 1)            # imported-to day: partial
        b = self.basis()
        v = oc.stock_value_now(b, self.conn)
        on, inc = v["now"]["onhand"], v["now"]["drafts"]
        self.assertEqual(on["A1"], 150 - 12)
        self.assertEqual(inc["A2"], 20)
        self.assertAlmostEqual(v["onhand"], on["A1"] * COST["A1"] + on["A2"] * COST["A2"])
        self.assertAlmostEqual(v["incoming"], 20 * COST["A2"])
        self.assertAlmostEqual(v["value"], v["onhand"] + v["incoming"])
        self.assertLess(v["value"], b["onhand_value"] + b["incoming_value"])


class FreightInCost(unittest.TestCase):
    """The unit cost is the supplier's price only: shipping / customs set in
    product_costs never enter it (the stock value adds freight and duty per
    shipment, so they would count twice); a product cost set there replaces
    the BOM."""

    def cost_map(self, costs, bom):
        with mock.patch.object(prod, "get_asin_cost_map", return_value=bom), \
                mock.patch("products.get_cost_map_db", return_value=costs), \
                mock.patch.object(prod, "get_conn", side_effect=RuntimeError("no db")):
            fn = getattr(prod._unified_unit_cost_map_cached, "__wrapped__",
                         prod._unified_unit_cost_map_cached)
            return fn(("t",))

    def entry(self, pc=0.0, sc=0.0, cc=0.0):
        return {"product_cost": pc, "shipping_cost": sc, "customs_cost": cc,
                "landed_cost": pc + sc + cc}

    def test_freight_stays_out_of_the_bom(self):
        m = self.cost_map({"A1": self.entry(sc=0.5, cc=0.25)}, {"A1": 2.0})
        self.assertAlmostEqual(m["A1"], 2.0)

    def test_product_cost_replaces_the_bom_without_freight(self):
        m = self.cost_map({"A1": self.entry(pc=3.0, sc=0.5)}, {"A1": 2.0})
        self.assertAlmostEqual(m["A1"], 3.0)

    def test_freight_alone_is_not_a_cost(self):
        m = self.cost_map({"A9": self.entry(sc=0.5)}, {"A1": 2.0})
        self.assertNotIn("A9", m)
        self.assertAlmostEqual(m["A1"], 2.0)

    def test_nothing_set_keeps_the_bom(self):
        m = self.cost_map({"A1": self.entry()}, {"A1": 2.0})
        self.assertAlmostEqual(m["A1"], 2.0)


if __name__ == "__main__":
    unittest.main()


class OnTheWayColumns(Base):
    """Shipments on the way that their destination's report can't list yet —
    to SPM (no inbound column) and to FBA CA (not inbound before Canadian
    customs) — show in that location's column of the Stock overview."""

    DAY = "2031-03-10"

    def setUp(self):
        super().setUp()
        for loc, rows in (("FBA_US", {"A1": (100, 0, 0)}), ("FBA_CA", {"A1": (7, 0, 0)}),
                          ("FBA_UK", {"A2": (40, 0, 0)}), ("3PL_UK", {"A2": (60, 0, 0)})):
            self.report(loc, self.DAY, rows)
        self.spm = self.shipment("To SPM", "UK", "2031-03-01", {"S2": 2}, status="shipped",
                                 shipped="2031-03-02")
        self.conn.execute("UPDATE shipments SET address = 'SPM Logistics, Unit 1' WHERE id = ?",
                          (self.spm,))
        self.shipment("UK direct", "UK", "2031-03-01", {"S2": 1}, status="shipped",
                      shipped="2031-03-02")
        self.shipment("CA one", "CA", "2031-03-01", {"S1": 3}, status="shipped",
                      shipped="2031-03-02")
        self.shipment("CA draft", "CA", "2031-03-01", {"S1": 4})
        self.shipment("CA in", "CA", "2031-02-01", {"S1": 5}, status="shipped",
                      shipped="2031-02-02", received="2031-03-01 08:00:00")
        self.conn.commit()

    def test_spm_and_canada_go_to_their_columns(self):
        from db import cashflow_module as cf
        ways = cf.way_columns(self.basis())
        self.assertEqual(sorted(ways), ["3PL_UK", "FBA_CA"])
        self.assertEqual([e["name"] for e in ways["3PL_UK"]["entries"]], ["To SPM"])
        self.assertEqual(ways["3PL_UK"]["by_asin"], {"A2": 20})
        self.assertEqual([e["name"] for e in ways["FBA_CA"]["entries"]], ["CA one"])
        self.assertEqual(ways["FBA_CA"]["by_asin"], {"A1": 30})
        self.assertAlmostEqual(ways["FBA_CA"]["value"], 30 * COST["A1"])

    def test_the_overview_adds_them(self):
        from db import inventory as inv
        ov = inv.get_inventory_overview({}, {}, on_the_way={
            "3PL_UK": {"A2": 20, "A3": 5}, "FBA_CA": {"A1": 30}}).set_index("asin")
        self.assertEqual(ov.loc["A2", "3PL_UK"], 80)
        self.assertEqual(ov.loc["A2", "way_3pl_uk"], 20)
        self.assertEqual(ov.loc["A1", "FBA_CA"], 37)
        self.assertEqual(ov.loc["A3", "3PL_UK"], 5)              # in no report yet
        self.assertEqual(ov.loc["A3", "total_available"], 5)
        self.assertEqual(ov.loc["A2", "total_available"], 40 + 80)


class NowPartialDay(Orders):
    """The last imported day, before today, is partial: its orders so far
    count, topped up to the recent pace."""

    def test_partial_day_is_topped_up(self):
        self.report("FBA_UK", ago(5), {"A1": (100, 0, 0), "A2": (400, 0, 0)})
        self.order(ago(10), "A2", "amazon.co.uk", 60)           # pace: 2 a day
        self.order(ago(1), "A1", "amazon.co.uk", 1)             # imported to ago(1)
        now = oc.stock_now(self.basis(), conn=self.conn)
        self.assertEqual(now["onhand"]["A1"], 99)
        # today at the pace (2) + the partial day topped up from 0 to the pace (2)
        self.assertEqual(now["onhand"]["A2"], 400 - 4)
