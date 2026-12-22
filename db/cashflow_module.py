"""
cashflow_module.py — Cash flow forecasting for EOS ONLINE LLC + EOS TRADE LTD
"""
from __future__ import annotations

import calendar

import streamlit as st

from db.database import get_conn as _get_conn_cf
from db import fx as _fx


def _amztx_fp() -> tuple:
    """Change token for amazon_transactions + exchange rates — bumps on
    insert/delete/value change (a tax backfill changes only sales_tax/withheld_tax)
    and on any rate change, so cached aggregates refresh immediately."""
    conn = _get_conn_cf()
    try:
        r = conn.execute(
            "SELECT COUNT(*), COALESCE(MAX(rowid),0), "
            "COALESCE(SUM(net_total),0), COALESCE(SUM(gross_sales),0), "
            "COALESCE(SUM(sales_tax),0), COALESCE(SUM(withheld_tax),0) "
            "FROM amazon_transactions"
        ).fetchone()
        return (int(r[0] or 0), int(r[1] or 0),
                round(float(r[2] or 0), 2), round(float(r[3] or 0), 2),
                round(float(r[4] or 0), 2), round(float(r[5] or 0), 2),
                _fx.fingerprint(conn))
    except Exception:
        return (0, 0, 0.0, 0.0, 0.0, 0.0, None)
    finally:
        conn.close()


COMPANY_LABELS = {
    "LLC": "EOS ONLINE LLC",
    "IL":  "EOS TRADE LTD",
}

# ── Default accounts (seeded on first run) ──────────────────────────────────
_DEFAULT_ACCOUNTS = [
    # (name,           company, currency, current_balance, credit_limit, sort_order)
    ("Amazon",        "LLC",   "USD",    20500.0,   0.0,      1),
    ("BOFA",          "LLC",   "USD",     5000.0,   0.0,      2),
    ("Wise",          "LLC",   "USD",      200.0,   0.0,      3),
    ("Payoneer",      "LLC",   "USD",     2000.0,   0.0,      4),
    ("Walmart",       "LLC",   "USD",      500.0,   0.0,      5),
    ("Mizrahi USD",   "IL",    "USD",     1000.0,   0.0,      6),
    ("Mizrahi NIS",   "IL",    "ILS",  -108000.0, 100000.0,   7),
]

_CATEGORIES = [
    "Amazon Payout",
    "Walmart",
    "Salary",
    "Supplier / COGS",
    "Logistics",
    "Tax - US",
    "Tax - IL",
    "Office / Visa",
    "Loan Payment",
    "Other Income",
    "Other Expense",
]

MONTHS = ["Jan","Feb","Mar","Apr","May","Jun",
          "Jul","Aug","Sep","Oct","Nov","Dec"]


# ── Init ─────────────────────────────────────────────────────────────────────
_SETTING_DEFAULTS = {
    "usd_nis":    "3.62",
    "amz_growth": "25",
    "cf_months":  "12",
    "warn_usd":   "50000",
    "cogs_pct":   "8",
}

def get_setting(conn, key: str) -> str:
    row = conn.execute(
        "SELECT value FROM cashflow_settings WHERE key=?", [key]
    ).fetchone()
    return row[0] if row else _SETTING_DEFAULTS.get(key, "")

def set_setting(conn, key: str, value) -> None:
    conn.execute(
        "INSERT INTO cashflow_settings(key,value) VALUES(?,?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=CURRENT_TIMESTAMP",
        [key, str(value)]
    )
    conn.commit()

