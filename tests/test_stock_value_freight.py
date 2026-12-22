"""Tests for Finance › Stock value (db/stock_value.py): products / freight / duty.

Run from the repo root:  python3 -m unittest tests.test_stock_value_freight

The units held come from occasions.stock_now (patched here with fixed numbers);
these tests cover what the page adds: which shipment the units belong to
(newest first), the paid flags, the rates, the projection's cap and the
migration that adds the flags. Synthetic products on a temporary DB.
"""
import datetime as dt
import sqlite3
import unittest
from unittest import mock

from db import database
from db import stock_value as sv
from tests.test_shipments_on_the_way import Base, Y

TODAY = dt.date.today()


def now(onhand, drafts=None):
    return {"onhand": dict(onhand), "drafts": dict(drafts or {}), "daily": {},
            "starts": {}, "imported_to": {}, "est_days": {}, "left_out": [],
            "no_orders": [], "ca_from_us": None}


class StockValue(Base):
    def setUp(self):
        super().setUp()
        self.reports_now()
        sv.set_rates(0.4, 20)
        # An older shipment, received, freight and duty paid; a newer one on the
        # way, neither paid.
        self.old = self.shipment("old", "US", f"{Y}-01-05", {"S1": 10}, status="shipped",
                                 shipped=f"{Y}-01-10", received=f"{Y}-02-01 09:00:00")
        self.new = self.shipment("new", "US", f"{Y}-03-01", {"S1": 4}, status="shipped",
                                 shipped=f"{Y}-03-05")
        sv.set_paid(self.old, freight_paid=True, duty_paid=True)

    def value(self, held, later=None, as_of=None):
        side = [held] + ([later] if later is not None else [])
        with mock.patch("db.occasions.stock_now", side_effect=side):
            return sv.stock_value(as_of=as_of, conn=self.conn, basis={"stale": []})

    def ship(self, r, sid):
        return next(s for s in r["shipments"] if s["id"] == sid)

    def test_newest_shipment_holds_first_rest_to_older_then_earlier(self):
        r = self.value(now({"A1": 160}))           # 40 new + 100 old + 20 earlier
        self.assertEqual(self.ship(r, self.new)["held"], {"A1": 40})
        self.assertEqual(self.ship(r, self.old)["held"], {"A1": 100})
        self.assertEqual(r["earlier"]["units"], 20)
        self.assertEqual(r["units"], 160)
        self.assertAlmostEqual(r["products"], 160 * 2.0)
        # freight + duty on the old shipment and the earlier stock, not the new one
        self.assertAlmostEqual(r["freight"], 120 * 0.4)
        self.assertAlmostEqual(r["duty"], 120 * 2.0 * 0.20)
        self.assertAlmostEqual(self.ship(r, self.new)["freight"], 0.0)

    def test_sales_come_off_the_older_shipments(self):
        r = self.value(now({"A1": 50}))
        self.assertEqual(self.ship(r, self.new)["units"], 40)
        self.assertEqual(self.ship(r, self.old)["units"], 10)
        self.assertEqual(r["earlier"]["units"], 0)

    def test_paid_flags_follow_the_shipment(self):
        sv.set_paid(self.new, freight_paid=True)
        r = self.value(now({"A1": 40}))
        self.assertAlmostEqual(r["freight"], 40 * 0.4)
        self.assertAlmostEqual(r["duty"], 0.0)
        sv.set_paid(self.new, duty_paid=True)
        r = self.value(now({"A1": 40}))
        self.assertAlmostEqual(r["duty"], 40 * 2.0 * 0.20)

    def test_by_status_splits_paid_from_not_paid(self):
        r = self.value(now({"A1": 160}))
        self.assertEqual([(g["freight_paid"], g["duty_paid"]) for g in r["by_status"]],
                         [(True, True), (False, False)])         # paid first
        paid, unpaid = r["by_status"]
        self.assertEqual((paid["units"], paid["earlier_units"]), (120, 20))
        self.assertEqual(paid["shipments"], [{"name": "old", "units": 100}])
        self.assertEqual(unpaid["shipments"], [{"name": "new", "units": 40}])
        self.assertAlmostEqual(unpaid["products"], 40 * 2.0)
        self.assertEqual((unpaid["freight"], unpaid["duty"]), (0.0, 0.0))
        self.assertAlmostEqual(sum(g["products"] for g in r["by_status"]), r["products"])
        sv.set_paid(self.new, freight_paid=True)
        r = self.value(now({"A1": 160}))
        self.assertEqual([(g["freight_paid"], g["duty_paid"]) for g in r["by_status"]],
                         [(True, True), (True, False)])

    def test_rates_unset_mean_zero(self):
        self.conn.execute("DELETE FROM app_settings WHERE key LIKE 'stock_value_%'")
        self.conn.commit()
        self.assertEqual(sv.get_rates(self.conn), {"freight_per_unit": 0.0, "duty_pct": 0.0})
        r = self.value(now({"A1": 160}))
        self.assertEqual((r["freight"], r["duty"]), (0.0, 0.0))

    def test_projection_never_sells_a_shipment_not_received(self):
        later_day = TODAY + dt.timedelta(days=9)
        # At the pace, 150 of the 160 would sell; only the 120 received can.
        r = self.value(now({"A1": 160}), later=now({"A1": 10}), as_of=later_day)
        self.assertEqual(r["projection"]["sold"], 120)
        self.assertEqual(r["projection"]["short"], 30)
        self.assertEqual(r["units"], 40)
        self.assertEqual(self.ship(r, self.new)["units"], 40)
        self.assertEqual(r["as_of"], later_day.isoformat())

    def test_today_has_no_projection(self):
        r = self.value(now({"A1": 160}))
        self.assertIsNone(r["projection"])

    def test_factory_stock_is_apart_and_unshipped(self):
        r = self.value(now({"A1": 160}))
        self.assertEqual(r["factory"]["units"], 0)


class Migration(unittest.TestCase):
    def test_received_shipments_start_paid_the_rest_not(self):
        import os
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "t.db")
            with mock.patch.object(database, "DB_PATH", path):
                database.init_db()
                c = database.get_conn()
                c.execute("ALTER TABLE shipments DROP COLUMN freight_paid")
                c.execute("ALTER TABLE shipments DROP COLUMN duty_paid")
                c.execute("INSERT INTO shipments (name, status, received_at) "
                          "VALUES ('in', 'shipped', '2031-01-01')")
                c.execute("INSERT INTO shipments (name, status) VALUES ('way', 'shipped')")
                c.execute("INSERT INTO shipments (name, status) VALUES ('d', 'draft')")
                c.commit()
                c.close()
                database.init_db()
                c = database.get_conn()
                got = {n: (f, d) for n, f, d in c.execute(
                    "SELECT name, freight_paid, duty_paid FROM shipments")}
                c.close()
        self.assertEqual(got, {"in": (1, 1), "way": (0, 0), "d": (0, 0)})


if __name__ == "__main__":
    unittest.main()
