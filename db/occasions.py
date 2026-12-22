"""
db/occasions.py — Occasion Runway for a gift business.

Gift mugs live and die by occasions. This maps every catalog ASIN to the
occasions it sells for (auto-inferred from the product name), computes the next
date of each occasion **per market** (Mother's Day is March in the UK, May in
the US/EU, May 10 in Mexico…), and tells you — for each upcoming occasion —
which products will run short and the latest date to reorder from the factory.

Read-only; derives everything from products_catalog + orders + the stock the
Cash forecast counts (cashflow_module.get_inventory_value_basis). No schema
changes.
"""
from __future__ import annotations

import datetime as _dt
from .database import get_conn

# ── Date helpers ───────────────────────────────────────────────────────────────
def _easter(year: int) -> _dt.date:
    a = year % 19; b = year // 100; c = year % 100
    d = b // 4; e = b % 4; f = (b + 8) // 25; g = (b - f + 1) // 3
    h = (19 * a + b - d - g + 15) % 30; i = c // 4; k = c % 4
    l = (32 + 2 * e + 2 * i - h - k) % 7; m = (a + 11 * h + 22 * l) // 451
    month = (h + l - 7 * m + 114) // 31
    day = ((h + l - 7 * m + 114) % 31) + 1
    return _dt.date(year, month, day)


def _nth_weekday(year: int, month: int, weekday: int, n: int) -> _dt.date:
    """weekday: Mon=0 … Sun=6. n=1 → first such weekday of the month."""
    first = _dt.date(year, month, 1)
    offset = (weekday - first.weekday()) % 7
    return first + _dt.timedelta(days=offset + 7 * (n - 1))


def _last_weekday(year: int, month: int, weekday: int) -> _dt.date:
    nxt = _dt.date(year + 1, 1, 1) if month == 12 else _dt.date(year, month + 1, 1)
    last = nxt - _dt.timedelta(days=1)
    return last - _dt.timedelta(days=(last.weekday() - weekday) % 7)


# ── Marketplace → region ────────────────────────────────────────────────────────
_MP_REGION = {
    "amazon.com": "US", "amazon.ca": "CA", "amazon.co.uk": "UK", "amazon.com.au": "AU",
    "amazon.de": "DE", "amazon.fr": "FR", "amazon.es": "ES", "amazon.it": "IT",
    "amazon.nl": "NL", "amazon.com.mx": "MX", "amazon.se": "SE", "amazon.pl": "PL",
    "amazon.com.br": "BR", "amazon.ie": "IE", "amazon.be": "BE",
    # short codes (orders/inventory may store either)
    "US": "US", "CA": "CA", "UK": "UK", "AU": "AU", "DE": "DE", "FR": "FR",
    "ES": "ES", "IT": "IT", "NL": "NL", "MX": "MX", "SE": "SE", "PL": "PL",
}
_REGION_FLAG = {
    "US": "🇺🇸", "CA": "🇨🇦", "UK": "🇬🇧", "AU": "🇦🇺", "DE": "🇩🇪", "FR": "🇫🇷",
    "ES": "🇪🇸", "IT": "🇮🇹", "NL": "🇳🇱", "MX": "🇲🇽", "SE": "🇸🇪", "PL": "🇵🇱",
    "BR": "🇧🇷", "IE": "🇮🇪", "BE": "🇧🇪",
}


# Market groups for occasions that aren't worldwide.
_EN_MARKETS = {"US", "CA", "UK", "AU"}          # US-style "national days" resonate here
_DIASPORA   = {"US", "CA", "UK", "AU"}          # Indian-diaspora gifting markets

# Lunar / movable cultural dates have NO reliable formula — keep a small table and
# EXTEND IT YEARLY. Unknown years return None (no false date is ever shown).
# ⚠️ Verify these against a current Hindu calendar before relying on them.
_LUNAR = {
    "raksha_bandhan": {2025: "2025-08-09", 2026: "2026-08-28", 2027: "2027-08-26"},
    "bhai_dooj":      {2025: "2025-10-23", 2026: "2026-11-11", 2027: "2027-10-31"},
    "diwali":         {2025: "2025-10-20", 2026: "2026-11-08", 2027: "2027-10-29"},
}
def _lunar(name: str, year: int):
    s = _LUNAR.get(name, {}).get(year)
    return _dt.date.fromisoformat(s) if s else None


