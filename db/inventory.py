"""
db/inventory.py — Inventory import, query and manual-entry helpers.
"""
import io
import math
import pandas as pd
import streamlit as st
from datetime import date, timedelta
from db.database import get_conn


def _orders_fingerprint() -> tuple:
    """Cheap change token for the (append-only) orders table — bumps on any
    insert/delete so cached derivations refresh immediately."""
    conn = get_conn()
    try:
        r = conn.execute("SELECT COUNT(*), COALESCE(MAX(rowid), 0) FROM orders").fetchone()
        return (int(r[0] or 0), int(r[1] or 0))
    except Exception:
        return (0, 0)
    finally:
        conn.close()

# ── Encoding-safe CSV reader ─────────────────────────────────────────────────
def _read_csv_bytes(file_obj) -> str:
    """
    Read a file-like object and decode it robustly.
    Amazon reports are often Windows-1252, not UTF-8.
    Returns the decoded text string.
    """
    raw = file_obj.read()
    if isinstance(raw, str):
        return raw
    for enc in ("utf-8-sig", "windows-1252", "latin-1"):
        try:
            return raw.decode(enc)
        except (UnicodeDecodeError, LookupError):
            continue
    return raw.decode("utf-8", errors="replace")


def _csv_to_df(file_obj, sep: str = None) -> pd.DataFrame:
    """Decode file, auto-detect separator, return DataFrame."""
    text = _read_csv_bytes(file_obj)
    first_line = text.split("\n")[0]
    if sep is None:
        sep = "\t" if first_line.count("\t") >= first_line.count(",") else ","
    return pd.read_csv(io.StringIO(text), dtype=str, sep=sep)


# ── Location metadata ─────────────────────────────────────────────────────────
LOCATIONS = {
    "FBA_US":     {"label": "FBA US",       "type": "FBA",        "marketplace": "amazon.com"},
    "FBA_CA":     {"label": "FBA CA",       "type": "FBA",        "marketplace": "amazon.ca"},
    "FBA_UK":     {"label": "FBA UK",       "type": "FBA",        "marketplace": "amazon.co.uk"},
    "AWD_US":     {"label": "AWD US",       "type": "AWD",        "marketplace": "amazon.com"},
    "AWD_CN":     {"label": "AWD CN ⚠️",    "type": "AWD",        "marketplace": None},
    "3PL_UK":     {"label": "3PL UK",       "type": "3PL",        "marketplace": "amazon.co.uk"},
    # Walmart Fulfillment Services: sells on Walmart, not on Amazon
    "WFS_US":     {"label": "WFS US",       "type": "WFS",        "marketplace": None},
    "WH_CN":      {"label": "WH China",     "type": "Warehouse",  "marketplace": None},
    "PRODUCTION": {"label": "Production",   "type": "Production", "marketplace": None},
}

FBA_LOCATIONS   = ["FBA_US", "FBA_CA", "FBA_UK"]
AWD_LOCATIONS   = ["AWD_US", "AWD_CN"]
MANUAL_LOCATIONS = ["WH_CN", "PRODUCTION"]

ALERT_CRITICAL  = 45   # days
ALERT_URGENT    = 90   # days
ALERT_PLAN      = 135  # days
ALERT_AGING     = 90   # days of stock = aging if velocity is low
ALERT_RESEARCH  = 10   # FBA units in Amazon research that warrant a look


# ── Importers ─────────────────────────────────────────────────────────────────
# Inventory reports list one row per SKU, and several SKUs can share an ASIN
# (e.g. a "-upc" variant listed with no stock). inventory_snapshots holds one
# row per (asin, location, snapshot_date) — the SUM over that ASIN's SKUs —
# and inventory_snapshot_skus the report's own per-SKU rows. Importing a
# report SETS a location+date (never adds to it), so re-importing is harmless.
# A unit field is None (stored NULL = unknown) when the report has no column
# for it — e.g. an FBA file without afn-researching-quantity — never 0.

_UNIT_FIELDS = ("units_available", "units_inbound", "units_reserved",
                "units_researching", "units_unsellable", "units_inbound_working")


def _text(val) -> str:
    """Cell → stripped string; blank / NaN cells → ''."""
    if val is None or (isinstance(val, float) and math.isnan(val)):
        return ""
    s = str(val).strip()
    return "" if s.lower() == "nan" else s


def _sku_row(asin: str, sku: str, title: str, **units) -> dict:
    """A field left out is 0; a field passed as None stays None (unknown)."""
    row = {"asin": asin, "sku": sku, "title": title}
    for f in _UNIT_FIELDS:
        v = units.get(f, 0)
        row[f] = None if v is None else int(v)
    return row


def _dedupe_skus(rows: list[dict], warnings: list[str]) -> list[dict]:
    """One row per SKU. A SKU listed twice in the same file keeps its last row
    (adding both would double count) and gets a warning. Rows without a SKU
    are keyed by ASIN."""
    out: dict[str, dict] = {}
    times: dict[str, int] = {}
    for r in rows:
        key = r["sku"] or f"(no SKU) {r['asin']}"
        if key in out:
            times[key] = times.get(key, 1) + 1
        out[key] = r
    for key, n in times.items():
        warnings.append(f"SKU {key} is listed {n} times in the file — kept its last row.")
    return list(out.values())


