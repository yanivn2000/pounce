"""Tests for Canada rows that repeat US stock (Remote Fulfillment) beyond the
stock value: the gap between two same-day downloads, and Canada orders of
copies drawing US stock down (db/cashflow_module.py, db/occasions.py).

Run from the repo root:  python3 -m unittest tests.test_remote_fulfillment

Synthetic products on a temporary DB (tests.test_shipments_on_the_way.Base);
the app's own DB file is never opened. Sales windows run up to today, so the
report days here are counted back from today.
"""
import unittest
from datetime import date, timedelta

from db import cashflow_module as cf           # noqa: E402
from db import occasions as oc                 # noqa: E402
from tests.test_shipments_on_the_way import Base, Y   # noqa: E402


def ago(n: int) -> str:
    return (date.today() - timedelta(days=n)).isoformat()


class Orders(Base):
    def order(self, day, asin, mkt, units):
        n = self.conn.execute("SELECT COUNT(*) FROM orders").fetchone()[0]
        self.conn.execute(
            "INSERT INTO orders (order_id, order_date, asin, marketplace, quantity, order_status) "
            "VALUES (?,?,?,?,?, 'Shipped')", (f"T-{n}", day, asin, mkt, units))
        self.conn.commit()


class SameDayDownloads(Orders):
    """Two reports of one day are downloaded apart: a copy may differ by what
    sold in between."""

    def setUp(self):
        super().setUp()
        self.report("FBA_US", f"{Y}-02-01", {"A1": (100, 0, 0)})
        self.report("FBA_CA", f"{Y}-02-01", {"A1": (100, 0, 0)})          # a copy
        self.report("FBA_US", f"{Y}-03-10", {"A1": (80, 0, 0)})
        self.report("FBA_CA", f"{Y}-03-10", {"A1": (90, 0, 0)})           # 10 apart

    def sell(self, per_day, ca_share=0.25):
        """per_day units a day (US + Canada) over the 7 days before Mar 10."""
        for k in range(1, 8):
            ca = round(per_day * ca_share)
            self.order(f"{Y}-03-{10 - k:02d}", "A1", "amazon.com", per_day - ca)
            self.order(f"{Y}-03-{10 - k:02d}", "A1", "amazon.ca", ca)

    def test_a_copy_stays_one_within_half_a_day_of_sales(self):
        self.sell(24)                                    # half a day = 12 >= 10
        self.assertEqual(cf.ca_mirror_asins(self.conn, f"{Y}-03-10"), {"A1"})

    def test_not_beyond_half_a_day(self):
        self.sell(12)                                    # half a day = 6 < 10
        self.assertEqual(cf.ca_mirror_asins(self.conn, f"{Y}-03-10"), set())

    def test_not_without_the_sales(self):
        self.assertEqual(cf.ca_mirror_asins(self.conn, f"{Y}-03-10"), set())

    def test_not_when_the_inbound_differs(self):
        self.sell(24)
        self.conn.execute("UPDATE inventory_snapshots SET units_inbound = 6, units_available = 84 "
                          "WHERE location = 'FBA_CA' AND snapshot_date = ?", (f"{Y}-03-10",))
        self.assertEqual(cf.ca_mirror_asins(self.conn, f"{Y}-03-10"), set())

    def test_not_for_canada_stock_of_its_own(self):
        self.conn.execute("UPDATE inventory_snapshots SET units_available = 30 "
                          "WHERE location = 'FBA_CA' AND snapshot_date = ?", (f"{Y}-02-01",))
        self.sell(24)
        self.assertEqual(cf.ca_mirror_asins(self.conn, f"{Y}-03-10"), set())

    def test_not_when_a_canada_shipment_may_have_arrived(self):
        # A shipment to Canada received between the two rounds, never listed
        # inbound: Canada's own stock now, near the US row by chance.
        self.sell(24)
        self.shipment("CA one", "CA", f"{Y}-02-05", {"S1": 30}, status="shipped",
                      shipped=f"{Y}-02-06", received=f"{Y}-02-25 09:00:00")
        self.assertEqual(cf.ca_mirror_asins(self.conn, f"{Y}-03-10"), set())

    def test_not_after_a_canada_report_with_its_own_inbound(self):
        # No shipment recorded, but a Canada report in between listed inbound
        # the US never had: Canada's own.
        self.sell(24)
        self.report("FBA_CA", f"{Y}-02-20", {"A1": (0, 300, 0)})
        self.assertEqual(cf.ca_mirror_asins(self.conn, f"{Y}-03-10"), set())
        self.assertEqual(cf.ca_mirror_asins(self.conn, f"{Y}-02-20"), set())

    def test_stockouts_uses_the_same_rule(self):
        from db import stockouts as so
        self.sell(24)
        inp = so.load_inputs(self.conn)
        days = [f"{Y}-02-01", f"{Y}-03-10"]
        st = so.stock_tables(inp, {"dix": {d: i for i, d in enumerate(days)}})
        for d in days:
            self.assertEqual(st["mirror"][d], cf.ca_mirror_asins(self.conn, d))
        self.assertEqual(st["mirror"][f"{Y}-03-10"], {"A1"})

    def test_many_common_days_do_not_recurse(self):
        every, days_of = {}, {"FBA_US": [], "FBA_CA": []}
        d0 = date(2000, 1, 1)
        for k in range(1500):
            d = (d0 + timedelta(days=k)).isoformat()
            every[("FBA_US", d)] = every[("FBA_CA", d)] = {"A1": (100, 0, 0)}
            days_of["FBA_US"].append(d)
            days_of["FBA_CA"].append(d)
        find = cf._mirror_finder(every, days_of, ca_ship={}, rates={})
        self.assertEqual(find(days_of["FBA_CA"][-1]), {"A1"})

    def test_daily_sales_are_the_days_before(self):
        rows = [(f"{Y}-03-10", "amazon.com", "a1", 70),                  # the day itself: not
                (f"{Y}-03-09", "US", "a1", 7), (f"{Y}-03-03", "CA", "a1", 7),
                (f"{Y}-03-02", "amazon.com", "a1", 70),                  # 8 days before: not
                (f"{Y}-03-09", "amazon.co.uk", "a1", 70)]                # UK: not
        self.assertEqual(cf.us_ca_daily_sales(rows, [f"{Y}-03-10"]), {f"{Y}-03-10": {"A1": 2.0}})


