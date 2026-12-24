"""
db/products_catalog.py — Suppliers, Items, Products Catalog, and cost calculations.
"""

from .database import get_conn


def gtin14(code) -> str:
    """The product's GTIN as the 14 digits Walmart WFS (and GS1) expect.

    A UPC-A (12 digits), EAN-13 (13), GTIN-8 or GTIN-14 is left-padded with
    zeros to 14; separators are dropped. Returns "" when the code is empty, has
    another length, or fails its check digit — so a wrong number is never sent
    as if it were one (an EAN-13 used to come out as 15 digits).
    """
    digits = "".join(ch for ch in str(code or "") if ch.isdigit())
    if len(digits) not in (8, 12, 13, 14):
        return ""
    g = digits.zfill(14)
    total = sum(int(d) * (3 if i % 2 == 0 else 1) for i, d in enumerate(g[:13]))
    return g if (10 - total % 10) % 10 == int(g[13]) else ""


# ══════════════════════════════════════════════════════════════════════════════
# SUPPLIERS
# ══════════════════════════════════════════════════════════════════════════════

def get_suppliers() -> list[dict]:
    conn = get_conn()
    rows = conn.execute(
        """SELECT id, name, category, is_manufacturer, notes,
                  address, contact_person, email, tel
           FROM suppliers ORDER BY name"""
    ).fetchall()
    conn.close()
    return [dict(r) for r in rows]


def upsert_supplier(name: str, category: str, is_manufacturer: int, notes: str,
                    address: str = "", contact_person: str = "",
                    email: str = "", tel: str = "",
                    supplier_id: int | None = None) -> int:
    conn = get_conn()
    with conn:
        if supplier_id:
            conn.execute(
                """UPDATE suppliers
                   SET name=?, category=?, is_manufacturer=?, notes=?,
                       address=?, contact_person=?, email=?, tel=?
                   WHERE id=?""",
                (name, category, is_manufacturer, notes,
                 address, contact_person, email, tel, supplier_id),
            )
            result_id = supplier_id
        else:
            cur = conn.execute(
                """INSERT INTO suppliers (name, category, is_manufacturer, notes,
                                          address, contact_person, email, tel)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(name) DO UPDATE SET
                       category=excluded.category,
                       is_manufacturer=excluded.is_manufacturer,
                       notes=excluded.notes,
                       address=excluded.address,
                       contact_person=excluded.contact_person,
                       email=excluded.email,
                       tel=excluded.tel""",
                (name, category, is_manufacturer, notes,
                 address, contact_person, email, tel),
            )
            # If INSERT triggered the conflict branch, fetch the existing id
            if cur.lastrowid and cur.lastrowid != 0:
                result_id = cur.lastrowid
            else:
                result_id = conn.execute(
                    "SELECT id FROM suppliers WHERE name=?", (name,)
                ).fetchone()[0]
    conn.close()
    return result_id


def delete_supplier(supplier_id: int):
    conn = get_conn()
    with conn:
        conn.execute("DELETE FROM suppliers WHERE id=?", (supplier_id,))
    conn.close()


# ══════════════════════════════════════════════════════════════════════════════
# ITEMS
# ══════════════════════════════════════════════════════════════════════════════

def get_items() -> list[dict]:
    conn = get_conn()
    rows = conn.execute("""
        SELECT i.id, i.part_id, i.name, i.item_type, i.supplier_id,
               s.name AS supplier_name,
               i.manufacturer_cost, i.service_cost,
               (i.manufacturer_cost + i.service_cost) AS total_cost,
               i.net_weight_grams, i.hst_code_na, i.hst_code_uk, i.currency, i.notes
        FROM items i
        LEFT JOIN suppliers s ON s.id = i.supplier_id
        ORDER BY i.part_id, i.name
    """).fetchall()
    conn.close()
    return [dict(r) for r in rows]


