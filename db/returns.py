"""
db/returns.py — Amazon FBA Returns report ingestion and analytics.

Return reason buckets
---------------------
  AMAZON    — damage/loss caused by Amazon/carrier → contact Amazon
  DEFECTIVE — product defect or quality issue      → contact manufacturer
  CUSTOMER  — buyer changed mind / normal return   → no action needed

FC auto-detection
-----------------
  Marketplace and country are derived from the Fulfillment Center ID in each
  row, so the user only needs to specify NA or EU as a region hint for the
  rare case where the FC prefix is unknown.
"""
from __future__ import annotations

import datetime as _dt
import html
import re
from collections import Counter, defaultdict

import pandas as pd
from .database import get_conn

# ── Reason classification ────────────────────────────────────────────────────

REASON_BUCKET: dict[str, str] = {
    # Contact Amazon
    "FC_DAMAGED":               "AMAZON",
    "CARRIER_DAMAGED":          "AMAZON",
    "SWITCHEROO":               "AMAZON",
    "WAREHOUSE_DAMAGED":        "AMAZON",
    "LOST_IN_TRANSIT":          "AMAZON",
    "DAMAGED_BY_FC":            "AMAZON",
    "DAMAGED_BY_CARRIER":       "AMAZON",
    "UNDELIVERABLE_UNKNOWN":    "AMAZON",   # carrier couldn't deliver
    "UNDELIVERABLE_REFUSED":    "AMAZON",
    # Contact Manufacturer
    "DEFECTIVE":                "DEFECTIVE",
    "PRODUCT_DAMAGED":          "DEFECTIVE",
    "DAMAGED":                  "DEFECTIVE",
    "EXPIRED":                  "DEFECTIVE",
    "WRONG_ITEM":               "DEFECTIVE",
    "QUALITY_UNACCEPTABLE":     "DEFECTIVE",
    # Customer / Normal
    "CUSTOMER_RETURN":          "CUSTOMER",
    "NOT_AS_DESCRIBED":         "CUSTOMER",
    "UNDELIVERABLE":            "CUSTOMER",
    "FOUND_BETTER_PRICE":       "CUSTOMER",
    "NO_REASON_GIVEN":          "CUSTOMER",
    "ORDERED_WRONG_ITEM":       "CUSTOMER",
    "UNWANTED_ITEM":            "CUSTOMER",
    "MISSED_ESTIMATED_DELIVERY":"CUSTOMER",
    "NOT_COMPATIBLE":           "CUSTOMER",
    "CUSTOMER_DAMAGED":         "CUSTOMER",
}

BUCKET_LABEL = {
    "AMAZON":    "🔴 Contact Amazon",
    "DEFECTIVE": "🟠 Contact Manufacturer",
    "CUSTOMER":  "⚪ Normal Return",
}

# ── Marketplace / country lookup ─────────────────────────────────────────────

MARKETPLACE_TO_COUNTRY: dict[str, str] = {
    "amazon.com":    "US",
    "amazon.ca":     "CA",
    "amazon.com.mx": "MX",
    "amazon.co.uk":  "UK",
    "amazon.de":     "DE",
    "amazon.fr":     "FR",
    "amazon.it":     "IT",
    "amazon.es":     "ES",
    "amazon.nl":     "NL",
    "amazon.pl":     "PL",
    "amazon.se":     "SE",
    "amazon.ie":     "IE",
    "amazon.com.be": "BE",
}

COUNTRY_FLAG: dict[str, str] = {
    "US": "🇺🇸", "CA": "🇨🇦", "MX": "🇲🇽",
    "UK": "🇬🇧", "DE": "🇩🇪", "FR": "🇫🇷",
    "IT": "🇮🇹", "ES": "🇪🇸", "NL": "🇳🇱",
    "PL": "🇵🇱", "SE": "🇸🇪", "IE": "🇮🇪", "BE": "🇧🇪",
}

NA_MARKETPLACES = {"amazon.com", "amazon.ca", "amazon.com.mx"}
EU_MARKETPLACES = {"amazon.co.uk", "amazon.de", "amazon.fr",
                   "amazon.it", "amazon.es", "amazon.nl", "amazon.se", "amazon.pl",
                   "amazon.ie", "amazon.com.be"}

# ── FC → marketplace (EU prefix mapping) ─────────────────────────────────────
# Keys are the first 3 characters of the FC code (uppercase).