def init_cashflow_tables(conn):
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS cashflow_settings (
            key        TEXT PRIMARY KEY,
            value      TEXT NOT NULL,
            updated_at TEXT DEFAULT CURRENT_TIMESTAMP
        );
        CREATE TABLE IF NOT EXISTS cashflow_accounts (
            id              INTEGER PRIMARY KEY AUTOINCREMENT,
            name            TEXT    NOT NULL,
            company         TEXT    NOT NULL,
            currency        TEXT    NOT NULL,
            current_balance REAL    DEFAULT 0,
            credit_limit    REAL    DEFAULT 0,
            sort_order      INTEGER DEFAULT 99,
            updated_at      TEXT    DEFAULT CURRENT_TIMESTAMP,
            balance_date    TEXT,
            is_active       INTEGER DEFAULT 1
        );
        CREATE TABLE IF NOT EXISTS cashflow_items (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            name        TEXT NOT NULL,
            direction   TEXT NOT NULL,          -- 'in' | 'out'
            category    TEXT NOT NULL,
            amount      REAL NOT NULL,
            currency    TEXT NOT NULL,
            frequency   TEXT NOT NULL,          -- 'monthly'|'quarterly'|'annual'|'once'
            company     TEXT NOT NULL DEFAULT 'LLC',  -- 'LLC' | 'IL'
            start_ym    TEXT NOT NULL,          -- 'YYYY-MM'
            end_ym      TEXT,                   -- NULL = forever
            notes       TEXT,
            is_active   INTEGER DEFAULT 1,
            created_at  TEXT DEFAULT CURRENT_TIMESTAMP
        );
        CREATE TABLE IF NOT EXISTS cashflow_snapshots (
            id            INTEGER PRIMARY KEY AUTOINCREMENT,
            account_id    INTEGER NOT NULL,
            snapshot_date TEXT    NOT NULL,
            balance       REAL    NOT NULL,
            notes         TEXT,
            created_at    TEXT DEFAULT CURRENT_TIMESTAMP
        );
        CREATE TABLE IF NOT EXISTS cashflow_completions (
            id           INTEGER PRIMARY KEY AUTOINCREMENT,
            item_id      INTEGER NOT NULL,
            ym           TEXT    NOT NULL,
            completed_at TEXT    DEFAULT CURRENT_TIMESTAMP,
            UNIQUE(item_id, ym)
        );
    """)
    # Migrations
    cols = [r[1] for r in conn.execute("PRAGMA table_info(cashflow_items)").fetchall()]
    if "company" not in cols:
        conn.execute("ALTER TABLE cashflow_items ADD COLUMN company TEXT NOT NULL DEFAULT 'LLC'")
    acc_cols = [r[1] for r in conn.execute("PRAGMA table_info(cashflow_accounts)").fetchall()]
    if "balance_date" not in acc_cols:
        conn.execute("ALTER TABLE cashflow_accounts ADD COLUMN balance_date TEXT")
    conn.commit()
    # Seed default accounts only if table is empty
    if not conn.execute("SELECT 1 FROM cashflow_accounts LIMIT 1").fetchone():
        conn.executemany(
            "INSERT INTO cashflow_accounts(name,company,currency,current_balance,credit_limit,sort_order) "
            "VALUES(?,?,?,?,?,?)",
            _DEFAULT_ACCOUNTS
        )
        conn.commit()


# ── CRUD helpers ──────────────────────────────────────────────────────────────
def get_accounts(conn):
    return conn.execute(
        "SELECT id,name,company,currency,current_balance,credit_limit,sort_order,updated_at,balance_date "
        "FROM cashflow_accounts WHERE is_active=1 ORDER BY sort_order,id"
    ).fetchall()


def update_account_balance(conn, account_id: int, balance: float, balance_date: str = None):
    from datetime import date
    today = date.today().isoformat()
    bdate = balance_date or today
    conn.execute(
        "UPDATE cashflow_accounts SET current_balance=?, updated_at=?, balance_date=? WHERE id=?",
        [balance, today, bdate, account_id]
    )
    conn.execute(
        "INSERT INTO cashflow_snapshots(account_id,snapshot_date,balance) VALUES(?,?,?)",
        [account_id, bdate, balance]
    )
    conn.commit()


def get_items(conn):
    return conn.execute(
        "SELECT id,name,direction,category,amount,currency,frequency,company,start_ym,end_ym,notes "
        "FROM cashflow_items WHERE is_active=1 ORDER BY direction DESC, category, name"
    ).fetchall()


def add_item(conn, name, direction, category, amount, currency,
             frequency, company, start_ym, end_ym, notes):
    conn.execute(
        "INSERT INTO cashflow_items(name,direction,category,amount,currency,frequency,"
        "company,start_ym,end_ym,notes) VALUES(?,?,?,?,?,?,?,?,?,?)",
        [name, direction, category, amount, currency, frequency,
         company, start_ym, end_ym or None, notes or None]
    )
    conn.commit()


def delete_item(conn, item_id: int):
    conn.execute("UPDATE cashflow_items SET is_active=0 WHERE id=?", [item_id])
    conn.commit()


def update_item(conn, item_id: int, name, direction, category, amount,
                currency, frequency, company, start_ym, end_ym, notes):
    conn.execute(
        "UPDATE cashflow_items SET name=?,direction=?,category=?,amount=?,"
        "currency=?,frequency=?,company=?,start_ym=?,end_ym=?,notes=? WHERE id=?",
        [name, direction, category, amount, currency, frequency,
         company, start_ym, end_ym or None, notes or None, item_id]
    )
    conn.commit()


def change_from_month(conn, item_id: int, from_ym: str, new_amount: float):
    """End current item at from_ym-1, create clone starting from_ym with new_amount."""
    item = conn.execute(
        "SELECT name,direction,category,currency,frequency,company,start_ym,notes "
        "FROM cashflow_items WHERE id=?", [item_id]
    ).fetchone()
    if not item:
        return
    name, direction, category, currency, frequency, company, start_ym, notes = item

    # Compute end_ym = one month before from_ym
    y, m = int(from_ym[:4]), int(from_ym[5:7])
    m -= 1
    if m == 0:
        m = 12; y -= 1
    end_ym = f"{y}-{m:02d}"

    # Close existing item
    conn.execute("UPDATE cashflow_items SET end_ym=? WHERE id=?", [end_ym, item_id])
    # Create new item from from_ym with new_amount
    conn.execute(
        "INSERT INTO cashflow_items(name,direction,category,amount,currency,frequency,"
        "company,start_ym,end_ym,notes) VALUES(?,?,?,?,?,?,?,?,?,?)",
        [name, direction, category, new_amount, currency, frequency,
         company, from_ym, None, notes]
    )
    conn.commit()


def add_account(conn, name, company, currency, balance, credit_limit):
    conn.execute(
        "INSERT INTO cashflow_accounts(name,company,currency,current_balance,credit_limit) VALUES(?,?,?,?,?)",
        [name, company, currency, balance, credit_limit]
    )
    conn.commit()


# ── Items applicable to a given YM (for Mark-as-Paid UI) ─────────────────────
def get_items_for_month(conn, ym: str) -> list:
    """Return all active items that fire in the given 'YYYY-MM', with paid flag."""
    fy, fm = int(ym[:4]), int(ym[5:7])
    items       = get_items(conn)
    completions = get_completions_set(conn)
    result = []
    for item in items:
        iid, name, direction, category, amount, currency, frequency, \
            company, start_ym, end_ym, notes = item
        if start_ym and ym < start_ym:
            continue
        if end_ym and ym > end_ym:
            continue
        applies = False
        if frequency == "monthly":
            applies = True
        elif frequency == "quarterly" and start_ym:
            sy, sm = int(start_ym[:4]), int(start_ym[5:7])
            months_elapsed = (fy - sy) * 12 + (fm - sm)
            applies = months_elapsed >= 0 and months_elapsed % 3 == 0
        elif frequency == "annual" and start_ym:
            applies = int(start_ym[5:7]) == fm
        elif frequency == "once":
            applies = ym == start_ym
        if applies:
            result.append({
                "item_id": iid, "name": name, "direction": direction,
                "amount": amount, "currency": currency, "company": company,
                "paid": (iid, ym) in completions,
            })
    return result


# ── Completions (Mark as Paid) ────────────────────────────────────────────────
def mark_item_paid(conn, item_id: int, ym: str):
    conn.execute(
        "INSERT OR IGNORE INTO cashflow_completions(item_id, ym) VALUES(?,?)",
        [item_id, ym]
    )
    conn.commit()


def unmark_item_paid(conn, item_id: int, ym: str):
    conn.execute(
        "DELETE FROM cashflow_completions WHERE item_id=? AND ym=?",
        [item_id, ym]
    )
    conn.commit()


def get_completions_set(conn) -> set:
    """Returns set of (item_id, ym) tuples for all paid items."""
    rows = conn.execute("SELECT item_id, ym FROM cashflow_completions").fetchall()
    return {(r[0], r[1]) for r in rows}


# ── Amazon payout forecast from DB ───────────────────────────────────────────
_TRANSFER_TYPES = (
    "Transfer","Debt","Übertrag","Verbindlichkeit",
    "Transfert","Solde négatif","Transferir","Saldo descubierto",
    "Overboeking","Schuld","Saldo negativo"
)


# AGL logistics charges (international freight: shipping + customs) that Amazon
# deducts from the wallet. They're kept out of the income potential (the user plans
# them as Scheduled Items) and shown as their own rows in the Amazon Deposits tab.
_AGL_SHIPPING = "FBA International Freight Shipping Charge"
_AGL_DUTIES   = "FBA International Freight Duties and Taxes Charge"
_AGL_PRODUCT_DETAILS = (_AGL_SHIPPING, _AGL_DUTIES)


def get_amazon_monthly_net(conn, year: int, usd_nis: float,
                           exclude_agl: bool = True) -> dict[int, float]:
    """Return {month_index: net_payout_usd} for a given year — what Amazon pays out
    for that month's activity: net excl. transfers, with AGL freight added back
    (planned as scheduled items). All advertising, US included, is taken from the
    Amazon balance — the owner's model, and what the data shows once the US copies
    of CA/UK/IE rows are gone (an earlier "US ads go to the card" reading was those
    copies; see amazon_module.remove_us_twin_copies).

    Cached on the amazon_transactions fingerprint (balance-independent), so the
    forecast doesn't re-query the whole year on every rerun / balance save.
    """
    return _amazon_monthly_net_cached(year, usd_nis, exclude_agl, _amztx_fp())


@st.cache_data(ttl=300, show_spinner=False)
def _amazon_monthly_net_cached(year: int, usd_nis: float,
                               exclude_agl: bool, fp: tuple) -> dict[int, float]:
    conn = _get_conn_cf()
    rates = _fx.Rates(conn)
    tt = "','".join(_TRANSFER_TYPES)

    # Base net (includes AGL deductions)
    rows = conn.execute(
        f"SELECT month, currency, SUM(net_total) FROM amazon_transactions "
        f"WHERE year=? AND tx_type NOT IN ('{tt}') GROUP BY month, currency",
        [year]
    ).fetchall()
    result: dict[int, float] = {}
    for month_name, currency, val in rows:
        if month_name not in MONTHS:
            continue
        idx = MONTHS.index(month_name) + 1
        usd = _to_usd(float(val or 0), currency or "USD", usd_nis, rates, (year, idx))
        result[idx] = result.get(idx, 0.0) + usd

    if exclude_agl:
        # Add back AGL charges (they were subtracted from net_total as Service Fee).
        # Net of any reversal and over the same rows as the net above, so
        # potential − get_agl_monthly() is exactly the raw net.
        agl_ph = ",".join("?" * len(_AGL_PRODUCT_DETAILS))
        agl_rows = conn.execute(
            f"SELECT month, currency, -SUM(net_total) FROM amazon_transactions "
            f"WHERE year=? AND tx_type NOT IN ('{tt}') AND product_details IN ({agl_ph}) "
            f"GROUP BY month, currency",
            [year, *_AGL_PRODUCT_DETAILS]
        ).fetchall()
        for month_name, currency, val in agl_rows:
            if month_name not in MONTHS:
                continue
            idx = MONTHS.index(month_name) + 1
            usd = _to_usd(float(val or 0), currency or "USD", usd_nis, rates, (year, idx))
            result[idx] = result.get(idx, 0.0) + usd  # add back

    conn.close()
    return result


def get_amazon_daily_net(year: int, month: int, usd_nis: float) -> dict[int, float]:
    """{day of month: net_usd} — get_amazon_monthly_net's net (transfers out, AGL
    freight added back) of one month, per transaction day. It tells how the month's
    payout spread over its days (see _month_rest_share)."""
    return _amazon_daily_net_cached(year, month, usd_nis, _amztx_fp())


@st.cache_data(ttl=300, show_spinner=False)
def _amazon_daily_net_cached(year: int, month: int, usd_nis: float,
                             fp: tuple) -> dict[int, float]:
    conn = _get_conn_cf()
    try:
        rates = _fx.Rates(conn)
        tt = "','".join(_TRANSFER_TYPES)
        agl_ph = ",".join("?" * len(_AGL_PRODUCT_DETAILS))
        rows = conn.execute(
            f"SELECT CAST(substr(tx_date, 9, 2) AS INTEGER), currency, SUM(net_total) - "
            f"SUM(CASE WHEN product_details IN ({agl_ph}) THEN net_total ELSE 0 END) "
            f"FROM amazon_transactions WHERE year=? AND month=? AND tx_type NOT IN ('{tt}') "
            f"AND tx_date IS NOT NULL GROUP BY 1, 2",
            [*_AGL_PRODUCT_DETAILS, year, MONTHS[month - 1]]).fetchall()
    finally:
        conn.close()
    out: dict[int, float] = {}
    for day, currency, val in rows:
        if day:
            out[int(day)] = out.get(int(day), 0.0) + _to_usd(
                float(val or 0), currency or "USD", usd_nis, rates, (year, month))
    return out


def get_agl_monthly(usd_nis: float) -> dict[str, dict[str, float]]:
    """{'YYYY-MM': {'ship': usd, 'duty': usd}} — AGL international freight Amazon
    took from the balance, split into shipping and customs (duties & taxes). Keyed
    by the report's month, the same month the potential adds it back to.
    Positive = charged; net of any reversal."""
    return _agl_monthly_cached(usd_nis, _amztx_fp())


@st.cache_data(ttl=300, show_spinner=False)
def _agl_monthly_cached(usd_nis: float, fp: tuple) -> dict[str, dict[str, float]]:
    conn = _get_conn_cf()
    rates = _fx.Rates(conn)
    tt = "','".join(_TRANSFER_TYPES)
    agl_ph = ",".join("?" * len(_AGL_PRODUCT_DETAILS))
    rows = conn.execute(
        f"SELECT year, month, product_details, currency, -SUM(net_total) "
        f"FROM amazon_transactions "
        f"WHERE tx_type NOT IN ('{tt}') AND product_details IN ({agl_ph}) "
        f"GROUP BY year, month, product_details, currency",
        list(_AGL_PRODUCT_DETAILS)
    ).fetchall()
    conn.close()
    out: dict[str, dict[str, float]] = {}
    for year, month_name, detail, currency, val in rows:
        if month_name not in MONTHS or year is None:
            continue
        ym = f"{int(year)}-{MONTHS.index(month_name) + 1:02d}"
        slot = out.setdefault(ym, {"ship": 0.0, "duty": 0.0})
        slot["ship" if detail == _AGL_SHIPPING else "duty"] += _to_usd(
            float(val or 0), currency or "USD", usd_nis, rates, ym)
    return out


# Within _TRANSFER_TYPES: money Amazon sent to the bank vs. "debt" rows — the card
# charged when the balance went negative (EU variants also move negative balances
# between marketplaces).
_DEBT_TYPES = ("Debt", "Verbindlichkeit", "Solde négatif", "Saldo descubierto",
               "Schuld", "Saldo negativo")
_DEPOSIT_TYPES = tuple(t for t in _TRANSFER_TYPES if t not in _DEBT_TYPES)


def get_amazon_deposits(usd_nis: float):
    """Every Amazon → bank transfer and every negative-balance card charge in the
    uploaded transaction reports: DataFrame (tx_date, marketplace, currency, amount,
    usd, kind='deposit'|'card'). amount/usd are seen from the bank — positive =
    deposited, negative = charged. Same USD conversion as the forecast base."""
    return _amazon_deposits_cached(usd_nis, _amztx_fp())


@st.cache_data(ttl=300, show_spinner=False)
def _amazon_deposits_cached(usd_nis: float, fp: tuple):
    import pandas as pd
    conn = _get_conn_cf()
    ph = ",".join("?" * len(_TRANSFER_TYPES))
    df = pd.read_sql_query(
        "SELECT tx_date, marketplace, currency, tx_type, -net_total AS amount "
        f"FROM amazon_transactions WHERE tx_type IN ({ph}) AND net_total <> 0 "
        "ORDER BY tx_date", conn, params=list(_TRANSFER_TYPES))
    rates = _fx.Rates(conn)
    conn.close()
    df["kind"] = ["card" if t in _DEBT_TYPES else "deposit" for t in df["tx_type"]]
    df["usd"] = [_to_usd(float(a), c or "USD", usd_nis, rates, d)
                 for a, c, d in zip(df["amount"], df["currency"], df["tx_date"])]
    return df.drop(columns="tx_type")



def get_sales_tax_owed_monthly(usd_nis: float) -> dict[str, dict]:
    """{'YYYY-MM': {"collected", "ads_itc", "owed", "estimated"}} in USD — Canada's
    GST/HST inside the Amazon potential (amazon_module.TAX_OWED_SQL): collected =
    GST/HST Amazon paid out with the sales (owed to CRA), ads_itc = HST paid on CA ad
    invoices (≤ 0, claimable back), owed = collected + ads_itc. Keyed by the report's
    month, like the potential. estimated = share of the collected part that is an
    estimate (rows stored before the tax column existed)."""
    return _sales_tax_owed_cached(usd_nis, _amztx_fp())


@st.cache_data(ttl=300, show_spinner=False)
def _sales_tax_owed_cached(usd_nis: float, fp: tuple) -> dict[str, dict]:
    from db.amazon_module import TAX_COLLECTED_SQL, TAX_AD_ITC_SQL
    conn = _get_conn_cf()
    try:
        rows = conn.execute(
            f"SELECT substr(tx_date, 1, 7), currency, SUM({TAX_COLLECTED_SQL}), "
            f"SUM({TAX_AD_ITC_SQL}), "
            f"SUM(CASE WHEN sales_tax_src = 'estimate' THEN {TAX_COLLECTED_SQL} ELSE 0 END) "
            "FROM amazon_transactions WHERE marketplace = 'CA' GROUP BY 1, 2").fetchall()
        rates = _fx.Rates(conn)
    except Exception:
        conn.close()
        return {}
    conn.close()
    out: dict[str, dict] = {}
    for ym, cur, coll, itc, est in rows:
        if not ym:
            continue
        d = out.setdefault(ym, {"collected": 0.0, "ads_itc": 0.0, "est": 0.0})
        d["collected"] += _to_usd(float(coll or 0), cur or "USD", usd_nis, rates, ym)
        d["ads_itc"] += _to_usd(float(itc or 0), cur or "USD", usd_nis, rates, ym)
        d["est"] += _to_usd(float(est or 0), cur or "USD", usd_nis, rates, ym)
    for d in out.values():
        d["owed"] = d["collected"] + d["ads_itc"]
        d["estimated"] = (d.pop("est") / d["collected"]) if d["collected"] else 0.0
    return out


def _to_usd(amount: float, currency: str, usd_nis: float,
            rates: "_fx.Rates", when=None) -> float:
    """ILS at the owner's own USD/NIS setting; every other currency at the ECB
    monthly average of `when` (db/fx.py — the one source all screens use)."""
    if currency in ("USD", ""):
        return amount
    if currency == "ILS":
        return amount / usd_nis if usd_nis else 0.0
    return rates.to_usd(amount, currency, when)


# ── Forecast engine ───────────────────────────────────────────────────────────
def build_forecast(conn, months_ahead: int, usd_nis: float,
                   amazon_growth: float, balance_date: str = None) -> tuple:
    """
    Returns:
        accounts : list of account rows
        forecast : list of dicts, one per month:
                   { ym, year, month, balances: {account_id: float},
                     total_in, total_out, flows: [...] }

    Items are now linked to a *company* (LLC or IL), not a specific account.
    The forecast distributes each item to the primary account for that
    company+currency combination.
    """
    import calendar
    from datetime import date
    today = date.today()

    # Parse balance_date for proration (default: today)
    if balance_date:
        try:
            _bdate = date.fromisoformat(balance_date[:10])
        except Exception:
            _bdate = today
    else:
        _bdate = today

    accounts    = get_accounts(conn)   # list of tuples
    items       = get_items(conn)
    completions = get_completions_set(conn)  # set of (item_id, ym)

    # Amazon payout history by year — each forecast month uses the same month one
    # year before IT (fallback two years, grown twice, also when that month isn't
    # fully imported yet), so next calendar year's months use this year's actuals,
    # not two-year-old ones. See _base_month.
    _through = tx_complete_through(conn)
    _net_by_year: dict[int, dict[int, float]] = {}

    def _net(y: int) -> dict[int, float]:
        if y not in _net_by_year:
            _net_by_year[y] = get_amazon_monthly_net(conn, y, usd_nis)
        return _net_by_year[y]

    # Amazon account id (first account named "Amazon")
    amazon_acc_id = next(
        (a[0] for a in accounts if a[1].lower() == "amazon"), None
    )

    # Primary account per (company, currency) — used to route item flows
    # Priority: first account in sort_order that matches
    _primary: dict[tuple, int] = {}
    for a in accounts:
        key = (a[2], a[3])   # (company, currency)
        if key not in _primary:
            _primary[key] = a[0]

    # Build month list
    fy, fm = today.year, today.month
    forecast_months = []
    for _ in range(months_ahead):
        forecast_months.append((fy, fm))
        fm += 1
        if fm > 12:
            fm = 1
            fy += 1

    # Running balances per account (start from current balance)
    running = {a[0]: a[4] for a in accounts}

    result = []
    for (fy, fm) in forecast_months:
        ym = f"{fy}-{fm:02d}"
        monthly_flows = []

        # ── Amazon payout ──────────────────────────────────────────────────
        amz_payout_full = max(_base_month(_net, fy, fm, _through, amazon_growth), 0.0)

        # The month that contains balance_date: only what is still to come after
        # it, split the way the same month of the base year came in (a December
        # brings in little after the 21st) — by days only when that month has no
        # usable days.
        split = None
        if _bdate.year == fy and _bdate.month == fm:
            days_in_month = calendar.monthrange(fy, fm)[1]
            prorate = max(days_in_month - _bdate.day, 0) / days_in_month
            got = _month_rest_share(
                _net, lambda yy, mm: get_amazon_daily_net(yy, mm, usd_nis),
                fy, fm, _bdate.day, _through)
            split = {"after": _bdate.isoformat(), "by_days": prorate,
                     "share": got[0] if got else None, "year": got[1] if got else None}
            if got:
                prorate = got[0]
        else:
            prorate = 1.0
        amz_payout_used = amz_payout_full * prorate

        if amazon_acc_id and amz_payout_full:
            # Reference row (not counted in totals)
            monthly_flows.append({
                "name": "Amazon Payout (auto)", "direction": "in",
                "amount": amz_payout_full, "currency": "USD",
                "company": "LLC", "auto": True, "item_id": None,
                "reference": True,
            })
            # Actual row used in calculation
            running[amazon_acc_id] = running.get(amazon_acc_id, 0.0) + amz_payout_used
            monthly_flows.append({
                "name": "Amazon Payout (auto) Left", "direction": "in",
                "amount": amz_payout_used, "currency": "USD",
                "company": "LLC", "auto": True, "item_id": None,
                "reference": False, "split": split,
            })

        # ── Scheduled items ────────────────────────────────────────────────
        for item in items:
            iid, name, direction, category, amount, currency, frequency, \
                company, start_ym, end_ym, notes = item

            if category == "Amazon Payout":
                continue
            if start_ym and ym < start_ym:
                continue
            if end_ym and ym > end_ym:
                continue

            # Does this item fire this month?
            applies = False
            if frequency == "monthly":
                applies = True
            elif frequency == "quarterly":
                if start_ym:
                    sy, sm = int(start_ym[:4]), int(start_ym[5:7])
                    months_elapsed = (fy - sy) * 12 + (fm - sm)
                    applies = months_elapsed >= 0 and months_elapsed % 3 == 0
            elif frequency == "annual":
                if start_ym:
                    applies = int(start_ym[5:7]) == fm
            elif frequency == "once":
                applies = ym == start_ym

            if not applies:
                continue

            is_paid = (iid, ym) in completions

            sign = 1 if direction == "in" else -1

            # Route to primary account for this company+currency
            acc_id = _primary.get((company, currency))
            if acc_id is None:
                # Fallback: any account for this company
                acc_id = next((a[0] for a in accounts if a[2] == company), None)

            if acc_id is not None and not is_paid:
                running[acc_id] = running.get(acc_id, 0.0) + sign * amount

            monthly_flows.append({
                "name": name, "direction": direction, "category": category,
                "amount": amount, "currency": currency,
                "company": company, "auto": False, "item_id": iid,
                "paid": is_paid,
            })

        result.append({
            "ym": ym, "year": fy, "month": fm,
            "balances": dict(running),
            "flows": monthly_flows,
            "total_in":  sum(f["amount"] for f in monthly_flows if f["direction"] == "in"),
            "total_out": sum(f["amount"] for f in monthly_flows if f["direction"] == "out"),
        })

    return accounts, result


# ── Inventory Value Forecast ──────────────────────────────────────────────────
# Stock is priced with the app-wide unified unit cost (get_unified_unit_cost_map:
# BOM manufacturer + service cost, a product cost set in Products where set,
# Sellerboard COGS where there is neither — the supplier's price, no freight).

# Amazon's own inventory reports (one file each; AWD_CN rides in the AWD file
# and gets no vote). The date most of them share — the earlier on a tie, as a
# newer report always counts — is the reference date: a lone later upload, a
# 3PL report or a manual entry doesn't move it. With none, a 3PL report sets
# it; manual entries never do.
_REPORT_LOCATIONS = ("FBA_US", "FBA_CA", "FBA_UK", "AWD_US")
_FBA_LOCS = ("FBA_US", "FBA_CA", "FBA_UK")
_MANUAL_LOCATIONS = ("PRODUCTION", "WH_CN")
# Marketplace → the FBA location its sales come out of. Other marketplaces sell
# stock no location tracks, so their sales don't draw these locations down.
_MARKET_FBA = {"amazon.com": "FBA_US", "amazon.ca": "FBA_CA", "amazon.co.uk": "FBA_UK"}
# A location is read at its own latest report and counted when that report is
# newer than the reference date or at most this many days older (one upload
# round). Older ones are left out: stock moved or sold since would count twice.
# Manual locations apply the rule per ASIN (each is entered on its own date).
_SAME_ROUND_DAYS = 7
# Stock moves from the first location of each pair to the second (AWD → FBA,
# 3PL → FBA). Read more than _PAIR_DAYS apart, units moved in between would be
# in both reports or in neither, so the pair is read at its latest reports that
# are that close (in the same round), else flagged.
_PAIRED_LOCATIONS = (("AWD_US", "FBA_US"), ("3PL_UK", "FBA_UK"))
_PAIR_DAYS = 2
# Where a shipment's goods show up once Amazon / the 3PL sees them coming, in
# matching order (a US shipment to Walmart, goes_to_wfs: WFS_US instead — the
# Walmart report lists inbound). A destination not listed (China, unknown) is never matched: a
# draft counts until it is marked shipped, a shipment on the way until it is
# marked received.
_DRAFT_DEST_LOCATIONS = {
    "US": ("AWD_US", "FBA_US"),
    "CA": ("FBA_CA",),
    "UK": ("3PL_UK", "FBA_UK"),
}
# A shipment (draft, or shipped and not yet received) has arrived once at least
# this share of its units appeared as NEW inbound, ASIN by ASIN, in a report of
# a location that is counted now. New = above what that location still listed
# from before the shipment was created, and above what an earlier shipment that
# arrived since still has listed (inbound that was ever lower in between can't
# be the old one any more); at FBA US also above what left AWD US since (AWD →
# FBA transfers).
_DRAFT_ARRIVED = 0.9
# From this share on, a shipment that hasn't arrived gets a note: part of it may
# have been sent. It still counts in full — inbound that size can also be other
# shipments or AWD → FBA transfers.
_DRAFT_PARTIAL = 0.1
# Locations whose reports list no inbound: goods show up only once received,
# as stock on hand. There New = growth in stock on hand since the last report
# before the shipment was created (less what earlier shipments that arrived
# since brought). Stock sent on in between makes it read low, never high.
_ONHAND_ONLY_LOCATIONS = ("3PL_UK",)
# A shipment on the way longer than this gets a note: it has probably been
# received (FBA can receive one between two reports, never listing it inbound).
_ON_THE_WAY_DAYS = 60

_SOLD_SQL = ("COALESCE(order_status, '') <> 'Cancelled' AND COALESCE(asin, '') <> ''")


# Sales key of Canada orders of a product whose Canada row repeats US stock:
# they ship from FBA US, so they draw US stock down from the FBA US report's
# date (copy_sales_from_us), apart from amazon.ca's own.
CA_FROM_US = "amazon.ca (sold from US stock)"


def copy_sales_from_us(basis: dict, today) -> tuple:
    """(start day, ASINs) for CA_FROM_US: the copies at the latest Canada report
    (basis['ca_copies']) and the FBA US report's date (never after today) —
    also when FBA CA itself is left out. With FBA US not counted the day is
    None: those orders ship from stock that isn't counted, so like amazon.com's
    they are not taken off (sales_key still routes them away from amazon.ca)."""
    from datetime import date
    us = basis["location_dates"].get("FBA_US")
    copies = set(basis.get("ca_copies") or ())
    if not copies:
        return None, set()
    return (min(date.fromisoformat(us), today) if us else None), copies


def sales_key(mkt: str, asin: str, copies: set) -> str:
    """The starts key an order of asin on mkt is drawn under."""
    return CA_FROM_US if mkt == "amazon.ca" and asin in copies else mkt


def sales_market(key: str) -> str:
    """The marketplace of a starts key."""
    return "amazon.ca" if key == CA_FROM_US else key


def sales_starts(basis: dict, today) -> tuple[dict, list]:
    """Marketplaces drawing counted stock down, each from its FBA report's date
    (that day included, never after today), and the ones left out because the
    FBA report they sell from is not counted. Canada orders of copies of US
    stock come under CA_FROM_US (copy_sales_from_us; route rows with
    sales_key)."""
    from datetime import date
    loc_dates = basis["location_dates"]
    starts = {mkt: min(date.fromisoformat(loc_dates[loc]), today)
              for mkt, loc in _MARKET_FBA.items() if loc in loc_dates}
    left_out = sorted(mkt for mkt, loc in _MARKET_FBA.items() if loc not in loc_dates)
    us_from, _ = copy_sales_from_us(basis, today)
    if us_from:
        starts[CA_FROM_US] = us_from
    return starts, left_out


def orders_imported_to(conn, mkts) -> dict[str, str]:
    """How far each marketplace's orders are imported: its latest order day, or
    the day of its last fresh import if later (db/importer.py records it).
    That day is partial. Marketplaces with neither are left out."""
    import json
    try:
        _cov = conn.execute(
            "SELECT value FROM app_settings WHERE key='orders_import_coverage'").fetchone()
        recorded = json.loads(_cov[0]) if _cov else {}
    except Exception:
        recorded = {}
    imported_to: dict[str, str] = {}
    for mkt in mkts:
        last = conn.execute("SELECT MAX(order_date) FROM orders WHERE marketplace = ?",
                            [mkt]).fetchone()[0]
        stamp = str(recorded.get(mkt) or "")[:10]
        if last or stamp:
            imported_to[mkt] = max(last or "", stamp)
    return imported_to


def _narf_mirrors(ca_rows: dict, us_rows: dict) -> set:
    """ASINs whose FBA_CA row repeats the FBA_US row of the same day (Remote
    Fulfillment / NARF).

    For ASINs sold in Canada from US stock, Amazon copies the US quantity into
    the Canada inventory report: the same physical units. Rows are
    {asin: (available, inbound, reserved)}. A mirror has the same inbound and a
    total within 5 units or 2% (the tolerance of the pick & pack fee check in
    db/fba_fees.py); real Canada stock differs in inbound or available."""
    out = set()
    for a, (cav, cib, crs) in ca_rows.items():
        if a not in us_rows:
            continue
        uav, uib, urs = us_rows[a]
        ca, us = cav + cib + crs, uav + uib + urs
        if ca > 0 and us > 0 and cib == uib and abs(ca - us) <= max(5, 0.02 * max(ca, us)):
            out.add(a)
    return out


def _days_apart(a: str, b: str) -> int:
    import datetime as _dt
    return abs((_dt.date.fromisoformat(a) - _dt.date.fromisoformat(b)).days)


def _report_rows(conn, locations=None) -> tuple[dict, dict]:
    """Every inventory report row, {(location, date): {ASIN: (available,
    inbound, reserved)}}, and each location's report dates (ascending)."""
    where, args = "", []
    if locations:
        where = f"WHERE location IN ({','.join('?' * len(locations))}) "
        args = list(locations)
    every: dict[tuple, dict] = {}
    for loc, day, a, av, ib, rs in conn.execute(
            "SELECT location, snapshot_date, UPPER(asin), SUM(COALESCE(units_available, 0)), "
            "SUM(COALESCE(units_inbound, 0)), SUM(COALESCE(units_reserved, 0)) "
            f"FROM inventory_snapshots {where}"
            "GROUP BY location, snapshot_date, UPPER(asin)", args).fetchall():
        every.setdefault((loc, day), {})[a] = (av or 0, ib or 0, rs or 0)
    days_of: dict[str, list] = {}
    for loc, day in sorted(every):
        days_of.setdefault(loc, []).append(day)
    return every, days_of