def _aggregate_by_asin(sku_rows: list[dict]) -> dict[str, dict]:
    """{asin: summed units + the SKU (and its title) with the most stock}.
    Stock = available + inbound + reserved; a tie keeps the SKU seen first.
    A field unknown (None) on any of the ASIN's SKUs is unknown for the ASIN."""
    agg: dict[str, dict] = {}
    for r in sku_rows:
        stock = r["units_available"] + r["units_inbound"] + r["units_reserved"]
        a = agg.get(r["asin"])
        if a is None:
            a = agg[r["asin"]] = {f: 0 for f in _UNIT_FIELDS}
            a.update(sku=r["sku"], title=r["title"], _stock=stock)
        elif stock > a["_stock"]:
            a.update(sku=r["sku"], title=r["title"] or a["title"], _stock=stock)
        if not a["title"]:
            a["title"] = r["title"]
        for f in _UNIT_FIELDS:
            a[f] = None if a[f] is None or r[f] is None else a[f] + r[f]
    return agg


def _save_location_snapshot(conn, snapshot_date: str, location: str, sku_rows: list[dict],
                            source: str, update_cols: tuple, warnings: list[str]) -> list[str]:
    """Write one report's rows for one location+date, inside the caller's
    transaction: replace the per-SKU rows and set each ASIN's totals.
    ASINs an earlier import of the same location+date listed but this report
    does not are dropped (with a warning naming them) when this is the
    location's newest report, so the current report is what counts. For an
    older date they are kept (with a warning): that date's report can't be
    downloaded again, and a file picked for the wrong date must not wipe it.
    update_cols: unit columns an existing ASIN row takes from the report
    (sku/title follow too, unless the report leaves them blank).
    Returns the ASINs written."""
    conn.execute("DELETE FROM inventory_snapshot_skus WHERE location=? AND snapshot_date=?",
                 (location, snapshot_date))
    for r in sku_rows:
        try:
            conn.execute("""
                INSERT INTO inventory_snapshot_skus
                    (snapshot_date, location, asin, sku, title, units_available, units_inbound,
                     units_reserved, units_researching, units_unsellable, units_inbound_working, source)
                VALUES (?,?,?,?,?,?,?,?,?,?,?,?)
            """, (snapshot_date, location, r["asin"], r["sku"] or None, r["title"],
                  *(r[f] for f in _UNIT_FIELDS), source))
        except Exception as e:
            warnings.append(f"SKU row skipped ({r['sku'] or r['asin']}/{location}): {e}")

    agg = _aggregate_by_asin(sku_rows)
    set_sql = ", ".join(
        ["sku=COALESCE(NULLIF(excluded.sku, ''), sku)",
         "title=COALESCE(NULLIF(excluded.title, ''), title)"]
        + [f"{c}=excluded.{c}" for c in update_cols])
    written = []
    for asin, a in agg.items():
        try:
            conn.execute(f"""
                INSERT INTO inventory_snapshots
                    (snapshot_date, asin, sku, title, location, units_available, units_inbound,
                     units_reserved, units_researching, units_unsellable, source)
                VALUES (?,?,?,?,?,?,?,?,?,?,'upload')
                ON CONFLICT(asin, location, snapshot_date) DO UPDATE SET {set_sql}
            """, (snapshot_date, asin, a["sku"], a["title"], location, a["units_available"],
                  a["units_inbound"], a["units_reserved"], a["units_researching"],
                  a["units_unsellable"]))
            written.append(asin)
        except Exception as e:
            warnings.append(f"Row skipped ({asin}/{location}): {e}")

    if agg:
        gone = sorted(a for (a,) in conn.execute(
            "SELECT asin FROM inventory_snapshots "
            "WHERE location=? AND snapshot_date=? AND source='upload'",
            (location, snapshot_date)).fetchall() if a not in agg)
        if gone:
            listed = ", ".join(gone[:5]) + (", …" if len(gone) > 5 else "")
            newer = conn.execute(
                "SELECT MAX(snapshot_date) FROM inventory_snapshots "
                "WHERE location=? AND snapshot_date>?", (location, snapshot_date)).fetchone()[0]
            if newer:
                warnings.append(
                    f"{location} {snapshot_date}: {len(gone)} ASIN(s) from the earlier import of "
                    f"this date are not in this file — kept, because {location} has a newer "
                    f"report ({newer}): {listed}")
            else:
                conn.executemany(
                    "DELETE FROM inventory_snapshots "
                    "WHERE location=? AND snapshot_date=? AND asin=? AND source='upload'",
                    [(location, snapshot_date, a) for a in gone])
                warnings.append(
                    f"{location} {snapshot_date}: {len(gone)} ASIN(s) from the earlier import of "
                    f"this date are not in this file and were removed: {listed}. "
                    f"If this was the wrong file, date or location, re-import the right report.")
    return written


_FBA_UPDATE_COLS = ("units_available", "units_inbound", "units_reserved",
                    "units_researching", "units_unsellable")
_AWD_SPM_UPDATE_COLS = ("units_available", "units_inbound")


