"""Tests for db/stockouts.py (Inventory › Stock-outs).

Run from the repo root:  python3 -m unittest tests.test_stockouts

Every case is built from synthetic in-memory inputs (the dict load_inputs returns);
no DB file is read. Product ids are generic, the calendar is a synthetic year.

Each guard is also shown able to fail: the same case with the guard switched off
(a constant patched, a helper replaced, or the evidence taken away) must give the
wrong answer, so a passing test is never vacuous.
"""
import json
import sqlite3
import time
import unittest
from datetime import date, timedelta
from unittest import mock

import numpy as np
import pandas as pd

import streamlit.logger
streamlit.logger.set_log_level("error")   # db.cashflow_module's caches warn outside `streamlit run`

from db import stockouts as so                  # noqa: E402
from db.database import _migrate_stockout_marks  # noqa: E402

US, CA, UK = "amazon.com", "amazon.ca", "amazon.co.uk"
YEAR = 2031                       # synthetic calendar
QUIET = date(YEAR, 3, 20)         # from this start, days 100..160 are clear of every
                                  # gifting peak and season-end guard window (US, CA, UK)
NO_GUARD = lambda mkt, days: (np.zeros(len(days), bool), np.array([""] * len(days), dtype=object))


# ── synthetic inputs ──────────────────────────────────────────────────────────
def _day(start, t):
    return (start + timedelta(days=int(t))).isoformat()


def make_inputs(series, start, reports=(), notes=(), themes=None, names=None, price=20.0):
    """series {(asin, mkt): daily units}; reports [(t, location, asin, avail, inbound,
    reserved)]; notes [(t, asin, mkt, change_type, text)]; t = day index from start."""
    rows = [(a, m, _day(start, t), float(x), float(x) * price, float(x))
            for (a, m), u in series.items() for t, x in enumerate(u) if x > 0]
    return {
        "orders": pd.DataFrame(rows, columns=["asin", "marketplace", "day", "units", "rev", "qp"]),
        "inv": pd.DataFrame([(_day(start, t), loc, a, av, ib, rs) for t, loc, a, av, ib, rs in reports],
                            columns=["day", "location", "asin", "a", "i", "r"]),
        "notes": pd.DataFrame([(k + 1, _day(start, t), a, m, ct, txt)
                               for k, (t, a, m, ct, txt) in enumerate(notes)],
                              columns=["id", "day", "asin", "marketplace", "change_type", "notes"]),
        "themes": pd.DataFrame(sorted((themes or {}).items()), columns=["asin", "theme"]),
        "names": dict(names or {}),
    }


def evs(res, asin, mkt=US, key="events", causes=None):
    return [e for e in res[key] if e["asin"] == asin and e["marketplace"] == mkt
            and (causes is None or e["cause"] in causes)]


def days_of(events):
    out = set()
    for e in events:
        d = date.fromisoformat(e["start"])
        while d <= date.fromisoformat(e["end"]):
            out.add(d.isoformat())
            d += timedelta(days=1)
    return out


def span(start, t0, t1):
    """Day isos of indices t0..t1 inclusive."""
    return {_day(start, t) for t in range(t0, t1 + 1)}


# ── scenarios ─────────────────────────────────────────────────────────────────
def zero_in_rising_market(reports=True):
    """6 siblings rise; F0 sells nothing for 10 days. Reports on day 5 and day 10 of the
    outage show 0 available (after the last report, stock is only *projected*: one report
    on day 5 alone makes the last 5 days a separate medium-confidence piece)."""
    T, D = 150, 110
    t = np.arange(T)
    rise = np.round(np.where(t < 90, 10.0, 10.0 + (t - 90) * (10.0 / 60)))
    ser = {(f"F{k}", US): rise.copy() for k in range(6)}
    ser.update({(f"G{k}", US): np.full(T, 10.0) for k in range(4)})
    truth = float(ser[("F0", US)][D:D + 10].sum())
    ser[("F0", US)][D:D + 10] = 0
    themes = {**{f"F{k}": "fam_f" for k in range(6)}, **{f"G{k}": "fam_g" for k in range(4)}}
    reps = [(D + 4, "FBA_US", "F0", 0, 0, 0), (D + 9, "FBA_US", "F0", 0, 0, 0)] if reports else []
    return make_inputs(ser, QUIET, reports=reps, themes=themes), D, truth


def lone_peer_case(peer_level, seed=0):
    """Real-shaped (weekly cycle, Poisson) series T0 at zero for 14 days, no report. Its
    family has one other product, P0, selling peer_level x its rate on those days."""
    rng = np.random.default_rng(seed)
    T, D = 150, 110
    t = np.arange(T)
    rate = 30 * (1 + 0.25 * np.sin(2 * np.pi * t / 7)) * np.where(t < 90, 1.0, 1.0 + (t - 90) / 60)
    ser = {("T0", US): rng.poisson(rate).astype(float), ("P0", US): rng.poisson(rate).astype(float)}
    for k in range(10):
        ser[(f"G{k}", US)] = rng.poisson(rate).astype(float)
    truth = float(rate[D:D + 14].sum())
    ser[("T0", US)][D:D + 14] = 0
    ser[("P0", US)][D:D + 14] = rng.poisson(peer_level * rate[D:D + 14])
    themes = {"T0": "small_fam", "P0": "small_fam", **{f"G{k}": "big_fam" for k in range(10)}}
    return make_inputs(ser, QUIET, themes=themes), D, truth


def drop_with_stock(kind, to_end=False):
    """F0 falls to 40% for 14 days (or to the last day) while its siblings hold.
    kind 'plenty': reports far above need; 'short': below need but never out."""
    T = 140 if not to_end else 124
    t0, t1 = 110, (124 if not to_end else T)
    ser = {(f"F{k}", US): np.full(T, 20.0) for k in range(6)}
    u = np.full(T, 20.0)
    u[t0:t1] = 8.0
    ser[("F0", US)] = u
    if kind == "plenty":
        r2 = min(130, T - 1)
        reps = [(100, "FBA_US", "F0", 3000, 0, 0), (r2, "FBA_US", "F0", int(3000 - u[100:r2].sum()), 0, 0)]
    else:
        reps = [(110, "FBA_US", "F0", 150, 0, 0), (123, "FBA_US", "F0", int(150 - u[110:123].sum()), 0, 0)]
    return make_inputs(ser, QUIET, reports=reps, themes={f"F{k}": "fam" for k in range(6)}), (t0, t1 - 1)


def season_end(stock="in", proof=False):
    """8 'mom' products rise into Mother's Day and fall to 20% of the peak after it; half
    of them fall a week later than the others, so the early fallers sit below what their
    peers imply (a drop on paper). Six plain products hold flat."""
    H = so.gifting_days(US, YEAR)["mothers"]
    h, T = 80, 106
    start = H - timedelta(days=h)
    t = np.arange(T)
    ser, names, themes = {}, {}, {}
    for k in range(8):
        c = np.full(T, 20.0)
        ramp = (t >= h - 14) & (t < h)
        c[ramp] = 20 + 40 * (t[ramp] - (h - 14) + 1) / 14
        c[t >= h] = 12.0
        if k >= 4:
            c[(t >= h) & (t < h + 6)] = 36.0
        ser[(f"M{k}", US)] = np.round(c)
        names[f"M{k}"], themes[f"M{k}"] = f"Best Mom Mug {k}", "mom_fam"
    for k in range(6):
        ser[(f"N{k}", US)] = np.full(T, 20.0)
        names[f"N{k}"], themes[f"N{k}"] = f"Coffee Mug {k}", "plain_fam"
    if proof:                                  # M0: its last units are reserved, none sellable
        u0 = ser[("M0", US)]
        u0[h + 2:h + 10] = 8.0
    rows = {}
    if stock == "in":
        rows = {d: {f"M{k}": (5000, 0, 0) for k in range(8)} for d in (h - 20, h + 2, h + 10)}
    elif stock == "short":                     # below 14 days of demand, never near zero
        rows = {h: {}, h + 6: {}}
        for k in range(8):
            u = ser[(f"M{k}", US)]
            a0 = 150 if k < 4 else 300
            rows[h][f"M{k}"] = (a0, 0, 0)
            rows[h + 6][f"M{k}"] = (int(a0 - u[h:h + 6].sum()), 0, 0)
    if proof:
        u0 = ser[("M0", US)]
        rows[h - 20]["M0"] = (int(u0[h - 20:h + 2].sum() + 64), 0, 0)
        rows[h + 2]["M0"] = (0, 0, 64)
        rows[h + 10]["M0"] = (0, 0, 0)
    reps = [(d, "FBA_US", a, *v) for d, r in rows.items() for a, v in r.items()]
    return make_inputs(ser, start, reports=reps, themes=themes, names=names), start, h


