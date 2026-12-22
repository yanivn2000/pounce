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


def now(onhand, drafts=None, pace=None, sold=None, ca_from_us=None):
    return {"onhand": dict(onhand), "drafts": dict(drafts or {}), "daily": {},
            "starts": {"amazon.com": "x", "amazon.ca": "x"}, "imported_to": {},
            "est_days": {}, "left_out": [], "no_orders": [], "ca_from_us": ca_from_us,
            "pace": dict(pace or {}), "sold_by_key": dict(sold or {})}


def basis(fba_us=0, awd_us=0, fba_ca=0, copies=(), incoming=()):
    d = TODAY.isoformat()
    return {"stale": [], "location_dates": {"FBA_US": d, "AWD_US": d, "FBA_CA": d},
            "units_by_location": {"FBA_US": {"A1": fba_us}, "AWD_US": {"A1": awd_us},
                                  "FBA_CA": {"A1": fba_ca}},
            "ca_copies": list(copies), "incoming": list(incoming)}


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

    def value(self, held, as_of=None, b=None):
        with mock.patch("db.occasions.stock_now", return_value=held):
            return sv.stock_value(as_of=as_of, conn=self.conn, basis=b or basis())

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

    def test_a_newer_received_shipment_never_takes_one_on_the_way(self):
        fast = self.shipment("fast", "US", f"{Y}-03-02", {"S1": 5}, status="shipped",
                             shipped=f"{Y}-03-08", received=f"{Y}-03-09 09:00:00")
        sv.set_paid(fast, freight_paid=True, duty_paid=True)
        r = self.value(now({"A1": 70}))
        self.assertEqual(self.ship(r, self.new)["units"], 40)    # on the way: in full
        self.assertEqual(self.ship(r, fast)["units"], 30)
        self.assertEqual(self.ship(r, self.old)["units"], 0)
        self.assertAlmostEqual(r["freight"], 30 * 0.4)

    def test_stock_never_shipped_has_no_freight_or_duty(self):
        b = basis(fba_us=95)
        b["units_by_location"]["WH_CN"] = {"A1": 25}
        r = self.value(now({"A1": 160}), b=b)
        self.assertEqual(r["unshipped"]["units"], 25)
        self.assertEqual(self.ship(r, self.new)["units"], 40)
        self.assertEqual(self.ship(r, self.old)["units"], 95)
        self.assertEqual(r["earlier"]["units"], 0)
        self.assertAlmostEqual(r["freight"], 95 * 0.4)
        unpaid = [g for g in r["by_status"] if not g["freight_paid"]][0]
        self.assertEqual(unpaid["units"], 65)
        self.assertIn({"name": sv.UNSHIPPED_NAME, "units": 25}, unpaid["shipments"])

    def test_each_product_splits_paid_from_not_paid_units_and_lists_its_parts(self):
        sv.set_paid(self.new, freight_paid=True)           # freight paid, duty not
        b = basis(fba_us=95)
        b["units_by_location"]["WH_CN"] = {"A1": 25}
        r = self.value(now({"A1": 160}), b=b)               # 40 new + 25 never shipped + 95 old
        a = r["by_asin"]["A1"]
        self.assertEqual((a["freight_paid_units"], a["freight_unpaid_units"]), (135, 25))
        self.assertEqual((a["duty_paid_units"], a["duty_unpaid_units"]), (95, 65))
        self.assertAlmostEqual(a["freight"], a["freight_paid_units"] * 0.4)
        self.assertAlmostEqual(a["duty_paid_products"], 95 * 2.0)
        self.assertAlmostEqual(a["duty"], a["duty_paid_products"] * 0.20)
        parts = {p["source"]: (p["kind"], p["units"], p["freight_paid"], p["duty_paid"])
                 for p in a["parts"]}
        self.assertEqual(parts, {"new": ("on_the_way", 40, True, False),
                                 "old": ("received", 95, True, True),
                                 sv.UNSHIPPED_NAME: ("unshipped", 25, False, False)})
        for k in ("units", "products", "freight", "duty"):     # the parts add up to the row
            self.assertAlmostEqual(sum(p[k] for p in a["parts"]), a[k])
        r = self.value(now({"A1": 160}))                    # + 20 older stock, paid
        self.assertIn({"source": sv.EARLIER_NAME, "kind": "earlier", "units": 20,
                       "freight_paid": True, "duty_paid": True, "freight_basis": "rate",
                       "duty_basis": "rate", "products": 40.0,
                       "freight": 20 * 0.4, "duty": 40.0 * 0.20}, r["by_asin"]["A1"]["parts"])

    def test_an_actual_bill_replaces_the_rate_shared_over_what_shipped(self):
        # old shipped 100 units ($200 of product); 60 of them are still held.
        sv.set_actual(self.old, "freight", 150.0)          # $1.50 a unit
        sv.set_actual(self.old, "duty", 30.0)              # 15% of product value
        r = self.value(now({"A1": 100}))                   # 40 new + 60 old
        old = self.ship(r, self.old)
        self.assertEqual((old["units"], old["units_shipped"]), (60, 100))
        self.assertEqual((old["freight_basis"], old["duty_basis"]), ("actual", "actual"))
        self.assertAlmostEqual(old["freight"], 60 * 1.5)
        self.assertAlmostEqual(old["duty"], 60 * 2.0 * 0.15)
        self.assertAlmostEqual(r["freight"], 90.0)         # the new one is not paid
        a = r["by_asin"]["A1"]
        self.assertAlmostEqual(a["freight_actual"], 90.0)
        self.assertEqual(a["freight_rate_units"], 0)
        self.assertAlmostEqual(a["duty_actual"], 18.0)
        # the earlier stock stays at the rate
        r = self.value(now({"A1": 160}))                   # + 20 earlier
        a = r["by_asin"]["A1"]
        self.assertAlmostEqual(a["freight"], 100 * 1.5 + 20 * 0.4)
        self.assertEqual(a["freight_rate_units"], 20)
        # cleared: back to the rate
        sv.set_actual(self.old, "freight", None)
        r = self.value(now({"A1": 100}))
        self.assertAlmostEqual(self.ship(r, self.old)["freight"], 60 * 0.4)
        self.assertEqual(self.ship(r, self.old)["freight_basis"], "rate")

    def test_entering_a_bill_ticks_it_paid(self):
        sv.set_actual(self.new, "freight", 80.0)           # 40 units shipped: $2 a unit
        r = self.value(now({"A1": 40}))
        new = self.ship(r, self.new)
        self.assertTrue(new["freight_paid"])
        self.assertFalse(new["duty_paid"])
        self.assertAlmostEqual(r["freight"], 80.0)
        sv.set_actual(self.new, "freight", None)           # clearing keeps the tick
        self.assertTrue(self.ship(self.value(now({"A1": 40})), self.new)["freight_paid"])

    def test_canada_pays_no_duty_of_its_own(self):
        ca = self.shipment("to canada", "CA", f"{Y}-03-02", {"S1": 5}, status="shipped",
                           shipped=f"{Y}-03-08")
        sv.set_paid(ca, freight_paid=True)                 # duty never ticked
        r = self.value(now({"A1": 90}))                    # 50 ca + 40 new
        c = self.ship(r, ca)
        self.assertTrue(c["canada"])
        self.assertEqual((c["duty_basis"], c["duty_counted"]), ("in freight", True))
        self.assertAlmostEqual(c["freight"], 50 * 0.4)
        self.assertAlmostEqual(c["duty"], 0.0)
        a = r["by_asin"]["A1"]
        self.assertEqual(a["duty_unpaid_units"], 40)       # only the new US one
        self.assertAlmostEqual(a["duty_rate_products"], 0.0)
        self.assertIn(((True, True)), [(g["freight_paid"], g["duty_paid"])
                                       for g in r["by_status"]])
        sv.set_actual(ca, "freight", 25.0)                 # the bill, duty included
        self.assertAlmostEqual(self.ship(self.value(now({"A1": 90})), ca)["freight"], 25.0)
        sv.set_paid(ca, freight_paid=False)                # not paid: neither counts
        r = self.value(now({"A1": 90}))
        self.assertEqual((self.ship(r, ca)["freight"], self.ship(r, ca)["duty_counted"]),
                         (0.0, False))

    def test_is_canada(self):
        self.assertTrue(sv.is_canada("CA", "anything"))
        self.assertTrue(sv.is_canada("FBA", "XY CA APR - FBA1"))
        self.assertTrue(sv.is_canada("", "to Canada"))
        self.assertFalse(sv.is_canada("FBA", "XY FBA MAR - FBA1"))
        self.assertFalse(sv.is_canada("US", "CA warehouse"))
        self.assertFalse(sv.is_canada("FBA", "CALIFORNIA"))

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

    # Projection: 9 days after today. Stock 160 = FBA US 90 + AWD 30 + the
    # new shipment's 40 (on the way).
    LATER = TODAY + dt.timedelta(days=9)

    def test_projection_sells_from_fba_at_the_pace(self):
        r = self.value(now({"A1": 160}, pace={"A1": {"amazon.com": 5}}), as_of=self.LATER,
                       b=basis(fba_us=90, awd_us=30))
        self.assertEqual((r["projection"]["sold"], r["projection"]["short"]), (45, 0))
        self.assertEqual(r["units"], 115)
        self.assertEqual(r["as_of"], self.LATER.isoformat())

    def test_projection_never_sells_awd_or_a_shipment_not_received(self):
        r = self.value(now({"A1": 160}, pace={"A1": {"amazon.com": 20}}), as_of=self.LATER,
                       b=basis(fba_us=90, awd_us=30))
        self.assertEqual((r["projection"]["sold"], r["projection"]["short"]), (90, 90))
        self.assertEqual(r["units"], 70)                       # AWD 30 + the new 40
        self.assertEqual(self.ship(r, self.new)["units"], 40)

    def test_projection_starts_from_fba_less_what_sold_since_the_report(self):
        r = self.value(now({"A1": 160}, pace={"A1": {"amazon.com": 20}},
                           sold={"amazon.com": {"A1": 70}}),
                       as_of=self.LATER, b=basis(fba_us=90, awd_us=30))
        self.assertEqual(r["projection"]["sold"], 20)

    def test_each_marketplace_sells_its_own_fba_stock(self):
        # Canada sells only FBA CA's 10; US sells from FBA US
        r = self.value(now({"A1": 160}, pace={"A1": {"amazon.com": 1, "amazon.ca": 5}}),
                       as_of=self.LATER, b=basis(fba_us=80, fba_ca=10, awd_us=30))
        self.assertEqual((r["projection"]["sold"], r["projection"]["short"]), (9 + 10, 35))

    def test_canada_copies_sell_from_fba_us(self):
        r = self.value(now({"A1": 160}, pace={"A1": {"amazon.ca": 5}}, ca_from_us="x"),
                       as_of=self.LATER, b=basis(fba_us=90, awd_us=30, copies=["A1"]))
        self.assertEqual((r["projection"]["sold"], r["projection"]["short"]), (45, 0))

    def test_other_channels_dont_draw_counted_stock(self):
        r = self.value(now({"A1": 160}, pace={"A1": {"Non-Amazon US": 5, "amazon.de": 5}}),
                       as_of=self.LATER, b=basis(fba_us=90, awd_us=30))
        self.assertEqual(r["projection"]["sold"], 0)

    def test_inbound_of_a_shipment_not_received_doesnt_sell(self):
        inc = [{"kind": "in_transit", "status": "arrived", "seen": ("FBA_US", "x"),
                "by_asin": {"A1": 40}}]
        r = self.value(now({"A1": 160}, pace={"A1": {"amazon.com": 20}}), as_of=self.LATER,
                       b=basis(fba_us=130, awd_us=30, incoming=inc))
        self.assertEqual(r["projection"]["sold"], 90)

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

    def test_actual_bill_columns_are_added_empty(self):
        import os
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "t.db")
            with mock.patch.object(database, "DB_PATH", path):
                database.init_db()
                c = database.get_conn()
                c.execute("ALTER TABLE shipments DROP COLUMN freight_actual")
                c.execute("ALTER TABLE shipments DROP COLUMN duty_actual")
                c.execute("INSERT INTO shipments (name, status) VALUES ('s', 'shipped')")
                c.commit()
                c.close()
                database.init_db()
                c = database.get_conn()
                got = c.execute("SELECT freight_actual, duty_actual FROM shipments").fetchall()
                c.close()
        self.assertEqual([tuple(r) for r in got], [(None, None)])


if __name__ == "__main__":
    unittest.main()