def import_fba_csv(file_obj, location: str, snapshot_date: str = None) -> tuple[int, list[str]]:
    """
    Parse an Amazon "Manage FBA Inventory" report (one row per SKU) and set
    inventory_snapshots for this location+date: one row per ASIN, summed over
    its SKUs. location must be one of FBA_US, FBA_CA, FBA_UK.
    Returns (ASINs imported, warnings).
    """
    if snapshot_date is None:
        snapshot_date = str(date.today())
    warnings = []
    try:
        df = _csv_to_df(file_obj)
    except Exception as e:
        return 0, [f"Failed to read CSV: {e}"]

    df.columns = [c.strip().lower() for c in df.columns]

    if "asin" not in df.columns:
        return 0, [f"No 'asin' column found. Columns: {list(df.columns)}"]

    def _int(val):
        try:
            v = float(val)
            return 0 if math.isnan(v) else int(v)
        except (TypeError, ValueError):
            return 0

    # Held by Amazon: a report without these columns says nothing about them,
    # so they are stored as unknown (NULL), not as "0 held".
    _held_src = {"units_researching": "afn-researching-quantity",
                 "units_unsellable":  "afn-unsellable-quantity"}
    _missing = [c for c in _held_src.values() if c not in df.columns]
    if _missing:
        warnings.append(f"No {' / '.join(_missing)} column in this report — units Amazon "
                        f"holds there are recorded as unknown for {location} {snapshot_date}.")

    def _held(row, field):
        col = _held_src[field]
        return _int(row.get(col, 0)) if col in df.columns else None

    rows = []
    for _, row in df.iterrows():
        asin = _text(row.get("asin")).upper()
        if not asin:
            continue
        rows.append(_sku_row(
            asin, _text(row.get("sku")), _text(row.get("product-name")),
            units_available=_int(row.get("afn-fulfillable-quantity", 0)),
            units_inbound=(_int(row.get("afn-inbound-shipped-quantity", 0))
                           + _int(row.get("afn-inbound-receiving-quantity", 0))),
            units_reserved=_int(row.get("afn-reserved-quantity", 0)),
            # Not stock you can sell: Amazon is searching for these units
            # (researching) or holds them as damaged/defective (unsellable).
            units_researching=_held(row, "units_researching"),
            units_unsellable=_held(row, "units_unsellable"),
            units_inbound_working=_int(row.get("afn-inbound-working-quantity", 0)),
        ))
    rows = _dedupe_skus(rows, warnings)
    if not rows:
        return 0, warnings

    conn = get_conn()
    with conn:
        written = _save_location_snapshot(conn, snapshot_date, location, rows, "fba",
                                          _FBA_UPDATE_COLS, warnings)
        # auto-populate sku_asin_map
        for r in rows:
            if not r["sku"]:
                continue
            try:
                conn.execute("""
                    INSERT OR IGNORE INTO sku_asin_map (sku, asin, title, source)
                    VALUES (?, ?, ?, ?)
                """, (r["sku"], r["asin"], r["title"], location))
            except Exception as e:
                warnings.append(f"SKU map skipped ({r['sku']}): {e}")
    conn.close()
    return len(written), warnings


def get_snapshot_held_units(location: str, snapshot_date: str) -> dict:
    """What one imported report held for a location+date, from its per-SKU rows:
    {"sku_rows", "researching", "unsellable"}. researching / unsellable are
    None (unknown) when there are no per-SKU rows or the report had no such
    column."""
    conn = get_conn()
    r = conn.execute("""
        SELECT COUNT(*), SUM(units_researching), SUM(units_unsellable)
        FROM inventory_snapshot_skus WHERE location=? AND snapshot_date=?
    """, (location, str(snapshot_date))).fetchone()
    conn.close()
    return {"sku_rows": int(r[0] or 0),
            "researching": None if r[1] is None else int(r[1]),
            "unsellable": None if r[2] is None else int(r[2])}


def import_awd_csv(file_obj, snapshot_date: str = None) -> tuple[int, list[str]]:
    """
    Parse an Amazon AWD inventory CSV (has 4-row metadata header before column names).
    Creates AWD_US and AWD_CN rows per ASIN, summed over its SKUs.
    """
    if snapshot_date is None:
        snapshot_date = str(date.today())
    warnings = []
    try:
        text  = _read_csv_bytes(file_obj)
        lines = text.splitlines()
        # Find the header row (contains "ASIN")
        header_idx = next((i for i, l in enumerate(lines) if "ASIN" in l), None)
        if header_idx is None:
            return 0, ["Could not find header row containing 'ASIN'."]
        first_line = lines[header_idx]
        sep = "\t" if first_line.count("\t") >= first_line.count(",") else ","
        df = pd.read_csv(io.StringIO("\n".join(lines[header_idx:])), dtype=str, sep=sep)
    except Exception as e:
        return 0, [f"Failed to read AWD CSV: {e}"]

    df.columns = [c.strip() for c in df.columns]

    if "ASIN" not in df.columns:
        return 0, [f"No ASIN column found. Columns: {list(df.columns)}"]

    def _int(col):
        if col not in df.columns:
            return pd.Series([0] * len(df))
        return pd.to_numeric(df[col], errors="coerce").fillna(0).astype(int)

    df["_awd_us"]      = _int("Available Units in AWD (US)")
    df["_awd_cn"]      = _int("Available Units in AWD (CN)")
    df["_inbound_awd"] = _int("Inbound to AWD (units)")

    rows = []
    for _, row in df.iterrows():
        asin = _text(row.get("ASIN")).upper()
        if not asin:
            continue
        rows.append({"asin": asin, "sku": _text(row.get("SKU")),
                     "title": _text(row.get("Product Name")),
                     "us": int(row["_awd_us"]), "cn": int(row["_awd_cn"]),
                     "inbound": int(row["_inbound_awd"])})
    rows = _dedupe_skus(rows, warnings)
    if not rows:
        return 0, warnings

    # Inbound to AWD lands in the US warehouse: counted on AWD_US only.
    per_loc = {
        "AWD_US": [_sku_row(r["asin"], r["sku"], r["title"],
                            units_available=r["us"], units_inbound=r["inbound"]) for r in rows],
        "AWD_CN": [_sku_row(r["asin"], r["sku"], r["title"],
                            units_available=r["cn"]) for r in rows],
    }
    conn = get_conn()
    imported = 0
    with conn:
        for loc, loc_rows in per_loc.items():
            imported += len(_save_location_snapshot(conn, snapshot_date, loc, loc_rows, "awd",
                                                    _AWD_SPM_UPDATE_COLS, warnings))
    conn.close()
    return imported, warnings


