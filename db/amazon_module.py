"""
amazon_module.py
────────────────
Self-contained Amazon Transaction module.
Drop this file into any Python project (Flask, Streamlit, CLI).

Exports:
  parse_amazon_transactions(filepath) -> list[dict]
  plan_import(conn, transactions) -> dict      (what an import would do; no writes)
  insert_transactions(conn, transactions) -> dict
  init_amazon_tables(conn)
  render_amazon_upload_ui(conn)   [Streamlit only]
  TAX_OWED_SQL / NET_EX_TAX_SQL   (Canadian GST/HST: owed to CRA, not income)
"""

import hashlib
import os
import tempfile

MONTHS = ["Jan","Feb","Mar","Apr","May","Jun","Jul","Aug","Sep","Oct","Nov","Dec"]

# ── Marketplace domain → (code, currency) ─────────────────────────────────────
_DOMAIN_MP_MAP = [
    ("amazon.com.br",  ("BR", "BRL")),
    ("amazon.com.mx",  ("MX", "MXN")),
    ("amazon.com.au",  ("AU", "AUD")),
    ("amazon.com.be",  ("BE", "EUR")),
    ("amazon.com.tr",  ("TR", "TRY")),
    ("amazon.co.uk",   ("UK", "GBP")),
    ("amazon.co.jp",   ("JP", "JPY")),
    ("amazon.com",     ("US", "USD")),
    ("amazon.ca",      ("CA", "CAD")),
    ("amazon.de",      ("DE", "EUR")),
    ("amazon.fr",      ("FR", "EUR")),
    ("amazon.es",      ("ES", "EUR")),
    ("amazon.it",      ("IT", "EUR")),
    ("amazon.nl",      ("NL", "EUR")),
    ("amazon.pl",      ("PL", "PLN")),
    ("amazon.se",      ("SE", "SEK")),
    ("amazon.ie",      ("IE", "EUR")),
    ("amazon.in",      ("IN", "INR")),
    ("amazon.sg",      ("SG", "SGD")),
    ("amazon.ae",      ("AE", "AED")),
    ("amazon.sa",      ("SA", "SAR")),
    ("amazon.cn",      ("CN", "CNY")),
]

MARKETPLACE_MAP = {
    "A2EUQ1WTGCTBG2": ("CA", "CAD"),
    "ATVPDKIKX0DER":  ("US", "USD"),
    "A1F83G8C2ARO7P": ("UK", "GBP"),
    "A1PA6795UKMFR9": ("DE", "EUR"),
    "A13V1IB3VIYZZH": ("FR", "EUR"),
    "A1RKKUPIHCS9HS": ("ES", "EUR"),
    "APJ6JRA9NG5V4":  ("IT", "EUR"),
    "A1805IZSGTT6HS": ("NL", "EUR"),
    "A2NODRKZP88ZB9": ("SE", "SEK"),
    "A1C3SOZRARQ6R3": ("PL", "PLN"),
    "A1F83G8C2ARO7P": ("UK", "GBP"),
    "AMEN7PMS3EDWL":  ("BE", "EUR"),
    "A2VIGQ35RCS4UG": ("AE", "AED"),
    "A17E79C6D8DWNP": ("SA", "SAR"),
    "A21TJRUUN4KGV":  ("IN", "INR"),
    "A39IBJ37TRP1C6": ("AU", "AUD"),
    "A1VC38T7YXB528": ("JP", "JPY"),
}

_MP_CODE_TO_CURRENCY = {
    "US": "USD", "CA": "CAD", "UK": "GBP",
    "DE": "EUR", "FR": "EUR", "ES": "EUR", "IT": "EUR",
    "NL": "EUR", "BE": "EUR", "IE": "EUR", "PL": "PLN",
    "SE": "SEK", "AU": "AUD", "MX": "MXN", "BR": "BRL",
}


def _normalize_marketplace(raw):
    raw = (raw or "").strip()
    if raw in MARKETPLACE_MAP:
        return MARKETPLACE_MAP[raw]
    lower = raw.lower()
    for domain, result in _DOMAIN_MP_MAP:
        if domain in lower:
            return result
    code = raw.upper()[:8] or "US"
    return (code, _MP_CODE_TO_CURRENCY.get(code, "USD"))


# ── Month name maps ────────────────────────────────────────────────────────────
MONTH_NAMES = ["Jan","Feb","Mar","Apr","May","Jun","Jul","Aug","Sep","Oct","Nov","Dec"]

EU_MONTH_MAP = {
    # French
    "janv": "Jan", "janv.": "Jan", "févr": "Feb", "févr.": "Feb",
    "mars": "Mar", "avr":   "Apr", "avr.": "Apr", "mai":   "May",
    "juin": "Jun", "juil":  "Jul", "juil.":"Jul", "août":  "Aug",
    "sept": "Sep", "sept.": "Sep", "oct":  "Oct", "oct.":  "Oct",
    "nov":  "Nov", "nov.":  "Nov", "déc":  "Dec", "déc.":  "Dec",
    # Polish
    "sty": "Jan", "lut": "Feb", "mar": "Mar", "kwi": "Apr",
    "maj": "May", "cze": "Jun", "lip": "Jul", "sie": "Aug",
    "wrz": "Sep", "paź": "Oct", "lis": "Nov", "gru": "Dec",
    # German
    "jan": "Jan", "feb": "Feb", "mär": "Mar", "apr": "Apr",
    "jun": "Jun", "jul": "Jul", "aug": "Aug", "sep": "Sep",
    "okt": "Oct", "dez": "Dec",
    # Spanish
    "ene": "Jan", "abr": "Apr", "ago": "Aug", "dic": "Dec",
    # Italian
    "gen": "Jan", "mag": "May", "giu": "Jun", "lug": "Jul",
    "set": "Sep", "ott": "Oct",
    # Dutch
    "mrt": "Mar", "mei": "May",
    # Swedish
    "juni": "Jun", "juli": "Jul",
}

# ── TX type canonicalization ───────────────────────────────────────────────────
EU_TYPE_MAP = {
    # French
    "commande":                             "Order",
    "remboursement":                        "Refund",
    "transférer":                           "Transfer",
    "frais de service":                     "Service Fee",
    "dette":                                "Debt",
    "frais d'inventaire fba":               "FBA Inventory Fee",
    "frais d'inventaire de l'expédition par amazon": "FBA Inventory Fee",
    "frais fba":                            "FBA Inventory Fee",
    # Polish
    "zamówienie":                           "Order",
    "zwrot":                                "Refund",
    "przelew":                              "Transfer",
    "opłata za usługę":                     "Service Fee",
    "dług":                                 "Debt",
    "fba — opłata za zapasy":               "FBA Inventory Fee",
    "fba opłata za zapasy":                 "FBA Inventory Fee",
    # German
    "bestellung":                           "Order",
    "erstattung":                           "Refund",
    "überweisung":                          "Transfer",
    "servicegebühr":                        "Service Fee",
    "fba-lagergebühren":                    "FBA Inventory Fee",
    # Spanish
    "pedido":                               "Order",
    "reembolso":                            "Refund",
    "transferencia":                        "Transfer",
    "tarifa de servicio":                   "Service Fee",
    # Italian
    "ordine":                               "Order",
    "rimborso":                             "Refund",
    "trasferimento":                        "Transfer",
    "commissione di servizio":              "Service Fee",
    # Dutch
    "bestelling":                           "Order",
    "terugbetaling":                        "Refund",
    "overdracht":                           "Transfer",
    "servicekosten":                        "Service Fee",
    # Swedish
    "beställning":                          "Order",
    "återbetalning":                        "Refund",
    "överföring":                           "Transfer",
    "serviceavgift":                        "Service Fee",
}

