"""Tests for the Inventory › Stock overview's reading of the reports
(db/inventory.py get_latest_inventory, get_inventory_overview).

Run from the repo root:  python3 -m unittest tests.test_inventory_overview

- Each report location is read at its latest report: an ASIN that report no
  longer lists holds nothing there (its older row is not used). Manual
  locations are read at each ASIN's latest entry.
- FBA CA rows that repeat the FBA US stock (Remote Fulfillment) are the US
  units: left out of FBA CA, counted once, under FBA US.

Synthetic products and a synthetic calendar on a temporary DB; the app's own DB
file is never opened.
"""
import os
import tempfile
import unittest
from unittest import mock

import pandas as pd

import streamlit.logger
streamlit.logger.set_log_level("error")   # st.cache_data warns outside `streamlit run`

from db import database                   # noqa: E402
from db import inventory as inv           # noqa: E402

Y = 2031                                  # synthetic calendar


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self._db = mock.patch.object(database, "DB_PATH", os.path.join(self.tmp.name, "t.db"))
        self._db.start()
        database.init_db()
        self.conn = database.get_conn()

    def tearDown(self):
        self.conn.close()
        self._db.stop()
        self.tmp.cleanup()

    def report(self, loc, day, rows):
        """rows: {asin: (available, inbound, reserved)}"""
        for a, (av, ib, rs) in rows.items():
            self.conn.execute(
                "INSERT INTO inventory_snapshots (snapshot_date, asin, location, "
                "units_available, units_inbound, units_reserved) VALUES (?,?,?,?,?,?)",
                (day, a, loc, av, ib, rs))
        self.conn.commit()

    def overview(self, sales=None):
        df = inv.get_inventory_overview({}, sales or {})
        return df.set_index("asin")


class LatestReport(Base):
    def test_report_location_reads_its_latest_report_only(self):
        self.report("AWD_US", f"{Y}-02-01", {"A1": (50, 0, 0), "A2": (30, 0, 0)})
        self.report("AWD_US", f"{Y}-03-01", {"A1": (40, 0, 0)})      # A2 no longer listed
        df = inv.get_latest_inventory()
        awd = df[df["location"] == "AWD_US"].set_index("asin")
        self.assertEqual(list(awd.index), ["A1"])
        self.assertEqual(int(awd.loc["A1", "units_available"]), 40)

    def test_manual_location_reads_each_asins_latest_entry(self):
        self.report("PRODUCTION", f"{Y}-02-01", {"A1": (100, 0, 0)})
        self.report("PRODUCTION", f"{Y}-03-01", {"A2": (70, 0, 0)})
        df = inv.get_latest_inventory()
        prod = df[df["location"] == "PRODUCTION"].set_index("asin")
        self.assertEqual(sorted(prod.index), ["A1", "A2"])
        self.assertEqual(int(prod.loc["A1", "units_available"]), 100)

    def test_overview_total_leaves_out_unlisted_older_rows(self):
        self.report("FBA_US", f"{Y}-03-01", {"A1": (10, 0, 0), "A2": (5, 0, 0)})
        self.report("AWD_US", f"{Y}-02-01", {"A2": (30, 0, 0)})
        self.report("AWD_US", f"{Y}-03-01", {"A1": (40, 0, 0)})
        df = self.overview()
        self.assertEqual(int(df.loc["A2", "AWD_US"]), 0)
        self.assertEqual(int(df.loc["A2", "total_available"]), 5)


class RemoteFulfillment(Base):
    def setUp(self):
        super().setUp()
        self.day = f"{Y}-03-01"
        self.report("FBA_US", self.day, {"A1": (500, 20, 4), "A2": (300, 0, 0)})
        # A1 in Canada repeats US (no Canada stock); A2 has its own Canada stock
        self.report("FBA_CA", self.day, {"A1": (500, 20, 4), "A2": (40, 0, 1)})

    def test_mirror_counts_once_under_fba_us(self):
        df = self.overview()
        self.assertEqual(int(df.loc["A1", "FBA_CA"]), 0)
        self.assertEqual(int(df.loc["A1", "narf_ca"]), 500)
        self.assertEqual(int(df.loc["A1", "total_available"]), 500)

    def test_own_canada_stock_still_counts(self):
        df = self.overview()
        self.assertEqual(int(df.loc["A2", "FBA_CA"]), 40)
        self.assertEqual(int(df.loc["A2", "narf_ca"]), 0)
        self.assertEqual(int(df.loc["A2", "total_available"]), 340)

    def test_canada_days_of_cover_not_from_us_stock(self):
        df = self.overview({("A1", "amazon.ca"): 2.0, ("A2", "amazon.ca"): 2.0})
        self.assertTrue(pd.isna(df.loc["A1", "days_fba_ca"]))       # no cover figure
        self.assertEqual(df.loc["A2", "days_fba_ca"], 20)

    def test_same_rule_as_the_cash_forecast(self):
        from db.cashflow_module import ca_mirror_asins
        self.assertEqual(ca_mirror_asins(self.conn, self.day), {"A1"})


if __name__ == "__main__":
    unittest.main()