def _norm_sku(s) -> str:
    """Normalize a SKU for tolerant matching: uppercase, strip, drop zero-width /
    non-breaking spaces, and treat spaces/hyphens as underscores — so a CSV
    cell like 'GIFFTED 063' still matches the stored 'GIFFTED_063'."""
    import re as _re
    s = str(s or "").replace("\u00a0", " ").replace("\u200b", "").strip().upper()
    s = _re.sub(r"[\s\-]+", "_", s)
    s = _re.sub(r"_+", "_", s)
    return s


_OLE2_MAGIC = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"     # Excel 97-2003 (.xls / .xlt)
_ZIP_MAGIC = b"PK\x03\x04"                               # .xlsx

# SPM's stock column: 'StockLevel' in the report they send (Client, SKU, Name,
# StockLevel); 'OnHand' in the older CSV export (+ InTransit / OnOrder).
_SPM_STOCK_COLS = ("stocklevel", "stock level", "onhand", "on hand")


def _spm_to_df(file_obj) -> pd.DataFrame:
    """SPM's stock report as they send it — an Excel 97-2003 file (.xls/.xlt) —
    or an .xlsx or CSV export. First sheet; the header is the first row with a
    'SKU' cell (title rows above it are skipped). All cells as text."""
    raw = file_obj.read()
    if isinstance(raw, str):
        raw = raw.encode("utf-8")
    if raw[:8] == _OLE2_MAGIC or raw[:4] == _ZIP_MAGIC:
        grid = pd.read_excel(io.BytesIO(raw), sheet_name=0, header=None, dtype=str,
                             engine="xlrd" if raw[:8] == _OLE2_MAGIC else "openpyxl")
        head = next((i for i, row in grid.iterrows()
                     if any(str(v).strip().upper() == "SKU" for v in row if pd.notna(v))), None)
        if head is None:
            return pd.DataFrame(columns=[str(c) for c in grid.iloc[0]] if len(grid) else [])
        df = grid.iloc[head + 1:].reset_index(drop=True)
        df.columns = [str(c).strip() if pd.notna(c) else f"col{i}"
                      for i, c in enumerate(grid.iloc[head])]
        return df.dropna(how="all")
    return _csv_to_df(io.BytesIO(raw))


def import_spm_csv(file_obj, snapshot_date: str = None) -> tuple[int, list[str], list[str]]:
    """
    Parse an SPM (UK 3PL) stock report — the Excel file SPM sends (Client, SKU,
    Name, StockLevel) or a CSV/.xlsx export (SKU, Name, OnHand[, InTransit,
    OnOrder]). Returns (imported SKUs, warnings, unmapped_skus).
    Unmapped SKUs need to be resolved via the sku_asin_map table. SKUs mapped
    to the same ASIN are summed into that ASIN's 3PL_UK row. A file without a
    stock column is refused (importing it would set every product to 0).
    """
    if snapshot_date is None:
        snapshot_date = str(date.today())
    warnings = []
    try:
        df = _spm_to_df(file_obj)
    except Exception as e:
        return 0, [f"Failed to read the SPM file: {e}"], []

    df.columns = [str(c).strip() for c in df.columns]
    by_low = {c.lower(): c for c in df.columns}
    sku_col = by_low.get("sku")
    if not sku_col:
        return 0, [f"No SKU column. Columns: {list(df.columns)}"], []
    stock_col = next((by_low[c] for c in _SPM_STOCK_COLS if c in by_low), None)
    if not stock_col:
        return 0, [f"No stock column (StockLevel or OnHand). Columns: {list(df.columns)}"], []
    name_col = by_low.get("name")
    in_cols = [by_low[c] for c in ("intransit", "onorder") if c in by_low]

    # Load existing SKU→ASIN map
    conn = get_conn()
    map_rows = conn.execute("SELECT sku, asin FROM sku_asin_map").fetchall()
    sku_map = {r["sku"]: r["asin"] for r in map_rows}
    # Tolerant fallback: match ignoring case and space/underscore/hyphen slips
    norm_map = {}
    for r in map_rows:
        norm_map.setdefault(_norm_sku(r["sku"]), r["asin"])

    def _int(row, col):
        try:
            v = float(row.get(col, 0) or 0)
            return 0 if math.isnan(v) else int(v)
        except (TypeError, ValueError):
            return 0

    rows = []
    unmapped = []
    for _, row in df.iterrows():
        sku = _text(row.get(sku_col))
        if not sku:
            continue
        asin = sku_map.get(sku) or norm_map.get(_norm_sku(sku))
        if not asin:
            unmapped.append(sku)
            continue
        rows.append(_sku_row(
            asin, sku, _text(row.get(name_col)) if name_col else "",
            units_available=_int(row, stock_col),
            units_inbound=sum(_int(row, c) for c in in_cols),
        ))
    rows = _dedupe_skus(rows, warnings)

    imported = 0
    if rows:
        with conn:
            written = set(_save_location_snapshot(conn, snapshot_date, "3PL_UK", rows, "spm",
                                                  _AWD_SPM_UPDATE_COLS, warnings))
        imported = sum(1 for r in rows if r["asin"] in written)
    conn.close()
    return imported, warnings, list(set(unmapped))


