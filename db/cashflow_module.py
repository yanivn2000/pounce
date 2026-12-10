"""
cashflow_module.py — Cash flow forecasting for EOS ONLINE LLC + EOS TRADE LTD
"""
from __future__ import annotations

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
    # year before IT (fallback two years), so next calendar year's months use this
    # year's actuals, not two-year-old ones.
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
        base           = _net(fy - 1).get(fm) or _net(fy - 2).get(fm, 0.0)
        amz_payout_full = max(base * (1 + amazon_growth), 0.0)

        # Prorate for the month that contains balance_date
        if _bdate.year == fy and _bdate.month == fm:
            days_in_month = calendar.monthrange(fy, fm)[1]
            prorate = max(days_in_month - _bdate.day, 0) / days_in_month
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
                "reference": False,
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
def get_current_inventory_value(conn) -> float:
    """Return total inventory value in USD from the latest snapshot.

    Counts all owned units: available + inbound + reserved across every location
    (FBA, AWD, 3PL). Each unit is priced with the app-wide unified cost map
    (``get_unified_unit_cost_map()``) — the same per-ASIN cost the Inventory
    Overview uses — so both views price stock identically (BOM cost, with a
    product_costs landed-cost override and a Sellerboard COGS fallback). Does NOT
    include draft/unshipped shipments (tracked in cartons separately) — see
    get_unshipped_inventory_value().
    """
    try:
        qty_rows = conn.execute("""
            SELECT UPPER(asin) AS asin,
                   SUM(COALESCE(units_available, 0)
                     + COALESCE(units_inbound, 0)
                     + COALESCE(units_reserved, 0)) AS qty
            FROM inventory_snapshots
            WHERE snapshot_date = (SELECT MAX(snapshot_date) FROM inventory_snapshots)
            GROUP BY UPPER(asin)
        """).fetchall()
        if not qty_rows:
            return 0.0

        from db.productions import get_unified_unit_cost_map
        cost = get_unified_unit_cost_map()
        return sum(
            float(qty or 0) * float(cost.get(str(asin).upper(), 0) or 0)
            for asin, qty in qty_rows
        )
    except Exception:
        return 0.0


def get_unshipped_inventory_value(conn) -> float:
    """Value of draft (not-yet-shipped) shipments = cartons × carton_units × COGS.

    This is stock the user is producing / planning but that Amazon hasn't received
    yet (so it's NOT in the inventory snapshot). The user controls it via the
    shipment 'status' field: only status='draft' counts here. Once a shipment is
    actually received (shows up as snapshot inbound), change its status off 'draft'
    so it is not double-counted.
    """
    try:
        rows = conn.execute("""
            SELECT UPPER(pc.asin) AS asin,
                   SUM(sl.num_cartons * COALESCE(pc.carton_units, 0)) AS units
            FROM shipments sh
            JOIN shipment_lines sl   ON sl.shipment_id = sh.id
            LEFT JOIN products_catalog pc ON UPPER(pc.sku) = UPPER(sl.sku)
            WHERE sh.status = 'draft'
            GROUP BY UPPER(pc.asin)
        """).fetchall()
        if not rows:
            return 0.0

        # Same unified per-ASIN cost as on-hand value / Inventory Overview.
        from db.productions import get_unified_unit_cost_map
        cost = get_unified_unit_cost_map()
        return sum(
            float(u or 0) * float(cost.get(str(a).upper(), 0) or 0)
            for a, u in rows
        )
    except Exception:
        return 0.0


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


def get_inventory_value_forecast(conn, months_ahead: int, amazon_growth: float,
                                  usd_nis: float, cogs_pct: float) -> list[dict]:
    """Return list of {ym, label, cogs, inventory_value} dicts.

    Model: start from current inventory value, subtract each month's estimated
    COGS (last-year gross sales × growth × COGS%). Falls back to prior year if
    needed. Returns empty list when current inventory value is unknown.
    """
    from datetime import date
    today = date.today()

    # Starting value = on-hand snapshot (avail+inbound+reserved) + draft shipments
    # (in-production stock not yet received by Amazon).
    current_value = get_current_inventory_value(conn) + get_unshipped_inventory_value(conn)
    if current_value <= 0:
        return []

    prev_year_sales = get_monthly_gross_sales(conn, today.year - 1, usd_nis)
    two_years_sales = get_monthly_gross_sales(conn, today.year - 2, usd_nis)

    fy, fm = today.year, today.month
    result = []
    inv_value = current_value

    for _i in range(months_ahead):
        ym    = f"{fy}-{fm:02d}"
        label = f"{MONTHS[fm - 1]} {fy}"
        base  = prev_year_sales.get(fm) or two_years_sales.get(fm, 0.0)
        cogs  = base * (1 + amazon_growth) * cogs_pct
        # The current (first) month shows the actual on-hand value so it matches
        # the snapshot / Inventory Overview instead of being net-of-COGS. The
        # snapshot already reflects sales made so far this month, so depletion
        # only begins from the next month forward.
        if _i > 0:
            inv_value = max(0.0, inv_value - cogs)
        result.append({"ym": ym, "label": label,
                       "cogs": cogs, "inventory_value": inv_value})
        fm += 1
        if fm > 12:
            fm = 1
            fy += 1

    return result