def mirror_case():
    """X sells in the US and in Canada. Canada first holds its own stock, then its FBA_CA
    rows copy the US rows (Remote Fulfillment): the US pool serves both, and the combined
    sales empty it (both markets sell nothing for 10 days). The last CA report is its own
    again and shows 0."""
    T = 150
    ser = {}
    for k in range(1, 5):
        ser[(f"P{k}", US)], ser[(f"P{k}", CA)] = np.full(T, 10.0), np.full(T, 5.0)
    us, ca = np.full(T, 10.0), np.full(T, 5.0)
    us[120:130] = 0
    ca[120:130] = 0
    ser[("X", US)], ser[("X", CA)] = us, ca
    a_last = int(500 - (us[135:149] + ca[135:149]).sum())
    reps = [(60, "FBA_US", "X", 800, 0, 0), (60, "FBA_CA", "X", 400, 0, 0),        # CA's own stock
            (100, "FBA_US", "X", 300, 50, 0), (100, "FBA_CA", "X", 300, 50, 0),    # mirror
            (129, "FBA_US", "X", 0, 50, 0), (129, "FBA_CA", "X", 0, 50, 0),        # mirror, out
            (135, "FBA_US", "X", 500, 0, 0), (135, "FBA_CA", "X", 500, 0, 0),      # mirror, restocked
            (149, "FBA_US", "X", a_last, 0, 0), (149, "FBA_CA", "X", 0, 0, 0)]     # CA own again
    themes = {a: "fam" for a in ("X", "P1", "P2", "P3", "P4")}
    return make_inputs(ser, QUIET, reports=reps, themes=themes), _day(QUIET, T - 1)


def mirror_now_case():
    """X as in mirror_case, but the Canada rows copy the US rows to the last day,
    which ends short: 40 units against 15 a day. A note on day 140 (Canada)."""
    T = 150
    ser = {}
    for k in range(1, 5):
        ser[(f"P{k}", US)], ser[(f"P{k}", CA)] = np.full(T, 10.0), np.full(T, 5.0)
    us, ca = np.full(T, 10.0), np.full(T, 5.0)
    ser[("X", US)], ser[("X", CA)] = us, ca
    a135 = int(40 + (us[135:149] + ca[135:149]).sum())
    reps = [(60, "FBA_US", "X", 2200, 0, 0), (60, "FBA_CA", "X", 400, 0, 0),       # CA's own stock
            (100, "FBA_US", "X", 1600, 0, 0), (100, "FBA_CA", "X", 1600, 0, 0),    # mirror
            (135, "FBA_US", "X", a135, 0, 0), (135, "FBA_CA", "X", a135, 0, 0),
            (149, "FBA_US", "X", 40, 0, 0), (149, "FBA_CA", "X", 40, 0, 0)]        # short
    themes = {a: "fam" for a in ("X", "P1", "P2", "P3", "P4")}
    notes = [(140, "X", CA, "Ads", "paused ads, low stock")]
    return make_inputs(ser, QUIET, reports=reps, notes=notes, themes=themes), _day(QUIET, T - 1)


def tail_case(with_reports):
    """Z sells for 100 days, then nothing for 90 days (to the last day)."""
    T = 190
    ser = {(f"F{k}", US): np.full(T, 10.0) for k in range(5)}
    u = np.full(T, 10.0)
    u[100:] = 0
    ser[("Z", US)] = u
    reps = [(d, "FBA_US", "Z", 0, 0, 0) for d in (105, 125, 145, 165, 185)] if with_reports else []
    return make_inputs(ser, QUIET, reports=reps, themes={a: "fam" for a, _ in ser}), 99


def facet_case():
    """A mom product T shares its family with a dad product D. The mother pool rises into
    Mother's Day and falls to 30% of normal after it; the father pool stays flat."""
    H = so.gifting_days(US, YEAR)["mothers"]
    h, T = 80, 106
    start = H - timedelta(days=h)
    t = np.arange(T)
    mom = np.full(T, 30.0)
    ramp = (t >= h - 14) & (t < h)
    mom[ramp] = 30 + 60 * (t[ramp] - (h - 14) + 1) / 14
    mom[t >= h] = 9.0
    mom = np.round(mom)
    ser = {("T", US): mom.copy(), ("D", US): np.full(T, 30.0)}
    names = {"T": "Mom Life Mug", "D": "Dad Joke Mug"}
    themes = {"T": "mixed_fam", "D": "mixed_fam"}
    for k in range(5):
        ser[(f"M{k}", US)], names[f"M{k}"], themes[f"M{k}"] = mom.copy(), f"Mother Mug {k}", f"mfam{k % 2}"
        ser[(f"P{k}", US)], names[f"P{k}"], themes[f"P{k}"] = np.full(T, 30.0), f"Father Mug {k}", f"pfam{k % 2}"
    return make_inputs(ser, start, themes=themes, names=names), start, h


def random_market(seed=3, n_asins=50, T=730):
    """n_asins x (US, CA, UK) Poisson series over T days with 10 report days."""
    rng = np.random.default_rng(seed)
    t = np.arange(T)
    season = 1 + 0.5 * np.sin(2 * np.pi * t / 365)
    ser, themes, names = {}, {}, {}
    for k in range(n_asins):
        a = f"A{k:02d}"
        themes[a] = f"fam{k % 5}"
        names[a] = ("Mom " if k % 3 == 0 else "Dad " if k % 3 == 1 else "") + f"Mug {k}"
        for m, base in ((US, 8), (CA, 3), (UK, 4)):
            ser[(a, m)] = rng.poisson(base * season * rng.uniform(0.5, 1.5)).astype(float)
    reps = [(int(d), loc, f"A{k:02d}", int(rng.integers(0, 400)), int(rng.integers(0, 50)),
             int(rng.integers(0, 10)))
            for d in np.linspace(T - 330, T - 10, 10).astype(int)
            for loc in ("FBA_US", "FBA_CA", "FBA_UK") for k in range(n_asins)]
    return make_inputs(ser, date(YEAR, 1, 1), reports=reps, themes=themes, names=names)