# Walmart's inventory report (Seller Center › WFS › Inventory): the units
# columns it lists, and what each is here.
_WFS_COLS = {"available units": "units_available", "inbound units": "units_inbound",
             "reserved units": "units_reserved", "unavailable units": "units_unsellable"}
_WFS_UPDATE_COLS = ("units_available", "units_inbound", "units_reserved", "units_unsellable")


def import_wfs_report(file_obj, snapshot_date: str = None) -> tuple[int, list[str], list[str]]:
    """Walmart WFS inventory report as Walmart gives it (.xlsx or CSV: Item name,
    GTIN, Item ID, SKU, …, Available units, Reserved units, Inbound units,
    Unavailable units, …) into location WFS_US. SKUs map to ASINs by the
    catalog, else the SKU → ASIN map. Reserved = Walmart orders not shipped;
    Unavailable is kept as unsellable (not counted as stock). A file without
    the units columns is refused. Returns (imported SKUs, warnings, unmapped)."""
    if snapshot_date is None:
        snapshot_date = str(date.today())
    warnings: list[str] = []
    try:
        df = _spm_to_df(file_obj)          # first sheet, header = the row with 'SKU'
    except Exception as e:
        return 0, [f"Failed to read the Walmart file: {e}"], []
    df.columns = [str(c).strip() for c in df.columns]
    by_low = {c.lower(): c for c in df.columns}
    sku_col = by_low.get("sku")
    if not sku_col or "available units" not in by_low:
        return 0, [f"Not a Walmart WFS inventory report (needs SKU and Available units). "
                   f"Columns: {list(df.columns)}"], []
    name_col = by_low.get("item name")

    conn = get_conn()
    cat = {}
    for r in conn.execute("SELECT sku, asin FROM products_catalog "
                          "WHERE COALESCE(sku, '') <> '' AND COALESCE(asin, '') <> ''"):
        cat.setdefault(_norm_sku(r["sku"]), str(r["asin"]).strip().upper())
    mapped = {}
    for r in conn.execute("SELECT sku, asin FROM sku_asin_map"):
        mapped.setdefault(_norm_sku(r["sku"]), str(r["asin"]).strip().upper())

    def _int(row, col):
        try:
            v = float(str(row.get(col, 0) or 0).replace(",", ""))
            return 0 if math.isnan(v) else int(v)
        except (TypeError, ValueError):
            return 0

    rows, unmapped = [], []
    for _, row in df.iterrows():
        sku = _text(row.get(sku_col))
        if not sku:
            continue
        asin = cat.get(_norm_sku(sku)) or mapped.get(_norm_sku(sku))
        if not asin:
            unmapped.append(sku)
            continue
        units = {f: _int(row, by_low[c]) for c, f in _WFS_COLS.items() if c in by_low}
        rows.append(_sku_row(asin, sku, _text(row.get(name_col)) if name_col else "", **units))
    rows = _dedupe_skus(rows, warnings)

    imported = 0
    if rows:
        with conn:
            written = set(_save_location_snapshot(conn, snapshot_date, "WFS_US", rows, "wfs",
                                                  _WFS_UPDATE_COLS, warnings))
        imported = sum(1 for r in rows if r["asin"] in written)
    conn.close()
    return imported, warnings, sorted(set(unmapped))


def import_whcn_csv(file_obj, snapshot_date: str = None) -> tuple[int, list[str]]:
    """
    Parse a simple WH_CN CSV with columns: asin, units (and optionally title).
    """
    if snapshot_date is None:
        snapshot_date = str(date.today())
    warnings = []
    try:
        df = _csv_to_df(file_obj, sep=",")
    except Exception as e:
        return 0, [f"Failed to read CSV: {e}"]
    df.columns = [c.strip().lower() for c in df.columns]
    if "asin" not in df.columns or "units" not in df.columns:
        return 0, [f"Need 'asin' and 'units' columns. Found: {list(df.columns)}"]
    conn = get_conn()
    imported = 0
    with conn:
        for _, row in df.iterrows():
            asin = str(row.get("asin", "")).strip().upper()
            if not asin:
                continue
            try:
                units = int(float(row.get("units", 0) or 0))
            except (ValueError, TypeError):
                units = 0
            title = str(row.get("title", "") or "").strip()
            try:
                conn.execute("""
                    INSERT INTO inventory_snapshots
                        (snapshot_date, asin, title, location, units_available, units_inbound, units_reserved, source)
                    VALUES (?,?,?,'WH_CN',?,0,0,'upload')
                    ON CONFLICT(asin, location, snapshot_date) DO UPDATE SET
                        units_available=excluded.units_available, title=excluded.title
                """, (snapshot_date, asin, title, units))
                imported += 1
            except Exception as e:
                warnings.append(f"WH_CN row skipped ({asin}): {e}")
    conn.close()
    return imported, warnings


