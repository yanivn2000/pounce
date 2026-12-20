"""Tests for how the Cash forecast splits the month the balance date falls in
(db/cashflow_module.py: get_amazon_daily_net, _month_rest_share, build_forecast).

Run from the repo root:  python3 -m unittest tests.test_cashflow_split

Synthetic numbers on a synthetic calendar; no DB file of the app is read.
"""
import os
import sqlite3
import tempfile
import unittest
from datetime import date
from unittest import mock

import streamlit.logger
streamlit.logger.set_log_level("error")   # st.cache_data warns outside `streamlit run`

from db import cashflow_module as cf       # noqa: E402

YEAR = 2031                                # synthetic calendar
THROUGH = f"{YEAR + 1}-12-31"              # every earlier month fully imported


def december(front: float, back: float, cut: int = 20) -> dict:
    """A December that brings in `front` over days 1..cut and `back` after it."""
    out = {d: front / cut for d in range(1, cut + 1)}
    out.update({d: back / (31 - cut) for d in range(cut + 1, 32)})
    return out


class RestShare(unittest.TestCase):
    def share(self, daily_by_year, history=None, y=YEAR + 1, m=12, day=20, through=THROUGH):
        hist = history or (lambda yy: {m: sum(daily_by_year.get(yy, {}).values())})
        return cf._month_rest_share(hist, lambda yy, mm: daily_by_year.get(yy, {}),
                                    y, m, day, through)

    def test_follows_how_last_year_came_in(self):
        got = self.share({YEAR: december(90, 10)})
        self.assertAlmostEqual(got[0], 0.10)
        self.assertEqual(got[1], YEAR)
        self.assertNotAlmostEqual(got[0], 11 / 31, places=2)   # not the share of days left

    def test_uses_the_same_year_as_the_base(self):
        # last year's December not fully imported: two years back, as _base_month does
        got = self.share({YEAR - 1: december(60, 40), YEAR: december(90, 10)},
                         through=f"{YEAR}-12-30")
        self.assertAlmostEqual(got[0], 0.40)
        self.assertEqual(got[1], YEAR - 1)
        self.assertEqual(cf._base_month(lambda yy: {12: 100.0} if yy in (YEAR - 1, YEAR) else {},
                                        YEAR + 1, 12, f"{YEAR}-12-30", 0.0), 100.0)

    def test_no_usable_days_gives_none(self):
        self.assertIsNone(self.share({YEAR: {5: -30.0, 25: 10.0}},
                                     history=lambda yy: {12: 50.0}))
        self.assertIsNone(self.share({}, history=lambda yy: {}))
        self.assertIsNone(self.share({YEAR: december(90, 10)}, through=None))

    def test_share_stays_between_zero_and_one(self):
        self.assertEqual(self.share({YEAR: december(90, -30)}, history=lambda yy: {12: 60.0})[0], 0.0)
        self.assertEqual(self.share({YEAR: december(-30, 90)}, history=lambda yy: {12: 60.0})[0], 1.0)

    def test_month_end_and_a_leap_day(self):
        self.assertEqual(self.share({YEAR: december(90, 10)}, day=31)[0], 0.0)
        # Feb 2032 has a 29th, Feb 2031 had none: the last day goes by its length
        feb = {d: 1.0 for d in range(1, 29)}
        got = cf._month_rest_share(lambda yy: {2: 28.0}, lambda yy, mm: feb, 2032, 2, 28, THROUGH)
        self.assertAlmostEqual(got[0], 1 / 29)
        got = cf._month_rest_share(lambda yy: {2: 28.0}, lambda yy, mm: feb, 2032, 2, 14, THROUGH)
        self.assertAlmostEqual(got[0], 14 / 28)


class DailyNet(unittest.TestCase):
    def test_daily_net_matches_the_monthly_net(self):
        tmp = tempfile.mkdtemp()
        path = os.path.join(tmp, "t.db")
        conn = sqlite3.connect(path)
        conn.execute("""CREATE TABLE amazon_transactions (id INTEGER PRIMARY KEY, tx_hash TEXT, tx_date TEXT,
                        tx_type TEXT, product_details TEXT, gross_sales REAL DEFAULT 0, net_total REAL DEFAULT 0,
                        sales_tax REAL DEFAULT 0, withheld_tax REAL DEFAULT 0, month TEXT, year INTEGER,
                        marketplace TEXT, currency TEXT)""")
        rows = [
            ("a", f"{YEAR}-12-03 10:00:00", "Order Payment", "x", 50.0),
            ("b", f"{YEAR}-12-03 18:00:00", "Order Payment", "x", 30.0),
            ("c", f"{YEAR}-12-22 09:00:00", "Order Payment", "x", 20.0),
            ("d", f"{YEAR}-12-10 09:00:00", "Service Fees", cf._AGL_SHIPPING, -40.0),  # added back
            ("e", f"{YEAR}-12-15 09:00:00", "Transfer", "", -500.0),                  # not activity
            ("f", f"{YEAR}-11-30 09:00:00", "Order Payment", "x", 999.0),             # other month
        ]
        conn.executemany(
            "INSERT INTO amazon_transactions (tx_hash, tx_date, tx_type, product_details, net_total, month, "
            "year, marketplace, currency) VALUES (?,?,?,?,?,?,?, 'US', 'USD')",
            [(h, d, t, p, v, cf.MONTHS[int(d[5:7]) - 1], int(d[:4])) for h, d, t, p, v in rows])
        conn.commit()
        conn.close()
        with mock.patch.object(cf, "_get_conn_cf", lambda: sqlite3.connect(path)):
            daily = cf.get_amazon_daily_net(YEAR, 12, 3.5)
            monthly = cf.get_amazon_monthly_net(None, YEAR, 3.5)
        self.assertEqual(daily, {3: 80.0, 10: 0.0, 22: 20.0})   # the AGL day nets to 0
        self.assertAlmostEqual(sum(daily.values()), monthly[12])


class Forecast(unittest.TestCase):
    def test_balance_month_takes_what_last_year_brought_in_after_that_day(self):
        today = date.today()
        accounts = [(1, "Amazon", "LLC", "USD", 0.0, 0, 0, None, None)]
        # every year's month: 1,000 net, nine tenths of it by the 10th
        daily = {d: (900.0 / 10 if d <= 10 else 100.0 / 18) for d in range(1, 29)}
        with mock.patch.multiple(
                cf, get_accounts=lambda c: accounts, get_items=lambda c: [],
                get_completions_set=lambda c: set(), tx_complete_through=lambda c: "2999-12-31",
                get_amazon_monthly_net=lambda c, y, usd: {m: 1000.0 for m in range(1, 13)},
                get_amazon_daily_net=lambda y, m, usd: daily):
            _, res = cf.build_forecast(None, 2, 3.5, 0.0, f"{today.year}-{today.month:02d}-10")
        left = [f for f in res[0]["flows"] if f["name"] == "Amazon Payout (auto) Left"][0]
        n = __import__("calendar").monthrange(today.year, today.month)[1]
        self.assertAlmostEqual(left["amount"], 100.0)            # not 1,000 × days left
        self.assertNotAlmostEqual(left["amount"], 1000.0 * (n - 10) / n)
        self.assertAlmostEqual(left["split"]["share"], 0.10)
        self.assertAlmostEqual(left["split"]["by_days"], (n - 10) / n)
        nxt = [f for f in res[1]["flows"] if f["name"] == "Amazon Payout (auto) Left"][0]
        self.assertAlmostEqual(nxt["amount"], 1000.0)             # later months in full
        self.assertIsNone(nxt["split"])


if __name__ == "__main__":
    unittest.main()