# ── SPEC §12 ──────────────────────────────────────────────────────────────────
class SpecTests(unittest.TestCase):

    def _assert_caught(self, res, asin, start, t0, t1, truth, tol, mkt=US):
        """Exactly one stock-cause event, covering exactly days t0..t1, with lost units
        within tol of what the product would have sold."""
        stock = evs(res, asin, mkt, causes=so.STOCK_CAUSES)
        self.assertEqual(len(stock), 1, stock)
        e = stock[0]
        self.assertEqual((e["start"], e["end"]), (_day(start, t0), _day(start, t1)))
        self.assertEqual(e["cause"], "stockout")
        self.assertLessEqual(abs(e["lost_units"] - truth), tol * truth,
                             f"lost {e['lost_units']} vs would-have-sold {truth}")
        return e

    def test_01_season_end_no_events(self):
        """A family falling after a gifting day: no stockout/rationing, and the fall days
        never land in events (suppressed or absent). With stock short (not out) the early
        fallers would read as rationing; with stock in, as drops."""
        for stock, would_be in (("in", "unknown_drop"), ("short", "rationing")):
            with self.subTest(stock=stock):
                inp, start, h = season_end(stock)
                fall = span(start, h, h + 25)
                res = so.detect(inp)
                fam = [f"M{k}" for k in range(8)]
                self.assertFalse([e for a in fam for e in evs(res, a, causes=so.STOCK_CAUSES)])
                self.assertFalse([e for a in fam for e in evs(res, a) if days_of([e]) & fall])
                self.assertTrue(res["suppressed"], "the guard never fired: the case is vacuous")
                # can fail: without the guard the early fallers' drop lands in events
                with mock.patch.object(so, "guard_mask", NO_GUARD):
                    off = so.detect(inp)
                hit = [e for a in fam for e in evs(off, a) if days_of([e]) & fall]
                self.assertTrue(hit)
                self.assertTrue(all(e["cause"] == would_be for e in hit), hit)

    def test_02_one_product_zero_while_siblings_rise(self):
        inp, D, truth = zero_in_rising_market()
        res = so.detect(inp)
        e = self._assert_caught(res, "F0", QUIET, D, D + 9, truth, tol=0.15)
        self.assertEqual(e["confidence"], "high")
        self.assertEqual(e["stock_days"], "out 10")
        self.assertEqual(e["actual_units"], 0)
        self.assertAlmostEqual(sum(x for _, x, _ in e["days_detail"]), e["expected_units"], delta=0.5)
        self.assertFalse(evs(res, "F0", causes=("unknown_drop",)))

    def test_03_mirror_pooling(self):
        """Canada rows copying the US rows: Canada sells from the US pool. Guards (a) the
        hand-over (CA mirror days take the US category) and (b) the curve break (the CA
        pool's own curve is never carried across mirror days)."""
        inp, end = mirror_case()
        res = so.detect(inp, end=end, debug=True)
        D = res["debug"]
        P, cat = D["P"], D["cat"]
        kus, kca = P["sidx"][("X", US)], P["sidx"][("X", CA)]
        inf = D["info"][kca]
        mir = inf["mirror"]
        self.assertEqual((int(np.flatnonzero(mir)[0]), int(np.flatnonzero(mir)[-1])), (100, 148))
        # (a) the US pool drains US + CA sales and runs out; Canada takes its category
        self.assertTrue((cat[kca][mir] == cat[kus][mir]).all())
        self.assertTrue((cat[kca][120:130] == "out").all())
        for mkt in (US, CA):
            e = self._assert_caught(res, "X", QUIET, 120, 129, 10.0 * (10 if mkt == US else 5), tol=0.1, mkt=mkt)
            self.assertEqual(e["confidence"], "high")
        self.assertIn("Canada served from US stock", evs(res, "X", CA)[0]["evidence"])
        # (b) the CA pool's own curve never says "out" on mirror days
        drain = np.where(mir, 0, D["U"][kca])
        need = so.cover_need_days(P["days"]) * inf["dem"]

        def ca_pool(breaks):
            LB, UB, REP, RC, ZN = so.curve(inf["reads"], drain, P["dix"], P["T"], breaks)
            return so.pool_category(LB, UB, REP, RC, ZN, inf["dem"], need)
        self.assertFalse((ca_pool(mir)[mir] == "out").any())
        # can fail (b): carried across the mirror stretch, the curve calls it out
        self.assertTrue((ca_pool(None)[mir] == "out").all())
        # can fail (a): without the hand-over Canada has no stock state on mirror days and
        # its stock-out is no longer backed by a report
        with mock.patch.object(so, "_mirror_hand_over", lambda *a, **k: None):
            off = so.detect(inp, end=end, debug=True)
        self.assertTrue((off["debug"]["cat"][kca][120:130] == "none").all())
        self.assertNotEqual(evs(off, "X", CA)[0]["confidence"], "high")
        # ... and without both, the carried CA curve calls "out" while the US pool is full
        orig = so.curve
        with mock.patch.object(so, "_mirror_hand_over", lambda *a, **k: None), \
                mock.patch.object(so, "curve", lambda r, d, x, T, breaks=None: orig(r, d, x, T, None)):
            both = so.detect(inp, end=end, debug=True)
        c_ca, c_us = both["debug"]["cat"][kca], both["debug"]["cat"][kus]
        self.assertTrue((c_ca[100:120] == "out").all())
        self.assertFalse((c_us[100:120] == "out").any())

    def test_03b_cover_of_a_shared_pool(self):
        """Cover days divide a pool by every market selling from it: on mirror days
        Canada sells from the US pool, so the US and the Canada rows both show the US
        stock over US + Canada sales (10 + 5 a day here), and the Canada row says it
        is US stock. Owner notes use the same cover."""
        inp, end = mirror_now_case()
        res = so.detect(inp, end=end, debug=True)
        D = res["debug"]
        P, E = D["P"], D["E"]
        t = P["T"] - 1
        kus, kca = P["sidx"][("X", US)], P["sidx"][("X", CA)]
        e = {k: float(np.nanmean(E[k, t - 6:t + 1])) for k in (kus, kca)}
        self.assertAlmostEqual(e[kus], 10.0, delta=1.0)
        self.assertAlmostEqual(e[kca], 5.0, delta=0.5)
        rows = {r["marketplace"]: r for r in res["now"] if r["asin"] == "X"}
        self.assertEqual(set(rows), {US, CA})
        for m in (US, CA):
            self.assertEqual(rows[m]["stock_now_low"], 40)
            self.assertAlmostEqual(rows[m]["cover_days"], 40 / (e[kus] + e[kca]), delta=0.06)
        self.assertEqual(rows[CA]["stock_from"], "FBA_US")
        self.assertIsNone(rows[US]["stock_from"])
        note = next(r for r in res["owner_actions"] if r["asin"] == "X")
        tn = P["dix"][note["day"]]
        lb = D["info"][kus]["LB"][tn]
        en = sum(float(np.nanmean(E[k, tn - 6:tn + 1])) for k in (kus, kca))
        self.assertAlmostEqual(note["cover_days"], max(lb, 0) / en, delta=0.06)
        # Canada's own stock (before the mirror stretch): its own sales only
        t = 80
        self.assertAlmostEqual(so._pool_rate(P, E, D["U"], D["info"], kca, t),
                               float(np.nanmean(E[kca, t - 6:t + 1])))

    def test_03d_cover_rate_is_the_last_7_days(self):
        E = np.array([[1.0, 2, 3, 4, 5, 6, 7, 8], [np.nan] * 8])
        self.assertAlmostEqual(so._recent_expected(E, 0, 7), 5.0)       # days 1..7
        self.assertAlmostEqual(so._recent_expected(E, 0, 2), 2.0)       # from day 0
        self.assertTrue(np.isnan(so._recent_expected(E, 1, 7)))

    def test_03c_uk_cover_counts_the_eu_it_serves(self):
        """The UK pool also serves the EU marketplaces: its cover divides by both."""
        T = 150
        ser = {(f"P{k}", UK): np.full(T, 8.0) for k in range(1, 5)}
        ser[("U", UK)], ser[("U", "amazon.de")] = np.full(T, 8.0), np.full(T, 8.0)
        reps = [(135, "FBA_UK", "U", int(40 + 16 * 14), 0, 0), (149, "FBA_UK", "U", 40, 0, 0)]
        inp = make_inputs(ser, QUIET, reports=reps, themes={a: "fam" for a in ("U", "P1", "P2", "P3", "P4")})
        res = so.detect(inp, end=_day(QUIET, T - 1), debug=True)
        E, P = res["debug"]["E"], res["debug"]["P"]
        k, t = P["sidx"][("U", UK)], P["T"] - 1
        row = next(r for r in res["now"] if r["asin"] == "U")
        self.assertEqual(row["stock_now_low"], 40)
        self.assertAlmostEqual(row["cover_days"], 40 / (float(np.nanmean(E[k, t - 6:t + 1])) + 8.0),
                               delta=0.06)
        self.assertLess(row["cover_days"], 3.0)                   # not 40 / 8

    def test_04_stock_on_hand_is_not_a_stockout(self):
        inp, (t0, t1) = drop_with_stock("plenty")
        res = so.detect(inp)
        self.assertFalse(evs(res, "F0", causes=so.STOCK_CAUSES))
        drops = evs(res, "F0", causes=("unknown_drop",))
        self.assertEqual(len(drops), 1)
        self.assertIn("stock on hand", drops[0]["evidence"])
        self.assertTrue(days_of(drops) <= span(QUIET, t0, t1))
        self.assertLessEqual(drops[0]["ratio"], 0.45)
        # can fail: the same sales with stock short (but not out) read as rationing
        short, _ = drop_with_stock("short")
        self.assertTrue(evs(so.detect(short), "F0", causes=("rationing",)))

    def test_05_note_parsing(self):
        cases = [
            ("other", "Product X: Campaigns OFF, low stock", "ads_off_low_stock"),
            ("other", "Product Y: low stock, campaigns OFF", "ads_off_low_stock"),
            ("other", "Product Z: 0 stock", "zero_stock"),
            ("other", "no campaigns", "ads_off"),
            ("other", "Restyled listing photos", "unrelated"),
            ("ads_off_stock", "new photos uploaded", "ads_off_low_stock"),   # the type wins
            ("stockout_seen", "", "zero_stock"),
            ("ads_on", "campaigns off", "ads_on"),
        ]
        for ct, text, want in cases:
            with self.subTest(text=text, change_type=ct):
                self.assertEqual(so.parse_note(ct, text), want)
        # empty notes and duplicates (same product, marketplace, day and text) are dropped
        inp, _, _ = zero_in_rising_market()
        inp["notes"] = make_inputs({}, QUIET, notes=[
            (105, "F0", US, "other", "no campaigns"),
            (105, "F0", US, "other", "No Campaigns "),
            (106, "F0", US, "other", ""),
            (106, "F0", US, "other", None),
            (107, "F0", US, "ads_off_stock", ""),
        ])["notes"]
        P = so.prepare(inp)
        _, rows = so.note_masks(inp, P)
        self.assertEqual([(r["day"], r["meaning"]) for r in rows],
                         [(_day(QUIET, 105), "ads_off"), (_day(QUIET, 107), "ads_off_low_stock")])

    def test_06_curve_receipt(self):
        T = 30
        dix = {_day(QUIET, t): t for t in range(T)}
        dem = np.full(T, 10.0)
        need = 14 * dem
        z = max(so.STOCK_ZERO_UNITS, so.ZERO_COVER_DAYS * 10)
        # receipt: 100 on hand, 120 sold, next report 50 -> something arrived in between
        drain = np.full(T, 10.0)
        reads = [(_day(QUIET, 0), 100, 0, 0), (_day(QUIET, 12), 50, 0, 0)]
        LB, UB, REP, RC, ZN = so.curve(reads, drain, dix, T)
        c = so.pool_category(LB, UB, REP, RC, ZN, dem, need)
        self.assertTrue(RC[0:12].all())
        crossing = [t for t in range(12) if LB[t] <= z]
        self.assertTrue(crossing)
        self.assertTrue(all(c[t] == "maybe_out" for t in crossing))
        self.assertFalse((c[:13] == "out").any())
        # can fail: blind to receipts, the same reports would call the crossing days out
        with mock.patch.object(so, "RECEIPT_TOL_UNITS", 10 ** 6):
            LB2, UB2, REP2, RC2, ZN2 = so.curve(reads, drain, dix, T)
            self.assertTrue((so.pool_category(LB2, UB2, REP2, RC2, ZN2, dem, need)[crossing] == "out").all())
        # no receipt: 100 available plus 20 reserved, 100 sold, next report 0 available
        # (the 20 are still reserved). The upper bound keeps the reserved units, so it is
        # the empty next report that says they were never sellable: out from the crossing.
        drain = np.where(np.arange(T) < 10, 10.0, 0.0)

        def no_receipt(next_avail):
            reads = [(_day(QUIET, 0), 100, 0, 20), (_day(QUIET, 15), next_avail, 0, 20)]
            LB, UB, REP, RC, ZN = so.curve(reads, drain, dix, T)
            return LB, UB, RC, so.pool_category(LB, UB, REP, RC, ZN, dem, need)
        LB, UB, RC, c = no_receipt(0)
        self.assertFalse(RC[0:15].any())
        self.assertTrue((UB[1:15] <= np.maximum(LB[1:15], 0) + 20 + 1e-9).all())
        self.assertTrue((UB[10:15] > z).all())
        first_out = int(np.argmax(LB <= z))
        self.assertEqual(first_out, 10)
        self.assertTrue((c[first_out:16] == "out").all())
        self.assertFalse((c[:first_out] == "out").any())
        # can fail: when the next report shows units available again, the reserved units
        # were real stock and the same days are short, not out
        _, _, _, c_sold = no_receipt(10)
        self.assertFalse((c_sold[:16] == "out").any())
        self.assertTrue((c_sold[first_out:15] == "low").all())

    def test_07_mothers_day_facet(self):
        inp, start, h = facet_case()
        after = span(start, h, h + 25)
        res = so.detect(inp)
        self.assertFalse([e for e in evs(res, "T") if days_of([e]) & after])
        self.assertFalse(evs(res, "T", key="suppressed"))
        # can fail: without occasion facets the mom product is judged against the whole
        # market (its only family peer is a dad product) and reads as a drop
        with mock.patch.object(so, "FACET_WORDS", {}):
            off = so.detect(inp)
        self.assertTrue([e for e in evs(off, "T") if days_of([e]) & after])

    def test_08_determinism(self):
        inp = random_market(n_asins=20, T=400)
        a, b = so.detect(inp), so.detect(inp)
        for r in (a, b):
            r["meta"].pop("runtime_sec")
        self.assertEqual(json.dumps(a, default=str, sort_keys=True), json.dumps(b, default=str, sort_keys=True))
        self.assertTrue(a["events"])

    def test_09_performance(self):
        inp = random_market()
        t0 = time.time()
        res = so.detect(inp)
        took = time.time() - t0
        self.assertEqual(res["meta"]["series"], 150)
        self.assertEqual(res["meta"]["data_to"], _day(date(YEAR, 1, 1), 729))
        self.assertLess(took, 5.0)

    def test_10_min_peers_can_fail(self):
        """The check in (2) on a real-shaped series with no report. With a lone family peer
        that falls to 30% the same days, a 1-peer cell drags the expectation down and the
        check fails; PEER_MIN_PEERS sends the cell to its parent and saves it.
        (A lone peer at exactly zero does not show it: its zero days leave the baselines
        through the zero-streak and clear-out exclusions, so it is never counted.)"""
        inp, D, truth = lone_peer_case(0.3)
        self._assert_caught(so.detect(inp), "T0", QUIET, D, D + 13, truth, tol=0.2)
        with mock.patch.object(so, "PEER_MIN_PEERS", 1):
            off = so.detect(inp)
        with self.assertRaises(AssertionError):
            self._assert_caught(off, "T0", QUIET, D, D + 13, truth, tol=0.2)
        zero_inp, _, _ = lone_peer_case(0.0)
        with mock.patch.object(so, "PEER_MIN_PEERS", 1):
            self._assert_caught(so.detect(zero_inp), "T0", QUIET, D, D + 13, truth, tol=0.2)

    def test_11_guard_with_hard_proof(self):
        """As (1), but M0's report shows nothing sellable after the holiday: a stock-out
        even though sales only partly fell (above GUARD_MAX_RATIO)."""
        inp, start, h = season_end("in", proof=True)
        res = so.detect(inp)
        out = evs(res, "M0", causes=("stockout",))
        self.assertTrue(out)
        e = out[0]
        self.assertEqual(e["confidence"], "high")
        self.assertLessEqual(e["start"], _day(start, h + so.GUARD_HOLIDAY_DAYS))
        self.assertGreater(e["ratio"], so.GUARD_MAX_RATIO)
        # can fail: the same sales with stock in are held back by the guard
        ctl, _, _ = season_end("in", proof=False)
        ctl_res = so.detect(ctl)
        self.assertFalse(evs(ctl_res, "M0", causes=so.STOCK_CAUSES))
        self.assertTrue(evs(ctl_res, "M0", key="suppressed"))

    def test_12_tail(self):
        inp, last = tail_case(with_reports=True)
        res = so.detect(inp)
        stock = evs(res, "Z", causes=("stockout",))
        self.assertTrue(span(QUIET, last + 1, 189) <= days_of(stock))
        self.assertGreater(sum(e["lost_units"] for e in stock), 0.75 * 10 * 90)
        self.assertTrue(stock[-1]["ongoing"])
        # can fail: with no report the loss stops TAIL_CAP_DAYS after the last sale
        bare, _ = tail_case(with_reports=False)
        b = evs(so.detect(bare), "Z")
        self.assertTrue(b)
        self.assertEqual(max(e["end"] for e in b), _day(QUIET, last + so.TAIL_CAP_DAYS))
        self.assertTrue(span(QUIET, last + 1, last + so.TAIL_CAP_DAYS) <= days_of(b))