class CopySalesFromUS(Orders):
    """Canada orders of a copy ship from FBA US: they draw US stock down from the
    FBA US report's day, not the Canada one's."""

    def test_canada_report_older_than_the_us_one(self):
        self.report("FBA_CA", ago(20), {"A1": (100, 0, 0), "A2": (40, 0, 0)})
        self.report("FBA_US", ago(15), {"A1": (100, 0, 0)})              # A1 in CA = copy
        self.order(ago(18), "A1", "amazon.ca", 4)    # before the US report: in it already
        self.order(ago(18), "A2", "amazon.ca", 5)    # Canada's own: from the CA report on
        self.order(ago(2), "A1", "amazon.ca", 2)
        self.order(ago(2), "A2", "amazon.ca", 1)
        b = cf.get_inventory_value_basis(self.conn)
        self.assertEqual(b["ca_copies"], ["A1"])
        self.assertEqual(b["units_by_asin"], {"A1": 100, "A2": 40})
        now = oc.stock_now(b, 30, conn=self.conn)
        # A1: the ago(2) order + 2 days at the 30-day pace (4 units / 30)
        self.assertEqual(now["onhand"]["A1"], round(100 - 2 - 2 * 4 / 30))
        self.assertEqual(now["onhand"]["A2"], round(40 - 5 - 1 - 2 * 5 / 30))
        self.assertEqual(now["ca_from_us"], ago(15))
        self.assertNotIn(cf.CA_FROM_US, now["starts"])
        f = cf.get_inventory_value_forecast(self.conn, 1, 0.0, 3.7, 0.3, basis=b)
        self.assertEqual(f[0]["actual_units_raw"], 5)                    # A2's ago(18) only
        self.assertEqual(f[0]["starts"][cf.CA_FROM_US], ago(15))

    def test_canada_left_out_still_draws_its_copies(self):
        for loc in ("FBA_US", "FBA_CA"):
            self.report(loc, ago(40), {"A1": (100, 0, 0)})               # a copy
        self.report("FBA_US", ago(15), {"A1": (100, 0, 0)})
        self.report("AWD_US", ago(15), {"A2": (10, 0, 0)})               # FBA CA: too old
        self.order(ago(10), "A1", "amazon.ca", 3)
        self.order(ago(2), "A1", "amazon.ca", 1)
        b = cf.get_inventory_value_basis(self.conn)
        self.assertNotIn("FBA_CA", b["location_dates"])
        self.assertEqual(b["ca_copies"], ["A1"])
        now = oc.stock_now(b, 30, conn=self.conn)
        self.assertIn("amazon.ca", now["left_out"])
        self.assertEqual(now["onhand"]["A1"], round(100 - 3 - 1 - 2 * 3 / 30))

    def test_canada_left_out_forecast_draws_its_copies(self):
        for loc in ("FBA_US", "FBA_CA"):
            self.report(loc, ago(40), {"A1": (100, 0, 0)})
        self.report("FBA_US", ago(15), {"A1": (100, 0, 0)})
        self.report("AWD_US", ago(15), {"A2": (10, 0, 0)})
        self.order(ago(10), "A1", "amazon.ca", 3)
        self.order(ago(2), "A1", "amazon.ca", 1)
        b = cf.get_inventory_value_basis(self.conn)
        f = cf.get_inventory_value_forecast(self.conn, 1, 0.0, 3.7, 0.3, basis=b)
        self.assertEqual(f[0]["starts"][cf.CA_FROM_US], ago(15))
        self.assertEqual(f[0]["actual_units_raw"], 3)             # ago(2) is the partial day

    def test_canada_left_out_copy_with_a_canada_shipment_since(self):
        # A shipment to Canada since the old Canada report: A1 may sell Canada's
        # own stock now, which isn't counted — not US stock.
        for loc in ("FBA_US", "FBA_CA"):
            self.report(loc, ago(40), {"A1": (100, 0, 0)})
        self.report("FBA_US", ago(15), {"A1": (100, 0, 0)})
        self.report("AWD_US", ago(15), {"A2": (10, 0, 0)})
        self.shipment("CA one", "CA", ago(30), {"S1": 3}, status="shipped", shipped=ago(29),
                      received=ago(20) + " 09:00:00")
        self.order(ago(10), "A1", "amazon.ca", 3)
        b = cf.get_inventory_value_basis(self.conn)
        self.assertEqual(b["ca_copies"], [])
        self.assertEqual(oc.stock_now(b, 30, conn=self.conn)["onhand"]["A1"], 100)

    def test_us_left_out_leaves_out_its_copies_canada_orders(self):
        # FBA US too old: Canada orders of A1 ship from it, so like amazon.com's
        # they aren't taken off (A1's AWD stock is not where they ship from).
        for loc in ("FBA_US", "FBA_CA"):
            self.report(loc, ago(40), {"A1": (100, 0, 0)})
        self.report("FBA_CA", ago(15), {"A1": (100, 0, 0), "A2": (40, 0, 0)})
        self.report("AWD_US", ago(15), {"A1": (50, 0, 0)})
        self.report("FBA_UK", ago(15), {"A2": (5, 0, 0)})
        self.order(ago(10), "A1", "amazon.ca", 3)
        self.order(ago(10), "A2", "amazon.ca", 2)
        self.order(ago(1), "A2", "amazon.ca", 1)
        b = cf.get_inventory_value_basis(self.conn)
        self.assertNotIn("FBA_US", b["location_dates"])
        self.assertIn("A1", b["ca_copies"])
        f = cf.get_inventory_value_forecast(self.conn, 1, 0.0, 3.7, 0.3, basis=b)
        self.assertEqual(f[0]["actual_units_raw"], 2)             # A2's only
        now = oc.stock_now(b, 30, conn=self.conn)
        self.assertEqual(now["onhand"]["A1"], 50)
        self.assertIsNone(now["ca_from_us"])

    def test_rest_of_month_projection_routes_copies(self):
        # US report 5 days ago, Canada 2 days ago, Canada orders imported to 8
        # days ago: a copy's last-year Canada order 3 days into the month's
        # estimate counts from the US report's day (not Canada's, 2 days ago).
        t = date.today()
        if (t - timedelta(days=5)).month != t.month or t.month == 2 and t.day == 29:
            self.skipTest("needs the last 5 days in this month")
        self.report("FBA_US", ago(5), {"A1": (100, 0, 0)})
        self.report("FBA_CA", ago(2), {"A1": (100, 0, 0), "A2": (40, 0, 0)})
        self.order(ago(8), "A2", "amazon.ca", 1)
        last_year = (t - timedelta(days=3)).replace(year=t.year - 1).isoformat()
        self.order(last_year, "A1", "amazon.ca", 4)
        b = cf.get_inventory_value_basis(self.conn)
        self.assertEqual(b["ca_copies"], ["A1"])
        f = cf.get_inventory_value_forecast(self.conn, 1, 0.0, 3.7, 0.3, basis=b)
        self.assertAlmostEqual(f[0]["estimate_value"], 4 * 2.0)

    def test_nothing_changes_without_copies(self):
        self.report("FBA_CA", ago(20), {"A2": (40, 0, 0)})
        self.report("FBA_US", ago(15), {"A1": (100, 0, 0)})
        b = cf.get_inventory_value_basis(self.conn)
        self.assertEqual(b["ca_copies"], [])
        self.assertNotIn(cf.CA_FROM_US, cf.sales_starts(b, date.today())[0])


if __name__ == "__main__":
    unittest.main()