# ── Per-region occasion dates for a given year (return None = not in this market) ─
def _mothers_day(year, region):
    if region in ("UK", "IE"):  return _easter(year) - _dt.timedelta(days=21)  # Mothering Sun
    if region == "MX":          return _dt.date(year, 5, 10)
    if region == "ES":          return _nth_weekday(year, 5, 6, 1)             # 1st Sun May
    if region in ("FR", "SE"):  return _last_weekday(year, 5, 6)              # last Sun May
    return _nth_weekday(year, 5, 6, 2)                                         # 2nd Sun May

def _fathers_day(year, region):
    if region == "DE":          return _easter(year) + _dt.timedelta(days=39)  # Ascension
    if region in ("ES", "IT"):  return _dt.date(year, 3, 19)
    if region == "AU":          return _nth_weekday(year, 9, 6, 1)            # 1st Sun Sep
    if region == "SE":          return _nth_weekday(year, 11, 6, 2)           # 2nd Sun Nov
    return _nth_weekday(year, 6, 6, 3)                                         # 3rd Sun Jun

def _grandparents_day(year, region):
    if region == "US":          return _nth_weekday(year, 9, 0, 1) + _dt.timedelta(days=6)
    if region == "UK":          return _nth_weekday(year, 10, 6, 1)           # 1st Sun Oct
    if region == "ES":          return _dt.date(year, 7, 26)                  # Día de los Abuelos
    if region == "MX":          return _dt.date(year, 8, 28)                  # Día del Abuelo
    if region == "IT":          return _dt.date(year, 10, 2)                  # Festa dei nonni
    return None

def _valentines(year, region):  return _dt.date(year, 2, 14)
def _christmas(year, region):   return _dt.date(year, 12, 25)
def _galentines(year, region):  return _dt.date(year, 2, 13) if region in _EN_MARKETS else None
def _sweetest_day(year, region): return _nth_weekday(year, 10, 5, 3) if region in ("US", "CA") else None  # 3rd Sat Oct

# US "national days" — fire for English-language markets only
def _siblings_day(year, region): return _dt.date(year, 4, 10)  if region in _EN_MARKETS else None
def _sisters_day(year, region):  return _nth_weekday(year, 8, 6, 1) if region in _EN_MARKETS else None  # 1st Sun Aug
def _brothers_day(year, region): return _dt.date(year, 5, 24) if region in _EN_MARKETS else None
def _friends_day(year, region):  return _dt.date(year, 6, 8)  if region in _EN_MARKETS else None  # Best Friends
def _bosss_day(year, region):    return _dt.date(year, 10, 16) if region in _EN_MARKETS else None
def _nurses_day(year, region):   return _dt.date(year, 5, 6)  if region in _EN_MARKETS else None
def _teacher_day(year, region):
    # US Teacher Appreciation Day = Tuesday of the first full week of May
    return (_nth_weekday(year, 5, 6, 1) + _dt.timedelta(days=2)) if region in _EN_MARKETS else None

# Spanish / Latino
def _three_kings(year, region):  return _dt.date(year, 1, 6) if region in ("ES", "MX") else None
def _compadres(year, region):
    # Mexican Jueves de Compadres ≈ 2nd Thursday before Ash Wednesday (Easter−59).
    # ⚠️ Tradition/date varies by region — confirm locally.
    return (_easter(year) - _dt.timedelta(days=59)) if region == "MX" else None

# Indian diaspora (lunar — from table)
def _rakhi(year, region):     return _lunar("raksha_bandhan", year) if region in _DIASPORA else None
def _bhai_dooj(year, region): return _lunar("bhai_dooj", year)      if region in _DIASPORA else None
def _diwali(year, region):    return _lunar("diwali", year)         if region in _DIASPORA else None