def canada_shipments(conn) -> dict:
    """UPPER(asin) → [(created day, received day or None)] of every shipment to
    Canada (draft or shipped) that holds it: the only way Canada gets stock of
    its own."""
    has_received = "received_at" in {r[1] for r in conn.execute("PRAGMA table_info(shipments)")}
    out: dict[str, list] = {}
    for asin, created, received in conn.execute(f"""
        SELECT DISTINCT pc.asin, substr(sh.created_at, 1, 10),
               {"substr(sh.received_at, 1, 10)" if has_received else "NULL"}
        FROM shipments sh
        JOIN shipment_lines sl ON sl.shipment_id = sh.id
        JOIN (SELECT UPPER(sku) AS usku, MAX(UPPER(asin)) AS asin FROM products_catalog
              WHERE COALESCE(sku, '') <> '' GROUP BY UPPER(sku)) pc ON pc.usku = UPPER(sl.sku)
        WHERE UPPER(TRIM(COALESCE(sh.destination, ''))) = 'CA'
          AND sh.status IN ('draft', 'shipped') AND pc.asin IS NOT NULL"""):
        out.setdefault(asin, []).append((created or "", received))
    return out


def ca_report_without_us(conn) -> str | None:
    """The latest FBA CA report day when no FBA US report has that day, else None.
    Copies of US stock (Remote Fulfillment) are told apart by the US report of
    the same day; without one they are judged from earlier reports."""
    ca = conn.execute("SELECT MAX(snapshot_date) FROM inventory_snapshots "
                      "WHERE location = 'FBA_CA'").fetchone()[0]
    if not ca:
        return None
    us = conn.execute("SELECT 1 FROM inventory_snapshots WHERE location = 'FBA_US' "
                      "AND snapshot_date = ? LIMIT 1", (ca,)).fetchone()
    return None if us else ca