_EU_FC_PREFIX: dict[str, str] = {
    # United Kingdom
    "EDI": "amazon.co.uk",   # Edinburgh, Scotland
    "CWL": "amazon.co.uk",   # Swansea / Cardiff, Wales
    "LBA": "amazon.co.uk",   # Leeds Bradford, England
    "LTN": "amazon.co.uk",   # Luton, England
    "MAN": "amazon.co.uk",   # Manchester, England
    "BHX": "amazon.co.uk",   # Birmingham, England
    "STN": "amazon.co.uk",   # Stansted / Essex, England
    "EMA": "amazon.co.uk",   # East Midlands, England
    "BRS": "amazon.co.uk",   # Bristol, England
    # France
    "ORY": "amazon.fr",      # Paris Orly
    "LYS": "amazon.fr",      # Lyon
    "CDG": "amazon.fr",      # Paris CDG
    "MRS": "amazon.fr",      # Marseille
    "TLS": "amazon.fr",      # Toulouse
    "BOD": "amazon.fr",      # Bordeaux
    # Italy
    "MXP": "amazon.it",      # Milan Malpensa
    "FCO": "amazon.it",      # Rome Fiumicino
    "NAP": "amazon.it",      # Naples
    "BLQ": "amazon.it",      # Bologna
    "VRN": "amazon.it",      # Verona
    # Spain
    "MAD": "amazon.es",      # Madrid
    "BCN": "amazon.es",      # Barcelona
    "VLC": "amazon.es",      # Valencia
    "SVQ": "amazon.es",      # Seville
    "ZAZ": "amazon.es",      # Zaragoza
    # Poland
    "KTW": "amazon.pl",      # Katowice
    "LCJ": "amazon.pl",      # Łódź (Konstantynów)
    "WAW": "amazon.pl",      # Warsaw
    "WRO": "amazon.pl",      # Wrocław
    "POZ": "amazon.pl",      # Poznań
    "GDN": "amazon.pl",      # Gdańsk
    # Germany / Central EU (BTS2 is Bratislava, Slovakia — serves DE/AT/CH)
    "BTS": "amazon.de",      # Bratislava, Slovakia → Central EU
    "PRG": "amazon.de",      # Prague, Czech Republic → Central EU
    "FRA": "amazon.de",      # Frankfurt, Germany
    "MUC": "amazon.de",      # Munich, Germany
    "DUS": "amazon.de",      # Düsseldorf, Germany
    "HAJ": "amazon.de",      # Hanover, Germany
    "LEJ": "amazon.de",      # Leipzig, Germany
    "CGN": "amazon.de",      # Cologne, Germany
    "HAM": "amazon.de",      # Hamburg, Germany
    "BER": "amazon.de",      # Berlin, Germany
    "STR": "amazon.de",      # Stuttgart, Germany
    "NUE": "amazon.de",      # Nuremberg, Germany
    # Netherlands
    "AMS": "amazon.nl",      # Amsterdam
    "EIN": "amazon.nl",      # Eindhoven
    # Sweden
    "ARN": "amazon.se",      # Stockholm Arlanda
    "GOT": "amazon.se",      # Gothenburg
    "MMX": "amazon.se",      # Malmö
}


def _fc_to_marketplace(fc: str, region_hint: str = "NA") -> tuple[str, bool]:
    """
    Derive Amazon marketplace URL from Fulfillment Center ID.

    NA rule: FCs starting with 'Y' are Canadian (YVR, YYC, YYZ, YEG, …);
             all other NA FCs are US.  This is rule-based, so new NA FCs
             are always classified correctly automatically.
    EU rule: 3-letter FC prefix → country lookup.  Returns (marketplace, known)
             where known=False signals an unrecognised FC prefix.

    Returns (marketplace_url, is_known).
    """
    fc = (fc or "").strip().upper()
    if not fc:
        # No FC in the CSV row at all — use region_hint default
        default = "amazon.com" if region_hint == "NA" else "amazon.co.uk"
        return default, False

    if region_hint == "EU":
        prefix = fc[:3]
        mkt = _EU_FC_PREFIX.get(prefix)
        if mkt:
            return mkt, True
        # Unknown EU prefix — do NOT silently guess DE; store as a neutral EU marker
        return "amazon.de", False          # marketplace stored but flagged unknown
    else:  # NA — pure rule, never needs a lookup table update
        if fc.startswith("Y"):             # YVR3, YYC1, YYZ1/7/9, YEG1/2 …
            return "amazon.ca", True
        return "amazon.com", True


def _region(marketplace: str) -> str:
    m = (marketplace or "").lower().strip()
    if m in EU_MARKETPLACES:
        return "EU"
    return "NA"


# ── CSV column name normalisation ────────────────────────────────────────────

_COL_MAP = {
    "return-date":            "return_date",
    "return date":            "return_date",
    "order-id":               "order_id",
    "order id":               "order_id",
    "sku":                    "sku",
    "asin":                   "asin",
    "title":                  "title",
    "product-name":           "title",
    "product name":           "title",
    "quantity":               "quantity",
    "reason":                 "reason",
    "disposition":            "disposition",
    "detailed-disposition":   "disposition",
    "status":                 "status",
    "fulfillment-center-id":  "fc_id",
    "fulfillment center id":  "fc_id",
    "customer-comments":      "customer_comments",
    "customer comments":      "customer_comments",
    "license-plate-number":   "license_plate_number",
    "license plate number":   "license_plate_number",
}


def _norm_cols(df: pd.DataFrame) -> pd.DataFrame:
    df.columns = [c.strip().lower() for c in df.columns]
    return df.rename(columns={k: v for k, v in _COL_MAP.items() if k in df.columns})


# ── Upload ───────────────────────────────────────────────────────────────────

