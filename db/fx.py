"""
db/fx.py — the one source of exchange rates for every screen.

Each month's rate is the average of that month's ECB reference rates (fetched from
api.frankfurter.dev: free, no key, the ECB's daily fixing), stored in
monthly_fx_rates as USD per 1 unit of the currency. An amount is converted at the
average of the month it belongs to. That is as close as a monthly view gets to
SellerBoard, which converts each day at that day's rate (Nov 2026: CAD 0.70–0.72,
GBP 1.303) — before this module the screens used fixed rates from May 2026 (CAD
0.735, GBP 1.266) or a hardcoded table (CAD 0.74, GBP 1.27).

Lookup order for (currency, month):
  1. that month's average;
  2. the nearest month we have — the latest for the current month before its first
     fixing and for future (forecast) months, the earliest for months before our
     history;
  3. the manual table fx_rates (Inventory → Upload Data → Exchange Rates, local
     units per USD) — only for a currency the ECB doesn't quote;
  4. the USD pegs of AED / SAR;
  5. 1.0.

ILS is deliberately not stored: the Cash Forecast's NIS rate is the owner's own
assumption (cashflow setting usd_nis), and app.py reads monthly_fx_rates 'ILS' rows
expecting NIS per USD.
"""

import json
import sqlite3
import threading
import time
import urllib.request
from datetime import date, datetime, timezone

MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun",
          "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]

# Currencies the ECB quotes that Amazon marketplaces pay in (ILS excluded, see above)
ECB_CURRENCIES = ("CAD", "GBP", "EUR", "AUD", "SEK", "PLN", "MXN", "BRL",
                  "JPY", "INR", "CZK", "DKK", "TRY", "SGD")

# Currency → marketplace key of the manual fx_rates table (local units per USD)
CURRENCY_TO_MP = {
    "USD": "amazon.com",    "CAD": "amazon.ca",
    "GBP": "amazon.co.uk",  "EUR": "amazon.de",
    "AUD": "amazon.com.au", "SEK": "amazon.se",
    "PLN": "amazon.pl",     "MXN": "amazon.com.mx",
    "BRL": "amazon.com.br",
}
MP_TO_CURRENCY = {
    "amazon.com": "USD", "amazon.ca": "CAD", "amazon.co.uk": "GBP",
    "amazon.com.au": "AUD", "amazon.de": "EUR", "amazon.fr": "EUR",
    "amazon.es": "EUR", "amazon.it": "EUR", "amazon.nl": "EUR",
    "amazon.be": "EUR", "amazon.ie": "EUR", "amazon.se": "SEK",
    "amazon.pl": "PLN", "amazon.com.mx": "MXN", "amazon.com.br": "BRL",
}

# Currencies pegged to the USD (the ECB doesn't quote them): local units per USD
_PEGS = {"AED": 3.6725, "SAR": 3.75}

_API = "https://api.frankfurter.dev/v1/{start}..{end}?base=USD&symbols={symbols}"
_REFRESH_EVERY = 6 * 3600      # seconds between background refresh attempts
_TIMEOUT = 15                  # seconds per API call
_HISTORY_START = (2025, 1)     # earliest month fetched when the DB has no older data


def ensure_table(conn) -> None:
    conn.execute("""
        CREATE TABLE IF NOT EXISTS monthly_fx_rates (
            currency TEXT NOT NULL,
            year INTEGER NOT NULL,
            month TEXT NOT NULL,
            rate REAL NOT NULL,
            updated_at TEXT DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY (currency, year, month)
        )""")
    conn.commit()


# ── month keys ────────────────────────────────────────────────────────────────

def month_key(when) -> tuple | None:
    """(year, month 1-12) from: (year, month) with month 1-12 or 'Nov';
    'YYYY-MM' / 'YYYY-MM-DD…'; a date/datetime. None → None (= latest)."""
    if when is None:
        return None
    if isinstance(when, (datetime, date)):
        return (when.year, when.month)
    if isinstance(when, tuple) and len(when) == 2:
        y, m = when
        if isinstance(m, str):
            m = MONTHS.index(m[:3].title()) + 1
        return (int(y), int(m))
    s = str(when)
    if len(s) >= 7 and s[4] == "-":
        return (int(s[:4]), int(s[5:7]))
    raise ValueError(f"month_key: can't read {when!r}")