def upsert_manual_inventory(asin: str, location: str, units: int, snapshot_date: str = None):
    """Save a single manual inventory entry (Production or WH_CN)."""
    if snapshot_date is None:
        snapshot_date = str(date.today())
    conn = get_conn()
    with conn:
        conn.execute("""
            INSERT INTO inventory_snapshots
                (snapshot_date, asin, location, units_available, units_inbound, units_reserved, source)
            VALUES (?,?,?,?,0,0,'manual')
            ON CONFLICT(asin, location, snapshot_date) DO UPDATE SET
                units_available=excluded.units_available
        """, (snapshot_date, asin, location, units))
    conn.close()


def save_sku_mapping(sku: str, asin: str, title: str = ""):
    conn = get_conn()
    with conn:
        conn.execute("""
            INSERT OR REPLACE INTO sku_asin_map (sku, asin, title, source)
            VALUES (?, ?, ?, 'manual')
        """, (sku, asin, title))
    conn.close()


# ── Queries ───────────────────────────────────────────────────────────────────

def get_latest_inventory() -> pd.DataFrame:
    """
    Return the current rows: each report location (FBA, AWD, 3PL) at its latest
    report — an ASIN that report doesn't list holds nothing there now, so an
    older row of it is not used — and each manual location (MANUAL_LOCATIONS)
    at each ASIN's latest entry (they are entered ASIN by ASIN).
    Columns: asin, location, units_available, units_inbound, units_reserved, snapshot_date, title, sku,
             units_researching, units_unsellable (FBA only; 0 for reports imported before
             they were stored — see _detail_snapshot_keys; NULL when the report had
             no such column)
    """
    manual = ",".join(f"'{m}'" for m in MANUAL_LOCATIONS)
    conn = get_conn()
    df = pd.read_sql_query(f"""
        SELECT s.asin, s.location, s.units_available, s.units_inbound,
               s.units_reserved, s.snapshot_date, s.title, s.sku,
               s.units_researching, s.units_unsellable
        FROM inventory_snapshots s
        INNER JOIN (
            SELECT location, MAX(snapshot_date) AS max_date
            FROM inventory_snapshots
            WHERE location NOT IN ({manual})
            GROUP BY location
        ) latest ON s.location = latest.location
                AND s.snapshot_date = latest.max_date
        UNION ALL
        SELECT s.asin, s.location, s.units_available, s.units_inbound,
               s.units_reserved, s.snapshot_date, s.title, s.sku,
               s.units_researching, s.units_unsellable
        FROM inventory_snapshots s
        INNER JOIN (
            SELECT asin, location, MAX(snapshot_date) AS max_date
            FROM inventory_snapshots
            WHERE location IN ({manual})
            GROUP BY asin, location
        ) latest ON s.asin = latest.asin
                AND s.location = latest.location
                AND s.snapshot_date = latest.max_date
    """, conn)
    conn.close()
    return df