_US_CA_MARKETS = {"amazon.com": "amazon.com", "amazon.ca": "amazon.ca",
                  "US": "amazon.com", "CA": "amazon.ca"}
# Sales per day used to allow for the gap between two downloads of one day:
# the average over this many full days before the report day.
_MIRROR_RATE_DAYS = 7


def us_ca_daily_sales(rows, days) -> dict:
    """{day: {UPPER(asin): units a day}} sold on amazon.com + amazon.ca (the
    marketplaces selling a Canada copy's US units) over the _MIRROR_RATE_DAYS
    full days before each day. rows: (order day, marketplace, asin, units)."""
    import datetime as _dt
    days = sorted(set(days))
    if not days:
        return {}
    by_day: dict[str, dict[str, float]] = {}
    for d, m, a, u in rows:
        if m in _US_CA_MARKETS and a and u:
            row = by_day.setdefault(str(d)[:10], {})
            row[str(a).upper()] = row.get(str(a).upper(), 0.0) + float(u)
    out: dict[str, dict[str, float]] = {}
    for day in days:
        d0 = _dt.date.fromisoformat(day)
        tot: dict[str, float] = {}
        for k in range(1, _MIRROR_RATE_DAYS + 1):
            for a, u in by_day.get((d0 - _dt.timedelta(days=k)).isoformat(), {}).items():
                tot[a] = tot.get(a, 0.0) + u
        out[day] = {a: u / _MIRROR_RATE_DAYS for a, u in tot.items()}
    return out


def mirror_sales_rates(conn, days_of: dict) -> dict:
    """us_ca_daily_sales for the days both FBA US and FBA CA reported ({} with
    no orders table)."""
    import datetime as _dt
    import sqlite3 as _sq
    days = sorted(set(days_of.get("FBA_CA", [])) & set(days_of.get("FBA_US", [])))
    if not days:
        return {}
    lo = (_dt.date.fromisoformat(days[0]) - _dt.timedelta(days=_MIRROR_RATE_DAYS)).isoformat()
    try:
        # plain order_date bounds (index): a time part sorts after its own day
        rows = conn.execute(
            f"SELECT substr(order_date, 1, 10), marketplace, UPPER(asin), "
            f"SUM(COALESCE(quantity, 0)) FROM orders WHERE order_date >= ? AND order_date < ? "
            f"AND {_SOLD_SQL} AND marketplace IN ({','.join('?' * len(_US_CA_MARKETS))}) "
            f"GROUP BY 1, 2, 3", (lo, days[-1], *_US_CA_MARKETS)).fetchall()
    except _sq.OperationalError:
        return {}
    return us_ca_daily_sales(rows, days)


