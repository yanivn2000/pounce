"""
db/stock_value.py — stock value with freight and duty (Finance › Stock value).

Three amounts on the stock held on a day:

  products  units × unit cost (the app's one unit cost,
            productions.get_unified_unit_cost_map — supplier cost);
  freight   freight per unit × units whose shipment's freight is paid;
  duty      duty % × the product value of units whose shipment's duty is paid.

The rates are settings (app_settings, edited on the page). Each shipment says
whether its freight and its duty are paid (shipments.freight_paid / duty_paid)
and, once known, what they actually came to (shipments.freight_actual /
duty_actual, $): an actual amount replaces the rate for that shipment — freight
shared over the units it shipped, duty over the product value it shipped — so
its units held carry their share. A shipment to Canada (is_canada) pays no duty
of its own: it is in the freight (DDP), so its duty counts as paid with its
freight, at $0.

The stock is the Cash forecast's (cashflow_module.get_inventory_value_basis):
the reports' stock plus shipments not in the reports yet, brought to today by
occasions.stock_now (orders imported; the days after at the recent pace). A
later day is a projection (_project): the days after today at the recent pace,
each marketplace selling only from its own FBA stock — not from AWD or 3PL
stock (it reaches FBA later) nor units of shipments not received yet; what
can't sell is 'short' (would run out).

Paid or not: the stock reports count units per product, not per shipment, so
which units are paid for is worked out per product. The units held go, each up
to its own units: first to shipments not received yet (drafts, on the way —
held in full), then to stock never shipped (UNSHIPPED_LOCATIONS: no freight or
duty), then to received shipments, newest first (a received shipment's units
are the last of the product to sell). What is left — stock from before the
shipments listed — counts as freight and duty paid. by_status sums
the stock by (freight paid, duty paid); the split between paid shipments
doesn't change the amounts.

Stock at the factory (productions not in any shipment, Supply › Ready to ship)
is shown on its own: not shipped, so no freight or duty.
"""
from __future__ import annotations

from .database import get_conn

# Counted stock that was never shipped: no freight or duty.
UNSHIPPED_LOCATIONS = ("PRODUCTION", "WH_CN", "AWD_CN")
UNSHIPPED_NAME = "Not shipped yet (China / factory stock)"
# A product's stock beyond what the listed shipments hold: from shipments
# before those listed (or not entered), all paid.
EARLIER_NAME = "Older stock (earlier shipments, paid)"

def is_canada(destination, name) -> bool:
    """A shipment to Canada: destination CA, or — when the destination names no
    other country (e.g. 'FBA') — 'CA' / 'Canada' in its name."""
    import re
    dest = (destination or "").strip().upper()
    if dest in ("CA", "CANADA"):
        return True
    if dest in ("US", "USA", "UK", "GB"):
        return False
    return bool(re.search(r"\b(CA|CANADA)\b", (name or "").upper()))


FREIGHT_KEY = "stock_value_freight_per_unit"
DUTY_KEY = "stock_value_duty_pct"


def get_rates(conn=None) -> dict:
    """{"freight_per_unit": $, "duty_pct": %} — 0 until set."""
    own = conn is None
    conn = conn or get_conn()
    try:
        rows = dict(conn.execute("SELECT key, value FROM app_settings WHERE key IN (?, ?)",
                                 (FREIGHT_KEY, DUTY_KEY)).fetchall())
    finally:
        if own:
            conn.close()

    def num(k) -> float:
        try:
            return max(0.0, float(rows.get(k) or 0))
        except (TypeError, ValueError):
            return 0.0
    return {"freight_per_unit": num(FREIGHT_KEY), "duty_pct": num(DUTY_KEY)}


def set_rates(freight_per_unit: float, duty_pct: float) -> None:
    conn = get_conn()
    with conn:
        for k, v in ((FREIGHT_KEY, freight_per_unit), (DUTY_KEY, duty_pct)):
            conn.execute("""
                INSERT INTO app_settings (key, value, updated_at)
                VALUES (?, ?, datetime('now'))
                ON CONFLICT(key) DO UPDATE SET value = excluded.value,
                                               updated_at = excluded.updated_at
            """, (k, str(max(0.0, float(v or 0)))))
    conn.close()