def _next_month(y: int, m: int) -> tuple:
    return (y + 1, 1) if m == 12 else (y, m + 1)


def _months_between(a: tuple, b: tuple) -> list:
    out, cur = [], a
    while cur <= b:
        out.append(cur)
        cur = _next_month(*cur)
    return out


# ── the rate snapshot every screen uses ───────────────────────────────────────

class Rates:
    """A snapshot of the rate tables. Cheap (a few hundred rows): build one per
    render or per cached computation and reuse it inside loops."""

    def __init__(self, conn):
        self.monthly: dict = {}                    # (ccy, y, m) → USD per unit
        try:
            stored = conn.execute(
                "SELECT currency, year, month, rate FROM monthly_fx_rates "
                "WHERE currency <> 'ILS' AND rate > 0").fetchall()
        except sqlite3.OperationalError:           # table not created yet
            stored = []
        for ccy, y, mon, rate in stored:
            if mon in MONTHS:
                self.monthly[(ccy, int(y), MONTHS.index(mon) + 1)] = float(rate)
        self._months: dict = {}                    # ccy → sorted [(y, m)]
        for (ccy, y, m) in self.monthly:
            self._months.setdefault(ccy, []).append((y, m))
        for v in self._months.values():
            v.sort()
        self.manual: dict = {}                     # ccy → USD per unit (fx_rates)
        try:
            for mp, rate in conn.execute("SELECT marketplace, rate FROM fx_rates"):
                ccy = MP_TO_CURRENCY.get(mp)
                if ccy and rate and ccy not in self.manual:
                    self.manual[ccy] = 1.0 / float(rate)
        except sqlite3.OperationalError:
            pass

    def usd_per(self, currency: str, when=None) -> float:
        """USD for 1 unit of `currency` in the month of `when` (None = latest)."""
        ccy = (currency or "USD").upper()
        if ccy == "USD":
            return 1.0
        months = self._months.get(ccy)
        if months:
            key = month_key(when)
            if key is None or key > months[-1]:
                key = months[-1]
            elif key < months[0]:
                key = months[0]
            elif (ccy, *key) not in self.monthly:   # a gap: the nearest earlier month
                key = max(k for k in months if k <= key)
            return self.monthly[(ccy, *key)]
        if ccy in self.manual:
            return self.manual[ccy]
        if ccy in _PEGS:
            return 1.0 / _PEGS[ccy]
        return 1.0

    def local_per_usd(self, currency: str, when=None) -> float:
        r = self.usd_per(currency, when)
        return 1.0 / r if r else 1.0

    def to_usd(self, amount, currency: str, when=None) -> float:
        return float(amount or 0) * self.usd_per(currency, when)

    def from_usd(self, amount_usd, currency: str, when=None) -> float:
        return float(amount_usd or 0) * self.local_per_usd(currency, when)

    def source(self, currency: str, when=None) -> str:
        """Where usd_per() took its number from — for captions."""
        ccy = (currency or "USD").upper()
        if ccy == "USD":
            return "USD"
        months = self._months.get(ccy)
        if months:
            key = month_key(when) or months[-1]
            if (ccy, *key) in self.monthly:
                return f"ECB avg {key[0]}-{key[1]:02d}"
            near = months[-1] if key > months[-1] else (
                months[0] if key < months[0] else max(k for k in months if k <= key))
            return f"ECB avg {near[0]}-{near[1]:02d} (nearest)"
        if ccy in self.manual:
            return "manual (Exchange Rates table)"
        return "USD peg" if ccy in _PEGS else "none (1.0)"

    def latest_month(self, currency: str = "CAD") -> tuple | None:
        """(year, month) of the newest stored ECB average for `currency`."""
        months = self._months.get((currency or "").upper())
        return months[-1] if months else None


def get_rates(conn) -> Rates:
    return Rates(conn)


def fingerprint(conn) -> tuple:
    """Change token for cache keys: bumps when any stored or manual rate changes."""
    try:
        m = conn.execute("SELECT COUNT(*), COALESCE(MAX(updated_at), ''), "
                         "COALESCE(SUM(rate), 0) FROM monthly_fx_rates").fetchone()
    except sqlite3.OperationalError:
        m = (0, "", 0)
    try:
        f = conn.execute("SELECT COUNT(*), COALESCE(MAX(updated_at), ''), "
                         "COALESCE(SUM(rate), 0) FROM fx_rates").fetchone()
    except sqlite3.OperationalError:
        f = (0, "", 0)
    return (tuple(m), tuple(f))


