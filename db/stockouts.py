"""
db/stockouts.py — Stock-caused sales drops (Inventory › Stock-outs).

A sales drop is "stock-caused" when a product sells clearly less than it would
have, and the stock that serves that marketplace was out or short at the time
(or the owner rationed it: price up / ads off while stock was short).

  load_inputs(conn)      -> raw tables (orders per day, FBA reports, change_log, themes, names)
  detect(inputs)         -> {"events", "suppressed", "now", "owner_actions", "monthly", "meta"}
  get_stockouts()        -> detect() on the live DB (cached), with the owner's marks applied

Method in one paragraph. Expected units E = the product's usual share of its
marketplace (median of 7-day blocks over its last healthy days) x what its peers
actually sold that same day (same family and occasion facet, shrunk toward the
facet pool and the whole marketplace). Seasons therefore arrive through the
peers: December rises up to the last order day and falls after it for everybody,
so a general fall is not a drop. A run of days far below E is found with a
max-deficit scan and kept when it is statistically clear (stricter without stock
evidence). Each run is then split day by day by the state of the serving stock,
reconstructed between the sparse FBA reports (a lower bound runs forward from a
report, an upper bound backward from the next one; Canada rows that mirror the US
row are served from the US pool). Causes: stockout, rationing, unknown_drop.

Every event carries days_detail = [[day, expected, actual], ...] so other screens
can sum the units lost over any window (lost_between, stock_day_map).

Owner marks (table stockout_marks): a period of one ASIN x marketplace the owner
judged 'stock' or 'not_stock'. They override the detector's cause after the
cached compute (apply_marks), so marking never re-runs detection.

Pure functions only, apart from the DB helpers for marks and the cached wrapper
at the bottom. No business data, product ids or volumes appear in this file. All
tunables are named constants below.
"""
from __future__ import annotations

import hashlib
import math
import re
import sqlite3
import time
from datetime import date, timedelta

import numpy as np
import pandas as pd

from db.database import get_conn
from db.occasions import (_fathers_day, _grandparents_day, _mothers_day, _nth_weekday,
                          _valentines)
from db.cashflow_module import _mirror_finder, canada_shipments, us_ca_daily_sales

# ══════════════════════════════ parameters ══════════════════════════════
SERVING = {"amazon.com": "FBA_US", "amazon.ca": "FBA_CA", "amazon.co.uk": "FBA_UK"}
MARKET_ALIASES = {"US": "amazon.com", "CA": "amazon.ca", "UK": "amazon.co.uk"}
UK_POOL_ALSO_SERVES = ("amazon.de", "amazon.fr", "amazon.it", "amazon.es", "amazon.ie",
                       "amazon.nl", "amazon.se", "amazon.pl", "amazon.com.be")
PARTIAL_DAY_SHARE = 0.5         # last order day is kept only if its units >= this x the
                                # median of the 7 days before (an import mid-day is partial)

# Expected sales: level (share of marketplace) x same-day peer factor
LEVEL_HEALTHY_DAYS = 42         # healthy days that form the level ...
LEVEL_BLOCK_DAYS = 7            # ... cut into blocks of this many; level = median block share
LEVEL_MIN_DAYS = 14             # fewer healthy days than this -> no expectation yet (launch)
LEVEL_MIN_UNITS = 8             # ... or fewer units in them
LEVEL_MAX_LOOKBACK = 180        # healthy days older than this are not used (long outage:
                                # the loss stops being counted once the level is this stale)
BOOTSTRAP_DAYS = 7              # a product selling within this many days of the data start
                                # bootstraps its first level from its first healthy days
PEER_SHRINK_UNITS = 12.0        # prior strength (units) pulling a peer cell to its parent
PEER_MIN_PEERS = 3              # a peer cell needs this many healthy peers that day
RECENT_DAYS = 14                # recent step-up: last N healthy days ...
RECENT_MIN_UNITS = 30           # ... with at least this many units ...
RECENT_STEP = 1.25              # ... selling >= this x the expectation raise the level
RECENT_STEP_MAX = 4.0
N_PASSES = 4                    # detect -> keep flagged days out of the baselines -> again
EXCLUDE_RATIO = 0.25            # runs at most this deep never feed a baseline
ZERO_STREAK_DAYS = 3            # a zero-sale streak this long ...
ZERO_STREAK_MIN_EXP = 6.0       # ... with this many units expected is kept out of baselines
CLEAR_OUT_RATIO = 0.15          # 7-day sales <= this x the market-level expectation ...
CLEAR_OUT_MIN_EXP = 5.0         # ... (with >= this expected) = clearly out, even if the whole
                                # family is out at once
TAIL_CAP_DAYS = 60              # past this many days after the last sale ever, losses count only
                                # while the reports show the stock out or short (otherwise the
                                # product may simply be discontinued)
FACET_WORDS = {                 # occasion facet from the product name (word match)
    "mother": ("mom", "mommy", "mother", "mum", "grandma", "grandmother", "nana", "abuela",
               "abuelita", "mama", "madrina"),
    "father": ("dad", "daddy", "father", "grandpa", "grandfather", "papa", "abuelo",
               "abuelito", "uncle", "grandad", "padrino"),
}

# Run detection (max-deficit scan on actual vs expected)
MIN_RUN_DAYS = 3
MAX_RUN_RATIO = 0.60            # strong tier: actual/expected over the run <= this
WEAK_RUN_RATIO = 0.80           # weak tier, only on days with stock evidence
MIN_LOST_UNITS = 8.0
LLR_MIN = 6.9                   # quasi-Poisson log-likelihood ratio (~ one-sided p 1e-4)
LLR_MIN_EVIDENCE = 2.7          # ... with stock evidence on most days (~ p 0.01)
LLR_HIGH = 13.8                 # ~ p 1e-7: "clear" sales-only drop
EVIDENCE_SHARE = 0.5            # share of run days with stock evidence to use the lower bar
DEEPER_STEPS = (0.40, 0.25)     # a rejected run is searched again for deeper sub-runs
MERGE_GAP_DAYS = 2
DISP_MIN, DISP_MAX = 1.0, 6.0   # clip of the per-marketplace dispersion factor
MIN_PIECE_DAYS = 3              # cause pieces shorter than this join a neighbour
NORMAL_RATIO = 0.80             # days whose centred 7-day ratio is at least this are cut out of
                                # a run (the scan must not bridge two drops over normal days)
ZERO_DAY_RATIO = 0.25           # centred 7-day ratio at most this = a near-zero day

# Stock curve between FBA reports
STOCK_ZERO_UNITS = 2            # available at/below max(this, ZERO_COVER_DAYS x demand) = out
ZERO_COVER_DAYS = 0.5
IN_STOCK_MIN_UNITS = 10         # lower bound >= max(this, IN_STOCK_COVER_DAYS x demand) = in stock
IN_STOCK_COVER_DAYS = 2.0
LOW_COVER_DAYS = 14             # stock below this many days of demand = short
COVER_RATE_DAYS = 14            # cover demand = actual mean of the last N days, clipped to
COVER_E_FLOOR = 0.5             # [COVER_E_FLOOR x E, E]: an inflated E cannot make stock look short,
                                # and a peak that just ended cannot either
SEASON_CUTOFF = (12, 21)        # last order day for Christmas delivery (month, day)
SEASON_COVER_FROM = (11, 1)     # from here to the cutoff "short" also means short of the cutoff
SEASON_COVER_MAX_DAYS = 21
RECEIPT_TOL_UNITS = 10          # next report above the forward curve by more = a receipt
RECEIPT_TOL_SHARE = 0.05
UB_BACKFILL_DAYS = 21           # the first report's upper bound reaches this far back
LB_MAX_DAYS = 60                # the forward curve is trusted this long after a report
MIRROR_ABS, MIRROR_SHARE = 5, 0.02   # Canada row = copy of the US row (Remote Fulfillment);
                                # the rule itself is db.cashflow_module._mirror_finder /
                                # _narf_mirrors (same tolerance), shared with the Cash Forecast
MIRROR_NEAR_DAYS = 14           # a CA-only report borrows the nearest US report this close
                                # (the Cash Forecast keeps its own _SAME_ROUND_DAYS)

# Attribution
NEAR_ZERO_RATIO = 0.20          # a piece selling at most this x expected looks like "out"
MAYBE_OUT_MAX_RATIO = 0.35      # "projected out, receipt timing unknown" counts as a stock-out
                                # only if sales really fell this far
NEAR_ZERO_MIN_EXP = 10.0
PRICE_REF_FROM, PRICE_REF_TO = 60, 15   # reference price = median daily price d-60 .. d-15
PRICE_NOW_DAYS = 7
PRICE_RISE = 0.10               # own price ratio / marketplace median ratio >= 1 + this
RECOVERY_DAYS = 7
RECOVERY_RATIO = 0.60
RECOVERY_TAIL_DAYS = 28         # stock back, sales still low, within this after a stock-out
LONG_OUTAGE_DAYS = 90           # longer stock-outs get a "phase-out?" remark
NOTE_ACTIVE_DAYS = 30           # a change_log note applies from its date for this long
NOTE_ATTACH_BEFORE = 10         # notes this many days before an event are attached to it
OWNER_OUT_WITHIN_DAYS = 45      # "ran out on" = a stock-out starting this soon after the note

# Season-end guard: just after a gifting peak everybody falls; a drop that starts
# there without stock evidence must be near-total to count.
GUARD_AFTER_CUTOFF_TO = (1, 7)  # Dec 22 .. Jan 7
GUARD_HOLIDAY_DAYS = 6          # [H-GUARD_BEFORE, H+6] around Valentine's, Mother's, Father's,
GUARD_BEFORE = 3                # Grandparents (sales stop a few days before: last delivery day)
PEAK_DAYS = 10                  # [H-10, H-1] = gifting peak: never feeds the recent step-up
GUARD_MAX_RATIO = 0.30

# "Now" list
NOW_MIN_EXPECTED_PER_DAY = 1.0
NOW_LONG_OUT_MAX_DAYS = 365     # out so long that no loss is estimated: still listed for a year

# change_log note parsing (change_type first, then words in the note)
NOTE_TYPES = {                  # change_type -> meaning
    "ads_off_stock": "ads_off_low_stock", "ads_off": "ads_off_other", "ads_on": "ads_on",
    "ads_cut_stock": "ads_off_low_stock", "price_ration": "price_ration", "stockout_seen": "zero_stock",
}
NOTE_PATTERNS = (               # (meaning, regex) on the note text, first match wins
    ("zero_stock", r"\b0 stock\b|\bout of stock\b|\bno stock\b|\bsold out\b|\boos\b"),
    ("ads_off_low_stock", r"(low stock|stock low).*\b(campaigns?|ads?)\b.*\b(off|paused?)\b|"
                          r"\b(campaigns?|ads?) (off|paused?)\b.*(low stock|stock low)"),
    ("ads_off", r"\bcampaigns? off\b|\bno campaigns?\b|\bads off\b|\bpaused?\b"),
    ("low_stock", r"\blow stock\b|\bstock low\b"),
)

# Owner marks / helpers for other screens
MARK_VERDICTS = ("stock", "not_stock")
DROP_BASIS = {                  # why a drop is not put on stock (events of cause unknown_drop)
    "stock_on_hand": "stock on hand",
    "unclear":       "stock unclear between reports",
    "no_stock_data": "stock not known on these days",
    "owner":         "you marked it not stock",
}
STOCK_CAUSES = ("stockout", "rationing")
CONF_RANK = {"low": 0, "medium": 1, "high": 2}


# ══════════════════════════════ calendar ══════════════════════════════
_REGION = {"amazon.com": "US", "amazon.ca": "CA", "amazon.co.uk": "UK"}


GIFTING_NAMES = {"valentines": "Valentine's Day", "fathers": "Father's Day",
                 "mothers": "Mother's Day", "grandparents": "Grandparents Day"}