def get_inventory_overview(cost_map: dict, avg_daily_sales: dict,
                           on_the_way: dict | None = None) -> pd.DataFrame:
    """
    Build the wide-format inventory overview table.
    cost_map: {asin: unit cost} — the supplier's price, no freight or duty
      (db.productions.get_unified_unit_cost_map)
    avg_daily_sales: {(asin, marketplace): avg_units_per_day}
    on_the_way: {location: {asin: units}} — shipments on the way that the
      location's report can't list yet (cashflow_module.way_columns), added to
      that location's column and kept in way_<location> (units).
    Returns one row per ASIN with columns for each location + computed metrics.
    """
    inv = get_latest_inventory()
    if inv.empty:
        return pd.DataFrame()

    # Remote Fulfillment: FBA CA rows that repeat the FBA US stock are the US
    # units (the Cash forecast's rule, cashflow_module.ca_mirror_asins). Left
    # out of FBA CA, Total and Value $ — they count once, under FBA US — and
    # kept in narf_ca (units shown) for the page to say so.
    is_ca = inv["location"] == "FBA_CA"
    narf_by_asin: dict = {}
    if is_ca.any():
        from db.cashflow_module import ca_mirror_asins
        conn_m = get_conn()
        try:
            mirrors = {(a, d) for d in inv.loc[is_ca, "snapshot_date"].unique()
                       for a in ca_mirror_asins(conn_m, d)}
        finally:
            conn_m.close()
        is_m = is_ca & pd.Series([(str(a).upper(), d) in mirrors
                                  for a, d in zip(inv["asin"], inv["snapshot_date"])],
                                 index=inv.index)
        for a, av in zip(inv.loc[is_m, "asin"], inv.loc[is_m, "units_available"]):
            narf_by_asin[a] = narf_by_asin.get(a, 0) + int(av or 0)
        inv = inv[~is_m]

    # Pivot: one row per ASIN, one column per location
    pivot = inv.pivot_table(
        index="asin",
        columns="location",
        values="units_available",
        aggfunc="sum",
        fill_value=0,
    ).reset_index()

    pivot_ib = inv.pivot_table(
        index="asin",
        columns="location",
        values="units_inbound",
        aggfunc="sum",
        fill_value=0,
    ).reset_index()

    # Ensure all location columns exist
    for loc in LOCATIONS:
        if loc not in pivot.columns:
            pivot[loc] = 0
        if loc not in pivot_ib.columns:
            pivot_ib[loc] = 0

    # AWD "Inbound to AWD (units)" is owned stock in transit to the AWD
    # warehouse. Fold it into the AWD columns so it's counted in the column,
    # Total and Value — otherwise these units are invisible once the matching
    # manual shipment is (intentionally) excluded, and inventory is undercounted.
    # Walmart's WFS inbound likewise (the Cash forecast counts it as stock).
    _ib_by_asin = pivot_ib.set_index("asin")
    for _loc in AWD_LOCATIONS + ["WFS_US"]:
        if _loc in pivot.columns and _loc in _ib_by_asin.columns:
            pivot[_loc] = pivot.apply(
                lambda r, L=_loc: int(r[L]) + int(_ib_by_asin[L].get(r["asin"], 0) or 0),
                axis=1,
            )

    # Shipments on the way to a location whose report can't list them yet
    # (SPM has no inbound column; FBA CA lists a shipment only after Canadian
    # customs): added to that location's column, as AWD inbound is to AWD.
    for _loc, _by in (on_the_way or {}).items():
        _way = {str(a).upper(): int(u) for a, u in _by.items() if u}
        if not _way or _loc not in pivot.columns:
            continue
        _have = set(pivot["asin"].astype(str).str.upper())
        _new = [a for a in _way if a not in _have]
        if _new:
            pivot = pd.concat([pivot, pd.DataFrame({"asin": _new})], ignore_index=True)
            pivot = pivot.fillna({c: 0 for c in pivot.columns if c != "asin"})
        _col = f"way_{_loc.lower()}"
        pivot[_col] = pivot["asin"].astype(str).str.upper().map(_way).fillna(0).astype(int)
        pivot[_loc] = pivot[_loc].fillna(0).astype(int) + pivot[_col]

    # Attach title — prefer product_name from product_costs (user-defined),
    # fall back to title from inventory snapshots (Amazon CSV placeholder text)
    conn_t = get_conn()
    pc_titles = {
        r["asin"].strip().upper(): r["product_name"]
        for r in conn_t.execute(
            "SELECT asin, product_name FROM product_costs WHERE product_name IS NOT NULL AND product_name != ''"
        ).fetchall()
    }
    conn_t.close()

    snap_titles = (inv[inv["title"].notna() & (inv["title"] != "")]
                   .groupby("asin")["title"].first())
    pivot["narf_ca"] = pivot["asin"].map(narf_by_asin).fillna(0).astype(int)

    pivot["title"] = pivot["asin"].apply(
        lambda a: pc_titles.get(str(a).strip().upper())
                  or snap_titles.get(a, "")
    )

    # Totals
    fba_cols = [c for c in FBA_LOCATIONS if c in pivot.columns]
    awd_cols = [c for c in AWD_LOCATIONS if c in pivot.columns]
    all_avail = fba_cols + awd_cols + ["3PL_UK", "WFS_US", "WH_CN"]
    pivot["total_available"] = pivot[[c for c in all_avail if c in pivot.columns]].sum(axis=1)

    # Value = total units × unit cost (factory cost, no freight or duty)
    pivot["value_usd"] = pivot["asin"].map(cost_map).fillna(0) * pivot["total_available"]

    # Days of stock per FBA marketplace
    mkt_map = {"FBA_US": "amazon.com", "FBA_CA": "amazon.ca", "FBA_UK": "amazon.co.uk"}
    for fba_loc, mkt in mkt_map.items():
        col = f"days_{fba_loc.lower()}"
        def _days(row, fl=fba_loc, m=mkt):
            velocity = avg_daily_sales.get((row["asin"], m), 0)
            if not velocity or velocity <= 0:
                return None
            if fl == "FBA_CA" and row["asin"] in narf_by_asin:
                return None                 # Canada sells it from US stock

            # count FBA live + inbound for that market + relevant AWD
            avail_for_mkt = row.get(fl, 0)
            ib_fba = pivot_ib.set_index("asin").loc[row["asin"], fl] if row["asin"] in pivot_ib.set_index("asin").index else 0
            awd_us = row.get("AWD_US", 0) if m == "amazon.com" else 0
            tpl = row.get("3PL_UK", 0) if m == "amazon.co.uk" else 0
            total = avail_for_mkt + ib_fba + awd_us + tpl
            return round(total / velocity)
        pivot[col] = pivot.apply(_days, axis=1)

    # Held by Amazon, per FBA location: units Amazon is researching (misplaced)
    # or holds as unsellable. Not sellable stock — kept out of total_available,
    # value and days. Known only where that report has per-SKU rows (reports
    # imported before these were stored hold 0, which is not "nothing held")
    # and had the column (NULL otherwise), so held_*/researching_* are
    # NaN = unknown elsewhere.
    known = _detail_snapshot_keys()
    fba_inv = inv[inv["location"].isin(FBA_LOCATIONS)]
    fba_inv = fba_inv[(fba_inv["location"] + "|" + fba_inv["snapshot_date"]).isin(known)]
    for loc in FBA_LOCATIONS:
        sub = fba_inv[fba_inv["location"] == loc].set_index("asin")
        researching = pd.to_numeric(sub["units_researching"], errors="coerce")
        unsellable  = pd.to_numeric(sub["units_unsellable"], errors="coerce")
        pivot[f"researching_{loc.lower()}"] = pivot["asin"].map(researching)
        pivot[f"held_{loc.lower()}"]        = pivot["asin"].map(researching + unsellable)

    return pivot