_TYPE_CANON = {
    "order":                   "Order",
    "order payment":           "Order Payment",
    "order retrocharge":       "Order Retrocharge",
    "order_retrocharge":       "Order Retrocharge",
    "refund":                  "Refund",
    "adjustment":              "Adjustment",
    "transfer":                "Transfer",
    "debt":                    "Debt",
    "liquidations":            "Liquidations",
    "service fee":             "Service Fee",
    "service fees":            "Service Fee",
    "service charges":         "Service Fee",
    "amazon fees":             "Amazon Fees",
    "amazon charges":          "Amazon Fees",
    "fba inventory fee":       "FBA Inventory Fee",
    "fba transaction fees":    "FBA Transaction Fees",
    "fba transaction fee":     "FBA Transaction Fees",
    "inventory reimbursement": "Inventory Reimbursement",
    "a-to-z guarantee claim":  "A-to-z Guarantee Claim",
}

def _canon_type(t):
    key = (t or "").strip().lower()
    return _TYPE_CANON.get(key) or EU_TYPE_MAP.get(key) or (t or "").strip()


# ── EU column name → standard English name ────────────────────────────────────
EU_COL_NAME_MAP = {
    # date/time
    "date/heure":            "date/time",
    "datum/uhrzeit":         "date/time",
    "fecha/hora":            "date/time",
    "fecha_y_hora":          "date/time",
    "data/ora":              "date/time",
    "data/ora:":             "date/time",
    "datum/tijd":            "date/time",
    "data/godzina":          "date/time",
    "datum/tid":             "date/time",
    # type
    "typ":                   "type",
    "tipo":                  "type",
    # order id
    "numéro_de_la_commande": "order_id",
    "bestellnummer":         "order_id",
    "número_del_pedido":     "order_id",
    "numero_d'ordine":       "order_id",
    "bestelnummer":          "order_id",
    "identyfikator_zamówienia": "order_id",
    "ordernummer":           "order_id",
    # description
    "beschreibung":          "description",
    "descripción":           "description",
    "descrizione":           "description",
    "omschrijving":          "description",
    "opis":                  "description",
    "produktbeskrivning":    "description",
    # marketplace
    "site_de_vente":         "marketplace",
    "marktplatz":            "marketplace",
    "sitio_web":             "marketplace",
    "web_de_amazon":         "marketplace",
    "sito_web":              "marketplace",
    "rynek":                 "marketplace",
    "marknadsplats":         "marketplace",
    # product sales
    "ventes_de_produits":    "product_sales",
    "umsätze":               "product_sales",
    "produktumsätze":        "product_sales",
    "ventas_de_productos":   "product_sales",
    "vendite":               "product_sales",
    "verkoop_van_producten": "product_sales",
    "sprzedaż_produktów":    "product_sales",
    "försäljning_av_produkter": "product_sales",
    "product_sales":         "product_sales",
    # promotional rebates
    "total_des_réductions":  "promotional_rebates",
    "sonderangebotsrabatte": "promotional_rebates",
    "descuentos_promocionales": "promotional_rebates",
    "devoluciones_promocionales": "promotional_rebates",
    "sconti_promozionali":   "promotional_rebates",
    "promotiekortingen":     "promotional_rebates",
    "rabaty_promocyjne":     "promotional_rebates",
    "kampanjrabatter":       "promotional_rebates",
    # product_sales_tax (VAT collected) — ⚠️ CRITICAL for DE/FR gross_sales
    "taxe_de_ventes_prélevée":          "product_sales_tax",  # FR 25-col
    "taxes_sur_la_vente_des_produits":  "product_sales_tax",  # FR 29-col ← NEW
    "erhobene_umsatzsteuer":            "product_sales_tax",  # DE 25-col
    "produktumsatzsteuer":              "product_sales_tax",  # DE 29-col ← NEW
    "impuesto_de_ventas_cobrado":       "product_sales_tax",
    "impuesto_de_ventas_de_productos":  "product_sales_tax",  # ES 29-col
    "iva_riscosso":                     "product_sales_tax",
    "imposta_sulle_vendite_dei_prodotti": "product_sales_tax",  # IT 29-col
    "geïnd_btw":                        "product_sales_tax",
    "pobrany_podatek_od_sprzedaży":     "product_sales_tax",
    "insamlad_moms":                    "product_sales_tax",
    "product_sales_tax":                "product_sales_tax",
    # marketplace_withheld_tax
    "taxe_marketplace_facilitator":     "marketplace_withheld_tax",  # FR 25-col
    "taxes_retenues_sur_le_site_de_vente": "marketplace_withheld_tax",  # FR 29-col ← NEW
    "marktplatz-quellensteuer":         "marketplace_withheld_tax",  # DE 25-col
    "einbehaltene_steuer_auf_marketplace": "marketplace_withheld_tax",  # DE 29-col ← NEW
    "impuesto_retenido_en_el_sitio_web":"marketplace_withheld_tax",
    "impuesto_retenido_de_marketplace": "marketplace_withheld_tax",
    "ritenuta_marketplace":             "marketplace_withheld_tax",
    "trattenuta_iva_del_marketplace":   "marketplace_withheld_tax",  # IT 29-col
    "marketplace-bronbelasting":        "marketplace_withheld_tax",
    "podatek_od_transakcji_marketplace_facilitator": "marketplace_withheld_tax",
    "marknadsplatsskatt":               "marketplace_withheld_tax",
    "marketplace_withheld_tax":         "marketplace_withheld_tax",
    # selling fees
    "frais_de_vente":            "selling_fees",
    "verkaufsgebühren":          "selling_fees",
    "comisiones_de_venta":       "selling_fees",
    "tarifas_de_venta":          "selling_fees",
    "commissioni_di_vendita":    "selling_fees",
    "verkoopkosten":             "selling_fees",
    "opłaty_za_sprzedaż":        "selling_fees",
    "försäljningsavgifter":      "selling_fees",
    # fba fees
    "frais_pour_le_service_expédié_par_amazon": "fba_fees",
    "fba-gebühren":              "fba_fees",
    "tarifas_de_fba":            "fba_fees",
    "tarifas_de_logística_de_amazon": "fba_fees",
    "costi_fba":                 "fba_fees",
    "costi_del_servizio_logistica_di_amazon": "fba_fees",
    "fba-kosten":                "fba_fees",
    "opłaty_za_fba":             "fba_fees",
    "fba-avgifter":              "fba_fees",
    # other
    "autres":   "other",  "sonstige": "other",  "otros": "other",
    "otro":     "other",  "altro":    "other",   "overige":"other",
    "inne":     "other",  "övrigt":   "other",
    # total/net
    "total":   "total",  "gesamt": "total",  "suma":   "total",
    "totale":  "total",  "totaal": "total",  "totalt": "total",
    # status
    "statut_de_la_transaction":     "transaction_status",
    "transaktionsstatus":           "transaction_status",
    "estado_de_la_transacción":     "transaction_status",
    "stato_della_transazione":      "transaction_status",
    "stato_transazione":            "transaction_status",
    "transactiestatus":             "transaction_status",
    "status_transakcji":            "transaction_status",
}


# ── Core parser ────────────────────────────────────────────────────────────────

class TransactionsPageExport(ValueError):
    """The file is the Transactions-page export ("Transactions for time period …":
    Date / Transaction type / Total product charges / Total (USD|CAD|…), with
    "Order Payment" and Deferred rows). Its rows don't line up with the Date Range
    Report's, so mixing the two double-counts — only the Date Range Report is accepted."""


class MarketplaceNeeded(ValueError):
    """The file never says which marketplace it belongs to (no row has one) and its
    currency doesn't pin it down (e.g. EUR) — the caller must pass marketplace_hint."""


# A file's single currency → its marketplace, when only one marketplace uses it
_CURRENCY_TO_MP = {"USD": "US", "CAD": "CA", "GBP": "UK", "PLN": "PL", "SEK": "SE",
                   "MXN": "MX", "AUD": "AU", "JPY": "JP", "BRL": "BR", "TRY": "TR",
                   "INR": "IN", "SGD": "SG", "AED": "AE", "SAR": "SA"}