# occasion key → (display label, date function(year, region))
OCCASIONS = {
    "three_kings":      ("👑 Three Kings (Reyes)",     _three_kings),
    "galentines":       ("💞 Galentine's Day",          _galentines),
    "valentines":       ("💘 Valentine's Day",          _valentines),
    "sweetest_day":     ("🍫 Sweetest Day",             _sweetest_day),
    "siblings_day":     ("👫 Siblings Day",             _siblings_day),
    "compadres":        ("🤝 Compadres & Comadres",     _compadres),
    "mothers_day":      ("💐 Mother's Day",             _mothers_day),
    "teacher_day":      ("🍎 Teacher Appreciation",     _teacher_day),
    "nurses_day":       ("🩺 Nurses Day",               _nurses_day),
    "brothers_day":     ("👬 Brothers Day",             _brothers_day),
    "fathers_day":      ("👔 Father's Day",             _fathers_day),
    "friends_day":      ("🫶 Best Friends Day",         _friends_day),
    "grandparents_day": ("👵 Grandparents Day",         _grandparents_day),
    "sisters_day":      ("👭 Sisters Day",              _sisters_day),
    "raksha_bandhan":   ("🪢 Raksha Bandhan (Rakhi)",   _rakhi),
    "bhai_dooj":        ("🪔 Bhai Dooj",                _bhai_dooj),
    "bosss_day":        ("💼 Boss's Day",               _bosss_day),
    "diwali":           ("🪔 Diwali",                   _diwali),
    "christmas":        ("🎄 Christmas",                _christmas),
}

# Product-name keyword → occasions it serves.
# Occasions with NO keywords here = universal gift days (apply to every product):
#   christmas, three_kings, diwali.
_THEME_KEYWORDS = {
    "mothers_day":  ["mom", "mommy", "mother", "mum", "grandma", "grandmother",
                     "nana", "abuela", "abuelita", "wife", "wifey", "mrs",
                     "madrina", "mamá", "mama"],
    "fathers_day":  ["dad", "daddy", "father", "grandpa", "grandfather", "papa",
                     "abuelo", "abuelito", "husband", "hubby", "uncle",
                     "padrino", "grandad", "grandparents"],
    "valentines":   ["husband", "wife", "mr & mrs", "mr&mrs", "mr right",
                     "mrs always", "couple", "hubby", "wifey", "anniversary",
                     "love", "boyfriend", "girlfriend", "mr mrs"],
    "sweetest_day": ["husband", "wife", "mr & mrs", "mr&mrs", "mr right",
                     "mrs always", "couple", "hubby", "wifey", "anniversary",
                     "love", "boyfriend", "girlfriend", "mr mrs"],
    "galentines":   ["sister", "bestie", "best friend", "bff", "friend",
                     "galentine", "wife", "wifey", "soul sister", "bonus sister"],
    "grandparents_day": ["grandma", "grandpa", "grandparents", "grandmother",
                         "grandfather", "abuela", "abuelo", "nana", "grandad"],
    "siblings_day": ["sister", "brother", "sibling", "big sister", "little sister",
                     "big brother", "crazy sister", "best sister", "best brother"],
    "sisters_day":  ["sister", "big sister", "little sister", "crazy sister",
                     "best sister", "bonus sister"],
    "brothers_day": ["brother", "big brother", "best brother", "bonus brother"],
    "friends_day":  ["friend", "bestie", "best friend", "bff", "bonus"],
    "bosss_day":    ["boss"],
    "teacher_day":  ["teacher", "mentor", "professor", "tutor"],
    "nurses_day":   ["nurse"],
    "compadres":    ["padrino", "madrina", "compadre", "comadre", "abuela", "abuelo"],
    "raksha_bandhan": ["sister", "brother", "sibling", "rakhi", "bhai", "behen"],
    "bhai_dooj":    ["brother", "sister", "bhai", "sibling"],
}

# Universal gift days = occasions with no keyword filter.
_UNIVERSAL = {k for k in OCCASIONS if k not in _THEME_KEYWORDS}