def set_paid(shipment_id: int, freight_paid: bool | None = None,
             duty_paid: bool | None = None) -> None:
    """Mark a shipment's freight / duty paid (True) or not (False); None = leave."""
    conn = get_conn()
    with conn:
        if freight_paid is not None:
            conn.execute("UPDATE shipments SET freight_paid = ? WHERE id = ?",
                         (1 if freight_paid else 0, shipment_id))
        if duty_paid is not None:
            conn.execute("UPDATE shipments SET duty_paid = ? WHERE id = ?",
                         (1 if duty_paid else 0, shipment_id))
    conn.close()


def set_actual(shipment_id: int, which: str, amount: float | None) -> None:
    """A shipment's actual freight or duty in $ (which = 'freight' / 'duty');
    None clears it (back to the rate). An amount also marks it paid: a known
    bill is a cost of the stock (the books are on accrual)."""
    col, paid = {"freight": ("freight_actual", "freight_paid"),
                 "duty": ("duty_actual", "duty_paid")}[which]
    conn = get_conn()
    with conn:
        if amount is None:
            conn.execute(f"UPDATE shipments SET {col} = NULL WHERE id = ?", (shipment_id,))
        else:
            conn.execute(f"UPDATE shipments SET {col} = ?, {paid} = 1 WHERE id = ?",
                         (max(0.0, float(amount)), shipment_id))
    conn.close()


def _shipments(conn) -> list[dict]:
    """Every shipment (draft or shipped) with its units by ASIN (cartons ×
    carton units; one catalog row per SKU), newest first: drafts, then shipped
    ones by the day shipped."""
    rows = conn.execute("""
        SELECT sh.id, sh.name, sh.destination, sh.status, sh.created_at, sh.updated_at,
               sh.received_at, sh.freight_paid, sh.duty_paid, sh.freight_actual,
               sh.duty_actual, pc.asin, SUM(sl.num_cartons * COALESCE(pc.carton_units, 0))
        FROM shipments sh
        LEFT JOIN shipment_lines sl ON sl.shipment_id = sh.id
        LEFT JOIN (SELECT UPPER(sku) AS usku, MAX(UPPER(asin)) AS asin,
                          MAX(carton_units) AS carton_units
                   FROM products_catalog WHERE COALESCE(sku, '') <> ''
                   GROUP BY UPPER(sku)) pc ON pc.usku = UPPER(sl.sku)
        WHERE sh.status IN ('draft', 'shipped')
        GROUP BY sh.id, pc.asin
    """).fetchall()
    out: dict[int, dict] = {}
    for (sid, name, dest, status, created, updated, received, fpaid, dpaid,
         factual, dactual, asin, units) in rows:
        shipped = status == "shipped"
        s = out.setdefault(sid, {
            "id": sid, "name": name, "destination": dest,
            "kind": ("received" if received else "on_the_way") if shipped else "draft",
            "date": ((updated if shipped else created) or "")[:10],
            "received": (received or "")[:10] or None,
            "freight_paid": bool(fpaid), "duty_paid": bool(dpaid),
            "freight_actual": factual, "duty_actual": dactual,
            "canada": is_canada(dest, name),
            "by_asin": {}})
        if asin and units:
            s["by_asin"][asin] = s["by_asin"].get(asin, 0) + int(units)
    # Not received first (they are held in full), then received ones newest first.
    return sorted(out.values(),
                  key=lambda s: (s["kind"] != "received", s["received"] or "", s["date"], s["id"]),
                  reverse=True)