def parse_amazon_transactions(filepath: str, marketplace_hint: str = None) -> list:
    """
    Parse Amazon Transaction View CSV/TSV.
    Handles US (25-col English) and EU (25/29-col multilingual: DE/FR/ES/IT/NL/PL/SE/BE/IE).
    Rows without a marketplace take the file's most common one; if no row has one,
    the file's currency decides (when only one marketplace uses it), else
    marketplace_hint, else MarketplaceNeeded — never a silent US (that filed CA/UK/IE
    rows as US; see remove_us_twin_copies).
    Returns list of dicts ready to INSERT into amazon_transactions table.
    """
    import pandas as pd
    import re as _re

    # Try common Amazon encodings — CA files often arrive as Windows-1252
    for _enc in ("utf-8-sig", "utf-8", "cp1252", "latin-1"):
        try:
            with open(filepath, encoding=_enc) as f:
                lines = f.readlines()
            break
        except UnicodeDecodeError:
            continue
    else:
        return []  # could not decode with any encoding

    # Detect EU locale from preamble
    is_eu_file = False
    eu_currency = "EUR"
    preamble_currency = None   # "All amounts in USD, unless specified" (English files)
    for line in lines[:5]:
        _m = _re.search(r"amounts\s+in\s+([A-Za-z]{3})\b", line)
        if _m and preamble_currency is None:
            preamble_currency = _m.group(1).upper()
    for line in lines[:5]:
        low = line.lower()
        if any(p in low for p in [
            "tous les montants sont en", "alle beträge in", "alle bedragen in",
            "todos los importes", "tutti gli importi", "wszystkie kwoty w",
            "alla belopp i", "všechny částky"
        ]):
            is_eu_file = True
            eu_currency = "PLN" if "pln" in low else "SEK" if "sek" in low else "EUR"
            break

    # Find the real header row
    header_row = None
    for i, line in enumerate(lines):
        low = line.lower()
        tab_fields   = line.split("\t")
        comma_fields = line.split(",")
        n_fields = max(len(tab_fields), len(comma_fields))
        if n_fields < 5:
            continue
        if '"date/time"' in low or low.strip().startswith('"date/time') \
                or low.strip().startswith('date/time'):
            header_row = i
            break
        if is_eu_file and n_fields >= 20:
            header_row = i
            break
    if header_row is None:
        for i, line in enumerate(lines):
            if len(line.split(",")) >= 10 or len(line.split("\t")) >= 10:
                header_row = i
                break
    if header_row is None:
        return []

    header_line = lines[header_row] if lines else ""
    delimiter = "\t" if "\t" in header_line else ","

    tmp_fd, tmp_path = tempfile.mkstemp(suffix=".csv")
    try:
        with os.fdopen(tmp_fd, "w", encoding="utf-8") as tmp:
            tmp.writelines(lines[header_row:])
        del lines
        df = pd.read_csv(tmp_path, delimiter=delimiter, dtype=str, keep_default_na=False)
    finally:
        os.unlink(tmp_path)

    # Normalize column names
    df.columns = [c.strip().lower().replace(" ", "_").replace("(", "").replace(")", "")
                  for c in df.columns]

    # EU: rename local-language columns to English
    if is_eu_file:
        rename_map = {col: EU_COL_NAME_MAP[col] for col in df.columns if col in EU_COL_NAME_MAP}
        if rename_map:
            df = df.rename(columns=rename_map)

    def find_col(df, *candidates):
        for c in candidates:
            if c in df.columns:
                return c
        return None

    col_date     = find_col(df, "date/time", "date")
    col_type     = find_col(df, "type", "transaction_type")
    col_status   = find_col(df, "transaction_status", "status")
    col_order    = find_col(df, "order_id", "order id", "order-id")
    col_product  = find_col(df, "description", "product_details", "product details")
    col_gross    = find_col(df, "product_sales", "total_product_charges")
    col_sales_tax    = find_col(df, "product_sales_tax", "product sales tax")
    col_withheld_tax = find_col(df, "marketplace_withheld_tax", "marketplace withheld tax")
    # The other tax-on-the-sale columns (English files; UK says "postage")
    col_ship_tax     = find_col(df, "shipping_credits_tax", "postage_credits_tax")
    col_wrap_tax     = find_col(df, "giftwrap_credits_tax", "gift_wrap_credits_tax")
    col_promo_tax    = find_col(df, "promotional_rebates_tax")
    col_reg_tax      = find_col(df, "tax_on_regulatory_fee")
    col_promos   = find_col(df, "promotional_rebates", "promotional rebates", "total_promotional_rebates")
    col_selling_fees = find_col(df, "selling_fees", "selling fees")
    col_fba_fees     = find_col(df, "fba_fees", "fba fees")
    col_fees         = find_col(df, "amazon_fees")
    col_other    = find_col(df, "other")
    col_net      = find_col(df, "total", "total_usd")
    col_marketplace = find_col(df, "marketplace")

    # Transactions-page export: no "date/time" column, but "transaction type" /
    # "total product charges" (the Date Range Report has date/time, type, product sales)
    if "date/time" not in df.columns and (
            "transaction_type" in df.columns or "total_product_charges" in df.columns):
        raise TransactionsPageExport("Transactions-page export, not the Date Range Report")

    if not col_date or not col_net:
        return []

    def to_num(series):
        if is_eu_file:
            return pd.to_numeric(
                series.str.replace(".", "", regex=False)
                      .str.replace(",", ".", regex=False).str.strip(),
                errors="coerce"
            ).fillna(0.0)
        return pd.to_numeric(
            series.str.replace(",", "", regex=False)
                  .str.replace("$", "", regex=False).str.strip(),
            errors="coerce"
        ).fillna(0.0)

    # Parse dates
    date_col_raw = df[col_date].str.strip()
    if is_eu_file:
        def _eu_date_normalize(s):
            s = _re.sub(r'\s+(UTC|CET|CEST|GMT)$', '', s.strip())
            parts = s.split()
            if len(parts) >= 3:
                m_raw = parts[1].lower().rstrip('.')
                eng = EU_MONTH_MAP.get(m_raw) or EU_MONTH_MAP.get(parts[1].lower())
                if eng:
                    parts[1] = eng
            return ' '.join(parts)
        date_series = date_col_raw.apply(_eu_date_normalize)
    else:
        date_series = (date_col_raw
                       .str.replace(r'p\.m\.', 'PM', regex=True)
                       .str.replace(r'a\.m\.', 'AM', regex=True)
                       .str.replace(r'\bSept\b', 'Sep', regex=True)
                       .str.replace(r'\s+(PST|PDT|EST|EDT|UTC|BST|GMT|CET|CEST)$', '', regex=True)
                       .str.strip())
    import pandas as pd
    dates = pd.to_datetime(date_series, errors="coerce", dayfirst=True, format="mixed")
    mask  = dates.notna()
    df    = df[mask].copy()
    dates = dates[mask]

    df["_date_str"] = df[col_date].str.strip()
    df["_tx_date"]  = dates.dt.strftime("%Y-%m-%d")
    df["_month"]    = dates.dt.month.apply(lambda m: MONTH_NAMES[m - 1])
    df["_year"]     = dates.dt.year.astype(int)
    df["_net"]      = to_num(df[col_net])
    df["_gross"]    = to_num(df[col_gross])      if col_gross      else 0.0
    df["_sales_tax"]     = to_num(df[col_sales_tax])     if col_sales_tax     else 0.0
    df["_withheld_tax"]  = to_num(df[col_withheld_tax])  if col_withheld_tax  else 0.0
    # Tax the buyer paid on this row (product + shipping + gift wrap + promo +
    # regulatory-fee tax), signed like the report. Stored as sales_tax; the part
    # Amazon didn't withhold (sales_tax + withheld_tax) reached the seller in the
    # row's total — for Canada that is the GST/HST owed to CRA (see TAX_OWED_SQL).
    # None when the file lacks the product-tax or the withheld column: the pair is
    # only meaningful together.
    if col_sales_tax and col_withheld_tax:
        _tax = df["_sales_tax"].copy()
        for _c in (col_ship_tax, col_wrap_tax, col_promo_tax, col_reg_tax):
            if _c:
                _tax = _tax + to_num(df[_c])
        df["_tax_collected"] = _tax.round(2)
    else:
        df["_tax_collected"] = None
    df["_promos"]   = to_num(df[col_promos])     if col_promos     else 0.0
    if col_selling_fees and col_fba_fees:
        df["_fees"] = to_num(df[col_selling_fees]) + to_num(df[col_fba_fees])
    elif col_selling_fees:
        df["_fees"] = to_num(df[col_selling_fees])
    elif col_fba_fees:
        df["_fees"] = to_num(df[col_fba_fees])
    elif col_fees:
        df["_fees"] = to_num(df[col_fees])
    else:
        df["_fees"] = 0.0
    df["_other"]    = to_num(df[col_other])      if col_other      else 0.0

    df["_type"]    = df[col_type].apply(_canon_type) if col_type else ""
    df["_status"]  = df[col_status].str.strip()  if col_status  else ""
    df["_order"]   = df[col_order].str.strip().fillna("---") if col_order else "---"
    df["_product"] = df[col_product].str[:120]   if col_product else ""

    # Marketplace → code + currency
    file_currency = eu_currency if is_eu_file else preamble_currency
    file_mp = _CURRENCY_TO_MP.get(file_currency or "")
    if col_marketplace:
        mp_pairs = df[col_marketplace].apply(_normalize_marketplace)
        df["_marketplace"] = mp_pairs.apply(lambda x: x[0])
        df["_currency"]    = mp_pairs.apply(lambda x: x[1])
        # Rows with empty marketplace (e.g. Service Fee / advertising) inherit the
        # most common marketplace in this file so CA/UK advertising isn't misattributed to US.
        unknown_mask = (df[col_marketplace].str.strip() == "")
        mp_mode = df.loc[~unknown_mask, "_marketplace"].mode()
        if unknown_mask.any():
            fill = mp_mode[0] if len(mp_mode) else (file_mp or marketplace_hint)
            if not fill:
                raise MarketplaceNeeded(
                    "no row in this file names its marketplace and its currency "
                    f"({file_currency or 'unknown'}) doesn't pin one down")
            df.loc[unknown_mask, "_marketplace"] = fill
            # Re-derive currency from the filled marketplace
            df.loc[unknown_mask, "_currency"] = _normalize_marketplace(fill)[1]
        if is_eu_file:
            df.loc[df["_currency"] == "USD", "_currency"] = eu_currency
    else:
        # No marketplace column at all: currency / hint first, US only as the legacy default
        fill = file_mp or marketplace_hint or "US"
        df["_marketplace"] = fill
        df["_currency"]    = _normalize_marketplace(fill)[1]
        if is_eu_file:
            df.loc[df["_currency"] == "USD", "_currency"] = eu_currency

    # ⚠️ EU VAT: add product_sales_tax to gross_sales (EU prices are net-of-VAT in CSV)
    EU_VAT_MARKETPLACES = {"UK","DE","FR","ES","IT","NL","BE","PL","SE","IE"}
    vat_mask = df["_marketplace"].isin(EU_VAT_MARKETPLACES)
    df.loc[vat_mask, "_gross"] = df.loc[vat_mask, "_gross"] + df.loc[vat_mask, "_sales_tax"]

    # Dedup hash. Identical rows can be genuine: an order's 4 qty-1 rows at the same
    # second and price, or two SKUs of one order with the same total (Amazon prints
    # one row per shipped unit/item). Until 2026-12 they shared a hash and all but
    # the first were dropped (every US month 2025-01..2026-11 lost some). Now the k-th
    # identical row in the file (k ≥ 2, in file order) hashes with "|#k" appended;
    # the first keeps the original hash, so the 165k rows stored before the fix still
    # match and re-uploading an old report adds only the rows it dropped. Don't
    # change any other input of the hash (date string, type, order, net,
    # marketplace): every stored row would stop matching and a re-upload would
    # double-count.
    _base = (df["_date_str"] + "|" + df["_type"] + "|" + df["_order"]
             + "|" + df["_net"].astype(str) + "|" + df["_marketplace"])
    df["_dup_k"] = _base.groupby(_base).cumcount() + 1
    df["_hash_str"] = _base.where(df["_dup_k"] == 1, _base + "|#" + df["_dup_k"].astype(str))
    df["_hash"] = df["_hash_str"].apply(lambda s: hashlib.md5(s.encode()).hexdigest())
    # the group's first-occurrence hash — tells a k ≥ 2 row the old importer dropped
    # (its k = 1 sibling is stored) from one in a period never uploaded
    df["_base_hash"] = _base.apply(lambda s: hashlib.md5(s.encode()).hexdigest())

    return df[[
        "_hash","_tx_date","_status","_type","_order","_product",
        "_gross","_promos","_fees","_other","_withheld_tax","_net","_month","_year",
        "_marketplace","_currency","_tax_collected","_dup_k","_base_hash"
    ]].rename(columns={
        "_hash":         "tx_hash",     "_tx_date":     "tx_date",
        "_status":       "tx_status",   "_type":        "tx_type",
        "_order":        "order_id",    "_product":     "product_details",
        "_gross":        "gross_sales", "_promos":      "promo_rebates",
        "_fees":         "amazon_fees", "_other":       "other",
        "_withheld_tax": "withheld_tax","_net":         "net_total",
        "_month":        "month",       "_year":        "year",
        "_marketplace":  "marketplace", "_currency":    "currency",
        "_tax_collected": "sales_tax",  "_dup_k":       "dup_k",
        "_base_hash":    "base_hash",
    }).to_dict("records")