def import_returns_csv(
    df: pd.DataFrame,
    region_hint: str = "NA",
    report_from: str | None = None,
    report_to:   str | None = None,
) -> tuple[int, list[str], int]:
    """
    Parse and store an Amazon FBA Returns CSV.

    Marketplace and country are auto-detected from the fulfillment-center-id
    column in each row.  region_hint ("NA" or "EU") is used as a fallback for
    rows where the FC code is missing or unrecognised.

    report_from / report_to — the date range declared by the user at upload
    time; stored in returns_meta so it can be shown as a coverage hint.

    Re-uploading an overlapping period is safe: a row whose (order_id, asin,
    return_date, marketplace, license_plate_number) is already stored is
    updated in place, not added again.

    Returns (rows_read, warnings, new_rows) — new_rows excludes rows that
    were already stored.
    """
    df    = _norm_cols(df)
    conn  = get_conn()
    count = 0
    warns: list[str] = []

    required = {"return_date", "asin"}
    missing  = required - set(df.columns)
    if missing:
        conn.close()
        return 0, [f"Missing columns: {', '.join(missing)}"], 0

    unknown_fcs: set[str] = set()   # EU prefixes not in our map
    _legacy_cleared: set = set()    # (order,asin,date,mkt) whose pre-LPN row was purged

    rows_before = conn.execute("SELECT COUNT(*) FROM amazon_returns").fetchone()[0]
    with conn:
        for _, row in df.iterrows():
            asin = str(row.get("asin") or "").strip().upper()
            if not asin or asin == "NAN":
                continue
            ret_date = str(row.get("return_date") or "").strip()[:10]
            if not ret_date:
                continue

            fc_id             = str(row.get("fc_id") or "").strip().upper() or None
            mkt, fc_known     = _fc_to_marketplace(fc_id or "", region_hint)
            if not fc_known and fc_id and region_hint == "EU":
                unknown_fcs.add(fc_id)
            region  = _region(mkt)
            country = MARKETPLACE_TO_COUNTRY.get(mkt, "")

            order_id = str(row.get("order_id") or "").strip() or None
            _q       = pd.to_numeric(row.get("quantity"), errors="coerce")
            qty      = int(_q) if pd.notna(_q) and _q > 0 else 1
            reason   = str(row.get("reason")      or "").strip().upper() or None
            disp     = str(row.get("disposition")  or "").strip().upper() or None
            status   = str(row.get("status")       or "").strip()         or None
            title    = str(row.get("title")        or "").strip()         or None
            sku      = str(row.get("sku")          or "").strip()         or None
            comments = str(row.get("customer_comments") or "").strip()    or None
            lpn      = str(row.get("license_plate_number") or "").strip()  or None

            # One row per returned unit (unique license-plate-number). Drop the
            # legacy collapsed row (no LPN) for this order/ASIN/date so re-import
            # replaces it with the correct per-unit rows instead of double-counting.
            if lpn and (order_id, asin, ret_date, mkt) not in _legacy_cleared:
                conn.execute(
                    "DELETE FROM amazon_returns WHERE order_id=? AND asin=? "
                    "AND return_date=? AND marketplace=? "
                    "AND (license_plate_number IS NULL OR license_plate_number='')",
                    (order_id, asin, ret_date, mkt))
                _legacy_cleared.add((order_id, asin, ret_date, mkt))

            try:
                conn.execute("""
                    INSERT INTO amazon_returns
                        (return_date, order_id, sku, asin, title, quantity,
                         reason, disposition, status, marketplace, region,
                         country, fc_id, customer_comments, license_plate_number)
                    VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                    ON CONFLICT(order_id, asin, return_date, marketplace, license_plate_number) DO UPDATE SET
                        quantity=excluded.quantity,
                        reason=excluded.reason,
                        disposition=excluded.disposition,
                        status=excluded.status,
                        title=COALESCE(excluded.title, amazon_returns.title),
                        country=excluded.country,
                        fc_id=excluded.fc_id,
                        customer_comments=excluded.customer_comments
                """, (ret_date, order_id, sku, asin, title, qty,
                      reason, disp, status, mkt, region,
                      country, fc_id, comments, lpn))
                count += 1
            except Exception as e:
                warns.append(str(e)[:120])

    # Net growth: a pre-LPN row replaced by its per-unit row counts as updated, not new
    new_rows = max(0, conn.execute("SELECT COUNT(*) FROM amazon_returns").fetchone()[0]
                   - rows_before)
    conn.close()

    if unknown_fcs:
        warns.insert(0,
            f"⚠️ Unrecognised EU fulfillment center(s): {', '.join(sorted(unknown_fcs))}. "
            f"These rows were stored under amazon.de as a fallback — "
            f"please report these FC codes so the mapping can be updated."
        )

    # Persist the declared report date range
    if report_from and report_to:
        save_upload_meta(region_hint, report_from, report_to, count)

    return count, warns, new_rows


# ── Analytics queries ────────────────────────────────────────────────────────
#
# Period basis: the From/To dates select ORDERS (by order date). "Units Sold"
# is the units ordered in the period, and "Returns" are the returns OF THOSE
# ORDERS (joined by order_id), whenever they came back. Counting returns by
# return date instead mixes periods: January's returns are mostly December's
# holiday orders, so the rate looked higher than it was.
# Returns are attributed to the ORDER's marketplace — the FC on the return is
# where it was sent back, not where it was sold (a CA order returned to a US FC).

def _country_of(marketplace: str) -> str:
    m = (marketplace or "").lower()
    return MARKETPLACE_TO_COUNTRY.get(m) or (m.rsplit(".", 1)[-1].upper() if "." in m else "?")


def _filter_marketplaces(region: str | None, country: str | None) -> set[str]:
    """Marketplaces the Region/Country filters select (all of NA + EU when unset)."""
    sel = set(NA_MARKETPLACES | EU_MARKETPLACES)
    if region and region != "All":
        sel &= NA_MARKETPLACES if region == "NA" else EU_MARKETPLACES
    if country and country != "All":
        sel &= {m for m, c in MARKETPLACE_TO_COUNTRY.items() if c == country}
    return sel


def _returns_regions(conn) -> set[str]:
    """Regions with at least one uploaded return."""
    return {r[0] for r in conn.execute("SELECT DISTINCT region FROM amazon_returns")}


def _scope_marketplaces(conn, region: str | None, country: str | None) -> list[str]:
    """Marketplaces the numbers cover: picked by the filters AND covered by an
    uploaded returns report. Without the second condition a region whose returns
    were never uploaded shows its sales with 0 returns — a fake 0% rate. AE/SA
    belong to neither the NA nor the EU returns report and are never counted."""
    have = _returns_regions(conn)
    return sorted(m for m in _filter_marketplaces(region, country) if _region(m) in have)