def _project(basis: dict, now: dict, ships: list, held: dict, days: int, today) -> dict:
    """Take `days` more days of sales off `held` (in place), at the recent pace
    (now["pace"]), the way they can really sell: each counted marketplace from
    its own FBA stock only — the report's units less what sold since
    (now["sold_by_key"]), less units of shipments not received yet that the
    report already lists. AWD and 3PL stock reach FBA later; other channels
    and marketplaces don't draw counted stock (as in stock_now).
    Returns {days, sold, short, short_by_asin} in units."""
    from .cashflow_module import (_MARKET_FBA, CA_FROM_US, copy_sales_from_us,
                                  sales_key, sales_market)

    def loc_of(key):
        return "FBA_US" if key == CA_FROM_US else _MARKET_FBA.get(sales_market(key))

    fba = {loc: dict(rows) for loc, rows in (basis.get("units_by_location") or {}).items()
           if loc in _MARKET_FBA.values()}
    for key, sold in (now.get("sold_by_key") or {}).items():
        loc = loc_of(key)
        if loc in fba:
            for a, u in sold.items():
                fba[loc][a] = fba[loc].get(a, 0) - u
    for e in basis.get("incoming") or []:
        if e.get("kind") == "in_transit" and e.get("status") == "arrived" \
                and e.get("seen") and e["seen"][0] in fba:
            for a, u in (e.get("by_asin") or {}).items():
                fba[e["seen"][0]][a] = fba[e["seen"][0]].get(a, 0) - u

    _, copies = copy_sales_from_us(basis, today)
    keys = set(now.get("starts") or {}) | ({CA_FROM_US} if now.get("ca_from_us") else set())
    want: dict[str, float] = {}
    can_sell: dict[str, float] = {}
    demand: dict[tuple, float] = {}
    for a, by_mkt in (now.get("pace") or {}).items():
        for mkt, rate in by_mkt.items():
            key = sales_key(mkt, a, copies)
            loc = loc_of(key)
            if rate and key in keys and loc in fba:
                demand[(loc, a)] = demand.get((loc, a), 0.0) + rate * days
    for (loc, a), w in demand.items():
        want[a] = want.get(a, 0.0) + w
        can_sell[a] = can_sell.get(a, 0.0) + min(w, max(0.0, fba[loc].get(a, 0)))

    # Never below the units of shipments not received yet.
    locked: dict[str, int] = {}
    for s in ships:
        if s["kind"] != "received":
            for a, u in s["by_asin"].items():
                locked[a] = locked.get(a, 0) + u
    out = {"days": days, "sold": 0, "short": 0, "short_by_asin": {}}
    for a, w in want.items():
        sold = min(int(round(can_sell[a])), max(0, held.get(a, 0) - locked.get(a, 0)))
        held[a] = held.get(a, 0) - sold
        out["sold"] += sold
        short = int(round(w)) - sold
        if short > 0:
            out["short"] += short
            out["short_by_asin"][a] = short
    return out