def tag_occasions(name: str) -> set:
    """Return the set of occasion keys a product name serves.

    Universal gift days (Christmas, Three Kings, Diwali) apply to every product;
    the rest are matched on name keywords.
    """
    low = (name or "").lower()
    keys = set(_UNIVERSAL)
    for occ, words in _THEME_KEYWORDS.items():
        if any(w in low for w in words):
            keys.add(occ)
    return keys


def get_upcoming_occasions(regions: list, horizon_days: int = 210,
                           from_date: _dt.date = None) -> list[dict]:
    """Upcoming occasions across the given regions, grouped by (occasion, date)."""
    today = from_date or _dt.date.today()
    horizon = today + _dt.timedelta(days=horizon_days)
    grouped = {}   # (occ_key, date) -> set(regions)
    for region in regions:
        for occ_key, (label, fn) in OCCASIONS.items():
            for yr in (today.year, today.year + 1):
                try:
                    d = fn(yr, region)
                except Exception:
                    d = None
                if d and today <= d <= horizon:
                    grouped.setdefault((occ_key, d), set()).add(region)
                    break   # earliest upcoming instance per region
    out = []
    for (occ_key, d), regs in grouped.items():
        label, _ = OCCASIONS[occ_key]
        out.append({
            "occasion": occ_key, "label": label, "date": d,
            "days_away": (d - today).days,
            "regions": sorted(regs),
        })
    return sorted(out, key=lambda r: r["date"])