def _scope_sql(mkts: list[str] | None, col: str = "marketplace") -> tuple[str, list]:
    if mkts is None:
        return f"{col} LIKE 'amazon.%'", []
    if not mkts:
        return "0", []
    return f"{col} IN ({','.join('?' * len(mkts))})", list(mkts)


def _order_match(mkts, start_date, end_date) -> tuple[str, list]:
    """SQL scalar for a row `r` of amazon_returns: the marketplace of r's order
    when that order was placed in the period and is in scope, else NULL.
    Looks the order up through the orders(order_id, asin) unique index — each
    order_id has one order_date and one marketplace, so LIMIT 1 is exact.
    The unary `+` keeps SQLite off idx_orders_market / idx_orders_date: left to
    itself it scans every order of the marketplace per return (minutes, not ms)."""
    where, params = ["o.order_id = r.order_id"], []
    sc, sp = _scope_sql(mkts, "+o.marketplace")
    where.append(sc); params += sp
    if start_date:
        where.append("+o.order_date >= ?"); params.append(start_date)
    if end_date:
        where.append("+o.order_date <= ?"); params.append(end_date)
    return f"(SELECT o.marketplace FROM orders o WHERE {' AND '.join(where)} LIMIT 1)", params


def _units_sold(conn, mkts, start_date, end_date, group_col: str):
    """{key: (units, title)} for non-cancelled order lines in the period."""
    where, params = ["COALESCE(order_status,'') <> 'Cancelled'", "asin IS NOT NULL", "asin <> ''"], []
    sc, sp = _scope_sql(mkts)
    where.append(sc); params += sp
    if start_date:
        where.append("order_date >= ?"); params.append(start_date)
    if end_date:
        where.append("order_date <= ?"); params.append(end_date)
    rows = conn.execute(
        f"SELECT {group_col} AS k, SUM(quantity) AS units, MAX(title) AS title FROM orders "
        f"WHERE {' AND '.join(where)} GROUP BY 1", params).fetchall()
    return {r["k"]: (int(r["units"] or 0), r["title"] or "") for r in rows}


def get_return_rate_report(
    region: str | None = None,
    country: str | None = None,
    start_date: str | None = None,
    end_date:   str | None = None,
) -> pd.DataFrame:
    """
    One row per ASIN for orders PLACED in the period:
      Units Sold (ordered in the period, excl. cancelled) and Returns (units
      from those orders that came back, at any later date), plus reason buckets.
    ASINs that sold but had no returns are included (rate 0%), so the column
    totals are the period totals.
    """
    conn = get_conn()
    mkts = _scope_marketplaces(conn, region, country)
    match, match_params = _order_match(mkts, start_date, end_date)
    ret_rows = conn.execute(f"""
        SELECT asin, MAX(title) AS title, reason, SUM(qty) AS units_returned
        FROM (SELECT UPPER(TRIM(r.asin)) AS asin, r.title AS title,
                     UPPER(TRIM(COALESCE(r.reason,''))) AS reason, r.quantity AS qty,
                     {match} AS omkt
              FROM amazon_returns r)
        WHERE omkt IS NOT NULL
        GROUP BY asin, reason
    """, match_params).fetchall()
    sold_map = _units_sold(conn, mkts, start_date, end_date, "UPPER(TRIM(asin))")
    conn.close()

    from collections import defaultdict
    asin_data: dict[str, dict] = defaultdict(lambda: {
        "title": "", "units_returned": 0,
        "AMAZON": 0, "DEFECTIVE": 0, "CUSTOMER": 0, "OTHER": 0,
        "reason_counts": defaultdict(int),
    })
    for r in ret_rows:
        asin   = str(r["asin"] or "").upper()
        reason = str(r["reason"] or "").strip().upper()
        qty    = int(r["units_returned"] or 0)
        bucket = REASON_BUCKET.get(reason, "OTHER")
        d = asin_data[asin]
        d["title"]          = d["title"] or (r["title"] or "")
        d["units_returned"] += qty
        d[bucket]           += qty
        d["reason_counts"][reason] += qty
    for asin, (_units, title) in sold_map.items():
        d = asin_data[asin]                       # creates zero-return rows
        d["title"] = d["title"] or title

    rows = []
    for asin, d in asin_data.items():
        sold     = sold_map.get(asin, (0, ""))[0]
        returned = d["units_returned"]
        rate     = round(returned / sold * 100, 1) if sold > 0 else None
        if d["reason_counts"]:
            top_reason = max(d["reason_counts"], key=d["reason_counts"].get)
            action = BUCKET_LABEL.get(REASON_BUCKET.get(top_reason, "OTHER"), "⚪ Normal Return")
        else:
            top_reason, action = "—", "—"
        rows.append({
            "ASIN":           asin,
            "Product":        d["title"],
            "Units Sold":     sold,
            "Returns":        returned,
            "Return Rate %":  rate,
            "Top Reason":     top_reason,
            "Action":         action,
            "🔴 Amazon":      d["AMAZON"],
            "🟠 Mfg Defect":  d["DEFECTIVE"],
            "⚪ Customer":    d["CUSTOMER"],
            "Other":          d["OTHER"],
        })

    df = pd.DataFrame(rows) if rows else pd.DataFrame()
    if not df.empty:
        df = df.sort_values(["Return Rate %", "Returns"], ascending=False, na_position="last")
    return df