# ── owner marks and helpers for other screens ─────────────────────────────────
def _mark(asin, mkt, d0, d1, verdict, mid=1, open_end=False, detected=None):
    return dict(id=mid, asin=asin, marketplace=mkt, date_from=d0, date_to=d1, verdict=verdict,
                note="", created_at=None, open_end=open_end, detected=detected)


def _ev(t0, t1, cause, end_t, conf="high", exp=10.0, sold=1.0, basis=None, asin="P"):
    """A hand-made event on days t0..t1 of QUIET (data to day end_t), every day expected
    exp and sold sold; its stock state 'out' on stock-caused days, 'in' on the others."""
    dd = [[_day(QUIET, t), exp, sold] for t in range(t0, t1 + 1)]
    n = t1 - t0 + 1
    return dict(asin=asin, name="", marketplace=US, start=_day(QUIET, t0), end=_day(QUIET, t1), days=n,
                expected_units=exp * n, actual_units=int(sold * n), lost_units=(exp - sold) * n,
                ratio=sold / exp, cause=cause, confidence=conf, phase=None, ads_off=None,
                drop_basis=(basis or "stock_on_hand") if cause == "unknown_drop" else None,
                recovery="ongoing" if t1 == end_t else "recovered", ongoing=t1 == end_t, llr=50.0,
                stock_days="", stock_reports=[f"FBA_US {_day(QUIET, t0 - 40)}: 9 avail / 0 inbound / 0 reserved",
                                              f"FBA_US {_day(QUIET, t1)}: 0 avail / 0 inbound / 0 reserved"],
                day_stock=["out" if cause in so.STOCK_CAUSES else "in"] * n,
                evidence="serving stock out; long outage: may be a deliberate phase-out", days_detail=dd)