# ── Sales tax that isn't income (Canada) ──────────────────────────────────────
# Amazon.ca collects GST/HST + PST/QST/RST from the buyer, withholds the provincial
# part (marketplace_withheld_tax) and pays the GST/HST out to a GST/HST-registered
# seller inside the row's total — so a CA order's net_total includes money owed to
# CRA (roughly 9% of CA gross; SellerBoard leaves it out of its payout).
# Amazon Ads bills Canadian spend with 13% HST, stored in `other` on CA "Cost of
# Advertising" rows (13.0% of the pre-tax amount on every row): a registered seller
# claims it back as an input tax credit, so it isn't an ad cost either.
#   TAX_OWED_SQL   per row: GST/HST that belongs to CRA (+, collected from buyers)
#                  or comes back from it (−, paid on ads).
#   NET_EX_TAX_SQL income = net_total − TAX_OWED_SQL. P&L screens use it; cash
#                  screens keep net_total (the tax IS deposited) and show the owed
#                  part beside it.
# US / UK: Amazon withholds the whole tax (sales_tax + withheld_tax ≈ 0) — left out.
# Single-table queries only (columns are unqualified).
TAX_PASSTHROUGH_MPS = ("CA",)
_AD_ROW_SQL = ("tx_type = 'Service Fee' "
               "AND LOWER(COALESCE(product_details, '')) LIKE '%advertis%'")
TAX_COLLECTED_SQL = ("(CASE WHEN marketplace = 'CA' AND sales_tax IS NOT NULL "
                     f"AND NOT ({_AD_ROW_SQL}) "
                     "THEN sales_tax + COALESCE(withheld_tax, 0) ELSE 0 END)")
TAX_AD_ITC_SQL = (f"(CASE WHEN marketplace = 'CA' AND {_AD_ROW_SQL} "
                  "THEN COALESCE(other, 0) ELSE 0 END)")
TAX_OWED_SQL = f"({TAX_COLLECTED_SQL} + {TAX_AD_ITC_SQL})"
NET_EX_TAX_SQL = f"(net_total - {TAX_OWED_SQL})"