# A copy on a same-day pair may differ by what sold between the two downloads
# (minutes or hours): this share of a day of its US + Canada sales.
_MIRROR_GAP_DAYS = 0.5


def own_stock_possible(ca_ship: dict, asin: str, since: str, upto: str) -> bool:
    """A shipment to Canada holding asin (canada_shipments) created by upto and
    not received before since: it could have brought Canada stock of its own."""
    return any(c <= upto and (r is None or r > since) for c, r in ca_ship.get(asin, ()))


def _mirror_finder(every: dict, days_of: dict, near_days: int = _SAME_ROUND_DAYS,
                   ca_ship: dict | None = None, rates: dict | None = None):
    """mirrors_for(ca_day) → the ASINs of the FBA CA report of ca_day that
    repeat FBA US stock (Remote Fulfillment, _narf_mirrors): the US units, not
    Canada's. The one rule for every screen (Cash forecast, Stock overview,
    Stock-outs, FBA fees).

    Judged against the US report of the same day. The two are downloaded
    apart (minutes or hours), so an ASIN that was a mirror on the common day
    before stays one while its inbound is equal and its total is within
    _MIRROR_GAP_DAYS of a day of its US + Canada sales (rates,
    mirror_sales_rates) if that is more than 5 units / 2% — unless Canada may
    have got stock of its own since: a shipment to Canada (ca_ship) not
    received before that day, or a Canada report in between listing an
    inbound that is neither day's US inbound.

    Without a US report of the same day, by the days both reported around it
    (common days):
    - a mirror on the common day before AND the one after stays a mirror (the
      US inbound may have changed in between; real Canada stock arriving and
      gone again between two reports is not a case worth the risk);
    - a mirror on only one of them (Canada stock came or went in between) is
      a mirror on ca_day while its inbound is a US inbound (of those days or
      the nearest US report): one that got its own Canada stock lists
      Canada's inbound;
    - a mirror on the common day before with none after (the newest Canada
      report uploaded alone) also stays a mirror when no shipment to Canada
      (ca_ship, canada_shipments) can have brought stock of its own: one
      created by ca_day and not received by that day before. US inbound moves
      between rounds, so the inbound test alone would count US units twice;
    - on that newest report alone, a row that grew past the Canada row of the
      common day before (by more than 5 units / 2%) with no such shipment is a
      copy too, if the US held stock of it then or in the nearest US report:
      Canada's own stock only grows from shipments to Canada (an ASIN that
      turned into a copy after the last common day);
    - plus ASINs that match the nearest US report within near_days (a mirror is
      exact on its own day, so a wider tolerance would take in real Canada
      stock).
    Common days are worked out oldest first, each from the one before (no
    recursion)."""
    us_days = days_of.get("FBA_US", [])
    ca_days = days_of.get("FBA_CA", [])
    common = sorted(set(ca_days) & set(us_days))
    cache: dict[str, set] = {}

    def own_inbound_between(a: str, lo: str, hi: str) -> bool:
        """A Canada-only report strictly between lo and hi lists a's inbound as
        neither day's US inbound: Canada's own inbound."""
        us_ib = {every[("FBA_US", d)].get(a, (0, 0, 0))[1] for d in (lo, hi)}
        return any(lo < x < hi and x not in us_days and a in every[("FBA_CA", x)]
                   and every[("FBA_CA", x)][a][1] not in us_ib for x in ca_days)

    def common_day(day: str, prev: str | None) -> set:
        ca_rows, us_rows = every.get(("FBA_CA", day), {}), every[("FBA_US", day)]
        found = _narf_mirrors(ca_rows, us_rows)
        if prev is None or rates is None:
            return found
        rate = rates.get(day, {})
        for a in cache[prev] - found:
            if a not in ca_rows or a not in us_rows:
                continue
            ca, us = sum(ca_rows[a]), sum(us_rows[a])
            if not (ca > 0 and us > 0 and ca_rows[a][1] == us_rows[a][1]
                    and abs(ca - us) <= max(5, 0.02 * max(ca, us),
                                            _MIRROR_GAP_DAYS * rate.get(a, 0))):
                continue
            if ca_ship is not None and own_stock_possible(ca_ship, a, prev, day):
                continue
            if own_inbound_between(a, prev, day):
                continue
            found.add(a)
        return found

    def fill_common(upto: str) -> None:
        prev = None
        for x in common:
            if x > upto:
                break
            if x not in cache:
                cache[x] = common_day(x, prev)
            prev = x

    def mirrors_for(ca_day: str) -> set:
        if ca_day in cache:
            return cache[ca_day]
        if ca_day in us_days:
            fill_common(ca_day)
            return cache[ca_day]
        ca_rows = every.get(("FBA_CA", ca_day), {})
        near = sorted((x for x in us_days if _days_apart(x, ca_day) <= near_days),
                      key=lambda x: (_days_apart(x, ca_day), x))
        before = [x for x in common if x < ca_day][-1:]
        after = [x for x in common if x > ca_day][:1]
        if before + after:
            fill_common((before + after)[-1])
        sides = [cache[x] for x in before + after]
        us_ib = [every[("FBA_US", d)] for d in before + after + near[:1]]
        both = set.intersection(*sides) if len(sides) == 2 else set()
        either = set().union(*sides)
        found = {a for a in either if a in ca_rows and (
            a in both
            or any(r.get(a, (0, 0, 0))[1] == ca_rows[a][1] for r in us_ib)
            or (ca_ship is not None and before and not after
                and a in sides[0] and not own_stock_possible(ca_ship, a, before[0], ca_day)))}
        if ca_ship is not None and before and not after:
            prev = every[("FBA_CA", before[0])]
            us_have = [every[("FBA_US", d)] for d in before + near[:1]]
            for a, row in ca_rows.items():
                now_t, was_t = sum(row), sum(prev.get(a, (0, 0, 0)))
                if (a not in found and now_t > was_t + max(5, 0.02 * now_t)
                        and any(sum(r.get(a, (0, 0, 0))) > 0 for r in us_have)
                        and not own_stock_possible(ca_ship, a, before[0], ca_day)):
                    found.add(a)
        if near:
            found |= _narf_mirrors(ca_rows, every[("FBA_US", near[0])])
        cache[ca_day] = found
        return found
    return mirrors_for


def ca_mirror_asins(conn, ca_day: str) -> set:
    """ASINs of the FBA CA report of ca_day that repeat FBA US stock (Remote
    Fulfillment) — the same rule as the Cash forecast stock value. Upper case."""
    every, days_of = _report_rows(conn, ("FBA_US", "FBA_CA"))
    if ("FBA_CA", ca_day) not in every:
        return set()
    return _mirror_finder(every, days_of, ca_ship=canada_shipments(conn),
                          rates=mirror_sales_rates(conn, days_of))(ca_day)


def _next_month_start(y: int, m: int) -> str:
    return f"{y + (m == 12)}-{m % 12 + 1:02d}-01"


def _month_last_day(y: int, m: int) -> str:
    import calendar
    return f"{y}-{m:02d}-{calendar.monthrange(y, m)[1]:02d}"