def gifting_days(mkt, y):
    """Gifting holidays of a marketplace in year y, from db.occasions (the Occasion
    planner's dates). Canada has no Grandparents Day there: the guard uses its
    2nd Sunday of September."""
    region = _REGION.get(mkt, "US")
    h = {"valentines": _valentines(y, region), "fathers": _fathers_day(y, region),
         "mothers": _mothers_day(y, region), "grandparents": _grandparents_day(y, region)}
    if h["grandparents"] is None and region == "CA":
        h["grandparents"] = _nth_weekday(y, 9, 6, 2)
    return {k: v for k, v in h.items() if v is not None}


def guard_mask(mkt, days):
    """True on days right after a gifting peak (a general fall is the season ending)."""
    g = np.zeros(len(days), bool)
    d0 = days[0].date()
    lab = np.array([""] * len(days), dtype=object)

    def mark(a, b, name):
        i0, i1 = max((a - d0).days, 0), min((b - d0).days, len(days) - 1)
        if i0 <= i1:
            g[i0:i1 + 1] = True
            lab[i0:i1 + 1] = name
    for y in range(days[0].year - 1, days[-1].year + 1):
        cut = date(y, *SEASON_CUTOFF)
        mark(cut + timedelta(days=1), date(y + 1, *GUARD_AFTER_CUTOFF_TO), "after the Christmas cutoff")
        for name, h in gifting_days(mkt, y).items():
            mark(h - timedelta(days=GUARD_BEFORE), h + timedelta(days=GUARD_HOLIDAY_DAYS),
                 "around " + GIFTING_NAMES.get(name, name))
    return g, lab


def peak_mask(mkt, days):
    """Gifting-peak days and the guard days after them (excluded from the recent step-up)."""
    g, _ = guard_mask(mkt, days)
    d0 = days[0].date()
    for y in range(days[0].year - 1, days[-1].year + 1):
        for h in gifting_days(mkt, y).values():
            i0, i1 = max((h - timedelta(days=PEAK_DAYS) - d0).days, 0), min((h - d0).days, len(days) - 1)
            if i0 <= i1:
                g[i0:i1 + 1] = True
    return g


def cover_need_days(days):
    """Days of expected demand a product must hold not to count as short."""
    out = np.full(len(days), float(LOW_COVER_DAYS))
    for i, d in enumerate(days):
        frm = date(d.year, *SEASON_COVER_FROM)
        cut = date(d.year, *SEASON_CUTOFF)
        if frm <= d.date() <= cut:
            out[i] = max(LOW_COVER_DAYS, min((cut - d.date()).days + 1, SEASON_COVER_MAX_DAYS))
    return out


# ══════════════════════════════ inputs ══════════════════════════════
def _read(conn, sql, params=(), columns=None):
    """Read a query. With columns given the table is optional: if it does not exist yet
    (fresh DB) it reads as empty; the core tables raise as usual."""
    try:
        return pd.read_sql_query(sql, conn, params=params)
    except (sqlite3.Error, pd.errors.DatabaseError):
        if columns is None:
            raise
        return pd.DataFrame(columns=list(columns))


def load_inputs(conn, start=None):
    """Read what the detector needs. Never reads customer columns."""
    mk_all = tuple(SERVING) + tuple(MARKET_ALIASES) + UK_POOL_ALSO_SERVES
    ph = ",".join("?" * len(mk_all))
    orders = _read(conn, f"""
        SELECT UPPER(asin) AS asin, marketplace, order_date AS day,
               SUM(COALESCE(quantity,0)) AS units,
               SUM(CASE WHEN item_price > 0 AND quantity > 0 THEN item_price END) AS rev,
               SUM(CASE WHEN item_price > 0 AND quantity > 0 THEN quantity END) AS qp
        FROM orders
        WHERE COALESCE(order_status,'') <> 'Cancelled' AND COALESCE(asin,'') <> ''
          AND marketplace IN ({ph}) {"AND order_date >= ?" if start else ""}
        GROUP BY 1, 2, 3""", mk_all + ((start,) if start else ()))
    orders["marketplace"] = orders["marketplace"].replace(MARKET_ALIASES)
    inv = _read(conn, """SELECT snapshot_date AS day, location, UPPER(asin) AS asin,
                      SUM(COALESCE(units_available,0)) AS a, SUM(COALESCE(units_inbound,0)) AS i,
                      SUM(COALESCE(units_reserved,0)) AS r
               FROM inventory_snapshots WHERE location IN ('FBA_US','FBA_CA','FBA_UK')
               GROUP BY 1, 2, 3""")
    notes = _read(conn, "SELECT id, log_date AS day, UPPER(asin) AS asin, marketplace, change_type, notes "
                        "FROM change_log WHERE COALESCE(asin,'') <> ''")
    notes["marketplace"] = notes["marketplace"].replace(MARKET_ALIASES)
    themes = _read(conn, """SELECT UPPER(ts.asin) AS asin, t.name AS theme FROM theme_skus ts
                  JOIN themes t ON t.id = ts.theme_id""", columns=("asin", "theme"))
    names = _read(conn, "SELECT UPPER(asin) AS asin, MAX(name) AS name FROM products_catalog GROUP BY 1",
                  columns=("asin", "name"))
    titles = _read(conn, "SELECT UPPER(asin) AS asin, MAX(title) AS name FROM orders "
                         "WHERE COALESCE(asin,'')<>'' GROUP BY 1")
    nm = dict(zip(titles["asin"], titles["name"]))
    nm.update({a: n for a, n in zip(names["asin"], names["name"]) if n})
    try:
        ca_ship = canada_shipments(conn)
    except sqlite3.OperationalError:         # no shipment tables: inbound test only
        ca_ship = None
    return {"orders": orders, "inv": inv, "notes": notes, "themes": themes, "names": nm,
            "ca_ship": ca_ship}


def complete_end(orders):
    """Last order day whose sales are complete (an import made mid-day is partial)."""
    tot = orders[orders["marketplace"].isin(SERVING)].groupby("day")["units"].sum().sort_index()
    if len(tot) < 8:
        return tot.index.max()
    last = tot.iloc[-1]
    ref = float(np.median(tot.iloc[-8:-1]))
    return tot.index[-1] if last >= PARTIAL_DAY_SHARE * ref else tot.index[-2]


# ══════════════════════════════ numerics ══════════════════════════════
def llr_deficit(u, e):
    """Poisson log-likelihood ratio of 'rate u/e' vs 'rate 1' for a total of u on e."""
    if e <= 0:
        return 0.0
    if u <= 0:
        return e
    return e - u + u * math.log(u / e)


def best_segment(x):
    """Max-sum contiguous segment of x: (sum, i, j) inclusive, or (0, -1, -1)."""
    if len(x) == 0:
        return 0.0, -1, -1
    c = np.concatenate([[0.0], np.cumsum(x)])
    acc = np.minimum.accumulate(c)                            # running minimum of the prefix sums
    is_new = np.r_[True, acc[1:] < acc[:-1]]
    argmin = np.maximum.accumulate(np.where(is_new, np.arange(len(c)), 0))
    gains = c[1:] - acc[:-1]
    j = int(np.argmax(gains))
    if gains[j] <= 0:
        return 0.0, -1, -1
    return float(gains[j]), int(argmin[j]), j


def rolling_sum(a, w):
    c = np.cumsum(np.nan_to_num(a), axis=-1)
    out = c.copy()
    out[..., w:] = c[..., w:] - c[..., :-w]
    return out


class warnings_off:
    def __enter__(self):
        import warnings
        self._c = warnings.catch_warnings()
        self._c.__enter__()
        warnings.simplefilter("ignore")

    def __exit__(self, *a):
        self._c.__exit__(*a)


# ══════════════════════════════ preparation ══════════════════════════════
def _facet(name):
    low = (name or "").lower()
    hit = {f for f, words in FACET_WORDS.items()
           if any(re.search(r"\b" + re.escape(w) + r"\b", low) for w in words)}
    return hit.pop() if len(hit) == 1 else "pair"


def prepare(inp, end=None):
    """Day grid, U[s, t], price arrays, EU drain of the UK pool, family and facet."""
    orders = inp["orders"]
    end = end or complete_end(orders)
    start = orders["day"].min()
    days = pd.date_range(start, end, freq="D")
    T = len(days)
    dix = {d.strftime("%Y-%m-%d"): k for k, d in enumerate(days)}
    o = orders[orders["day"] <= end]
    main = o[o["marketplace"].isin(SERVING)]
    series = sorted(set(zip(main["asin"], main["marketplace"])))
    sidx = {s: k for k, s in enumerate(series)}
    S = len(series)
    U = np.zeros((S, T)); REV = np.zeros((S, T)); QP = np.zeros((S, T))
    for a, m, d, u, r, qp in main[["asin", "marketplace", "day", "units", "rev", "qp"]].itertuples(index=False):
        k, t = sidx[(a, m)], dix[d]
        U[k, t] += u; REV[k, t] += r if r == r and r else 0; QP[k, t] += qp if qp == qp and qp else 0
    eu = o[o["marketplace"].isin(UK_POOL_ALSO_SERVES)]
    EU = {}
    for a, d, u in eu[["asin", "day", "units"]].itertuples(index=False):
        EU.setdefault(a, np.zeros(T))[dix[d]] += u
    asin_of = np.array([s[0] for s in series]); mk_of = np.array([s[1] for s in series])
    names = inp["names"]
    th = inp["themes"]
    size = th.groupby("theme")["asin"].nunique().to_dict()
    fam = {}
    for a, grp in th.groupby("asin"):
        fam[a] = max(grp["theme"], key=lambda t_: (size.get(t_, 0), t_))   # largest theme = family
    family = np.array([fam.get(a, "") for a in asin_of], dtype=object)
    facet = np.array([_facet(names.get(a, "")) for a in asin_of], dtype=object)
    return dict(days=days, T=T, dix=dix, series=series, sidx=sidx, S=S, U=U, REV=REV, QP=QP, EU=EU,
                asin_of=asin_of, mk_of=mk_of, family=family, facet=facet, names=names, end=end)


# ══════════════════════════════ stock curve ══════════════════════════════
def stock_tables(inp, P):
    """Per (asin, location): report readings, and which CA report days are mirrors."""
    inv = inp["inv"]
    dix = P["dix"]
    inv = inv[inv["day"].isin(dix)]
    rep = {}                                   # (loc, day) -> {asin: (a, i, r)}
    for d, loc, a, av, ib, rs in inv[["day", "location", "asin", "a", "i", "r"]].itertuples(index=False):
        rep.setdefault((loc, d), {})[a] = (av, ib, rs)
    rep_days = {}
    for (loc, d) in rep:
        rep_days.setdefault(loc, []).append(d)
    for loc in rep_days:
        rep_days[loc].sort()
    seen = {}                                  # asin ever listed at loc
    for (loc, d), rows in rep.items():
        seen.setdefault(loc, set()).update(rows)
    o = inp["orders"]
    common = set(rep_days.get("FBA_CA", [])) & set(rep_days.get("FBA_US", []))
    rates = us_ca_daily_sales(zip(o["day"], o["marketplace"], o["asin"], o["units"]), common)
    mirrors_for = _mirror_finder(rep, rep_days, MIRROR_NEAR_DAYS,    # CA day -> set(asin)
                                 ca_ship=inp.get("ca_ship"), rates=rates)
    mirror = {d: mirrors_for(d) for d in rep_days.get("FBA_CA", [])}
    return dict(rep=rep, rep_days=rep_days, seen=seen, mirror=mirror)


def readings(ST, loc, asin, skip_mirror=False):
    """[(t, a, i, r)] of the reports of loc that cover this asin (missing row = 0 when the
    asin was ever listed there)."""
    out = []
    for d in ST["rep_days"].get(loc, []):
        if skip_mirror and asin in ST["mirror"].get(d, set()):
            continue
        row = ST["rep"][(loc, d)].get(asin)
        if row is None:
            if asin not in ST["seen"].get(loc, set()):
                continue
            row = (0, 0, 0)
        out.append((d, *row))
    return out