def get_return_country_breakdown(
    start_date: str | None = None,
    end_date:   str | None = None,
) -> pd.DataFrame:
    """
    One row per country (of the ORDER's marketplace) for orders placed in the
    period: units sold, units returned, rate, and the reason buckets. Only
    countries whose region has returns uploaded are listed.
    """
    conn = get_conn()
    mkts = _scope_marketplaces(conn, None, None)
    match, match_params = _order_match(mkts, start_date, end_date)
    rows = conn.execute(f"""
        SELECT marketplace, reason, SUM(qty) AS qty
        FROM (SELECT {match} AS marketplace,
                     UPPER(TRIM(COALESCE(r.reason,''))) AS reason, r.quantity AS qty
              FROM amazon_returns r)
        WHERE marketplace IS NOT NULL
        GROUP BY marketplace, reason
    """, match_params).fetchall()
    sold = _units_sold(conn, mkts, start_date, end_date, "marketplace")
    conn.close()

    from collections import defaultdict
    data: dict[str, dict] = defaultdict(lambda: {
        "Sold": 0, "Total": 0, "AMAZON": 0, "DEFECTIVE": 0, "CUSTOMER": 0, "OTHER": 0
    })
    for r in rows:
        c  = _country_of(r["marketplace"])
        q  = int(r["qty"] or 0)
        bk = REASON_BUCKET.get(str(r["reason"] or "").upper(), "OTHER")
        data[c]["Total"] += q
        data[c][bk]      += q
    for mkt, (units, _t) in sold.items():
        data[_country_of(mkt)]["Sold"] += units

    result = []
    for c, d in sorted(data.items(), key=lambda x: (-x[1]["Total"], -x[1]["Sold"])):
        if not d["Total"] and not d["Sold"]:
            continue
        flag = COUNTRY_FLAG.get(c, "")
        result.append({
            "Country":       f"{flag} {c}".strip(),
            "Units Sold":    d["Sold"],
            "Returns":       d["Total"],
            "Rate %":        round(d["Total"] / d["Sold"] * 100, 1) if d["Sold"] else None,
            "🔴 Amazon":     d["AMAZON"],
            "🟠 Mfg Defect": d["DEFECTIVE"],
            "⚪ Customer":   d["CUSTOMER"],
            "Other":         d["OTHER"],
        })
    return pd.DataFrame(result) if result else pd.DataFrame()


def get_return_period_context(
    region: str | None = None,
    country: str | None = None,
    start_date: str | None = None,
    end_date:   str | None = None,
) -> dict:
    """
    What the period numbers can and can't see, for the captions under them:
      received_in_period — returns whose RETURN date is in the period (the old
                           basis), attributed to the order's marketplace when
                           the order is known, else to the return's own
      unmatched          — of those, returns whose order isn't in the orders
                           report (not counted in the period numbers)
      coverage           — {region: (first_return_date, last_return_date)}
                           for every region the filters select; (None, None)
                           when that region has no returns uploaded
      missing_regions    — selected regions with no returns uploaded (their
                           orders are left out of the numbers)
      returns_stored     — total returns in the database
      orders_to          — last order date uploaded in scope
      gaps               — [(region, first_empty_day, last_empty_day, days)]:
                           runs inside the period with no returns at all that
                           are too long to be chance (≥ 10 returns expected at
                           the region's average daily rate) — a missing slice
                           of a report, like the NA Oct 22–29 2026 hole
    """
    conn = get_conn()
    sel  = _filter_marketplaces(region, country)
    have = _returns_regions(conn)
    mkts = sorted(m for m in sel if _region(m) in have)
    where, params = ["1=1"], []
    if start_date:
        where.append("r.return_date >= ?"); params.append(start_date)
    if end_date:
        where.append("r.return_date <= ?"); params.append(end_date)
    # Correlated lookup uses the orders(order_id, asin) unique index — far cheaper
    # than grouping every order to join a few thousand returns.
    rec_n = unmatched = 0
    for r in conn.execute(f"""
            SELECT r.quantity AS qty, r.marketplace AS rmkt,
                   (SELECT o.marketplace FROM orders o WHERE o.order_id = r.order_id LIMIT 1) AS omkt
            FROM amazon_returns r WHERE {' AND '.join(where)}""", params).fetchall():
        mkt = r["omkt"] or r["rmkt"] or ""
        if mkt in mkts:
            rec_n += int(r["qty"] or 0)
            if not r["omkt"]:
                unmatched += int(r["qty"] or 0)

    scope_regions = sorted({_region(m) for m in sel})
    stored = {r["region"]: (r["mn"], r["mx"]) for r in conn.execute(
        "SELECT region, MIN(return_date) AS mn, MAX(return_date) AS mx "
        "FROM amazon_returns GROUP BY region").fetchall()}
    cov = {rg: stored.get(rg, (None, None)) for rg in scope_regions}
    orders_to = None
    if mkts:
        osc, osp = _scope_sql(mkts)
        orders_to = conn.execute(f"SELECT MAX(order_date) FROM orders WHERE {osc}", osp).fetchone()[0]
    returns_stored = conn.execute("SELECT COUNT(*) FROM amazon_returns").fetchone()[0]

    import datetime as _dt
    gaps = []
    for rg, (first, last) in cov.items():
        if not first or not last:
            continue
        days = {r[0][:10] for r in conn.execute(
            "SELECT DISTINCT return_date FROM amazon_returns WHERE region=?", (rg,)).fetchall()}
        n_ret = conn.execute("SELECT COUNT(*) FROM amazon_returns WHERE region=?", (rg,)).fetchone()[0]
        d0, d1 = _dt.date.fromisoformat(first[:10]), _dt.date.fromisoformat(last[:10])
        rate = n_ret / max(1, (d1 - d0).days + 1)          # returns per day, whole coverage
        lo = max(d0, _dt.date.fromisoformat(start_date[:10])) if start_date else d0
        hi = min(d1, _dt.date.fromisoformat(end_date[:10])) if end_date else d1
        run_start, d = None, lo
        while d <= hi + _dt.timedelta(days=1):
            empty = d <= hi and d.isoformat() not in days
            if empty and run_start is None:
                run_start = d
            elif not empty and run_start is not None:
                n = (d - run_start).days
                if n * rate >= 10:
                    gaps.append((rg, run_start.isoformat(),
                                 (d - _dt.timedelta(days=1)).isoformat(), n))
                run_start = None
            d += _dt.timedelta(days=1)
    conn.close()
    return {
        "received_in_period": rec_n,
        "unmatched":          unmatched,
        "coverage":           cov,
        "missing_regions":    [rg for rg in scope_regions if rg not in have],
        "returns_stored":     returns_stored,
        "orders_to":          orders_to,
        "gaps":               gaps,
    }