# ── DB init ────────────────────────────────────────────────────────────────────

# Columns added after the table was first created (prod's table predates `id`)
_TX_ADDED_COLUMNS = (("sales_tax", "REAL"),        # tax the buyer paid on the row; NULL = unknown
                     ("sales_tax_src", "TEXT"))    # 'report' (from the file) | 'estimate'


def ensure_tx_columns(conn, table: str = "amazon_transactions") -> None:
    """Add the post-launch columns to `table` if it lacks them (cheap; idempotent)."""
    have = {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}
    if not have:
        return
    for col, typ in _TX_ADDED_COLUMNS:
        if col not in have:
            try:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} {typ}")
            except Exception as e:      # a concurrent session added it first
                if "duplicate column" not in str(e).lower():
                    raise
    conn.commit()


def init_amazon_tables(conn):
    """Create amazon_transactions, monthly_fx_rates, and sellerboard_cogs tables if needed.
    Note: fx_rates is managed by pounce's database.py (schema: marketplace/rate/note)
    so we do NOT create or seed it here.
    """
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS amazon_transactions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            tx_hash TEXT NOT NULL UNIQUE,
            tx_date TEXT NOT NULL,
            tx_status TEXT,
            tx_type TEXT,
            order_id TEXT,
            product_details TEXT,
            gross_sales REAL DEFAULT 0,
            promo_rebates REAL DEFAULT 0,
            amazon_fees REAL DEFAULT 0,
            other REAL DEFAULT 0,
            withheld_tax REAL DEFAULT 0,
            net_total REAL DEFAULT 0,
            month TEXT,
            year INTEGER,
            marketplace TEXT DEFAULT 'US',
            currency TEXT DEFAULT 'USD',
            sales_tax REAL,
            sales_tax_src TEXT
        );
        CREATE TABLE IF NOT EXISTS monthly_fx_rates (
            currency TEXT NOT NULL,
            year INTEGER NOT NULL,
            month TEXT NOT NULL,
            rate REAL NOT NULL,
            updated_at TEXT DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY (currency, year, month)
        );
        CREATE TABLE IF NOT EXISTS sellerboard_cogs (
            asin        TEXT PRIMARY KEY,
            cost_usd    REAL NOT NULL,
            updated_at  TEXT DEFAULT CURRENT_TIMESTAMP
        );
    """)
    conn.commit()
    ensure_tx_columns(conn)
    _seed_sellerboard_cogs(conn)


# ── SellerBoard COGS per ASIN (imported 2026-06-15) ───────────────────────────
# Source: SellerBoard Products export. cost_usd = full landed COGS per unit
# (manufacturer + inbound shipping + FBA fees as tracked by SellerBoard).
# When an ASIN had multiple SKU rows we take the maximum (most conservative COGS).
_SELLERBOARD_COGS_DATA: dict[str, float] = {
    "B0CS7VGBT3": 9.10,   # Crepe Delicious gift basket
    "B082921XST": 4.92,   # GIFFTED_075 triple gift set
    "B07DFGY39W": 4.51,   # GIFFTED_22 Mr&Mrs mugs w/ lids
    "B07BDQSG42": 4.38,   # GIFFTED_16 travel mug Not A Day Over
    "B07FQN3G8L": 4.38,   # GIFFTED_038 travel mug Not A Day Over (alt SKU)
    "B09P8TK727": 6.00,   # WPLAY_001 ABC preschool kit (FBM cost)
    "B07BDQSB96": 3.71,   # GIFFTED_04 Mr&Mrs coffee mugs 380ml
    "B0DP5G2XS4": 2.64,   # GIFFTED_2504 I Love You Berry Much mug set
    "B01JZFUD5C": 2.20,   # 8H-HQY1-D65N silicone car coasters
    "B0CSJT5N42": 1.89,   # GIFFTED_064 Let's Have Coffee mug set
    "B0DP5GHTZ3": 1.89,   # GIFFTED_2505 Promoted to Grandparents 13oz
    "B0DP5GFK31": 1.89,   # GIFFTED_2506 Let's Have Coffee 13oz
    "B0DP5G5YPD": 1.89,   # GIFFTED_2507 Mr&Mrs 13oz
    "B0GF3868KN": 1.89,   # GIFFTED_2607 Promoted to Grandparents 13oz v2
    "B0GDWZ3W37": 1.89,   # GIFFTED_2601 Housewarming mug set
    "B0GF3FPWLD": 1.89,   # GIFFTED_2602 Hubby&Wifey mug set
    "B0GF3GWDJW": 1.89,   # GIFFTED_2604 Grandparents Spanish 13oz
    "B0GF39XJ8J": 1.89,   # GIFFTED_2603 Padrino&Madrina mug set
    "B07BDQSB99": 1.89,   # GIFFTED_11 funny couples mugs 380ml
    "B0GF3BVRNV": 1.89,   # GIFFTED_2608 Promoted to Mommy&Daddy 13oz
    "B0CXPXQ8YP": 1.89,   # GIFFTED_068 funny mugs + coupons
    "B0DP5GD1ZY": 1.89,   # GIFFTED_2508 Good Morning mug set 13oz
    "B0GF3BX3WT": 1.68,   # GIFFTED_2609 Let's Have Coffee 13oz v2
    "B0CSJQJDMX": 1.68,   # GIFFTED_063 Mr Right Mrs Always Right
    "B07FQJV9RS": 1.65,   # GIFFTED_030 I'm a Grandma Superpower mug
    "B07BDQD5HR": 1.64,   # GIFFTED_15 Boss Lady mug
    "B07WRDV3QL": 1.63,   # GIFFTED_051 Worlds Best Husband mug v4
    "B07WQYMHY7": 1.62,   # GIFFTED_052 Bonus Sister mug
    "B07BDNQ8QQ": 1.45,   # GIFFTED_17 Mr&Mrs 380ml
    "B0CQYY64QV": 1.45,   # GIFFTED_060 Spanish grandparents mugs
    "B07FQR7TF5": 1.45,   # GIFFTED_032 Mr Right Mrs Always Right 380ml
    "B073VN9ZZ7": 1.45,   # JZ-EOS2-0003 Worlds Best Grandparents 380ml
    "B07FQQ3NPQ": 1.45,   # GIFFTED_031 Worlds Best Grandparents 380ml
    "B078R7FNFT": 1.45,   # JZ-EOS2-0017 Mr Right Mrs Always Right 380ml
    "B07FQQT4ZJ": 1.45,   # GIFFTED_043 Best Cat Mom mug
    "B0CXPYFSGQ": 1.45,   # GIFFTED_069 Pop Art Fart gag mugs
    "B073VNXW3B": 1.44,   # JZ-EOS1-0009 Best Big Sister mug
    "B07Q4R6NK4": 1.44,   # GIFFTED_047 You're Going to Be Babysitter
    "B07BDNYJPX": 1.35,   # GIFFTED_09 Worlds Best Husband 13oz
    "B07BDPZW1W": 1.34,   # GIFFTED_13 Best Sister mug + socks
    "B0CSJRPSZM": 1.34,   # GIFFTED_062/065 Worlds Best Wife mug + socks
    "B073VM86Z9": 1.34,   # JZ-EOS1-0001 Best Grandma mug + socks
    "B07FQH7YW9": 1.34,   # GIFFTED_039 Best Sister Pink mug + socks
    "B07FQPH913": 1.31,   # GIFFTED_040 Best Uncle mug + socks
    "B07BDPLVKF": 1.18,   # GIFFTED_10 Worlds Best Wife 13oz
    "B073VNSQRT": 1.18,   # JZ-EOS1-0013 Worlds Best Mom mug + socks
    "B0DP5HWDGM": 1.10,   # GIFFTED_2502 Abuelito Spanish mug 13oz
    "B0DP5LF3B9": 1.10,   # GIFFTED_2501 Abuelita Spanish mug 13oz
    "B0DP5HQLS4": 0.98,   # GIFFTED_2503 La Mejor Abuela 13oz
    "B07BDPTBJW": 0.98,   # GIFFTED_12 Worlds Best Boss mug
    "B073VMV7ZQ": 0.95,   # JZ-EOS1-0015 Simply The Best Wife mug
    "B0GDJLVTHZ": 0.94,   # GIFFTED_2606 Promoted to Grandpa mug
    "B0GDKB651N": 0.94,   # GIFFTED_2605 Promoted to Grandma mug
    "B073VNC7BQ": 0.94,   # JZ-EOS1-0008 Best Crazy Sister mug
    "B089GQ41QZ": 0.78,   # GIFFTED_054 El Mejor Abuelo Spanish mug
    "B089GQ4MXZ": 0.78,   # GIFFTED_053 La Mejor Abuela Spanish mug
    "B073VMY39W": 0.76,   # JZ-EOS1-0002 Worlds Best Grandpa mug
}


def _seed_sellerboard_cogs(conn) -> None:
    """Insert SellerBoard COGS rows — skips ASINs already present."""
    existing = {r[0] for r in conn.execute("SELECT asin FROM sellerboard_cogs").fetchall()}
    rows = [(asin, cost) for asin, cost in _SELLERBOARD_COGS_DATA.items()
            if asin not in existing]
    if rows:
        conn.executemany(
            "INSERT OR IGNORE INTO sellerboard_cogs (asin, cost_usd) VALUES (?, ?)",
            rows,
        )
        conn.commit()


def get_sellerboard_cost_map(conn) -> dict[str, float]:
    """Return {ASIN_UPPER: cost_usd} from sellerboard_cogs table."""
    return {r[0].upper(): r[1]
            for r in conn.execute("SELECT asin, cost_usd FROM sellerboard_cogs").fetchall()}


# ── US copies of other marketplaces' rows ─────────────────────────────────────
# Amazon prints some rows without a marketplace (transfers, ad fees, some
# reimbursements); they take the file's marketplace. Before 2026-06-16 the importer
# filed them under US — and a file with no marketplace rows at all still fell back
# to US until 2026-11-02 — so a CA/UK/IE row could be stored twice: once as US (its
# CAD/GBP/EUR amount filed as USD) and once under its own marketplace. The dedupe
# hash includes the marketplace, so it never caught that. A twin = same day, type,
# description, order and non-zero amount, filed under US and under another
# marketplace; the US copy is the wrong one. Audited 2026-11-02 row by row: 506 US
# copies of CA/UK/IE rows (order ids 70x-/20x-, CA/UK wording "To account ending
# with" vs US "To your account ending in"); the one $0.00 match was a genuine US row,
# hence the non-zero rule. The parser no longer falls back to US (see
# parse_amazon_transactions), so this is a one-time cleanup (_migrate_tx_us_twins).
_TWIN_COLS = ("tx_date, tx_type, COALESCE(product_details, ''), COALESCE(order_id, ''), "
              "ROUND(net_total, 2)")


def _archive_rows(conn, rowids: list) -> None:
    """Copy rows (by rowid) to amazon_tx_removed so they can be restored. Named
    columns, and the archive gains any column the live table has — a SELECT * copy
    broke as soon as amazon_transactions got a column the archive lacked. Runs inside
    the caller's transaction."""
    conn.execute("CREATE TABLE IF NOT EXISTS amazon_tx_removed AS "
                 "SELECT * FROM amazon_transactions WHERE 0")
    live = [r[1] for r in conn.execute("PRAGMA table_info(amazon_transactions)")]
    have = {r[1] for r in conn.execute("PRAGMA table_info(amazon_tx_removed)")}
    for col in live:
        if col not in have:
            conn.execute(f"ALTER TABLE amazon_tx_removed ADD COLUMN {col}")
    cols = ", ".join(live)
    conn.executemany(f"INSERT INTO amazon_tx_removed ({cols}) SELECT {cols} "
                     "FROM amazon_transactions WHERE rowid = ?", [(r,) for r in rowids])