def curve(reads, drain, dix, T, breaks=None):
    """Bounds on the stock at the start of each day from sparse reports.
    LB runs forward from a report (receipts only add); UB runs back from the next one.
    `breaks` = days the pool did not exist on its own (Canada while it mirrored the US):
    no bound is carried across them.
    Returns LB, UB (nan = unknown), REP (available on report days, else nan), RC
    (True where a receipt landed somewhere in that report interval) and ZN (no receipt and
    the next report showed zero available)."""
    LB = np.full(T, np.nan); UB = np.full(T, np.nan); REP = np.full(T, np.nan); RC = np.zeros(T, bool)
    ZN = np.zeros(T, bool)
    if not reads:
        return LB, UB, REP, RC, ZN
    cd = np.concatenate([[0.0], np.cumsum(drain)])           # cd[t] = drain before day t
    pts = [(dix[d], a, i, r) for d, a, i, r in reads]
    for k, (t0, a0, i0, r0) in enumerate(pts):
        REP[t0] = a0
        t1 = pts[k + 1][0] if k + 1 < len(pts) else min(T, t0 + LB_MAX_DAYS + 1)
        span = np.arange(t0, min(t1, T))
        LB[span] = a0 - (cd[span] - cd[t0])
        if k + 1 < len(pts):
            _, a1, i1, r1 = pts[k + 1]
            span2 = np.arange(t0 + 1, t1 + 1) if t1 < T else np.arange(t0 + 1, T)
            UB[span2] = (a1 + r1) + (cd[min(t1, T)] - cd[span2])
            sold = cd[t1] - cd[t0]
            if (a1 + r1) > (a0 + r0) - sold + max(RECEIPT_TOL_UNITS, RECEIPT_TOL_SHARE * (a0 + r0)):
                RC[t0:t1] = True
            else:                                            # nothing arrived: LB is the truth
                UB[t0 + 1:t1] = np.minimum(UB[t0 + 1:t1], np.maximum(LB[t0 + 1:t1], 0) + r0)
                if a1 <= STOCK_ZERO_UNITS:                   # ... and it ended at zero: reserved
                    ZN[t0:t1] = True                         # units were not sellable stock
    t_first, a_f, _, r_f = pts[0]
    back = np.arange(max(0, t_first - UB_BACKFILL_DAYS), t_first)
    if len(back):
        UB[back] = (a_f + r_f) + (cd[t_first] - cd[back])
    if breaks is not None and breaks.any():
        cb = np.concatenate([[0], np.cumsum(breaks)])         # cb[t] = break days before t
        tt = np.arange(T)
        rt = np.array([p[0] for p in pts])
        k_prev = np.searchsorted(rt, tt, side="right") - 1      # last report at/before t
        k_next = np.searchsorted(rt, tt, side="left")           # first report at/after t
        prev_t = np.where(k_prev >= 0, rt[np.clip(k_prev, 0, None)], -1)
        next_t = np.where(k_next < len(rt), rt[np.clip(k_next, None, len(rt) - 1)], T)
        LB[(prev_t < 0) | (cb[tt + 1] - cb[np.maximum(prev_t, 0) + 1] > 0)] = np.nan
        UB[(cb[np.minimum(next_t, T)] - cb[tt] > 0)] = np.nan
        LB[breaks] = np.nan; UB[breaks] = np.nan
    return LB, UB, REP, RC, ZN


def stock_states(P, ST, E, U):
    """Daily stock category per series: out / maybe_out / low / in / ok / none, plus the
    numbers behind it. Canada on mirror days takes the US pool."""
    S, T, dix, days = P["S"], P["T"], P["dix"], P["days"]
    need_days = cover_need_days(days)
    cat = np.full((S, T), "none", dtype=object)
    info = {}
    recent = rolling_sum(U, COVER_RATE_DAYS) / float(COVER_RATE_DAYS)
    Efill = np.where(np.isfinite(E), np.clip(recent, COVER_E_FLOOR * E, E), recent)
    by_asin = {}
    for k, (a, m) in enumerate(P["series"]):
        by_asin.setdefault(a, {})[m] = k
    for a, ks in by_asin.items():
        kus, kca, kuk = ks.get("amazon.com"), ks.get("amazon.ca"), ks.get("amazon.co.uk")
        # Canada mirror days: governed by the latest CA report (first one before any)
        mir = np.zeros(T, bool)
        ca_days = ST["rep_days"].get("FBA_CA", [])
        if ca_days:
            flags = [(dix[d], a in ST["mirror"].get(d, set())) for d in ca_days]
            for j, (t0, f) in enumerate(flags):
                t1 = flags[j + 1][0] if j + 1 < len(flags) else T
                lo = 0 if j == 0 else t0
                if f:
                    mir[lo:t1] = True
        pools = []
        if kus is not None or (kca is not None and mir.any()):
            dr = (U[kus] if kus is not None else 0) + (np.where(mir, U[kca], 0) if kca is not None else 0)
            dem = (Efill[kus] if kus is not None else 0) + (np.where(mir, Efill[kca], 0) if kca is not None else 0)
            pools.append(("FBA_US", readings(ST, "FBA_US", a), np.asarray(dr, float) * np.ones(T),
                          np.asarray(dem, float) * np.ones(T), [x for x in (kus,) if x is not None],
                          kca if kca is not None else None))
        if kca is not None:
            pools.append(("FBA_CA", readings(ST, "FBA_CA", a, skip_mirror=True), np.where(mir, 0, U[kca]),
                          np.where(mir, 0, Efill[kca]), [kca], "breaks"))
        if kuk is not None:
            eu = P["EU"].get(a, np.zeros(T))
            pools.append(("FBA_UK", readings(ST, "FBA_UK", a), U[kuk] + eu,
                          Efill[kuk] + rolling_sum(eu, 28) / 28.0, [kuk], None))
        borrow = None
        for loc, reads, drain, dem, owners, ca_borrow in pools:
            brk = mir if ca_borrow == "breaks" else None
            ca_borrow = None if ca_borrow == "breaks" else ca_borrow
            LB, UB, REP, RC, ZN = curve(reads, drain, dix, T, brk)
            c = pool_category(LB, UB, REP, RC, ZN, dem, need_days * dem)
            pool = dict(loc=loc, LB=LB, UB=UB, REP=REP, RC=RC, reads=reads, dem=dem)
            for k in owners:
                cat[k] = c
                info[k] = pool
            if ca_borrow is not None:
                borrow = (ca_borrow, c, pool)
        if kca is not None and mir.any() and borrow is not None:  # CA mirror days: the US pool
            _mirror_hand_over(cat, info, borrow, mir)
    return cat, info


def pool_category(LB, UB, REP, RC, ZN, dem, need):
    """Day category of one pool from its curve (later rules override): ok / in / low /
    maybe_out / out, and on report days the report itself decides. dem = cover demand
    per day, need = units the pool must hold not to be short."""
    z = np.maximum(STOCK_ZERO_UNITS, ZERO_COVER_DAYS * dem)
    c = np.full(len(LB), "none", dtype=object)
    has_lb, has_ub = np.isfinite(LB), np.isfinite(UB)
    c[has_ub & (UB >= need)] = "ok"
    c[has_lb] = "ok"
    c[has_lb & (LB >= np.maximum(IN_STOCK_MIN_UNITS, IN_STOCK_COVER_DAYS * dem))] = "in"
    low = (has_ub & (UB < need)) | (has_lb & ~RC & (LB < need))
    c[low] = "low"
    c[has_lb & RC & (LB <= z)] = "maybe_out"
    c[has_lb & ~has_ub & (LB <= z)] = "maybe_out"           # projected after the last report
    out = has_ub & (UB <= z)          # (in a no-receipt interval UB <= LB + reserved)
    out |= has_lb & ZN & (LB <= z)    # the next report showed zero available
    c[out] = "out"
    rep = np.isfinite(REP)
    c[rep & (REP <= z)] = "out"
    c[rep & (REP > z) & (REP < need)] = "low"
    c[rep & (REP > z) & (REP >= need)] = "in"          # a 0 report is out even with no demand
    return c


def _mirror_hand_over(cat, info, borrow, mir):
    """Canada days governed by a CA report that mirrors the US row take the US pool's
    category: those CA units are the US units (Remote Fulfillment)."""
    k, c_us, pool_us = borrow
    cat[k][mir] = c_us[mir]
    info[k] = dict(info.get(k, {}), mirror=mir, us=pool_us)


# ══════════════════════════════ expected sales ══════════════════════════════
def levels(U, M, healthy, first, T):
    """Level = median share of the marketplace over blocks of the last healthy days."""
    S = U.shape[0]
    A = np.full((S, T), np.nan)
    tt = np.arange(T)
    nb_full = LEVEL_HEALTHY_DAYS // LEVEL_BLOCK_DAYS
    for s in range(S):
        idx = np.flatnonzero(healthy[s])
        if len(idx) < LEVEL_MIN_DAYS:
            continue
        cu = np.concatenate([[0.0], np.cumsum(U[s, idx])])
        cm = np.concatenate([[0.0], np.cumsum(M[s, idx])])
        p = np.searchsorted(idx, tt)                       # healthy days strictly before t
        boot = first[s] <= BOOTSTRAP_DAYS
        if boot:
            p = np.maximum(p, min(LEVEL_HEALTHY_DAYS, len(idx)))
        n = np.minimum(p, LEVEL_HEALTHY_DAYS)
        nb = n // LEVEL_BLOCK_DAYS
        ok = (n >= LEVEL_MIN_DAYS) & (nb >= 2)
        oldest = idx[np.clip(p - n, 0, len(idx) - 1)]
        ok &= (tt - oldest) <= LEVEL_MAX_LOOKBACK + LEVEL_HEALTHY_DAYS
        units_used = cu[p] - cu[p - n]
        ok &= units_used >= LEVEL_MIN_UNITS
        shares = np.full((nb_full, T), np.nan)
        for b in range(nb_full):
            hi = p - b * LEVEL_BLOCK_DAYS
            lo = hi - LEVEL_BLOCK_DAYS
            valid = (b < nb) & (lo >= 0)
            lo_c, hi_c = np.clip(lo, 0, len(idx)), np.clip(hi, 0, len(idx))
            den = cm[hi_c] - cm[lo_c]
            with np.errstate(divide="ignore", invalid="ignore"):
                shares[b] = np.where(valid & (den > 0), (cu[hi_c] - cu[lo_c]) / den, np.nan)
        with warnings_off():
            lev = np.nanmedian(shares, axis=0)
        A[s] = np.where(ok, lev, np.nan)
    return A


def peer_factor(U, A, healthy, groups, parent):
    """Leave-one-out units-per-share of a peer group, shrunk toward parent[S, T]."""
    F = parent.copy()
    hU = np.where(healthy & np.isfinite(A), U, 0.0)
    hA = np.where(healthy & np.isfinite(A), A, 0.0)
    hN = (healthy & np.isfinite(A)).astype(float)
    for g in sorted(set(groups)):
        if not g:
            continue
        rows = np.flatnonzero(groups == g)
        if len(rows) < 2:
            continue
        su, sa, sn = hU[rows].sum(0), hA[rows].sum(0), hN[rows].sum(0)
        for s in rows:
            pu, pa, pn = su - hU[s], sa - hA[s], sn - hN[s]
            with np.errstate(divide="ignore", invalid="ignore"):
                f = (pu + PEER_SHRINK_UNITS) / (pa + PEER_SHRINK_UNITS / np.maximum(parent[s], 1e-9))
            F[s] = np.where((pn >= PEER_MIN_PEERS) & (pa > 0), f, parent[s])
    return F