# ── Breakage ────────────────────────────────────────────────────────────────
#
# The returns report has no "broken" flag. Both signals come from the customer:
#   reason DAMAGED_BY_FC / DAMAGED_BY_CARRIER — the customer said the item
#     arrived damaged. The breakage rate counts only these. It's approximate,
#     in both directions: it includes cosmetic and gift-box damage, and leaves
#     out breakage reported under other reasons and refunds where nothing was
#     sent back. (A replacement doesn't hide one: the original still comes back.)
#   a comment saying broken / cracked / chipped — names the damage, but most
#     damage returns carry no comment (and Amazon sends none on its own grades).
# "Not back to sellable stock" is NOT a breakage count: Amazon's
# CUSTOMER_DAMAGED grade also covers opened packaging, and some FCs grade
# change-of-mind returns unsellable much more often than others.

DAMAGE_REASONS = frozenset({"DAMAGED_BY_FC", "DAMAGED_BY_CARRIER"})

_BROKEN_RE = re.compile(
    r"broke|crack|chip|shatter|smash|in pieces|shard"              # en
    r"|kaputt|zerbroch|gebroch|\bcass[ée\ufffd]e?s?(?![a-z])|bris[ée]|\brott[oa]\b"   # de, fr, it
    r"|\brot[oa]s?\b|quebrad|\brompi"                                     # es
    r"|kapot|gebroken|rozbit|st[łl]uczon|p[eę]kni",                      # nl, pl
    re.I)
_NOT_BROKEN_RE = re.compile(r"broken engagement|broke up", re.I)

# Where a returned unit ended up, in display order
OUTCOME_LABEL = {
    "restocked":     "Back to sellable stock",
    "unfulfillable": "Graded unsellable, kept as unfulfillable inventory",
    "reimbursed":    "Reimbursed by Amazon",
    "donated":       "Donated",
    "disposed":      "Disposed",
    "other":         "Other / unknown",
}


def _outcome(disposition: str, status: str) -> str:
    """Where the unit went, from Amazon's grade (disposition) and status."""
    d = (disposition or "").strip().upper()
    s = (status or "").strip().upper()
    if s == "REIMBURSED":
        return "reimbursed"
    if "DONATION" in s:
        return "donated"
    if "DISPOSAL" in s:
        return "disposed"
    if s == "UNIT RETURNED TO INVENTORY":
        return "restocked" if d == "SELLABLE" else "unfulfillable"
    return "restocked" if d == "SELLABLE" else "other"   # e.g. repackaged


def _clean_comment(text) -> str:
    """Customer comment as shown to a person: '' for none (the importer stored
    pandas NaN as the text 'nan'), HTML entities decoded."""
    t = str(text or "").strip()
    if not t or t.lower() == "nan":
        return ""
    return html.unescape(t)


def says_broken(comment: str) -> bool:
    return bool(comment) and bool(_BROKEN_RE.search(comment)) \
        and not _NOT_BROKEN_RE.search(comment)


def _flagged(marketplace: str) -> str:
    c = _country_of(marketplace)
    return f"{COUNTRY_FLAG.get(c, '')} {c}".strip()