# ── Stock + sales for the runway ────────────────────────────────────────────────
def stock_now(basis: dict, lookback_days: int = 30, conn=None, today=None) -> dict:
    """The reports' stock (basis = get_inventory_value_basis) brought up to
    today, the way the Cash forecast takes sales off it:

    • each marketplace whose FBA report is counted (US, CA, UK) draws stock
      down from its report's day, that day included, to the day its orders are
      imported to; the days after that, up to today, at its recent pace — and
      that last day, partial when before today, at least at that pace;
      Canada orders of products whose Canada row repeats US stock (Remote
      Fulfillment) ship from FBA US: they go by the FBA US report (counted or
      not), also when FBA CA is left out (cashflow_module.CA_FROM_US);
    • other marketplaces and channels are not taken off — no counted location
      holds their stock;
    • what an ASIN sells beyond its reported units comes off its drafts (they
      must have arrived), never below 0.

    "drafts" here = the shipments not in the reports yet that the Cash forecast
    counts: drafts and shipments on the way (basis["incoming_units_by_asin"]).

    Pace = units ordered per day (any status but Cancelled), all channels: each
    counted marketplace over the `lookback_days` full days before the day its
    orders are imported to (so one late file only stales its own share), other
    channels over the days before the latest of those (today if none).

    today: the day to bring the stock to (default today); a later day is a
    projection — the days after the last imported one at the recent pace.

    Returns {onhand, drafts, daily} by ASIN, sold_by_key {key: {asin: units}}
    (what came off, by starts key), pace {asin: {marketplace: units/day}}, plus starts / imported_to /
    est_days (days estimated, by marketplace) / left_out / no_orders (counted
    marketplaces with no orders imported) / ca_from_us (the day Canada orders
    of copies count from, else None) for notes.
    """
    from .cashflow_module import (sales_starts, orders_imported_to, _SOLD_SQL,
                                  copy_sales_from_us, sales_key, sales_market, CA_FROM_US)
    own = conn is None
    conn = conn or get_conn()
    today = today or _dt.date.today()
    try:
        # Canada orders of copies of US stock: under CA_FROM_US, from FBA US's date
        starts, left_out = sales_starts(basis, today)
        _, copies = copy_sales_from_us(basis, today)
        imported_to = orders_imported_to(conn, {sales_market(k) for k in starts})
        ends_mkt = {m: min(_dt.date.fromisoformat(d[:10]), today) for m, d in imported_to.items()}
        ends = {k: ends_mkt[sales_market(k)] for k in starts if sales_market(k) in ends_mkt}
        # Each window ends before its last imported day (that day may be partial)
        # (from the marketplaces with a counted report: amazon.ca imported for
        # copies alone must not move other channels' window)
        _counted = [ends_mkt[m] for m in ends_mkt if m in starts]
        other_end = max(_counted) if _counted else (max(ends_mkt.values()) if ends_mkt else today)
        span = _dt.timedelta(days=lookback_days)
        units_in: dict[str, dict[str, float]] = {}
        for mkt, asin, day, u in conn.execute(
                f"SELECT marketplace, UPPER(asin), substr(order_date,1,10), SUM(quantity) "
                f"FROM orders WHERE substr(order_date,1,10) >= ? "
                f"AND substr(order_date,1,10) < ? AND {_SOLD_SQL} GROUP BY 1, 2, 3",
                ((min([other_end, *ends_mkt.values()]) - span).isoformat(),
                 max([other_end, *ends_mkt.values()]).isoformat())).fetchall():
            end = ends_mkt.get(mkt, other_end)
            if (end - span).isoformat() <= day < end.isoformat():
                by_mkt = units_in.setdefault(asin, {})
                by_mkt[mkt] = by_mkt.get(mkt, 0) + (u or 0)
        pace = {asin: {m: float(u) / lookback_days for m, u in by_mkt.items()}
                for asin, by_mkt in units_in.items()}

        out: dict[str, float] = {}
        by_key: dict[str, dict[str, float]] = {}     # the same, by starts key
        est_days: dict[str, int] = {}
        for key, start in starts.items():
            mkt = sales_market(key)
            if key in ends and ends[key] >= start:
                for asin, u in conn.execute(
                        f"SELECT UPPER(asin), SUM(quantity) FROM orders WHERE marketplace = ? "
                        f"AND substr(order_date,1,10) >= ? AND substr(order_date,1,10) <= ? "
                        f"AND {_SOLD_SQL} GROUP BY 1",
                        (mkt, start.isoformat(), ends[key].isoformat())).fetchall():
                    if sales_key(mkt, asin, copies) == key:
                        out[asin] = out.get(asin, 0) + float(u or 0)
                        by_key.setdefault(key, {})[asin] = \
                            by_key.get(key, {}).get(asin, 0) + float(u or 0)
            # Days not imported, up to today: after the last imported day, or
            # from the report day itself when orders stop before it
            last = ends.get(key)
            gap = ((today - last).days if (last is not None and last >= start)
                   else (today - start).days + 1)
            if gap > 0:
                est_days[mkt] = max(est_days.get(mkt, 0), gap)
                for asin, by_mkt in pace.items():
                    if by_mkt.get(mkt) and sales_key(mkt, asin, copies) == key:
                        out[asin] = out.get(asin, 0) + by_mkt[mkt] * gap
                        by_key.setdefault(key, {})[asin] = \
                            by_key.get(key, {}).get(asin, 0) + by_mkt[mkt] * gap
            # The last imported day, before today, is partial (imported during
            # it): its orders so far count, topped up to the recent pace.
            if last is not None and start <= last < today:
                day_u: dict[str, float] = {}
                for asin, u in conn.execute(
                        f"SELECT UPPER(asin), SUM(quantity) FROM orders WHERE marketplace = ? "
                        f"AND substr(order_date,1,10) = ? AND {_SOLD_SQL} GROUP BY 1",
                        (mkt, last.isoformat())).fetchall():
                    day_u[asin] = float(u or 0)
                for asin, by_mkt in pace.items():
                    if by_mkt.get(mkt) and sales_key(mkt, asin, copies) == key:
                        top = by_mkt[mkt] - day_u.get(asin, 0)
                        if top > 0:
                            out[asin] = out.get(asin, 0) + top
                            by_key.setdefault(key, {})[asin] = \
                                by_key.get(key, {}).get(asin, 0) + top
    finally:
        if own:
            conn.close()

    onhand, drafts = {}, {}
    units, drafted = basis["units_by_asin"], basis["incoming_units_by_asin"]
    for asin in set(units) | set(drafted):
        r, d, o = units.get(asin, 0), drafted.get(asin, 0), out.get(asin, 0)
        onhand[asin] = int(round(max(0.0, r - o)))
        drafts[asin] = int(round(max(0.0, r + d - o))) - onhand[asin]
    return {
        "onhand": onhand, "drafts": drafts,
        # what came off, by starts key (CA_FROM_US = Canada orders of copies),
        # and the pace: {asin: {marketplace: units/day}}, all channels
        "sold_by_key": by_key, "pace": pace,
        "daily": {asin: sum(v.values()) for asin, v in pace.items()},
        # by marketplace (CA_FROM_US is drawn from the report it sells from too)
        "starts": {m: d.isoformat() for m, d in starts.items() if m != CA_FROM_US},
        "ca_from_us": starts[CA_FROM_US].isoformat() if CA_FROM_US in starts else None,
        "imported_to": {m: d.isoformat() for m, d in ends_mkt.items()},
        "est_days": est_days, "left_out": left_out,
        "no_orders": sorted({sales_market(m) for m in starts if m not in ends}),
    }


