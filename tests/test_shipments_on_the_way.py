"""Tests for shipments on the way in the Cash forecast's stock value
(db/cashflow_module.py get_inventory_value_basis; db/shipments.py mark_received).

Run from the repo root:  python3 -m unittest tests.test_shipments_on_the_way

A shipped shipment counts on top of the inventory reports until its goods show
in the destination's report (then the report holds it) or it is marked
received. Synthetic products and a synthetic calendar on a temporary DB; the
app's own DB file is never opened.
"""
import os
import sqlite3
import tempfile
import unittest
from unittest import mock

import streamlit.logger
streamlit.logger.set_log_level("error")   # st.cache_data warns outside `streamlit run`

from db import database                   # noqa: E402
from db import cashflow_module as cf      # noqa: E402
from db import shipments as sh            # noqa: E402

Y = 2031                                  # synthetic calendar
COST = {"A1": 2.0, "A2": 3.0}


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        path = os.path.join(self.tmp.name, "t.db")
        self._db = mock.patch.object(database, "DB_PATH", path)
        self._db.start()
        database.init_db()
        self._cost = mock.patch("db.productions.get_unified_unit_cost_map",
                                return_value=dict(COST))
        self._cost.start()
        self.conn = database.get_conn()
        for sku, asin in (("S1", "A1"), ("S2", "A2")):
            self.conn.execute("INSERT INTO products_catalog (sku, asin, name, carton_units) "
                              "VALUES (?, ?, ?, 10)", (sku, asin, sku))
        self.conn.commit()

    def tearDown(self):
        self.conn.close()
        self._cost.stop()
        self._db.stop()
        self.tmp.cleanup()

    # ── helpers ──
    def report(self, loc, day, rows):
        """rows: {asin: (available, inbound, reserved)}"""
        for a, (av, ib, rs) in rows.items():
            self.conn.execute(
                "INSERT INTO inventory_snapshots (snapshot_date, asin, location, "
                "units_available, units_inbound, units_reserved) VALUES (?,?,?,?,?,?)",
                (day, a, loc, av, ib, rs))
        self.conn.commit()

    def shipment(self, name, dest, created, cartons, status="draft", shipped=None,
                 received=None):
        cur = self.conn.execute(
            "INSERT INTO shipments (name, destination, status, created_at, updated_at, "
            "received_at) VALUES (?,?,?,?,?,?)",
            (name, dest, status, created + " 08:00:00", (shipped or created) + " 08:00:00",
             received))
        sid = cur.lastrowid
        for sku, n in cartons.items():
            self.conn.execute("INSERT INTO shipment_lines (shipment_id, sku, num_cartons) "
                              "VALUES (?,?,?)", (sid, sku, n))
        self.conn.commit()
        return sid

    def basis(self):
        return cf.get_inventory_value_basis(self.conn)

    def entry(self, b, sid):
        return next(e for e in b["incoming"] if e["id"] == sid)

    def reports_now(self, day=f"{Y}-03-10", ca=None):
        """Every Amazon report on the same day (one round)."""
        self.report("FBA_US", day, {"A1": (100, 0, 0)})
        self.report("AWD_US", day, {"A1": (50, 0, 0)})
        self.report("FBA_UK", day, {"A2": (40, 0, 0)})
        self.report("FBA_CA", day, ca or {"A2": (30, 0, 0)})