def get_breakage_report(
    region: str | None = None,
    country: str | None = None,
    start_date: str | None = None,
    end_date:   str | None = None,
) -> dict:
    """
    Breakage for orders PLACED in the period — the same basis as the
    return-rate report (returns of those orders, by the order's marketplace):

      units_sold, returns, damaged (DAMAGED_BY_* reason), damaged_fc,
      damaged_carrier, damaged_with_comment, broken_comments (comment says
      broken), rate (damaged ÷ units sold, %; None without sales), not_back
      (returns that didn't go back to sellable stock)
      outcomes    — DataFrame: where the returned units went
      by_country  — DataFrame: breakage per country sold in
      by_asin     — DataFrame: breakage per ASIN (every ASIN sold or returned)

    Two action lists cover EVERY uploaded return in the Region/Country scope,
    whatever the dates — they're about units, not a rate, and an order-date
    window would drop units returned from orders placed before it:
      restocked_broken — returns graded sellable and put back on sale although
                         the customer said damaged / the comment says broken,
                         with any later return of the same unit (same LPN,
                         another order): it was sold again.
      unfulfillable    — returns Amazon graded unsellable and KEPT as
                         unfulfillable inventory (not the ones it donated,
                         disposed of or reimbursed straight away). That's the
                         status when the unit came back: the report never
                         records a later removal or disposal, and units not
                         removed within about 30 days are usually disposed
                         of. Newest first, with Days Since Return;
                         unfulfillable_recent_units = those returned in the
                         last 30 days. Held At = the FC's country as read
                         from its code (_fc_to_marketplace), a best guess.
    Both lists are scoped like the rest of the tab, by the order's marketplace
    (the return's own when the order isn't uploaded), and carry a Units column.
    """
    conn = get_conn()
    mkts = _scope_marketplaces(conn, region, country)
    match, match_params = _order_match(mkts, start_date, end_date)
    rows = conn.execute(f"""
        SELECT r.return_date, r.order_id, UPPER(TRIM(r.asin)) AS asin, r.title,
               r.quantity AS qty, UPPER(TRIM(COALESCE(r.reason,''))) AS reason,
               UPPER(TRIM(COALESCE(r.disposition,''))) AS disposition,
               COALESCE(r.status,'') AS status, r.customer_comments AS comments,
               r.license_plate_number AS lpn, r.marketplace AS held_mkt,
               {match} AS cohort_mkt,
               (SELECT o.marketplace FROM orders o WHERE o.order_id = r.order_id LIMIT 1) AS order_mkt
        FROM amazon_returns r
    """, match_params).fetchall()
    sold_asin = _units_sold(conn, mkts, start_date, end_date, "UPPER(TRIM(asin))")
    sold_mkt  = _units_sold(conn, mkts, start_date, end_date, "marketplace")
    conn.close()

    # Every return of every unit, to see whether a restocked unit sold again
    # and came back. 'nan' is the importer's stand-in for a missing LPN.
    def _lpn(v) -> str:
        v = str(v or "").strip()
        return "" if v.lower() == "nan" else v
    lpn_hist: dict[str, list] = defaultdict(list)
    for r in rows:
        if _lpn(r["lpn"]):
            lpn_hist[_lpn(r["lpn"])].append(r)

    in_scope = set(mkts)
    outcomes: Counter = Counter()
    by_asin: dict[str, dict] = defaultdict(lambda: {
        "title": "", "returns": 0, "damaged": 0, "not_back": 0})
    dmg_mkt: Counter = Counter()
    restocked_broken, unfulfillable = [], []
    damaged = damaged_fc = damaged_carrier = damaged_with_comment = 0
    broken_comments = n_returns = 0
    today = _dt.date.today()

    for r in rows:
        q       = int(r["qty"] or 0)
        reason  = r["reason"]
        comment = _clean_comment(r["comments"])
        is_dmg  = reason in DAMAGE_REASONS
        is_brk  = says_broken(comment)
        out     = _outcome(r["disposition"], r["status"])
        lpn     = _lpn(r["lpn"])

        if r["cohort_mkt"] is not None:                 # the period's numbers
            n_returns += q
            outcomes[out] += q
            d = by_asin[r["asin"]]
            d["title"] = d["title"] or (r["title"] or "")
            d["returns"] += q
            if out != "restocked":
                d["not_back"] += q
            if is_dmg:
                damaged += q
                damaged_fc += q if reason == "DAMAGED_BY_FC" else 0
                damaged_carrier += q if reason == "DAMAGED_BY_CARRIER" else 0
                damaged_with_comment += q if comment else 0
                d["damaged"] += q
                dmg_mkt[r["cohort_mkt"]] += q
            if is_brk:
                broken_comments += q

        sold_in = r["order_mkt"] or r["held_mkt"]
        if out == "restocked" and (is_dmg or is_brk) and sold_in in in_scope:
            later = sorted(
                (h for h in lpn_hist.get(lpn, [])
                 if h["order_id"] != r["order_id"] and (h["return_date"] or "") > (r["return_date"] or "")),
                key=lambda h: h["return_date"] or "")
            restocked_broken.append({
                "Return Date":     (r["return_date"] or "")[:10],
                "Sold In":         _flagged(sold_in),
                "ASIN":            r["asin"],
                "Product":         r["title"] or "",
                "LPN":             lpn,
                "Customer Reason": reason or "—",
                "Comment":         comment,
                "Flagged Because": "Comment says broken" if is_brk else "Customer: arrived damaged",
                "Sold Again":      " · ".join(
                    f"returned {(h['return_date'] or '')[:10]} as {h['disposition'] or '?'}" for h in later),
                "Units":           q,
                "_strong":         is_brk,
            })
        elif out == "unfulfillable" and sold_in in in_scope:
            try:
                age = (today - _dt.date.fromisoformat((r["return_date"] or "")[:10])).days
            except ValueError:
                age = None
            unfulfillable.append({
                "Sold In":         _flagged(sold_in),
                "Held At":         _flagged(r["held_mkt"]),
                "Return Date":     (r["return_date"] or "")[:10],
                "Days Since Return": age,
                "ASIN":            r["asin"],
                "Product":         r["title"] or "",
                "LPN":             lpn,
                "Grade":           r["disposition"] or "—",
                "Customer Reason": reason or "—",
                "Comment":         comment,
                "Units":           q,
            })

    units_sold = sum(u for u, _t in sold_asin.values())
    rate = damaged / units_sold * 100 if units_sold else None

    out_df = pd.DataFrame([
        {"Outcome": OUTCOME_LABEL[k], "Units": outcomes[k],
         "% of Returns": round(outcomes[k] / n_returns * 100, 1) if n_returns else None}
        for k in OUTCOME_LABEL if outcomes[k]])

    by_c: dict[str, list] = defaultdict(lambda: [0, 0])
    for mkt, (units, _t) in sold_mkt.items():
        by_c[_flagged(mkt)][0] += units
    for mkt, q in dmg_mkt.items():
        by_c[_flagged(mkt)][1] += q
    country_df = pd.DataFrame([
        {"Country": c, "Units Sold": s, "Arrived Damaged": n,
         "Breakage %": round(n / s * 100, 2) if s else None}
        for c, (s, n) in sorted(by_c.items(), key=lambda x: -x[1][0]) if s or n])

    for asin, (_u, title) in sold_asin.items():
        by_asin[asin]["title"] = by_asin[asin]["title"] or title
    asin_rows = []
    for asin, d in by_asin.items():
        sold = sold_asin.get(asin, (0, ""))[0]
        a_rate = d["damaged"] / sold * 100 if sold else None
        asin_rows.append({
            "ASIN":              asin,
            "Product":           d["title"],
            "Units Sold":        sold,
            "Arrived Damaged":   d["damaged"],
            "Breakage %":        round(a_rate, 2) if a_rate is not None else None,
            "× Average":         round(a_rate / rate, 1) if a_rate is not None and rate else None,
            "Returns":           d["returns"],
            "Not Back to Stock": d["not_back"],
        })
    asin_df = pd.DataFrame(asin_rows)
    if not asin_df.empty:
        asin_df = asin_df.sort_values(["Breakage %", "Arrived Damaged"], ascending=False,
                                      na_position="last")

    rb_df = pd.DataFrame(restocked_broken)
    rb_units = int(rb_df["Units"].sum()) if not rb_df.empty else 0
    if not rb_df.empty:
        rb_df = (rb_df.sort_values(["_strong", "Return Date"], ascending=False)
                 .drop(columns="_strong"))
    uf_df = pd.DataFrame(unfulfillable)
    uf_units = int(uf_df["Units"].sum()) if not uf_df.empty else 0
    uf_recent = (int(uf_df.loc[uf_df["Days Since Return"].fillna(10**6) <= 30, "Units"].sum())
                 if not uf_df.empty else 0)
    if not uf_df.empty:
        uf_df = uf_df.sort_values(["Return Date", "Held At", "ASIN"], ascending=[False, True, True])

    return {
        "units_sold":             units_sold,
        "returns":                n_returns,
        "damaged":                damaged,
        "damaged_fc":             damaged_fc,
        "damaged_carrier":        damaged_carrier,
        "damaged_with_comment":   damaged_with_comment,
        "broken_comments":        broken_comments,
        "rate":                   rate,
        "not_back":               n_returns - outcomes["restocked"],
        "outcomes":               out_df,
        "by_country":             country_df,
        "by_asin":                asin_df,
        "restocked_broken":       rb_df,
        "restocked_broken_units": rb_units,
        "unfulfillable":          uf_df,
        "unfulfillable_units":    uf_units,
        "unfulfillable_recent_units": uf_recent,
    }