# Stock that never sells on Amazon (Walmart's WFS): part of the stock value,
# but no cover for Amazon sales — and Walmart's own sales aren't imported.
NOT_FOR_AMAZON = ("WFS_US",)


def amazon_basis(basis: dict) -> dict:
    """basis with NOT_FOR_AMAZON locations' units taken out of units_by_asin:
    the stock that can cover Amazon sales (the runway's). The basis itself is
    left as it is."""
    off = [basis.get("units_by_location", {}).get(loc) for loc in NOT_FOR_AMAZON]
    off = [o for o in off if o]
    if not off:
        return basis
    units = dict(basis["units_by_asin"])
    for by_asin in off:
        for a, u in by_asin.items():
            left = units.get(a, 0) - u
            if left > 0:
                units[a] = left
            else:
                units.pop(a, None)
    return {**basis, "units_by_asin": units}


def stock_value_now(basis: dict, conn=None, lookback_days: int = 30) -> dict:
    """The Cash forecast's stock value brought up to today the way stock_now
    brings the units (what sold since each report's day; the days not imported
    yet at the recent pace), at the same unit cost: {value, onhand, incoming,
    now} — now = the stock_now result, for its notes."""
    from db.productions import get_unified_unit_cost_map
    now = stock_now(basis, lookback_days, conn=conn)
    cost = get_unified_unit_cost_map()

    def uc(a) -> float:
        return float(cost.get(str(a).upper(), 0) or 0)

    onhand = sum(u * uc(a) for a, u in now["onhand"].items())
    incoming = sum(u * uc(a) for a, u in now["drafts"].items())
    return {"value": onhand + incoming, "onhand": onhand, "incoming": incoming, "now": now}