def stock_value(as_of=None, lookback_days: int = 30, conn=None, basis=None) -> dict:
    """The stock held on as_of (default today) priced three ways.

    Returns {
      as_of, rates, products, freight, duty, units,
      shipments: [shipment dict + held {asin: units}, units, products, freight, duty,
                  units_shipped, value_shipped, freight_basis / duty_basis
                  ('rate' | 'actual' | 'in freight' for Canada's duty),
                  freight_unit ($ a unit), duty_ratio ($ per $ of product),
                  duty_counted (Canada: = freight_paid)],
      earlier:   {units, products, freight, duty, by_asin}  (before the shipments listed),
      unshipped: the same for stock never shipped (UNSHIPPED_LOCATIONS),
      by_status: [{freight_paid, duty_paid, units, products, freight, duty,
                   shipments: [{name, units}], earlier_units}]  paid first,
      by_asin:   {asin: {units, unit_cost, products, freight, duty,
                         freight_paid_units, freight_unpaid_units, duty_paid_units,
                         duty_unpaid_units, duty_paid_products,
                         freight_rate_units / freight_actual ($ from actual bills),
                         duty_rate_products / duty_actual ($ from actual bills),
                         parts: [{source, kind, units, freight_paid, duty_paid,
                                  freight_basis, duty_basis, products, freight, duty}]}}
                 — parts = where the product's units are counted from (kind: a
                 shipment's kind, 'unshipped' or 'earlier'),
      factory:   {units, products, by_sku: [{sku, name, units, unit_cost, products}]},
      projection: None for today, else {to, days, sold, short, short_by_asin} (units),
      now:       the stock_now result to today (for its notes), basis
    }
    as_of before today counts as today."""
    import datetime as _dt
    from .cashflow_module import get_inventory_value_basis
    from .occasions import stock_now
    from .productions import get_unified_unit_cost_map

    today = _dt.date.today()
    day = max(as_of or today, today)
    own = conn is None
    conn = conn or get_conn()
    try:
        basis = basis if basis is not None else get_inventory_value_basis(conn)
        now = stock_now(basis, lookback_days, conn=conn, today=today)
        rates = get_rates(conn)
        ships = _shipments(conn)
    finally:
        if own:
            conn.close()
    cost = get_unified_unit_cost_map()

    def uc(a) -> float:
        return float(cost.get(str(a).upper(), 0) or 0)

    fr, dp = rates["freight_per_unit"], rates["duty_pct"] / 100.0
    def total(r) -> dict:
        return {a: r["onhand"].get(a, 0) + r["drafts"].get(a, 0)
                for a in set(r["onhand"]) | set(r["drafts"])}
    held = total(now)
    projection = None
    if day > today:
        projection = _project(basis, now, ships, held, (day - today).days, today)
        projection["to"] = day.isoformat()

    for s in ships:
        s["held"] = {}
    unshipped_at: dict[str, int] = {}
    for loc in UNSHIPPED_LOCATIONS:
        for a, u in ((basis.get("units_by_location") or {}).get(loc) or {}).items():
            unshipped_at[a] = unshipped_at.get(a, 0) + int(u)
    pending = [s for s in ships if s["kind"] != "received"]
    received = [s for s in ships if s["kind"] == "received"]
    unshipped: dict[str, int] = {}
    earlier: dict[str, int] = {}

    def take_into(s, a, left) -> int:
        take = min(left, s["by_asin"].get(a, 0))
        if take > 0:
            s["held"][a] = take
        return left - max(take, 0)

    for a, units in held.items():
        left = int(units)
        for s in pending:
            left = take_into(s, a, left) if left > 0 else left
        take = min(left, unshipped_at.get(a, 0))
        if take > 0:
            unshipped[a] = take
            left -= take
        for s in received:
            left = take_into(s, a, left) if left > 0 else left
        if left > 0:
            earlier[a] = left

    by_asin: dict[str, dict] = {}

    # Each shipment's freight per unit and duty per $ of product: its actual
    # amounts shared over what it shipped, else the rates. Canada: duty is in
    # the freight — paid with it, $0 of its own.
    for s in ships:
        s["units_shipped"] = int(sum(s["by_asin"].values()))
        s["value_shipped"] = sum(u * uc(a) for a, u in s["by_asin"].items())
        if s["freight_actual"] is not None:
            s["freight_basis"] = "actual"
            s["freight_unit"] = (s["freight_actual"] / s["units_shipped"]
                                 if s["units_shipped"] else 0.0)
        else:
            s["freight_basis"], s["freight_unit"] = "rate", fr
        if s["canada"]:
            s["duty_basis"], s["duty_ratio"] = "in freight", 0.0
            s["duty_counted"] = s["freight_paid"]
        else:
            s["duty_counted"] = s["duty_paid"]
            if s["duty_actual"] is not None:
                s["duty_basis"] = "actual"
                s["duty_ratio"] = (s["duty_actual"] / s["value_shipped"]
                                   if s["value_shipped"] else 0.0)
            else:
                s["duty_basis"], s["duty_ratio"] = "rate", dp

    def add(a, units, f_paid, d_paid, source, kind, f_unit=None, d_ratio=None,
            f_basis="rate", d_basis="rate") -> tuple[float, float, float]:
        f_unit = fr if f_unit is None else f_unit
        d_ratio = dp if d_ratio is None else d_ratio
        p = units * uc(a)
        f = units * f_unit if f_paid else 0.0
        d = p * d_ratio if d_paid else 0.0
        r = by_asin.setdefault(a, {"units": 0, "unit_cost": uc(a), "products": 0.0,
                                   "freight": 0.0, "duty": 0.0,
                                   "freight_paid_units": 0, "freight_unpaid_units": 0,
                                   "duty_paid_units": 0, "duty_unpaid_units": 0,
                                   "duty_paid_products": 0.0,
                                   "freight_rate_units": 0, "freight_actual": 0.0,
                                   "duty_rate_products": 0.0, "duty_actual": 0.0,
                                   "parts": []})
        r["units"] += units
        r["products"] += p
        r["freight"] += f
        r["duty"] += d
        r["freight_paid_units" if f_paid else "freight_unpaid_units"] += units
        r["duty_paid_units" if d_paid else "duty_unpaid_units"] += units
        if d_paid:
            r["duty_paid_products"] += p
        if f_paid:
            if f_basis == "actual":
                r["freight_actual"] += f
            else:
                r["freight_rate_units"] += units
        if d_paid:
            if d_basis == "actual":
                r["duty_actual"] += d
            elif d_basis == "rate":
                r["duty_rate_products"] += p
        r["parts"].append({"source": source, "kind": kind, "units": units,
                           "freight_paid": bool(f_paid), "duty_paid": bool(d_paid),
                           "freight_basis": f_basis if f_paid else None,
                           "duty_basis": d_basis if d_paid else None,
                           "products": p, "freight": f, "duty": d})
        return p, f, d

    for s in ships:
        s["units"], s["products"], s["freight"], s["duty"] = 0, 0.0, 0.0, 0.0
        for a, u in s["held"].items():
            p, f, d = add(a, u, s["freight_paid"], s["duty_counted"], s["name"], s["kind"],
                          s["freight_unit"], s["duty_ratio"], s["freight_basis"],
                          s["duty_basis"])
            s["units"] += u
            s["products"] += p
            s["freight"] += f
            s["duty"] += d
    e = {"units": 0, "products": 0.0, "freight": 0.0, "duty": 0.0, "by_asin": earlier}
    for a, u in earlier.items():
        p, f, d = add(a, u, True, True, EARLIER_NAME, "earlier")
        e["units"] += u
        e["products"] += p
        e["freight"] += f
        e["duty"] += d
    ns = {"units": 0, "products": 0.0, "freight": 0.0, "duty": 0.0, "by_asin": unshipped}
    for a, u in unshipped.items():
        p, _, _ = add(a, u, False, False, UNSHIPPED_NAME, "unshipped")
        ns["units"] += u
        ns["products"] += p

    # Stock by payment status: (freight paid, duty paid) → amounts, and the
    # shipments in it (the earlier stock has none).
    groups: dict[tuple, dict] = {}
    for key, name, part in ([((s["freight_paid"], s["duty_counted"]), s["name"], s)
                             for s in ships if s["units"]]
                            + ([((False, False), UNSHIPPED_NAME, ns)] if ns["units"] else [])
                            + ([((True, True), None, e)] if e["units"] else [])):
        g = groups.setdefault(key, {"freight_paid": key[0], "duty_paid": key[1], "units": 0,
                                    "products": 0.0, "freight": 0.0, "duty": 0.0,
                                    "shipments": [], "earlier_units": 0})
        for k in ("units", "products", "freight", "duty"):
            g[k] += part[k]
        if name is None:
            g["earlier_units"] += part["units"]
        else:
            g["shipments"].append({"name": name, "units": part["units"]})
    by_status = sorted(groups.values(), key=lambda g: (not g["freight_paid"], not g["duty_paid"]))

    from .shipments import get_stock_to_be_shipped
    factory = {"units": 0, "products": 0.0, "by_sku": []}
    for r in get_stock_to_be_shipped():
        u = int(r.get("# Units") or 0)
        if u <= 0:
            continue
        v = float(r.get("Product Cost ($)") or 0) + float(r.get("Service Cost ($)") or 0)
        factory["by_sku"].append({"sku": r["SKU"], "name": r.get("Product") or "",
                                  "units": u, "unit_cost": v / u, "products": v})
        factory["units"] += u
        factory["products"] += v

    tot = lambda k: sum(r[k] for r in by_asin.values())
    return {"as_of": day.isoformat(),
            "rates": rates, "units": int(tot("units")), "products": tot("products"),
            "freight": tot("freight"), "duty": tot("duty"),
            "shipments": ships, "earlier": e, "unshipped": ns, "by_status": by_status,
            "by_asin": by_asin, "factory": factory,
            "projection": projection, "now": now, "basis": basis}