def get_inventory_value_basis(conn) -> dict:
    """What the Cash Forecast's stock value starts from.

    On hand: available + inbound, each location at its own latest report
    (manual locations: each ASIN's latest entry); units_by_location =
    {loc: {asin: units}} of what is counted. FBA 'reserved' is left out
    (out['reserved']): it is mostly customer orders placed before the report
    day and not shipped yet — units already sold, while the sales taken off
    start on the report day. by_location_parts: {loc: {available, inbound,
    reserved}} at unit cost (counted rows). snapshot_date is the
    reference date (see _REPORT_LOCATIONS); location_dates the date each counted
    location is read at. A location — or a manual ASIN — more than
    _SAME_ROUND_DAYS older than the reference goes to 'stale', not counted.
    FBA_CA rows that mirror FBA_US (Remote Fulfillment) go to 'narf', not counted.

    Incoming: shipments not in the reports yet (cartons × carton_units) — drafts
    (kind 'draft') and shipped ones not marked received (kind 'in_transit').
    One that arrived (see _DRAFT_ARRIVED) is held by the reports: status
    'arrived', not counted. One partly showing as new inbound gets status
    'partial', one whose products are listed as inbound in that size but not as
    new 'unclear' (both a note); they still count in full. incoming_value /
    incoming_units_by_asin = what is counted, split into draft_value and
    transit_value. pairs_aligned / pair_gaps: see _PAIRED_LOCATIONS.
    """
    import datetime as _dt
    from db.productions import get_unified_unit_cost_map
    cost = get_unified_unit_cost_map()

    def uc(asin) -> float:
        return float(cost.get(str(asin or "").upper(), 0) or 0)

    out = {"snapshot_date": None, "onhand_value": 0.0, "onhand_units": 0,
           "units_by_asin": {}, "units_by_location": {}, "by_location": {},
           "location_dates": {},
           "narf": {"asins": [], "units": 0, "value": 0.0},
           "stale": [], "incoming": [], "incoming_value": 0.0, "incoming_units_by_asin": {},
           "draft_value": 0.0, "transit_value": 0.0,
           "reserved": {"units": 0, "value": 0.0}, "by_location_parts": {},
           "pairs_aligned": [], "pair_gaps": [], "freight_in_cost": False,
           "ca_without_us": ca_report_without_us(conn)}

    every, days_of = _report_rows(conn)
    ca_ship = canada_shipments(conn)
    mirrors_for = _mirror_finder(every, days_of, ca_ship=ca_ship,
                                 rates=mirror_sales_rates(conn, days_of))

    latest = {loc: days[-1] for loc, days in days_of.items()}
    # Copies at the latest Canada report, counted or left out: their Canada
    # orders ship from US stock (copy_sales_from_us).
    out["ca_copies"] = sorted(mirrors_for(latest["FBA_CA"])) if "FBA_CA" in latest else []
    votes = [latest[loc] for loc in _REPORT_LOCATIONS if loc in latest] \
        or ([latest["3PL_UK"]] if "3PL_UK" in latest else [])
    ref = min(votes, key=lambda d: (-votes.count(d), d)) if votes else None
    out["snapshot_date"] = ref
    if not ref:
        return out
    cutoff = (_dt.date.fromisoformat(ref) - _dt.timedelta(days=_SAME_ROUND_DAYS)).isoformat()

    # What each location contributes: report locations by their latest report,
    # manual ones by each ASIN's latest entry.
    counted: dict[str, dict] = {}
    stale: dict[str, dict] = {}
    for loc, days in days_of.items():
        if loc in _MANUAL_LOCATIONS:
            per_asin: dict[str, tuple] = {}
            for day in days:                                   # ascending → latest wins
                for a, v in every[(loc, day)].items():
                    per_asin[a] = (day, v)
            for a, (day, v) in per_asin.items():
                bucket = counted if day >= cutoff else stale
                b = bucket.setdefault(loc, {"date": day, "rows": {}})
                b["date"] = max(b["date"], day)
                b["rows"][a] = v
        else:
            day = days[-1]
            (counted if day >= cutoff or loc in NOT_FOR_AMAZON else stale)[loc] = \
                {"date": day, "rows": every[(loc, day)]}

    # Paired locations read in step (see _PAIRED_LOCATIONS).
    for up, down in _PAIRED_LOCATIONS:
        if up not in counted or down not in counted or \
                _days_apart(counted[up]["date"], counted[down]["date"]) <= _PAIR_DAYS:
            continue
        close = [(du, dd) for du in days_of[up] for dd in days_of[down]
                 if du >= cutoff and dd >= cutoff and _days_apart(du, dd) <= _PAIR_DAYS]
        if close:
            du, dd = max(close, key=lambda p: (min(p), max(p)))
            for loc, day in ((up, du), (down, dd)):
                if counted[loc]["date"] != day:
                    out["pairs_aligned"].append(
                        {"location": loc, "date": day, "newer": counted[loc]["date"],
                         "with": down if loc == up else up})
                counted[loc] = {"date": day, "rows": every[(loc, day)]}
        else:
            out["pair_gaps"].append({"from": up, "from_date": counted[up]["date"],
                                     "to": down, "to_date": counted[down]["date"]})

    def held(v) -> float:
        """Units a row counts as stock: available + inbound (not reserved)."""
        return v[0] + v[1]

    for loc, b in stale.items():
        skip = mirrors_for(b["date"]) if loc == "FBA_CA" else set()
        units = sum(held(v) for a, v in b["rows"].items() if a not in skip)
        if units > 0:
            out["stale"].append({
                "location": loc, "date": b["date"], "units": int(units),
                "products": sum(1 for a, v in b["rows"].items() if a not in skip and held(v) > 0),
                "manual": loc in _MANUAL_LOCATIONS,
                "value": sum(held(v) * uc(a) for a, v in b["rows"].items() if a not in skip)})
    out["stale"].sort(key=lambda s: s["location"])

    for loc, b in counted.items():
        out["location_dates"][loc] = b["date"]
        skip = mirrors_for(b["date"]) if loc == "FBA_CA" else set()
        parts = out["by_location_parts"].setdefault(
            loc, {"available": 0.0, "inbound": 0.0, "reserved": 0.0})
        for a, v in b["rows"].items():
            units = held(v)
            if a in skip:
                out["narf"]["asins"].append(a)
                out["narf"]["units"] += int(units)
                out["narf"]["value"] += units * uc(a)
                continue
            out["onhand_value"] += units * uc(a)
            out["onhand_units"] += int(units)
            out["units_by_asin"][a] = out["units_by_asin"].get(a, 0) + units
            _ul = out["units_by_location"].setdefault(loc, {})
            _ul[a] = _ul.get(a, 0) + units
            out["by_location"][loc] = out["by_location"].get(loc, 0.0) + units * uc(a)
            for k, u in zip(("available", "inbound", "reserved"), v):
                parts[k] += u * uc(a)
            if loc in _FBA_LOCS:                          # Amazon's reserved only
                out["reserved"]["units"] += int(v[2])
                out["reserved"]["value"] += v[2] * uc(a)
    out["narf"]["asins"].sort()
    # FBA CA left out: a copy of its (older) report that a shipment to Canada
    # may have given stock of its own since sells that stock, not US stock.
    if "FBA_CA" not in counted and "FBA_US" in counted and "FBA_CA" in latest:
        out["ca_copies"] = [a for a in out["ca_copies"] if not own_stock_possible(
            ca_ship, a, latest["FBA_CA"], counted["FBA_US"]["date"])]

    try:
        from products import get_cost_map_db
        held = set(out["units_by_asin"])
        out["freight_in_cost"] = any(
            (e.get("shipping_cost") or 0) + (e.get("customs_cost") or 0) > 0
            for a, e in get_cost_map_db().items() if str(a).upper() in held)
    except Exception:
        pass

    # ── Incoming: drafts + shipments on the way ───────────────────────────────
    def inbound(loc: str, day: str, a: str) -> float:
        rows = every.get((loc, day), {})
        if a not in rows or (loc == "FBA_CA" and a in mirrors_for(day)):
            return 0.0
        return rows[a][1]

    # One catalog row per SKU (a SKU listed twice must not double the units).
    # A DB without received_at (not migrated) has no shipment on the way.
    _sh_cols = {r[1] for r in conn.execute("PRAGMA table_info(shipments)")}
    has_received = "received_at" in _sh_cols
    drows = conn.execute(f"""
        SELECT sh.id, sh.name, sh.destination, sh.created_at, sh.status, sh.updated_at,
               {"sh.address" if "address" in _sh_cols else "NULL"},
               pc.asin, SUM(sl.num_cartons * COALESCE(pc.carton_units, 0))
        FROM shipments sh
        JOIN shipment_lines sl ON sl.shipment_id = sh.id
        LEFT JOIN (SELECT UPPER(sku) AS usku, MAX(UPPER(asin)) AS asin,
                          MAX(carton_units) AS carton_units
                   FROM products_catalog WHERE COALESCE(sku, '') <> ''
                   GROUP BY UPPER(sku)) pc ON pc.usku = UPPER(sl.sku)
        WHERE sh.status = 'draft'
              {"OR (sh.status = 'shipped' AND sh.received_at IS NULL)" if has_received else ""}
        GROUP BY sh.id, pc.asin
        ORDER BY sh.created_at, sh.id
    """).fetchall()
    drafts: dict[int, dict] = {}
    for sid, name, dest, created, status, updated, address, asin, units in drows:
        transit = status == "shipped"
        d = drafts.setdefault(sid, {"id": sid, "name": name, "destination": dest,
                                    "address": address,
                                    "created": (created or "")[:10],
                                    "kind": "in_transit" if transit else "draft",
                                    "shipped": (updated or "")[:10] if transit else None,
                                    "by_asin": {}})
        if asin and units:
            d["by_asin"][asin] = d["by_asin"].get(asin, 0) + units

    # (loc, asin) → [(report day, units)] that earlier drafts were matched to.
    claimed: dict[tuple, list] = {}

    def lowest_inbound(loc: str, a: str, d_from: str, d_to: str) -> float:
        """Inbound listed in every report from d_from to d_to: what can still be
        left of inbound listed on d_from (inbound only ever leaves)."""
        return min((inbound(loc, x, a) for x in days_of.get(loc, []) if d_from <= x <= d_to),
                   default=0.0)

    def new_inbound(loc: str, day: str, a: str, created: str) -> float:
        """Inbound on `day` above what can still be left of the inbound the
        location listed before the draft was created, and of the inbound
        earlier drafts were matched to since."""
        before = [x for x in days_of.get(loc, []) if x < created]
        base_day = before[-1] if before else ""
        base = lowest_inbound(loc, a, base_day, day) if base_day else 0.0
        taken = sum(min(u, lowest_inbound(loc, a, cday, day))
                    for cday, u in claimed.get((loc, a), []) if base_day < cday <= day)
        moved = awd_outflow(a, base_day, day) if loc == "FBA_US" and base_day else 0.0
        return max(0.0, inbound(loc, day, a) - base - taken - moved)

    def new_onhand(loc: str, day: str, a: str, created: str) -> float:
        """For a location that lists no inbound (_ONHAND_ONLY_LOCATIONS): stock
        on `day` above the last report before the shipment was created, less
        what earlier shipments matched to it since brought. With no report
        before, there is nothing to measure from: 0."""
        before = [x for x in days_of.get(loc, []) if x < created]
        if not before:
            return 0.0
        tot = lambda x: sum(every.get((loc, x), {}).get(a, (0, 0, 0)))
        taken = sum(u for cday, u in claimed.get((loc, a), []) if before[-1] < cday <= day)
        return max(0.0, tot(day) - tot(before[-1]) - taken)

    def awd_outflow(a: str, d_from: str, d_to: str) -> float:
        """Units AWD US held less on d_to than on d_from: sent on to FBA US,
        where they show as inbound — not a new shipment."""
        awd = days_of.get("AWD_US", [])
        b0 = [x for x in awd if x <= d_from]
        b1 = [x for x in awd if x <= d_to]
        if not b0 or not b1 or b0[-1] == b1[-1]:
            return 0.0
        tot = lambda x: sum(every[("AWD_US", x)].get(a, (0, 0, 0)))
        return max(0.0, tot(b0[-1]) - tot(b1[-1]))

    def match(by_asin: dict, locs, day_of, created: str) -> tuple[float, list]:
        matched, claims = 0.0, []
        for a, u in by_asin.items():
            need = u
            for loc in locs:
                day = day_of(loc)
                if not day or need <= 0:
                    continue
                new = new_onhand if loc in _ONHAND_ONLY_LOCATIONS else new_inbound
                take = min(need, new(loc, day, a, created))
                if take > 0:
                    claims.append(((loc, day, a), take))
                    need -= take
            matched += u - need
        return matched, claims

    for d in drafts.values():
        units = sum(d["by_asin"].values())
        value = sum(u * uc(a) for a, u in d["by_asin"].items())
        dest = (d["destination"] or "").strip().upper()
        # Only locations counted now: a report that is left out holds nothing.
        to_wfs = dest == "US" and goes_to_wfs(d["name"], d.get("address"))
        dest_locs = ("WFS_US",) if to_wfs else _DRAFT_DEST_LOCATIONS.get(dest, ())
        locs = [loc for loc in dest_locs
                if loc in out["location_dates"] and loc not in _MANUAL_LOCATIONS]
        entry = {"id": d["id"], "name": d["name"], "destination": d["destination"],
                 "created": d["created"], "kind": d["kind"], "shipped": d["shipped"],
                 "units": int(units), "value": value,
                 "to_spm": dest == "UK" and goes_to_spm(d["name"], d.get("address")),
                 "to_wfs": to_wfs,
                 "by_asin": dict(d["by_asin"]),
                 "status": "counted", "seen": None, "matched_pct": 0.0}
        if units and locs and d["created"]:
            for day in sorted({x for loc in locs for x in days_of[loc]
                               if d["created"] <= x <= out["location_dates"][loc]}):
                matched, claims = match(
                    d["by_asin"], locs,
                    lambda loc, _day=day: _day if _day in days_of[loc] else None,
                    d["created"])
                if matched >= _DRAFT_ARRIVED * units:
                    for (loc, cday, a), take in claims:
                        claimed.setdefault((loc, a), []).append((cday, take))
                    seen_loc = max(claims, key=lambda c: c[1])[0][0]
                    entry.update(status="arrived", seen=(seen_loc, day),
                                 matched_pct=matched / units * 100)
                    break
            if entry["status"] == "counted":
                matched, _ = match(d["by_asin"], locs, out["location_dates"].get, d["created"])
                if matched >= _DRAFT_PARTIAL * units:
                    entry.update(status="partial", matched_pct=matched / units * 100)
                else:
                    # Inbound that can't be told apart from an earlier shipment's
                    # (same products, same size) — worth a look, still counted.
                    listed = sum(min(u, sum(inbound(loc, out["location_dates"][loc], a)
                                            for loc in locs))
                                 for a, u in d["by_asin"].items())
                    if listed >= _DRAFT_ARRIVED * units:
                        top = max(locs, key=lambda loc: sum(
                            inbound(loc, out["location_dates"][loc], a) for a in d["by_asin"]))
                        entry.update(status="unclear", seen=(top, out["location_dates"][top]),
                                     matched_pct=listed / units * 100)
        if entry["status"] != "arrived":
            out["incoming_value"] += value
            out["transit_value" if d["kind"] == "in_transit" else "draft_value"] += value
            for a, u in d["by_asin"].items():
                out["incoming_units_by_asin"][a] = out["incoming_units_by_asin"].get(a, 0) + u
        out["incoming"].append(entry)
    return out