def remove_us_twin_copies(conn) -> dict:
    """Delete US-filed copies of rows that also exist under another marketplace
    (every non-zero US row of a twin group; stable — a second run finds nothing).
    Each deleted row is first copied to amazon_tx_removed, in the same transaction,
    so it can be restored. Returns {"deleted": n, "by_type": {tx_type: n},
    "net_as_usd": sum of net_total removed}."""
    # rowid, not id: the production table predates the id column
    doomed = conn.execute(f"""
        SELECT rowid, tx_type, net_total
        FROM amazon_transactions
        WHERE marketplace = 'US' AND ROUND(net_total, 2) <> 0 AND ({_TWIN_COLS}) IN (
            SELECT {_TWIN_COLS} FROM amazon_transactions
            GROUP BY {_TWIN_COLS}
            HAVING SUM(marketplace = 'US') > 0 AND SUM(marketplace <> 'US') > 0)
        ORDER BY rowid""").fetchall()
    by_type: dict[str, int] = {}
    for _, tx_type, _ in doomed:
        by_type[tx_type] = by_type.get(tx_type, 0) + 1
    if doomed:
        ids = [rid for rid, _, _ in doomed]
        with conn:   # archive + delete commit together, or not at all
            _archive_rows(conn, ids)
            conn.executemany("DELETE FROM amazon_transactions WHERE rowid = ?",
                             [(i,) for i in ids])
    return {"deleted": len(doomed), "by_type": by_type,
            "net_as_usd": round(sum(float(net or 0) for _, _, net in doomed), 2)}


# Rows dated before this can be US-filed copies of a CA/UK/IE row: the importer filed
# blank-marketplace rows as US until 2026-06-16, and whole marketplace-less files
# until 2026-11-02. Anything dated later was imported by the fixed parser.
_US_COPY_BEFORE = "2026-11-02"


def _us_copies_of(conn, rows: list) -> list:
    """rowids of stored US rows that are copies of the given non-US rows (same day,
    type, description, order and non-zero amount — remove_us_twin_copies' rule),
    limited to dates the old importer could have misfiled. Re-uploading an old
    CA/UK/IE report brings back the right row; this finds the wrong one it replaces."""
    keys = {(tx["tx_date"], tx["tx_type"] or "", tx["product_details"] or "",
             tx["order_id"] or "", round(float(tx["net_total"] or 0), 2))
            for tx in rows
            if tx["marketplace"] != "US" and round(float(tx["net_total"] or 0), 2) != 0
            and tx["tx_date"] < _US_COPY_BEFORE}
    if not keys:
        return []
    days = sorted({k[0] for k in keys})
    found = []
    for i in range(0, len(days), 500):
        chunk = days[i:i + 500]
        for rid, d, t, pdt, o, n in conn.execute(
                "SELECT rowid, tx_date, COALESCE(tx_type, ''), COALESCE(product_details, ''), "
                "COALESCE(order_id, ''), ROUND(net_total, 2) FROM amazon_transactions "
                f"WHERE marketplace = 'US' AND tx_date IN ({','.join('?' * len(chunk))})", chunk):
            if (d, t, pdt, o, round(float(n or 0), 2)) in keys:
                found.append(rid)
    return found


def _stored_state(conn) -> dict:
    """{tx_hash: sales_tax_src} for every stored row ('' when the column is NULL)."""
    return {h: (src or "") for h, src in conn.execute(
        "SELECT tx_hash, CASE WHEN sales_tax IS NULL THEN '' "
        "ELSE COALESCE(sales_tax_src, 'report') END FROM amazon_transactions")}


def _is_restored(tx: dict, state: dict) -> bool:
    """A k ≥ 2 identical row whose first occurrence is already stored: the row the
    pre-2026-12 importer dropped. (k ≥ 2 rows of a period never uploaded are just new.)"""
    return int(tx.get("dup_k") or 1) > 1 and tx.get("base_hash") in state