class OnTheWay(Base):
    def test_shipped_not_in_any_report_counts_as_on_the_way(self):
        self.reports_now(f"{Y}-02-01")
        self.reports_now()
        sid = self.shipment("CA one", "CA", f"{Y}-02-15", {"S2": 6},
                            status="shipped", shipped=f"{Y}-03-01")
        b = self.basis()
        e = self.entry(b, sid)
        self.assertEqual((e["kind"], e["status"], e["shipped"]),
                         ("in_transit", "counted", f"{Y}-03-01"))
        self.assertAlmostEqual(b["transit_value"], 60 * 3.0)
        self.assertAlmostEqual(b["draft_value"], 0.0)
        self.assertAlmostEqual(b["incoming_value"], 60 * 3.0)
        self.assertEqual(b["incoming_units_by_asin"], {"A2": 60})

    def test_received_is_not_counted(self):
        self.reports_now()
        self.shipment("CA one", "CA", f"{Y}-02-15", {"S2": 6}, status="shipped",
                      shipped=f"{Y}-03-01", received=f"{Y}-03-09 10:00:00")
        b = self.basis()
        self.assertEqual(b["incoming"], [])
        self.assertAlmostEqual(b["incoming_value"], 0.0)

    def test_held_once_the_destination_report_lists_it(self):
        self.reports_now(f"{Y}-02-01")
        self.reports_now(ca={"A2": (30, 60, 0)})        # its 60 units now inbound
        sid = self.shipment("CA one", "CA", f"{Y}-02-15", {"S2": 6},
                            status="shipped", shipped=f"{Y}-03-01")
        b = self.basis()
        e = self.entry(b, sid)
        self.assertEqual(e["status"], "arrived")
        self.assertEqual(e["seen"], ("FBA_CA", f"{Y}-03-10"))
        self.assertAlmostEqual(b["incoming_value"], 0.0)

    def test_drafts_and_on_the_way_add_up(self):
        self.reports_now()
        self.shipment("UK draft", "UK", f"{Y}-03-05", {"S2": 2})
        self.shipment("US sent", "US", f"{Y}-02-20", {"S1": 3}, status="shipped",
                      shipped=f"{Y}-03-01")
        b = self.basis()
        self.assertAlmostEqual(b["draft_value"], 20 * 3.0)
        self.assertAlmostEqual(b["transit_value"], 30 * 2.0)
        self.assertAlmostEqual(b["incoming_value"], 20 * 3.0 + 30 * 2.0)
        self.assertEqual(b["incoming_units_by_asin"], {"A1": 30, "A2": 20})

    def test_forecast_starts_from_on_hand_plus_incoming(self):
        self.reports_now()
        self.shipment("US sent", "US", f"{Y}-02-20", {"S1": 3}, status="shipped",
                      shipped=f"{Y}-03-01")
        b = self.basis()
        with mock.patch.object(cf, "orders_imported_to", return_value={}):
            rows = cf.get_inventory_value_forecast(self.conn, 1, 0.0, 3.7, 0.0, basis=b)
        self.assertAlmostEqual(rows[0]["start_value"], b["onhand_value"] + 30 * 2.0)

    def test_db_without_received_at_counts_no_shipped_one(self):
        self.reports_now()
        self.shipment("US sent", "US", f"{Y}-02-20", {"S1": 3}, status="shipped",
                      shipped=f"{Y}-03-01")
        self.conn.execute("ALTER TABLE shipments DROP COLUMN received_at")
        self.conn.commit()
        b = self.basis()
        self.assertEqual(b["incoming"], [])


class ThirdPartyWarehouse(Base):
    """3PL reports list no inbound: a shipment shows up as growth in stock."""

    def setUp(self):
        super().setUp()
        self.reports_now(f"{Y}-02-01")
        self.report("3PL_UK", f"{Y}-02-01", {"A2": (200, 0, 0)})
        self.reports_now()
        self.sid = self.shipment("UK 3PL", "UK", f"{Y}-02-15", {"S2": 10},
                                 status="shipped", shipped=f"{Y}-02-20")

    def test_growth_in_stock_means_it_arrived(self):
        self.report("3PL_UK", f"{Y}-03-10", {"A2": (300, 0, 0)})   # +100 = the shipment
        b = self.basis()
        self.assertEqual(self.entry(b, self.sid)["status"], "arrived")
        self.assertEqual(self.entry(b, self.sid)["seen"], ("3PL_UK", f"{Y}-03-10"))
        self.assertAlmostEqual(b["incoming_value"], 0.0)

    def test_no_growth_still_on_the_way(self):
        self.report("3PL_UK", f"{Y}-03-10", {"A2": (190, 0, 0)})
        b = self.basis()
        self.assertEqual(self.entry(b, self.sid)["status"], "counted")
        self.assertAlmostEqual(b["transit_value"], 100 * 3.0)

    def test_stale_3pl_report_holds_nothing(self):
        b = self.basis()                                            # 3PL only at Feb 1
        self.assertIn("3PL_UK", [s["location"] for s in b["stale"]])
        self.assertEqual(self.entry(b, self.sid)["status"], "counted")

    def test_no_earlier_report_to_measure_from(self):
        self.conn.execute("DELETE FROM inventory_snapshots WHERE location='3PL_UK'")
        self.report("3PL_UK", f"{Y}-03-10", {"A2": (300, 0, 0)})
        b = self.basis()
        self.assertEqual(self.entry(b, self.sid)["status"], "counted")