def upsert_item(data: dict, item_id: int | None = None) -> int:
    conn = get_conn()
    fields = (
        data.get("part_id"), data.get("name"), data.get("item_type"), data.get("supplier_id"),
        data.get("manufacturer_cost", 0), data.get("service_cost", 0),
        data.get("net_weight_grams"), data.get("hst_code_na"), data.get("hst_code_uk"),
        data.get("currency", "USD"), data.get("notes"),
    )
    with conn:
        if item_id:
            conn.execute("""
                UPDATE items
                SET part_id=?, name=?, item_type=?, supplier_id=?, manufacturer_cost=?,
                    service_cost=?, net_weight_grams=?, hst_code_na=?, hst_code_uk=?,
                    currency=?, notes=?, updated_at=datetime('now')
                WHERE id=?
            """, (*fields, item_id))
            result_id = item_id
        else:
            cur = conn.execute("""
                INSERT INTO items
                    (part_id, name, item_type, supplier_id, manufacturer_cost, service_cost,
                     net_weight_grams, hst_code_na, hst_code_uk, currency, notes)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, fields)
            result_id = cur.lastrowid
    conn.close()
    return result_id


def delete_item(item_id: int):
    conn = get_conn()
    with conn:
        conn.execute("DELETE FROM items WHERE id=?", (item_id,))
    conn.close()


# ══════════════════════════════════════════════════════════════════════════════
# PRODUCTS CATALOG
# ══════════════════════════════════════════════════════════════════════════════

def get_products_catalog() -> list[dict]:
    conn = get_conn()
    rows = conn.execute(
        "SELECT * FROM products_catalog ORDER BY name"
    ).fetchall()
    conn.close()
    return [dict(r) for r in rows]


# Columns a caller may set through upsert_product_catalog, in INSERT order.
_CATALOG_FIELDS = (
    "asin", "sku", "upc", "name", "product_type",
    "width_cm", "length_cm", "height_cm", "weight_gr",
    "is_new_product", "notes",
    "carton_units", "carton_length_cm", "carton_width_cm",
    "carton_height_cm", "carton_nw_kg", "carton_gw_kg", "carton_cbm",
    "part_id_1", "part_id_2", "image_url",
)


def upsert_product_catalog(data: dict, product_id: int | None = None) -> int:
    """
    Insert a product, or update product `product_id`.

    An update writes only the keys present in `data`; every other column keeps
    its stored value. A caller that does not know a field (a CSV without an
    image_url column, the editor that has no weight column) therefore cannot
    erase it. To clear a field, pass the key with None.
    """
    conn = get_conn()
    with conn:
        if product_id:
            keys = [k for k in _CATALOG_FIELDS if k in data]
            vals = [int(data[k] or 0) if k == "is_new_product" else data[k] for k in keys]
            sets = "".join(f"{k}=?, " for k in keys)
            conn.execute(
                f"UPDATE products_catalog SET {sets}updated_at=datetime('now') WHERE id=?",
                (*vals, product_id),
            )
            result_id = product_id
        else:
            fields = tuple(
                int(data.get(k) or 0) if k == "is_new_product" else data.get(k)
                for k in _CATALOG_FIELDS
            )
            cur = conn.execute(
                f"INSERT INTO products_catalog ({', '.join(_CATALOG_FIELDS)}) "
                f"VALUES ({', '.join('?' * len(_CATALOG_FIELDS))})",
                fields,
            )
            result_id = cur.lastrowid
    conn.close()
    return result_id


def _ed_text(v):
    if v is None or (isinstance(v, float) and v != v):
        return None
    s = str(v).strip()
    return s or None


def _ed_num(v):
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return None if f != f or f == 0 else f


def _ed_int(v):
    f = _ed_num(v)
    return int(f) if f is not None else None


def _ed_bool(v):
    if v is None or (isinstance(v, float) and v != v):
        return 0
    if isinstance(v, str):
        return 1 if v.strip().lower() in ("1", "true", "yes") else 0
    return 1 if v else 0


def _ed_part(v):
    s = _ed_text(v)
    return None if s in (None, "—") else s


# Catalog editor column → (products_catalog column, cell → stored value).
# The same conversion the editor's Save All has always used.
EDITOR_FIELDS = {
    "ASIN":      ("asin",             lambda v: (_ed_text(v) or "").upper() or None),
    "SKU":       ("sku",              _ed_text),
    "UPC":       ("upc",              _ed_text),
    "Name":      ("name",             _ed_text),
    "Type":      ("product_type",     _ed_text),
    "W (cm)":    ("width_cm",         _ed_num),
    "L (cm)":    ("length_cm",        _ed_num),
    "H (cm)":    ("height_cm",        _ed_num),
    "New?":      ("is_new_product",   _ed_bool),
    "Notes":     ("notes",            _ed_text),
    "Ctn Units": ("carton_units",     _ed_int),
    "Ctn L":     ("carton_length_cm", _ed_num),
    "Ctn W":     ("carton_width_cm",  _ed_num),
    "Ctn H":     ("carton_height_cm", _ed_num),
    "NW (kg)":   ("carton_nw_kg",     _ed_num),
    "GW (kg)":   ("carton_gw_kg",     _ed_num),
    "CBM":       ("carton_cbm",       _ed_num),
    "Part 1":    ("part_id_1",        _ed_part),
    "Part 2":    ("part_id_2",        _ed_part),
    "Img URL":   ("image_url",        _ed_text),
}


def _editor_row_to_data(row: dict) -> dict:
    return {col: conv(row.get(label)) for label, (col, conv) in EDITOR_FIELDS.items()}


def plan_catalog_save(original: dict, rows: list[dict]):
    """
    Work out what the catalog editor's Save All must write.

    original: {product id: editor row} as loaded when the table was built.
    rows:     the editor's rows now (edits applied, deleted rows gone, new rows
              with _id None).

    Returns (updates, inserts, deletes):
      updates — [(id, {column: value})] only the fields the user changed;
      inserts — [data] for new rows that have a name;
      deletes — ids the user removed from the table.

    The table is a copy taken when the page loaded. Writing every row from it
    put back whatever it held then: images fetched since, a CSV import, a
    product added from Bundles were erased or deleted by the next save. Only
    the user's own changes are written now; a product the table never showed
    is never deleted.
    """
    updates, inserts, seen = [], [], set()
    for r in rows:
        pid = r.get("_id")
        if pid is not None:
            seen.add(pid)
        data = _editor_row_to_data(r)
        if not data["name"]:
            continue                      # a nameless row is neither saved nor deleted
        if pid is None:
            inserts.append(data)
            continue
        before = original.get(pid)
        if before is None:
            updates.append((pid, data))
            continue
        old = _editor_row_to_data(before)
        changed = {k: v for k, v in data.items() if v != old[k]}
        if changed:
            updates.append((pid, changed))
    deletes = [pid for pid in original if pid not in seen]
    return updates, inserts, deletes


def delete_product_catalog(product_id: int):
    conn = get_conn()
    conn.execute("DELETE FROM product_components WHERE product_id=?", (product_id,))
    conn.execute("DELETE FROM products_catalog WHERE id=?", (product_id,))
    conn.commit()
    conn.close()


def delete_all_products_catalog():
    """Delete every product and its components."""
    conn = get_conn()
    with conn:
        conn.execute("DELETE FROM product_components")
        conn.execute("DELETE FROM products_catalog")
    conn.close()


def get_product_components(product_id: int) -> list[dict]:
    conn = get_conn()
    rows = conn.execute("""
        SELECT pc.id, pc.item_id, pc.quantity,
               i.part_id, i.name AS item_name, i.item_type,
               i.manufacturer_cost, i.service_cost, i.net_weight_grams,
               s.name AS supplier_name
        FROM product_components pc
        JOIN items i ON i.id = pc.item_id
        LEFT JOIN suppliers s ON s.id = i.supplier_id
        WHERE pc.product_id = ?
        ORDER BY i.part_id, i.name
    """, (product_id,)).fetchall()
    conn.close()
    return [dict(r) for r in rows]


def set_product_components(product_id: int, components: list[dict]):
    """Replace all components for a product. components = [{"item_id": X, "quantity": Y}]"""
    conn = get_conn()
    with conn:
        conn.execute("DELETE FROM product_components WHERE product_id=?", (product_id,))
        for comp in components:
            conn.execute("""
                INSERT INTO product_components (product_id, item_id, quantity)
                VALUES (?, ?, ?)
                ON CONFLICT(product_id, item_id) DO UPDATE SET quantity=excluded.quantity
            """, (product_id, comp["item_id"], comp.get("quantity", 1)))
    conn.close()


# ══════════════════════════════════════════════════════════════════════════════
# COST CALCULATION
# ══════════════════════════════════════════════════════════════════════════════

def calc_product_cost(product_id: int) -> dict:
    """
    Returns a detailed cost breakdown for a product using part_id_1 / part_id_2.
    Each referenced item contributes qty=1.
    {
      items: [{part_id, name, mfg_cost, service_cost, subtotal, weight_gr}],
      total_manufacturer, total_service,
      shipping_cost, landed_cost, total_weight_gr,
    }
    """
    conn = get_conn()
    product = conn.execute(
        "SELECT part_id_1, part_id_2 FROM products_catalog WHERE id=?", (product_id,)
    ).fetchone()
    if not product:
        conn.close()
        return {}

    # TODO: compute dynamically from product dimensions once size tiers are set up.
    # For now use a flat $0.50 USD per product.
    shipping_cost = 0.50

    part_ids = [p for p in (product["part_id_1"], product["part_id_2"]) if p]
    item_rows = []
    total_manufacturer = 0.0
    total_service = 0.0
    total_weight_gr = 0.0

    for pid in part_ids:
        item = conn.execute(
            "SELECT part_id, name, manufacturer_cost, service_cost, net_weight_grams FROM items WHERE part_id=?",
            (pid,)
        ).fetchone()
        if not item:
            continue
        mfg = item["manufacturer_cost"] or 0.0
        svc = item["service_cost"] or 0.0
        wt  = item["net_weight_grams"] or 0.0
        item_rows.append({
            "part_id":      item["part_id"] or "",
            "name":         item["name"],
            "mfg_cost":     mfg,
            "service_cost": svc,
            "subtotal":     mfg + svc,
            "weight_gr":    wt,
        })
        total_manufacturer += mfg
        total_service += svc
        total_weight_gr += wt

    conn.close()
    landed_cost = total_manufacturer + total_service + shipping_cost

    return {
        "items": item_rows,
        "total_manufacturer": total_manufacturer,
        "total_service": total_service,
        "shipping_cost": shipping_cost,
        "landed_cost": landed_cost,
        "total_weight_gr": total_weight_gr,
    }


def sync_product_to_costs(product_id: int):
    """No-op: product_costs is now a VIEW computed from products_catalog."""
    pass


# ══════════════════════════════════════════════════════════════════════════════
# CSV IMPORT
# ══════════════════════════════════════════════════════════════════════════════

def import_items_csv(file_obj) -> tuple[int, list[str]]:
    """
    Import items from CSV: update the matching item, insert a new one otherwise.

    Matching: a row with a part_id matches only that part_id (not found → a new
    item). A row without one matches by name (case-insensitive) — only when
    exactly one item has that name: with several (most parts are called
    'Ceramic Mug') the row is skipped with a warning rather than updating
    whichever came first. Rows that would write the same component are all
    skipped with a warning: a part_id given twice, a name given twice without
    a part_id, or a row whose item another row of the file already changed.

    Updating: an empty cell (or a column the file doesn't have) keeps what the
    item has — a blank cost never wipes a cost to 0, nor a missing supplier
    the item's supplier, nor a blank name the name. A weight of 0 clears the
    weight. A new item gets 0 costs, type 'other' and USD, and needs a name.

    Expected columns (case-insensitive, spaces→underscores):
      name*, part_id, item_type, supplier_name, manufacturer_cost, service_cost,
      net_weight_grams (or net_width_cm), hst_code_na (or hst_code),
      hst_code_uk, currency, notes
    (* required column; a row may leave it empty when its part_id is known)
    Returns (rows_imported, warnings).
    """
    import pandas as pd

    try:
        sample = file_obj.read(4096)
        if isinstance(sample, bytes):
            sample = sample.decode("utf-8", errors="replace")
        file_obj.seek(0)
        first_line = sample.split("\n")[0]
        sep = "\t" if first_line.count("\t") >= first_line.count(",") else ","
        df = pd.read_csv(file_obj, dtype=str, sep=sep)
    except Exception as e:
        return 0, [f"Failed to read CSV: {e}"]

    df.columns = [c.strip().lower().replace(" ", "_") for c in df.columns]

    missing = [c for c in ("name",) if c not in df.columns]
    if missing:
        return 0, [f"Missing required columns: {missing}"]

    # Build supplier name → id map (case-insensitive, whitespace-stripped)
    suppliers = get_suppliers()
    sup_map = {s["name"].strip().lower(): s["id"] for s in suppliers}
    valid_supplier_names = [s["name"] for s in suppliers]

    warnings: list[str] = []
    imported = 0

    def _s(row, col):
        v = str(row.get(col, "")).strip()
        return v if v and v.lower() != "nan" else None

    # Rows that would write the same component: all skipped (see the docstring)
    from collections import Counter
    pid_count = Counter(_s(r, "part_id") for _, r in df.iterrows() if _s(r, "part_id"))
    name_count = Counter((_s(r, "name") or "").lower() for _, r in df.iterrows()
                         if not _s(r, "part_id") and _s(r, "name"))
    written: set[int] = set()

    conn = get_conn()
    for i, (_, row) in enumerate(df.iterrows()):
        line = i + 2                           # the file's line (the header is line 1)
        name = _s(row, "name")
        part_id_val = _s(row, "part_id")
        label = f"Row {line} ('{name or part_id_val}')"
        if not name and not part_id_val:
            if any(_s(row, c) for c in df.columns):
                warnings.append(f"Row {line} skipped: it has no name and no part_id.")
            continue
        if part_id_val and pid_count[part_id_val] > 1:
            warnings.append(f"{label} skipped: part_id {part_id_val} is in the file "
                            f"{pid_count[part_id_val]} times — keep one row for it.")
            continue
        if not part_id_val and name_count[name.lower()] > 1:
            warnings.append(f"{label} skipped: {name_count[name.lower()]} rows of the file "
                            f"have this name and no part_id — add each one's part_id.")
            continue

        def _f(col):
            """A number, or None when the cell is empty / not a number."""
            v = _s(row, col)
            if v is None:
                return None
            try:
                return float(v)
            except (TypeError, ValueError):
                warnings.append(f"{label}: {col} '{v}' is not a number — ignored.")
                return None

        # Resolve supplier — must exist in the closed list
        sup_id = None
        sup_name_raw = _s(row, "supplier_name")
        if sup_name_raw:
            key = sup_name_raw.lower()
            if key in sup_map:
                sup_id = sup_map[key]
            else:
                warnings.append(
                    f"{label}: supplier '{sup_name_raw}' not found. "
                    f"Valid names: {', '.join(valid_supplier_names)}. The row's supplier "
                    f"was ignored."
                )

        weight = _f("net_weight_grams")
        if weight is None:
            weight = _f("net_width_cm")
        clear_weight = weight == 0             # 0 clears it (the editor keeps none as empty)
        # None = the cell was empty: keep the item's value (or the default for a new one)
        given = {
            "part_id":           part_id_val,
            "name":              name,
            "item_type":         _s(row, "item_type"),
            "supplier_id":       sup_id,
            "manufacturer_cost": _f("manufacturer_cost"),
            "service_cost":      _f("service_cost"),
            "net_weight_grams":  None if clear_weight else weight,
            "hst_code_na":       _s(row, "hst_code_na") or _s(row, "hst_code"),
            "hst_code_uk":       _s(row, "hst_code_uk"),
            "currency":          _s(row, "currency"),
            "notes":             _s(row, "notes"),
        }

        try:
            # Lookup: part_id only when given (not found → a new item — different
            # part_ids are different items even if they share a name); else the
            # name, and only if exactly one item has it.
            if part_id_val:
                found = conn.execute(
                    "SELECT * FROM items WHERE part_id=?", (part_id_val,)
                ).fetchall()
            else:
                found = conn.execute(
                    "SELECT * FROM items WHERE LOWER(TRIM(name))=LOWER(?)", (name,)
                ).fetchall()
                if len(found) > 1:
                    warnings.append(
                        f"{label} skipped: {len(found)} components have this name — "
                        f"add its part_id to say which one."
                    )
                    continue
            existing = dict(found[0]) if found else None
            if existing and existing["id"] in written:
                warnings.append(f"{label} skipped: another row of this file already "
                                f"changed this component.")
                continue
            if not existing and not name:
                warnings.append(f"{label} skipped: part_id {part_id_val} is not a component "
                                f"yet, and a new one needs a name.")
                continue

            if existing:
                data = {k: (v if v is not None else existing.get(k)) for k, v in given.items()}
                if clear_weight:
                    data["net_weight_grams"] = None
            else:
                data = dict(given)
                data["item_type"] = data["item_type"] or "other"
                data["currency"] = data["currency"] or "USD"
                data["manufacturer_cost"] = data["manufacturer_cost"] or 0.0
                data["service_cost"] = data["service_cost"] or 0.0
                if part_id_val and conn.execute(
                        "SELECT 1 FROM items WHERE LOWER(TRIM(name))=LOWER(?) AND "
                        "(part_id IS NULL OR TRIM(part_id)='')", (name,)).fetchone():
                    warnings.append(f"{label}: added as a new component — a '{name}' "
                                    f"without a part_id is still there (give it its part_id "
                                    f"in the table if this row was meant for it).")
            item_id = upsert_item(data, item_id=existing["id"] if existing else None)
            written.add(item_id)
            imported += 1
        except Exception as e:
            warnings.append(f"{label} skipped: {e}")

    conn.close()
    return imported, warnings


def import_products_catalog_csv(file_obj) -> tuple[int, list[str]]:
    """
    Import products from CSV. One row per product.

    Product columns (case-insensitive, spaces→underscores):
      name*, asin, sku, upc, product_type,
      width_cm, length_cm, height_cm,
      is_new_product, notes,
      carton_units, carton_length_cm, carton_width_cm, carton_height_cm,
      carton_nw_kg, carton_gw_kg, carton_cbm,
      part_id_1, part_id_2   ← items.part_id references (each qty=1)

    (* required)
    Returns (rows_saved, warnings).
    """
    import pandas as pd

    try:
        sample = file_obj.read(4096)
        if isinstance(sample, bytes):
            sample = sample.decode("utf-8", errors="replace")
        file_obj.seek(0)
        first_line = sample.split("\n")[0]
        sep = "\t" if first_line.count("\t") >= first_line.count(",") else ","
        df = pd.read_csv(file_obj, dtype=str, sep=sep)
    except Exception as e:
        return 0, [f"Failed to read CSV: {e}"]

    df.columns = [c.strip().lower().replace(" ", "_") for c in df.columns]
    _dup_cols = sorted(set(df.columns[df.columns.duplicated()]))
    df = df.loc[:, ~df.columns.duplicated()]      # 'Image URL' + 'image_url' → keep the first

    if "name" not in df.columns:
        return 0, ["Missing required column: 'name'"]

    # Build item lookup: part_id → id (primary), name → id (fallback)
    items_list = get_items()
    item_map_by_part_id = {i["part_id"]: i["id"] for i in items_list if i.get("part_id")}
    item_map = {i["name"].lower(): i["id"] for i in items_list}

    warnings: list[str] = []
    if _dup_cols:
        warnings.append(f"Column(s) appear twice in the file: {', '.join(_dup_cols)} — the first one was used.")
    saved = 0

    def _f(row, col, default=0.0):
        try:
            v = row.get(col)
            return float(v) if v and str(v).strip() not in ("", "nan") else default
        except Exception:
            return default

    def _s(row, col):
        v = str(row.get(col, "")).strip()
        return v if v and v != "nan" else None

    # Group rows by (asin, name) key to accumulate components
    conn = get_conn()
    processed: dict[str, int] = {}  # key → product_id
    claimed: set[int] = set()       # catalog ids this file already updated

    # Build item lookup: part_id → part_id (validate existence)
    valid_part_ids = {i["part_id"] for i in get_items() if i.get("part_id")}

    for _, row in df.iterrows():
        name = str(row.get("name", "")).strip()
        if not name:
            continue
        asin = (_s(row, "asin") or "").strip().upper() or None

        # Find existing product by ASIN then name
        # (the catalog can hold several rows per ASIN: prefer the one whose name
        # matches most exactly, then one this file has not updated yet, then the
        # oldest. Stored names may carry a trailing space; the file's are stripped.)
        existing_id = None
        if asin:
            ids = [r[0] for r in conn.execute(
                "SELECT id FROM products_catalog WHERE asin=? "
                "ORDER BY name=? DESC, TRIM(name)=? DESC, LOWER(TRIM(name))=LOWER(?) DESC, id",
                (asin, name, name, name)).fetchall()]
            existing_id = next((i for i in ids if i not in claimed), ids[0] if ids else None)
        if existing_id is None:
            ids = [r[0] for r in conn.execute(
                "SELECT id FROM products_catalog WHERE LOWER(TRIM(name))=LOWER(?) "
                "ORDER BY name=? DESC, TRIM(name)=? DESC, id",
                (name, name, name)).fetchall()]
            existing_id = next((i for i in ids if i not in claimed), ids[0] if ids else None)
        if existing_id is not None:
            claimed.add(existing_id)

        # Validate part_id references
        p1_raw = _s(row, "part_id_1")
        p2_raw = _s(row, "part_id_2")
        p1 = p1_raw if p1_raw and p1_raw in valid_part_ids else None
        p2 = p2_raw if p2_raw and p2_raw in valid_part_ids else None
        if p1_raw and not p1:
            warnings.append(f"Product '{name}': part_id_1 '{p1_raw}' not found in items — ignored.")
        if p2_raw and not p2:
            warnings.append(f"Product '{name}': part_id_2 '{p2_raw}' not found in items — ignored.")

        data = {
            "asin":           asin,
            "sku":            _s(row, "sku"),
            "upc":            _s(row, "upc"),
            "name":           name,
            "product_type":   _s(row, "product_type"),
            "width_cm":       _f(row, "width_cm") or None,
            "length_cm":      _f(row, "length_cm") or None,
            "height_cm":      _f(row, "height_cm") or None,
            "weight_gr":      _f(row, "weight_gr") or None,
            "is_new_product": 1 if str(row.get("is_new_product", "")).strip().lower() in ("1", "true", "yes") else 0,
            "notes":          _s(row, "notes"),
            "carton_units":       int(_f(row, "carton_units") or 0) or None,
            "carton_length_cm":   _f(row, "carton_length_cm") or None,
            "carton_width_cm":    _f(row, "carton_width_cm") or None,
            "carton_height_cm":   _f(row, "carton_height_cm") or None,
            "carton_nw_kg":       _f(row, "carton_nw_kg") or None,
            "carton_gw_kg":       _f(row, "carton_gw_kg") or None,
            "carton_cbm":         _f(row, "carton_cbm") or None,
            "part_id_1":      p1,
            "part_id_2":      p2,
            "image_url":      _s(row, "image_url"),
        }
        if existing_id is not None:
            # Update only what the file carries: a column the CSV does not
            # have keeps its stored value (older exports had no image_url, so
            # a round trip used to erase every image). A blank image_url cell
            # also keeps the stored image — images are fetched, not typed;
            # clear one in the editor.
            data = {k: v for k, v in data.items() if k == "name" or k in df.columns}
            if not data.get("image_url"):
                data.pop("image_url", None)
            # an unknown part id is ignored (as the warning says), not cleared
            if p1_raw and not p1:
                data.pop("part_id_1", None)
            if p2_raw and not p2:
                data.pop("part_id_2", None)
        try:
            upsert_product_catalog(data, product_id=existing_id)
            saved += 1
        except Exception as e:
            warnings.append(f"Product '{name}' skipped: {e}")

    conn.close()
    return saved, warnings