def plan_import(conn, transactions: list) -> dict:
    """What insert_transactions would do with these parsed rows — no writes.
      new            rows not stored yet
      restored       of those, identical rows the pre-2026-12 importer dropped (k ≥ 2)
      existing       rows already stored (skipped)
      tax_fill       stored rows whose sales tax the file supplies (was missing or estimated)
      in_period_new  new first-occurrence rows dated inside a period already imported
                     for their marketplace — expected 0 when re-uploading a report;
                     many would mean the hash no longer matches (double count)
      in_period_net  {currency: net} of those
      us_copies      stored US rows this file shows to be copies of its CA/UK/IE rows
      date_from/to, marketplaces"""
    state = _stored_state(conn)
    new = [tx for tx in transactions if tx["tx_hash"] not in state]
    restored = sum(1 for tx in new if _is_restored(tx, state))
    tax_fill = sum(1 for tx in transactions
                   if tx["tx_hash"] in state and tx.get("sales_tax") is not None
                   and state[tx["tx_hash"]] in ("", "estimate"))
    last = {mp: d for mp, d in conn.execute(
        "SELECT marketplace, MAX(tx_date) FROM amazon_transactions GROUP BY marketplace")}
    in_period = [tx for tx in new if int(tx.get("dup_k") or 1) == 1
                 and last.get(tx["marketplace"]) and tx["tx_date"] <= last[tx["marketplace"]]]
    in_period_net: dict = {}
    for tx in in_period:
        in_period_net[tx["currency"]] = in_period_net.get(tx["currency"], 0.0) + float(tx["net_total"] or 0)
    dates = [tx["tx_date"] for tx in transactions]
    return {
        "total": len(transactions), "new": len(new), "restored": restored,
        "existing": len(transactions) - len(new), "tax_fill": tax_fill,
        "in_period_new": len(in_period),
        "in_period_net": {c: round(v, 2) for c, v in in_period_net.items()},
        "us_copies": len(_us_copies_of(conn, new)),
        "date_from": min(dates) if dates else None, "date_to": max(dates) if dates else None,
        "marketplaces": sorted({tx["marketplace"] for tx in transactions}),
    }


def estimate_ca_sales_tax(conn) -> dict:
    """Fill sales_tax (sales_tax_src='estimate') on stored CA Order/Refund rows that
    have none — rows imported before the column existed. The stored columns leave
        residual = net_total − (gross + promos + fees + other + withheld)
    = tax the buyer paid + shipping credits (+ small items). Shipping credits come
    from the orders table (All Orders shipping_price per order, spread over the
    order's Order rows by gross); a refund takes its order's tax share of the
    residual; an order missing from the orders table takes its month's share.
    Checked on Sep–Nov 2026 against orders.item_tax: +0.4% / +1.1% / +1.6% per month,
    80–83% of orders within C$0.10. Re-uploading the report replaces the estimate
    with the report's own tax columns. Idempotent (only rows with sales_tax NULL).
    Returns {"rows", "by_year": {year: CAD estimated}, "matched_share"}."""
    import pandas as pd
    tx = pd.read_sql_query(
        "SELECT rowid AS rid, tx_type, order_id, substr(tx_date, 1, 7) AS ym, year, "
        "gross_sales, promo_rebates, amazon_fees, other, withheld_tax, net_total, sales_tax "
        "FROM amazon_transactions WHERE marketplace = 'CA' AND tx_type IN ('Order', 'Refund')",
        conn)
    if tx.empty:
        return {"rows": 0, "by_year": {}, "matched_share": None}
    num = ["gross_sales", "promo_rebates", "amazon_fees", "other", "withheld_tax", "net_total"]
    tx[num] = tx[num].fillna(0.0)
    tx["resid"] = tx["net_total"] - (tx["gross_sales"] + tx["promo_rebates"] + tx["amazon_fees"]
                                     + tx["other"] + tx["withheld_tax"])
    ship = pd.read_sql_query(
        "SELECT order_id, SUM(COALESCE(shipping_price, 0)) AS ship FROM orders "
        "WHERE marketplace = 'amazon.ca' AND COALESCE(order_status, '') <> 'Cancelled' "
        "GROUP BY order_id", conn)
    ship_by = dict(zip(ship["order_id"], ship["ship"].astype(float)))

    od = tx[tx["tx_type"] == "Order"].copy()
    od["matched"] = od["order_id"].isin(ship_by)
    g_tot = od.groupby("order_id")["gross_sales"].transform("sum")
    n_rows = od.groupby("order_id")["gross_sales"].transform("size")
    o_ship = od["order_id"].map(ship_by).fillna(0.0)
    alloc = (o_ship * od["gross_sales"] / g_tot).where(g_tot > 0, o_ship / n_rows)
    od["est"] = (od["resid"] - alloc).clip(lower=0.0)
    od["est"] = od["est"].where(od["est"] <= od["resid"].clip(lower=0.0), od["resid"].clip(lower=0.0))

    def _share(frame):
        r = frame["resid"].sum()
        return float(frame["est"].sum() / r) if r > 0 else None
    m = od[od["matched"]]
    glob = _share(m) or 0.0
    by_ym = {ym: _share(g) for ym, g in m.groupby("ym")}
    by_order = {o: _share(g) for o, g in m.groupby("order_id")}
    month_share = lambda ym: by_ym.get(ym) if by_ym.get(ym) is not None else glob
    um = ~od["matched"]
    od.loc[um, "est"] = od.loc[um, "resid"].clip(lower=0.0) * od.loc[um, "ym"].map(month_share)

    rf = tx[tx["tx_type"] == "Refund"].copy()
    rf_share = [by_order.get(o) if by_order.get(o) is not None else month_share(ym)
                for o, ym in zip(rf["order_id"], rf["ym"])]
    rf["est"] = rf["resid"].clip(upper=0.0) * pd.Series(rf_share, index=rf.index).clip(0.0, 1.0)

    out = pd.concat([od[["rid", "year", "est", "sales_tax"]], rf[["rid", "year", "est", "sales_tax"]]])
    out = out[out["sales_tax"].isna()]
    out["est"] = out["est"].round(2)
    with conn:
        conn.executemany(
            "UPDATE amazon_transactions SET sales_tax = ?, sales_tax_src = 'estimate' "
            "WHERE rowid = ? AND sales_tax IS NULL",
            [(float(e), int(r)) for e, r in zip(out["est"], out["rid"])])
    return {"rows": int(len(out)),
            "by_year": {int(y): round(float(v), 2) for y, v in out.groupby("year")["est"].sum().items()},
            "matched_share": round(float(od["matched"].mean()), 4) if len(od) else None}


_INSERT_COLS = ("tx_hash", "tx_date", "tx_status", "tx_type", "order_id", "product_details",
                "gross_sales", "promo_rebates", "amazon_fees", "other", "withheld_tax",
                "net_total", "month", "year", "marketplace", "currency",
                "sales_tax", "sales_tax_src")