class CanadaMirrors(Base):
    """A CA report with no US report of the same day: ASINs that repeated US stock
    on the last day both reported stay mirrors only while their inbound is a US
    inbound — one with Canada's own inbound since is real Canada stock."""

    def test_own_canada_inbound_is_not_a_mirror(self):
        # Feb 1: A2 in Canada repeats US (Remote Fulfillment)
        self.report("FBA_US", f"{Y}-02-01", {"A1": (100, 0, 0), "A2": (50, 0, 0)})
        self.report("AWD_US", f"{Y}-02-01", {"A1": (50, 0, 0)})
        self.report("FBA_UK", f"{Y}-02-01", {"A2": (40, 0, 0)})
        self.report("FBA_CA", f"{Y}-02-01", {"A2": (50, 0, 0)})
        sid = self.shipment("CA one", "CA", f"{Y}-02-15", {"S2": 6})
        # Mar 3: Canada alone, A2 now lists the draft's 60 units inbound
        self.report("FBA_CA", f"{Y}-03-03", {"A2": (5, 60, 0)})
        # Mar 9/10: the rest of the round; the inbound has been received
        self.report("FBA_US", f"{Y}-03-10", {"A1": (100, 0, 0), "A2": (45, 0, 0)})
        self.report("AWD_US", f"{Y}-03-10", {"A1": (50, 0, 0)})
        self.report("FBA_UK", f"{Y}-03-10", {"A2": (40, 0, 0)})
        self.report("FBA_CA", f"{Y}-03-10", {"A2": (62, 0, 0)})
        e = self.entry(self.basis(), sid)
        self.assertEqual(e["status"], "arrived")
        self.assertEqual(e["seen"], ("FBA_CA", f"{Y}-03-03"))


    def test_copy_stays_a_copy_when_us_inbound_changed_in_between(self):
        # A1 repeats US on Feb 1 and Mar 10; on Mar 3 (Canada alone) it lists
        # a US inbound that neither US report shows — still the US units.
        for day, us in ((f"{Y}-02-01", (100, 0, 4)), (f"{Y}-03-10", (90, 30, 2))):
            self.report("FBA_US", day, {"A1": us})
            self.report("FBA_CA", day, {"A1": us})
        self.report("FBA_CA", f"{Y}-03-03", {"A1": (95, 12, 3)})
        from db.cashflow_module import ca_mirror_asins
        self.assertEqual(ca_mirror_asins(self.conn, f"{Y}-03-03"), {"A1"})


class MarkReceived(Base):
    def test_mark_and_undo(self):
        sid = self.shipment("US sent", "US", f"{Y}-02-20", {"S1": 3}, status="shipped",
                            shipped=f"{Y}-03-01")
        sh.mark_received(sid)
        got = sh.get_shipment(sid)
        self.assertIsNotNone(got["received_at"])
        self.assertTrue(got["updated_at"].startswith(f"{Y}-03-01"))   # shipped day kept
        sh.mark_received(sid, False)
        self.assertIsNone(sh.get_shipment(sid)["received_at"])

    def test_a_draft_cannot_be_received(self):
        sid = self.shipment("draft", "US", f"{Y}-02-20", {"S1": 3})
        sh.mark_received(sid)
        self.assertIsNone(sh.get_shipment(sid)["received_at"])


if __name__ == "__main__":
    unittest.main()