def build_occasion_runway(lead_days: int = 130, horizon_days: int = 210,
                          sales_lookback: int = 30, basis: dict | None = None,
                          now: dict | None = None) -> list[dict]:
    """For each upcoming occasion, list themed products with stock/reorder status.

    Stock is what the Cash forecast counts (basis = get_inventory_value_basis):
    each location at its own latest report, manual locations at each ASIN's
    latest entry, stale reports and Canada's Remote Fulfillment mirrors of US
    stock left out, and Walmart's WFS stock too (amazon_basis) — brought up to
    today by stock_now() (now). Pass basis and now in to show their notes next
    to the runway (now from stock_now(amazon_basis(basis), …)).

    Cover counts drafts too, but drafts have no arrival date: a product whose
    on-hand stock runs out before the occasion while its drafts would cover it
    is not 🔴 but 'short_unless_drafts' (🚚); 'drafts_needed_by' = the day its
    on-hand stock runs out (today when there is none). A product with nothing
    on hand and no drafts is 🔴 out now; with drafts it shows no cover, as its
    recent pace reflects the stockout.

    Each occasion dict: occasion, label, date, days_away, regions, order_by,
    order_status (overdue|soon|ok), n_short, n_unless_drafts, items: [ {asin,
    name, onhand (now), drafts, stock (onhand + drafts), daily, cover_days,
    stockout_date, short_for_occasion, short_unless_drafts, drafts_needed_by} ]
    sorted by risk.
    """
    conn = get_conn()
    today = _dt.date.today()

    # Markets we actually sell in (from orders)
    try:
        mkts = [r[0] for r in conn.execute(
            "SELECT DISTINCT marketplace FROM orders WHERE marketplace IS NOT NULL"
        ).fetchall()]
    except Exception:
        mkts = []
    regions = sorted({_MP_REGION.get(m, None) for m in mkts} - {None}) or ["US"]

    products = conn.execute(
        "SELECT UPPER(asin), name FROM products_catalog WHERE asin IS NOT NULL AND asin!=''"
    ).fetchall()
    try:
        if basis is None:
            from .cashflow_module import get_inventory_value_basis
            basis = get_inventory_value_basis(conn)
        if not basis.get("snapshot_date"):
            return []                       # no FBA / AWD / 3PL report to date stock by
        if now is None:
            now = stock_now(amazon_basis(basis), sales_lookback, conn)
    finally:
        conn.close()
    onhand, drafts, daily = now["onhand"], now["drafts"], now["daily"]

    # Pre-tag products
    tagged = []   # (asin, name, occasion_keys)
    for asin, name in products:
        tagged.append((asin, name, tag_occasions(name)))

    occasions = get_upcoming_occasions(regions, horizon_days, today)

    out = []
    for occ in occasions:
        order_by = occ["date"] - _dt.timedelta(days=lead_days)
        days_to_order = (order_by - today).days
        if days_to_order <= 0:
            order_status = "overdue"
        elif days_to_order <= 30:
            order_status = "soon"
        else:
            order_status = "ok"

        items = []
        for asin, name, keys in tagged:
            if occ["occasion"] not in keys:
                continue
            oh = onhand.get(asin, 0)
            dr = drafts.get(asin, 0)
            stock = oh + dr
            ds = daily.get(asin, 0.0)
            # only surface products that are live (have stock or velocity)
            if stock == 0 and ds == 0:
                continue
            # Nothing on hand: out now, or — with drafts coming — no cover to
            # project, since its recent pace reflects the stockout itself
            if oh == 0:
                cover = 0.0 if dr == 0 else None
            else:
                cover = (stock / ds) if ds > 0 else None
            stockout = (today + _dt.timedelta(days=int(cover))) if cover is not None else None
            short = (oh == 0 and dr == 0) or bool(stockout and stockout < occ["date"])
            # The day the stock on hand runs out; the drafts must land by then
            oh_out = (today if oh == 0 else
                      today + _dt.timedelta(days=int(oh / ds)) if ds > 0 else None)
            needed = bool(dr > 0 and oh_out and (oh == 0 or oh_out < occ["date"]))
            unless = needed and not short
            items.append({
                "asin": asin, "name": name, "onhand": oh, "drafts": dr, "stock": stock,
                "daily": round(ds, 2),
                "cover_days": int(cover) if cover is not None else None,
                "stockout_date": stockout.isoformat() if stockout else None,
                "short_for_occasion": short,
                "short_unless_drafts": unless,
                "drafts_needed_by": oh_out.isoformat() if needed else None,
            })
        # risk sort: short first, then short unless drafts (soonest needed
        # first), then lowest cover, then highest velocity
        items.sort(key=lambda it: (
            not it["short_for_occasion"],
            not it["short_unless_drafts"],
            (it["drafts_needed_by"] or "") if it["short_unless_drafts"] else "",
            it["cover_days"] if it["cover_days"] is not None else 10**9,
            -it["daily"],
        ))
        out.append({
            **occ,
            "date": occ["date"].isoformat(),
            "order_by": order_by.isoformat(),
            "days_to_order": days_to_order,
            "order_status": order_status,
            "n_short": sum(1 for it in items if it["short_for_occasion"]),
            "n_unless_drafts": sum(1 for it in items if it["short_unless_drafts"]),
            "items": items,
        })
    return out