def get_returns_coverage() -> dict[str, dict]:
    """{region: {first, last, rows, last_imported}} from the stored returns."""
    conn = get_conn()
    out = {r["region"]: {"first": r["mn"], "last": r["mx"], "rows": r["n"], "last_imported": None}
           for r in conn.execute("SELECT region, MIN(return_date) AS mn, MAX(return_date) AS mx, "
                                 "COUNT(*) AS n FROM amazon_returns GROUP BY region").fetchall()}
    for r in conn.execute("SELECT region, last_imported FROM returns_meta").fetchall():
        if r["region"] in out:
            out[r["region"]]["last_imported"] = r["last_imported"]
    conn.close()
    return out


def get_available_countries(region: str | None = None) -> list[str]:
    """Countries for the Returns filter: where ORDERS were sold (the numbers are
    keyed on the order's marketplace), in the selected region, limited to
    regions with returns uploaded."""
    conn = get_conn()
    have = _returns_regions(conn)
    mkts = [r[0] for r in conn.execute("SELECT DISTINCT marketplace FROM orders").fetchall()]
    conn.close()
    sel = _filter_marketplaces(region, None)
    return sorted({MARKETPLACE_TO_COUNTRY[m] for m in mkts
                   if m in MARKETPLACE_TO_COUNTRY and m in sel and _region(m) in have})


def save_upload_meta(region: str, report_from: str, report_to: str, rows: int):
    """Upsert one row per region recording the declared report date range."""
    conn = get_conn()
    with conn:
        conn.execute("""
            INSERT INTO returns_meta (region, report_from, report_to, last_imported, rows_imported)
            VALUES (?, ?, ?, datetime('now'), ?)
            ON CONFLICT(region) DO UPDATE SET
                report_from   = excluded.report_from,
                report_to     = excluded.report_to,
                last_imported = excluded.last_imported,
                rows_imported = excluded.rows_imported
        """, (region, report_from, report_to, rows))
    conn.close()


def get_upload_meta() -> dict[str, dict]:
    """
    Return {region: {report_from, report_to, last_imported, rows_imported}}
    for every region that has been uploaded.
    """
    conn = get_conn()
    rows = conn.execute(
        "SELECT region, report_from, report_to, last_imported, rows_imported FROM returns_meta"
    ).fetchall()
    conn.close()
    return {r["region"]: dict(r) for r in rows}


def clear_all_returns() -> int:
    """Delete every row from amazon_returns. Returns the number of rows deleted."""
    conn = get_conn()
    with conn:
        cur = conn.execute("DELETE FROM amazon_returns")
        deleted = cur.rowcount
    conn.close()
    return deleted


def get_returns_date_range() -> tuple[str | None, str | None]:
    """Return (min_date, max_date) of all stored returns."""
    conn = get_conn()
    row  = conn.execute(
        "SELECT MIN(return_date) AS mn, MAX(return_date) AS mx FROM amazon_returns"
    ).fetchone()
    conn.close()
    return (row["mn"], row["mx"]) if row else (None, None)