# Stock that never sells on Amazon (Walmart's WFS): counted in the stock value,
# never drawn down by Amazon sales and no cover for them. It never moves to an
# Amazon location either, so it is read at its latest report, whatever its age
# (not left out as stale like the Amazon / 3PL reports read in one round).
NOT_FOR_AMAZON = ("WFS_US",)


def walmart_part(basis: dict) -> tuple[dict, dict]:
    """Walmart's part of a basis: (units by ASIN at NOT_FOR_AMAZON locations,
    units by ASIN of shipments to Walmart counted as incoming)."""
    units: dict[str, float] = {}
    for loc in NOT_FOR_AMAZON:
        for a, u in ((basis.get("units_by_location") or {}).get(loc) or {}).items():
            units[a] = units.get(a, 0) + u
    incoming: dict[str, float] = {}
    for e in basis.get("incoming") or []:
        if e.get("to_wfs") and e.get("status") != "arrived":
            for a, u in (e.get("by_asin") or {}).items():
                incoming[a] = incoming.get(a, 0) + u
    return units, incoming


def amazon_basis(basis: dict) -> dict:
    """The basis less Walmart's part (walmart_part): the stock that can cover
    Amazon sales. units_by_asin / incoming_units_by_asin go down by it,
    NOT_FOR_AMAZON locations leave units_by_location and shipments to Walmart
    leave incoming. The basis itself is left as it is."""
    units, incoming = walmart_part(basis)
    if not units and not incoming and not any(e.get("to_wfs") for e in basis.get("incoming") or []):
        return basis

    def less(d: dict, off: dict) -> dict:
        out = dict(d)
        for a, u in off.items():
            left = out.get(a, 0) - u
            if left > 0:
                out[a] = left
            else:
                out.pop(a, None)
        return out

    return {**basis,
            "units_by_asin": less(basis.get("units_by_asin") or {}, units),
            "incoming_units_by_asin": less(basis.get("incoming_units_by_asin") or {}, incoming),
            "units_by_location": {loc: v for loc, v in (basis.get("units_by_location") or {}).items()
                                  if loc not in NOT_FOR_AMAZON},
            "incoming": [e for e in basis.get("incoming") or [] if not e.get("to_wfs")]}


def goes_to_wfs(name, address) -> bool:
    """A US shipment to Walmart WFS, not to Amazon: its name or address says
    WFS or Walmart."""
    t = f"{name or ''} {address or ''}".upper()
    return "WFS" in t or "WALMART" in t


def goes_to_spm(name, address) -> bool:
    """A UK shipment to SPM (3PL UK), not straight to FBA UK: its name or
    address says SPM."""
    return "SPM" in f"{name or ''} {address or ''}".upper()


def way_columns(basis: dict) -> dict[str, dict]:
    """Shipments marked shipped that the basis still counts as on the way, by
    the location whose report can't list them before they land there: 3PL UK
    for shipments to SPM (its report has no inbound) and FBA CA (a shipment is
    not inbound there until it clears Canadian customs). The Stock overview
    shows them in that column. Partial / unclear ones are whole, as the Cash
    forecast counts them.
    {loc: {"entries": [entry], "by_asin": {asin: units}, "units", "value"}}"""
    out: dict[str, dict] = {}
    for e in (basis or {}).get("incoming", []):
        if e.get("kind") != "in_transit" or e.get("status") == "arrived":
            continue
        dest = (e.get("destination") or "").strip().upper()
        loc = "FBA_CA" if dest == "CA" else ("3PL_UK" if dest == "UK" and e.get("to_spm") else None)
        if not loc:
            continue
        w = out.setdefault(loc, {"entries": [], "by_asin": {}, "units": 0, "value": 0.0})
        w["entries"].append(e)
        w["units"] += int(e.get("units") or 0)
        w["value"] += float(e.get("value") or 0)
        for a, u in (e.get("by_asin") or {}).items():
            w["by_asin"][a] = w["by_asin"].get(a, 0) + u
    return out


def get_monthly_gross_sales(conn, year: int, usd_nis: float) -> dict[int, float]:
    """Return {month_index: gross_sales_usd} for a given calendar year.

    Cached on the amazon_transactions fingerprint (balance-independent)."""
    return _monthly_gross_sales_cached(year, usd_nis, _amztx_fp())


@st.cache_data(ttl=300, show_spinner=False)
def _monthly_gross_sales_cached(year: int, usd_nis: float, fp: tuple) -> dict[int, float]:
    conn = _get_conn_cf()
    try:
        rows = conn.execute(
            "SELECT month, currency, SUM(gross_sales) FROM amazon_transactions "
            "WHERE year=? AND gross_sales > 0 GROUP BY month, currency",
            [year]
        ).fetchall()
        rates = _fx.Rates(conn)
    except Exception:
        conn.close()
        return {}
    conn.close()
    result: dict[int, float] = {}
    for month_name, currency, val in rows:
        if month_name not in MONTHS:
            continue
        idx = MONTHS.index(month_name) + 1
        usd = _to_usd(float(val or 0), currency or "USD", usd_nis, rates, (year, idx))
        result[idx] = result.get(idx, 0.0) + usd
    return result


def tx_complete_through(conn) -> str | None:
    """The last day the transactions of every marketplace that matters are
    imported through — one with at least 5% of gross sales over the 90 days up
    to the newest transaction (a small, sporadic one doesn't hold it back)."""
    return _tx_complete_through_cached(_amztx_fp())


@st.cache_data(ttl=300, show_spinner=False)
def _tx_complete_through_cached(fp: tuple) -> str | None:
    import datetime as _dt
    conn = _get_conn_cf()
    try:
        newest = conn.execute(
            "SELECT MAX(substr(tx_date, 1, 10)) FROM amazon_transactions "
            "WHERE gross_sales > 0").fetchone()[0]
        if not newest:
            return None
        since = (_dt.date.fromisoformat(newest) - _dt.timedelta(days=90)).isoformat()
        rows = conn.execute(
            "SELECT marketplace, currency, MAX(substr(tx_date, 1, 10)), "
            "SUM(CASE WHEN substr(tx_date, 1, 10) >= ? THEN gross_sales ELSE 0 END) "
            "FROM amazon_transactions WHERE gross_sales > 0 GROUP BY marketplace, currency",
            [since]).fetchall()
        rates = _fx.Rates(conn)
    finally:
        conn.close()
    last: dict[str, str] = {}
    usd: dict[str, float] = {}
    for mkt, ccy, day, g in rows:
        last[mkt] = max(last.get(mkt, ""), day or "")
        usd[mkt] = usd.get(mkt, 0.0) + rates.to_usd(g or 0, ccy or "USD")
    total = sum(usd.values())
    big = [last[m] for m in last if total and usd[m] >= 0.05 * total]
    return min(big) if big else newest


def _base_month(history, y: int, m: int, complete_through: str | None,
                growth: float) -> float:
    """Forecast base for month m of year y: the same month a year before ×
    (1 + growth) — or, when that month isn't fully imported (a partial month is
    no base) or has nothing, two years before × (1 + growth)², then three."""
    for back in (1, 2, 3):
        if complete_through and _month_last_day(y - back, m) <= complete_through:
            v = history(y - back).get(m)
            if v:
                return v * (1 + growth) ** back
    return 0.0


def _month_rest_share(history, daily, y: int, m: int, day: int,
                      complete_through: str | None) -> tuple[float, int] | None:
    """(share, year): the part of month m's payout still to come after `day` — what
    the same month of the year _base_month takes as its base brought in after that
    day, out of its whole month (a December takes in little after the 21st, a quiet
    month about its share of days). None when that month's days don't add up to a
    positive net (the caller then splits by days)."""
    n_this = calendar.monthrange(y, m)[1]
    if day >= n_this:
        return 0.0, y
    for back in (1, 2, 3):
        if complete_through and _month_last_day(y - back, m) <= complete_through:
            if not history(y - back).get(m):
                continue
            per_day = daily(y - back, m)
            whole = sum(per_day.values())
            if whole <= 0:
                return None
            n_then = calendar.monthrange(y - back, m)[1]
            if day >= n_then:      # Feb 29 this year, none then: that day by its length
                return (n_this - day) / n_this, y - back
            rest = sum(v for d, v in per_day.items() if d > day)
            return min(max(rest / whole, 0.0), 1.0), y - back
    return None


def adopt_measured_cogs_pct(conn, measured: float | None) -> bool:
    """Once: a COGS % still at the default takes the measured value (rounded).
    A value the owner chose stays, and so does any later choice. True if set."""
    if measured is None or conn.execute(
            "SELECT 1 FROM cashflow_settings WHERE key='cogs_pct_measured_adopted'").fetchone():
        return False
    if conn.execute("SELECT 1 FROM cashflow_settings WHERE key='cogs_pct'").fetchone():
        changed = conn.execute(
            "UPDATE cashflow_settings SET value=?, updated_at=CURRENT_TIMESTAMP "
            "WHERE key='cogs_pct' AND value=?",
            [str(int(round(measured))), _SETTING_DEFAULTS["cogs_pct"]]).rowcount
    else:
        changed = conn.execute("INSERT INTO cashflow_settings(key, value) VALUES('cogs_pct', ?)",
                               [str(int(round(measured)))]).rowcount
    conn.execute("INSERT OR IGNORE INTO cashflow_settings(key, value) "
                 "VALUES('cogs_pct_measured_adopted', 'done')")
    conn.commit()
    return bool(changed)