def _res(events, end_t, now=()):
    return {"events": events, "suppressed": [], "now": list(now), "owner_actions": [],
            "monthly": so._monthly_from(events), "meta": {"data_to": _day(QUIET, end_t)}}


def _now_row(status, stock_state, since_t=None, lost7=9.0, conf="high", asin="P", lost=0.0):
    return dict(asin=asin, name="", marketplace=US, status=status,
                since=_day(QUIET, since_t) if since_t is not None else None, lost_so_far=lost,
                lost_per_day_7d=lost7, expected_per_day=10.0, stock_now_low=0, cover_days=0.0,
                last_report=None, stock_state=stock_state, confidence=conf if status in so.STOCK_CAUSES else None)


class MarkTests(unittest.TestCase):

    def test_not_stock_mark(self):
        inp, D, _ = zero_in_rising_market()
        res = so.detect(inp)
        before = json.dumps(res, default=str, sort_keys=True)
        e = evs(res, "F0")[0]
        out = so.apply_marks(res, [_mark("f0", "US", e["start"], e["end"], "not_stock", 7)])
        self.assertEqual(json.dumps(res, default=str, sort_keys=True), before, "apply_marks mutated its input")
        m = evs(out, "F0")[0]
        self.assertEqual((m["cause"], m["confidence"], m["owner_mark"], m["mark_id"]),
                         ("unknown_drop", e["confidence"], "not_stock", 7))
        self.assertTrue(m["evidence"].startswith("Owner: not stock."))
        self.assertEqual(m["drop_basis"], "owner")
        self.assertTrue(all(x["owner_mark"] is None and x["mark_id"] is None
                            for x in out["events"] if x is not m))
        mon = {(r["month"], r["marketplace"], r["cause"]): r["lost_units"] for r in out["monthly"]}
        self.assertNotIn((e["start"][:7], US, "stockout"), mon)
        self.assertAlmostEqual(mon[(e["start"][:7], US, "unknown_drop")], e["lost_units"], delta=0.5)
        # a mark of another marketplace or period does nothing
        for mk in (_mark("F0", CA, e["start"], e["end"], "not_stock"),
                   _mark("F0", US, _day(QUIET, 10), _day(QUIET, 20), "not_stock")):
            x = evs(so.apply_marks(res, [mk]), "F0")[0]
            self.assertEqual((x["cause"], x["owner_mark"]), ("stockout", None))
            self.assertEqual(so.apply_marks(res, [mk])["monthly"], res["monthly"])

    def test_stock_mark_and_suppressed(self):
        inp, _ = drop_with_stock("plenty")
        res = so.detect(inp)
        e = evs(res, "F0", causes=("unknown_drop",))[0]
        out = so.apply_marks(res, [_mark("F0", US, e["start"], e["end"], "stock", 3)])
        m = [x for x in evs(out, "F0") if x["start"] == e["start"]][0]
        self.assertEqual((m["cause"], m["confidence"], m["owner_mark"], m["mark_id"]), ("stockout", "high", "stock", 3))
        self.assertTrue(m["evidence"].startswith("Owner: stock."))
        self.assertAlmostEqual(so.lost_between(out, "F0", US, e["start"], e["end"]), e["lost_units"], delta=0.5)
        # a 'stock' mark moves a suppressed row into events; 'not_stock' leaves it there
        inp, start, h = season_end("short")
        res = so.detect(inp)
        sup = evs(res, "M0", key="suppressed")[0]
        self.assertEqual(sup["cause"], "rationing")
        out = so.apply_marks(res, [_mark("M0", US, sup["start"], sup["end"], "stock", 4)])
        self.assertFalse(evs(out, "M0", key="suppressed"))
        moved = evs(out, "M0")[0]
        self.assertEqual((moved["cause"], moved["confidence"], moved["owner_mark"]), ("rationing", "high", "stock"))
        self.assertNotIn("suppressed_reason", moved)
        self.assertEqual(len(out["events"]), len(res["events"]) + 1)
        self.assertEqual(out["events"], sorted(out["events"], key=lambda x: (x["start"], x["asin"], x["marketplace"])))
        kept = so.apply_marks(res, [_mark("M0", US, sup["start"], sup["end"], "not_stock", 5)])
        row = evs(kept, "M0", key="suppressed")[0]
        self.assertEqual((row["cause"], row["owner_mark"], row["mark_id"]), ("unknown_drop", "not_stock", 5))
        self.assertTrue(all(r["owner_mark"] is None for r in kept["suppressed"] if r is not row))

    def test_marks_follow_into_now(self):
        inp, _ = tail_case(with_reports=True)
        res = so.detect(inp)
        row = [r for r in res["now"] if r["asin"] == "Z"][0]
        self.assertEqual(row["status"], "stockout")
        end = res["meta"]["data_to"]
        self.assertIn(row["confidence"], ("high", "medium", "low"))
        out = so.apply_marks(res, [_mark("Z", US, row["since"], end, "not_stock", 9)])
        rows2 = [r for r in out["now"] if r["asin"] == "Z"]
        if row["stock_state"] in so._NOW_STATUS:  # the reports still say out / short: kept, no loss
            self.assertEqual([(r["status"], r["since"], r["lost_so_far"], r["lost_per_day_7d"], r["owner_mark"])
                              for r in rows2],
                             [(so._NOW_STATUS[row["stock_state"]], None, 0.0, 0.0, "not_stock")])
        else:                                     # owner: not stock, stock not short -> gone
            self.assertEqual(rows2, [])
        # an ongoing drop with stock on hand is not "now"; marked stock, it is
        inp, _ = drop_with_stock("plenty", to_end=True)
        res = so.detect(inp)
        e = evs(res, "F0")[-1]
        self.assertTrue(e["ongoing"] and e["cause"] == "unknown_drop")
        self.assertFalse([r for r in res["now"] if r["asin"] == "F0"])
        out = so.apply_marks(res, [_mark("F0", US, e["start"], e["end"], "stock", 2)])
        rows = [r for r in out["now"] if r["asin"] == "F0"]
        self.assertEqual(len(rows), 1)
        self.assertEqual((rows[0]["status"], rows[0]["since"], rows[0]["owner_mark"]), ("stockout", e["start"], "stock"))
        self.assertEqual(rows[0]["confidence"], "high")
        self.assertGreater(rows[0]["lost_per_day_7d"], 0)

    def test_marks_cover_their_own_days(self):
        inp, D, _ = zero_in_rising_market()
        res = so.detect(inp)
        e = evs(res, "F0", causes=so.STOCK_CAUSES)[0]
        n = e["days"]
        self.assertGreaterEqual(n, 8)
        mid = _day(date.fromisoformat(e["start"]), n // 2 - 1)
        # half the drop marked: two pieces, each with its own label, same total loss
        out = so.apply_marks(res, [_mark("F0", US, e["start"], mid, "not_stock", 4)])
        got = sorted([x for x in out["events"] if x["asin"] == "F0" and x["marketplace"] == US
                      and e["start"] <= x["start"] <= e["end"]], key=lambda x: x["start"])
        self.assertEqual([(x["start"], x["cause"], x["owner_mark"]) for x in got],
                         [(e["start"], "unknown_drop", "not_stock"),
                          (_day(date.fromisoformat(mid), 1), e["cause"], None)])
        self.assertEqual(got[0]["end"], mid)
        self.assertEqual(got[-1]["end"], e["end"])
        self.assertAlmostEqual(sum(x["lost_units"] for x in got), e["lost_units"], delta=0.5)
        self.assertEqual(sum(x["days"] for x in got), n)
        # a mark touching only 2 days of the drop changes nothing ...
        edge = so.apply_marks(res, [_mark("F0", US, _day(date.fromisoformat(e["end"]), -1), e["end"], "not_stock", 5)])
        x = [y for y in evs(edge, "F0") if y["start"] == e["start"]][0]
        self.assertEqual((x["end"], x["cause"], x["owner_mark"]), (e["end"], e["cause"], None))
        # ... and a mark leaving 1-2 days of it uncovered relabels the whole drop
        most = so.apply_marks(res, [_mark("F0", US, e["start"], _day(date.fromisoformat(e["end"]), -2), "not_stock", 6)])
        x = [y for y in evs(most, "F0") if y["start"] == e["start"]][0]
        self.assertEqual((x["end"], x["cause"], x["owner_mark"]), (e["end"], "unknown_drop", "not_stock"))

    def test_open_end_mark_follows_a_drop_still_going_on(self):
        inp, _ = drop_with_stock("plenty", to_end=True)
        res = so.detect(inp)
        e = evs(res, "F0")[-1]
        self.assertTrue(e["ongoing"])
        early = _day(date.fromisoformat(e["end"]), -4)        # marked when the drop ended 4 days earlier
        plain = so.apply_marks(res, [_mark("F0", US, e["start"], early, "stock", 2)])
        x = [y for y in evs(plain, "F0") if y["start"] == e["start"]][0]
        self.assertEqual(x["end"], early)                     # the new days stay unjudged
        opened = so.apply_marks(res, [_mark("F0", US, e["start"], early, "stock", 2, open_end=True)])
        x = [y for y in evs(opened, "F0") if y["start"] == e["start"]][0]
        self.assertEqual((x["end"], x["cause"], x["owner_mark"], x["ongoing"]), (e["end"], "stockout", "stock", True))

    def test_open_end_keeps_to_the_drop_it_was_made_on(self):
        # marked ✘ on days 0..17 while the detector read them as stock on hand (open end);
        # new data cuts them: stock on hand 0..15, then a stock-out from 16 still going on
        evs_ = [_ev(0, 15, "unknown_drop", 40), _ev(16, 40, "stockout", 40)]
        res = _res(evs_, 40)
        mk = _mark("P", US, _day(QUIET, 0), _day(QUIET, 17), "not_stock", 3, open_end=True, detected="unknown")
        out = so.apply_marks(res, [mk])
        got = [(e["start"], e["end"], e["cause"], e["owner_mark"]) for e in out["events"]]
        self.assertEqual(got, [(_day(QUIET, 0), _day(QUIET, 15), "unknown_drop", "not_stock"),
                               (_day(QUIET, 16), _day(QUIET, 40), "stockout", None)])
        # the guard can fail: without what the mark saw, the open end swallows the stock-out
        old = so.apply_marks(res, [dict(mk, detected=None)])
        self.assertEqual([e["cause"] for e in old["events"]], ["unknown_drop", "unknown_drop"])
        # a mark made on a stock-out that goes on as one follows it
        res2 = _res([_ev(5, 40, "stockout", 40)], 40)
        on = so.apply_marks(res2, [_mark("P", US, _day(QUIET, 5), _day(QUIET, 20), "not_stock", 4,
                                         open_end=True, detected="stock")])
        self.assertEqual([(e["start"], e["end"], e["cause"], e["owner_mark"], e["detected_cause"])
                          for e in on["events"]],
                         [(_day(QUIET, 5), _day(QUIET, 40), "unknown_drop", "not_stock", "stockout")])

    def test_now_takes_its_mark_from_the_drop_going_on(self):
        # (a) a closed ✘ that reaches only 2 days of the live stock-out leaves it held back
        evs_ = [_ev(0, 7, "unknown_drop", 20), _ev(8, 20, "stockout", 20)]
        res = _res(evs_, 20, [_now_row("stockout", "out", 8)])
        out = so.apply_marks(res, [_mark("P", US, _day(QUIET, 0), _day(QUIET, 9), "not_stock", 1)])
        self.assertEqual([e["owner_mark"] for e in out["events"]], ["not_stock", None])
        self.assertEqual([(r["status"], r["owner_mark"]) for r in out["now"]], [("stockout", None)])
        # (b) an open ✘ made a week ago still holds after new data: the drop goes on unmarked
        res = _res([_ev(10, 24, "stockout", 24)], 24, [_now_row("stockout", "out", 10)])
        mk = _mark("P", US, _day(QUIET, 10), _day(QUIET, 17), "not_stock", 2, open_end=True, detected="stock")
        out = so.apply_marks(res, [mk])
        self.assertEqual([(e["cause"], e["end"], e["owner_mark"]) for e in out["events"]],
                         [("unknown_drop", _day(QUIET, 24), "not_stock")])
        self.assertEqual([(r["status"], r["since"], r["lost_per_day_7d"], r["owner_mark"]) for r in out["now"]],
                         [("out_no_drop_yet", None, 0.0, "not_stock")])
        # stock short, not out: still listed as running short, no loss
        res = _res([_ev(10, 24, "rationing", 24)], 24, [_now_row("rationing", "low", 10)])
        out = so.apply_marks(res, [mk])
        self.assertEqual([(r["status"], r["lost_per_day_7d"], r["owner_mark"]) for r in out["now"]],
                         [("running_short", 0.0, "not_stock")])
        # stock not short: the row goes
        res = _res([_ev(10, 24, "rationing", 24)], 24, [_now_row("rationing", "in", 10)])
        self.assertEqual(so.apply_marks(res, [mk])["now"], [])

    def test_now_after_a_cut_counts_only_its_own_days(self):
        # a live stock-out 0..20; ✘ on 0..16 leaves 17..20 live: lost per day from those 4 days
        res = _res([_ev(0, 20, "stockout", 20, exp=10.0, sold=1.0)], 20,
                   [_now_row("stockout", "out", 0, lost7=9.0, lost=189.0)])
        out = so.apply_marks(res, [_mark("P", US, _day(QUIET, 0), _day(QUIET, 16), "not_stock", 1)])
        live = [e for e in out["events"] if e["ongoing"]][0]
        self.assertEqual((live["start"], live["cause"], live["owner_mark"]), (_day(QUIET, 17), "stockout", None))
        r = out["now"][0]
        self.assertEqual((r["status"], r["since"], r["lost_so_far"], r["owner_mark"]),
                         ("stockout", _day(QUIET, 17), 36.0, None))
        self.assertAlmostEqual(r["lost_per_day_7d"], round(4 * 9.0 / 7, 1))
        # with no drop going on, ✘ days in the last week leave its lost per day
        res = _res([_ev(12, 18, "rationing", 20)], 20, [_now_row("projected_out", "maybe_out", lost7=9.0)])
        out = so.apply_marks(res, [_mark("P", US, _day(QUIET, 12), _day(QUIET, 18), "not_stock", 5)])
        r = out["now"][0]
        self.assertEqual((r["status"], r["owner_mark"], r["mark_id"]), ("projected_out", "not_stock", 5))
        self.assertAlmostEqual(r["lost_per_day_7d"], round((9.0 * 7 - 5 * 9.0) / 7, 1))
        self.assertEqual(so.apply_marks(res, [])["now"][0]["lost_per_day_7d"], 9.0)

    def test_pieces_recount_what_they_show(self):
        res = _res([_ev(0, 120, "stockout", 120)], 120)
        out = so.apply_marks(res, [_mark("P", US, _day(QUIET, 50), _day(QUIET, 80), "not_stock", 1)])
        a, b, c = out["events"]
        self.assertEqual((a["end"], b["start"], b["end"], c["start"]),
                         (_day(QUIET, 49), _day(QUIET, 50), _day(QUIET, 80), _day(QUIET, 81)))
        self.assertEqual((a["recovery"], a["ongoing"], b["recovery"], c["recovery"], c["ongoing"]),
                         ("drop goes on", False, "drop goes on", "ongoing", True))
        self.assertEqual((a["stock_days"], b["stock_days"]), ("out 50", "out 31"))
        self.assertNotIn("long outage", a["evidence"])
        self.assertEqual(len(a["stock_reports"]), 0)       # the reports are 40 days before / at day 120
        self.assertEqual(len(c["stock_reports"]), 1)
        self.assertEqual(so.apply_marks(res, [])["events"][0]["stock_days"], "")   # uncut: as detected

    def test_zero_report_is_out_without_demand(self):
        nan = np.full(1, np.nan)
        args = dict(LB=nan, UB=nan, RC=np.zeros(1, bool), ZN=np.zeros(1, bool))
        for dem, rep, want in ((0.0, 0.0, "out"), (0.0, 2.0, "out"), (0.0, 50.0, "in"),
                               (5.0, 0.0, "out"), (5.0, 30.0, "low"), (5.0, 500.0, "in")):
            got = so.pool_category(REP=np.array([rep]), dem=np.array([dem]),
                                   need=np.array([so.LOW_COVER_DAYS * dem]), **args)[0]
            self.assertEqual(got, want, (dem, rep))

    def test_marks_table_roundtrip(self):
        conn = sqlite3.connect(":memory:")
        self.addCleanup(conn.close)
        self.assertEqual(so.get_marks(conn), [])            # no table yet: no marks
        _migrate_stockout_marks(conn)
        mid = so.add_mark("a1", "US", "2031-07-10", date(YEAR, 7, 1), "not_stock", "seen", conn=conn)
        got = so.get_marks(conn)
        self.assertEqual(len(got), 1)
        self.assertEqual({k: got[0][k] for k in ("id", "asin", "marketplace", "date_from", "date_to", "verdict", "note")},
                         dict(id=mid, asin="A1", marketplace=US, date_from="2031-07-01", date_to="2031-07-10",
                              verdict="not_stock", note="seen"))
        with self.assertRaises(ValueError):
            so.add_mark("A1", US, "2031-07-01", "2031-07-02", "maybe", conn=conn)
        with self.assertRaises(ValueError):
            so.add_mark("A1", "amazon.de", "2031-07-01", "2031-07-02", "stock", conn=conn)
        with self.assertRaises(sqlite3.IntegrityError):     # the table enforces it too
            conn.execute("INSERT INTO stockout_marks (asin, marketplace, date_from, date_to, verdict) "
                         "VALUES ('A1', 'amazon.com', '2031-07-01', '2031-07-02', 'maybe')")
        so.delete_mark(mid, conn=conn)
        self.assertEqual(so.get_marks(conn), [])

    def test_stock_day_map(self):
        inp, D, _ = zero_in_rising_market()
        res = so.detect(inp)
        dm = so.stock_day_map(res)
        self.assertEqual(set(dm), {("F0", US)})
        self.assertEqual(set(dm[("F0", US)]), span(QUIET, D, D + 9))
        self.assertTrue(all(e["cause"] == "stockout" for e in dm[("F0", US)].values()))
        # confidence order: the medium piece of a one-report outage drops out at "high"
        one, _, _ = zero_in_rising_market(reports=False)
        one["inv"] = make_inputs({}, QUIET, reports=[(D + 4, "FBA_US", "F0", 0, 0, 0)])["inv"]
        r1 = so.detect(one)
        confs = sorted(e["confidence"] for e in evs(r1, "F0"))
        self.assertEqual(confs, ["high", "medium"])
        self.assertEqual(len(so.stock_day_map(r1)[("F0", US)]), 10)
        self.assertEqual(len(so.stock_day_map(r1, min_conf="high")[("F0", US)]), 5)
        self.assertEqual(len(so.stock_day_map(r1, min_conf=None)[("F0", US)]), 10)
        self.assertEqual(so.stock_day_map(r1, causes=("rationing",)), {})

    def test_lost_between(self):
        inp, D, _ = zero_in_rising_market()
        res = so.detect(inp)
        e = evs(res, "F0")[0]
        self.assertAlmostEqual(so.lost_between(res, "F0", [US], e["start"], e["end"]), e["lost_units"], delta=0.5)
        self.assertAlmostEqual(so.lost_between(res, "f0", "US", _day(QUIET, 0), _day(QUIET, 200)), e["lost_units"], delta=0.5)
        part = so.lost_between(res, "F0", US, _day(QUIET, D + 2), _day(QUIET, D + 4))
        self.assertAlmostEqual(part, sum(x - u for d, x, u in e["days_detail"]
                                         if _day(QUIET, D + 2) <= d <= _day(QUIET, D + 4)), places=6)
        self.assertGreater(part, 0)
        self.assertEqual(so.lost_between(res, "F0", [CA], e["start"], e["end"]), 0.0)
        self.assertEqual(so.lost_between(res, "F1", [US], e["start"], e["end"]), 0.0)
        self.assertEqual(so.lost_between(res, "F0", [US], e["start"], e["end"], min_conf="high"),
                         so.lost_between(res, "F0", [US], e["start"], e["end"]))
        self.assertEqual(so.lost_between(res, "F0", [US], e["start"], e["end"], causes=("rationing",)), 0.0)
        # the same sum as the event's own lost_units: a day above expectation offsets one below
        fake = {"events": [dict(e, days_detail=[[e["start"], 5.0, 9.0], [e["end"], 5.0, 1.0]])]}
        self.assertEqual(so.lost_between(fake, "F0", US, e["start"], e["end"]), 0.0)
        fake = {"events": [dict(e, days_detail=[[e["start"], 5.0, 6.0], [e["end"], 5.0, 1.0], [e["end"], None, 0.0]])]}
        self.assertEqual(so.lost_between(fake, "F0", US, e["start"], e["end"]), 3.0)


class PlumbingTests(unittest.TestCase):

    def test_gifting_days_come_from_occasions(self):
        from db import occasions
        for y in (YEAR, YEAR + 1):
            self.assertEqual(so.gifting_days(US, y)["mothers"], occasions._mothers_day(y, "US"))
            self.assertEqual(so.gifting_days(UK, y)["mothers"], occasions._mothers_day(y, "UK"))
            self.assertEqual(so.gifting_days(US, y)["grandparents"], occasions._grandparents_day(y, "US"))
            gp = so.gifting_days(CA, y)["grandparents"]          # occasions has none for Canada
            self.assertEqual((gp.month, gp.weekday()), (9, 6))
            self.assertTrue(8 <= gp.day <= 14)

    def test_load_inputs_and_fingerprint_on_a_small_db(self):
        conn = sqlite3.connect(":memory:")
        self.addCleanup(conn.close)
        conn.executescript("""
            CREATE TABLE orders (id INTEGER PRIMARY KEY, order_id TEXT, order_date TEXT, asin TEXT, title TEXT,
                                 marketplace TEXT, quantity INTEGER, item_price REAL, order_status TEXT);
            CREATE TABLE inventory_snapshots (id INTEGER PRIMARY KEY, snapshot_date TEXT, asin TEXT, location TEXT,
                                 units_available INTEGER, units_inbound INTEGER, units_reserved INTEGER);
            CREATE TABLE change_log (id INTEGER PRIMARY KEY, log_date TEXT, asin TEXT, marketplace TEXT,
                                 change_type TEXT, notes TEXT);
        """)
        inp, D, truth = zero_in_rising_market()
        rows = [(f"o{k}", d, a.lower(), m if m != US else "US", int(u), 20.0 * u, "Shipped")
                for k, (a, m, d, u) in enumerate(inp["orders"][["asin", "marketplace", "day", "units"]]
                                                 .itertuples(index=False))]
        conn.executemany("INSERT INTO orders (order_id, order_date, asin, marketplace, quantity, item_price, "
                         "order_status) VALUES (?,?,?,?,?,?,?)", rows)
        conn.execute("INSERT INTO orders (order_id, order_date, asin, marketplace, quantity, item_price, "
                     "order_status) VALUES ('c1', ?, 'F0', 'amazon.com', 50, 1000, 'Cancelled')", (_day(QUIET, D + 3),))
        conn.executemany("INSERT INTO inventory_snapshots (snapshot_date, asin, location, units_available, "
                         "units_inbound, units_reserved) VALUES (?,?,?,?,?,?)",
                         [(d, a, loc, av, ib, rs) for d, loc, a, av, ib, rs in inp["inv"].itertuples(index=False)])
        conn.execute("INSERT INTO change_log (log_date, asin, marketplace, change_type, notes) VALUES (?,?,?,?,?)",
                     (_day(QUIET, D), "F0", "amazon.com", "other", "no campaigns"))
        conn.commit()
        got = so.load_inputs(conn)                           # themes / catalog tables missing: read as empty
        self.assertTrue(got["themes"].empty)
        self.assertEqual(set(got["orders"]["marketplace"]), {US})
        self.assertEqual(int(got["orders"]["units"].sum()), int(inp["orders"]["units"].sum()))
        res = so.detect(got)
        stock = evs(res, "F0", causes=so.STOCK_CAUSES)
        self.assertEqual([(e["start"], e["end"], e["confidence"]) for e in stock],
                         [(_day(QUIET, D), _day(QUIET, D + 9), "high")])
        self.assertEqual(res["owner_actions"][0]["meaning"], "ads_off")
        # the fingerprint moves on in-place edits, not only on new rows
        fp = so._stockouts_data_fp(conn)
        self.assertEqual(fp, so._stockouts_data_fp(conn))
        for sql in ("UPDATE change_log SET change_type = 'ads_off_stock'",
                    "UPDATE change_log SET notes = 'no campaignz'",
                    "UPDATE orders SET order_status = 'Cancelled' WHERE order_id = 'o1'",
                    "UPDATE inventory_snapshots SET units_reserved = 3 WHERE id = 1",
                    "UPDATE orders SET order_date = date(order_date, '-1 day') WHERE order_id = 'o2'",
                    "UPDATE orders SET marketplace = 'amazon.ca' WHERE order_id = 'o3'"):
            conn.execute(sql)
            new = so._stockouts_data_fp(conn)
            self.assertNotEqual(new, fp, sql)
            fp = new
        # rows the detector never reads leave it alone
        conn.execute("INSERT INTO orders (order_id, order_date, asin, marketplace, quantity, item_price, "
                     "order_status) VALUES ('x1', ?, 'F0', 'Non-Amazon', 5, 50, 'Shipped')", (_day(QUIET, D),))
        conn.execute("INSERT INTO inventory_snapshots (snapshot_date, asin, location, units_available, "
                     "units_inbound, units_reserved) VALUES (?, 'F0', 'WH_CN', 100, 0, 0)", (_day(QUIET, D),))
        self.assertEqual(so._stockouts_data_fp(conn), fp)
        _migrate_stockout_marks(conn)
        _migrate_stockout_marks(conn)                        # idempotent
        self.assertEqual(so.get_marks(conn), [])
        mid = so.add_mark("F0", US, _day(QUIET, D), _day(QUIET, D), "stock", conn=conn, open_end=True)
        self.assertEqual([(m["id"], m["open_end"]) for m in so.get_marks(conn)], [(mid, 1)])
        so.delete_mark(mid, conn=conn)
        self.assertGreater(so.add_mark("F0", US, _day(QUIET, D), _day(QUIET, D), "stock", conn=conn), mid)
        with self.assertRaises(ValueError):
            so.add_mark("F0", US, "NaT", _day(QUIET, D), "stock", conn=conn)
        conn.execute("INSERT INTO stockout_marks (asin, marketplace, date_from, date_to, verdict) "
                     "VALUES ('F0', 'amazon.com', 'NaT', 'x', 'stock')")
        so.apply_marks(res, so.get_marks(conn))              # a bad row is skipped, not fatal
        with self.assertRaises(ValueError):
            so.add_mark("F0", US, _day(QUIET, D), _day(QUIET, D), "stock", conn=conn, detected="maybe")
        x = so.add_mark("F0", US, _day(QUIET, D), _day(QUIET, D), "stock", conn=conn, detected="unknown")
        self.assertEqual([m["detected"] for m in so.get_marks(conn) if m["id"] == x], ["unknown"])

    def test_marks_table_from_an_early_version(self):
        conn = sqlite3.connect(":memory:")
        self.addCleanup(conn.close)
        conn.execute("CREATE TABLE stockout_marks (id INTEGER PRIMARY KEY, asin TEXT NOT NULL, "
                     "marketplace TEXT NOT NULL, date_from TEXT NOT NULL, date_to TEXT NOT NULL, "
                     "verdict TEXT NOT NULL, note TEXT, created_at TEXT)")
        conn.execute("INSERT INTO stockout_marks VALUES (5, 'A1', 'amazon.com', '2031-07-01', '2031-07-09', "
                     "'stock', 'kept', '2031-07-10')")
        conn.commit()
        got = so.get_marks(conn)                             # read before the migration: defaults
        self.assertEqual([(m["id"], m["open_end"], m["detected"], m["note"]) for m in got], [(5, 0, None, "kept")])
        _migrate_stockout_marks(conn)
        _migrate_stockout_marks(conn)
        self.assertIn("AUTOINCREMENT", conn.execute("SELECT sql FROM sqlite_master WHERE name = "
                                                    "'stockout_marks'").fetchone()[0].upper())
        self.assertEqual([(m["id"], m["asin"], m["note"], m["open_end"], m["detected"]) for m in so.get_marks(conn)],
                         [(5, "A1", "kept", 0, None)])
        so.delete_mark(5, conn=conn)
        self.assertGreater(so.add_mark("A1", US, "2031-07-01", "2031-07-02", "stock", conn=conn), 5)

    def test_orders_fingerprint_is_reused_for_a_while(self):
        import os
        import tempfile
        path = os.path.join(tempfile.mkdtemp(), "t.db")
        c = sqlite3.connect(path)
        self.addCleanup(c.close)
        c.executescript("""
            CREATE TABLE orders (id INTEGER PRIMARY KEY, order_date TEXT, asin TEXT, marketplace TEXT,
                                 quantity INTEGER, item_price REAL, order_status TEXT);
            CREATE TABLE inventory_snapshots (id INTEGER PRIMARY KEY, snapshot_date TEXT, asin TEXT,
                                 location TEXT, units_available INTEGER, units_inbound INTEGER, units_reserved INTEGER);
            CREATE TABLE change_log (id INTEGER PRIMARY KEY, log_date TEXT, asin TEXT, marketplace TEXT,
                                 change_type TEXT, notes TEXT);
            INSERT INTO orders (order_date, asin, marketplace, quantity, item_price, order_status)
                VALUES ('2031-07-01', 'A1', 'amazon.com', 2, 40, 'Shipped');
        """)
        c.commit()
        seen = []
        empty = {"events": [], "suppressed": [], "now": [], "monthly": [], "meta": {}}
        with mock.patch.object(so, "get_conn", lambda: sqlite3.connect(path)), \
                mock.patch.object(so, "stockouts_cached", lambda fp: (seen.append(fp), empty)[1]), \
                mock.patch.object(so.time, "monotonic") as clock:
            so._FP_MEMO.clear()
            self.addCleanup(so._FP_MEMO.clear)
            clock.return_value = 1000.0
            so.get_stockouts()
            c.execute("INSERT INTO orders (order_date, asin, marketplace, quantity, item_price, order_status) "
                      "VALUES ('2031-07-02', 'A1', 'amazon.com', 1, 20, 'Shipped')")
            c.commit()
            clock.return_value = 1000.0 + so.ORDERS_FP_TTL_SEC - 1
            so.get_stockouts()                           # within the window: orders part reused
            clock.return_value = 1000.0 + so.ORDERS_FP_TTL_SEC + 1
            so.get_stockouts()                           # past it: the new order is seen
            c.execute("INSERT INTO change_log (log_date, asin, marketplace, change_type, notes) "
                      "VALUES ('2031-07-02', 'A1', 'amazon.com', 'other', 'x')")
            c.commit()
            so.get_stockouts()                           # notes are checked on every call
        self.assertEqual(seen[0], seen[1])
        self.assertNotEqual(seen[1][0], seen[2][0])
        self.assertEqual(seen[2][0], seen[3][0])
        self.assertNotEqual(seen[2], seen[3])

    def test_empty_inputs(self):
        res = so.detect(make_inputs({}, QUIET))
        self.assertEqual((res["events"], res["now"], res["monthly"]), ([], [], []))
        self.assertEqual(so.apply_marks(res, [])["events"], [])


if __name__ == "__main__":
    unittest.main()