# ── fetching from the ECB (frankfurter) ───────────────────────────────────────

def _fetch_daily(start: date, end: date, symbols) -> dict:
    """{'YYYY-MM-DD': {ccy: local per USD}} for every ECB business day in range."""
    url = _API.format(start=start.isoformat(), end=end.isoformat(),
                      symbols=",".join(symbols))
    req = urllib.request.Request(url, headers={"User-Agent": "pounce-fx/1.0"})
    with urllib.request.urlopen(req, timeout=_TIMEOUT) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    return data.get("rates") or {}


def _month_is_final(updated_at: str, y: int, m: int) -> bool:
    """A month's average is final once it was computed after the month ended."""
    ny, nm = _next_month(y, m)
    return bool(updated_at) and updated_at[:10] >= f"{ny}-{nm:02d}-01"


def refresh(conn, start: tuple = None, today: date = None, fetch=None) -> dict:
    """Store the monthly average of every month from `start` (default: the oldest
    Amazon transaction/order month, at least 2025-01) through the current month that
    isn't final yet. One API call. Returns {"months": [...updated 'YYYY-MM'],
    "error": None | str}. `fetch` is injectable for tests."""
    ensure_table(conn)
    today = today or datetime.now(timezone.utc).date()
    fetch = fetch or _fetch_daily
    if start is None:
        start = _HISTORY_START
        for sql in ("SELECT MIN(tx_date) FROM amazon_transactions",
                    "SELECT MIN(order_date) FROM orders"):
            try:
                v = conn.execute(sql).fetchone()[0]
            except sqlite3.OperationalError:
                v = None
            if v and len(v) >= 7:
                start = min(start, (int(v[:4]), int(v[5:7])))
    current = (today.year, today.month)
    stored = {(c, int(y), MONTHS.index(mon) + 1): u
              for c, y, mon, u in conn.execute(
                  "SELECT currency, year, month, updated_at FROM monthly_fx_rates")
              if mon in MONTHS}
    need = [k for k in _months_between(start, current)
            if not all(_month_is_final(stored.get((c, *k), ""), *k)
                       for c in ECB_CURRENCIES)]
    if not need:
        return {"months": [], "error": None}
    first, last = need[0], need[-1]
    try:
        daily = fetch(date(first[0], first[1], 1), today, ECB_CURRENCIES)
    except Exception as e:     # offline / API down: keep what we have
        return {"months": [], "error": f"{type(e).__name__}: {e}"}
    sums: dict = {}            # (ccy, y, m) → [sum of USD per unit, days]
    for d, rates in daily.items():
        k = (int(d[:4]), int(d[5:7]))
        if k not in need:      # the API pads with the business day before `start`
            continue
        for ccy, local_per_usd in (rates or {}).items():
            if local_per_usd:
                s = sums.setdefault((ccy, *k), [0.0, 0])
                s[0] += 1.0 / float(local_per_usd)
                s[1] += 1
    rows = [(ccy, y, MONTHS[m - 1], s / n) for (ccy, y, m), (s, n) in sums.items() if n]
    if rows:
        with conn:
            conn.executemany(
                "INSERT INTO monthly_fx_rates (currency, year, month, rate, updated_at) "
                "VALUES (?,?,?,?,CURRENT_TIMESTAMP) "
                "ON CONFLICT(currency, year, month) DO UPDATE SET "
                "rate = excluded.rate, updated_at = excluded.updated_at", rows)
    done = sorted({f"{y}-{MONTHS.index(mon) + 1:02d}" for _, y, mon, _ in rows})
    return {"months": done, "error": None}


_lock = threading.Lock()
_last_try = 0.0


def refresh_in_background(db_path: str) -> None:
    """At most once per _REFRESH_EVERY per process: refresh in a daemon thread, so
    no page ever waits on the network. A failure leaves the stored rates as they
    are and is retried next time."""
    global _last_try
    with _lock:
        if time.time() - _last_try < _REFRESH_EVERY:
            return
        _last_try = time.time()

    def _run():
        try:
            c = sqlite3.connect(db_path, timeout=30)
            try:
                refresh(c)
            finally:
                c.close()
        except Exception:
            pass
    threading.Thread(target=_run, name="fx-refresh", daemon=True).start()