def get_measured_cogs_pct(conn, usd_nis: float) -> float | None:
    """Units sold × unit cost ÷ gross sales over the 12 latest months every
    selling marketplace has fully imported, in % — what the COGS % setting
    stands for. Returns put back on sale are not netted out."""
    from datetime import date
    return _measured_cogs_pct_cached(date.today().isoformat(), usd_nis, _amztx_fp())


@st.cache_data(ttl=300, show_spinner=False)
def _measured_cogs_pct_cached(today_iso: str, usd_nis: float, fp: tuple) -> float | None:
    from datetime import date
    conn = _get_conn_cf()
    try:
        return _measured_cogs_pct(conn, date.fromisoformat(today_iso), usd_nis)
    finally:
        conn.close()


def _measured_cogs_pct(conn, today, usd_nis: float) -> float | None:
    from db.productions import get_unified_unit_cost_map
    through = tx_complete_through(conn)
    if not through:
        return None
    y, m = today.year, today.month
    months = []
    while len(months) < 12 and y >= today.year - 3:
        y, m = (y - 1, 12) if m == 1 else (y, m - 1)
        if _month_last_day(y, m) <= through:
            months.append((y, m))
    gross_by_year: dict[int, dict[int, float]] = {}
    cost = get_unified_unit_cost_map()
    goods = gross = 0.0
    for yy, mm in months:
        if yy not in gross_by_year:
            gross_by_year[yy] = get_monthly_gross_sales(conn, yy, usd_nis)
        g = gross_by_year[yy].get(mm, 0.0)
        if g <= 0:
            continue
        for a, u in conn.execute(
                f"SELECT UPPER(asin), SUM(COALESCE(quantity, 0)) FROM orders "
                f"WHERE order_date >= ? AND order_date < ? AND marketplace LIKE 'amazon.%' "
                f"AND {_SOLD_SQL} GROUP BY 1",
                [f"{yy}-{mm:02d}-01", _next_month_start(yy, mm)]).fetchall():
            goods += float(u or 0) * float(cost.get(a, 0) or 0)
        gross += g
    return goods / gross * 100 if gross > 0 and goods > 0 else None


def get_inventory_value_forecast(conn, months_ahead: int, amazon_growth: float,
                                  usd_nis: float, cogs_pct: float,
                                  basis: dict | None = None) -> list[dict]:
    """Stock value at the END of each forecast month, so 💎 Cash + Inventory pairs
    it with that month's closing balance. Starts from get_inventory_value_basis().

    Current month: what sold since the reports comes off, per marketplace from
    its own FBA report's date (marketplaces whose FBA report isn't counted, or
    that no location stocks, are left out; Canada orders of products whose
    Canada row repeats US stock go by the FBA US report — CA_FROM_US) —
      • actual orders × unit cost up to the day before the day its orders are
        imported to (that day is partial);
      • then the rest of the month: the same days' orders a year earlier × unit
        cost × (1 + growth) (two years earlier, grown twice, if none);
    each ASIN at most its counted units (selling more means stock arrived that
    the reports don't hold).
    Later months: COGS = gross sales of the same month a year before × (1 +
    growth) × COGS% (two years before, grown twice, when that month isn't fully
    imported) — the base build_forecast uses for the Amazon payout. [] without
    an Amazon or 3PL report.
    """
    import calendar
    import json
    from datetime import date, timedelta
    from db.productions import get_unified_unit_cost_map

    basis = basis or get_inventory_value_basis(conn)
    start_value = basis["onhand_value"] + basis["incoming_value"]
    if not basis["snapshot_date"] or start_value <= 0:
        return []

    today = date.today()
    eom = date(today.year, today.month, calendar.monthrange(today.year, today.month)[1])
    cost = get_unified_unit_cost_map()
    through = tx_complete_through(conn)

    def uc(a) -> float:
        return float(cost.get(a, 0) or 0)

    gross_by_year: dict[int, dict[int, float]] = {}

    def _gross(y: int) -> dict[int, float]:
        if y not in gross_by_year:
            gross_by_year[y] = get_monthly_gross_sales(conn, y, usd_nis)
        return gross_by_year[y]

    def _month_cogs(y: int, m: int) -> float:
        return _base_month(_gross, y, m, through, amazon_growth) * cogs_pct

    # Marketplaces drawing counted stock down, each from its FBA report's date
    # (Canada orders of copies of US stock from the FBA US one: CA_FROM_US).
    starts, left_out = sales_starts(basis, today)
    _, copies = copy_sales_from_us(basis, today)

    # How far each is imported. That day is partial: actual sales run to the
    # day before, the estimate from that day on.
    imported_to = orders_imported_to(conn, {sales_market(k) for k in starts})
    act_end = {k: max(s, min(date.fromisoformat(imported_to[sales_market(k)]), today))
               if sales_market(k) in imported_to else s for k, s in starts.items()}

    # Amazon sales are capped at the stock that can sell on Amazon (not Walmart's)
    ab = amazon_basis(basis)
    held = {a: ab["units_by_asin"].get(a, 0) + ab["incoming_units_by_asin"].get(a, 0)
            for a in set(ab["units_by_asin"]) | set(ab["incoming_units_by_asin"])}

    # ── Actual sales ─────────────────────────────────────────────────────────
    sold: dict[str, float] = {}
    windows = {k: (s, act_end[k]) for k, s in starts.items() if act_end[k] > s}
    if windows:
        w_mkts = sorted({sales_market(k) for k in windows})
        for mkt, a, day, u in conn.execute(
                f"SELECT marketplace, UPPER(asin), order_date, SUM(COALESCE(quantity, 0)) "
                f"FROM orders WHERE order_date >= ? AND order_date < ? AND {_SOLD_SQL} "
                f"AND marketplace IN ({','.join('?' * len(w_mkts))}) GROUP BY 1, 2, 3",
                [min(w[0] for w in windows.values()).isoformat(),
                 max(w[1] for w in windows.values()).isoformat(), *w_mkts]).fetchall():
            k = sales_key(mkt, a, copies)
            if k not in windows:
                continue
            lo, hi_excl = windows[k]
            if lo.isoformat() <= day < hi_excl.isoformat():
                sold[a] = sold.get(a, 0) + float(u or 0)
    capped = {a: min(u, held.get(a, 0)) for a, u in sold.items()}
    actual_units_raw = int(sum(sold.values()))
    actual_value_raw = sum(u * uc(a) for a, u in sold.items())
    actual_units = int(sum(capped.values()))
    actual_value = sum(u * uc(a) for a, u in capped.items())
    # {mkt: (first day, last day)} of the actual sales taken off
    actual_windows = {mkt: (lo.isoformat(), (hi - timedelta(days=1)).isoformat())
                      for mkt, (lo, hi) in windows.items()}

    # ── Rest of the month: last year's orders on the same days ───────────────
    est_from = {mkt: act_end[mkt] for mkt in starts if act_end[mkt] <= eom}
    proj: dict[str, float] = {}
    fallback = 0.0
    if est_from:
        d = min(est_from.values())
        while d <= eom:
            m_end = date(d.year, d.month, calendar.monthrange(d.year, d.month)[1])
            d2 = min(m_end, eom)
            hi = 31 if d2 == m_end else d2.day           # month end takes every later day
            mkts = {k: max(f, d).day for k, f in est_from.items() if f <= d2}
            if not mkts:
                d = d2 + timedelta(days=1)
                continue
            q_mkts = sorted({sales_market(k) for k in mkts})
            got = False
            # whole-company COGS: from the marketplaces' own days (Canada
            # orders of copies are a sliver of amazon.ca)
            real_days = [v for k, v in mkts.items() if k != CA_FROM_US] or list(mkts.values())
            for yy in (d.year - 1, d.year - 2):
                if (yy, d.month) >= (today.year, today.month):
                    continue                               # not over yet
                rows = conn.execute(
                    f"SELECT marketplace, UPPER(asin), CAST(substr(order_date, 9, 2) AS INTEGER), "
                    f"SUM(COALESCE(quantity, 0)) FROM orders "
                    f"WHERE order_date >= ? AND order_date < ? AND {_SOLD_SQL} "
                    f"AND marketplace IN ({','.join('?' * len(q_mkts))}) GROUP BY 1, 2, 3",
                    [f"{yy}-{d.month:02d}-01", _next_month_start(yy, d.month), *q_mkts]).fetchall()
                if rows:
                    grow = (1 + amazon_growth) ** (d.year - yy)
                    for mkt, a, day, u in rows:
                        k = sales_key(mkt, a, copies)
                        if k in mkts and mkts[k] <= day <= hi:
                            proj[a] = proj.get(a, 0) + float(u or 0) * grow
                    got = True
                    break
            if not got:
                dim = calendar.monthrange(d.year, d.month)[1]
                fallback += _month_cogs(d.year, d.month) * (d2.day - min(real_days) + 1) / dim
            d = d2 + timedelta(days=1)
    estimate_value = fallback + sum(
        min(u, max(0.0, held.get(a, 0) - capped.get(a, 0))) * uc(a) for a, u in proj.items())

    first_cogs = actual_value + estimate_value
    inv_value = max(0.0, start_value - first_cogs)
    result = [{
        "ym": f"{today.year}-{today.month:02d}", "label": f"{MONTHS[today.month - 1]} {today.year}",
        "cogs": first_cogs, "inventory_value": inv_value, "start_value": start_value,
        "actual_value": actual_value, "actual_units": actual_units,
        "actual_value_raw": actual_value_raw, "actual_units_raw": actual_units_raw,
        "starts": {mkt: st.isoformat() for mkt, st in starts.items()},
        "actual_windows": actual_windows,
        "imported_to": imported_to, "left_out": left_out,
        "estimate_value": estimate_value,
        "estimate_from": min(est_from.values()).isoformat() if est_from else None,
        "estimate_to": eom.isoformat(),
    }]

    fy, fm = today.year, today.month
    for _ in range(months_ahead - 1):
        fy, fm = (fy + 1, 1) if fm == 12 else (fy, fm + 1)
        cogs = _month_cogs(fy, fm)
        inv_value = max(0.0, inv_value - cogs)
        result.append({"ym": f"{fy}-{fm:02d}", "label": f"{MONTHS[fm - 1]} {fy}",
                       "cogs": cogs, "inventory_value": inv_value})
    return result
