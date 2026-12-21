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

    def test_a_copy_stays_one_within_a_day_of_sales(self):
        for k in range(1, 8):                                             # 12 a day
            self.order(f"{Y}-03-{10 - k:02d}", "A1", "amazon.com", 9)
            self.order(f"{Y}-03-{10 - k:02d}", "A1", "amazon.ca", 3)
        self.assertEqual(cf.ca_mirror_asins(self.conn, f"{Y}-03-10"), {"A1"})

    def test_not_without_the_sales(self):
        self.assertEqual(cf.ca_mirror_asins(self.conn, f"{Y}-03-10"), set())

    def test_not_for_canada_stock_of_its_own(self):
        self.conn.execute("UPDATE inventory_snapshots SET units_available = 30 "
                          "WHERE location = 'FBA_CA' AND snapshot_date = ?", (f"{Y}-02-01",))
        for k in range(1, 8):
            self.order(f"{Y}-03-{10 - k:02d}", "A1", "amazon.com", 12)
        self.assertEqual(cf.ca_mirror_asins(self.conn, f"{Y}-03-10"), set())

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

    def test_nothing_changes_without_copies(self):
        self.report("FBA_CA", ago(20), {"A2": (40, 0, 0)})
        self.report("FBA_US", ago(15), {"A1": (100, 0, 0)})
        b = cf.get_inventory_value_basis(self.conn)
        self.assertEqual(b["ca_copies"], [])
        self.assertNotIn(cf.CA_FROM_US, cf.sales_starts(b, date.today())[0])


if __name__ == "__main__":
    unittest.main()