def insert_transactions(conn, transactions: list) -> dict:
    """Store parsed rows, in one transaction:
      • new rows are inserted (identical rows included — see the hash note in
        parse_amazon_transactions);
      • stored rows get the file's sales tax + withheld tax when theirs is missing or
        was estimated (the hash leaves both columns out, so a re-upload can fill them);
      • stored US rows that this file shows to be copies of its CA/UK/IE rows are
        archived to amazon_tx_removed and deleted.
    Returns {"inserted", "restored", "skipped", "tax_filled", "us_copies_removed",
    "total"} — actual row counts."""
    ensure_tx_columns(conn)
    state = _stored_state(conn)
    new_rows = []
    for tx in transactions:
        if tx["tx_hash"] in state:
            continue
        row = {c: tx.get(c) for c in _INSERT_COLS}
        row["sales_tax_src"] = "report" if tx.get("sales_tax") is not None else None
        new_rows.append(row)
    fills = [(tx["sales_tax"], float(tx.get("withheld_tax") or 0), tx["tx_hash"])
             for tx in transactions
             if tx["tx_hash"] in state and tx.get("sales_tax") is not None
             and state[tx["tx_hash"]] in ("", "estimate")]
    restored = sum(1 for tx in transactions
                   if tx["tx_hash"] not in state and _is_restored(tx, state))
    copies = _us_copies_of(conn, new_rows)
    with conn:
        before = conn.total_changes
        if new_rows:
            conn.executemany(
                f"INSERT OR IGNORE INTO amazon_transactions ({', '.join(_INSERT_COLS)}) "
                f"VALUES ({', '.join(':' + c for c in _INSERT_COLS)})", new_rows)
        inserted = conn.total_changes - before
        before = conn.total_changes
        if fills:
            conn.executemany(
                "UPDATE amazon_transactions SET sales_tax = ?, withheld_tax = ?, "
                "sales_tax_src = 'report' WHERE tx_hash = ? "
                "AND (sales_tax IS NULL OR sales_tax_src = 'estimate')", fills)
        tax_filled = conn.total_changes - before
        if copies:
            _archive_rows(conn, copies)
            conn.executemany("DELETE FROM amazon_transactions WHERE rowid = ?",
                             [(r,) for r in copies])
    return {"inserted": inserted, "restored": restored,
            "skipped": len(transactions) - len(new_rows), "tax_filled": tax_filled,
            "us_copies_removed": len(copies), "total": len(transactions)}


# ── Streamlit UI helpers ───────────────────────────────────────────────────────

def render_amazon_upload_ui(conn):
    """
    Streamlit UI for uploading Amazon Transaction View files.
    Call this inside a Streamlit tab or page.
    """
    try:
        import streamlit as st
    except ImportError:
        raise ImportError("streamlit is required for render_amazon_upload_ui()")

    st.subheader("📤 העלאת דוח עסקאות")
    st.caption(
        "Seller Central → Payments → Reports Repository → Transaction (Date Range Report) → CSV. "
        "תומך: US, CA, UK, DE, FR, ES, IT, NL, PL, SE, BE, IE"
    )

    uploaded = st.file_uploader(
        "בחר קובץ CSV/TSV",
        key="amazon_tx_uploader"
    )
    _iso = lambda t: chr(0x2067) + t + chr(0x2069)   # RTL isolate for Hebrew+Latin text
    _AUTO = "אוטומטי"
    mp_pick = st.selectbox(
        "שוק הקובץ", [_AUTO, "US", "CA", "UK", "DE", "FR", "ES", "IT", "NL", "PL", "SE", "BE", "IE"],
        key="amazon_tx_marketplace",
        help=_iso("נחוץ רק לקובץ שאף שורה בו לא מציינת שוק ושהמטבע שלו לא מכריע "
                  "(למשל קובץ EUR עם העברות ופרסום בלבד)."))

    def _rtl(html):
        st.markdown(f"<div dir='rtl' style='font-size:0.9rem;margin:0.2rem 0 0.5rem'>{html}</div>",
                    unsafe_allow_html=True)

    # Two steps: analyze (parse + plan, no writes) → confirm. The plan shows what the
    # import will change, so a file that no longer matches the stored rows (which
    # would double-count) is caught before anything is written.
    if uploaded:
        _sig = (uploaded.name, uploaded.size, mp_pick)
        if st.button("🔍 נתח קובץ", key="btn_amazon_analyze"):
            st.session_state.pop("_amz_pending", None)
            suffix = ".tsv" if uploaded.name.endswith(".tsv") else ".csv"
            with tempfile.NamedTemporaryFile(delete=False, suffix=suffix) as tmp:
                tmp.write(uploaded.getvalue())
                tmp_path = tmp.name
            try:
                with st.spinner("מנתח קובץ..."):
                    try:
                        transactions = parse_amazon_transactions(
                            tmp_path, None if mp_pick == _AUTO else mp_pick)
                    except TransactionsPageExport:
                        st.error(_iso("❌ זה הקובץ מדף Transactions, לא דוח העסקאות שהמערכת עובדת איתו. "
                                      "הורידו את הדוח מ-Payments → Reports Repository → Transaction "
                                      "(Date Range Report) לאותה תקופה, והעלו אותו במקום."))
                        return
                    except MarketplaceNeeded:
                        st.error(_iso("❌ הקובץ לא מציין לאיזה שוק הוא שייך, והמטבע שלו לא מכריע. "
                                      "בחרו את השוק ב„שוק הקובץ” ונתחו שוב."))
                        return
                    except Exception as _parse_err:
                        st.error(f"❌ שגיאה בניתוח הקובץ: {_parse_err}")
                        return
            finally:
                os.unlink(tmp_path)

            if not transactions:
                st.error(_iso("❌ לא נמצאו עסקאות — בדקו שזה דוח העסקאות מ-Reports Repository "
                              "(Date Range Report, CSV)."))
                return
            st.session_state["_amz_pending"] = {
                "sig": _sig, "tx": transactions, "plan": plan_import(conn, transactions)}

        pend = st.session_state.get("_amz_pending")
        if pend and pend["sig"] == _sig:
            pl = pend["plan"]
            _d = lambda d: f"{d[8:10]}.{d[5:7]}.{d[:4]}" if d else "—"
            lines = [
                f"בקובץ <b>{pl['total']:,}</b> שורות "
                f"(<bdi>{', '.join(pl['marketplaces'])}</bdi>, {_d(pl['date_from'])}–{_d(pl['date_to'])}).",
                f"כבר במערכת: {pl['existing']:,}. חדשות: <b>{pl['new']:,}</b>"
                + (f", מתוכן {pl['restored']:,} שורות זהות שהמערכת השמיטה בייבוא קודם "
                   f"(למשל כמה יחידות של אותה הזמנה באותה שנייה ובאותו סכום)." if pl["restored"] else "."),
            ]
            if pl["tax_fill"]:
                lines.append(f"מס המכירות יתעדכן מהקובץ ב-{pl['tax_fill']:,} שורות קיימות.")
            if pl["us_copies"]:
                lines.append(f"יימחקו {pl['us_copies']:,} עותקים שנרשמו בעבר בטעות כ-<bdi>US</bdi> "
                             "(השורות הנכונות בקובץ הזה; העותקים נשמרים בארכיון).")
            _rtl("<br>".join(lines))
            if pl["in_period_new"]:
                _net = ", ".join(f"{v:,.2f} {c}" for c, v in pl["in_period_net"].items())
                st.warning(_iso(
                    f"⚠️ {pl['in_period_new']:,} שורות חדשות בתאריכים שכבר יובאו (נטו {_net}). "
                    "זה תקין אם הדוח הקודם לא כלל אותן. אם זה בדיוק אותו דוח שכבר הועלה, "
                    "אל תאשרו: זה אומר שהשורות לא מזוהות כקיימות, והן ייספרו פעמיים."))
            if pl["new"] or pl["tax_fill"] or pl["us_copies"]:
                if st.button("📥 אשר ייבוא", key="btn_amazon_import", type="primary"):
                    result = insert_transactions(conn, pend["tx"])
                    st.session_state.pop("_amz_pending", None)
                    msg = (f"✅ נוספו **{result['inserted']:,}** שורות"
                           + (f" (מתוכן {result['restored']:,} שהושמטו בעבר)" if result["restored"] else "")
                           + f"; דולגו {result['skipped']:,} שכבר היו במערכת.")
                    if result["tax_filled"]:
                        msg += f" מס המכירות עודכן ב-{result['tax_filled']:,} שורות."
                    if result["us_copies_removed"]:
                        msg += f" נמחקו {result['us_copies_removed']:,} עותקי US שגויים."
                    st.success(_iso(msg))
                    # Expose affected years so the caller can run their own sync logic
                    st.session_state["amazon_uploaded_years"] = {tx["year"] for tx in pend["tx"]}
            else:
                st.info(_iso("אין מה לייבא: כל השורות בקובץ כבר במערכת."))