def expected(P, healthy):
    """E (level x peer factor, + recent step-up), Em (market-only) and the parts."""
    U, S, T, mk_of = P["U"], P["S"], P["T"], P["mk_of"]
    first = np.array([int(np.argmax(U[s] > 0)) if (U[s] > 0).any() else T for s in range(S)])
    last = np.array([T - 1 - int(np.argmax(U[s, ::-1] > 0)) if (U[s] > 0).any() else -1 for s in range(S)])
    M = np.zeros((S, T))
    for m in sorted(set(mk_of)):
        rows = mk_of == m
        M[rows] = U[rows].sum(0)
    A = levels(U, M, healthy, first, T)
    # marketplace factor (leave-one-out), then facet pool, then family x facet
    Fm = np.zeros((S, T))
    for m in sorted(set(mk_of)):
        rows = np.flatnonzero(mk_of == m)
        ok = healthy[rows] & np.isfinite(A[rows])
        su = np.where(ok, U[rows], 0).sum(0); sa = np.where(ok, A[rows], 0).sum(0)
        for j, s in enumerate(rows):
            pu = su - np.where(ok[j], U[s], 0); pa = sa - np.where(ok[j], A[s], 0)
            with np.errstate(divide="ignore", invalid="ignore"):
                Fm[s] = np.where(pa > 0, pu / pa, M[s])
    fam, fac = P["family"], P["facet"]
    pool_key = np.array([f"{m}|{f}" if f != "pair" else "" for m, f in zip(mk_of, fac)], dtype=object)
    F2 = peer_factor(U, A, healthy, pool_key, Fm)
    cell_key = np.array([f"{m}|{a}|{f}" if a else "" for m, a, f in zip(mk_of, fam, fac)], dtype=object)
    F1 = peer_factor(U, A, healthy, cell_key, F2)
    E0 = A * F1
    # recent step-up: the last RECENT_DAYS calendar days (healthy days only) out-selling the
    # peer-implied expectation (a stale level after a restock). Fades by itself.
    zone = np.zeros((S, T), bool)
    for m in sorted(set(mk_of)):
        zone[mk_of == m] = peak_mask(m, P["days"])
    h = healthy & np.isfinite(E0) & ~zone
    cu = np.concatenate([np.zeros((S, 1)), np.cumsum(np.where(h, U, 0), 1)], 1)
    ce = np.concatenate([np.zeros((S, 1)), np.cumsum(np.where(h, E0, 0), 1)], 1)
    cn = np.concatenate([np.zeros((S, 1)), np.cumsum(h, 1)], 1)
    t_ = np.arange(T)
    lo = np.maximum(t_ - RECENT_DAYS, 0)
    u_, e_, n_ = cu[:, t_] - cu[:, lo], ce[:, t_] - ce[:, lo], cn[:, t_] - cn[:, lo]
    with np.errstate(divide="ignore", invalid="ignore"):
        r = np.where((n_ >= RECENT_DAYS // 2) & (u_ >= RECENT_MIN_UNITS) & (e_ > 0), u_ / e_, 1.0)
    step = np.where((r >= RECENT_STEP) & ~zone, np.minimum(r, RECENT_STEP_MAX), 1.0)
    E = E0 * step
    tt = np.arange(T)[None, :]
    E[tt < first[:, None]] = np.nan
    X_tail = tt > (last[:, None] + TAIL_CAP_DAYS)
    Em = A * Fm                                           # market-level expectation (no peers)
    return E, Em, dict(A=A, Fm=Fm, F1=F1, step=step, first=first, last=last, M=M, tail=X_tail)


def dispersion(U, E, healthy, mk_of):
    phi = {}
    for m in sorted(set(mk_of)):
        zs = []
        for s in np.flatnonzero(mk_of == m):
            for w0 in range(0, U.shape[1] - 7, 7):
                sl = slice(w0, w0 + 7)
                if healthy[s, sl].all() and np.isfinite(E[s, sl]).all():
                    e = E[s, sl].sum()
                    if e >= 5:
                        zs.append((U[s, sl].sum() - e) ** 2 / e)
        phi[m] = float(np.clip(np.median(zs) / 0.455, DISP_MIN, DISP_MAX)) if zs else 2.0
    return phi


# ══════════════════════════════ notes / price ══════════════════════════════
def parse_note(change_type, text):
    """Meaning of a change_log row: its change_type first, else words in the note."""
    ct = (change_type or "").strip().lower()
    if ct in NOTE_TYPES:
        return NOTE_TYPES[ct]
    low = (text or "").lower()
    for meaning, pat in NOTE_PATTERNS:
        if re.search(pat, low):
            return meaning
    return "unrelated"


def note_masks(inp, P):
    """Per series: day masks of active notes by meaning, and the note rows."""
    S, T, dix, sidx = P["S"], P["T"], P["dix"], P["sidx"]
    masks = {k: np.zeros((S, T), bool) for k in ("zero_stock", "low_stock", "ads_off_low_stock",
                                                  "ads_off", "ads_off_other", "price_ration")}
    rows = []
    seen = set()
    for nid, d, a, m, ct, txt in inp["notes"][["id", "day", "asin", "marketplace", "change_type",
                                               "notes"]].itertuples(index=False):
        key = (a, m, d, (txt or "").strip().lower())
        if key in seen or not (txt or ct and ct != "other"):
            continue
        seen.add(key)
        meaning = parse_note(ct, txt)
        rows.append(dict(id=int(nid), day=d, asin=a, marketplace=m, change_type=ct, note=txt, meaning=meaning))
        s = sidx.get((a, m))
        if s is None or d not in dix or meaning not in masks:
            continue
        t0 = dix[d]
        masks[meaning][s, t0:min(T, t0 + NOTE_ACTIVE_DAYS)] = True
    for r in rows:                                       # 'ads_on' closes open ads-off windows
        if r["meaning"] == "ads_on" and (r["asin"], r["marketplace"]) in sidx and r["day"] in dix:
            s, t0 = sidx[(r["asin"], r["marketplace"])], dix[r["day"]]
            for k in ("ads_off_low_stock", "ads_off", "ads_off_other"):
                masks[k][s, t0:] = False
    return masks, rows


def price_ratio(P):
    """Own 7-day price vs own reference price, divided by the marketplace median ratio."""
    REV, QP, S, T, mk_of = P["REV"], P["QP"], P["S"], P["T"], P["mk_of"]
    with np.errstate(divide="ignore", invalid="ignore"):
        daily = np.where(QP > 0, REV / QP, np.nan)
        now = rolling_sum(REV, PRICE_NOW_DAYS) / rolling_sum(QP, PRICE_NOW_DAYS)
    ref = np.full((S, T), np.nan)
    win = PRICE_REF_FROM - PRICE_REF_TO + 1
    for s in range(S):
        ref[s] = pd.Series(daily[s]).shift(PRICE_REF_TO).rolling(win, min_periods=10).median().to_numpy()
    with np.errstate(divide="ignore", invalid="ignore"):
        own = now / ref
    rel = np.full((S, T), np.nan)
    for m in sorted(set(mk_of)):
        rows = mk_of == m
        with warnings_off():
            med = np.nanmedian(own[rows], axis=0)
        rel[rows] = own[rows] / med
    return rel


# ══════════════════════════════ detection ══════════════════════════════
def scan(u, e, ev, phi):
    """Runs (i, j) of a series where sales sit clearly below expectation."""
    T = len(u)
    keep = []
    valid = np.isfinite(e)

    def test(i, j, ratio_cap):
        uu, ee = u[i:j + 1].sum(), e[i:j + 1].sum()
        n = j - i + 1
        if n < MIN_RUN_DAYS or ee - uu < MIN_LOST_UNITS or uu > ratio_cap * ee:
            return False
        llr = llr_deficit(uu / phi, ee / phi)
        bar = LLR_MIN_EVIDENCE if ev[i:j + 1].mean() >= EVIDENCE_SHARE else LLR_MIN
        if ratio_cap > MAX_RUN_RATIO:                          # weak tier: evidence days only
            bar = LLR_MIN_EVIDENCE
        return llr >= bar

    def search(lo, hi, rho, ratio_cap, depth=0):
        if hi - lo + 1 < MIN_RUN_DAYS or depth > 12:
            return
        x = rho * e[lo:hi + 1] - u[lo:hi + 1]
        gain, i, j = best_segment(x)
        if i < 0 or gain <= 0:
            return
        i, j = lo + i, lo + j
        if test(i, j, ratio_cap):
            keep.append((i, j))
        else:
            for r2 in DEEPER_STEPS:
                if r2 < rho:
                    search(i, j, r2, ratio_cap, depth + 1)
                    break
        search(lo, i - 1, rho, ratio_cap, depth + 1)
        search(j + 1, hi, rho, ratio_cap, depth + 1)

    for blk in _blocks(valid):
        search(blk[0], blk[1], MAX_RUN_RATIO, MAX_RUN_RATIO)
    for blk in _blocks(valid & ev):
        search(blk[0], blk[1], WEAK_RUN_RATIO, WEAK_RUN_RATIO)
    mask = np.zeros(T, bool)
    for i, j in keep:
        mask[i:j + 1] = True
    # cut normal stretches out of the runs, then re-test what is left
    mask &= ~(centred_ratio(u, e) >= NORMAL_RATIO)
    final = np.zeros(T, bool)
    for i, j in _blocks(mask):
        cap = WEAK_RUN_RATIO if ev[i:j + 1].mean() >= EVIDENCE_SHARE else MAX_RUN_RATIO
        if test(i, j, cap):
            final[i:j + 1] = True
    return final


def centred_ratio(u, e, half=3):
    """actual / expected over a centred window of 2*half+1 days."""
    e0 = np.nan_to_num(e)
    cu = np.concatenate([[0.0], np.cumsum(u)]); ce = np.concatenate([[0.0], np.cumsum(e0)])
    t = np.arange(len(u))
    lo, hi = np.clip(t - half, 0, len(u)), np.clip(t + half + 1, 0, len(u))
    den = ce[hi] - ce[lo]
    with np.errstate(divide="ignore", invalid="ignore"):
        return np.where(den > 0, (cu[hi] - cu[lo]) / den, np.nan)


def _blocks(mask):
    """Inclusive (start, end) of the True runs of a bool array."""
    if not mask.any():
        return []
    d = np.diff(np.r_[0, mask.astype(int), 0])
    return list(zip(np.flatnonzero(d == 1), np.flatnonzero(d == -1) - 1))


PRIO = {"out": 6, "maybe_out": 5, "maybe_partial": 5, "short_zero": 4, "short": 3, "unknown_zero": 2, "unknown": 1,
        "stock_ok": 0}
STOCK_LABELS = ("out", "maybe_out", "maybe_partial", "short", "short_zero")


def day_class(cat, zero_note, near_zero_day):
    """Stock state of a run day, split by whether sales are near zero around it."""
    if cat == "out" or zero_note:
        return "out"
    if cat == "maybe_out":
        return "maybe_out"
    if cat == "low":
        return "short_zero" if near_zero_day else "short"
    if cat == "in":
        return "stock_ok"
    return "unknown_zero" if near_zero_day else "unknown"


def pieces_of(labels):
    """Contiguous pieces by label; pieces shorter than MIN_PIECE_DAYS join the stronger
    neighbour."""
    segs = []
    for k, lab in enumerate(labels):
        if segs and segs[-1][2] == lab:
            segs[-1][1] = k
        else:
            segs.append([k, k, lab])
    changed = True
    while changed and len(segs) > 1:
        changed = False
        for n, (a, b, lab) in enumerate(segs):
            if b - a + 1 >= MIN_PIECE_DAYS:
                continue
            nb = [x for x in (n - 1, n + 1) if 0 <= x < len(segs)]
            tgt = max(nb, key=lambda x: (PRIO[segs[x][2]], segs[x][1] - segs[x][0]))
            if tgt < n:
                segs[tgt][1] = b
            else:
                segs[tgt][0] = a
            del segs[n]
            changed = True
            break
    return [(a, b, lab) for a, b, lab in segs]


def _empty_result(t_start):
    return dict(events=[], suppressed=[], now=[], owner_actions=[], monthly=[],
                meta=dict(data_from=None, data_to=None, series=0, passes=0,
                          runtime_sec=round(time.time() - t_start, 2), dispersion={}))


def detect(inp, end=None, debug=False):
    """Run the detector on load_inputs() output: 4 passes of expectation -> stock
    states -> runs, each pass keeping the flagged days out of the next baselines.
    Returns {"events", "suppressed", "now", "owner_actions", "monthly", "meta"}."""
    t_start = time.time()
    o = inp["orders"]
    if o is None or not len(o) or not o["marketplace"].isin(SERVING).any():
        return _empty_result(t_start)
    P = prepare(inp, end)
    S, T, U, days, mk_of = P["S"], P["T"], P["U"], P["days"], P["mk_of"]
    if S == 0 or T < 1:
        return _empty_result(t_start)
    ST = stock_tables(inp, P)
    NM, note_rows = note_masks(inp, P)
    REL = price_ratio(P)
    guard, guard_lab = np.zeros((S, T), bool), np.empty((S, T), dtype=object)
    for m in sorted(set(mk_of)):
        g, lab = guard_mask(m, days)
        guard[mk_of == m] = g
        guard_lab[mk_of == m] = lab
    first = np.array([int(np.argmax(U[s] > 0)) if (U[s] > 0).any() else T for s in range(S)])
    tt = np.arange(T)[None, :]
    base_ok = tt >= first[:, None]
    E = np.full((S, T), np.nan)
    cat, info = stock_states(P, ST, E, U)
    excluded = np.isin(cat, ["out"])
    for p in range(N_PASSES):
        healthy = base_ok & ~excluded
        E, Em, X = expected(P, healthy)
        cat, info = stock_states(P, ST, E, U)
        E[X["tail"] & ~np.isin(cat, ["out", "maybe_out", "low"])] = np.nan
        evidence = np.isin(cat, ["out", "maybe_out", "low"]) | NM["zero_stock"] | NM["low_stock"] \
            | NM["ads_off_low_stock"] | NM["price_ration"]
        phi = dispersion(U, E, healthy, mk_of)
        RUN = np.zeros((S, T), bool)
        for s in range(S):
            RUN[s] = scan(U[s], E[s], evidence[s], phi[mk_of[s]])
            for i, j in _blocks(~RUN[s]):                    # merge short gaps
                if 0 < i and j < T - 1 and j - i + 1 <= MERGE_GAP_DAYS:
                    RUN[s, i:j + 1] = True
        new_ex = (np.isin(cat, ["out", "maybe_out"]) & (U < np.nan_to_num(E, nan=0) * 0.7))
        new_ex |= np.isin(cat, ["low"]) & RUN
        for s in range(S):
            for i, j in _blocks(RUN[s]):
                ee = np.nansum(E[s, i:j + 1])
                if ee > 0 and U[s, i:j + 1].sum() <= EXCLUDE_RATIO * ee:
                    new_ex[s, i:j + 1] = True
            for i, j in _blocks(U[s] == 0):
                if j - i + 1 >= ZERO_STREAK_DAYS and np.nansum(E[s, i:j + 1]) >= ZERO_STREAK_MIN_EXP:
                    new_ex[s, i:j + 1] = True
        u7, e7 = rolling_sum(U, 7), rolling_sum(np.nan_to_num(Em), 7)
        new_ex |= (e7 >= CLEAR_OUT_MIN_EXP) & (u7 <= CLEAR_OUT_RATIO * e7)
        if p > 0 and np.array_equal(new_ex, excluded):
            break
        excluded = new_ex
    res = build(P, ST, E, U, RUN, cat, info, NM, REL, guard, guard_lab, X, phi, note_rows)
    res["meta"] = dict(data_from=days[0].strftime("%Y-%m-%d"), data_to=days[-1].strftime("%Y-%m-%d"),
                       series=S, passes=p + 1, runtime_sec=round(time.time() - t_start, 2),
                       dispersion={str(m): round(v, 2) for m, v in phi.items()})
    if debug:
        res["debug"] = dict(P=P, E=E, U=U, RUN=RUN, cat=cat, info=info, REL=REL, X=X, guard=guard)
    return res


# ══════════════════════════════ events ══════════════════════════════
def _d(days, t):
    return days[t].strftime("%Y-%m-%d")


def split_piece(s, t0, t1, lab, E, U, guard):
    """A piece -> sub-pieces: (1) "projected out" pieces whose sales only partly fell keep
    their deepest stretch as the stock-out; (2) a piece that starts in a season-end guard
    window is cut where the window ends, so the days after it are judged on their own."""
    def gap(a, b, rho):
        return rho * np.nan_to_num(E[s, a:b + 1]) - U[s, a:b + 1]
    out = [(t0, t1, lab)]
    if lab == "maybe_out":
        e_, u_ = np.nansum(E[s, t0:t1 + 1]), U[s, t0:t1 + 1].sum()
        if e_ > 0 and u_ > MAYBE_OUT_MAX_RATIO * e_:
            g, i0, j0 = best_segment(gap(t0, t1, MAYBE_OUT_MAX_RATIO))
            if i0 >= 0 and j0 - i0 + 1 >= MIN_RUN_DAYS:
                out = [(a, b, l_) for a, b, l_ in ((t0, t0 + i0 - 1, "maybe_partial"),
                                                   (t0 + i0, t0 + j0, "maybe_out"),
                                                   (t0 + j0 + 1, t1, "maybe_partial")) if b >= a]
    final = []
    for a, b, l_ in out:
        if guard[s, a] and l_ != "out":
            k = a
            while k <= b and guard[s, k]:
                k += 1
            if a <= k - 1:
                final.append((a, k - 1, l_))
            if k <= b:
                final.append((k, b, l_))
        else:
            final.append((a, b, l_))
    return final


def build(P, ST, E, U, RUN, cat, info, NM, REL, guard, guard_lab, X, phi, note_rows):
    """Runs -> per-day cause pieces -> events (and suppressed), then the derived lists."""
    S = P["S"]
    events, suppressed = [], []
    for s in range(S):
        r7 = centred_ratio(U[s], E[s])
        for i, j in _blocks(RUN[s]):
            labs = [day_class(cat[s, t], NM["zero_stock"][s, t], bool(r7[t] <= ZERO_DAY_RATIO))
                    for t in range(i, j + 1)]
            for pa, pb, lab in pieces_of(labs):
                if lab in STOCK_LABELS:              # a stock piece never spans a day the stock
                    while pa < pb and cat[s, i + pa] in ("in", "ok"):   # was known to be fine
                        pa += 1
                    while pb > pa and cat[s, i + pb] in ("in", "ok"):
                        pb -= 1
                for t0, t1, lb in split_piece(s, i + pa, i + pb, lab, E, U, guard):
                    ev = make_event(P, s, t0, t1, lb, E, U, cat, info, NM, REL, guard, guard_lab,
                                    phi, events)
                    if ev is not None:
                        (suppressed if ev.pop("_suppress") else events).append(ev)
    events.sort(key=lambda e: (e["start"], e["asin"], e["marketplace"]))
    return dict(events=events, suppressed=suppressed,
                now=now_list(P, E, U, cat, info, events),
                owner_actions=owner_actions(P, E, U, cat, info, note_rows, events),
                monthly=monthly(P, E, U, events))


def _stock_text(P, s, t0, t1, cat, info):
    inf = info.get(s, {})
    out = []
    for key in ("us", None):
        src = inf.get(key) if key else inf
        if not src or "reads" not in src:
            continue
        loc = src["loc"]
        for d, a, i, r in src["reads"]:
            t = P["dix"][d]
            if t0 - 28 <= t <= t1 + 10:
                out.append(f"{loc} {d}: {a} avail / {i} inbound / {r} reserved")
    return out, _stock_counts(cat[s, t0:t1 + 1])


def _stock_counts(codes):
    """'out 3, low 2': how many days of each stock state (the drill-down's stock line)."""
    codes = list(codes)
    return ", ".join(f"{c} {codes.count(c)}" for c in ("out", "maybe_out", "low", "in", "ok", "none")
                     if c in codes)


def _days_detail(days, E, U, s, t0, t1):
    """[[day, expected, actual], ...] for each day of an event (expected None where the
    detector has no expectation that day: those days are not in its totals either)."""
    return [[_d(days, t), (round(float(E[s, t]), 2) if np.isfinite(E[s, t]) else None),
             round(float(U[s, t]), 2)] for t in range(t0, t1 + 1)]


def make_event(P, s, t0, t1, lab, E, U, cat, info, NM, REL, guard, guard_lab, phi, prior):
    days, T = P["days"], P["T"]
    a, m = P["series"][s]
    e = E[s, t0:t1 + 1]; u = U[s, t0:t1 + 1]
    ok = np.isfinite(e)
    n = t1 - t0 + 1
    if n < MIN_RUN_DAYS or not ok.any():
        return None
    exp_u, act_u = float(e[ok].sum()), float(u[ok].sum())
    lost = exp_u - act_u
    if lost < MIN_LOST_UNITS:
        return None
    ratio = act_u / exp_u if exp_u > 0 else 1.0
    llr = llr_deficit(act_u / phi[m], exp_u / phi[m])
    cats = cat[s, t0:t1 + 1]
    n_rep_out = int(np.sum((cats == "out")))
    zero_note = bool(NM["zero_stock"][s, t0:t1 + 1].any())
    ads_logged = bool((NM["ads_off_low_stock"][s, t0:t1 + 1] | NM["ads_off"][s, t0:t1 + 1]).any())
    ads_other = bool(NM["ads_off_other"][s, t0:t1 + 1].any())
    ration_note = bool(NM["price_ration"][s, t0:t1 + 1].any())
    rel = REL[s, max(0, t0 - 3):t1 + 1]
    pr = float(np.nanmedian(rel)) if np.isfinite(rel).any() else float("nan")
    price_up = bool(np.isfinite(pr) and pr >= 1 + PRICE_RISE) or ration_note
    r0, r1 = t1 + 1, min(T - 1, t1 + RECOVERY_DAYS)
    if r0 > T - 1:
        recovery = "ongoing"
    else:
        er = np.nansum(E[s, r0:r1 + 1])
        recovery = "recovered" if er > 0 and U[s, r0:r1 + 1].sum() >= RECOVERY_RATIO * er else "not recovered"
    pre = U[s, max(0, t0 - 7):t0].sum() / max(np.nansum(E[s, max(0, t0 - 7):t0]), 1e-9)
    first3 = U[s, t0:min(t1, t0 + 2) + 1].sum() / max(np.nansum(E[s, t0:min(t1, t0 + 2) + 1]), 1e-9)
    abrupt = pre >= 0.75 and first3 <= 0.35
    near_zero = ratio <= NEAR_ZERO_RATIO and exp_u >= NEAR_ZERO_MIN_EXP
    ev, conf, cause, phase, ads = [], "low", "unknown_drop", None, None
    basis = None                       # for drops not put on stock: why (see DROP_BASIS)
    after_out = any(p_["asin"] == a and p_["marketplace"] == m and p_["cause"] == "stockout"
                    and 0 <= (t0 - P["dix"][p_["end"]]) <= RECOVERY_TAIL_DAYS for p_ in prior)
    if lab == "out":
        cause = "stockout"
        hard = n_rep_out > 0 or zero_note
        conf = "high" if hard else "medium"
        ev.append("serving stock out" if hard else "stock projected out (a restock may have landed)")
    elif lab in ("maybe_out", "maybe_partial"):
        if ratio <= MAYBE_OUT_MAX_RATIO:
            cause, conf = "stockout", "medium"
            ev.append("stock projected out between reports (a restock may have landed)")
        else:
            cause, conf, basis = "unknown_drop", "low", "unclear"
            ev.append("stock may have run out between reports, but sales only partly fell")
    elif lab in ("short", "short_zero"):
        if near_zero or lab == "short_zero":
            cause, conf = "stockout", "medium"
            ev.append("stock short and sales near zero")
        else:
            cause = "rationing"
            if price_up or ads_logged:
                conf = "high"
            else:
                conf, ads = "low", "suspected"
                ev.append("stock short, partial drop, no price rise (ads off?)")
    elif lab == "stock_ok":
        cause, conf, basis = "unknown_drop", ("medium" if llr >= LLR_HIGH else "low"), "stock_on_hand"
        if after_out:
            phase = "recovery"
            ev.append("stock back after a stock-out, sales not yet back")
        else:
            ev.append("stock on hand: not a stock-out")
    else:                                                 # no stock evidence either way
        if near_zero or (lab == "unknown_zero" and ratio <= ZERO_DAY_RATIO):
            cause = "stockout"
            conf = "medium" if (abrupt or recovery in ("recovered", "ongoing")) and llr >= LLR_HIGH else "low"
            ev.append("sales near zero (stock-out shape), stock not known")
        elif price_up and ratio <= MAX_RUN_RATIO:
            cause, conf = "rationing", "low"
            ev.append("price raised, stock not known")
        else:
            cause, conf, basis = "unknown_drop", ("medium" if llr >= LLR_HIGH else "low"), "no_stock_data"
            if after_out:
                phase = "recovery"
                ev.append("stock not known; after a stock-out, sales not yet back")
            else:
                ev.append("stock not known; not deep enough to call a stock-out")
    if ads_logged:
        ads = "logged"
        ev.append("owner note: ads off")
    if ads_other:
        ads = ads or "logged_other"
    if price_up and np.isfinite(pr):
        ev.append(f"price +{round((pr - 1) * 100)}% vs own reference (marketplace-adjusted)")
    if cause == "stockout" and n > LONG_OUTAGE_DAYS and recovery != "recovered":
        ev.append("long outage: may be a deliberate phase-out")
    reads, counts = _stock_text(P, s, t0, t1, cat, info)
    if info.get(s, {}).get("mirror") is not None and info[s]["mirror"][t0:t1 + 1].any():
        ev.append("Canada served from US stock (Remote Fulfillment)")
    stock_proof = lab in STOCK_LABELS or zero_note
    hard_proof = lab == "out" or zero_note
    suppress = False
    if guard[s, t0] and not hard_proof and ratio > GUARD_MAX_RATIO:
        suppress = True
    if cause == "unknown_drop" and ratio > MAX_RUN_RATIO:
        return None
    if cause != "unknown_drop" and not stock_proof and llr < LLR_MIN:
        cause, conf, basis = "unknown_drop", "low", "no_stock_data"
        ev.append("too small to call without stock evidence")
    return dict(asin=a, name=P["names"].get(a, ""), marketplace=m,
                start=_d(days, t0), end=_d(days, t1), days=int(n),
                expected_units=round(exp_u, 1), actual_units=int(act_u), lost_units=round(lost, 1),
                ratio=round(ratio, 3), cause=cause, confidence=conf, phase=phase, ads_off=ads,
                drop_basis=basis if cause == "unknown_drop" else None,
                recovery=recovery, ongoing=bool(t1 == T - 1), llr=round(llr, 1),
                stock_days=counts, stock_reports=reads, day_stock=[str(c) for c in cat[s, t0:t1 + 1]],
                evidence="; ".join(ev), days_detail=_days_detail(days, E, U, s, t0, t1),
                _suppress=suppress,
                **({"suppressed_reason": "starts " + str(guard_lab[s, t0]) + ", stock not shown out"} if suppress else {}))


# ══════════════════════════════ outputs ══════════════════════════════
def _pool_on(info, s, t):
    """The stock pool series s sells from on day t: Canada on mirror days sells
    from the US pool (Remote Fulfillment)."""
    src = info.get(s, {})
    if src.get("mirror") is not None and src["mirror"][t]:
        src = src.get("us", src)
    return src


def _recent_expected(E, s, t):
    w = E[s, max(0, t - 6):t + 1]
    return np.nanmean(w) if np.isfinite(w).any() else np.nan


def _pool_rate(P, E, U, info, s, t):
    """Sales per day (last 7 days) of everything selling from s's pool on day t —
    cover days of a shared pool divide by all of it: the expected sales of each
    series on the pool (another series with no expected: its actual sales, as
    the pool's own demand does), and for the UK pool the EU marketplaces it
    serves (UK_POOL_ALSO_SERVES, actual sales)."""
    pool = _pool_on(info, s, t)
    own = _recent_expected(E, s, t)
    if not pool:
        return own
    a = P["series"][s][0]
    lo = max(0, t - 6)
    tot = 0.0
    for k, (a2, _) in enumerate(P["series"]):
        if a2 == a and (k == s or _pool_on(info, k, t) is pool):
            e = _recent_expected(E, k, t)
            if not np.isfinite(e) and k != s:
                e = float(U[k, lo:t + 1].mean())
            if np.isfinite(e):
                tot += e
    if pool.get("loc") == "FBA_UK" and a in P.get("EU", {}):
        tot += float(P["EU"][a][lo:t + 1].mean())
    return tot if tot > 0 else own


def now_list(P, E, U, cat, info, events):
    """What is short right now (last complete day): ongoing stock events, and products whose
    stock the reports project as out or short with no event yet. Cover days = the pool's
    stock over the expected sales of every series selling from it (Canada on mirror days
    sells from the US pool; stock_from says so)."""
    T, days = P["T"], P["days"]
    t = T - 1
    rows = []
    live = {(e["asin"], e["marketplace"]): e for e in events
            if e["ongoing"] and e["cause"] in ("stockout", "rationing")}
    for s in range(P["S"]):
        a, m = P["series"][s]
        e_now = np.nanmean(E[s, t - 6:t + 1]) if np.isfinite(E[s, t - 6:t + 1]).any() else np.nan
        src = _pool_on(info, s, t)
        from_us = src is not info.get(s, src)                # Canada selling US stock
        last_rep = src.get("reads", [])[-1] if src and src.get("reads") else None
        rep = None if not last_rep else dict(day=last_rep[0], available=last_rep[1],
                                              inbound=last_rep[2], reserved=last_rep[3])
        if not np.isfinite(e_now) and cat[s, t] in ("out", "maybe_out"):
            sold = np.flatnonzero(U[s] > 0)
            if len(sold) and t - sold[-1] <= NOW_LONG_OUT_MAX_DAYS and U[s].sum() >= LEVEL_MIN_UNITS:
                k = t                                       # start of the current out stretch
                while k > sold[-1] + 1 and cat[s, k - 1] in ("out", "maybe_out"):
                    k -= 1
                rows.append(dict(asin=a, name=P["names"].get(a, ""), marketplace=m,
                                 status="long_out_no_estimate", since=_d(days, k), lost_so_far=0.0,
                                 lost_per_day_7d=0.0, expected_per_day=None, stock_now_low=0,
                                 cover_days=0.0, last_report=rep, stock_state=cat[s, t],
                                 confidence=None, last_sale=_d(days, int(sold[-1])),
                                 stock_from="FBA_US" if from_us else None))
            continue
        if not (e_now >= NOW_MIN_EXPECTED_PER_DAY):
            continue
        lb = src.get("LB", np.full(T, np.nan))[t] if src else np.nan
        ev = live.get((a, m))
        c = cat[s, t]
        if ev is None and c not in ("out", "maybe_out", "low"):
            continue
        lost7 = float(np.nansum(E[s, t - 6:t + 1]) - U[s, t - 6:t + 1].sum())
        rate = _pool_rate(P, E, U, info, s, t)
        rows.append(dict(
            asin=a, name=P["names"].get(a, ""), marketplace=m,
            status=(ev["cause"] if ev else _NOW_STATUS[c]),
            since=ev["start"] if ev else None, lost_so_far=ev["lost_units"] if ev else 0.0,
            lost_per_day_7d=round(max(lost7, 0) / 7, 1), expected_per_day=round(float(e_now), 1),
            stock_now_low=None if not np.isfinite(lb) else int(max(lb, 0)),
            cover_days=None if not np.isfinite(lb) else round(max(lb, 0) / rate, 1),
            last_report=rep, stock_state=c, confidence=ev["confidence"] if ev else None,
            stock_from="FBA_US" if from_us else None))
    rows.sort(key=lambda r: -(r["lost_per_day_7d"] or 0))
    return rows


_NOW_STATUS = {"out": "out_no_drop_yet", "maybe_out": "projected_out", "low": "running_short"}


def owner_actions(P, E, U, cat, info, note_rows, events):
    """Every change_log note, with the stock and sales around it and what it means."""
    out = []
    dix, T = P["dix"], P["T"]
    for r in note_rows:
        s = P["sidx"].get((r["asin"], r["marketplace"]))
        row = dict(r)
        if s is None or r["day"] not in dix:
            row["reading"] = "no sales series for this product/marketplace"
            out.append(row)
            continue
        t = dix[r["day"]]
        b0, a1 = max(0, t - 14), min(T, t + 14)
        eb, ea = np.nansum(E[s, b0:t]), np.nansum(E[s, t:a1])
        row["sales_before_vs_expected"] = None if eb <= 0 else round(U[s, b0:t].sum() / eb, 2)
        row["sales_after_vs_expected"] = None if ea <= 0 else round(U[s, t:a1].sum() / ea, 2)
        row["stock_state"] = cat[s, t]
        mine = [e for e in events if e["asin"] == r["asin"] and e["marketplace"] == r["marketplace"]
                and dix[e["start"]] - NOTE_ATTACH_BEFORE <= t <= dix[e["end"]] + 3]
        row["events"] = [f'{e["start"]}..{e["end"]} {e["cause"]}/{e["confidence"]}' for e in mine]
        c = cat[s, t]
        src = _pool_on(info, s, t)
        lb = src.get("LB", np.full(T, np.nan))[t] if src else np.nan
        rate = _pool_rate(P, E, U, info, s, t)
        row["stock_low_bound"] = None if not np.isfinite(lb) else int(max(lb, 0))
        row["cover_days"] = None if not (np.isfinite(lb) and rate > 0) else round(max(lb, 0) / rate, 1)
        later = [e for e in events if e["asin"] == r["asin"] and e["marketplace"] == r["marketplace"]
                 and e["cause"] == "stockout" and 0 <= dix[e["start"]] - t <= OWNER_OUT_WITHIN_DAYS]
        row["ran_out_on"] = later[0]["start"] if later else None
        mean = r["meaning"]
        if mean in ("ads_off_low_stock", "low_stock"):
            if c in ("out", "maybe_out"):
                row["reading"] = "already out when logged: the note records a stock-out"
            elif c == "low":
                row["reading"] = "ads off because stock was short (signal 2), reports agree"
            else:
                row["reading"] = "owner judged stock short; reports showed it was not yet short"
            if row["ran_out_on"] and c not in ("out", "maybe_out"):
                row["reading"] += f"; ran out on {row['ran_out_on']}"
        elif mean.startswith("ads_off"):
            if c in ("out", "maybe_out"):
                row["reading"] = "already out when logged: ads off follows the stock-out"
            elif c == "low":
                row["reading"] = "ads off with stock short: likely rationing (signal 2)"
            elif c in ("in", "ok"):
                row["reading"] = "stock on hand: ads off for another reason"
            else:
                row["reading"] = "no stock report near the note"
        elif mean == "zero_stock":
            row["reading"] = "stock-out confirmed" if c in ("out", "maybe_out", "low") else \
                "note says out; reports do not show it"
        elif mean in ("ads_on", "price_ration"):
            row["reading"] = mean.replace("_", " ")
        else:
            row["reading"] = "not a stock or ads note"
        out.append(row)
    return out


def monthly(P, E, U, events):
    """Lost units per month x marketplace x cause, from the daily gaps inside events."""
    acc = {}
    for e in events:
        s = P["sidx"][(e["asin"], e["marketplace"])]
        t0, t1 = P["dix"][e["start"]], P["dix"][e["end"]]
        gap = np.where(np.isfinite(E[s, t0:t1 + 1]), E[s, t0:t1 + 1] - U[s, t0:t1 + 1], 0.0)
        for k, g in enumerate(gap):
            mon = P["days"][t0 + k].strftime("%Y-%m")
            key = (mon, e["marketplace"], e["cause"])
            acc[key] = acc.get(key, 0.0) + g
    return [dict(month=k[0], marketplace=k[1], cause=k[2], lost_units=round(v, 1))
            for k, v in sorted(acc.items())]


# ══════════════════════════════ owner marks ══════════════════════════════
def _norm_mkt(m):
    """Marketplace as stored ('amazon.com' ...); short codes US / CA / UK are accepted."""
    m = str(m or "").strip()
    return MARKET_ALIASES.get(m.upper(), m)


def _iso(d):
    return d.isoformat()[:10] if hasattr(d, "isoformat") else date.fromisoformat(str(d)[:10]).isoformat()


def get_marks(conn=None) -> list:
    """Owner marks, oldest first: [{id, asin, marketplace, date_from, date_to, verdict,
    note, created_at, open_end, detected}]. No table yet reads as no marks."""
    own = conn is None
    conn = conn or get_conn()
    keys = ("id", "asin", "marketplace", "date_from", "date_to", "verdict", "note", "created_at",
            "open_end", "detected")
    default = {"open_end": 0, "detected": None, "note": "", "created_at": None}
    try:
        try:
            have = {r[1] for r in conn.execute("PRAGMA table_info(stockout_marks)")}
            sel = [k for k in keys if k in have]
            rows = [dict(zip(sel, tuple(r))) for r in conn.execute(
                "SELECT " + ", ".join(sel) + " FROM stockout_marks ORDER BY id").fetchall()] if have else []
        except sqlite3.OperationalError:
            rows = []
    finally:
        if own:
            conn.close()
    return [{k: r.get(k, default.get(k)) for k in keys} for r in rows]


def add_mark(asin, marketplace, date_from, date_to, verdict, note="", conn=None,
             open_end=False, detected=None) -> int:
    """Record the owner's verdict on the days [date_from, date_to] of one ASIN x
    marketplace; returns its id. open_end=True (a drop still going on): the verdict also
    covers the days that drop keeps adding after date_to, while the detector reads it as
    it did when marked. detected = that reading: 'stock' (a stock-out or rationing) or
    'unknown' (a drop not put on stock); None = any."""
    asin = str(asin or "").strip().upper()
    mkt = _norm_mkt(marketplace)
    if not asin:
        raise ValueError("asin is required")
    if mkt not in SERVING:
        raise ValueError(f"marketplace must be one of {sorted(SERVING)}")
    if verdict not in MARK_VERDICTS:
        raise ValueError(f"verdict must be one of {MARK_VERDICTS}")
    if detected not in (None, "stock", "unknown"):
        raise ValueError("detected must be 'stock', 'unknown' or None")
    try:
        d0, d1 = sorted(date.fromisoformat(_iso(d)).isoformat() for d in (date_from, date_to))
    except (TypeError, ValueError) as e:
        raise ValueError(f"dates must be ISO days: {date_from!r}, {date_to!r}") from e
    own = conn is None
    conn = conn or get_conn()
    try:
        cur = conn.execute("INSERT INTO stockout_marks (asin, marketplace, date_from, date_to, verdict, note, "
                           "open_end, detected) VALUES (?,?,?,?,?,?,?,?)",
                           (asin, mkt, d0, d1, verdict, note or "", 1 if open_end else 0, detected))
        conn.commit()
        return int(cur.lastrowid)
    finally:
        if own:
            conn.close()


def delete_mark(mark_id, conn=None) -> None:
    own = conn is None
    conn = conn or get_conn()
    try:
        conn.execute("DELETE FROM stockout_marks WHERE id = ?", (int(mark_id),))
        conn.commit()
    finally:
        if own:
            conn.close()


def _marks_by_series(marks):
    out = {}
    for m in marks or []:
        if m.get("verdict") not in MARK_VERDICTS:
            continue
        try:                                          # a row with a bad date is skipped, never fatal
            d0 = date.fromisoformat(_iso(m["date_from"])).isoformat()
            d1 = date.fromisoformat(_iso(m["date_to"])).isoformat()
        except (TypeError, ValueError, KeyError):
            continue
        mk = dict(m, asin=str(m["asin"]).strip().upper(), marketplace=_norm_mkt(m["marketplace"]),
                  date_from=d0, date_to=d1, open_end=bool(m.get("open_end")),
                  detected=m.get("detected") if m.get("detected") in ("stock", "unknown") else None)
        if mk["date_from"] > mk["date_to"]:
            mk["date_from"], mk["date_to"] = mk["date_to"], mk["date_from"]
        out.setdefault((mk["asin"], mk["marketplace"]), []).append(mk)
    return out


def _kind(cause):
    """'stock' for a stock-out or rationing, 'unknown' for a drop not put on stock."""
    return "stock" if cause in STOCK_CAUSES else "unknown"


def _mark_to(m, start, end, kind=None):
    """A mark's last day for an event spanning [start, end] that the detector reads as
    kind: an open-ended mark that reaches the event runs on to its end (a drop still going
    on keeps its verdict), but only while the detector reads that drop as it did when the
    mark was made: a stock-out found later inside a drop marked as stock on hand is new
    evidence, and the mark keeps to the days it was made on."""
    if (m.get("open_end") and m["date_from"] <= end and start <= m["date_to"]
            and (m.get("detected") is None or kind is None or m["detected"] == kind)):
        return max(m["date_to"], end)
    return m["date_to"]


def _mark_for(by_series, asin, mkt, start, end, kind=None):
    """The latest mark of this series overlapping [start, end], or None."""
    hit = [m for m in by_series.get((asin, mkt), [])
           if m["date_from"] <= end and start <= _mark_to(m, start, end, kind)]
    return max(hit, key=lambda m: (m.get("id") or 0)) if hit else None


def _pieces_by_mark(e, by_series):
    """[(mark or None, [days_detail rows])]: the event's days grouped into runs that share
    the latest mark covering them. A run shorter than MIN_RUN_DAYS joins its longer
    neighbour, so a mark relabels the days it covers, give or take a day or two."""
    marks = by_series.get((e["asin"], e["marketplace"]), [])
    dd = e.get("days_detail") or []
    kind = _kind(e["cause"])
    if not marks or not dd:
        return [(_mark_for(by_series, e["asin"], e["marketplace"], e["start"], e["end"], kind), dd)]
    runs = []
    for row in dd:
        day = row[0]
        hit = [m for m in marks if m["date_from"] <= day <= _mark_to(m, e["start"], e["end"], kind)]
        mk = max(hit, key=lambda m: (m.get("id") or 0)) if hit else None
        if runs and (runs[-1][0] or {}).get("id") == (mk or {}).get("id"):
            runs[-1][1].append(row)
        else:
            runs.append([mk, [row]])
    while len(runs) > 1:
        k = min(range(len(runs)), key=lambda i: len(runs[i][1]))
        if len(runs[k][1]) >= MIN_RUN_DAYS:
            break
        left = len(runs[k - 1][1]) if k > 0 else -1
        right = len(runs[k + 1][1]) if k + 1 < len(runs) else -1
        j = k - 1 if left >= right else k + 1
        lo, hi = sorted((j, k))
        runs[lo:hi + 1] = [[runs[j][0], runs[lo][1] + runs[hi][1]]]
        i = 1                                          # re-join neighbours that now share a mark
        while i < len(runs):
            if (runs[i - 1][0] or {}).get("id") == (runs[i][0] or {}).get("id"):
                runs[i - 1][1] += runs[i][1]
                del runs[i]
            else:
                i += 1
    return [(mk, rows) for mk, rows in runs]


def _piece(e, rows, last):
    """A copy of event e cut to these days_detail rows: totals, stock days, reports and
    the long-outage remark recomputed for them; a piece followed by another part of the
    same drop did not recover."""
    p = dict(e, days_detail=rows, start=rows[0][0], end=rows[-1][0], days=len(rows))
    ok = [r for r in rows if r[1] is not None]
    exp_u, act_u = sum(r[1] for r in ok), sum(r[2] for r in ok)
    p.update(expected_units=round(exp_u, 1), actual_units=int(round(act_u)),
             lost_units=round(exp_u - act_u, 1), ratio=round(act_u / exp_u, 3) if exp_u > 0 else 1.0)
    i0 = (date.fromisoformat(p["start"]) - date.fromisoformat(e["start"])).days
    codes = (e.get("day_stock") or [])[i0:i0 + len(rows)]
    if codes:
        p["day_stock"] = codes
        p["stock_days"] = _stock_counts(codes)
    lo = (date.fromisoformat(p["start"]) - timedelta(days=28)).isoformat()
    hi = (date.fromisoformat(p["end"]) + timedelta(days=10)).isoformat()
    reps = []
    for r in e.get("stock_reports") or []:
        parts = str(r).split(" ")
        day = parts[1].rstrip(":") if len(parts) > 1 else ""
        if not day or lo <= day <= hi:
            reps.append(r)
    p["stock_reports"] = reps
    if p["days"] <= LONG_OUTAGE_DAYS and e.get("evidence"):
        p["evidence"] = "; ".join(x for x in e["evidence"].split("; ")
                                  if x != "long outage: may be a deliberate phase-out")
    if not last:
        p["ongoing"] = False
        p["recovery"] = "drop goes on"
    return p


def _apply_one(e, mark):
    """Owner verdict on one event (in place on a copy). Returns True when its cause or
    confidence changed."""
    e["owner_mark"] = mark["verdict"] if mark else None
    e["mark_id"] = mark.get("id") if mark else None
    if not mark:
        return False
    if mark["verdict"] == "not_stock":
        if e["cause"] in STOCK_CAUSES:
            e["cause"], e["drop_basis"] = "unknown_drop", "owner"
            e["evidence"] = "Owner: not stock." + (" " + e["evidence"] if e.get("evidence") else "")
            return True
        return False
    changed = False
    if e["cause"] == "unknown_drop":
        e["cause"], e["phase"], e["drop_basis"] = "stockout", None, None
        changed = True
    if e["confidence"] != "high":
        e["confidence"] = "high"
        changed = True
    if changed:
        e["evidence"] = "Owner: stock." + (" " + e["evidence"] if e.get("evidence") else "")
    return changed


def _monthly_from(events):
    acc = {}
    for e in events:
        for day, ex, act in e.get("days_detail") or []:
            if ex is None:
                continue
            key = (day[:7], e["marketplace"], e["cause"])
            acc[key] = acc.get(key, 0.0) + (ex - act)
    return [dict(month=k[0], marketplace=k[1], cause=k[2], lost_units=round(v, 1))
            for k, v in sorted(acc.items())]


def _lost7(rows, end_day):
    """Expected minus sold per day over the 7 days to end_day, from days_detail rows."""
    lo = (date.fromisoformat(end_day) - timedelta(days=7)).isoformat()
    return sum(x - a for d, x, a in rows if x is not None and lo < d <= end_day)


def _now_after_marks(now, old_events, new_events, new_suppressed, by_series, end_day):
    """Keep the "now" list in step with the marks. A row takes its mark from the part of
    its drop still going on; with no drop going on, from a mark on its last 7 days, whose
    'not stock' days then leave its lost-per-day. A stock-caused row the owner marked not
    stock keeps only what the reports say of the stock (out, projected out, short), with
    no loss."""
    def live(evs):
        return {(e["asin"], e["marketplace"]): e for e in evs
                if e.get("ongoing") and e["cause"] in STOCK_CAUSES}
    old_live, new_live = live(old_events), live(new_events)
    going = {(e["asin"], e["marketplace"]): e for e in list(new_events) + list(new_suppressed)
             if e.get("ongoing")}
    marked_not = {}                              # days the owner marked not stock, per series
    for e in list(new_events) + list(new_suppressed):
        if e.get("owner_mark") == "not_stock":
            marked_not.setdefault((e["asin"], e["marketplace"]), []).extend(e.get("days_detail") or [])
    win_lo = (date.fromisoformat(end_day) - timedelta(days=6)).isoformat() if end_day else None
    rows, have = [], set()
    for r in now:
        r = dict(r)
        key = (r["asin"], r["marketplace"])
        have.add(key)
        ev = new_live.get(key)
        if r["status"] in STOCK_CAUSES and key in old_live and ev is None:
            if r.get("stock_state") not in _NOW_STATUS:      # owner: not stock, stock not short
                continue
            r.update(status=_NOW_STATUS[r["stock_state"]], since=None, lost_so_far=0.0,
                     lost_per_day_7d=0.0, confidence=None)
        elif ev is not None and r["status"] != "long_out_no_estimate":
            cut = key not in old_live or old_live[key]["start"] != ev["start"]
            r.update(status=ev["cause"], since=ev["start"], lost_so_far=ev["lost_units"],
                     confidence=ev["confidence"])
            if cut and end_day:
                r["lost_per_day_7d"] = round(max(_lost7(ev.get("days_detail") or [], end_day), 0) / 7, 1)
        piece = going.get(key)
        if piece is not None:
            r["owner_mark"], r["mark_id"] = piece.get("owner_mark"), piece.get("mark_id")
        else:
            mk = _mark_for(by_series, key[0], key[1], win_lo, end_day) if end_day else None
            r["owner_mark"] = mk["verdict"] if mk else None
            r["mark_id"] = mk.get("id") if mk else None
            if end_day and key in marked_not and float(r.get("lost_per_day_7d") or 0) > 0:
                gone = _lost7(marked_not[key], end_day)
                r["lost_per_day_7d"] = round(max(float(r["lost_per_day_7d"]) * 7 - gone, 0) / 7, 1)
        rows.append(r)
    for key, ev in new_live.items():                          # became live through a 'stock' mark
        if key in have or not end_day:
            continue
        last7 = [d for d in ev.get("days_detail") or []
                 if d[1] is not None and d[0] > (date.fromisoformat(end_day) - timedelta(days=7)).isoformat()]
        if not last7:
            continue
        e_now = sum(d[1] for d in last7) / len(last7)
        if e_now < NOW_MIN_EXPECTED_PER_DAY:
            continue
        lost7 = sum(d[1] - d[2] for d in last7)
        rows.append(dict(asin=ev["asin"], name=ev.get("name", ""), marketplace=ev["marketplace"],
                         status=ev["cause"], since=ev["start"], lost_so_far=ev["lost_units"],
                         lost_per_day_7d=round(max(lost7, 0) / 7, 1), expected_per_day=round(e_now, 1),
                         stock_now_low=None, cover_days=None, last_report=None, stock_state=None,
                         confidence=ev["confidence"], owner_mark=ev.get("owner_mark"),
                         mark_id=ev.get("mark_id")))
    rows.sort(key=lambda r: -(r["lost_per_day_7d"] or 0))
    return rows


def apply_marks(result, marks):
    """The detector's result with the owner's marks applied (pure: returns a new dict).

    A mark relabels the days it covers of the events (and suppressed rows) of the same
    asin + marketplace: an event partly covered is cut into pieces, each with the latest
    mark covering its days (pieces under MIN_RUN_DAYS join a neighbour). Each piece gets
    owner_mark = the verdict and mark_id, or None. 'not_stock' turns a stockout /
    rationing into unknown_drop (confidence kept, evidence prefixed "Owner: not
    stock."). 'stock' turns an unknown_drop into a stockout and makes the confidence
    high; a suppressed piece it covers moves into events. monthly and now follow."""
    by = _marks_by_series(marks)
    out = dict(result)
    changed = False
    events, suppressed = [], []
    for key in ("events", "suppressed"):
        for e in result.get(key, []):
            pieces = _pieces_by_mark(e, by)
            for k, (mark, rows) in enumerate(pieces):
                e2 = _piece(e, rows, k == len(pieces) - 1) if len(pieces) > 1 else dict(e)
                changed |= len(pieces) > 1
                old = e2["cause"]
                e2["detected_cause"] = old
                _apply_one(e2, mark)
                changed |= e2["cause"] != old
                if key == "suppressed" and mark and mark["verdict"] == "stock":
                    e2.pop("suppressed_reason", None)
                    events.append(e2)
                    changed = True
                else:
                    (events if key == "events" else suppressed).append(e2)
    events.sort(key=lambda e: (e["start"], e["asin"], e["marketplace"]))
    out["events"], out["suppressed"] = events, suppressed
    if changed:
        out["monthly"] = _monthly_from(events)
    end_day = (result.get("meta") or {}).get("data_to")
    out["now"] = _now_after_marks(result.get("now", []), result.get("events", []), events,
                                  suppressed, by, end_day)
    return out


# ══════════════════════════════ helpers for other screens ══════════════════════════════
def _keep(e, causes, min_conf):
    return e["cause"] in causes and (min_conf is None or
                                     CONF_RANK.get(e["confidence"], -1) >= CONF_RANK[min_conf])


def stock_day_map(res, causes=STOCK_CAUSES, min_conf="medium") -> dict:
    """{(asin, marketplace): {day_iso: event}} for the days inside events of these causes
    at or above min_conf (high > medium > low; None = any). Where two events share a day
    the more confident one wins."""
    out = {}
    for e in res.get("events", []):
        if not _keep(e, causes, min_conf):
            continue
        per = out.setdefault((e["asin"], e["marketplace"]), {})
        d, end = date.fromisoformat(e["start"]), date.fromisoformat(e["end"])
        while d <= end:
            k = d.isoformat()
            if k not in per or CONF_RANK.get(e["confidence"], -1) > CONF_RANK.get(per[k]["confidence"], -1):
                per[k] = e
            d += timedelta(days=1)
    return out


def lost_between(res, asin, marketplaces, start_iso, end_iso, causes=STOCK_CAUSES,
                 min_conf="medium") -> float:
    """Units lost by one ASIN in these marketplaces on days in [start_iso, end_iso]:
    the sum of expected - actual over the days_detail of matching events (unclipped, as
    an event's own lost_units and monthly: a day above expectation offsets a day below)."""
    if isinstance(marketplaces, str):
        marketplaces = [marketplaces]
    mkts = {_norm_mkt(m) for m in marketplaces}
    a = str(asin or "").strip().upper()
    lo, hi = _iso(start_iso), _iso(end_iso)
    total = 0.0
    for e in res.get("events", []):
        if e["asin"] != a or e["marketplace"] not in mkts or not _keep(e, causes, min_conf):
            continue
        if e["end"] < lo or e["start"] > hi:
            continue
        for day, ex, act in e.get("days_detail") or []:
            if ex is not None and lo <= day <= hi:
                total += ex - act
    return round(total, 2)


# ══════════════════════════════ cached entry point ══════════════════════════════
def _md5(rows) -> str:
    h = hashlib.md5()
    for r in rows:
        h.update(repr(tuple(r)).encode())
    return h.hexdigest()


def _orders_fp(conn) -> tuple | None:
    """Change token for the orders of the marketplaces detect() models: in-place edits
    are caught by sums and checksums, not only by new row ids (a re-imported order whose
    day moved, UTC -> local day, or whose marketplace was healed)."""
    mk_all = tuple(SERVING) + tuple(MARKET_ALIASES) + UK_POOL_ALSO_SERVES
    ph = ",".join("?" * len(mk_all))
    try:
        return tuple(conn.execute(
            "SELECT COUNT(*), COALESCE(MAX(rowid),0), COALESCE(SUM(quantity),0), "
            "COALESCE(SUM(order_status='Cancelled'),0), ROUND(COALESCE(SUM(item_price),0),2), "
            "ROUND(TOTAL(julianday(substr(order_date,1,10)) * quantity),2), "
            "ROUND(TOTAL(julianday(substr(order_date,1,10))),2), "
            "TOTAL(unicode(substr(marketplace,-1)) * quantity), "
            "TOTAL(unicode(substr(UPPER(asin),-1)) * quantity) "
            f"FROM orders WHERE marketplace IN ({ph})", mk_all).fetchone())
    except sqlite3.Error:
        return None


def _stockouts_data_fp(conn=None, orders=None) -> tuple:
    """Change token for what detect() reads: the orders of the marketplaces it models,
    the FBA_US / FBA_CA / FBA_UK reports, notes, themes and names. In-place edits are
    caught by sums and hashes, not only by new row ids: a re-imported order whose day
    moved (UTC -> local day) or whose marketplace was healed changes the date and
    marketplace checksums. No date in it: detection depends on the data only."""
    own = conn is None
    conn = conn or get_conn()

    def one(sql, params=()):
        try:
            return tuple(conn.execute(sql, params).fetchone())
        except sqlite3.Error:
            return None

    def hashed(sql):
        try:
            return _md5(conn.execute(sql).fetchall())
        except sqlite3.Error:
            return None
    try:
        return (
            orders if orders is not None else _orders_fp(conn),
            one("SELECT COUNT(*), COALESCE(MAX(id),0), COALESCE(SUM(units_available),0), "
                "COALESCE(SUM(units_inbound),0), COALESCE(SUM(units_reserved),0), MAX(snapshot_date), "
                "ROUND(TOTAL(julianday(snapshot_date) * units_available),2), "
                "TOTAL(unicode(substr(UPPER(asin),-1)) * units_available) "
                "FROM inventory_snapshots WHERE location IN ('FBA_US','FBA_CA','FBA_UK')"),
            one("SELECT COUNT(*), COALESCE(MAX(id),0), COALESCE(SUM(LENGTH(notes)),0) FROM change_log"),
            hashed("SELECT id, log_date, asin, marketplace, change_type, notes FROM change_log ORDER BY id"),
            hashed("SELECT id, name FROM themes ORDER BY id"),
            hashed("SELECT theme_id, asin FROM theme_skus ORDER BY theme_id, asin"),
            hashed("SELECT asin, name FROM products_catalog ORDER BY asin, name"),
        )
    finally:
        if own:
            conn.close()


import streamlit as st  # noqa: E402  (only the cached wrapper below needs it)


@st.cache_data(show_spinner="Finding stock-outs…", max_entries=4)
def stockouts_cached(fp: tuple) -> dict:
    """detect() on the live DB for this data fingerprint (marks not applied). Read-only."""
    conn = get_conn()
    try:
        inputs = load_inputs(conn)
    finally:
        conn.close()
    return detect(inputs)


_FP_MEMO = {}
ORDERS_FP_TTL_SEC = 30          # the orders part of the fingerprint scans the whole table


def get_stockouts() -> dict:
    """The page's result: cached detection with the owner's marks applied. Marks are
    applied after the cache, so adding or deleting one never re-runs detection. The
    orders part of the data fingerprint scans the whole orders table (a few hundred ms
    on the server), so it is reused for ORDERS_FP_TTL_SEC: an orders import reaches the
    stock-out marks within that; reports, notes and names are checked on every call."""
    conn = get_conn()
    try:
        now = time.monotonic()
        hit = _FP_MEMO.get("orders")
        if hit is None or now - hit[0] > ORDERS_FP_TTL_SEC:
            hit = (now, _orders_fp(conn))
            _FP_MEMO["orders"] = hit
        fp = _stockouts_data_fp(conn, orders=hit[1])
        marks = get_marks(conn)
    finally:
        conn.close()
    return apply_marks(stockouts_cached(fp), marks)