def _detail_snapshot_keys() -> set[str]:
    """'location|snapshot_date' of every report imported with per-SKU rows."""
    conn = get_conn()
    rows = conn.execute(
        "SELECT DISTINCT location, snapshot_date FROM inventory_snapshot_skus").fetchall()
    conn.close()
    return {f"{r[0]}|{r[1]}" for r in rows}


@st.cache_data(ttl=300, show_spinner=False)
def _avg_daily_sales_cached(days: int, fp: tuple, today: str) -> dict:
    # fp/today are part of the cache key (no leading underscore, or Streamlit
    # would drop them from the key and never invalidate).
    conn = get_conn()
    cutoff = str(date.fromisoformat(today) - timedelta(days=days))
    rows = conn.execute("""
        SELECT asin, marketplace, SUM(quantity) as total_qty
        FROM orders
        WHERE order_date >= ?
        GROUP BY asin, marketplace
    """, (cutoff,)).fetchall()
    conn.close()
    return {(r["asin"], r["marketplace"]): r["total_qty"] / days for r in rows}


def get_avg_daily_sales(days: int = 30) -> dict:
    """
    Compute avg daily units sold per (asin, marketplace) from orders table.
    Returns {(asin, marketplace): avg_units_per_day}

    Cached (keyed on the orders fingerprint + today) so it isn't recomputed on
    every Streamlit rerun; refreshes the instant new orders are imported.
    """
    return _avg_daily_sales_cached(days, _orders_fingerprint(), date.today().isoformat())


def get_sold_units(marketplace: str, start_date: str, end_date: str) -> dict[str, int]:
    """
    Return {asin: total_units_sold} for the given marketplace and date range (inclusive).
    marketplace: e.g. "amazon.com", "amazon.ca", "amazon.co.uk"
    start_date / end_date: "YYYY-MM-DD" strings
    """
    conn = get_conn()
    rows = conn.execute("""
        SELECT asin, SUM(quantity) AS total
        FROM orders
        WHERE marketplace = ?
          AND order_date  >= ?
          AND order_date  <= ?
        GROUP BY asin
    """, (marketplace, start_date, end_date)).fetchall()
    conn.close()
    return {r["asin"]: int(r["total"] or 0) for r in rows}


def get_inventory_alerts(overview: pd.DataFrame) -> list[dict]:
    """Generate alert dicts from the overview DataFrame."""
    alerts = []
    mkt_day_cols = {
        "amazon.com":    "days_fba_us",
        "amazon.ca":     "days_fba_ca",
        "amazon.co.uk":  "days_fba_uk",
    }
    for _, row in overview.iterrows():
        asin  = row["asin"]
        title = str(row.get("title", "") or asin)[:50]

        for mkt, dcol in mkt_day_cols.items():
            days = row.get(dcol)
            if days is None:
                continue
            if days < ALERT_CRITICAL:
                alerts.append({"level": "critical", "asin": asin, "title": title,
                                "market": mkt, "days": days,
                                "msg": f"🔴 {days}d left — ship NOW (too late for new production)"})
            elif days < ALERT_URGENT:
                alerts.append({"level": "urgent", "asin": asin, "title": title,
                                "market": mkt, "days": days,
                                "msg": f"🟠 {days}d left — start production immediately"})
            elif days < ALERT_PLAN:
                alerts.append({"level": "plan", "asin": asin, "title": title,
                                "market": mkt, "days": days,
                                "msg": f"🟡 {days}d left — plan & fund purchase now"})

        # Units Amazon misplaced and is searching for. Usually clears (found
        # or reimbursed); if it lingers, a case gets it moving.
        for loc in FBA_LOCATIONS:
            n = row.get(f"researching_{loc.lower()}")
            if n is None or pd.isna(n) or n < ALERT_RESEARCH:
                continue
            n = int(n)
            alerts.append({"level": "research", "asin": asin, "title": title,
                           "market": LOCATIONS[loc]["marketplace"], "location": loc,
                           "units": n, "days": None,
                           "msg": f"🔎 {n} units in Amazon research at {LOCATIONS[loc]['label']} — "
                                  f"open a case if it does not clear within ~2 weeks"})

        # Aging alert removed — days-of-stock calculation produces false positives
        # for new/seasonal products. Will be re-added using Amazon's actual
        # Inventory Age report (warehouse time per unit) when uploaded.

    # Note: imbalance/overstocked alert removed — inventory cannot be moved between marketplaces

    return sorted(alerts, key=lambda a: {"critical": 0, "urgent": 1, "plan": 2, "imbalance": 3, "aging": 4,
                                             "research": 5}.get(a["level"], 6))
