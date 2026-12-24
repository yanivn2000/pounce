"""
app.py — Amazon Ads Placement Analyzer
Streamlit web app for triple gifted advertising team.
"""

import streamlit as st
import streamlit_authenticator as stauth
import ui_money
import tempfile
import os
import uuid
import json
import pandas as pd
import io
from datetime import date, timedelta
from analyzer import analyze_with_products, detect_marketplace_from_xlsx, TARGET_ROAS, LOW_IMPR_THRESHOLD
from claude_client import generate_comments
from excel_builder import build_excel
from products import (
    load_products, save_products, calc_breakeven_roas, calc_landed_cost,
    import_csv, get_cost_map, products_exist, COLUMNS,
    load_products_db, save_products_db, get_ads_cost_map, products_exist_db,
    delete_product_db, migrate_csv_to_db, DB_COLUMNS,
)
from db.database import init_db, get_conn, flag_force_logout, check_and_clear_force_logout, list_force_logout_users
from db.amazon_module import init_amazon_tables
from db.performance import save_performance_snapshot, get_performance_alerts, get_bad_roas_campaigns, reset_snapshots, get_snapshot_count, get_snapshot_summary
from db.bid_changes import (
    record_bid_changes, record_placement_snapshots,
    get_bid_history, get_bid_effectiveness, get_last_effectiveness_bulk,
    get_all_bid_changes, get_untreated_losing, save_recommendation_note, save_campaign_note,
    log_manual_bid_change, get_campaigns_with_snapshots, delete_bid_change,
    get_unified_changes,
    get_all_bid_effectiveness,
)
from db.settings import get_alert_thresholds, save_setting
from db.inventory import (
    import_fba_csv, import_awd_csv, import_spm_csv, import_whcn_csv, import_wfs_report,
    upsert_manual_inventory, save_sku_mapping,
    get_inventory_overview, get_avg_daily_sales, get_inventory_alerts, get_sold_units,
    get_latest_inventory, get_snapshot_held_units, LOCATIONS, FBA_LOCATIONS,
)
from db.importer import import_orders_csv, save_recommendation, save_recommendations_batch, update_recommendation_outcome
from db.fba_fees import (
    import_fee_preview_csv, get_fba_fees_map, get_all_fba_fees_df, clear_all_fba_fees,
    get_pick_pack_anomalies,
    get_fx_rates, get_fx_rates_df, save_fx_rate,
)
from db.campaign_manager import (
    import_campaign_manager_csv, get_campaign_overview,
    get_keyword_bid_changes, get_campaign_manager_last_import,
    get_keyword_attribution, summarize_keyword_attribution,
    get_wasted_spend,
)
from db.queries import (
    get_sales_matrix, get_weekly_summary, get_recommendations_history,
    get_change_log, get_marketplaces, get_order_date_range, count_orders,
    get_units_matrix, get_weekly_units_matrix, get_weekly_units_matrix_yoy,
    search_orders_by_address, get_noted_recommendations, get_orders_coverage,
)
from db.marketplace_tz import local_day_end_utc
from db.bundles import (
    import_bundle_csv, count_bundle_rows, get_bundle_date_range,
    get_bundle_summary, get_bundle_units_matrix, get_bundle_revenue_matrix,
    get_bundle_daily_trend, get_bundle_per_asin_trend, clear_all_bundles,
    fetch_bundle_images, get_bundle_asins,
)
from db.products_catalog import (
    get_suppliers, upsert_supplier, delete_supplier,
    get_items, upsert_item, delete_item,
    get_products_catalog, upsert_product_catalog, delete_product_catalog, delete_all_products_catalog,
    calc_product_cost, gtin14,
    import_items_csv, import_products_catalog_csv, plan_catalog_save,
)
from db.productions import (
    get_productions, get_production, save_production, delete_production,
    get_production_lines, save_production_lines,
    get_production_summary, get_catalog_skus, get_sku_catalog_info,
    get_sku_supplier_map, get_sku_supplier_cost_map, get_asin_cost_map,
    get_asin_image_map, fetch_and_store_all_images, get_unified_unit_cost_map,
)
from db.shipments import (
    get_shipments, get_shipment, save_shipment, delete_shipment, mark_shipped,
    mark_received, get_shipment_lines, save_shipment_lines,
    get_stock_to_be_shipped, get_next_shipment_name,
    get_available_per_sku_excluding, get_packing_list,
    get_overview_shipment_data,
)
from labels import generate_carton_labels_pdf
from db.storage_fees import (
    import_storage_fees_csv, get_storage_fee_audit,
    get_storage_fee_months, get_storage_fee_marketplaces, MP_LABELS as _STORAGE_MP_LABELS,
)
from db.returns import (
    import_returns_csv, get_return_rate_report, get_returns_date_range,
    get_return_country_breakdown, get_available_countries, clear_all_returns,
    COUNTRY_FLAG, MARKETPLACE_TO_COUNTRY,
    get_return_period_context, get_returns_coverage, get_breakage_report,
)

init_db()
# Exchange rates: fetch missing / unfinished ECB monthly averages in a background
# thread (at most every 6h per process; never blocks a page; keeps stored rates on
# failure) — db/fx.py is the one FX source of every screen.
from db import fx as _fx_mod
from db.database import DB_PATH as _DB_PATH
_fx_mod.refresh_in_background(_DB_PATH)
# ── Session isolation ─────────────────────────────────────────────────────────
if "session_id" not in st.session_state:
    st.session_state.session_id = str(uuid.uuid4())

# File-uploader key counters — incrementing resets the widget and breaks
# the import→rerun→re-import infinite loop.
for _k in ("items_import_key", "catalog_import_key", "fba_fees_import_key", "cm_import_key"):
    if _k not in st.session_state:
        st.session_state[_k] = 0
for _k in ("items_import_result", "catalog_import_result", "fba_fees_import_result", "catalog_delete_msg"):
    if _k not in st.session_state:
        st.session_state[_k] = None

SESSION_DIR = os.path.join(tempfile.gettempdir(), f"amazon_ads_{st.session_state.session_id}")
os.makedirs(SESSION_DIR, exist_ok=True)

# ── Page config ───────────────────────────────────────────────────────────────
# A pair of "$" in Streamlit text is LaTeX: escape them app-wide (ui_money).
ui_money.install()

st.set_page_config(
    page_title="Pounce",
    page_icon="🐾",
    layout="wide",
    initial_sidebar_state="expanded",
)

T = {
    "app_bg":"#ffffff","sidebar_bg":"#f6f8fa","sidebar_border":"#d0d7de",
    "text":"#1f2328","text_secondary":"#57606a","card_bg":"#f6f8fa",
    "card_border":"#d0d7de","metric_val":"#0969da","alert_bg":"#fff8c5",
    "alert_border":"#d4a72c","alert_text":"#7d4e00","score_hi":"#1a7f37",
    "score_mid":"#9a6700","score_lo":"#cf222e","tag_sp_bg":"#ddf4ff",
    "tag_sp_text":"#0550ae","tag_sb_bg":"#fbefff","tag_sb_text":"#8250df",
    "tag_auto_bg":"#dafbe1","tag_auto_text":"#116329","btn_text":"#ffffff",
}

st.markdown(f"""
<style>
@import url('https://fonts.googleapis.com/css2?family=IBM+Plex+Mono:wght@400;600&family=IBM+Plex+Sans:wght@300;400;600&display=swap');

/* ── Base font ─────────────────────────────────────────────────── */
html, body, [class*="css"] {{ font-family: 'IBM Plex Sans', sans-serif; font-size: 13px; }}

/* ── Headings — compact, not massive ───────────────────────────── */
h1 {{ font-family:'IBM Plex Mono',monospace !important; letter-spacing:-0.03em;
      font-size:1.35rem !important; font-weight:700 !important; margin:0 0 4px !important; line-height:1.2 !important; }}
h2 {{ font-family:'IBM Plex Mono',monospace !important; letter-spacing:-0.02em;
      font-size:1.1rem !important;  font-weight:700 !important; margin:0 0 3px !important; line-height:1.2 !important; }}
h3 {{ font-family:'IBM Plex Mono',monospace !important; letter-spacing:-0.02em;
      font-size:0.95rem !important; font-weight:600 !important; margin:0 0 2px !important; line-height:1.2 !important; }}
h4, h5, h6 {{ font-family:'IBM Plex Sans',sans-serif !important;
      font-size:0.85rem !important; font-weight:600 !important; margin:0 0 2px !important; line-height:1.2 !important; }}
p {{ margin:0 0 4px !important; line-height:1.45 !important; }}

/* ── Page container — much less top padding ─────────────────────── */
.block-container {{ padding-top: 1rem !important; padding-bottom: 0.5rem !important;
                    max-width: 1400px !important; }}

/* ── Vertical widget gaps — very tight ──────────────────────────── */
div[data-testid="stVerticalBlock"] > div {{ gap: 0.2rem !important; }}
div[data-testid="column"] > div[data-testid="stVerticalBlock"] > div {{ gap: 0.15rem !important; }}

/* ── Tabs — smaller text, less padding ──────────────────────────── */
[data-testid="stTabs"] [role="tablist"] {{ gap: 0 !important; border-bottom: 1px solid #d0d7de; margin-bottom: 6px !important; }}
[data-testid="stTabs"] [role="tab"] {{ font-size: 0.8rem !important; padding: 5px 14px !important;
                                        font-weight: 500 !important; }}
[data-testid="stTabs"] [data-baseweb="tab-panel"] {{ padding-top: 4px !important; }}

/* ── Dividers — slim, low margin ────────────────────────────────── */
hr {{ margin: 6px 0 !important; border-color: #e6e8ea !important; }}

/* ── Streamlit native metrics — compact ─────────────────────────── */
[data-testid="stMetric"] {{ padding: 6px 8px !important; }}
[data-testid="stMetricLabel"] {{ font-size: 0.72rem !important; }}
[data-testid="stMetricValue"] {{ font-size: 1.1rem !important; }}

/* ── Expanders — tighter header ─────────────────────────────────── */
[data-testid="stExpander"] summary {{ padding: 6px 10px !important; font-size: 0.82rem !important; }}
[data-testid="stExpander"] [data-testid="stVerticalBlock"] {{ padding: 6px 4px !important; }}

/* ── Alerts / info / success / warning / error ──────────────────── */
[data-testid="stAlert"] {{ padding: 6px 12px !important; font-size: 0.82rem !important; margin: 2px 0 !important; }}

/* ── Buttons — slightly shorter ─────────────────────────────────── */
[data-testid="stButton"] > button {{ padding: 4px 14px !important; font-size: 0.82rem !important; }}

/* ── Selectbox / number_input / text_input labels ───────────────── */
[data-testid="stSelectbox"] label,
[data-testid="stNumberInput"] label,
[data-testid="stTextInput"] label,
[data-testid="stTextArea"] label,
[data-testid="stCheckbox"] label,
[data-testid="stMultiSelect"] label {{ font-size: 0.78rem !important; font-weight: 600 !important;
                                        margin-bottom: 1px !important; color: {T['text_secondary']} !important; }}

/* ── Input fields — compact height ──────────────────────────────── */
[data-testid="stTextInput"] input,
[data-testid="stNumberInput"] input {{ padding: 4px 8px !important; font-size: 0.82rem !important; }}
[data-testid="stSelectbox"] [data-baseweb="select"] {{ font-size: 0.82rem !important; }}

/* ── Captions ────────────────────────────────────────────────────── */
[data-testid="stCaptionContainer"] {{ font-size: 0.74rem !important; color: {T['text_secondary']} !important; }}

/* ── Column-help tooltip: extra bottom breathing room (emotion label;
      may need updating if Streamlit is upgraded) ──────────────────── */
.e1bi6yfx2 {{ padding-bottom: 13px !important; line-height: 1.45 !important; }}

/* ── Compact dataframe rows ─────────────────────────────────────── */
[data-testid="stDataFrame"] .dvn-scroller [role="gridcell"],
[data-testid="stDataFrame"] .dvn-scroller [role="columnheader"] {{
    padding-top: 2px !important; padding-bottom: 2px !important;
    min-height: unset !important; line-height: 1.3 !important; font-size: 0.8rem !important;
}}

/* ── Header: keep the page menu (st.navigation lives in stToolbar), hide clutter ── */
[data-testid="stAppDeployButton"], [data-testid="stToolbarActions"],
[data-testid="stMainMenu"] {{ display: none !important; }}
[data-testid="stDecoration"] {{ display: none !important; }}

/* ── Custom component classes ───────────────────────────────────── */
.metric-card {{
    background: {T['card_bg']}; border: 1px solid {T['card_border']};
    border-radius: 6px; padding: 0.3rem 0.75rem; text-align: center;
}}
.metric-val {{
    font-family: 'IBM Plex Mono', monospace; font-size: 1rem;
    font-weight: 600; color: {T['metric_val']}; margin: 0;
}}
.metric-label {{
    font-size: 0.64rem; color: {T['text_secondary']};
    text-transform: uppercase; letter-spacing: 0.07em; margin: 1px 0 0;
}}
.alert-box {{
    background: {T['alert_bg']}; border: 1px solid {T['alert_border']};
    border-radius: 6px; padding: 0.5rem 0.75rem; margin: 0.25rem 0;
    font-size: 0.82rem; color: {T['alert_text']};
}}
.score-hi  {{ color: {T['score_hi']}  !important; font-weight: 600; }}
.score-mid {{ color: {T['score_mid']} !important; font-weight: 600; }}
.score-lo  {{ color: {T['score_lo']}  !important; font-weight: 600; }}
.tag-sp   {{ background:{T['tag_sp_bg']};   color:{T['tag_sp_text']};   padding:1px 6px; border-radius:4px; font-size:0.72rem; }}
.tag-sb   {{ background:{T['tag_sb_bg']};   color:{T['tag_sb_text']};   padding:1px 6px; border-radius:4px; font-size:0.72rem; }}
.tag-auto {{ background:{T['tag_auto_bg']}; color:{T['tag_auto_text']}; padding:1px 6px; border-radius:4px; font-size:0.72rem; }}
.be-roas  {{ font-family:'IBM Plex Mono',monospace; font-weight:600; color:{T['metric_val']}; }}
.be-warn  {{ font-family:'IBM Plex Mono',monospace; font-weight:600; color:{T['score_lo']}; }}
</style>
""", unsafe_allow_html=True)

# ── Authentication ────────────────────────────────────────────────────────────
_secrets  = st.secrets["auth"]
_creds    = {"usernames": {}}
for _uname, _udata in _secrets["credentials"]["usernames"].items():
    _creds["usernames"][_uname] = {
        "name":            _udata["name"],
        "email":           _udata["email"],
        "password":        _udata["hashed_password"],
    }

authenticator = stauth.Authenticate(
    credentials        = _creds,
    cookie_name        = _secrets["cookie_name"],
    cookie_key         = _secrets["cookie_key"],
    cookie_expiry_days = int(_secrets["cookie_expiry_days"]),
)

# ── Force-logout ──────────────────────────────────────────────────────────────
# An admin can flag a user (Admin › Session Management); the flag is single-use.
# The first run of that user's that sees it logs THAT session out for real
# (location="unrendered" clears session_state and asks this browser to drop the
# login cookie — the old default only drew a Logout button) and builds the menu
# hidden below. Known limits: other tabs/devices of the same user stay signed in,
# and a flag left for a user who was offline ends their next login once.
_nav_forced_out = bool(
    st.session_state.get("authentication_status") and st.session_state.get("username")
    and check_and_clear_force_logout(st.session_state["username"]))
if _nav_forced_out:
    authenticator.logout(location="unrendered")

# ── Navigation ────────────────────────────────────────────────────────────────
# One table drives the top bar AND the page dispatch below (`if _page == ...`).
# Every page shares a no-op callable: page bodies render in this main script, so
# widget ids and session state are the same on every page. The page id is also
# its URL path (/returns, /cash-forecast …) — renaming one breaks bookmarks.
# The menu is built BEFORE the login gate (hidden while logged out) so a deep
# link or a browser refresh lands back on the same page after sign-in.
import html as _html

# (section, page id = url path, title, material icon, subtitle)
_NAV_PAGES = [
    ("Sales", "units-sold", "Units sold", "bar_chart",
     "Units sold per ASIN by day or week, compared with the previous period or last year."),
    ("Sales", "monthly-review", "Monthly review", "summarize",
     "This month vs last month vs the same month last year: big-change flags, "
     "product movers and an AI executive summary."),
    ("Sales", "themes", "Themes", "category",
     "Which gift niche drives sales and profit, and where to expand next."),
    ("Sales", "bundles", "Bundles", "redeem",
     "Units and revenue from Amazon Bundle Performance reports."),
    ("Sales", "geography", "Geography", "public",
     "Where you're strong, and where there's room to grow."),
    ("Sales", "returns", "Returns", "assignment_return",
     "Return rate per product by order date, why units came back, and breakage."),
    ("Sales", "large-orders", "Large orders", "shopping_cart",
     "Large single-SKU orders (qty ≥ threshold) and their return / refund / reimbursement "
     "status. Location is city / state / postcode only — no buyer names."),
    ("Inventory", "stock", "Stock overview", "warehouse",
     "Stock per ASIN: FBA available, AWD (with what is inbound to AWD), 3PL UK and the China "
     "warehouse, plus cartons ready to ship and draft (not yet sent) shipments."),
    ("Inventory", "stock-outs", "Stock-outs", "remove_shopping_cart",
     "Sales lost because stock ran out or ran short, all year, and what is out or running "
     "short now."),
    ("Inventory", "aged-stock", "Aged stock", "hourglass_bottom",
     "Units already charged the 365+ day long-term storage fee, and units approaching it."),
    ("Inventory", "stock-upload", "Upload stock reports", "upload_file",
     "Import a stock snapshot from each warehouse (FBA, AWD, 3PL UK, China) and map 3PL SKUs to ASINs."),
    ("Supply", "occasions", "Occasion planner", "event_upcoming",
     "Gift mugs are occasion-driven. For each upcoming occasion (per market): which products "
     "will run short, and the latest date to reorder from the factory so stock lands in time."),
    ("Supply", "productions", "Production orders", "factory",
     "Plan and track production runs by SKU."),
    ("Supply", "production-stock", "Production stock (manual)", "edit_note",
     "Factory units not yet in any shipment, entered by hand as of a date. Feeds the Cash forecast "
     "stock value; Stock overview and Ready to ship are built from Production orders instead."),
    ("Supply", "ready-to-ship", "Ready to ship", "inventory_2",
     "Cartons from all productions that are not yet in any shipment (draft or shipped)."),
    ("Supply", "shipments", "Shipments", "local_shipping",
     "Create shipments and allocate cartons from available stock."),
    ("Finance", "cash-forecast", "Cash forecast", "account_balance_wallet",
     "Month-by-month cash flow, Amazon deposits, bank balances and planned income and expenses."),
    ("Finance", "stock-value", "Stock value", "price_check",
     "What the stock held is worth: products at supplier cost, plus freight and duty for "
     "shipments whose freight / duty is paid. Today, or projected to a later day."),
    ("Finance", "amazon-pnl", "Amazon P&L", "receipt_long",
     "Profit and loss from Amazon settlement transactions: sales, refunds, fees, "
     "promotions and net received."),
    ("Finance", "fba-fees", "FBA fees", "request_quote",
     "Amazon's FBA fee per ASIN, a pick & pack overcharge check, and an FBA capacity planner."),
    ("Finance", "storage-fees", "Storage fee audit", "fact_check",
     "Amazon's monthly storage fees against the fee re-derived from our own product "
     "dimensions. SKUs Amazon measures larger than we know them to be are disputable overcharges."),
    ("Finance", "fx-rates", "Exchange rates", "currency_exchange",
     "One set of rates for every screen: the ECB monthly average for the month an amount "
     "belongs to, plus fallback rates for currencies the ECB doesn't quote."),
    ("Catalog", "products", "Products", "sell",
     "Assembled products with components, dimensions and full landed-cost breakdown."),
    ("Catalog", "components", "Components", "extension",
     "Raw items and components used to assemble products."),
    ("Catalog", "suppliers", "Suppliers", "handshake",
     "Supplier and manufacturer contacts."),
    ("Ads", "ads", "PPC placements", "campaign",
     "Sponsored Products and Brands placement bids: recommendations, logged changes "
     "and their results, alerts."),
    # Not in the top bar — linked from the sidebar.
    ("System", "data-health", "Data health", "monitor_heart",
     "How recent each report's data is, against its recommended cadence. "
     "Yellow = overdue, red = critical (more than twice the cadence)."),
    ("System", "admin", "Admin", "admin_panel_settings",
     "Maintenance tools. Use with care."),
]
_NAV_DEFAULT = "units-sold"           # lands at "/"
_NAV_HIDDEN = {"data-health", "admin"}
_NAV_ADMIN_ONLY = {"admin"}


def _nav_noop():
    pass


_nav_authed = bool(st.session_state.get("authentication_status"))
_nav_is_admin = (_secrets["credentials"]["usernames"]
                 .get(st.session_state.get("username") or "", {}).get("role") == "admin")
_NAV_BY_ID, _NAV_ROUTE, _nav_sections = {}, {}, {}
for _nv_sec, _nv_pid, _nv_title, _nv_icon, _nv_sub in _NAV_PAGES:
    # Logged out: register every page (hidden) so a deep link survives the login.
    # Logged in: admin-only pages exist for admins only (unknown URL → default page).
    if _nav_authed and _nv_pid in _NAV_ADMIN_ONLY and not _nav_is_admin:
        continue
    _nv_page = st.Page(_nav_noop, title=_nv_title, icon=f":material/{_nv_icon}:", url_path=_nv_pid,
                       default=(_nv_pid == _NAV_DEFAULT),
                       visibility="hidden" if _nv_pid in _NAV_HIDDEN else "visible")
    _nav_sections.setdefault(_nv_sec, []).append(_nv_page)
    _NAV_BY_ID[_nv_pid] = _nv_page
    _NAV_ROUTE[_nv_page] = (_nv_sec, _nv_pid, _nv_title, _nv_sub)   # keyed by the page object (default page's url_path is "")
_nav_page = st.navigation(_nav_sections, position="top" if _nav_authed else "hidden",
                          expanded=True)   # phones: the menu moves to the sidebar — list every page
if _nav_forced_out:
    st.warning("⚠️ Your session was ended by an administrator. Please log in again.")
    st.stop()


def _nav_where(pid: str) -> str:
    """'Section › Page' for in-app pointers ("upload it in …")."""
    _s, _, _t, _ = _NAV_ROUTE[_NAV_BY_ID[pid]] if pid in _NAV_BY_ID else ("", "", pid, "")
    return f"{_s} › {_t}" if _s else _t


def _ca_alone_text(day_iso: str) -> str:
    """Warning for an FBA CA report with no FBA US report of the same day."""
    from datetime import date as _d
    _day = _d.fromisoformat(day_iso).strftime("%-d %b %Y")
    return (f"🇨🇦 The FBA CA report of {_day} has no FBA US report from the same day. Canada "
            f"rows that repeat US stock (Remote Fulfillment) are told apart by the US report of "
            f"the same day; without it Pounce judges them by earlier reports and the shipments "
            f"to Canada, and may count a few twice or leave a few out. Upload the FBA US report "
            f"of {_day} in {_nav_where('stock-upload')}.")


# An FBA shipment to Canada is not inbound in the FBA CA report until it
# clears Canadian customs (seen on our shipments); before that the report may
# list it as 'working' (afn-inbound-working-quantity), which is not stock.
_CA_CUSTOMS_NOTE = ("until it clears Canadian customs, an FBA shipment to Canada is not inbound "
                    "in the FBA CA report — at most it is listed there as 'working', which "
                    "Pounce does not count")
# The SPM (3PL UK) stock report lists no inbound: Pounce sees a shipment there
# arrive only as SPM stock growth or as new FBA UK inbound.
_UK_SPM_NOTE = ("the SPM stock report lists no inbound. Pounce sees a shipment arrive there only "
                "as SPM stock growth in a fresh SPM report, or as new FBA UK inbound — and SPM's "
                "own transfers to FBA UK can make it look arrived early. Mark it received the "
                "day SPM receives it")


def _page_header(section: str, title: str, subtitle: str = "") -> None:
    st.markdown(
        f"<div style='margin:0 0 14px;'>"
        f"<div style='font-size:0.72rem;font-weight:600;letter-spacing:0.08em;"
        f"text-transform:uppercase;color:{T['text_secondary']};margin:0 0 2px;'>{_html.escape(section)}</div>"
        f"<div role='heading' aria-level='1' style='font-family:IBM Plex Mono,monospace;"
        f"font-size:1.35rem;font-weight:700;letter-spacing:-0.03em;line-height:1.2;"
        f"color:{T['text']};'>{_html.escape(title)}</div>"
        + (f"<div style='font-size:0.88rem;color:{T['text_secondary']};margin-top:4px;'>"
           f"{_html.escape(subtitle)}</div>" if subtitle else "")
        + "</div>",
        unsafe_allow_html=True,
    )


# Show custom login page when not yet authenticated
if not st.session_state.get("authentication_status"):
    st.markdown("""
    <style>
    /* Full-page login background */
    .stApp { background: #f0f2f6; }
    .block-container { padding-top: 0 !important; }

    /* Hide default Streamlit form chrome on login page */
    [data-testid="stForm"] {
        background: #ffffff;
        border: 1px solid #d0d7de;
        border-radius: 12px;
        padding: 2rem 2rem 1.5rem !important;
        box-shadow: 0 4px 24px rgba(0,0,0,0.08);
        max-width: 420px;
        margin: 0 auto;
    }
    /* Hide the "Login" subheader — we render our own */
    [data-testid="stForm"] h2 { display: none; }

    /* Input labels */
    [data-testid="stForm"] label { font-size: 0.82rem !important; font-weight: 600 !important; color: #57606a !important; }

    /* Inputs */
    [data-testid="stForm"] input {
        border-radius: 8px !important;
        border: 1px solid #d0d7de !important;
        font-size: 0.95rem !important;
        padding: 0.55rem 0.75rem !important;
    }
    [data-testid="stForm"] input:focus {
        border-color: #0969da !important;
        box-shadow: 0 0 0 3px rgba(9,105,218,0.15) !important;
    }

    /* Login button */
    [data-testid="stFormSubmitButton"] button {
        width: 100% !important;
        background: #0969da !important;
        color: #ffffff !important;
        border: none !important;
        border-radius: 8px !important;
        padding: 0.6rem 1rem !important;
        font-size: 0.95rem !important;
        font-weight: 600 !important;
        margin-top: 0.5rem !important;
        cursor: pointer !important;
        transition: background 0.15s ease !important;
    }
    [data-testid="stFormSubmitButton"] button:hover {
        background: #0860ca !important;
    }

    /* Error message */
    [data-testid="stAlert"] {
        max-width: 420px;
        margin: 0.75rem auto 0;
        border-radius: 8px;
    }

    /* Mobile */
    @media (max-width: 600px) {
        [data-testid="stForm"] {
            border-radius: 0;
            border-left: none;
            border-right: none;
            box-shadow: none;
            padding: 1.5rem 1.25rem !important;
        }
    }
    </style>
    """, unsafe_allow_html=True)

    # Logo + title above the form
    st.markdown("""
    <div style="text-align:center; padding: 3rem 1rem 1.5rem;">
        <div style="font-size:3rem; line-height:1;">🐾</div>
        <div style="font-family:'IBM Plex Mono',monospace; font-size:2rem; font-weight:700;
                    letter-spacing:-0.04em; color:#1f2328; margin-top:0.4rem;">Pounce</div>
        <div style="font-size:0.82rem; color:#57606a; margin-top:0.25rem;
                    letter-spacing:0.06em; text-transform:uppercase;">
            triple gifted · Amazon Ads Intelligence
        </div>
    </div>
    """, unsafe_allow_html=True)

    # Center the form using columns
    _lc, _mc, _rc = st.columns([1, 2, 1])
    with _mc:
        authenticator.login(location="main")

    authentication_status = st.session_state.get("authentication_status")
    if authentication_status is False:
        st.markdown("""
        <div style="max-width:420px;margin:0 auto;">
        </div>""", unsafe_allow_html=True)
        st.error("Incorrect username or password.")
    st.stop()

authentication_status = st.session_state.get("authentication_status")
current_username      = st.session_state.get("username", "")

# Determine role from secrets
_current_role = st.secrets["auth"]["credentials"]["usernames"].get(
    current_username, {}
).get("role", "team")

# ── Sidebar ───────────────────────────────────────────────────────────────────
@st.cache_data(ttl=60, show_spinner=False)
def _db_role() -> dict:
    """The 'db_role' marker ~/refresh_staging_db.sh writes into the staging copy
    ({"role": "staging", "copied_at": ...}); production's database has none."""
    _c = get_conn()
    try:
        _r = _c.execute("SELECT value FROM app_settings WHERE key='db_role'").fetchone()
    finally:
        _c.close()
    try:
        return json.loads(_r[0]) if _r else {}
    except (TypeError, ValueError):
        return {}


with st.sidebar:
    st.markdown("## 🐾 Pounce")
    st.markdown(f"<p style='color:{T['text_secondary']};font-size:0.8rem;margin-top:-10px;'>Hunt down your best placements.</p>", unsafe_allow_html=True)
    _role = _db_role()
    if _role.get("role") == "staging":
        _copied = str(_role.get("copied_at", ""))[:10]
        _copied = f" מ-{_copied[8:10]}.{_copied[5:7]}.{_copied[:4]}" if len(_copied) == 10 else ""
        st.markdown(
            f"<div dir='rtl' style='background:{T['alert_bg']};border:1px solid {T['alert_border']};"
            f"color:{T['alert_text']};border-radius:6px;padding:6px 10px;font-size:0.8rem;margin:4px 0 8px'>"
            f"<b>🧪 <bdi>STAGING</bdi></b> — עותק בדיקה של הנתונים{_copied}. "
            f"מה שמעלים או משנים כאן לא מגיע לפרודקשן.</div>",
            unsafe_allow_html=True)

    _display_name = st.secrets["auth"]["credentials"]["usernames"].get(current_username, {}).get("name", current_username)
    st.markdown(
        f"<p style='font-size:0.8rem;color:{T['text_secondary']};margin:0;'>"
        f"👤 Signed in as <strong>{_display_name}</strong></p>",
        unsafe_allow_html=True,
    )
    authenticator.logout("Sign out", location="sidebar")
    st.page_link(_NAV_BY_ID["data-health"], label="Data health",
                 icon=":material/monitor_heart:")
    if "admin" in _NAV_BY_ID and _current_role == "admin":
        st.page_link(_NAV_BY_ID["admin"], label="Admin",
                     icon=":material/admin_panel_settings:")
    st.divider()

    _env_api_key = os.getenv("ANTHROPIC_API_KEY", "").strip()
    _typed_api_key = st.text_input(
        "Anthropic API Key",
        type="password",
        placeholder="sk-ant-… (using shared server key)" if _env_api_key else "sk-ant-...",
        help=("A shared server key is configured — leave blank to use it, or paste "
              "a key here to override." if _env_api_key
              else "Required to generate AI comments. Leave blank to skip."),
    )
    # Typed key wins; otherwise fall back to the server-configured key.
    api_key = _typed_api_key.strip() or _env_api_key
    if _env_api_key and not _typed_api_key.strip():
        st.caption("🔑 Using shared server key")

    st.divider()
    products_status = "✅ Loaded" if products_exist_db() else "⚠️ Not set up"
    st.markdown(f"**Product Costs:** {products_status}")
    st.markdown(
        f"<div style='color:{T['text_secondary']};font-size:0.75rem;margin-top:1rem;'>triple gifted · Pounce v1.0</div>",
        unsafe_allow_html=True
    )

# ── Reusable marketplace selector ─────────────────────────────────────────────
_EU_MP_CODES = {"DE", "FR", "ES", "IT", "NL", "BE", "IE", "PL", "SE", "AT", "DK",
                "FI", "GR", "PT", "CZ", "HU", "RO", "SK", "LU", "HR", "BG", "SI",
                "EE", "LV", "LT", "CY", "MT"}


def mp_quick_selector(all_mps, key, label="Marketplaces", show_label=False):
    """Marketplace multiselect with one-click presets:
    🌍 All · ⭐ Major 3 (US·CA·UK) · 🌎 NA (US·CA) · 🇪🇺 EU · 🧹 Clear.
    Presets appear only when those markets exist in the data. An empty
    selection is treated as 'all'. Returns the selected marketplace list."""
    all_mps = list(all_mps)
    # Init / prune session state (drop markets no longer present)
    if key not in st.session_state:
        st.session_state[key] = list(all_mps)
    else:
        st.session_state[key] = [m for m in st.session_state[key] if m in all_mps]

    _major = [m for m in ("US", "CA", "UK") if m in all_mps]
    _na    = [m for m in ("US", "CA") if m in all_mps]
    _eu    = [m for m in ("UK", "DE", "FR", "ES", "IT", "NL", "BE", "IE", "PL", "SE")
              if m in all_mps]

    _presets = [("🌍 All", list(all_mps), "All marketplaces")]
    if _major:
        _presets.append(("⭐ Major 3", _major, "US · CA · UK"))
    if _na:
        _presets.append(("🌎 NA", _na, "US · CA"))
    if any(str(m).strip().upper() in _EU_MP_CODES for m in all_mps):
        _presets.append(("🇪🇺 EU", _eu, "UK + EU marketplaces"))
    _presets.append(("🧹 Clear", [], "Remove all — then pick your own"))

    _cols = st.columns(len(_presets))
    for _i, (_lbl, _val, _hlp) in enumerate(_presets):
        # Setting session_state before the multiselect is created is safe; the
        # button click already triggers the rerun that applies it.
        if _cols[_i].button(_lbl, key=f"{key}__preset{_i}",
                            use_container_width=True, help=_hlp):
            st.session_state[key] = _val

    sel = st.multiselect(
        label, all_mps, key=key, placeholder="All marketplaces",
        label_visibility="visible" if show_label else "collapsed",
    )
    return sel or list(all_mps)


# ── Page dispatch (the menu itself is built above, before the login gate) ─────
_nav_page.run()   # no-op callable — each page body renders below, in this script
_nav_section, _page, _nav_title, _nav_subtitle = _NAV_ROUTE[_nav_page]
tab_admin = "admin" if _current_role == "admin" else None
st.set_page_config(page_title=f"{_nav_title} · Pounce")
_page_header(_nav_section, _nav_title, _nav_subtitle)


# ══════════════════════════════════════════════════════════════════════════════
# STOCK-OUTS — shared by Inventory › Stock-outs, Units sold and the Occasion planner
# ══════════════════════════════════════════════════════════════════════════════
# db/stockouts.py finds sales drops caused by stock (cached; owner marks applied).
_SO_MKT = {"amazon.com": "US", "amazon.ca": "CA", "amazon.co.uk": "UK"}
_SO_CONF = {"high": 3, "medium": 2, "low": 1}
_SO_STOCK_CAUSES = ("stockout", "rationing")
_SO_STOCK_WORDS = {"out": "out (report)", "maybe_out": "maybe out (between reports)",
                   "low": "short", "in": "in stock", "ok": "not shown short (a loose bound only)",
                   "none": "not known"}
_SO_GREY_SHARE = 0.25     # Units sold: a cell is grey when stock cost at least this share of it


def _so_get():
    """The stock-out detector's result, or None when it can't run — the calling
    screen then carries on without stock marks (the error is kept for the page)."""
    try:
        from db.stockouts import get_stockouts
        st.session_state.pop("_so_error", None)
        return get_stockouts()
    except Exception as _e:                      # never break a sales screen over it
        st.session_state["_so_error"] = f"{type(_e).__name__}: {_e}"
        return None


def _so_events(res, causes=_SO_STOCK_CAUSES, min_conf="medium"):
    """Events of these causes at or above this confidence."""
    need = _SO_CONF[min_conf]
    return [e for e in (res or {}).get("events", [])
            if e.get("cause") in causes and _SO_CONF.get(e.get("confidence"), 0) >= need]


def _so_lost(ev, lo=None, hi=None) -> float:
    """Units lost over the event's days inside [lo, hi] (ISO dates, inclusive):
    expected − sold per day, the same sum as the event's own lost units."""
    return sum(float(e) - float(a or 0) for d, e, a in ev.get("days_detail", [])
               if e is not None and (lo is None or d >= lo) and (hi is None or d <= hi))


def _so_now(res, mkts, causes=_SO_STOCK_CAUSES, min_conf="medium"):
    """The detector's "now" rows of these marketplaces as (held, short).
    held = sales held back by stock now: a stock-out or rationing that passes the Cause
    and Min confidence filters, or stock a report or the stock curve shows out with no
    drop seen yet — less what you marked not stock.
    short = stock the reports show short: running short, and the rows the filters or your
    ✘ keep out of held while the reports still show their stock short or out (status
    'out_not_counted'). Units sold, the Stock-outs page and the planner all count "now"
    through this."""
    held, short = [], []
    need = _SO_CONF[min_conf]
    for r in (res or {}).get("now", []):
        s_ = r.get("status")
        if r["marketplace"] not in mkts or s_ == "long_out_no_estimate":
            continue
        if s_ in _SO_STOCK_CAUSES:
            ok = s_ in causes and _SO_CONF.get(r.get("confidence"), 0) >= need
        else:
            ok = s_ in ("out_no_drop_yet", "projected_out")
        if ok and r.get("owner_mark") != "not_stock":
            held.append(r)
        elif s_ == "running_short" or r.get("stock_state") == "low":
            short.append(dict(r, status="running_short"))
        elif r.get("stock_state") in ("out", "maybe_out"):
            short.append(dict(r, status="out_not_counted"))
    return held, short


def _so_banner_he(held, shown_asins, weekly, has_grey, where) -> str:
    """The Hebrew box above Units sold. held = the _so_now held rows shown (marketplace
    and search applied); shown_asins = ASINs with a row in the table; where = the
    Stock-outs page's menu path. Line 1 (when held): products short of stock now, per
    market, units a day they are not selling, and those with no row. Line 2: what a
    grey cell is, and where to see and mark the drops."""
    lines = []
    if held:
        by_m = {}
        for r in held:
            by_m.setdefault(_SO_MKT.get(r["marketplace"], r["marketplace"]), set()).add(
                str(r["asin"]).upper())
        prods = {str(r["asin"]).upper() for r in held}
        n = len(prods)
        if len(by_m) == 1:
            mk = f" ב-<bdi>{next(iter(by_m))}</bdi>"
        else:
            order = list(_SO_MKT.values())
            mk = (" (<bdi>" + " · ".join(
                f"{m} {len(by_m[m])}" for m in sorted(by_m, key=lambda m: (
                    order.index(m) if m in order else len(order), m)))
                  + "</bdi>" + ("; חלקם ביותר משוק אחד" if sum(map(len, by_m.values())) > n else "")
                  + ")")
        who = "למוצר אחד" if n == 1 else f"ל-{n} מוצרים"
        text = f"📦 <b>עכשיו חסר מלאי {who}</b>{mk}."
        lpd = sum(float(r.get("lost_per_day_7d") or 0) for r in held)
        if round(lpd) >= 2:
            text += (f" לפי ההערכה, בגלל זה לא נמכרות כ-<b><bdi>{lpd:,.0f}</bdi></b> יחידות ביום "
                     "(ממוצע השבוע האחרון).")
        elif round(lpd) == 1:
            text += " לפי ההערכה, בגלל זה לא נמכרת כיחידה אחת ביום (ממוצע השבוע האחרון)."
        else:
            text += " המכירות עוד לא ירדו בגלל זה."
        norow = len(prods - set(shown_asins))
        if norow:
            if n == 1:
                text += " הוא לא מופיע בטבלה, כי לא מכר אף יחידה בתקופה שנבחרה."
            elif norow == n:
                text += " אף אחד מהם לא מופיע בטבלה, כי לא מכרו אף יחידה בתקופה שנבחרה."
            elif norow == 1:
                text += " אחד מהם לא מופיע בטבלה, כי לא מכר אף יחידה בתקופה שנבחרה."
            else:
                text += f" {norow} מהם לא מופיעים בטבלה, כי לא מכרו אף יחידה בתקופה שנבחרה."
        lines.append(text)
    tail = ("הרשימה המלאה, ואפשרות לסמן לכל ירידה אם היא באמת נבעה מהמלאי: "
            f"<bdi>{where}</bdi>.")
    if has_grey:
        tail = (f"תא אפור: {'שבוע' if weekly else 'יום'} שבו חוסר המלאי הוריד לפחות רבע "
                "מהמכירות הצפויות של המוצר. " + tail)
    lines.append(tail)
    return ("<div dir='rtl' style='border-right:4px solid #57606a;background:#f6f8fa;"
            "padding:6px 12px;margin:0 0 0.5rem;font-size:0.86rem'>"
            + "<br>".join(lines) + "</div>")


def _so_day_lost(res, min_conf="medium"):
    """{(asin, marketplace): {day: units lost}} on the days of stock-caused drops."""
    out = {}
    for ev in _so_events(res, min_conf=min_conf):
        per = out.setdefault((str(ev["asin"]).upper(), ev["marketplace"]), {})
        for d, e, a in ev.get("days_detail", []):
            if e is not None:
                per[d] = per.get(d, 0.0) + float(e) - float(a or 0)
    return out


def _so_short_date(iso) -> str:
    try:
        return date.fromisoformat(str(iso)[:10]).strftime("%-d %b")
    except ValueError:
        return str(iso)


def _so_report_text(lr) -> str:
    """A report reading as 'day · available / inbound / reserved'."""
    if not lr:
        return "—"
    return (f"{lr.get('day')} · {lr.get('available')} avail / {lr.get('inbound')} inbound / "
            f"{lr.get('reserved')} reserved")


def _so_stock_days_text(counts) -> str:
    """The detector's 'out 10, none 3' in words: 'out (report) 10 · no report 3'."""
    parts = []
    for p in str(counts or "").split(","):
        k, _, n = p.strip().rpartition(" ")
        if k:
            parts.append(f"{_SO_STOCK_WORDS.get(k, k)} {n}")
    return " · ".join(parts)


# ══════════════════════════════════════════════════════════════════════════════
# TAB — STOCK-OUTS (sales lost because stock ran out or was rationed)
# ══════════════════════════════════════════════════════════════════════════════
if _page == "stock-outs":
    import altair as _so_alt
    from functools import partial as _so_partial
    from db.stockouts import add_mark as _so_add_mark, delete_mark as _so_del_mark, \
        get_marks as _so_get_marks, DROP_BASIS as _SO_BASIS

    _so = _so_get()
    if _so is None:
        st.error("📉 The stock-out detector could not run: "
                 + st.session_state.get("_so_error", "unknown error"))
    else:
        _so_today = date.today()
        _so_data_to = (_so.get("meta") or {}).get("data_to") or _so_today.isoformat()
        _STATUS = {
            "stockout":             "🔴 Out — sales far below normal",
            "rationing":            "🟠 Short — sales held down",
            "out_no_drop_yet":      "🔴 Out (no drop seen yet)",
            "projected_out":        "🟠 Projected out",
            "running_short":        "🟡 Running short",
            "out_not_counted":      "🟡 Out or projected out — not counted (filters or your ✘)",
            "long_out_no_estimate": "⚫ Out for months",
        }
        _CAUSE = {"stockout": "Stock-out", "rationing": "Rationing", "unknown_drop": "Not put on stock"}

        def _so_cause(e):
            """The drop's cause in words; a drop not put on stock says why."""
            if e.get("cause") != "unknown_drop":
                return _CAUSE.get(e.get("cause"), e.get("cause"))
            return {"stock_on_hand": "Not stock (stock on hand)",
                    "owner": "Not stock (your ✘)"}.get(e.get("drop_basis"), "Unclear (stock not known)")
        _OWNER = {"stock": "✔ stock", "not_stock": "✘ not stock"}

        # ── Filters ──────────────────────────────────────────────────────────
        _f1, _f2, _f3, _f4 = st.columns([1.2, 1.6, 1.2, 1])
        with _f1:
            _so_mk = st.multiselect("Marketplace", list(_SO_MKT), default=list(_SO_MKT),
                                    format_func=_SO_MKT.get, key="so_mkt")
        with _f2:
            _so_season_y = _so_today.year if _so_today >= date(_so_today.year, 11, 1) \
                else _so_today.year - 1
            _so_presets = {
                "Last 90 days": (_so_today - timedelta(days=90), _so_today),
                f"Season {_so_season_y} (1 Nov – 21 Dec)":
                    (date(_so_season_y, 11, 1), date(_so_season_y, 12, 21)),
                "Year to date": (date(_so_today.year, 1, 1), _so_today),
                "All": (None, None),
                "Custom…": None,
            }
            _so_p = st.selectbox("Period", list(_so_presets), key="so_period")
            if _so_presets[_so_p] is None:
                _so_rng = st.date_input("From – to", value=(_so_today - timedelta(days=90),
                                                            _so_today), key="so_range")
                _so_rng = tuple(_so_rng) if isinstance(_so_rng, (list, tuple)) else (_so_rng,)
                if len(_so_rng) == 2:
                    _so_lo, _so_hi = _so_rng
                else:                                    # only the first day picked so far
                    _so_lo, _so_hi = (_so_rng[0] if _so_rng else None), _so_today
                    st.caption("Pick the end date — showing up to today meanwhile.")
            else:
                _so_lo, _so_hi = _so_presets[_so_p]
        _so_lo_s = _so_lo.isoformat() if _so_lo else None
        _so_hi_s = _so_hi.isoformat() if _so_hi else None
        with _f3:
            _so_causes = st.multiselect("Cause", ["stockout", "rationing"],
                                        default=["stockout", "rationing"],
                                        format_func=_CAUSE.get, key="so_cause")
        with _f4:
            _so_minc = st.selectbox(
                "Min confidence", ["medium", "high", "low"], key="so_conf",
                help="High: the reports show the stock out on most of the drop's days (a report "
                     "also covers up to 3 weeks before it), a note says it ran out, short stock "
                     "with a price rise or an ads-off note, or your ✔. Medium: stock "
                     "reconstructed between reports (a restock may have landed), stock short with "
                     "sales near zero, or a deep sales-only drop. Low: sales only, or short stock "
                     "/ a price rise with nothing else behind it.")
        _so_names = {}
        for _r in _so["events"] + _so["now"] + _so.get("suppressed", []):
            _so_names.setdefault(str(_r["asin"]).upper(), _r.get("name") or _r["asin"])
        _so_prod = st.multiselect(
            "Product", sorted(_so_names, key=lambda a: str(_so_names[a]).lower()),
            format_func=lambda a: f"{str(_so_names[a])[:60]} · {a}", key="so_prod",
            placeholder="All products")
        _so_causes_t = tuple(_so_causes) or ("none",)

        def _so_keep(r):
            return (r["marketplace"] in _so_mk
                    and (not _so_prod or str(r["asin"]).upper() in _so_prod))

        def _so_in_period(r):
            return ((_so_hi_s is None or str(r["start"]) <= _so_hi_s)
                    and (_so_lo_s is None or str(r["end"]) >= _so_lo_s))

        _so_ev = [e for e in _so_events(_so, _so_causes_t, _so_minc)
                  if _so_keep(e) and _so_in_period(e)]
        _so_held, _so_short = _so_now(_so, _so_mk, _so_causes_t, _so_minc)
        _so_held = [r for r in _so_held if _so_keep(r)]
        _so_short = [r for r in _so_short if _so_keep(r)]
        _so_long = [r for r in _so["now"] if r.get("status") == "long_out_no_estimate" and _so_keep(r)]

        # ── KPI tiles ────────────────────────────────────────────────────────
        _so_lost_p = sum(_so_lost(e, _so_lo_s, _so_hi_s) for e in _so_ev)
        _so_by_conf = {c: sum(_so_lost(e, _so_lo_s, _so_hi_s) for e in _so_ev if e["confidence"] == c)
                       for c in ("high", "medium", "low")}
        _k1, _k2, _k3, _k4, _k5 = st.columns(5)
        _k1.metric("Units lost in period", f"{_so_lost_p:,.0f}",
                   help=" · ".join(f"{c} {v:,.0f}" for c, v in _so_by_conf.items()
                                   if _SO_CONF[c] >= _SO_CONF[_so_minc])
                        + ". Gross: some buyers took a sibling product instead, so the business "
                          "lost less.")
        _k2.metric("Drops", f"{len(_so_ev):,}")
        _k3.metric("Products affected", f"{len({str(e['asin']).upper() for e in _so_ev}):,}")
        _so_held_a = {str(r['asin']).upper() for r in _so_held}
        _so_short_a = {str(r['asin']).upper() for r in _so_short} - _so_held_a
        _k4.metric("Held back by stock now", f"{len(_so_held_a):,}",
                   help=f"Products whose sales are held back by stock today, counting stock out "
                        f"with no drop seen yet ({len(_so_held)} product × marketplace rows). "
                        f"{len(_so_short_a)} other products have stock running short. At the "
                        "default filters (medium confidence, both causes) this is the count in the "
                        "Units sold banner.")
        _k5.metric("Lost per day now", f"{sum(float(r.get('lost_per_day_7d') or 0) for r in _so_held):,.0f}",
                   help="Expected minus sold per day over the last 7 days, for what stock holds "
                        "back now.")

        # ── Now ──────────────────────────────────────────────────────────────
        st.markdown("##### Held back or running short now")
        _so_now_rows = sorted(_so_held, key=lambda r: -float(r.get("lost_per_day_7d") or 0)) + _so_short
        if not _so_now_rows:
            st.caption("Nothing is out or running short right now for these filters.")
        else:
            st.dataframe(pd.DataFrame([{
                "Product":       str(r.get("name") or r["asin"])[:48],
                "ASIN":          r["asin"],
                "Mkt":           _SO_MKT.get(r["marketplace"], r["marketplace"])
                                 + (" · US stock" if r.get("stock_from") == "FBA_US" else ""),
                "Status":        _STATUS.get(r.get("status"), r.get("status")),
                "Since":         r.get("since") or "—",
                "Lost so far":   r.get("lost_so_far"),
                "Lost/day":      r.get("lost_per_day_7d"),
                "Expected/day":  r.get("expected_per_day"),
                "Stock now (≥)": r.get("stock_now_low"),
                "Cover days":    r.get("cover_days"),
                "Last report":   _so_report_text(r.get("last_report")),
            } for r in _so_now_rows]), use_container_width=True, hide_index=True,
                column_config={
                    "Lost so far":   st.column_config.NumberColumn(format="%d"),
                    "Lost/day":      st.column_config.NumberColumn(format="%.1f"),
                    "Expected/day":  st.column_config.NumberColumn(format="%.1f"),
                    "Mkt":           st.column_config.TextColumn(
                        help="· US stock: the Canada report repeats the US stock (Remote "
                             "Fulfillment), so Canada sells from the US units — stock and "
                             "cover are the US row's."),
                    "Stock now (≥)": st.column_config.NumberColumn(
                        format="%d", help="At least this many units: the last report less what "
                                          "sold since (stock that arrived since is not known)."),
                    "Cover days":    st.column_config.NumberColumn(
                        format="%.0f", help="Stock now over the sales per day of every "
                                            "marketplace selling from that stock: US and Canada "
                                            "share it under Remote Fulfillment; the UK stock "
                                            "also serves the EU marketplaces."),
                    "Last report":   st.column_config.TextColumn(width="medium"),
                })
            st.caption(f"Data to {_so_data_to}. Cause and Min confidence filter the 🔴/🟠 rows "
                       "that come from a drop; one they (or your ✘) leave out is still listed 🟡 "
                       "while the reports show its stock short or out, but not counted. Out or "
                       "projected out with no drop yet is counted whatever the filters.")
        if _so_long:
            with st.expander(f"Out for months: no loss estimated ({len(_so_long)}) — phase-out?"):
                st.dataframe(pd.DataFrame([{
                    "Product": str(r.get("name") or r["asin"])[:48], "ASIN": r["asin"],
                    "Mkt": _SO_MKT.get(r["marketplace"], r["marketplace"])
                           + (" · US stock" if r.get("stock_from") == "FBA_US" else ""),
                    "Out since": r.get("since") or "—", "Last sale": r.get("last_sale") or "—",
                    "Last report": _so_report_text(r.get("last_report")),
                } for r in _so_long]), use_container_width=True, hide_index=True)
                st.caption("Out since = the start of the stretch the stock reports show out; a "
                           "product that ran out before the first report shows the earliest day "
                           "the reports reach.")

        # ── Lost units by month: the drops below, their days inside the period ─
        _so_macc = {}
        for _e in _so_ev:
            for _d, _x, _a in _e.get("days_detail", []):
                if _x is None or (_so_lo_s and _d < _so_lo_s) or (_so_hi_s and _d > _so_hi_s):
                    continue
                _k = (_d[:7], _CAUSE[_e["cause"]], _SO_MKT[_e["marketplace"]])
                _so_macc[_k] = _so_macc.get(_k, 0.0) + float(_x) - float(_a or 0)
        if _so_macc:
            st.markdown("##### Units lost by month")
            _so_m = pd.DataFrame([{"month": k[0], "Cause": k[1], "Mkt": k[2], "lost_units": v}
                                  for k, v in _so_macc.items()])
            st.altair_chart(
                _so_alt.Chart(_so_m).mark_bar(cornerRadiusTopLeft=3, cornerRadiusTopRight=3).encode(
                    x=_so_alt.X("month:N", title=None, sort="ascending"),
                    y=_so_alt.Y("sum(lost_units):Q", title="Units lost"),
                    color=_so_alt.Color("Cause:N", scale=_so_alt.Scale(
                        domain=["Stock-out", "Rationing"], range=["#57606a", "#bf8700"]),
                        legend=_so_alt.Legend(orient="top", title=None)),
                    tooltip=["month:N", "Cause:N",
                             _so_alt.Tooltip("sum(lost_units):Q", title="Units lost", format=",.0f")],
                ).properties(height=220), use_container_width=True)
            st.caption("The drops in the table below, counting only their days inside the period: "
                       "the bars add up to 'Units lost in period'.")

        # ── Drops: three tables, one drill-down ─────────────────────────────
        # A selection is remembered as the drop itself (product, marketplace, days), not as a
        # row number: filters re-sort the tables and a mark moves a drop between them.
        _so_sig = abs(hash((tuple(_so_mk), _so_lo_s, _so_hi_s, _so_causes_t, _so_minc,
                            tuple(_so_prod)))) % 10 ** 8
        _so_ver = st.session_state.get("so_ver", 0)
        _so_tver = st.session_state.setdefault("so_tver", {})

        def _so_id(e):
            return {"asin": str(e["asin"]).upper(), "mkt": e["marketplace"],
                    "start": e["start"], "end": e["end"]}

        def _so_pick(name, tkey, ikey):
            _v = st.session_state.get(tkey)
            try:
                _rows = list(_v["selection"]["rows"])
            except (KeyError, TypeError):
                _rows = list(getattr(getattr(_v, "selection", None), "rows", None) or [])
            _ids = st.session_state.get(ikey) or []
            if _rows and _rows[0] < len(_ids):
                st.session_state["so_sel"], st.session_state["so_sel_tbl"] = _ids[_rows[0]], name
                _tv = st.session_state.setdefault("so_tver", {})
                for _o in ("stock", "onhand", "unclear", "ignored"):   # clear the other tables'
                    if _o != name:                                    # highlighted row
                        _tv[_o] = _tv.get(_o, 0) + 1
            elif st.session_state.get("so_sel_tbl") == name:
                st.session_state["so_sel"] = None

        def _so_same(a, b):
            return (a is not None and b is not None and str(a["asin"]).upper() == str(b["asin"]).upper()
                    and a["marketplace"] == b["marketplace"] and a["start"] == b["start"])

        def _so_find(sel):
            if not sel:
                return None
            _c = [e for e in _so["events"] + _so.get("suppressed", [])
                  if str(e["asin"]).upper() == sel["asin"] and e["marketplace"] == sel["mkt"]
                  and e["start"] <= sel["end"] and sel["start"] <= e["end"]]
            _x = [e for e in _c if e["start"] == sel["start"]]
            return (_x or sorted(_c, key=lambda e: e["start"]) or [None])[0]

        def _so_drill(_e):
            _mkt_lbl = _SO_MKT.get(_e["marketplace"], _e["marketplace"])
            st.markdown(f"**{_e.get('name') or _e['asin']}** · {_e['asin']} · {_mkt_lbl} · "
                        f"{_e['start']} → {_e['end']}"
                        + (" (still going on)" if _e.get("ongoing") else "")
                        + f" · {_so_cause(_e)}, {_e['confidence']} confidence"
                        + (" · ignored: " + _e["suppressed_reason"] if _e.get("suppressed_reason") else ""))
            if st.button("Close", key="so_close"):
                st.session_state["so_sel"] = None
                st.session_state["so_ver"] = _so_ver + 1
                st.rerun()
            # Sold per day ±30 days around the drop vs expected on its days
            _d0 = (date.fromisoformat(_e["start"]) - timedelta(days=30)).isoformat()
            _d1 = min((date.fromisoformat(_e["end"]) + timedelta(days=30)).isoformat(), _so_data_to)
            _c = get_conn()
            try:
                _sold = pd.read_sql_query(
                    "SELECT substr(order_date,1,10) AS day, SUM(quantity) AS units "
                    "FROM orders WHERE UPPER(asin) = ? AND marketplace = ? "
                    "AND COALESCE(order_status,'') <> 'Cancelled' "
                    "AND substr(order_date,1,10) BETWEEN ? AND ? GROUP BY 1",
                    _c, params=(str(_e["asin"]).upper(), _e["marketplace"], _d0, _d1))
            finally:
                _c.close()
            _ser = (pd.DataFrame({"day": pd.date_range(_d0, _d1, freq="D").strftime("%Y-%m-%d")})
                    .merge(_sold, on="day", how="left").fillna({"units": 0}))
            _ser["What"] = "Sold"
            _exp = pd.DataFrame([{"day": d, "units": float(x), "What": "Expected"}
                                 for d, x, _a in _e.get("days_detail", []) if x is not None],
                                columns=["day", "units", "What"])
            _plot = pd.concat([_ser, _exp], ignore_index=True)
            _plot["day"] = pd.to_datetime(_plot["day"])
            _band = pd.DataFrame({"a": [pd.Timestamp(_e["start"])], "b": [pd.Timestamp(_e["end"])]})
            st.altair_chart(
                (_so_alt.Chart(_band).mark_rect(color="#d8dee4", opacity=0.6).encode(x="a:T", x2="b:T")
                 + _so_alt.Chart(_plot).mark_line(strokeWidth=2).encode(
                     x=_so_alt.X("day:T", title=None),
                     y=_so_alt.Y("units:Q", title="Units per day"),
                     color=_so_alt.Color("What:N", scale=_so_alt.Scale(
                         domain=["Sold", "Expected"], range=["#24292f", "#bf8700"]),
                         legend=_so_alt.Legend(orient="top", title=None)),
                     strokeDash=_so_alt.StrokeDash("What:N", scale=_so_alt.Scale(
                         domain=["Sold", "Expected"], range=[[1, 0], [5, 3]]), legend=None),
                     tooltip=[_so_alt.Tooltip("day:T", format="%d %b %Y"), "What:N",
                              _so_alt.Tooltip("units:Q", format=",.1f")]))
                .properties(height=220), use_container_width=True)
            st.caption(f"Shaded = the drop. Sold is shown to {_so_data_to} (the last complete day). "
                       "Expected = this product's usual share of its marketplace × what its peers "
                       "sold that day.")
            if _e.get("stock_days"):
                st.markdown("Stock on these days: " + _so_stock_days_text(_e["stock_days"]))
            _sr = _e.get("stock_reports") or []
            if isinstance(_sr, str):
                _sr = [_sr]
            if _sr:
                st.code("\n".join(str(x) for x in _sr), language=None)
            if _e.get("evidence"):
                st.caption(_e["evidence"])
            # The owner's verdict: overrides the detector on these days of this product + marketplace
            _ikey = "_".join((str(_e["asin"]).upper(), _e["marketplace"], _e["start"]))
            if _e.get("owner_mark"):
                _m1, _m2 = st.columns([3, 1])
                _m1.info("You marked these days **" + ("stock" if _e["owner_mark"] == "stock" else "not stock")
                         + "**: " + (f"counted as stock-caused ({_so_cause(_e)})"
                                     if _e["owner_mark"] == "stock" else "not counted as stock"))
                if _m2.button("Remove my mark", key=f"so_unmark_{_e.get('mark_id')}"):
                    _so_del_mark(_e["mark_id"])
                    st.session_state["so_ver"] = _so_ver + 1
                    st.rerun()
            else:
                _m1, _m2, _m3 = st.columns([1, 1, 2])
                _so_note = _m3.text_input("Note (optional)", key=f"so_note_{_ikey}",
                                          label_visibility="collapsed", placeholder="Note (optional)")
                for _col, _verdict, _lbl in ((_m1, "stock", "✔ It was stock"),
                                             (_m2, "not_stock", "✘ Not stock")):
                    if _col.button(_lbl, key=f"so_mark_{_verdict}_{_ikey}"):
                        _so_add_mark(_e["asin"], _e["marketplace"], _e["start"], _e["end"],
                                     _verdict, _so_note, open_end=bool(_e.get("ongoing")),
                                     detected=("stock" if _e.get("detected_cause", _e["cause"])
                                               in _SO_STOCK_CAUSES else "unknown"))
                        st.session_state["so_ver"] = _so_ver + 1
                        st.rerun()
                if _e.get("ongoing"):
                    st.caption("The drop is still going on: your mark also covers the days it adds, "
                               "as long as the detector still reads it the same way.")

        _so_sel_e = _so_find(st.session_state.get("so_sel"))

        def _so_table(name, evs, rows):
            """A selectable table of drops; the selected drop opens under the table that holds
            it now (a mark can move it from one table to another)."""
            _tkey = f"so_tbl_{name}_{_so_sig}_{_so_ver}_{_so_tver.get(name, 0)}"
            _ikey = f"so_ids_{name}"
            st.session_state[_ikey] = [_so_id(e) for e in evs]
            _df = pd.DataFrame(rows)
            st.dataframe(
                _df, use_container_width=True, hide_index=True, key=_tkey,
                on_select=_so_partial(_so_pick, name, _tkey, _ikey), selection_mode="single-row",
                column_config={
                    **{c: st.column_config.NumberColumn(format="%d")
                       for c in ("Expected", "Sold", "Lost", "In period") if c in _df.columns},
                    "Evidence": st.column_config.TextColumn(width="large"),
                })
            if any(_so_same(_so_sel_e, e) for e in evs):
                _so_drill(_so_sel_e)
            return _df

        def _so_row(e, extra=()):
            _r = {
                "Product":  str(e.get("name") or e["asin"])[:44],
                "ASIN":     e["asin"],
                "Mkt":      _SO_MKT.get(e["marketplace"], e["marketplace"]),
                "From":     e["start"], "To": e["end"], "Days": e["days"],
                "Expected": e["expected_units"], "Sold": e["actual_units"], "Lost": e["lost_units"],
            }
            if "period" in extra:
                _r["In period"] = round(_so_lost(e, _so_lo_s, _so_hi_s), 1)
            if "cause" in extra:
                _r["Cause"] = _so_cause(e)
            _r["Confidence"] = e["confidence"]
            if "why" in extra:
                _r["Why not stock"] = _SO_BASIS.get(e.get("drop_basis"), "—")
            _r["Owner"] = _OWNER.get(e.get("owner_mark"), "")
            if "now" in extra:
                _r["Now"] = "ongoing" if e.get("ongoing") else (e.get("recovery") or "")
            if "ignored" in extra:
                _r["Why ignored"] = e.get("suppressed_reason") or ""
            _r["Evidence"] = e.get("evidence") or ""
            return _r

        _so_unk = sorted([e for e in _so["events"] if e["cause"] == "unknown_drop"
                          and _so_keep(e) and _so_in_period(e)],
                         key=lambda e: -float(e["lost_units"]))
        _so_onhand = [e for e in _so_unk if e.get("drop_basis") in ("stock_on_hand", "owner")]
        _so_unclear = [e for e in _so_unk if e.get("drop_basis") not in ("stock_on_hand", "owner")]
        _so_sup = [e for e in _so.get("suppressed", []) if _so_keep(e) and _so_in_period(e)]

        st.markdown("##### Drops caused by stock")
        if st.session_state.get("so_sel") and _so_sel_e is None:
            st.caption("The drop you selected is no longer in the data (new orders or reports "
                       "re-cut it); select it again.")
            st.session_state["so_sel"] = None                 # said once
        elif _so_sel_e is not None and not any(_so_same(_so_sel_e, e) for e in
                                               _so_ev + _so_onhand + _so_unclear + _so_sup):
            st.caption(f"The drop you selected ({_so_sel_e.get('name') or _so_sel_e['asin']}, "
                       f"{_so_sel_e['start']} → {_so_sel_e['end']}) is hidden by the filters.")
        _so_clip = bool(_so_lo_s or _so_hi_s)
        if not _so_ev:
            st.caption("No stock-caused drops for these filters.")
        else:
            _so_ev.sort(key=lambda e: -_so_lost(e, _so_lo_s, _so_hi_s))
            _so_df = _so_table("stock", _so_ev, [_so_row(e, ("period", "cause", "now") if _so_clip
                                                          else ("cause", "now")) for e in _so_ev])
            st.download_button(
                "⬇️ Download these drops (CSV)", _so_df.to_csv(index=False).encode("utf-8"),
                "stock_drops.csv", "text/csv", key="so_dl")
            st.caption("Select a row to see its days and the stock reports around it, and to mark "
                       "whether it really was stock."
                       + (" Lost = the whole drop; In period = its days inside the period."
                          if _so_clip else ""))

        # ── Drops not attributed to stock, and drops ignored around a gifting day ─
        for _nm, _evs, _lbl, _why in (
                ("onhand", _so_onhand,
                 f"Drops not caused by stock ({len(_so_onhand)}) — stock on hand, or you marked "
                 "them ✘: check ads, price, listing, competition", True),
                ("unclear", _so_unclear,
                 f"Drops not attributed to stock ({len(_so_unclear)}) — stock not known on those "
                 "days, or unclear between reports", True)):
            with st.expander(_lbl, expanded=any(_so_same(_so_sel_e, e) for e in _evs)):
                if _evs:
                    _so_table(_nm, _evs, [_so_row(e, ("why",) if _why else ()) for e in _evs])
                    st.caption("Select a row to open it; ✔ It was stock counts it as a stock-out.")
                else:
                    st.caption("None for these filters.")
        with st.expander(f"Ignored drops around a gifting day ({len(_so_sup)})",
                         expanded=any(_so_same(_so_sel_e, e) for e in _so_sup)):
            if _so_sup:
                _so_table("ignored", _so_sup, [_so_row(e, ("cause", "ignored")) for e in _so_sup])
                st.caption("Sales usually fall right after a gifting day (and from the last "
                           "delivery day just before it), so these are not counted unless you "
                           "mark one ✔ It was stock.")
            else:
                st.caption("None for these filters.")

        # ── Your marks ────────────────────────────────────────────────────────
        _so_marks = _so_get_marks()
        if _so_marks:
            with st.expander(f"Your marks ({len(_so_marks)})"):
                for _mk in reversed(_so_marks):
                    _c1, _c2 = st.columns([6, 1])
                    _c1.markdown(
                        f"{_OWNER.get(_mk['verdict'], _mk['verdict'])} · "
                        f"{_so_names.get(str(_mk['asin']).upper(), _mk['asin'])} · {_mk['asin']} · "
                        f"{_SO_MKT.get(_mk['marketplace'], _mk['marketplace'])} · {_mk['date_from']} → "
                        f"{_mk['date_to']}" + (" and on, while that drop lasts" if _mk.get("open_end") else "")
                        + (f" · _{_mk['note']}_" if _mk.get("note") else ""))
                    if _c2.button("Remove", key=f"so_unmark_list_{_mk['id']}"):
                        _so_del_mark(_mk["id"])
                        st.session_state["so_ver"] = _so_ver + 1
                        st.rerun()

        # ── Limitations ──────────────────────────────────────────────────────
        _so_c = get_conn()
        try:
            _so_rep = _so_c.execute(
                "SELECT COUNT(DISTINCT snapshot_date), MIN(snapshot_date) FROM inventory_snapshots "
                "WHERE location IN ('FBA_US','FBA_CA','FBA_UK')").fetchone()
        finally:
            _so_c.close()
        st.info(
            "**How to read this page.** "
            f"Stock is known from {(_so_rep[0] or 0):,} FBA report dates"
            + (f" since {_so_short_date(_so_rep[1])} {str(_so_rep[1])[:4]}" if _so_rep[1] else "")
            + "; between reports it is reconstructed (a floor counted down from one report, a "
            "ceiling counted back from the next), so when a restock landed in between its day is "
            "unknown and those stock-outs are *medium*. Drops more than 3 weeks before the first "
            "report are judged from sales alone and are at most *medium* (unless a note says it ran "
            "out, or you mark it). Canada rows that copy US stock (Remote Fulfillment) are treated "
            "as selling from US stock. Lost units are gross: some buyers took a sibling product "
            "instead. Rationing = sales fell partway while stock was short (*high* with a price "
            "rise or an ads-off note, *low* with neither), or a price rise with no stock data "
            "(*low*); a *low* one may be chance. Drops right after a gifting day (22 Dec – 7 Jan; from 3 days "
            "before to 6 days after Valentine's, Mother's, Father's and Grandparents Day) are "
            "ignored unless stock was shown out or sales fell below 30% of normal. Your ✔/✘ marks "
            "override the detector on the days you mark, for that product and marketplace; a mark "
            "on a drop still going on also covers the days it adds. Daily stock from the Amazon "
            "Inventory Ledger would give every stock-out an exact day."
        )


# ══════════════════════════════════════════════════════════════════════════════
# TAB — OCCASIONS (Occasion Runway)
# ══════════════════════════════════════════════════════════════════════════════
if _page == "occasions":
    from db.occasions import build_occasion_runway, stock_now, _REGION_FLAG, OCCASIONS
    from db.cashflow_module import amazon_basis, NOT_FOR_AMAZON
    from db.stockouts import SEASON_CUTOFF as _OC_SEASON_CUTOFF

    _oc1, _oc2, _oc3 = st.columns(3)
    with _oc1:
        _oc_lead = st.number_input(
            "Factory + freight lead time (days)", min_value=20, max_value=180,
            value=130, step=5, key="oc_lead",
            help="Production + ocean freight + check-in. Sets the 'order by' date.",
        )
    with _oc2:
        _oc_horizon = st.number_input(
            "Look ahead (days)", min_value=60, max_value=400, value=365, step=30,
            key="oc_horizon",
            help="A full year shows every occasion — urgency comes from the "
                 "'order by' date, not how far away the occasion is.",
        )
    with _oc3:
        _oc_lookback = st.number_input(
            "Sales rate window (days)", min_value=14, max_value=90, value=30, step=7,
            key="oc_lookback", help="Days of recent orders used to estimate sell-through.",
        )

    # Stock = what the Cash forecast counts (each location's latest report, not
    # the single latest upload date), so the two screens agree. A failure shows.
    from db.cashflow_module import get_inventory_value_basis
    from db.inventory import LOCATIONS as _OC_LOCS
    _oc_conn = get_conn()
    try:
        _oc_basis = get_inventory_value_basis(_oc_conn)
    except Exception as _oc_err:
        _oc_basis = None
        st.error(f"📦 Stock could not be read, so the runway can't be computed: {_oc_err}")
    finally:
        _oc_conn.close()

    def _oc_d(iso):
        return date.fromisoformat(iso).strftime("%-d %b %Y")

    def _oc_lbl(loc):
        return _OC_LOCS.get(loc, {}).get("label", loc)

    # No FBA / AWD / 3PL report at all: nothing to anchor stock to — say so
    # instead of showing every product as running out today.
    _oc_ready = bool(_oc_basis and _oc_basis.get("snapshot_date"))
    if _oc_basis and not _oc_ready:
        st.info("📦 The runway needs at least one FBA, AWD or 3PL inventory report to date the "
                "stock by (manual WH China / Production entries alone are not used). Upload one "
                f"in {_nav_where('stock-upload')}.")
    # The reports' stock brought up to today: sales since each report come off
    _oc_now = stock_now(amazon_basis(_oc_basis), int(_oc_lookback)) if _oc_ready else None
    _runway = (build_occasion_runway(int(_oc_lead), int(_oc_horizon), int(_oc_lookback),
                                     basis=_oc_basis, now=_oc_now) if _oc_ready else [])
    _oc_has_drafts = bool(_oc_now and any(_oc_now["drafts"].values()))
    _OC_MKT = {"amazon.com": "US", "amazon.ca": "Canada", "amazon.co.uk": "UK"}

    def _oc_mkts(by_mkt, of=None):
        """'17 Dec 2026' when every marketplace (of `of`, default all) shares
        the day, else 'US 17 Dec 2026, …' naming any with none."""
        of = sorted(of if of is not None else by_mkt)
        if set(by_mkt) == set(of) and len(set(by_mkt.values())) == 1:
            return _oc_d(next(iter(by_mkt.values())))
        return ", ".join([f"{_OC_MKT.get(m, m)} {_oc_d(by_mkt[m])}" for m in of if m in by_mkt]
                         + [f"none for {_OC_MKT.get(m, m)}" for m in of if m not in by_mkt])

    def _oc_and(xs):
        xs = list(xs)
        return xs[0] if len(xs) == 1 else ", ".join(xs[:-1]) + " and " + xs[-1]

    if _oc_ready:
        _oc_manual = ("WH_CN", "PRODUCTION")
        _oc_by_day = {}
        for _l, _d in sorted(_oc_basis["location_dates"].items()):
            if _l not in _oc_manual and _l not in NOT_FOR_AMAZON:
                _oc_by_day.setdefault(_d, []).append(_oc_lbl(_l))
        _oc_dates = "; ".join(f"{', '.join(v)} of {_oc_d(k)}"
                              for k, v in sorted(_oc_by_day.items(), reverse=True))
        _oc_man = [_oc_lbl(_l) for _l in _oc_basis["location_dates"] if _l in _oc_manual]
        st.caption(
            "**On hand** = the inventory reports the Cash forecast counts "
            f"({_oc_dates}" + (f"; manual entries: {', '.join(_oc_man)}" if _oc_man else "")
            + ("; not Walmart WFS stock, which doesn't sell on Amazon"
               if any(_l in NOT_FOR_AMAZON for _l in _oc_basis["location_dates"]) else "")
            + ")"
            + (f", less what was ordered from each report's day on "
               f"({_oc_mkts(_oc_now['starts'])}"
               + (f"; Canada orders of products that repeat US stock from the US report's "
                  f"day, {_oc_d(_oc_now['ca_from_us'])}"
                  if _oc_now.get("ca_from_us")
                  and _oc_now["ca_from_us"] != _oc_now["starts"].get("amazon.ca") else "")
               + (f"; orders imported to "
                  f"{_oc_mkts({_m: _d for _m, _d in _oc_now['imported_to'].items() if _m in _oc_now['starts']}, _oc_now['starts'])}"
                  if _oc_now["imported_to"] else "; no orders imported")
               + ("; the days after that are estimated at the recent pace"
                  if _oc_now["est_days"] and _oc_now["imported_to"] else "")
               + ")" if _oc_now["starts"] else "")
            + ". "
            + ("Sales on " + ", ".join(_OC_MKT.get(_m, _m) for _m in _oc_now["left_out"])
               + " are not taken off: the FBA report they sell from is not counted"
               + (" (except Canada orders of products that repeat US stock — they ship from "
                  "FBA US)" if "amazon.ca" in _oc_now["left_out"] and _oc_now.get("ca_from_us")
                  else "")
               + (", nor Canada orders of products that repeat US stock (they ship from FBA US)"
                  if "amazon.com" in _oc_now["left_out"] and _oc_basis.get("ca_copies")
                  and "amazon.ca" not in _oc_now["left_out"] else "")
               + ". " if _oc_now["left_out"] else "")
            + ("**Incoming** = draft shipments and shipments on the way (marked shipped, not "
               "in the destination's report yet); they count toward cover, but have no arrival "
               "date — 🚚 marks products whose stock on hand runs out before the occasion "
               "unless the incoming stock lands by 'Incoming needed by'. "
               if _oc_has_drafts else "")
            + (f"Canada rows that repeat US stock (Remote Fulfillment, "
               f"{_oc_basis['narf']['units']:,} units) are counted once. "
               if _oc_basis["narf"]["units"] else "")
            + " ".join(
                f"{_oc_lbl(_pa['location'])} is read at its {_oc_d(_pa['date'])} report (not the "
                f"newer {_oc_d(_pa['newer'])} one), in step with {_oc_lbl(_pa['with'])}."
                for _pa in _oc_basis.get("pairs_aligned", []))
        )
        for _st in _oc_basis["stale"]:
            if _st["location"] == "WH_CN":
                _how = (f"Upload a fresh China warehouse CSV in {_nav_where('stock-upload')}, "
                        "listing every ASIN still shown there (0 for any no longer in the "
                        "warehouse).")
            elif _st["location"] == "PRODUCTION":
                _how = f"Update it in {_nav_where('production-stock')}."
            else:
                _how = (f"Upload a fresh report — best on the same day as the others — in "
                        f"{_nav_where('stock-upload')}.")
            _one = _st.get("products", 0) == 1
            st.warning(
                f"🕰️ Not counted: **{_oc_lbl(_st['location'])}** — "
                + ((f"its entry from {_oc_d(_st['date'])}" if _one else
                    f"entries for {_st.get('products', 0):,} products from "
                    f"{_oc_d(_st['date'])} or earlier") if _st.get("manual")
                   else f"its last report is from {_oc_d(_st['date'])}")
                + f" ({_st['units']:,} units), more than a week before the "
                + ("" if _st.get("manual") else "other ")
                + f"inventory reports ({_oc_d(_oc_basis['snapshot_date'])}). Stock that moved "
                f"or sold since would be counted twice, so "
                + ("they are" if _st.get("manual") and not _one else "it is")
                + f" left out. {_how}"
            )
        _oc_age = (date.today() - date.fromisoformat(_oc_basis["snapshot_date"])).days
        if _oc_age > 14:
            st.info(
                f"📦 The inventory reports are from {_oc_d(_oc_basis['snapshot_date'])}, "
                f"{_oc_age} days ago. Sales since then are taken off, but goods shipped or "
                "received since then are not added (draft and on-the-way shipments aside). "
                "Upload fresh "
                f"reports in {_nav_where('stock-upload')}."
            )
        # Orders more than two days behind: the days since are estimated, and
        # that marketplace's share of Sales/day is measured before them
        _oc_lag = sorted(
            (_m, _oc_now["imported_to"][_m])
            for _m in list(_oc_now["starts"])
            + (["amazon.ca"] if _oc_now.get("ca_from_us") and "amazon.ca" not in _oc_now["starts"]
               else [])
            if _m in _oc_now["imported_to"]
            and (date.today() - date.fromisoformat(_oc_now["imported_to"][_m])).days > 2)
        if _oc_lag or _oc_now["no_orders"]:
            st.warning(
                "📥 " + "; ".join(filter(None, [
                    ("Orders are imported only to " + _oc_and(
                        f"{_oc_d(_d)} for {_OC_MKT.get(_m, _m)}" for _m, _d in _oc_lag)
                     + f": the days since are estimated at the pace of the {int(_oc_lookback)} "
                       "days before") if _oc_lag else "",
                    ("No orders are imported for "
                     + _oc_and(_OC_MKT.get(_m, _m) for _m in _oc_now["no_orders"])
                     + ", so none of " + ("its" if len(_oc_now["no_orders"]) == 1 else "their")
                     + " sales are taken off or counted in Sales/day")
                    if _oc_now["no_orders"] else "",
                ]))
                + f". Import fresh orders in {_nav_where('units-sold')} → Import."
            )
        for _pg in _oc_basis.get("pair_gaps", []):
            st.warning(
                f"📅 {_oc_lbl(_pg['to'])} ({_oc_d(_pg['to_date'])}) and "
                f"{_oc_lbl(_pg['from'])} ({_oc_d(_pg['from_date'])}) are read from reports "
                f"more than two days apart: stock that moved from {_oc_lbl(_pg['from'])} to "
                f"{_oc_lbl(_pg['to'])} in between is counted twice or not at all. Upload "
                f"both on the same day."
            )
        for _dr in _oc_basis["incoming"]:
            _dkind = "Draft shipment" if _dr["kind"] == "draft" else "Shipment on the way"
            if _dr["status"] == "partial":
                st.warning(
                    f"🚚 {_dkind} **{_dr['name']}** counts in full, but "
                    f"{_dr['matched_pct']:.0f}% of its units already show as new stock in the "
                    f"reports — "
                    + ("if that part was sent, edit the draft down to what is still to come"
                       if _dr["kind"] == "draft" else "if it is in, mark it received")
                    + f" in {_nav_where('shipments')}.")
            elif _dr["status"] == "unclear":
                st.warning(
                    f"🚚 {_dkind} **{_dr['name']}** counts in full, but the "
                    f"{_oc_lbl(_dr['seen'][0])} report of {_oc_d(_dr['seen'][1])} lists inbound "
                    f"of these products covering {min(_dr['matched_pct'], 100):.0f}% of it; that "
                    f"can be an earlier shipment — "
                    + ("if this one was sent, mark it shipped" if _dr["kind"] == "draft"
                       else "if this one is in, mark it received")
                    + f" in {_nav_where('shipments')}.")
            elif _dr["status"] == "arrived" and _dr["kind"] == "draft":
                st.warning(
                    f"🚚 Draft shipment **{_dr['name']}** already showed as inbound in the "
                    f"{_oc_lbl(_dr['seen'][0])} report of {_oc_d(_dr['seen'][1])}, so the reports "
                    f"hold it and it is not counted again. Mark it shipped in "
                    f"{_nav_where('shipments')}.")

    if not _oc_ready:
        pass
    elif not _runway:
        st.info("No upcoming occasions in the look-ahead window, or no product data yet.")
    else:
        _OS = {
            "overdue": ("🔴 Order-by date passed", "#cf222e"),
            "soon":    ("🟠 Order soon", "#9a6700"),
            "ok":      ("🟢 On track", "#1a7f37"),
        }
        # Top strip: occasions needing a reorder decision
        _act = [o for o in _runway if o["order_status"] in ("overdue", "soon") and o["items"]]
        if _act:
            st.markdown("##### ⏰ Reorder decisions due")
            for o in _act:
                _lbl, _clr = _OS[o["order_status"]]
                _flags = " ".join(_REGION_FLAG.get(r, r) for r in o["regions"])
                st.markdown(
                    f"<div style='border-left:4px solid {_clr};padding:6px 12px;margin:5px 0;"
                    f"background:#fafbfc;'>"
                    f"<b>{_lbl}</b> &nbsp;·&nbsp; <b>{o['label']}</b> {_flags} "
                    f"&nbsp;—&nbsp; {o['date']} ({o['days_away']}d away)<br>"
                    f"<span style='font-size:0.85rem;color:#444;'>Order by <b>{o['order_by']}</b> "
                    f"({o['days_to_order']}d) &nbsp;·&nbsp; "
                    f"Of {len(o['items'])} products tied to this occasion: "
                    f"<span style='color:#cf222e;'>{o['n_short']} will run short</span>"
                    + (f", {o['n_unless_drafts']} more unless incoming stock lands in time"
                       if o["n_unless_drafts"] else "")
                    + "</span></div>",
                    unsafe_allow_html=True,
                )
            st.divider()

        # Units lost to stock-outs around the same occasion last year: last
        # year's sales of a product that ran out understate what it can sell.
        _oc_so = _so_get()
        _oc_so_by = {}
        for _ev in (_so_events(_oc_so) if _oc_so else []):
            _oc_so_by.setdefault((str(_ev["asin"]).upper(), _ev["marketplace"]), []).append(_ev)

        if _oc_so is None and st.session_state.get("_so_error"):
            st.caption("⚠️ 'Lost last year' is not shown: the stock-out detector could not run "
                       f"(see {_nav_where('stock-outs')}).")

        def _oc_lost_ly(asin, occ):
            """Units lost to stock (out or short) in the 30 days before this occasion last
            year — to 21 Dec for Christmas, after which orders don't arrive in time — in the
            US / CA / UK marketplaces that hold it. None when nothing was lost."""
            _tot = 0.0
            _y = date.fromisoformat(occ["date"]).year - 1
            for _mk, _reg in _SO_MKT.items():
                if _reg not in occ["regions"]:
                    continue
                try:
                    _d = OCCASIONS[occ["occasion"]][1](_y, _reg)
                except Exception:
                    _d = None
                if not _d:
                    continue
                _hi = _d - timedelta(days=1)
                if occ["occasion"] == "christmas":
                    _hi = min(_hi, date(_y, *_OC_SEASON_CUTOFF))
                _lo = _hi - timedelta(days=29)
                for _ev in _oc_so_by.get((str(asin).upper(), _mk), []):
                    _tot += _so_lost(_ev, _lo.isoformat(), _hi.isoformat())
            return round(_tot) if _tot >= 0.5 else None

        # Full per-occasion detail
        for o in _runway:
            _lbl, _clr = _OS[o["order_status"]]
            _flags = " ".join(_REGION_FLAG.get(r, r) for r in o["regions"])
            _hdr = (f"{o['label']} {_flags} — {o['date']} · {o['days_away']}d away "
                    f"· {_lbl} (order by {o['order_by']})")
            with st.expander(_hdr, expanded=(o["order_status"] == "overdue" and o["n_short"] > 0)):
                if not o["items"]:
                    st.caption("No live products tagged to this occasion.")
                    continue
                _rows = []
                _oc_ly_on = _oc_so is not None and any(r in o["regions"] for r in _SO_MKT.values())
                _ly = {it["asin"]: _oc_lost_ly(it["asin"], o) for it in o["items"]} if _oc_ly_on else {}
                for it in o["items"]:
                    _rows.append({
                        "":          ("🔴" if it["short_for_occasion"] else
                                      "🚚" if it["short_unless_drafts"] else ""),
                        "Product":   it["name"][:42] if it["name"] else it["asin"],
                        "ASIN":      it["asin"],
                        "On hand":   it["onhand"],
                        **({"Incoming": it["drafts"]} if _oc_has_drafts else {}),
                        "Sales/day": it["daily"],
                        "Days cover": it["cover_days"],
                        "Runs out":  it["stockout_date"] or "—",
                        **({"Incoming needed by": it["drafts_needed_by"] or "—"}
                           if _oc_has_drafts else {}),
                        **({"Lost last year": _ly.get(it["asin"])} if _oc_ly_on else {}),
                    })
                st.dataframe(
                    pd.DataFrame(_rows), use_container_width=True, hide_index=True,
                    column_config={
                        "":           st.column_config.TextColumn(width=36),
                        "On hand":    st.column_config.NumberColumn(format="%d"),
                        "Incoming":   st.column_config.NumberColumn(format="%d"),
                        "Sales/day":  st.column_config.NumberColumn(format="%.2f"),
                        "Days cover": st.column_config.NumberColumn(format="%d"),
                        "Lost last year": st.column_config.NumberColumn(
                            format="%d",
                            help="Units this product could not sell because stock ran out or was "
                                 "short, in the 30 days before this occasion last year (to 21 Dec "
                                 "for Christmas), in the US / CA / UK marketplaces that hold it — "
                                 "an estimate, before buyers who took a sibling instead. Add it to "
                                 "last year's units around this occasion when sizing the order: it "
                                 "is not in Sales/day or Runs out. Details: Inventory › Stock-outs."),
                    },
                )
                st.caption(
                    f"🔴 = out now, or projected to sell out before {o['date']} at current pace"
                    + (" (incoming included)" if _oc_has_drafts else "")
                    + (f"; 🚚 = sells out before {o['date']} unless the incoming stock lands by "
                       f"'Incoming needed by'" if o["n_unless_drafts"] else "")
                    + (". Products with nothing on hand show no cover: their recent Sales/day "
                       "reflects the stockout"
                       if any(it["onhand"] == 0 and it["drafts"] for it in o["items"]) else "")
                    + (f". The order-by date was **{o['order_by']}** (lead {int(_oc_lead)}d): a "
                       f"reorder placed now lands around "
                       f"{(date.today() + timedelta(days=int(_oc_lead))).isoformat()}, after the "
                       f"occasion — only "
                       + ("stock on hand, incoming shipments or faster freight" if _oc_has_drafts
                          else "stock on hand or faster freight") + " can cover it."
                       if o["order_status"] == "overdue" else
                       f". Reorder by **{o['order_by']}** (lead {int(_oc_lead)}d) to land in time.")
                )

# ══════════════════════════════════════════════════════════════════════════════
# TAB — INVENTORY
# ══════════════════════════════════════════════════════════════════════════════
# Stock pages share this block (and its imports); Exchange rates lives here too
# because it was carved out of the stock upload page.
if _page in ("stock", "stock-upload", "production-stock", "fx-rates"):
    # ── STOCK OVERVIEW ───────────────────────────────────────────────────────
    if _page == "stock":
        # get_inventory_overview expects {asin: unit cost}: the app-wide one
        # (Value $ below is priced from it too)
        _cost_map_inv = get_unified_unit_cost_map()
        _avg_sales    = get_avg_daily_sales(days=30)
        # The Cash forecast's basis: its shipments on the way to SPM / FBA CA
        # show in those columns (no report lists them yet), and its figures
        # explain how Value $ here differs from its stock value.
        _ob, _ways = None, {}
        try:
            from db.cashflow_module import (get_inventory_value_basis as _ovb,
                                            way_columns as _way_cols)
            _bc = get_conn()
            try:
                _ob = _ovb(_bc)
            finally:
                _bc.close()
            _ways = _way_cols(_ob)
        except Exception:
            pass
        _overview     = get_inventory_overview(
            _cost_map_inv, _avg_sales,
            on_the_way={_wl: _w["by_asin"] for _wl, _w in _ways.items()})

        # ── Compare to Sold form ─────────────────────────────────────────────
        st.markdown("#### 📊 Compare to Sold")
        _MARKETPLACES = ["amazon.com", "amazon.ca", "amazon.co.uk", "walmart.com"]
        _cs1, _cs2, _cs3, _cs4 = st.columns([2, 2, 2, 4])
        with _cs1:
            _sold_mkt = st.selectbox(
                "Marketplace", _MARKETPLACES, key="ovv_sold_mkt",
                label_visibility="visible",
            )
        with _cs2:
            _sold_start = st.date_input(
                "Start date",
                value=date.today().replace(day=1),
                key="ovv_sold_start",
            )
        with _cs3:
            _sold_end = st.date_input(
                "End date",
                value=date.today(),
                key="ovv_sold_end",
            )
        with _cs4:
            st.markdown("<div style='margin-top:28px'>", unsafe_allow_html=True)
            _show_sold = st.checkbox("Show Sold column", value=True, key="ovv_show_sold")
            st.markdown("</div>", unsafe_allow_html=True)

        if _overview.empty:
            st.info("No inventory data yet — upload a stock report from each warehouse.")
            st.page_link(_NAV_BY_ID["stock-upload"], label="Upload stock reports",
                         icon=":material/upload_file:")
        else:
            # ── Ready to ship + per-draft-shipment columns ────────────────────
            _shp_data = get_overview_shipment_data()

            # Production / draft shipments of products with no ASIN yet (new
            # products): their own rows, keyed by SKU, priced by their BOM.
            _no_asin = _shp_data.get("no_asin", {})
            _new_keys = [k for k in _no_asin if k not in set(_overview["asin"].astype(str))]
            if _new_keys:
                _add = pd.DataFrame({"asin": _new_keys,
                                     "title": [f"{_no_asin[k]} — no ASIN yet"
                                               for k in _new_keys]})
                _overview = pd.concat([_overview, _add], ignore_index=True)
                _zero = [c for c in list(LOCATIONS) + ["total_available", "value_usd", "narf_ca"]
                         if c in _overview.columns]
                _overview[_zero] = _overview[_zero].fillna(0)

            _STS_COL = "Ready to ship"
            _overview[_STS_COL] = (
                _overview["asin"].map(_shp_data["stock_to_ship"]).fillna(0).astype(int)
            )

            _shipment_cols: list[str] = []
            for _shp in _shp_data["shipments"]:
                _sc = _shp["name"]
                _overview[_sc] = (
                    _overview["asin"].map(_shp["units"]).fillna(0).astype(int)
                )
                _shipment_cols.append(_sc)

            # ── Region grouping ───────────────────────────────────────────────
            # Map shipment destination to a region code.
            # Destination is now always one of US / UK / CA / China.
            # Keep fuzzy fallback for any legacy free-text values.
            def _dest_region(dest: str) -> str:
                d = (dest or "").strip()
                if d in ("US", "UK", "CA", "China"):
                    return d
                dl = d.lower()
                if any(x in dl for x in ["uk", "gb", "europe", "eu", "amazon.co.uk",
                                          "amazon.de", "amazon.fr", "amazon.it",
                                          "amazon.es", "amazon.nl", "amazon.se", "amazon.pl"]):
                    return "UK"
                if any(x in dl for x in ["ca", "canada", "amazon.ca"]):
                    return "CA"
                if any(x in dl for x in ["china", "cn", "wh_cn", "awd cn"]):
                    return "China"
                return "US"

            # Build region → [col_name] mapping
            _REGION_BASE: dict[str, list[str]] = {
                "US": [],
                "CA": [],
                "UK": [],
                "China": [],
            }
            for _loc, _meta in LOCATIONS.items():
                if _loc == "PRODUCTION":
                    continue
                if _loc not in _overview.columns:
                    continue
                _col_label = _meta["label"]
                if _loc in ("FBA_US", "AWD_US", "WFS_US"):
                    _REGION_BASE["US"].append(_col_label)
                elif _loc in ("FBA_CA",):
                    _REGION_BASE["CA"].append(_col_label)
                elif _loc in ("FBA_UK", "3PL_UK"):
                    _REGION_BASE["UK"].append(_col_label)
                elif _loc in ("AWD_CN", "WH_CN"):
                    _REGION_BASE["China"].append(_col_label)

            # Assign shipment columns to regions by destination
            for _shp in _shp_data["shipments"]:
                _rg = _dest_region(_shp["destination"])
                if _rg in _REGION_BASE:
                    _REGION_BASE[_rg].append(_shp["name"])
                else:
                    _REGION_BASE["US"].append(_shp["name"])  # safe default

            _REGION_LABELS = {
                "US":    "🇺🇸 US",
                "CA":    "🇨🇦 CA",
                "UK":    "🇬🇧 UK",
                "China": "🏭 China",
            }

            # ── Region toggle checkboxes ──────────────────────────────────────
            st.markdown(
                "<p style='font-size:0.8rem;color:#888;margin-bottom:2px;'>"
                "☑ Toggle regions included in <strong>Total</strong> &amp; <strong>Value $</strong> "
                "(unchecked columns are hidden)</p>",
                unsafe_allow_html=True,
            )
            _sts_checked = st.checkbox(_STS_COL, value=True, key="ovv_tog_sts",
                                       help="Unallocated production units ready to ship")

            _reg_cols_ui = st.columns(len(_REGION_BASE))
            _active_regions: set[str] = set()
            for _ri, (_rcode, _rcols) in enumerate(_REGION_BASE.items()):
                with _reg_cols_ui[_ri]:
                    _rlabel = _REGION_LABELS[_rcode]
                    _col_hint = ", ".join(_rcols) if _rcols else "—"
                    _checked  = st.checkbox(
                        _rlabel,
                        value=bool(_rcols),          # off by default if no columns
                        disabled=not _rcols,
                        key=f"ovv_tog_reg_{_rcode}",
                        help=f"Columns: {_col_hint}",
                    )
                    if _checked:
                        _active_regions.add(_rcode)

            # Expand active regions → active individual columns
            _active_cols: list[str] = []
            if _sts_checked:
                _active_cols.append(_STS_COL)
            for _rcode, _rcols in _REGION_BASE.items():
                if _rcode in _active_regions:
                    _active_cols.extend(_rcols)

            # All columns to show in the table (active only)
            _display_cols = ["asin", "title"]
            _counting_cols = []
            for _loc, _meta in LOCATIONS.items():
                if _loc == "PRODUCTION":
                    continue
                _col_label = _meta["label"]
                if _loc in _overview.columns:
                    _overview[_col_label] = _overview[_loc].fillna(0).astype(int)
                if _col_label in _active_cols:
                    _display_cols.append(_col_label)
                    _counting_cols.append(_col_label)
            if _sts_checked:
                _display_cols.append(_STS_COL)
                _counting_cols.append(_STS_COL)
            for _sc in _shipment_cols:
                if _sc in _active_cols:
                    _display_cols.append(_sc)
                    _counting_cols.append(_sc)

            # ── Total + Value based on active (checked) cols ──────────────────
            _avail_active = [c for c in _active_cols if c in _overview.columns]
            _overview["Total"] = (
                _overview[_avail_active].fillna(0).sum(axis=1).astype(int)
                if _avail_active else 0
            )

            # Image column
            _asin_img_map  = get_asin_image_map()
            _overview["Image"] = _overview["asin"].str.upper().map(_asin_img_map).fillna("")

            # Value $: app-wide unified per-ASIN cost (BOM + product-cost override +
            # Sellerboard fallback). Same map the Cash Flow inventory value uses,
            # so both views price stock identically.
            _unit_cost_map = dict(get_unified_unit_cost_map())
            if _no_asin:
                from db.productions import get_sku_unit_cost_map as _sku_cost
                _sku_costs = _sku_cost()
                for _k in _no_asin:
                    _unit_cost_map.setdefault(str(_k).upper(), _sku_costs.get(str(_k).upper(), 0))
            _overview["Value $"] = (
                _overview["asin"].str.upper().map(_unit_cost_map).fillna(0)
                * _overview["Total"]
            ).round(0).astype(int)

            # ── Sold column ───────────────────────────────────────────────────
            if _show_sold:
                _sold_map = get_sold_units(
                    _sold_mkt,
                    str(_sold_start),
                    str(_sold_end),
                )
                _overview["Sold"] = (
                    _overview["asin"].str.upper().map(
                        {k.upper(): v for k, v in _sold_map.items()}
                    ).fillna(0).astype(int)
                )

            # ── Held by Amazon (FBA: in research + unsellable) ────────────────
            # Not sellable stock: shown beside Total, never added to it or to
            # Value $. Known only for FBA reports imported with per-SKU detail
            # (blank = unknown), and shown only when something is held.
            _HELD_COL = "Held by Amazon"
            _held_locs = [_l for _l in FBA_LOCATIONS
                          if LOCATIONS[_l]["label"] in _active_cols
                          and _overview.get(f"held_{_l.lower()}") is not None
                          and _overview[f"held_{_l.lower()}"].notna().any()]
            _held_cols = []
            if _held_locs:
                _overview[_HELD_COL] = _overview[
                    [f"held_{_l.lower()}" for _l in _held_locs]].sum(axis=1, min_count=1)
                if (_overview[_HELD_COL].fillna(0) > 0).any():
                    _held_cols = [_HELD_COL]

            # Only show active (checked) cols + always-visible cols
            _sold_cols = (["Sold"] if _show_sold and "Sold" in _overview.columns else [])
            _show_cols = (["Image", "asin", "title"]
                          + [c for c in _active_cols if c in _overview.columns]
                          + ["Total"]
                          + _held_cols
                          + _sold_cols
                          + ["Value $"])

            # Order: products with production waiting (Ready to ship, when
            # ticked) first, then those with stock in the ticked columns, then
            # the rest — each group in its usual order.
            _rank = pd.Series(2, index=_overview.index)
            _rank[_overview["Total"] > 0] = 1
            if _sts_checked and _STS_COL in _overview.columns:
                _rank[_overview[_STS_COL] > 0] = 0
            _overview = _overview.iloc[_rank.to_numpy().argsort(kind="stable")]

            # ── Totals row ────────────────────────────────────────────────────
            _skip     = {"ASIN", "Title", "asin", "title"}
            _num_cols = [c for c in _show_cols
                         if c not in _skip and pd.api.types.is_numeric_dtype(_overview[c])]
            _total_row = {c: "" for c in _show_cols}
            for _id_col in ("asin", "ASIN"):
                if _id_col in _total_row:
                    _total_row[_id_col] = "TOTAL"
            for c in _num_cols:
                _total_row[c] = int(_overview[c].fillna(0).sum())
            _display_df = pd.concat(
                [_overview[_show_cols], pd.DataFrame([_total_row])],
                ignore_index=True
            )

            def _color_total_row(row):
                if row.get("ASIN") == "TOTAL" or row.get("asin") == "TOTAL":
                    return ["background-color:#f0f0f0;font-weight:700"] * len(row)
                try:
                    sold  = float(row.get("Sold",  0) or 0)
                    total = float(row.get("Total", 0) or 0)
                    if sold > total:
                        return ["background-color:#ffe0e0;color:#b00000;font-weight:600"] * len(row)
                except (TypeError, ValueError):
                    pass
                return [""] * len(row)

            # Remote Fulfillment: Canada rows that repeat US stock are left out
            # of FBA CA (get_inventory_overview) — say so where FBA CA shows.
            _narf_n = int((_overview.get("narf_ca", pd.Series(dtype=int)) > 0).sum())
            if _narf_n and LOCATIONS["FBA_CA"]["label"] in _active_cols:
                _narf_u = int(_overview["narf_ca"].sum())
                st.caption(
                    f"🔁 FBA CA: {_narf_n:,} product{'s' if _narf_n != 1 else ''} "
                    f"({_narf_u:,} units) repeat{'' if _narf_n != 1 else 's'} the FBA US stock in "
                    f"the Canada report — Remote Fulfillment, Canada sells "
                    f"{'them' if _narf_n != 1 else 'it'} from US stock. Those are the US units, so "
                    f"they show 0 under FBA CA and count once, under FBA US, in Total and Value $.")
            if LOCATIONS["FBA_CA"]["label"] in _active_cols:
                from db.cashflow_module import ca_report_without_us as _ca_alone
                _cc = get_conn()
                _ca_day = _ca_alone(_cc)
                _cc.close()
                if _ca_day:
                    st.warning(_ca_alone_text(_ca_day))

            if _sts_checked and _STS_COL in _overview.columns:
                _rts_rows = _overview[_overview[_STS_COL] > 0]
                if len(_rts_rows):
                    _rts_val = float((_rts_rows["asin"].str.upper().map(_unit_cost_map).fillna(0)
                                      * _rts_rows[_STS_COL]).sum())
                    st.caption(
                        f"🏭 **Ready to ship: {int(_rts_rows[_STS_COL].sum()):,} units "
                        f"(${_rts_val:,.0f}) in {len(_rts_rows)} "
                        f"product{'s' if len(_rts_rows) != 1 else ''}** — the first rows of the "
                        f"table: production in {_nav_where('productions')} not yet in a "
                        f"shipment.")
            _new_shown = [k for k in _new_keys if (_overview.loc[_overview["asin"] == k, "Total"] > 0).any()]
            if _new_shown:
                st.caption(
                    f"🆕 {len(_new_shown)} product{'s' if len(_new_shown) != 1 else ''} with no "
                    f"ASIN yet show by SKU ({', '.join(_new_shown)}): only production and draft "
                    f"shipments hold them, priced at their BOM cost. Add the ASIN in "
                    f"{_nav_where('products')} to count them everywhere (Cash forecast, Occasion "
                    f"planner).")

            # Shipments on the way shown in a location's column (way_columns)
            for _wl, _w in _ways.items():
                _wlab = LOCATIONS[_wl]["label"]
                if _wlab not in _active_cols or not _w["entries"]:
                    continue
                _wit = "it" if len(_w["entries"]) == 1 else "them"
                st.caption(
                    f"🚢 {_wlab} includes {', '.join(_e['name'] for _e in _w['entries'])} "
                    f"({_w['units']:,} units, ${_w['value']:,.0f}): marked shipped, not in the "
                    f"{_wlab} report yet — "
                    + (f"the SPM report lists no inbound. Once SPM has {_wit}, upload a fresh "
                       f"SPM report and mark {_wit} received in {_nav_where('shipments')}."
                       if _wl == "3PL_UK" else
                       f"FBA CA lists a shipment as inbound only after Canadian customs. Then "
                       f"the Cash forecast counts {_wit} through the FBA CA report, and {_wit} "
                       f"leave{'s' if _wit == 'it' else ''} this column (it shows FBA available, "
                       f"not inbound) until Amazon receives {_wit}."))

            # Not the Cash forecast's stock value: say how the two differ, with
            # the amounts (the Cash forecast's figures, from its basis).
            if _ob and _ob.get("snapshot_date"):
                _ov_d = lambda iso: date.fromisoformat(iso).strftime("%-d %b %Y")
                _ob_start = round(_ob["onhand_value"] + _ob["incoming_value"])
                _ob_fba_ib = round(sum(_ob["by_location_parts"].get(_l, {}).get("inbound", 0)
                                       for _l in FBA_LOCATIONS))
                # On the way, split as the Cash forecast shows it (its parts add
                # up to its start); those shown above in a column count here too.
                _ob_way_all = ((_ob_start - round(_ob["onhand_value"]) - round(_ob["draft_value"]))
                               if _ob["transit_value"] else 0)
                _ob_way_here = round(sum(_w["value"] for _wl, _w in _ways.items()
                                         if LOCATIONS[_wl]["label"] in _active_cols))
                _ob_way = _ob_way_all - _ob_way_here if _ob_way_all - _ob_way_here > 1 else 0
                _diffs = []
                _not_here = (([f"FBA inbound (${_ob_fba_ib:,})"] if _ob_fba_ib else [])
                             + ([f"shipments on the way (${_ob_way:,}"
                                 + (", besides those shown in a column" if _ob_way_here else "")
                                 + ")"] if _ob_way else []))
                if _not_here:
                    _diffs.append(" and ".join(_not_here)
                                  + (" counts" if len(_not_here) == 1 and _ob_fba_ib else " count")
                                  + " there, not here")
                _stale_here = 0.0
                for _st in _ob["stale"]:
                    _sl = LOCATIONS.get(_st["location"], {}).get("label", _st["location"])
                    if _sl not in _active_cols:
                        continue
                    _age = (date.fromisoformat(_ob["snapshot_date"])
                            - date.fromisoformat(_st["date"])).days
                    _stale_here += _st["value"]
                    _diffs.append(
                        f"{_sl} is read here at its {'entries' if _st.get('manual') else 'report'} "
                        f"of {_ov_d(_st['date'])}, {_age} days before the other reports — there "
                        f"it is left out (${_st['value']:,.0f}): its stock may have moved or sold "
                        f"since, so here it may also show where it went")
                _rts_v = 0
                if _sts_checked and _STS_COL in _overview.columns:
                    _rts_v = round(float((_overview["asin"].str.upper().map(_unit_cost_map)
                                          .fillna(0) * _overview[_STS_COL]).sum()))
                    if _rts_v:
                        _diffs.append(
                            f"Ready to ship (${_rts_v:,}) counts here; there, production counts "
                            f"once it is entered as a draft shipment or in "
                            f"{_nav_where('production-stock')}")
                # A draft whose goods already show as AWD / SPM stock: here its
                # column and that report's column both hold them.
                _twice = 0.0
                for _e in _ob["incoming"]:
                    if (_e["kind"] == "draft" and _e["status"] == "arrived" and _e.get("seen")
                            and _e["seen"][0] in ("AWD_US", "AWD_CN", "3PL_UK", "WFS_US")
                            and _e["name"] in _active_cols
                            and LOCATIONS[_e["seen"][0]]["label"] in _active_cols):
                        _twice += _e["value"]
                        _diffs.append(
                            f"draft {_e['name']} (${_e['value']:,.0f}) already shows in the "
                            f"{LOCATIONS[_e['seen'][0]]['label']} report: there it counts once, "
                            f"here twice (its column and the report)")
                _prod_v = round(_ob["by_location"].get("PRODUCTION", 0))
                if _prod_v:
                    _diffs.append(f"production stock entered by hand (${_prod_v:,}) counts "
                                  f"there, not here")
                for _pa in _ob.get("pairs_aligned", []):
                    _diffs.append(
                        f"{LOCATIONS.get(_pa['location'], {}).get('label', _pa['location'])} is "
                        f"read there at its {_ov_d(_pa['date'])} report, here at its newer "
                        f"{_ov_d(_pa['newer'])} one")
                if not _sts_checked or any(_c and _r not in _active_regions
                                           for _r, _c in _REGION_BASE.items()):
                    _diffs.append("unticked regions are not in Value $ here")
                else:
                    # Whatever the items above don't explain
                    _here_f = float((_overview["asin"].str.upper().map(_unit_cost_map).fillna(0)
                                     * _overview["Total"]).sum())
                    _rest = round(_here_f - (_ob_start - _ob_fba_ib - _ob_way - _prod_v
                                             + _stale_here + _rts_v + _twice))
                    if abs(_rest) >= 5:
                        _diffs.append(f"other differences: {'+' if _rest > 0 else '−'}"
                                      f"${abs(_rest):,} here")
                st.caption(
                    f"📦 **Value $ here: ${int(_overview['Value $'].sum()):,} — not the stock value "
                    f"of the {_nav_where('cash-forecast')} (${_ob_start:,}, reports of "
                    f"{_ov_d(_ob['snapshot_date'])}).** This table shows stock per product: "
                    + "; ".join(_diffs) + ("." if _diffs else "the two are built the same way."))

            # Units Amazon is searching for, worth a case if they linger
            _research_alerts = [a for a in get_inventory_alerts(_overview)
                                if a["level"] == "research"]
            if _research_alerts:
                st.warning("  \n".join(f"**{a['title']}** ({a['asin']}): {a['msg']}"
                                        for a in _research_alerts))

            _ovv_col_cfg = {
                "Image":   st.column_config.ImageColumn("", width=55),
                "asin":    st.column_config.TextColumn("ASIN", width=115),
                "title":   st.column_config.TextColumn("Product", width=200),
                "Value $": st.column_config.NumberColumn(format="$%d"),
            }
            for _wl, _w in _ways.items():
                _wlab = LOCATIONS[_wl]["label"]
                if _wlab in _active_cols and _w["entries"]:
                    _ovv_col_cfg[_wlab] = st.column_config.NumberColumn(
                        help=f"The {_wlab} report's stock, plus shipments on the way that it "
                             f"can't list yet: " + ", ".join(_e["name"] for _e in _w["entries"])
                             + ".")
            if _held_cols:
                _ovv_col_cfg[_HELD_COL] = st.column_config.NumberColumn(
                    format="%d",
                    help="Units Amazon is researching (misplaced) or holds as unsellable at "
                         + ", ".join(LOCATIONS[_l]["label"] for _l in _held_locs)
                         + ". Not counted in Total or Value $. Blank = not known "
                           "(report imported before this was recorded, or without those columns).")
            _styler = _display_df.style.apply(_color_total_row, axis=1)
            st.dataframe(_styler, use_container_width=True, hide_index=True,
                         column_config=_ovv_col_cfg)

    # ── UPLOAD DATA ───────────────────────────────────────────────────────────
    if _page == "stock-upload":
        _snap_date_upload = str(st.date_input("Snapshot date", value=date.today(), key="inv_snap_date"))
        st.divider()

        # FBA uploads
        st.markdown("### 🏭 FBA Reports")
        st.markdown(f"<p style='font-size:0.83rem;color:{T['text_secondary']};'>Download from Seller Central → Reports → Fulfillment → Manage FBA Inventory.</p>", unsafe_allow_html=True)
        _fba_c1, _fba_c2, _fba_c3 = st.columns(3)
        for _col, _loc, _label in [(_fba_c1, "FBA_US", "🇺🇸 FBA United States"),
                                    (_fba_c2, "FBA_CA", "🇨🇦 FBA Canada"),
                                    (_fba_c3, "FBA_UK", "🇬🇧 FBA United Kingdom")]:
            with _col:
                _f = st.file_uploader(_label, type=["csv", "txt"], key=f"fba_{_loc}")
                if _loc == "FBA_CA":
                    st.caption(f"Note: {_CA_CUSTOMS_NOTE}.")
                if _f and st.button(f"Import {_label}", key=f"btn_fba_{_loc}"):
                    _n, _w = import_fba_csv(_f, _loc, _snap_date_upload)
                    if _n:
                        _held = get_snapshot_held_units(_loc, _snap_date_upload)
                        st.success(f"✅ {_n} ASINs imported from {_held['sku_rows']} SKU rows.")
                        # None = the report had no such column (a warning says so)
                        _held_parts = (
                            ([f"{_held['researching']} units in research (misplaced)"]
                             if _held["researching"] is not None else [])
                            + ([f"{_held['unsellable']} unsellable"]
                               if _held["unsellable"] is not None else []))
                        if _held_parts:
                            st.caption("Held by Amazon in this report: " + ", ".join(_held_parts)
                                       + " — not counted as stock.")
                    else:
                        st.success(f"✅ {_n} ASINs imported.")
                    for w in _w: st.warning(w)
                    if _n and _loc == "FBA_CA":
                        from db.cashflow_module import (ca_report_without_us as _ca_alone,
                                                        get_inventory_value_basis as _ca_basis)
                        _cc = get_conn()
                        try:
                            _ca_day = _ca_alone(_cc)
                            try:
                                _ca_inc = [_e for _e in _ca_basis(_cc)["incoming"]
                                           if _e["kind"] == "in_transit"
                                           and _e["status"] != "arrived"
                                           and (_e["destination"] or "").strip().upper() == "CA"]
                            except Exception:
                                _ca_inc = []
                        finally:
                            _cc.close()
                        if _ca_day == _snap_date_upload:
                            st.info(_ca_alone_text(_ca_day))
                        _ca_way = [_e["name"] for _e in _ca_inc if _e["status"] != "partial"]
                        _ca_part = [f"{_e['name']} ({_e['matched_pct']:.0f}%)" for _e in _ca_inc
                                    if _e["status"] == "partial"]
                        _cit = "it" if len(_ca_way) == 1 else "them"
                        if _ca_way:
                            st.info(f"🇨🇦 No new inbound in this report for {', '.join(_ca_way)}: "
                                    f"the Cash forecast counts {_cit} as on the way. Note: "
                                    f"{_CA_CUSTOMS_NOTE}. If FBA CA already received {_cit} "
                                    f"(straight to available, between two uploads), mark {_cit} "
                                    f"received in {_nav_where('shipments')}, or "
                                    f"{'it counts' if _cit == 'it' else 'they count'} twice.")
                        if _ca_part:
                            st.info(f"🇨🇦 Partly in this report as new inbound: "
                                    f"{', '.join(_ca_part)}. The Cash forecast still adds the "
                                    f"whole shipment until most of it shows, so that part counts "
                                    f"twice for now — mark it received once FBA CA has it.")

        st.divider()

        # AWD upload
        st.markdown("### 📦 AWD Report")
        st.markdown(f"<p style='font-size:0.83rem;color:{T['text_secondary']};'>Download from Amazon Warehousing & Distribution console. Auto-splits US vs CN.</p>", unsafe_allow_html=True)
        _awd_f = st.file_uploader("AWD Inventory Report", type=["csv", "txt", "xlsx"], key="awd_upload")
        if _awd_f and st.button("Import AWD", key="btn_awd"):
            _n, _w = import_awd_csv(_awd_f, _snap_date_upload)
            st.success(f"✅ {_n} location-rows imported.")
            for w in _w: st.warning(w)

        st.divider()

        # SPM / 3PL UK upload
        st.markdown("### 🏢 3PL UK — SPM")
        st.markdown(f"<p style='font-size:0.83rem;color:{T['text_secondary']};'>Upload the stock report as SPM sends it (Excel .xls / .xlt — Client, SKU, Name, StockLevel — or a CSV / .xlsx export). SKUs are mapped to ASINs below. The report lists no inbound: a shipment to SPM shows only once it is in stock.</p>", unsafe_allow_html=True)

        # Show the result of the previous import (survives the post-import rerun)
        _spm_msg = st.session_state.pop("_spm_import_msg", None)
        if _spm_msg is not None:
            if _spm_msg["n"]:
                st.success(f"✅ {_spm_msg['n']} SKUs imported into 3PL UK.")
            for _w in _spm_msg["w"]:
                st.warning(_w)
            if _spm_msg["unmapped"]:
                st.warning(f"⚠️ {len(_spm_msg['unmapped'])} SKUs not mapped to ASINs: "
                           + ", ".join(_spm_msg["unmapped"]))
                st.info("Map them in the **SKU → ASIN Mapping** section below, then re-import.")
            if not _spm_msg["n"] and not _spm_msg["w"] and not _spm_msg["unmapped"]:
                st.warning("No rows imported — check the CSV has **SKU** and **OnHand** columns with data rows.")
        _spm_f = st.file_uploader("SPM Stock Report", type=["xls", "xlt", "xlsx", "csv", "txt"],
                                  key="spm_upload",
                                  help="The stock report as SPM sends it (Excel: Client, SKU, "
                                       "Name, StockLevel), or a CSV export.")

        # Pre-filled template: SPM's exact columns + the latest recorded on-hand,
        # so the user can edit current values and re-upload.
        try:
            _spm_tconn = get_conn()
            _spm_q = (
                "SELECT sku, title, units_available, units_inbound FROM {t} "
                "WHERE location='3PL_UK' AND snapshot_date=("
                "  SELECT MAX(snapshot_date) FROM inventory_snapshots WHERE location='3PL_UK') "
                "AND sku IS NOT NULL AND TRIM(sku)!='' ORDER BY sku")
            # That report's own per-SKU rows when it has them (SKUs sharing an
            # ASIN are summed in inventory_snapshots), else the per-ASIN rows.
            _spm_latest = (
                _spm_tconn.execute(_spm_q.format(t="inventory_snapshot_skus")).fetchall()
                or _spm_tconn.execute(_spm_q.format(t="inventory_snapshots")).fetchall())
            _spm_tconn.close()
            _spm_tmpl = [{"SKU": r["sku"], "Name": r["title"] or "",
                          "OnHand": int(r["units_available"] or 0),
                          "InTransit": int(r["units_inbound"] or 0), "OnOrder": 0}
                         for r in _spm_latest] or [{"SKU": "", "Name": "", "OnHand": 0, "InTransit": 0, "OnOrder": 0}]
            _spm_tmpl_csv = pd.DataFrame(
                _spm_tmpl, columns=["SKU", "Name", "OnHand", "InTransit", "OnOrder"]
            ).to_csv(index=False)
            st.download_button(
                "⬇️ Download SPM template (current stock)",
                data=_spm_tmpl_csv,
                file_name=f"spm_stock_template_{date.today()}.csv",
                mime="text/csv",
                key="spm_tmpl_dl",
                help="SPM format (SKU, Name, OnHand, InTransit, OnOrder), pre-filled "
                     "with the latest recorded SPM stock. Edit the quantities and re-upload.",
            )
        except Exception as _spm_te:
            st.caption(f"Template unavailable: {_spm_te}")
        if _spm_f and st.button("Import SPM", key="btn_spm"):
            _n, _w, _unmapped = import_spm_csv(_spm_f, _snap_date_upload)
            st.session_state["_spm_import_msg"] = {"n": _n, "w": list(_w), "unmapped": list(_unmapped)}
            st.rerun()

        # SKU → ASIN mapping
        with st.expander("🔗 SKU → ASIN Mapping (for SPM and Walmart)"):
            _conn_map = get_conn()
            _map_df = pd.read_sql_query("SELECT sku, asin, title FROM sku_asin_map WHERE source != 'FBA_US' OR source IS NULL ORDER BY sku", _conn_map)
            _conn_map.close()
            if not _map_df.empty:
                st.dataframe(_map_df, use_container_width=True, hide_index=True)
            st.markdown("**Add / update mapping:**")
            _mc1, _mc2 = st.columns(2)
            with _mc1:
                _map_sku = st.text_input("SPM SKU", placeholder="GIFFTED_032")
            with _mc2:
                _map_asin = st.text_input("ASIN", placeholder="B0XXXXXXXX")
            if st.button("💾 Save Mapping"):
                if _map_sku and _map_asin:
                    save_sku_mapping(_map_sku.strip(), _map_asin.strip().upper())
                    st.success(f"✅ {_map_sku} → {_map_asin}")
                    st.rerun()

        st.divider()

        # Walmart WFS upload
        st.markdown("### 🛒 Walmart WFS")
        st.markdown(f"<p style='font-size:0.83rem;color:{T['text_secondary']};'>Upload Walmart's "
                    f"inventory report as Walmart gives it (Seller Center › WFS › Inventory, "
                    f".xlsx or CSV). SKUs map to ASINs by the catalog. Walmart sales aren't "
                    f"imported, so this stock is counted as the report shows it until the next "
                    f"upload.</p>", unsafe_allow_html=True)
        _wfs_msg = st.session_state.pop("_wfs_import_msg", None)
        if _wfs_msg is not None:
            if _wfs_msg["n"]:
                st.success(f"✅ {_wfs_msg['n']} SKUs imported into WFS US.")
            for _w in _wfs_msg["w"]:
                st.warning(_w)
            if _wfs_msg["unmapped"]:
                st.warning(f"⚠️ {len(_wfs_msg['unmapped'])} SKUs not in the catalog: "
                           + ", ".join(_wfs_msg["unmapped"])
                           + f". Add them in {_nav_where('products')} (or map them in "
                             f"'SKU → ASIN Mapping' above, under SPM), "
                             f"then re-import.")
        _wfs_f = st.file_uploader("Walmart WFS inventory report", type=["xlsx", "csv", "txt"],
                                  key="wfs_upload")
        if _wfs_f and st.button("Import WFS", key="btn_wfs"):
            _n, _w, _unmapped = import_wfs_report(_wfs_f, _snap_date_upload)
            st.session_state["_wfs_import_msg"] = {"n": _n, "w": list(_w),
                                                   "unmapped": list(_unmapped)}
            st.rerun()

        st.divider()

        # WH CN upload
        st.markdown("### 🇨🇳 China Warehouse (WH_CN)")
        _wh_dl_data = "asin,units,title\nB0XXXXXXXX,100,My Product Name\n"
        st.download_button("⬇️ Download template", data=_wh_dl_data,
                           file_name="wh_cn_template.csv", mime="text/csv")
        _whcn_f = st.file_uploader("WH_CN CSV (asin, units)", type=["csv"], key="whcn_upload")
        if _whcn_f and st.button("Import WH_CN", key="btn_whcn"):
            _n, _w = import_whcn_csv(_whcn_f, _snap_date_upload)
            st.success(f"✅ {_n} rows imported.")
            for w in _w: st.warning(w)


    # ── EXCHANGE RATES (Finance › Exchange rates) ─────────────────────────────
    if _page == "fx-rates":
        from db.fx import Rates as _FxR, MONTHS as _FX_MONTHS, refresh as _fx_refresh
        _fxc = get_conn()
        _fxr = _FxR(_fxc)
        st.markdown(
            f"<p style='font-size:0.83rem;color:{T['text_secondary']};'>"
            f"Every screen converts with the same rates: the <b>monthly average of the ECB "
            f"reference rate</b> for the month the amount belongs to (fetched automatically "
            f"from the ECB via frankfurter.dev, refreshed every few hours; the current month "
            f"uses its average so far, future months the latest). The ad break-even uses the "
            f"latest month. The table further down is only a fallback for a currency the ECB "
            f"doesn't quote.</p>",
            unsafe_allow_html=True,
        )
        _fx_ccys = [c for c in ("CAD", "GBP", "EUR", "AUD", "SEK", "PLN", "MXN") if c in _fxr._months]
        if _fx_ccys:
            _fx_rows = []
            for _fy, _fm in sorted({k for c in _fx_ccys for k in _fxr._months[c]}, reverse=True)[:14]:
                _fx_rows.append({"Month": f"{_fy}-{_fm:02d}", **{
                    f"{c} (USD per 1)": _fxr.monthly.get((c, _fy, _fm)) for c in _fx_ccys}})
            st.dataframe(pd.DataFrame(_fx_rows), hide_index=True, use_container_width=True,
                         column_config={k: st.column_config.NumberColumn(format="%.4f")
                                        for k in _fx_rows[0] if k != "Month"})
        else:
            st.warning("No ECB rates stored yet — screens use the fallback table below until "
                       "the first fetch succeeds.")
        if st.button("🔄 Refresh ECB rates now", key="btn_fx_refresh"):
            with st.spinner("Fetching ECB rates…"):
                _fx_res = _fx_refresh(_fxc)
            if _fx_res["error"]:
                st.error(f"Couldn't fetch rates: {_fx_res['error']}")
            else:
                st.success(f"Updated {len(_fx_res['months'])} month(s).")
                st.rerun()
        _fxc.close()
        st.markdown(
            f"<p style='font-size:0.83rem;color:{T['text_secondary']};'>"
            f"<b>Fallback rates</b> (local currency units per 1 USD) — used only for a "
            f"currency with no ECB rate.</p>",
            unsafe_allow_html=True,
        )
        _fx_df = get_fx_rates_df()
        if not _fx_df.empty:
            _fx_edited = st.data_editor(
                _fx_df,
                use_container_width=True,
                hide_index=True,
                disabled=["marketplace", "updated_at"],
                column_config={
                    "marketplace": st.column_config.TextColumn("Marketplace"),
                    "rate":        st.column_config.NumberColumn("Rate (local / USD)", format="%.4f", min_value=0.0001),
                    "note":        st.column_config.TextColumn("Note"),
                    "updated_at":  st.column_config.TextColumn("Updated"),
                },
                key="fx_rates_editor",
            )
            if st.button("💾 Save FX Rates", key="btn_save_fx"):
                for _, _fx_row in _fx_edited.iterrows():
                    save_fx_rate(
                        _fx_row["marketplace"],
                        float(_fx_row["rate"] or 1.0),
                        str(_fx_row.get("note") or ""),
                    )
                st.success("✅ FX rates saved.")
                st.rerun()

    # ── MANUAL ENTRY ──────────────────────────────────────────────────────────
    if _page == "production-stock":

        # Production entry
        st.markdown("### 🏗️ Production (unallocated)")
        _prod_inv = get_latest_inventory()
        _prod_inv = _prod_inv[_prod_inv["location"] == "PRODUCTION"] if not _prod_inv.empty else pd.DataFrame()

        if not _prod_inv.empty:
            st.dataframe(_prod_inv[["asin", "title", "units_available", "snapshot_date"]].rename(
                columns={"units_available": "Units", "snapshot_date": "Last updated"}
            ), use_container_width=True, hide_index=True)

        with st.form("production_form"):
            _pr1, _pr2, _pr3 = st.columns([2, 1, 1])
            with _pr1:
                _prod_asin = st.text_input("ASIN", placeholder="B0XXXXXXXX")
            with _pr2:
                _prod_units = st.number_input("Units in production", min_value=0, step=1)
            with _pr3:
                _prod_date = st.date_input("As of date", value=date.today(), key="prod_date")
            if st.form_submit_button("💾 Save", type="primary"):
                if _prod_asin.strip():
                    upsert_manual_inventory(_prod_asin.strip().upper(), "PRODUCTION",
                                            int(_prod_units), str(_prod_date))
                    st.success("✅ Saved.")
                    st.rerun()
                else:
                    st.warning("Enter an ASIN.")

# ══════════════════════════════════════════════════════════════════════════════
# TAB — SUPPLIERS
# ══════════════════════════════════════════════════════════════════════════════
if _page == "suppliers":

    _sup_list = get_suppliers()

    # ── Editable Suppliers table (fixed-key pattern — no scroll reset) ───────────
    _SEST = "sup_state"
    _SEK  = "sup_ed"   # fixed editor key; never rotated between edits
    _sup_categories = ["mugs", "socks", "silicon", "other"]
    _sup_types      = ["Direct Manufacturer", "Agent / Intermediary"]

    if _SEST not in st.session_state:
        st.session_state[_SEST] = [
            {
                "_id":      s["id"],
                "Select":   False,
                "Name":     s.get("name") or "",
                "Category": s.get("category") or "",
                "Type":     "Direct Manufacturer" if s.get("is_manufacturer") else "Agent / Intermediary",
                "Contact":  s.get("contact_person") or "",
                "Email":    s.get("email") or "",
                "Tel":      s.get("tel") or "",
                "Address":  s.get("address") or "",
                "Notes":    s.get("notes") or "",
            }
            for s in _sup_list
        ]

    @st.fragment
    def _sup_editor_fragment():
        _df_rows = [{k: v for k, v in r.items() if k != "_id"}
                    for r in st.session_state[_SEST]]
        _SCHEMA_SUP = {
            "Select": pd.Series(dtype=bool), "Name": pd.Series(dtype=str),
            "Category": pd.Series(dtype=str), "Type": pd.Series(dtype=str),
            "Contact": pd.Series(dtype=str), "Email": pd.Series(dtype=str),
            "Tel": pd.Series(dtype=str), "Address": pd.Series(dtype=str),
            "Notes": pd.Series(dtype=str),
        }
        full_df = pd.DataFrame(_df_rows) if _df_rows else pd.DataFrame(_SCHEMA_SUP)

        st.data_editor(
            full_df,
            use_container_width=True,
            num_rows="dynamic",
            key=_SEK,
            hide_index=True,
            height=400,
            column_config={
                "Select":   st.column_config.CheckboxColumn("✔", default=False, width=50),
                "Name":     st.column_config.TextColumn("Name", width=180),
                "Category": st.column_config.SelectboxColumn("Category", options=_sup_categories, width=110),
                "Type":     st.column_config.SelectboxColumn("Type", options=_sup_types, width=190),
                "Contact":  st.column_config.TextColumn("Contact", width=140),
                "Email":    st.column_config.TextColumn("Email", width=180),
                "Tel":      st.column_config.TextColumn("Tel", width=120),
                "Address":  st.column_config.TextColumn("Address", width=200),
                "Notes":    st.column_config.TextColumn("Notes", width=180),
            },
        )

        # Compute effective state (base + current editor diffs) for button logic
        _diffs        = st.session_state.get(_SEK, {})
        _edit_map     = {int(k): v for k, v in (_diffs.get("edited_rows") or {}).items()}
        _deleted_base = set(_diffs.get("deleted_rows") or [])
        _added        = _diffs.get("added_rows") or []

        def _eff_sup_rows():
            _out = []
            for _i, _r in enumerate(st.session_state[_SEST]):
                if _i in _deleted_base:
                    continue
                _merged = dict(_r)
                if _i in _edit_map:
                    _merged.update(_edit_map[_i])
                _out.append(_merged)
            for _a in _added:
                _out.append({
                    "_id": None, "Select": bool(_a.get("Select", False)),
                    "Name":     str(_a.get("Name") or "").strip(),
                    "Category": str(_a.get("Category") or ""),
                    "Type":     str(_a.get("Type") or "Agent / Intermediary"),
                    "Contact":  str(_a.get("Contact") or ""),
                    "Email":    str(_a.get("Email") or ""),
                    "Tel":      str(_a.get("Tel") or ""),
                    "Address":  str(_a.get("Address") or ""),
                    "Notes":    str(_a.get("Notes") or ""),
                })
            return _out

        _selected = [r for r in _eff_sup_rows() if r.get("Select")]
        _sb1, _sb2, _ = st.columns([2, 2, 6])

        with _sb1:
            if st.button("💾 Save All", type="primary", key="sup_save_all"):
                try:
                    _rows_to_save = _eff_sup_rows()
                    _orig_ids = {r["_id"] for r in _rows_to_save if r.get("_id")}
                    _db_ids   = {s["id"] for s in get_suppliers()}
                    for _did in (_db_ids - _orig_ids):
                        delete_supplier(_did)
                    for _r in _rows_to_save:
                        if not str(_r.get("Name") or "").strip():
                            continue
                        upsert_supplier(
                            name=_r["Name"].strip(),
                            category=_r["Category"] or "other",
                            is_manufacturer=1 if _r["Type"] == "Direct Manufacturer" else 0,
                            notes=_r["Notes"].strip() or None,
                            address=_r["Address"].strip() or None,
                            contact_person=_r["Contact"].strip() or None,
                            email=_r["Email"].strip() or None,
                            tel=_r["Tel"].strip() or None,
                            supplier_id=_r.get("_id"),
                        )
                    st.session_state.pop(_SEST, None)
                    st.session_state.pop(_SEK, None)
                    st.success("✅ All suppliers saved.")
                    st.rerun()
                except Exception as _e:
                    st.error(f"Save failed: {_e}")

        with _sb2:
            if st.button("🗑️ Delete selected", disabled=(not _selected), key="sup_delete_sel"):
                _sel_ids = {r["_id"] for r in _selected if r.get("_id")}
                for _did in _sel_ids:
                    delete_supplier(_did)
                st.session_state.pop(_SEST, None)
                st.session_state.pop(_SEK, None)
                st.rerun()

    _sup_editor_fragment()

# ══════════════════════════════════════════════════════════════════════════════
# TAB — ITEMS
# ══════════════════════════════════════════════════════════════════════════════
if _page == "components":

    _item_list = get_items()
    _sup_list_for_items = get_suppliers()

    with st.expander("📥 Import / Export Components CSV"):
        # ── Supplier reference ─────────────────────────────────────────────────
        if _sup_list_for_items:
            st.markdown("**✅ Valid supplier names** — copy exactly into your CSV:")
            for _s in _sup_list_for_items:
                st.code(_s["name"], language=None)
            # Also offer as a downloadable reference CSV
            _sup_ref_df = pd.DataFrame(
                [{"supplier_name": s["name"], "category": s["category"],
                  "type": "Direct Manufacturer" if s["is_manufacturer"] else "Agent / Intermediary"}
                 for s in _sup_list_for_items]
            )
            _sup_ref_buf = io.StringIO()
            _sup_ref_df.to_csv(_sup_ref_buf, index=False)
            st.download_button(
                "⬇️ Download suppliers reference CSV",
                data=_sup_ref_buf.getvalue(),
                file_name="suppliers_reference.csv",
                mime="text/csv",
            )
            st.divider()

        # ── Download current components ────────────────────────────────────────
        _ITEMS_COLS = [
            "part_id", "name", "supplier_name", "manufacturer_cost",
            "service_cost", "net_weight_grams", "hst_code_na", "hst_code_uk",
            "currency", "notes",
        ]
        if _item_list:
            _items_export_df = pd.DataFrame(_item_list).reindex(columns=_ITEMS_COLS).fillna("")
        else:
            _items_export_df = pd.DataFrame(columns=_ITEMS_COLS)
        _items_csv_buf = io.StringIO()
        _items_export_df.to_csv(_items_csv_buf, index=False)
        st.download_button(
            "⬇️ Download existing components as CSV",
            data=_items_csv_buf.getvalue(),
            file_name="components_export.csv",
            mime="text/csv",
            use_container_width=True,
        )
        st.markdown(
            "**Upload columns:** `part_id`\\*, `name`\\*, `supplier_name`, "
            "`manufacturer_cost`, `service_cost`, `net_weight_grams`, "
            "`hst_code_na`, `hst_code_uk`, `currency`, `notes`"
        )
        # ── Upload ────────────────────────────────────────────────────────────
        # Key is incremented after import so the widget resets and doesn't
        # re-trigger the import on the next rerun (avoids infinite loop).
        _items_csv = st.file_uploader(
            "Upload Components CSV", type=["csv"],
            key=f"items_import_csv_{st.session_state['items_import_key']}",
        )
        if _items_csv:
            _imp_n, _imp_warns = import_items_csv(_items_csv)
            st.session_state["items_import_result"] = (_imp_n, _imp_warns)
            st.session_state["items_import_key"] += 1  # resets the uploader
            st.session_state.pop("item_state", None)     # table shows the imported data
            st.session_state.pop("item_ed", None)        # (Save All would undo it otherwise)
            st.rerun()
        if st.session_state["items_import_result"] is not None:
            _imp_n, _imp_warns = st.session_state["items_import_result"]
            st.session_state["items_import_result"] = None
            if _imp_warns:
                for w in _imp_warns:
                    st.warning(w)
            st.success(f"✅ {_imp_n} components imported.")

    # ── Editable Items table (fixed-key pattern — no scroll reset) ───────────────
    _IEST = "item_state"   # session_state key: list of row dicts (includes _id)
    _IEK  = "item_ed"      # fixed editor key; never rotated between edits

    def _isf(v, d=0.0):
        try:
            return float(v) if v is not None and not (isinstance(v, float) and pd.isna(v)) else d
        except (TypeError, ValueError):
            return d

    _item_currencies  = ["USD", "GBP", "EUR", "CAD", "AUD"]
    _sup_name_opts    = ["—"] + [s["name"] for s in _sup_list_for_items]
    _sup_ids_by_name  = {s["name"]: s["id"] for s in _sup_list_for_items}

    if _IEST not in st.session_state:
        st.session_state[_IEST] = [
            {
                "_id":         i["id"],
                "Select":      False,
                "Part ID":     i.get("part_id") or "",
                "Name":        i.get("name") or "",
                "Supplier":    i.get("supplier_name") or "—",
                "Mfg ($)":     float(i.get("manufacturer_cost") or 0),
                "Svc ($)":     float(i.get("service_cost") or 0),
                "Weight (g)":  float(i.get("net_weight_grams") or 0),
                "HS (NA)":     i.get("hst_code_na") or "",
                "HS (UK)":     i.get("hst_code_uk") or "",
                "Currency":    i.get("currency") or "USD",
                "Notes":       i.get("notes") or "",
            }
            for i in _item_list
        ]

    @st.fragment
    def _item_editor_fragment():
        _df_rows = []
        for _r in st.session_state[_IEST]:
            _row = {k: v for k, v in _r.items() if k != "_id"}
            _row["Total ($)"] = round(
                float(_row.get("Mfg ($)") or 0) + float(_row.get("Svc ($)") or 0), 2
            )
            _df_rows.append(_row)
        _SCHEMA_ITEM = {
            "Select": pd.Series(dtype=bool),
            "Part ID": pd.Series(dtype=str), "Name": pd.Series(dtype=str),
            "Supplier": pd.Series(dtype=str),
            "Mfg ($)": pd.Series(dtype=float), "Svc ($)": pd.Series(dtype=float),
            "Total ($)": pd.Series(dtype=float),
            "Weight (g)": pd.Series(dtype=float),
            "HS (NA)": pd.Series(dtype=str), "HS (UK)": pd.Series(dtype=str),
            "Currency": pd.Series(dtype=str), "Notes": pd.Series(dtype=str),
        }
        full_df = pd.DataFrame(_df_rows) if _df_rows else pd.DataFrame(_SCHEMA_ITEM)

        st.data_editor(
            full_df,
            use_container_width=True,
            num_rows="dynamic",
            key=_IEK,
            hide_index=True,
            height=740,
            disabled=["Total ($)"],
            column_config={
                "Select":     st.column_config.CheckboxColumn("✔", default=False, width=50),
                "Part ID":    st.column_config.TextColumn("Part ID", width=110),
                "Name":       st.column_config.TextColumn("Name", width=220),
                "Supplier":   st.column_config.SelectboxColumn("Supplier", options=_sup_name_opts, width=160),
                "Mfg ($)":    st.column_config.NumberColumn("Mfg ($)", format="$%.2f", min_value=0.0, width=90),
                "Svc ($)":    st.column_config.NumberColumn("Svc ($)", format="$%.2f", min_value=0.0, width=90),
                "Total ($)":  st.column_config.NumberColumn("Total ($)", format="$%.2f", width=95),
                "Weight (g)": st.column_config.NumberColumn("Weight (g)", format="%.1f", min_value=0.0, width=95),
                "HS (NA)":    st.column_config.TextColumn("HS (NA)", width=100),
                "HS (UK)":    st.column_config.TextColumn("HS (UK)", width=100),
                "Currency":   st.column_config.SelectboxColumn("Currency", options=_item_currencies, width=95),
                "Notes":      st.column_config.TextColumn("Notes", width=180),
            },
        )

        # Compute effective state (base + current editor diffs) for button logic
        _diffs        = st.session_state.get(_IEK, {})
        _edit_map     = {int(k): v for k, v in (_diffs.get("edited_rows") or {}).items()}
        _deleted_base = set(_diffs.get("deleted_rows") or [])
        _added        = _diffs.get("added_rows") or []

        def _eff_item_rows():
            _out = []
            for _i, _r in enumerate(st.session_state[_IEST]):
                if _i in _deleted_base:
                    continue
                _merged = dict(_r)
                if _i in _edit_map:
                    _merged.update(_edit_map[_i])
                _out.append(_merged)
            for _a in _added:
                _out.append({
                    "_id": None, "Select": bool(_a.get("Select", False)),
                    "Part ID":    str(_a.get("Part ID") or "").strip(),
                    "Name":       str(_a.get("Name") or "").strip(),
                    "Supplier":   str(_a.get("Supplier") or "—"),
                    "Mfg ($)":    _isf(_a.get("Mfg ($)")),
                    "Svc ($)":    _isf(_a.get("Svc ($)")),
                    "Weight (g)": _isf(_a.get("Weight (g)")),
                    "HS (NA)":    str(_a.get("HS (NA)") or ""),
                    "HS (UK)":    str(_a.get("HS (UK)") or ""),
                    "Currency":   str(_a.get("Currency") or "USD"),
                    "Notes":      str(_a.get("Notes") or ""),
                })
            return _out

        _selected = [r for r in _eff_item_rows() if r.get("Select")]
        _ib1, _ib2, _ = st.columns([2, 2, 6])

        with _ib1:
            if st.button("💾 Save All", type="primary", key="item_save_all"):
                try:
                    _rows_to_save = _eff_item_rows()
                    _orig_ids = {r["_id"] for r in _rows_to_save if r.get("_id")}
                    _db_ids   = {i["id"] for i in get_items()}
                    for _did in (_db_ids - _orig_ids):
                        delete_item(_did)
                    for _r in _rows_to_save:
                        if not str(_r.get("Name") or "").strip():
                            continue
                        _sup = _r.get("Supplier")
                        upsert_item(
                            data={
                                "part_id":           _r["Part ID"].strip() or None,
                                "name":              _r["Name"].strip(),
                                "item_type":         "other",
                                "supplier_id":       _sup_ids_by_name.get(_sup) if _sup and _sup != "—" else None,
                                "manufacturer_cost": _r["Mfg ($)"],
                                "service_cost":      _r["Svc ($)"],
                                "net_weight_grams":  _r["Weight (g)"] or None,
                                "hst_code_na":       _r["HS (NA)"].strip() or None,
                                "hst_code_uk":       _r["HS (UK)"].strip() or None,
                                "currency":          _r["Currency"] or "USD",
                                "notes":             _r["Notes"].strip() or None,
                            },
                            item_id=_r.get("_id"),
                        )
                    st.session_state.pop(_IEST, None)
                    st.session_state.pop(_IEK, None)
                    st.success("✅ All components saved.")
                    st.rerun()
                except Exception as _e:
                    st.error(f"Save failed: {_e}")

        with _ib2:
            if st.button("🗑️ Delete selected", disabled=(not _selected), key="item_delete_sel"):
                _sel_ids = {r["_id"] for r in _selected if r.get("_id")}
                for _did in _sel_ids:
                    delete_item(_did)
                st.session_state.pop(_IEST, None)
                st.session_state.pop(_IEK, None)
                st.rerun()

    _item_editor_fragment()

# ══════════════════════════════════════════════════════════════════════════════
# TAB — PRODUCTS CATALOG
# ══════════════════════════════════════════════════════════════════════════════
if _page == "products":

    _cat_list = get_products_catalog()
    _items_for_cat = get_items()
    _item_ids_by_name = {i["name"]: i["id"] for i in _items_for_cat}
    _prod_types = ["single_mug", "set_two_mugs", "mug_with_socks", "silicon_coaster", "other"]

    with st.expander("📥 Import / Export Products CSV"):
        # ── Download current data — one row per product ───────────────────────
        _PROD_COLS = [
            "asin", "sku", "upc", "name", "product_type",
            "width_cm", "length_cm", "height_cm",
            "is_new_product",
            "carton_units", "carton_length_cm", "carton_width_cm", "carton_height_cm",
            "carton_nw_kg", "carton_gw_kg", "carton_cbm",
            "notes", "part_id_1", "part_id_2", "image_url",
        ]
        _prod_export_rows = []
        for _pe in _cat_list:
            _pe_base = {c: _pe.get(c, "") for c in _PROD_COLS}
            _pe_base["is_new_product"] = 1 if _pe.get("is_new_product") else 0
            _prod_export_rows.append(_pe_base)
        _prod_export_df = pd.DataFrame(_prod_export_rows if _prod_export_rows else [], columns=_PROD_COLS).fillna("")
        _prod_csv_buf = io.StringIO()
        _prod_export_df.to_csv(_prod_csv_buf, index=False)
        st.download_button(
            "⬇️ Download existing products as CSV",
            data=_prod_csv_buf.getvalue(),
            file_name="products_export.csv",
            mime="text/csv",
            use_container_width=True,
        )
        st.markdown(
            "**Columns:** `asin`, `sku`, `upc`, `name`, `product_type`, "
            "`width_cm`, `length_cm`, `height_cm`, `is_new_product`, "
            "`carton_units`, `carton_length_cm`, `carton_width_cm`, `carton_height_cm`, "
            "`carton_nw_kg`, `carton_gw_kg`, `carton_cbm`, `notes`, `image_url`  \n"
            "**Component columns (optional):** `part_id_1`, `part_id_2`  — reference `items.part_id`, each contributes qty 1.  \n"
            "Existing products: only the columns in your file are updated — a column you leave out "
            "keeps its saved value. A blank cell clears that field, except `image_url`: "
            "a blank image keeps the saved one."
        )
        # ── Upload ────────────────────────────────────────────────────────────
        _cat_csv = st.file_uploader(
            "Upload Products CSV", type=["csv"],
            key=f"catalog_import_csv_{st.session_state['catalog_import_key']}",
        )
        if _cat_csv:
            _cat_n, _cat_warns = import_products_catalog_csv(_cat_csv)
            st.session_state["catalog_import_result"] = (_cat_n, _cat_warns)
            st.session_state["catalog_import_key"] += 1  # resets the uploader
            st.session_state.pop("cat_state", None)      # table shows the imported data
            st.session_state.pop("cat_ed", None)
            st.rerun()
        if st.session_state["catalog_import_result"] is not None:
            _cat_n, _cat_warns = st.session_state["catalog_import_result"]
            st.session_state["catalog_import_result"] = None
            if _cat_warns:
                for w in _cat_warns:
                    st.warning(w)
            st.success(f"✅ {_cat_n} products saved.")

    # ── Editable products table (fixed-key pattern — no scroll reset) ────────────
    _CEST = "cat_state"   # session_state key: list of row dicts (includes _id)
    _CEK  = "cat_ed"      # fixed editor key; never rotated between edits

    def _sf(v, d=0.0):
        try:
            return float(v) if v is not None and not (isinstance(v, float) and pd.isna(v)) else d
        except (TypeError, ValueError):
            return d

    def _si(v, d=0):
        try:
            return int(_sf(v, d))
        except (TypeError, ValueError):
            return d

    _part_id_opts = ["—"] + [i["part_id"] for i in _items_for_cat if i.get("part_id")]

    if _CEST not in st.session_state or _CEST + "_orig" not in st.session_state:
        st.session_state.pop(_CEK, None)
        _rows = []
        for _cp in _cat_list:
            _bd = calc_product_cost(_cp["id"])
            _rows.append({
                "_id":        _cp["id"],
                "Select":     False,
                "Name":       _cp.get("name") or "",
                "ASIN":       _cp.get("asin") or "",
                "SKU":        _cp.get("sku")  or "",
                "UPC":        _cp.get("upc")  or "",
                "Type":       _cp.get("product_type") or "",
                "Part 1":     _cp.get("part_id_1") or "—",
                "Part 2":     _cp.get("part_id_2") or "—",
                "W (cm)":     _sf(_cp.get("width_cm")),
                "L (cm)":     _sf(_cp.get("length_cm")),
                "H (cm)":     _sf(_cp.get("height_cm")),
                "Ctn Units":  _si(_cp.get("carton_units")),
                "Ctn L":      _sf(_cp.get("carton_length_cm")),
                "Ctn W":      _sf(_cp.get("carton_width_cm")),
                "Ctn H":      _sf(_cp.get("carton_height_cm")),
                "NW (kg)":    _sf(_cp.get("carton_nw_kg")),
                "GW (kg)":    _sf(_cp.get("carton_gw_kg")),
                "CBM":        _sf(_cp.get("carton_cbm")),
                "New?":       bool(_cp.get("is_new_product", 0)),
                "Notes":      _cp.get("notes") or "",
                "Img URL":    _cp.get("image_url") or "",
                "Mfg ($)":    round(_sf(_bd.get("total_manufacturer", 0) if _bd else 0), 2),
                "Svc ($)":    round(_sf(_bd.get("total_service", 0) if _bd else 0), 2),
                "Total ($)":  round(
                    _sf(_bd.get("total_manufacturer", 0) if _bd else 0) +
                    _sf(_bd.get("total_service", 0) if _bd else 0), 2
                ),
                "Wt (g)":     round(_sf(_bd.get("total_weight_gr", 0) if _bd else 0), 1),
                "Landed ($)": round(_sf(_bd.get("landed_cost", 0) if _bd else 0), 2),
            })
        st.session_state[_CEST] = _rows
        # as loaded — Save All writes only what differs from this
        st.session_state[_CEST + "_orig"] = {r["_id"]: dict(r) for r in _rows}

    @st.fragment
    def _cat_editor_fragment():
        _df_rows = [{k: v for k, v in r.items() if k != "_id"}
                    for r in st.session_state[_CEST]]
        _SCHEMA_CAT = {
            "Select": pd.Series(dtype=bool), "Name": pd.Series(dtype=str),
            "ASIN": pd.Series(dtype=str), "SKU": pd.Series(dtype=str),
            "UPC": pd.Series(dtype=str), "Type": pd.Series(dtype=str),
            "Part 1": pd.Series(dtype=str), "Part 2": pd.Series(dtype=str),
            "W (cm)": pd.Series(dtype=float), "L (cm)": pd.Series(dtype=float),
            "H (cm)": pd.Series(dtype=float), "Ctn Units": pd.Series(dtype=int),
            "Ctn L": pd.Series(dtype=float), "Ctn W": pd.Series(dtype=float),
            "Ctn H": pd.Series(dtype=float),
            "NW (kg)": pd.Series(dtype=float), "GW (kg)": pd.Series(dtype=float),
            "CBM": pd.Series(dtype=float), "New?": pd.Series(dtype=bool),
            "Notes": pd.Series(dtype=str), "Img URL": pd.Series(dtype=str),
            "Mfg ($)": pd.Series(dtype=float), "Svc ($)": pd.Series(dtype=float),
            "Total ($)": pd.Series(dtype=float),
            "Wt (g)": pd.Series(dtype=float), "Landed ($)": pd.Series(dtype=float),
        }
        full_df = pd.DataFrame(_df_rows) if _df_rows else pd.DataFrame(_SCHEMA_CAT)

        st.data_editor(
            full_df,
            use_container_width=True,
            num_rows="dynamic",
            key=_CEK,
            disabled=["Mfg ($)", "Svc ($)", "Total ($)", "Wt (g)", "Landed ($)"],
            hide_index=True,
            height=740,
            column_config={
                "Select":     st.column_config.CheckboxColumn("✔", default=False, width=50),
                "Name":       st.column_config.TextColumn("Name", width=200),
                "ASIN":       st.column_config.TextColumn("ASIN", width=110),
                "SKU":        st.column_config.TextColumn("SKU", width=110),
                "UPC":        st.column_config.TextColumn("UPC", width=110),
                "Type":       st.column_config.SelectboxColumn("Type", options=_prod_types, width=140),
                "Part 1":     st.column_config.SelectboxColumn("Part 1", options=_part_id_opts, width=130),
                "Part 2":     st.column_config.SelectboxColumn("Part 2", options=_part_id_opts, width=130),
                "W (cm)":     st.column_config.NumberColumn("W (cm)", format="%.1f", width=75),
                "L (cm)":     st.column_config.NumberColumn("L (cm)", format="%.1f", width=75),
                "H (cm)":     st.column_config.NumberColumn("H (cm)", format="%.1f", width=75),
                "Ctn Units":  st.column_config.NumberColumn("Ctn Units", step=1, width=90),
                "Ctn L":      st.column_config.NumberColumn("Ctn L", format="%.1f", width=70),
                "Ctn W":      st.column_config.NumberColumn("Ctn W", format="%.1f", width=70),
                "Ctn H":      st.column_config.NumberColumn("Ctn H", format="%.1f", width=70),
                "NW (kg)":    st.column_config.NumberColumn("NW (kg)", format="%.3f", width=80),
                "GW (kg)":    st.column_config.NumberColumn("GW (kg)", format="%.3f", width=80),
                "CBM":        st.column_config.NumberColumn("CBM", format="%.4f", width=75),
                "New?":       st.column_config.CheckboxColumn("New?", width=60),
                "Notes":      st.column_config.TextColumn("Notes", width=160),
                "Img URL":    st.column_config.TextColumn("Image URL", width=200,
                                  help="Paste any image URL. Leave blank to use Amazon CDN auto-URL."),
                "Mfg ($)":    st.column_config.NumberColumn("Mfg ($)", format="$%.2f", width=90),
                "Svc ($)":    st.column_config.NumberColumn("Svc ($)", format="$%.2f", width=90),
                "Total ($)":  st.column_config.NumberColumn("Total ($)", format="$%.2f", width=95),
                "Wt (g)":     st.column_config.NumberColumn("Wt (g)", format="%.0f", width=70),
                "Landed ($)": st.column_config.NumberColumn("Landed ($)", format="$%.2f", width=95),
            },
        )

        # Compute effective state (base + current editor diffs) for button logic
        _diffs        = st.session_state.get(_CEK, {})
        _edit_map     = {int(k): v for k, v in (_diffs.get("edited_rows") or {}).items()}
        _deleted_base = set(_diffs.get("deleted_rows") or [])
        _added        = _diffs.get("added_rows") or []

        def _eff_cat_rows():
            _out = []
            for _i, _r in enumerate(st.session_state[_CEST]):
                if _i in _deleted_base:
                    continue
                _merged = dict(_r)
                if _i in _edit_map:
                    _merged.update(_edit_map[_i])
                _out.append(_merged)
            for _a in _added:
                _out.append({
                    "_id": None, "Select": bool(_a.get("Select", False)),
                    "Name":      str(_a.get("Name") or "").strip(),
                    "ASIN":      str(_a.get("ASIN") or "").strip(),
                    "SKU":       str(_a.get("SKU")  or "").strip(),
                    "UPC":       str(_a.get("UPC")  or "").strip(),
                    "Type":      str(_a.get("Type") or ""),
                    "Part 1":    str(_a.get("Part 1") or "—"),
                    "Part 2":    str(_a.get("Part 2") or "—"),
                    "W (cm)":    _sf(_a.get("W (cm)")),
                    "L (cm)":    _sf(_a.get("L (cm)")),
                    "H (cm)":    _sf(_a.get("H (cm)")),
                    "Ctn Units": _si(_a.get("Ctn Units")),
                    "Ctn L":     _sf(_a.get("Ctn L")),
                    "Ctn W":     _sf(_a.get("Ctn W")),
                    "Ctn H":     _sf(_a.get("Ctn H")),
                    "NW (kg)":   _sf(_a.get("NW (kg)")),
                    "GW (kg)":   _sf(_a.get("GW (kg)")),
                    "CBM":       _sf(_a.get("CBM")),
                    "New?":      bool(_a.get("New?", False)),
                    "Notes":     str(_a.get("Notes") or ""),
                    "Img URL":   str(_a.get("Img URL") or ""),
                    "Mfg ($)": 0.0, "Svc ($)": 0.0, "Total ($)": 0.0,
                    "Wt (g)": 0.0, "Landed ($)": 0.0,
                })
            return _out

        _selected = [r for r in _eff_cat_rows() if r.get("Select")]
        _bc1, _bc2, _bc3, _ = st.columns([2, 2, 2, 4])

        with _bc1:
            if st.button("💾 Save All", type="primary", key="cat_save_all"):
                try:
                    _upd, _ins, _dels = plan_catalog_save(
                        st.session_state.get(_CEST + "_orig", {}), _eff_cat_rows())
                    for _did in _dels:
                        delete_product_catalog(_did)
                    for _pid, _data in _upd:
                        upsert_product_catalog(data=_data, product_id=_pid)
                    for _data in _ins:
                        upsert_product_catalog(data=_data)
                    st.session_state.pop(_CEST, None)
                    st.session_state.pop(_CEK, None)
                    st.success(f"✅ Saved: {len(_upd)} changed, {len(_ins)} added, "
                               f"{len(_dels)} deleted.")
                    st.rerun()
                except Exception as _e:
                    st.error(f"Save failed: {_e}")

        with _bc2:
            if st.button("📋 Duplicate selected", disabled=(not _selected), key="cat_duplicate"):
                _eff = _eff_cat_rows()
                _new_rows = []
                for _r in _eff:
                    if _r.get("Select"):
                        _dup = dict(_r)
                        _dup.update({"_id": None, "ASIN": "", "SKU": "", "Name": "", "Select": False})
                        _new_rows.append(_dup)
                # Rebuild _CEST from effective state (deselected) + duplicates
                _base = [{**_r, "Select": False} for _r in _eff]
                st.session_state[_CEST] = _base + _new_rows
                st.session_state.pop(_CEK, None)
                st.rerun()

        with _bc3:
            if st.button("🗑️ Delete selected", disabled=(not _selected), key="cat_delete_sel"):
                _sel_ids = {r["_id"] for r in _selected if r.get("_id")}
                for _did in _sel_ids:
                    delete_product_catalog(_did)
                st.session_state.pop(_CEST, None)
                st.session_state.pop(_CEK, None)
                st.rerun()

    _cat_editor_fragment()

    # ── Auto-fetch product images ──────────────────────────────────────────────
    st.divider()
    _img_col1, _img_col2 = st.columns([3, 7])
    with _img_col1:
        if st.button("🔍 Fetch Missing Product Images", key="cat_fetch_images",
                     help="Visits each Amazon listing and saves the product image URL. "
                          "Only runs for products without a stored image URL."):
            with st.spinner("Fetching images from Amazon listings…"):
                _img_results = fetch_and_store_all_images()
            _img_ok  = [a for a, v in _img_results.items() if v != "NOT_FOUND"]
            _img_err = [a for a, v in _img_results.items() if v == "NOT_FOUND"]
            if not _img_results:
                st.info("All products already have image URLs — nothing to fetch.")
            else:
                if _img_ok:
                    st.success(f"✅ Fetched images for {len(_img_ok)} product(s): {', '.join(_img_ok)}")
                if _img_err:
                    st.warning(f"⚠️ Could not find image for: {', '.join(_img_err)}. Paste the URL manually in the Image URL column.")
            st.session_state.pop(_CEST, None)   # refresh catalog view
            st.session_state.pop(_CEK, None)
            st.rerun()
    with _img_col2:
        st.caption(
            "Retrieves the real Amazon image URL for each product (from the listing page) "
            "and saves it permanently. After fetching, images will appear in Stock overview and Returns.  \n"
            "You can also paste a URL directly in the **Image URL** column of the table above."
        )

    # ── Cost Breakdown ─────────────────────────────────────────────────────────
    if _cat_list:
        st.divider()
        st.markdown("#### 📊 Cost Breakdown")
        _breakdown_sel = st.selectbox(
            "Select product to view breakdown",
            [p["name"] for p in _cat_list],
            key="cat_breakdown_sel",
        )
        _bd_product = next(p for p in _cat_list if p["name"] == _breakdown_sel)
        _bd = calc_product_cost(_bd_product["id"])
        if _bd:
            if _bd["items"]:
                _bd_df = pd.DataFrame([{
                    "Part ID": r.get("part_id") or "",
                    "Item": r["name"],
                    "Mfg Cost ($)": f"${r['mfg_cost']:.2f}",
                    "Service Cost ($)": f"${r['service_cost']:.2f}",
                    "Subtotal ($)": f"${r['subtotal']:.2f}",
                    "Weight (g)": f"{r['weight_gr']:.0f}",
                } for r in _bd["items"]])
                st.dataframe(_bd_df, use_container_width=True, hide_index=True)
            else:
                st.info("No components assigned to this product.")
            st.markdown(
                f"**Net Weight:** {_bd.get('total_weight_gr', 0):.0f} g  \n"
                f"**+ Shipping:** ${_bd['shipping_cost']:.2f}  \n"
                f"───────────────────────  \n"
                f"**Landed Cost: ${_bd['landed_cost']:.2f}**"
            )

    # ── Post-action messages ───────────────────────────────────────────────────
    if st.session_state["catalog_delete_msg"]:
        st.success(st.session_state["catalog_delete_msg"])
        st.session_state["catalog_delete_msg"] = None

    st.divider()
    st.markdown("#### 🗑️ Delete All Products")
    _del_all_confirm = st.checkbox("Confirm — delete ALL products", key="del_all_cat_confirm")
    if st.button("🗑️ Delete All Products", disabled=not _del_all_confirm, type="primary", key="del_all_cat_btn"):
        try:
            delete_all_products_catalog()
            st.session_state.pop(_CEST, None)
            st.session_state.pop(_CEK, None)
            st.session_state["catalog_delete_msg"] = "✅ All products deleted."
            st.rerun()
        except Exception as _e:
            st.error(f"Delete failed: {_e}")

# ══════════════════════════════════════════════════════════════════════════════
# TAB — FBA FEES
# ══════════════════════════════════════════════════════════════════════════════
if _page == "fba-fees":
    st.markdown(
        f"<p style='font-size:0.85rem;color:{T['text_secondary']};'>"
        "Download from Seller Central → Reports → Fulfillment → Fee Preview. "
        "Uploading a new file <strong>replaces all existing fees</strong>. "
        "Marketplace is detected automatically from the <code>amazon-store</code> column.</p>",
        unsafe_allow_html=True,
    )

    # ── Upload (replace-all) ──────────────────────────────────────────────────
    _fee_csv = st.file_uploader(
        "Upload Fee Preview CSV",
        type=["csv", "txt"],
        key=f"fba_fees_csv_{st.session_state['fba_fees_import_key']}",
    )
    if _fee_csv:
        clear_all_fba_fees()
        _nf, _wf = import_fee_preview_csv(_fee_csv)
        st.session_state["fba_fees_import_result"] = (_nf, _wf)
        st.session_state["fba_fees_import_key"] += 1
        st.rerun()
    if st.session_state["fba_fees_import_result"] is not None:
        _nf, _wf = st.session_state["fba_fees_import_result"]
        st.session_state["fba_fees_import_result"] = None
        if _wf:
            for w in _wf:
                st.warning(w)
        st.success(f"✅ {_nf} ASIN/marketplace fee rows imported.")

    # ── Read-only table ───────────────────────────────────────────────────────
    st.divider()
    _fba_df = get_all_fba_fees_df()
    if _fba_df.empty:
        st.info("No FBA fees imported yet. Upload a Fee Preview CSV above.")
    else:
        # ── Anomaly detection ─────────────────────────────────────────────
        _fba_anomalies = get_pick_pack_anomalies()
        if not _fba_anomalies.empty:
            _fba_img_map = get_asin_image_map()
            _cross_border_count = (
                (_fba_anomalies.get("reason", "") == "Cross-border (no local inventory)").sum()
                if "reason" in _fba_anomalies.columns else 0
            )
            _meas_err_count = len(_fba_anomalies) - _cross_border_count
            with st.expander(
                f"⚠️ Overcharged Pick & Pack — {len(_fba_anomalies)} ASIN(s)",
                expanded=True,
            ):
                st.caption(
                    "These ASINs are charged **more** than other products of the identical size "
                    "(same W×L×H from your product catalog, same marketplace).  \n"
                    "**Cross-border / Remote Fulfillment (NARF)** = CA and US inventory counts are nearly identical — "
                    "stock is physically in the US and ships cross-border. Send stock to local CA FBA to get the lower fee.  \n"
                    "**Possible measurement error** = local stock exists but fee is still high — open an Amazon case to request remeasurement."
                )
                _anom_display = _fba_anomalies.copy()
                if "reason" in _anom_display.columns:
                    _anom_display["reason"] = _anom_display["reason"].apply(
                        lambda r: r if "NARF" in r or "Cross-border" in r
                        else f"🔴 {r}"
                    )
                _anom_display.insert(0, "Image",
                    _anom_display["asin"].str.upper().map(_fba_img_map).fillna(""))
                _anom_display["dimensions"] = (
                    _anom_display["w"].astype(str) + " × " +
                    _anom_display["l"].astype(str) + " × " +
                    _anom_display["h"].astype(str) + " cm"
                )
                st.dataframe(
                    _anom_display.rename(columns={
                        "asin":                 "ASIN",
                        "marketplace":          "Marketplace",
                        "dimensions":           "Dimensions (W×L×H)",
                        "size_tier":            "Size Tier",
                        "pick_pack_fee":        "Charged ($)",
                        "expected_fee":         "Expected ($)",
                        "currency":             "Currency",
                        "same_size_asins":      "Same-size ASINs",
                        "reason":               "Reason",
                    }).drop(columns=["w", "l", "h", "has_local_inventory"], errors="ignore"),
                    column_config={
                        "Image": st.column_config.ImageColumn("Image", width=60),
                    },
                    use_container_width=True,
                    hide_index=True,
                )

        st.divider()

        # ── Marketplace filter ────────────────────────────────────────────
        _fba_mps = ["All"] + sorted(_fba_df["marketplace"].dropna().unique().tolist())
        _fba_mp_sel = st.selectbox("Marketplace", _fba_mps, key="fba_mp_filter")
        if _fba_mp_sel != "All":
            _fba_df = _fba_df[_fba_df["marketplace"] == _fba_mp_sel]

        # Attach product images from catalog
        _fba_img_map = get_asin_image_map()
        _fba_df = _fba_df.copy()
        _fba_df.insert(0, "Image", _fba_df["asin"].str.upper().map(_fba_img_map).fillna(""))

        st.markdown(f"**{len(_fba_df):,} rows** · last updated from Fee Preview report")
        st.dataframe(
            _fba_df.rename(columns={
                "asin":          "ASIN",
                "marketplace":   "Marketplace",
                "size_tier":     "Size Tier",
                "pick_pack_fee": "Pick & Pack ($)",
                "referral_fee":  "Referral ($)",
                "currency":      "Currency",
                "updated_at":    "Updated",
            }),
            column_config={
                "Image": st.column_config.ImageColumn("Image", width=60),
            },
            use_container_width=True,
            hide_index=True,
        )

    # ── FBA Capacity Planner ──────────────────────────────────────────────────
    st.divider()
    st.markdown("### 📦 FBA Capacity Planner")
    st.markdown(
        f"<p style='font-size:0.85rem;color:{T['text_secondary']};'>"
        "Enter your available FBA capacity and how you want to split between singles and sets. "
        "Dimensions are pulled automatically from your product catalog.</p>",
        unsafe_allow_html=True,
    )

    # Pull CBM per unit from catalog (average across SKUs of that type)
    from db.database import get_conn as _cap_conn
    _cap_db = _cap_conn()
    _single_row = _cap_db.execute("""
        SELECT AVG(carton_cbm / carton_units) AS cbm_per_unit
        FROM products_catalog
        WHERE product_type = 'single_mug' AND carton_cbm > 0 AND carton_units > 0
    """).fetchone()
    _couple_row = _cap_db.execute("""
        SELECT AVG(carton_cbm / carton_units) AS cbm_per_unit
        FROM products_catalog
        WHERE product_type = 'set_two_mugs' AND carton_cbm > 0 AND carton_units > 0
    """).fetchone()
    _cap_db.close()

    _cbm_single = float(_single_row["cbm_per_unit"]) if _single_row and _single_row["cbm_per_unit"] else 0.00188
    _cbm_couple = float(_couple_row["cbm_per_unit"]) if _couple_row and _couple_row["cbm_per_unit"] else 0.00322
    _CBF_PER_CBM = 35.3147

    _cp1, _cp2, _cp3 = st.columns(3)
    with _cp1:
        _cap_unit = st.radio("Capacity unit", ["CBF", "CBM"], horizontal=True, key="cap_unit")
    with _cp2:
        _cap_value = st.number_input(
            f"Available capacity ({_cap_unit})",
            min_value=0.0, value=2127.0 if _cap_unit == "CBF" else 60.0,
            step=10.0, key="cap_value"
        )
    with _cp3:
        _pct_couples = st.slider("% Sets (2-mugs)", 0, 100, 90, step=5, key="cap_pct_couples")
        _pct_singles = 100 - _pct_couples
        st.caption(f"Singles: {_pct_singles}% · Sets: {_pct_couples}%")

    # Convert input to CBM for calculation
    _cap_cbm = _cap_value / _CBF_PER_CBM if _cap_unit == "CBF" else _cap_value

    _cbm_for_couples = _cap_cbm * (_pct_couples / 100)
    _cbm_for_singles = _cap_cbm * (_pct_singles / 100)

    _units_couples = int(_cbm_for_couples / _cbm_couple) if _cbm_couple > 0 else 0
    _units_singles = int(_cbm_for_singles / _cbm_single) if _cbm_single > 0 else 0
    _units_total   = _units_couples + _units_singles

    _cr1, _cr2, _cr3, _cr4 = st.columns(4)
    _cr1.metric("Total units", f"{_units_total:,}")
    _cr2.metric("Sets (2-mugs)", f"{_units_couples:,}")
    _cr3.metric("Singles", f"{_units_singles:,}")
    _cr4.metric("CBM per unit (set)", f"{_cbm_couple:.4f}")

    st.caption(
        f"Based on catalog averages: single = {_cbm_single:.4f} CBM/unit · "
        f"set = {_cbm_couple:.4f} CBM/unit · 1 CBF = {1/_CBF_PER_CBM:.4f} CBM"
    )

# ══════════════════════════════════════════════════════════════════════════════
# INVENTORY SUB-TAB — LONG STORAGE ALERTS
# ══════════════════════════════════════════════════════════════════════════════
if _page == "aged-stock":
    from db.aged_inventory import (
        import_aged_inventory_csv, get_aged_inventory_alerts,
        get_aged_inventory_snapshot_date, clear_aged_inventory,
        init_aged_inventory_table,
    )
    from db.database import get_conn as _aged_get_conn
    _aged_conn = _aged_get_conn()
    init_aged_inventory_table(_aged_conn)
    _aged_conn.close()

    st.markdown(
        f"<p style='font-size:0.85rem;color:{T['text_secondary']};'>"
        "Download from Seller Central → Reports → Fulfillment → Fee Preview → "
        "<strong>Aged Inventory Surcharge report</strong>. "
        "Uploading replaces all existing data.</p>",
        unsafe_allow_html=True,
    )

    # ── Upload ────────────────────────────────────────────────────────────────
    if "aged_inv_import_key" not in st.session_state:
        st.session_state["aged_inv_import_key"] = 0
    if "aged_inv_result" not in st.session_state:
        st.session_state["aged_inv_result"] = None

    _aged_csv = st.file_uploader(
        "Upload Aged Inventory Surcharge CSV",
        type=["csv", "txt"],
        key=f"aged_inv_csv_{st.session_state['aged_inv_import_key']}",
    )
    if _aged_csv:
        _aged_n, _aged_w = import_aged_inventory_csv(_aged_csv)
        st.session_state["aged_inv_result"] = (_aged_n, _aged_w)
        st.session_state["aged_inv_import_key"] += 1
        st.rerun()
    if st.session_state["aged_inv_result"] is not None:
        _aged_n, _aged_w = st.session_state["aged_inv_result"]
        st.session_state["aged_inv_result"] = None
        for w in _aged_w:
            st.warning(w)
        if _aged_n:
            st.success(f"✅ {_aged_n} rows imported.")

    # ── Alerts ────────────────────────────────────────────────────────────────
    st.divider()
    _snap_date = get_aged_inventory_snapshot_date()
    if not _snap_date:
        st.info("No data yet — upload the Aged Inventory Surcharge report above.")
    else:
        _aged_img_map = get_asin_image_map()
        st.caption(f"Snapshot date: **{_snap_date}**")

        def _render_aged_table(df: "pd.DataFrame"):
            if df.empty:
                return
            df = df.copy()
            df.insert(0, "Image", df["asin"].str.upper().map(_aged_img_map).fillna(""))
            st.dataframe(
                df.rename(columns={
                    "asin":           "ASIN",
                    "marketplace":    "Marketplace",
                    "product_name":   "Product",
                    "total_units":    "Units",
                    "total_charged":  "Fee Charged",
                    "currency":       "Currency",
                    "age_tiers":      "Age Tiers (days)",
                    "max_age_lower":  "Max Age (days)",
                }),
                column_config={
                    "Image":        st.column_config.ImageColumn("Image", width=60),
                    "Fee Charged":  st.column_config.NumberColumn("Fee Charged", format="%.2f"),
                },
                use_container_width=True,
                hide_index=True,
            )

        # ── 🔴 Already in LTSF (365+ days) ──────────────────────────────────
        _ltsf_df = get_aged_inventory_alerts(min_lower=365)
        if not _ltsf_df.empty:
            # fees are in each marketplace's currency — convert at the latest ECB month
            from db.fx import Rates as _LtR
            _ltc = get_conn(); _ltr = _LtR(_ltc); _ltc.close()
            _ltsf_total = sum(_ltr.to_usd(a, c or "USD")
                              for a, c in zip(_ltsf_df["total_charged"], _ltsf_df["currency"]))
            _ltsf_units = int(_ltsf_df["total_units"].sum())
            st.error(
                f"🔴 **Already in Long-Term Storage Fee (365+ days)** — "
                f"{len(_ltsf_df)} ASIN/marketplace combination(s) · "
                f"{_ltsf_units:,} units · **${_ltsf_total:,.2f}** charged"
            )
            _render_aged_table(_ltsf_df)
        else:
            st.success("✅ No products in 365+ day storage fee.")

        st.divider()

        # ── 🟡 Warning: Approaching LTSF (270–364 days) ──────────────────────
        _warn_df = get_aged_inventory_alerts(min_lower=270, max_lower=365)
        if not _warn_df.empty:
            _warn_units = int(_warn_df["total_units"].sum())
            st.warning(
                f"🟡 **Approaching Long-Term Storage Fee (270–364 days)** — "
                f"{len(_warn_df)} ASIN/marketplace combination(s) · "
                f"{_warn_units:,} units at risk"
            )
            _render_aged_table(_warn_df)
        else:
            st.success("✅ No products approaching 365-day threshold.")

# ══════════════════════════════════════════════════════════════════════════════
# INVENTORY SUB-TAB — STORAGE FEE AUDIT
# ══════════════════════════════════════════════════════════════════════════════
if _page == "storage-fees":

    # ── Upload ────────────────────────────────────────────────────────────────
    with st.expander("📤 Upload Monthly Storage Fees report(s)", expanded=False):
        st.markdown(
            "Seller Central → **Reports → Fulfilment → Monthly Storage Fees**. "
            "One file may cover several countries (US+CA, or all of EU/UK) — upload "
            "any number; each row is routed by its own `country_code`."
        )
        _sf_files = st.file_uploader(
            "Storage fee CSV(s)", type=["csv"], accept_multiple_files=True,
            key="sf_upload",
        )
        if _sf_files and st.button("Import", key="sf_import_btn", type="primary"):
            import tempfile, os as _os
            _imp_conn = get_conn()
            _imp_summary: dict = {}
            for _uf in _sf_files:
                with tempfile.NamedTemporaryFile("wb", suffix=".csv", delete=False) as _tmp:
                    _tmp.write(_uf.getvalue())
                    _tmp_path = _tmp.name
                try:
                    _s = import_storage_fees_csv(_tmp_path, _imp_conn)
                    for _mp, _v in _s.items():
                        _agg = _imp_summary.setdefault(
                            _mp, {"asins": 0, "fee": 0.0, "currency": _v["currency"], "month": _v["month"]})
                        _agg["asins"] += _v["asins"]
                        _agg["fee"] += _v["fee"]
                finally:
                    _os.unlink(_tmp_path)
            _imp_conn.close()
            _lines = [f"**{_STORAGE_MP_LABELS.get(m, m)}** {v['month']}: {v['asins']} ASINs, "
                      f"{v['fee']:,.2f} {v['currency']}" for m, v in _imp_summary.items()]
            st.success("✅ Imported — " + " · ".join(_lines))
            st.rerun()

    _sf_conn = get_conn()
    _sf_months = get_storage_fee_months(_sf_conn)
    if not _sf_months:
        _sf_conn.close()
        st.info("No storage fee reports imported yet. Use the upload box above.")
    else:
        _c1, _c2, _c3 = st.columns(3)
        with _c1:
            _sf_month = st.selectbox("Month", _sf_months, key="sf_month")
        _sf_mps = ["(All)"] + get_storage_fee_marketplaces(_sf_conn, _sf_month)
        with _c2:
            _sf_mp_sel = st.selectbox(
                "Marketplace", _sf_mps,
                format_func=lambda m: "🌐 All" if m == "(All)" else _STORAGE_MP_LABELS.get(m, m),
                key="sf_mp")
        with _c3:
            _sf_tol = st.number_input(
                "Packaging tolerance %", min_value=0, max_value=100, value=20, step=5,
                help="Amazon measures the packaged unit, so a small gap over our raw "
                     "dimensions is normal. SKUs measured larger than this are flagged "
                     "as disputable.", key="sf_tol")

        _audit = get_storage_fee_audit(
            _sf_conn, month=_sf_month,
            marketplace=None if _sf_mp_sel == "(All)" else _sf_mp_sel,
            tolerance_pct=float(_sf_tol),
        )
        _sf_conn.close()

        # ── Summary per marketplace ───────────────────────────────────────────
        _tot = _audit["totals"]
        if _tot:
            st.markdown("#### Summary")
            _tcols = st.columns(len(_tot))
            for _i, (_mp, _t) in enumerate(_tot.items()):
                with _tcols[_i]:
                    st.metric(f"{_t['mp_label']} charged", f"{_t['fee']:,.2f} {_t['currency']}")
                    if _t["disputable"] > 0:
                        st.caption(f"🚩 **{_t['disputable']:,.2f} {_t['currency']}** disputable "
                                   f"· {_t['n_disputable']}/{_t['n']} SKUs")
                    else:
                        st.caption(f"✓ within tolerance · {_t['n']} SKUs")
                    if _t["n_unmatched"]:
                        st.caption(f"❓ {_t['n_unmatched']} unmatched (no dims)")

        # ── Detail ────────────────────────────────────────────────────────────
        _only_disp = st.checkbox("Show disputable only", value=False, key="sf_only_disp")
        _rows = [r for r in _audit["rows"] if (not _only_disp or r["disputable"])]
        if not _rows:
            st.info("Nothing to show for this filter.")
        else:
            _sf_df = pd.DataFrame([{
                " ": "🚩" if r["disputable"] else ("" if r["matched"] else "❓"),
                "MP": r["mp_label"], "ASIN": r["asin"],
                "Product": (r["product_name"] or "")[:45],
                "Avg Qty": r["avg_qty"],
                "Amazon vol (L)": r["amz_vol_l"], "Our vol (L)": r["our_vol_l"],
                "Δ vol %": r["delta_pct"], "Rate": r["base_rate"],
                "Charged": r["fee"], "Expected": r["expected_fee"],
                "Overcharge": r["overcharge"], "Cur": r["currency"],
            } for r in _rows])
            st.dataframe(
                _sf_df, use_container_width=True, hide_index=True,
                column_config={
                    "Avg Qty": st.column_config.NumberColumn(format="%.1f"),
                    "Amazon vol (L)": st.column_config.NumberColumn(format="%.2f"),
                    "Our vol (L)": st.column_config.NumberColumn(format="%.2f"),
                    "Δ vol %": st.column_config.NumberColumn(format="%.0f%%"),
                    "Rate": st.column_config.NumberColumn(format="%.2f"),
                    "Charged": st.column_config.NumberColumn(format="%.2f"),
                    "Expected": st.column_config.NumberColumn(format="%.2f"),
                    "Overcharge": st.column_config.NumberColumn(format="%.2f"),
                },
            )
            st.caption(
                "🚩 Amazon's measured volume exceeds ours beyond tolerance (disputable). "
                "❓ ASIN not matched to our catalog — add its dimensions to audit it. "
                "**Δ vol %** = how much larger Amazon's measurement is vs ours. "
                "**Expected** = our volume × avg qty × Amazon's own rate."
            )

# ══════════════════════════════════════════════════════════════════════════════
# TAB — PRODUCTION
# ══════════════════════════════════════════════════════════════════════════════
# ══════════════════════════════════════════════════════════════════════════════
# INVENTORY SUB-TAB — PRODUCTIONS
# ══════════════════════════════════════════════════════════════════════════════
if _page == "productions":

    _all_skus    = get_catalog_skus()
    _productions = get_productions()
    _prod_names  = [p["name"] for p in _productions]

    _pcol_list, _pcol_form = st.columns([1, 3], gap="large")

    # ── Left: production list (full rerun when changed) ────────────────────────
    with _pcol_list:
        st.markdown("#### Productions")
        _prod_sel_name = st.radio(
            "Select",
            ["➕ New"] + _prod_names,
            key="prod_radio",
            label_visibility="collapsed",
        )

    _sel_prod = None
    if _prod_sel_name != "➕ New":
        _sel_prod = next((p for p in _productions if p["name"] == _prod_sel_name), None)
    else:
        # Clear any lingering state so New always starts with an empty table
        st.session_state.pop("prod_saved_id", None)
        st.session_state.pop("prod_lines_state_new", None)
        st.session_state.pop("prod_lines_ed_new", None)

    # ── Fragment: right-side form reruns only itself on editor interactions ─────
    @st.fragment
    def _prod_form(sel_prod, all_skus):
        ctx = str(sel_prod["id"]) if sel_prod else "new"

        # ── Header — one compact row ───────────────────────────────────────────
        _pf1, _pf2, _pf3 = st.columns([3, 2, 2])
        with _pf1:
            prod_name = st.text_input(
                "Production name *",
                value=sel_prod["name"] if sel_prod else "",
                placeholder="e.g. YD26099",
                key=f"prod_name_{ctx}",
            )
        with _pf2:
            prod_start = st.date_input(
                "Est. Start",
                value=(
                    date.fromisoformat(sel_prod["est_start_date"])
                    if sel_prod and sel_prod.get("est_start_date")
                    else date.today()
                ),
                key=f"prod_start_{ctx}",
            )
        with _pf3:
            prod_delivery = st.date_input(
                "Est. Delivery",
                value=(
                    date.fromisoformat(sel_prod["est_delivery_date"])
                    if sel_prod and sel_prod.get("est_delivery_date")
                    else date.today()
                ),
                key=f"prod_delivery_{ctx}",
            )

        prod_notes = st.text_input(
            "Notes (optional)",
            value=(sel_prod.get("notes") or "") if sel_prod else "",
            placeholder="Factory, PO number, etc.",
            key=f"prod_notes_{ctx}",
        )

        # ── Single combined table ──────────────────────────────────────────────
        if not all_skus:
            st.info("No SKUs in the Products catalog yet — add products with SKUs in Catalog › Products first.")
        else:
            # Pre-load catalog info once (avoids N+1 queries)
            sku_info              = get_sku_catalog_info()
            sku_supplier_map      = get_sku_supplier_map()
            sku_supplier_cost_map = get_sku_supplier_cost_map()

            def _make_full_row(sku, num_cartons):
                info = sku_info.get(sku or "", {})
                cu    = info.get("carton_units", 0) or 0
                units = cu * num_cartons
                prod_cost = round(info.get("unit_mfg", 0.0) * units, 2)
                svc_cost  = round(info.get("unit_svc", 0.0) * units, 2)
                return {
                    "SKU":               sku or "",
                    "# Cartons":         num_cartons,
                    "Product":           info.get("name", "") if sku else "",
                    "# Units":           units,
                    "Product Cost ($)":  prod_cost,
                    "Service Cost ($)":  svc_cost,
                    "Total Cost ($)":    round(prod_cost + svc_cost, 2),
                    "Net Weight (kg)":   round(info.get("nw_kg", 0.0) * num_cartons, 2),
                    "Gross Weight (kg)": round(info.get("gw_kg", 0.0) * num_cartons, 2),
                    "CBM":               round(info.get("cbm",  0.0) * num_cartons, 3),
                }

            _state_key = f"prod_lines_state_{ctx}"
            _ek        = f"prod_lines_ed_{ctx}"   # fixed key — never rotated

            def _safe_int(v):
                """int() that returns 0 for None / NaN / bad values."""
                try:
                    return 0 if v is None or (isinstance(v, float) and pd.isna(v)) else int(v)
                except (TypeError, ValueError):
                    return 0

            # Initialise state from DB on first load (or after Save/Delete clears it)
            if _state_key not in st.session_state:
                if sel_prod:
                    _db_lines = get_production_lines(sel_prod["id"])
                    st.session_state[_state_key] = [
                        {"SKU": ln["sku"] or "", "# Cartons": int(ln["num_cartons"] or 0)}
                        for ln in _db_lines
                    ]
                else:
                    st.session_state[_state_key] = []

            # ── Fixed-key, stable-data pattern ────────────────────────────────
            # Root cause of "table refreshes": every time full_df changes,
            # Streamlit sends new Arrow data to the frontend and the data_editor
            # component re-renders — even with the same widget key.
            #
            # Solution: keep full_df constant for cell edits.
            #   • edited_rows (SKU / # Cartons changes) → do NOT absorb into
            #     _state_key.  full_df stays identical → no Arrow update sent →
            #     component does not re-render → no scroll reset.
            #   • added_rows / deleted_rows (structural) → absorb into
            #     _state_key, pop the key, let editor re-init from new full_df.
            #     One reset per structural change is acceptable.
            #
            # Totals + Save read from _eff_rows() = base state merged with
            # current editor diffs, so they are always accurate.
            _diffs    = st.session_state.get(_ek, {})
            _edit_map = {int(k): v for k, v in (_diffs.get("edited_rows") or {}).items()}
            _del_base = set(_diffs.get("deleted_rows") or [])
            _added    = _diffs.get("added_rows") or []

            # Trigger re-render when # Cartons or SKU changes (not just add/delete)
            # so computed columns (Units, Cost, Weight) update as soon as user leaves the cell
            _has_data_change = any(
                "# Cartons" in chg or "SKU" in chg
                for chg in _edit_map.values()
            )

            if _del_base or _added or _has_data_change:
                # Absorb all edits into stable state and reset editor so full_df rebuilds
                _s = {i: dict(r) for i, r in enumerate(st.session_state[_state_key])
                      if i not in _del_base}
                for _ri, _chg in _edit_map.items():
                    if _ri in _s:
                        _s[_ri].update({k: v for k, v in _chg.items()
                                        if k in ("SKU", "# Cartons")})
                _merged = [_s[k] for k in sorted(_s)]
                for _a in _added:
                    _merged.append({
                        "SKU":       str(_a.get("SKU") or "").strip(),
                        "# Cartons": _safe_int(_a.get("# Cartons")),
                    })
                st.session_state[_state_key] = _merged
                st.session_state.pop(_ek, None)   # deletion allowed by Streamlit
                _edit_map = {}                    # diffs are now in _state_key

            # Build full_df from the STABLE base state.
            # For cell edits this is identical to the previous render →
            # Streamlit sends no Arrow update → component doesn't re-render.
            _cur_list = st.session_state[_state_key]

            # Build sorted list of unique suppliers for SKUs in this production
            _prod_sups: list[str] = []
            for _r in _cur_list:
                for _sup in sku_supplier_map.get(_r.get("SKU") or "", []):
                    if _sup and _sup not in _prod_sups:
                        _prod_sups.append(_sup)
            _prod_sups.sort()

            _SCHEMA = {
                "Select": pd.Series(dtype=bool),
                "SKU": pd.Series(dtype=str), "# Cartons": pd.Series(dtype=int),
                "Product": pd.Series(dtype=str), "# Units": pd.Series(dtype=int),
                "Product Cost ($)": pd.Series(dtype=float),
                "Service Cost ($)": pd.Series(dtype=float),
                "Total Cost ($)": pd.Series(dtype=float),
                "Net Weight (kg)": pd.Series(dtype=float),
                "Gross Weight (kg)": pd.Series(dtype=float),
                "CBM": pd.Series(dtype=float),
            }
            _full_rows = [{"Select": False, **_make_full_row(r["SKU"], _safe_int(r.get("# Cartons")))}
                          for r in _cur_list]
            full_df = pd.DataFrame(_full_rows) if _full_rows else pd.DataFrame(_SCHEMA)

            _COMPUTED = ["Product", "# Units", "Product Cost ($)", "Service Cost ($)",
                         "Total Cost ($)", "Net Weight (kg)", "Gross Weight (kg)", "CBM"]

            # ── Supplier filter ────────────────────────────────────────────────
            if _prod_sups:
                _sup_filter = st.selectbox(
                    "View by supplier",
                    options=["All suppliers"] + _prod_sups,
                    key=f"prod_sup_filter_{ctx}",
                )
            else:
                _sup_filter = "All suppliers"

            if _sup_filter == "All suppliers":
                # Full editable table
                st.caption("Click + (bottom-left) to add a row · select a row and press Delete/Backspace to remove it")
                st.data_editor(
                    full_df,
                    use_container_width=True,
                    num_rows="dynamic",
                    key=_ek,
                    disabled=_COMPUTED,
                    height=740,
                    column_config={
                        "Select":            st.column_config.CheckboxColumn("✔", default=False, width=50),
                        "SKU":               st.column_config.SelectboxColumn("SKU", options=all_skus, required=True, width=180),
                        "# Cartons":         st.column_config.NumberColumn("# Cartons", min_value=0, step=1, width=110),
                        "Product":           st.column_config.TextColumn("Product", width=200),
                        "# Units":           st.column_config.NumberColumn("# Units", width=85),
                        "Product Cost ($)":  st.column_config.NumberColumn("Product Cost ($)", format="$%.2f", width=130),
                        "Service Cost ($)":  st.column_config.NumberColumn("Service Cost ($)", format="$%.2f", width=125),
                        "Total Cost ($)":    st.column_config.NumberColumn("Total Cost ($)", format="$%.2f", width=120),
                        "Net Weight (kg)":   st.column_config.NumberColumn("Net Weight (kg)", format="%.2f kg", width=120),
                        "Gross Weight (kg)": st.column_config.NumberColumn("Gross Weight (kg)", format="%.2f kg", width=130),
                        "CBM":               st.column_config.NumberColumn("CBM", format="%.3f", width=75),
                    },
                )
                # Rows the user has ticked — read from editor diffs (stable-data pattern:
                # Select lives in edited_rows, not in _state_key or full_df)
                _selected_idxs = {i for i, chg in _edit_map.items()
                                   if chg.get("Select", False)}
            else:
                # Read-only filtered view for selected supplier
                _flt_schema = {
                    "SKU": pd.Series(dtype=str),
                    "Product": pd.Series(dtype=str),
                    "# Cartons": pd.Series(dtype=int),
                    "# Units": pd.Series(dtype=int),
                    "Product Cost ($)": pd.Series(dtype=float),
                    "Service Cost ($)": pd.Series(dtype=float),
                    "Total Cost ($)": pd.Series(dtype=float),
                    "Net Weight (kg)": pd.Series(dtype=float),
                    "Gross Weight (kg)": pd.Series(dtype=float),
                    "CBM": pd.Series(dtype=float),
                }
                _flt_rows = []
                for _row in _full_rows:
                    _sku = _row.get("SKU") or ""
                    if _sup_filter not in sku_supplier_map.get(_sku, []):
                        continue
                    _sc     = sku_supplier_cost_map.get(_sku, {}).get(_sup_filter, {})
                    _nc     = _row["# Cartons"]
                    _cu     = (sku_info.get(_sku, {}).get("carton_units") or 0)
                    _nu     = _cu * _nc
                    _u_mfg  = _sc.get("unit_mfg",   0.0)
                    _u_svc  = _sc.get("unit_svc",   0.0)
                    _u_nw   = _sc.get("unit_nw_kg", 0.0)
                    _flt_pc = round(_u_mfg * _nu, 2)
                    _flt_sc = round(_u_svc * _nu, 2)
                    _flt_rows.append({
                        "SKU":                _sku,
                        "Product":            _row["Product"],
                        "# Cartons":          _nc,
                        "# Units":            _nu,
                        "Product Cost ($)":   _flt_pc,
                        "Service Cost ($)":   _flt_sc,
                        "Total Cost ($)":     round(_flt_pc + _flt_sc, 2),
                        "Net Weight (kg)":    round(_u_nw  * _nu, 2),
                        "Gross Weight (kg)":  0.0,
                        "CBM":                0.0,
                    })
                _flt_df = pd.DataFrame(_flt_rows) if _flt_rows else pd.DataFrame(_flt_schema)
                st.caption(f"Showing SKUs supplied by **{_sup_filter}** (read-only · switch to 'All suppliers' to edit)")
                st.dataframe(
                    _flt_df,
                    use_container_width=True,
                    height=740,
                    hide_index=True,
                    column_config={
                        "Product Cost ($)":  st.column_config.NumberColumn(format="$%.2f"),
                        "Service Cost ($)":  st.column_config.NumberColumn(format="$%.2f"),
                        "Total Cost ($)":    st.column_config.NumberColumn(format="$%.2f"),
                        "Net Weight (kg)":   st.column_config.NumberColumn(format="%.2f kg"),
                        "Gross Weight (kg)": st.column_config.NumberColumn(format="%.2f kg"),
                        "CBM":               st.column_config.NumberColumn(format="%.3f"),
                    },
                )
                _selected_idxs = set()   # no selection in filtered view

            # Effective rows = base state merged with any unsaved cell edits.
            # Used for totals display and Save — always reflects what the user sees.
            def _eff_rows():
                _out = []
                for _i, _r in enumerate(st.session_state[_state_key]):
                    _m = dict(_r)
                    if _i in _edit_map:
                        _m.update({k: v for k, v in _edit_map[_i].items()
                                   if k in ("SKU", "# Cartons")})
                    _out.append(_m)
                return _out

            # Totals — computed from live effective rows, always accurate.
            # When a supplier filter is active, show item-level subtotal for that
            # supplier only (costs/NW from their items; GW and CBM are zeroed).
            _tot_cartons = _tot_units = 0
            _tot_prod = _tot_svc = _tot_nw = _tot_gw = _tot_cbm = 0.0
            _is_filtered = (_sup_filter != "All suppliers")
            for _r in _eff_rows():
                _sku = _r["SKU"]
                if not _sku:
                    continue
                # Skip rows not belonging to the selected supplier
                if _is_filtered and _sup_filter not in sku_supplier_map.get(_sku, []):
                    continue
                _nc   = _safe_int(_r.get("# Cartons"))
                _info = sku_info.get(_sku, {})
                _cu   = _info.get("carton_units", 0) or 0
                _u    = _cu * _nc
                _tot_cartons += _nc
                _tot_units   += _u
                if _is_filtered:
                    # Use item-level costs/NW for this supplier
                    _sc = sku_supplier_cost_map.get(_sku, {}).get(_sup_filter, {})
                    _tot_prod += _sc.get("unit_mfg",   0.0) * _u
                    _tot_svc  += _sc.get("unit_svc",   0.0) * _u
                    _tot_nw   += _sc.get("unit_nw_kg", 0.0) * _u
                    # GW and CBM are whole-carton attributes — not split by supplier
                else:
                    _tot_prod += _info.get("unit_mfg", 0.0) * _u
                    _tot_svc  += _info.get("unit_svc", 0.0) * _u
                    _tot_nw   += _info.get("nw_kg", 0.0) * _nc
                    _tot_gw   += _info.get("gw_kg", 0.0) * _nc
                    _tot_cbm  += _info.get("cbm",   0.0) * _nc

            if _tot_cartons:
                if _is_filtered:
                    _tot_label = f"**📊 {_sup_filter.upper()} SUBTOTAL**"
                    _tot_line  = (
                        f"{_tot_label} · "
                        f"{_tot_cartons} cartons · "
                        f"{_tot_units} units · "
                        f"\\${_tot_prod:.2f} prod cost · "
                        f"\\${_tot_svc:.2f} svc cost · "
                        f"\\${_tot_prod + _tot_svc:.2f} total cost · "
                        f"{_tot_nw:.2f} kg NW"
                    )
                else:
                    _tot_line = (
                        f"**📊 TOTAL** · "
                        f"{_tot_cartons} cartons · "
                        f"{_tot_units} units · "
                        f"\\${_tot_prod:.2f} prod cost · "
                        f"\\${_tot_svc:.2f} svc cost · "
                        f"\\${_tot_prod + _tot_svc:.2f} total cost · "
                        f"{_tot_nw:.2f} kg NW · "
                        f"{_tot_gw:.2f} kg GW · "
                        f"{_tot_cbm:.3f} CBM"
                    )
                st.markdown(_tot_line)

            # ── Buttons ────────────────────────────────────────────────────────
            _sb1, _sb2, _sb3, _ = st.columns([2, 2, 2, 4])
            with _sb1:
                if st.button("💾 Save", type="primary", key=f"prod_save_{ctx}"):
                    if not prod_name.strip():
                        st.error("Production name is required.")
                    else:
                        try:
                            prod_id = save_production({
                                "id":                sel_prod["id"] if sel_prod else None,
                                "name":              prod_name.strip(),
                                "est_start_date":    str(prod_start),
                                "est_delivery_date": str(prod_delivery),
                                "notes":             prod_notes.strip() or None,
                            })
                            save_production_lines(
                                prod_id,
                                [r for r in _eff_rows() if r["SKU"]],
                            )
                            # Clear state so next load re-reads fresh from DB
                            st.session_state.pop(_state_key, None)
                            st.session_state.pop(_ek, None)
                            st.session_state["prod_saved_id"] = prod_id
                            st.success(f"✅ '{prod_name.strip()}' saved.")
                            st.rerun()
                        except Exception as _pe:
                            st.error(f"Save failed: {_pe}")

            with _sb2:
                if st.button("🗑️ Delete Selected",
                             disabled=not _selected_idxs,
                             key=f"prod_del_sel_{ctx}"):
                    st.session_state[_state_key] = [
                        r for i, r in enumerate(st.session_state[_state_key])
                        if i not in _selected_idxs
                    ]
                    st.session_state.pop(_ek, None)   # structural change → reset editor
                    st.rerun()

            with _sb3:
                if sel_prod and st.button("🗑️ Delete", key=f"prod_del_{ctx}"):
                    st.session_state[f"prod_del_confirm_{ctx}"] = True

            if sel_prod and st.session_state.get(f"prod_del_confirm_{ctx}"):
                st.warning(f"Delete **{sel_prod['name']}** and all its lines?")
                _dc1, _dc2, _ = st.columns([2, 2, 6])
                with _dc1:
                    if st.button("Yes, delete", type="primary", key=f"prod_del_yes_{ctx}"):
                        delete_production(sel_prod["id"])
                        st.session_state.pop(f"prod_del_confirm_{ctx}", None)
                        st.session_state.pop("prod_saved_id", None)
                        st.session_state.pop(_state_key, None)
                        st.session_state.pop(_ek, None)
                        st.rerun()
                with _dc2:
                    if st.button("Cancel", key=f"prod_del_no_{ctx}"):
                        st.session_state.pop(f"prod_del_confirm_{ctx}", None)
                        st.rerun()

    with _pcol_form:
        _prod_form(_sel_prod, _all_skus)


# ══════════════════════════════════════════════════════════════════════════════
# INVENTORY SUB-TAB 2 — STOCK TO BE SHIPPED
# ══════════════════════════════════════════════════════════════════════════════
if _page == "ready-to-ship":

    _stock_rows = get_stock_to_be_shipped()

    if not _stock_rows:
        st.info("No stock available. Add productions with SKUs first.")
    else:
        # Strip internal _ fields before display
        _stock_display = [{k: v for k, v in r.items() if not k.startswith("_")}
                          for r in _stock_rows]
        _stock_df = pd.DataFrame(_stock_display)

        # Totals row
        _s_tot_cartons = sum(r["Available Cartons"] for r in _stock_rows)
        _s_tot_units   = sum(r["# Units"] for r in _stock_rows)
        _s_tot_prod    = sum(r["Product Cost ($)"] for r in _stock_rows)
        _s_tot_svc     = sum(r["Service Cost ($)"] for r in _stock_rows)
        _s_tot_nw      = sum(r["Net Weight (kg)"] for r in _stock_rows)
        _s_tot_gw      = sum(r["Gross Weight (kg)"] for r in _stock_rows)
        _s_tot_cbm     = sum(r["CBM"] for r in _stock_rows)

        st.dataframe(
            _stock_df,
            use_container_width=True,
            hide_index=True,
            column_config={
                "SKU":               st.column_config.TextColumn("SKU", width=120),
                "Product":           st.column_config.TextColumn("Product", width=200),
                "Available Cartons": st.column_config.NumberColumn("Available Cartons", width=130),
                "# Units":           st.column_config.NumberColumn("# Units", width=85),
                "Product Cost ($)":  st.column_config.NumberColumn("Product Cost ($)", format="$%.2f", width=130),
                "Service Cost ($)":  st.column_config.NumberColumn("Service Cost ($)", format="$%.2f", width=125),
                "Net Weight (kg)":   st.column_config.NumberColumn("Net Weight (kg)", format="%.2f kg", width=120),
                "Gross Weight (kg)": st.column_config.NumberColumn("Gross Weight (kg)", format="%.2f kg", width=130),
                "CBM":               st.column_config.NumberColumn("CBM", format="%.3f", width=75),
            },
        )
        st.markdown(
            f"**📊 TOTAL** · {_s_tot_cartons} cartons · {_s_tot_units} units · "
            f"\\${_s_tot_prod:.2f} prod cost · \\${_s_tot_svc:.2f} svc cost · "
            f"{_s_tot_nw:.2f} kg NW · {_s_tot_gw:.2f} kg GW · {_s_tot_cbm:.3f} CBM"
        )


# ══════════════════════════════════════════════════════════════════════════════
# INVENTORY SUB-TAB 3 — SHIPMENTS
# ══════════════════════════════════════════════════════════════════════════════
if _page == "shipments":
    # Shipments uses the catalog SKU list for its forms; define it here
    # (it was previously inherited from the Productions tab, which no
    # longer runs first under the lazy nav).
    _all_skus = get_catalog_skus()

    _all_shipments  = get_shipments()
    _ship_names     = [s["name"] for s in _all_shipments]
    _ship_col_list, _ship_col_form = st.columns([1, 3], gap="large")

    with _ship_col_list:
        st.markdown("""<div id="ship-list-nav-marker"></div>
<style>
div:has(#ship-list-nav-marker) ~ div button {
    text-align: left !important;
    justify-content: flex-start !important;
    padding-left: 0.6rem !important;
}
</style>""", unsafe_allow_html=True)
        st.markdown("#### Shipments")
        if st.button("➕ New Shipment", key="new_shipment_btn", use_container_width=True):
            _new_name = get_next_shipment_name()
            _new_id   = save_shipment({"name": _new_name})
            st.session_state["ship_sel_id"] = _new_id
            st.rerun()

        # How the Cash forecast counts each draft / on-the-way shipment (by id)
        try:
            from db.cashflow_module import get_inventory_value_basis as _ship_basis
            _bc = get_conn()
            try:
                _ship_counted = {_e["id"]: _e for _e in _ship_basis(_bc)["incoming"]}
            finally:
                _bc.close()
        except Exception:
            _ship_counted = {}

        _draft_ships    = [_s for _s in _all_shipments if _s["status"] != "shipped"]
        _onway_ships    = [_s for _s in _all_shipments
                           if _s["status"] == "shipped" and not _s.get("received_at")]
        _recv_ships     = [_s for _s in _all_shipments
                           if _s["status"] == "shipped" and _s.get("received_at")]

        for _s in _draft_ships:
            if st.button(f"🟡 {_s['name']}", key=f"ship_sel_{_s['id']}", use_container_width=True):
                st.session_state["ship_sel_id"] = _s["id"]
                st.rerun()

        for _cap_txt, _icon, _group in (("On the way", "🚢", _onway_ships),
                                        ("Received", "🟢", _recv_ships)):
            if _group:
                st.divider()
                st.caption(_cap_txt)
                for _s in _group:
                    _in_rep = (_ship_counted.get(_s["id"], {}).get("status") == "arrived"
                               and _group is _onway_ships)
                    if st.button(f"{_icon} {_s['name']}" + (" · in report" if _in_rep else ""),
                                 key=f"ship_sel_{_s['id']}", use_container_width=True,
                                 help=("Its goods already show in the destination's inventory "
                                       "report: the Cash forecast counts it there, not again."
                                       if _in_rep else None)):
                        st.session_state["ship_sel_id"] = _s["id"]
                        st.rerun()

    _sel_ship_id = st.session_state.get("ship_sel_id")
    _sel_ship    = get_shipment(_sel_ship_id) if _sel_ship_id else None

    @st.fragment
    def _ship_form(sel_ship, all_skus, counted=None):
        if not sel_ship:
            st.info("Select a shipment from the left, or create a new one.")
            return

        _sid    = sel_ship["id"]
        _locked = sel_ship["status"] == "shipped"
        _ctx    = str(_sid)

        # ── Header ────────────────────────────────────────────────────────────
        _sh1, _sh2 = st.columns([2, 2])
        with _sh1:
            _ship_name = st.text_input(
                "Shipment name",
                value=sel_ship["name"],
                disabled=_locked,
                key=f"ship_name_{_ctx}",
            )
        with _sh2:
            _dest_opts  = ["US", "UK", "CA", "China"]
            _dest_cur   = sel_ship.get("destination") or "US"
            _dest_index = _dest_opts.index(_dest_cur) if _dest_cur in _dest_opts else 0
            _ship_dest = st.selectbox(
                "Destination",
                _dest_opts,
                index=_dest_index,
                disabled=_locked,
                key=f"ship_dest_{_ctx}",
            )
        _ship_address = st.text_input(
            "Address",
            value=sel_ship.get("address") or "",
            placeholder="e.g. 1 Commerce Dr, Carlisle, PA 17015, USA",
            max_chars=100,
            disabled=_locked,
            key=f"ship_address_{_ctx}",
        )
        _ship_notes = st.text_input(
            "Notes (optional)",
            value=sel_ship.get("notes") or "",
            disabled=_locked,
            key=f"ship_notes_{_ctx}",
        )

        if _locked:
            st.success("✅ This shipment has been marked as **Shipped** and is locked.")

        # ── Sub-tabs: Edit vs Packing List ────────────────────────────────────
        _ship_edit_tab, _ship_pl_tab = st.tabs(["✏️ Edit Lines", "📋 Packing List"])

        # ── Shared data for both tabs ─────────────────────────────────────────
        if not all_skus:
            st.info("No SKUs in the catalog yet.")
            return

        sku_info   = get_sku_catalog_info()
        # Available per SKU excluding this shipment's own lines
        _avail_map = get_available_per_sku_excluding(_sid)

        # ── PACKING LIST tab ──────────────────────────────────────────────────
        with _ship_pl_tab:
            _pl_rows = get_packing_list(_sid)
            if not _pl_rows:
                st.info("Add lines to the shipment first.")
            else:
                _ship_title   = sel_ship.get("name", "")
                _ship_dest_pl = sel_ship.get("destination") or ""
                st.markdown(
                    f"### 📋 Packing List — {_ship_title}"
                    + (f" · {_ship_dest_pl}" if _ship_dest_pl else "")
                )

                # ── Build flat table: one row per (SKU × item) ────────────────
                # GW and CBM repeat for each item of the same SKU (SKU-level values)
                # NW is per-item: net_wt_g_per_unit × qty / 1000
                _tbl_rows = []
                for _r in _pl_rows:
                    _prod_price = round(_r["mfg_per_unit"] or 0, 2)
                    _svc_price  = round(_r["svc_per_unit"] or 0, 2)
                    _total_unit_cost = round((_r["total_mfg"] or 0) + (_r["total_svc"] or 0), 2)
                    _tbl_rows.append({
                        "Part ID":     _r["part_id"] or "—",
                        "Item":        _r["item_name"] or "—",
                        "Product":     _r["product"],
                        "Ctns":        _r["num_cartons"],
                        "Qty (pcs)":   _r["qty_total"],
                        "Prod Price":      _prod_price,
                        "Svc Price":       _svc_price,
                        "Unit Price":      round(_prod_price + _svc_price, 2),
                        "Total Prod Cost": round(_r["total_mfg"] or 0, 2),
                        "Total Svc Cost":  round(_r["total_svc"] or 0, 2),
                        "Total Unit Cost": _total_unit_cost,
                        "GW (kg)":     _r["total_gw_kg"],
                        "NW (kg)":     round(_r["net_wt_g_per_unit"] * _r["qty_total"] / 1000, 2),
                        "CBM":         _r["total_cbm"],
                        "HS Code (NA)": _r["hst_code_na"],
                        "HS Code (UK)": _r["hst_code_uk"],
                    })

                _pl_df = pd.DataFrame(_tbl_rows)

                # ── Grand totals (SKU-level values deduplicated) ───────────────
                _seen = set()
                _tot_ctns = _tot_gw = _tot_cbm = 0.0
                _tot_qty = _tot_nw = _tot_cost = 0.0
                for _r in _pl_rows:
                    if _r["sku"] not in _seen:
                        _seen.add(_r["sku"])
                        _tot_ctns += _r["num_cartons"]
                        _tot_gw   += _r["total_gw_kg"]
                        _tot_cbm  += _r["total_cbm"]
                    _tot_qty += _r["qty_total"]
                    _tot_nw  += round(_r["net_wt_g_per_unit"] * _r["qty_total"] / 1000, 2)
                    _tot_cost += (_r["total_mfg"] or 0) + (_r["total_svc"] or 0)

                st.markdown(
                    f"**{int(_tot_ctns)} Ctns · {int(_tot_qty)} pcs · "
                    f"GW {_tot_gw:.2f} kg · NW {_tot_nw:.2f} kg · {_tot_cbm:.3f} CBM · "
                    f"Total Cost ${_tot_cost:,.2f}**"
                )

                _no_items = [r["Item"] for r in _tbl_rows if r["Item"] == "—"]
                if _no_items:
                    st.warning(
                        f"⚠️ {len(_no_items)} line(s) have no items linked. "
                        "Set Part 1 / Part 2 (their components) for those products in Catalog › Products."
                    )

                st.dataframe(
                    _pl_df,
                    hide_index=True,
                    use_container_width=True,
                    column_config={
                        "Part ID":       st.column_config.TextColumn("Part ID",     width=110),
                        "Item":          st.column_config.TextColumn("Item",        width=180),
                        "Product":       st.column_config.TextColumn("Product",     width=260),
                        "Ctns":          st.column_config.NumberColumn("Ctns",      format="%d",      width=65),
                        "Qty (pcs)":     st.column_config.NumberColumn("Qty (pcs)", format="%d",      width=90),
                        "Prod Price":      st.column_config.NumberColumn("Prod Price",      format="$%.2f", width=95,
                                              help="Manufacturer cost per unit"),
                        "Svc Price":       st.column_config.NumberColumn("Svc Price",       format="$%.2f", width=95,
                                              help="Service cost per unit"),
                        "Unit Price":      st.column_config.NumberColumn("Unit Price",      format="$%.2f", width=95,
                                              help="Prod Price + Svc Price per unit"),
                        "Total Prod Cost": st.column_config.NumberColumn("Total Prod Cost", format="$%.2f", width=115,
                                              help="Prod Price × Qty"),
                        "Total Svc Cost":  st.column_config.NumberColumn("Total Svc Cost",  format="$%.2f", width=110,
                                              help="Svc Price × Qty"),
                        "Total Unit Cost": st.column_config.NumberColumn("Total Unit Cost", format="$%.2f", width=115,
                                              help="Total Prod + Total Svc"),
                        "GW (kg)":       st.column_config.NumberColumn("GW (kg)",   format="%.2f",    width=90),
                        "NW (kg)":       st.column_config.NumberColumn("NW (kg)",   format="%.2f",    width=90),
                        "CBM":           st.column_config.NumberColumn("CBM",       format="%.3f",    width=75),
                        "HS Code (NA)":  st.column_config.TextColumn("HS Code (NA)", width=115),
                        "HS Code (UK)":  st.column_config.TextColumn("HS Code (UK)", width=115),
                    },
                )

                st.caption(
                    "GW = gross weight per SKU (all cartons) · "
                    "NW = net item weight for customs declaration · "
                    "GW/NW repeat per row when a SKU has multiple items · "
                    "Prod Price = manufacturer cost/unit · Svc Price = service cost/unit "
                    "(item currency, usually USD)"
                )

                # ── Download CSV ───────────────────────────────────────────────
                st.download_button(
                    "⬇️ Download Packing List CSV",
                    data=_pl_df.to_csv(index=False),
                    file_name=f"packing_list_{_ship_title}.csv",
                    mime="text/csv",
                    key=f"dl_pl_{_sid}",
                )

        # ── EDIT LINES tab ────────────────────────────────────────────────────
        with _ship_edit_tab:

            def _make_ship_row(sku, num_cartons):
                info  = sku_info.get(sku or "", {})
                cu    = info.get("carton_units", 0) or 0
                units = cu * num_cartons
                avail = _avail_map.get(sku, 0) if sku else 0
                return {
                    "SKU":               sku or "",
                    "# Cartons":         num_cartons,
                    "Available":         avail,
                    "Product":           info.get("name", "") if sku else "",
                    "# Units":           units,
                    "Product Cost ($)":  round(info.get("unit_mfg", 0.0) * units, 2),
                    "Service Cost ($)":  round(info.get("unit_svc", 0.0) * units, 2),
                    "Net Weight (kg)":   round(info.get("nw_kg", 0.0) * num_cartons, 2),
                    "Gross Weight (kg)": round(info.get("gw_kg", 0.0) * num_cartons, 2),
                    "CBM":               round(info.get("cbm",  0.0) * num_cartons, 3),
                }

            _sstate_key = f"ship_lines_state_{_ctx}"
            _sek        = f"ship_lines_ed_{_ctx}"

            def _safe_int_s(v):
                try:
                    return 0 if v is None or (isinstance(v, float) and pd.isna(v)) else int(v)
                except (TypeError, ValueError):
                    return 0

            if _sstate_key not in st.session_state:
                _db_lines = get_shipment_lines(_sid)
                st.session_state[_sstate_key] = [
                    {"SKU": ln["sku"] or "", "# Cartons": int(ln["num_cartons"] or 0)}
                    for ln in _db_lines
                ]

            # Selective stable-data:
            #   • Carton edits  → absorbed immediately → computed columns update, validation runs
            #   • SKU-only edits → stay in _sedit_map  → base df unchanged → no scroll reset
            #   • Structural (add/delete) → absorbed immediately
            _sdiffs    = st.session_state.get(_sek, {})
            _sedit_map = {int(k): v for k, v in (_sdiffs.get("edited_rows") or {}).items()}
            _sdel_base = set(_sdiffs.get("deleted_rows") or [])
            _sadded    = _sdiffs.get("added_rows") or []

            _has_carton_edit = any("# Cartons" in chg for chg in _sedit_map.values())

            if _sdel_base or _sadded or _has_carton_edit:
                # Absorb everything for this rerun (SKU + carton + structural)
                _ss = {i: dict(r) for i, r in enumerate(st.session_state[_sstate_key])
                       if i not in _sdel_base}
                for _ri, _chg in _sedit_map.items():
                    if _ri in _ss:
                        _ss[_ri].update({k: v for k, v in _chg.items()
                                         if k in ("SKU", "# Cartons")})
                _smerged = [_ss[k] for k in sorted(_ss)]
                for _a in _sadded:
                    _smerged.append({
                        "SKU":       str(_a.get("SKU") or "").strip(),
                        "# Cartons": _safe_int_s(_a.get("# Cartons")),
                    })
                st.session_state[_sstate_key] = _smerged
                st.session_state.pop(_sek, None)
                _sedit_map = {}

            _scur_list = st.session_state[_sstate_key]

            _SSCHEMA = {
                "Select": pd.Series(dtype=bool),
                "SKU": pd.Series(dtype=str), "# Cartons": pd.Series(dtype=int),
                "Available": pd.Series(dtype=int),
                "Product": pd.Series(dtype=str), "# Units": pd.Series(dtype=int),
                "Product Cost ($)": pd.Series(dtype=float),
                "Service Cost ($)": pd.Series(dtype=float),
                "Net Weight (kg)": pd.Series(dtype=float),
                "Gross Weight (kg)": pd.Series(dtype=float),
                "CBM": pd.Series(dtype=float),
            }
            _sfull_rows = [{"Select": False, **_make_ship_row(r["SKU"], _safe_int_s(r.get("# Cartons")))}
                           for r in _scur_list]
            _sfull_df   = pd.DataFrame(_sfull_rows) if _sfull_rows else pd.DataFrame(_SSCHEMA)

            # Select is editable; everything else except SKU and # Cartons is computed/read-only
            _SCOMPUTED = ["Available", "Product", "# Units", "Product Cost ($)",
                          "Service Cost ($)", "Net Weight (kg)", "Gross Weight (kg)", "CBM"]

            # Rows checked in the Select column (for Delete Selected)
            _selected_idxs = {i for i, chg in _sedit_map.items() if chg.get("Select")}

            # Effective rows = absorbed state + any pending SKU-only edits
            def _seff_rows():
                _out = []
                for _i, _r in enumerate(st.session_state[_sstate_key]):
                    _m = dict(_r)
                    if _i in _sedit_map:
                        _m.update({k: v for k, v in _sedit_map[_i].items()
                                   if k in ("SKU", "# Cartons")})
                    _out.append(_m)
                return _out

            # Validation (live — runs whenever carton change triggers a rerun)
            _val_errors = []
            for _vrow in _seff_rows():
                _vsku = str(_vrow.get("SKU") or "").strip()
                _vnc  = _safe_int_s(_vrow.get("# Cartons"))
                if not _vsku or _vnc <= 0:
                    continue
                _vmax = _avail_map.get(_vsku, 0)
                if _vnc > _vmax:
                    _val_errors.append(
                        f"🚫 **{_vsku}**: {_vnc} cartons requested — only **{_vmax}** available"
                    )
            _has_errors = bool(_val_errors)
            for _ve in _val_errors:
                st.error(_ve)

            _ship_col_cfg = {
                "Select":            st.column_config.CheckboxColumn("✔", default=False, width=40),
                "SKU":               st.column_config.SelectboxColumn("SKU", options=all_skus, required=True, width=150),
                "# Cartons":         st.column_config.NumberColumn("# Cartons", min_value=0, step=1, width=100),
                "Available":         st.column_config.NumberColumn("Available Stock", width=115),
                "Product":           st.column_config.TextColumn("Product", width=220),
                "# Units":           st.column_config.NumberColumn("# Units", width=80),
                "Product Cost ($)":  st.column_config.NumberColumn("Product Cost ($)", format="$%.2f", width=125),
                "Service Cost ($)":  st.column_config.NumberColumn("Service Cost ($)", format="$%.2f", width=120),
                "Net Weight (kg)":   st.column_config.NumberColumn("Net Weight (kg)", format="%.2f kg", width=120),
                "Gross Weight (kg)": st.column_config.NumberColumn("Gross Weight (kg)", format="%.2f kg", width=130),
                "CBM":               st.column_config.NumberColumn("CBM", format="%.3f", width=75),
            }

            if _locked:
                st.dataframe(
                    _sfull_df.drop(columns=["Select"], errors="ignore"),
                    use_container_width=True,
                    hide_index=True,
                    height=800,
                    column_config={k: v for k, v in _ship_col_cfg.items() if k != "Select"},
                )
            else:
                st.data_editor(
                    _sfull_df,
                    use_container_width=True,
                    num_rows="dynamic",
                    key=_sek,
                    disabled=_SCOMPUTED,
                    height=800,
                    column_config=_ship_col_cfg,
                )
                if st.button(
                    "🗑️ Delete Selected",
                    key=f"ship_del_sel_{_ctx}",
                    disabled=not _selected_idxs,
                    help="Check ✔ on rows you want to remove, then click here",
                ):
                    st.session_state[_sstate_key] = [
                        r for i, r in enumerate(st.session_state[_sstate_key])
                        if i not in _selected_idxs
                    ]
                    st.session_state.pop(_sek, None)
                    st.rerun()

            # ── Totals ────────────────────────────────────────────────────────
            _stot_cartons = _stot_units = 0
            _stot_prod = _stot_svc = _stot_nw = _stot_gw = _stot_cbm = 0.0
            for _r in _seff_rows():
                _sku_t = _r.get("SKU") or ""
                if not _sku_t:
                    continue
                _nc_t  = _safe_int_s(_r.get("# Cartons"))
                _inf_t = sku_info.get(_sku_t, {})
                _cu_t  = _inf_t.get("carton_units", 0) or 0
                _u_t   = _cu_t * _nc_t
                _stot_cartons += _nc_t
                _stot_units   += _u_t
                _stot_prod    += _inf_t.get("unit_mfg", 0.0) * _u_t
                _stot_svc     += _inf_t.get("unit_svc", 0.0) * _u_t
                _stot_nw      += _inf_t.get("nw_kg", 0.0) * _nc_t
                _stot_gw      += _inf_t.get("gw_kg", 0.0) * _nc_t
                _stot_cbm     += _inf_t.get("cbm",   0.0) * _nc_t
            if _stot_cartons:
                st.markdown(
                    f"**📊 TOTAL** · {_stot_cartons} cartons · {_stot_units} units · "
                    f"\\${_stot_prod:.2f} prod cost · \\${_stot_svc:.2f} svc cost · "
                    f"{_stot_nw:.2f} kg NW · {_stot_gw:.2f} kg GW · {_stot_cbm:.3f} CBM"
                )

            # ── Create Labels (always available) ──────────────────────────────
            st.divider()
            _lbl_col, _csv_col, _cmkg_col, _wfs_col, _ = st.columns([2, 2, 2, 2, 2])

            # Shared lines for both buttons
            if _locked:
                _export_lines = get_shipment_lines(_sid)
            else:
                _export_lines = [
                    {"sku": r.get("SKU", ""), "num_cartons": _safe_int_s(r.get("# Cartons"))}
                    for r in _seff_rows() if r.get("SKU")
                ]

            with _lbl_col:
                _lbl_ship = {
                    "name":        sel_ship.get("name", ""),
                    "destination": _ship_dest if not _locked else (sel_ship.get("destination") or ""),
                    "address":     _ship_address if not _locked else (sel_ship.get("address") or ""),
                }
                _lbl_pdf = generate_carton_labels_pdf(_lbl_ship, _export_lines, sku_info)
                st.download_button(
                    "🏷️ Create Labels",
                    data=_lbl_pdf,
                    file_name=f"{sel_ship['name']}_labels.pdf",
                    mime="application/pdf",
                    key=f"ship_labels_{_ctx}",
                    use_container_width=True,
                )

            with _csv_col:
                # Box content CSV (inches + lbs)
                _CM_TO_IN = 0.393701
                _KG_TO_LB = 2.20462
                _csv_rows = []
                for _lr in _export_lines:
                    _lsku = (_lr.get("sku") or "").strip()
                    _lnc  = int(_lr.get("num_cartons") or 0)
                    if not _lsku or _lnc <= 0:
                        continue
                    _inf  = sku_info.get(_lsku, {})
                    _cu   = int(_inf.get("carton_units") or 0)
                    _csv_rows.append({
                        "Merchant SKU":    _lsku,
                        "Quantity":        _cu * _lnc,
                        "Units per box":   _cu,
                        "Number of boxes": _lnc,
                        "Box length (in)": round((_inf.get("length_cm") or 0.0) * _CM_TO_IN, 2),
                        "Box width (in)":  round((_inf.get("width_cm")  or 0.0) * _CM_TO_IN, 2),
                        "Box height (in)": round((_inf.get("height_cm") or 0.0) * _CM_TO_IN, 2),
                        "Box weight (lb)": round((_inf.get("gw_kg")     or 0.0) * _KG_TO_LB, 2),
                    })
                _csv_bytes = pd.DataFrame(_csv_rows).to_csv(index=False).encode()
                st.download_button(
                    "📦 Box Content CSV (in/lb)",
                    data=_csv_bytes,
                    file_name=f"{sel_ship['name']}_box_content.csv",
                    mime="text/csv",
                    key=f"ship_csv_{_ctx}",
                    use_container_width=True,
                )

            with _cmkg_col:
                # Box content CSV (cm + kg)
                _cmkg_rows = []
                for _lr in _export_lines:
                    _lsku = (_lr.get("sku") or "").strip()
                    _lnc  = int(_lr.get("num_cartons") or 0)
                    if not _lsku or _lnc <= 0:
                        continue
                    _inf  = sku_info.get(_lsku, {})
                    _cu   = int(_inf.get("carton_units") or 0)
                    _cmkg_rows.append({
                        "Merchant SKU":    _lsku,
                        "Quantity":        _cu * _lnc,
                        "Units per box":   _cu,
                        "Number of boxes": _lnc,
                        "Box length (cm)": round(_inf.get("length_cm") or 0.0, 2),
                        "Box width (cm)":  round(_inf.get("width_cm")  or 0.0, 2),
                        "Box height (cm)": round(_inf.get("height_cm") or 0.0, 2),
                        "Box weight (kg)": round(_inf.get("gw_kg")     or 0.0, 2),
                    })
                _cmkg_bytes = pd.DataFrame(_cmkg_rows).to_csv(index=False).encode()
                st.download_button(
                    "📦 Box Content CSV (cm/kg)",
                    data=_cmkg_bytes,
                    file_name=f"{sel_ship['name']}_box_content_cmkg.csv",
                    mime="text/csv",
                    key=f"ship_cmkg_{_ctx}",
                    use_container_width=True,
                )

            with _wfs_col:
                # WFS box content — Excel (.xlsx) so Product ID leading zeros are preserved
                import io as _io
                from openpyxl import Workbook as _WB
                from openpyxl.styles import numbers as _opxl_num

                _WFS_HEADERS = [
                    "Product type ID",
                    "Product ID",
                    "SKU",
                    "Item name",
                    "Item Qty (Total # of Sellable Units)",
                    "Vendor pack Qty (# of Cases)",
                    "Inner pack Qty (Sellable Units per Case)",
                ]
                _wb = _WB()
                _ws = _wb.active
                _ws.append(_WFS_HEADERS)

                _bad_gtin = []
                for _lr in _export_lines:
                    _lsku = (_lr.get("sku") or "").strip()
                    _lnc  = int(_lr.get("num_cartons") or 0)
                    if not _lsku or _lnc <= 0:
                        continue
                    _inf  = sku_info.get(_lsku, {})
                    _cu   = int(_inf.get("carton_units") or 0)
                    _product_id = gtin14(_inf.get("upc"))
                    if not _product_id:
                        _bad_gtin.append(_lsku)
                    _ws.append([
                        "GTIN",
                        _product_id,
                        _lsku,
                        _inf.get("name") or "",
                        _cu * _lnc,
                        _lnc,
                        _cu,
                    ])

                # Force Product ID column (col B = 2) to text so Excel
                # preserves leading zeros
                for _cell in _ws["B"][1:]:   # skip header
                    _cell.number_format = "@"

                _wfs_buf = _io.BytesIO()
                _wb.save(_wfs_buf)
                _wfs_buf.seek(0)

                st.download_button(
                    "📦 Box Content CSV WFS",
                    data=_wfs_buf.getvalue(),
                    file_name=f"{sel_ship['name']}_box_content_wfs.xlsx",
                    mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    key=f"ship_wfs_{_ctx}",
                    use_container_width=True,
                )
                if _bad_gtin:
                    st.warning(
                        "No valid UPC/GTIN in the catalog for "
                        + ", ".join(_bad_gtin)
                        + " — its Product ID cell is empty. Fix the UPC in "
                        "Catalog before uploading to Walmart."
                    )

            # ── Buttons ───────────────────────────────────────────────────────
            if not _locked:
                _sb1, _sb2, _sb3, _ = st.columns([2, 2, 2, 4])
                with _sb1:
                    if st.button("💾 Save", type="primary", key=f"ship_save_{_ctx}",
                                 disabled=_has_errors,
                                 help="Fix carton errors before saving" if _has_errors else None):
                        try:
                            save_shipment({
                                "id":          _sid,
                                "name":        _ship_name.strip(),
                                "destination": _ship_dest.strip() or None,
                                "address":     _ship_address.strip() or None,
                                "notes":       _ship_notes.strip() or None,
                            })
                            _lines_to_save = [
                                {**r, "# Cartons": min(
                                    _safe_int_s(r.get("# Cartons")),
                                    _avail_map.get(str(r.get("SKU") or "").strip(), 0)
                                )}
                                for r in _seff_rows() if r.get("SKU")
                            ]
                            save_shipment_lines(_sid, _lines_to_save)
                            st.session_state.pop(_sstate_key, None)
                            st.session_state.pop(_sek, None)
                            st.success("✅ Shipment saved.")
                            st.rerun()
                        except Exception as _se:
                            st.error(f"Save failed: {_se}")

                with _sb2:
                    if st.button("✅ Mark as Shipped", key=f"ship_mark_{_ctx}"):
                        st.session_state[f"ship_confirm_{_ctx}"] = True
                        st.rerun()

                with _sb3:
                    if st.button("🗑️ Delete", key=f"ship_del_{_ctx}"):
                        st.session_state[f"ship_del_confirm_{_ctx}"] = True
                        st.rerun()

                if st.session_state.get(f"ship_confirm_{_ctx}"):
                    st.warning("Mark as **Shipped**? This cannot be undone. It then counts as "
                               "on the way (🚢) until you mark it received — from today, so mark "
                               "it on the day it really leaves.")
                    _mc1, _mc2, _ = st.columns([2, 2, 6])
                    with _mc1:
                        if st.button("Yes, ship it", type="primary", key=f"ship_yes_{_ctx}"):
                            try:
                                save_shipment_lines(_sid, [r for r in _seff_rows() if r.get("SKU")])
                                mark_shipped(_sid)
                                st.session_state.pop(f"ship_confirm_{_ctx}", None)
                                st.session_state.pop(_sstate_key, None)
                                st.session_state.pop(_sek, None)
                                st.success("🚢 Shipment marked as shipped.")
                                st.rerun()
                            except Exception as _me:
                                st.error(f"Mark-as-shipped failed: {_me}")
                    with _mc2:
                        if st.button("Cancel", key=f"ship_cancel_{_ctx}"):
                            st.session_state.pop(f"ship_confirm_{_ctx}", None)
                            st.rerun()

                if st.session_state.get(f"ship_del_confirm_{_ctx}"):
                    st.warning(f"Delete **{sel_ship['name']}**?")
                    _dc1, _dc2, _ = st.columns([2, 2, 6])
                    with _dc1:
                        if st.button("Yes, delete", type="primary", key=f"ship_del_yes_{_ctx}"):
                            delete_shipment(_sid)
                            st.session_state.pop("ship_sel_id", None)
                            st.session_state.pop(_sstate_key, None)
                            st.session_state.pop(_sek, None)
                            st.rerun()
                    with _dc2:
                        if st.button("Cancel", key=f"ship_del_no_{_ctx}"):
                            st.session_state.pop(f"ship_del_confirm_{_ctx}", None)
                            st.rerun()
            else:
                # Shipped: on the way until marked received. Until then the Cash
                # forecast adds it to the stock value, unless its goods already
                # show in the destination's inventory report.
                if sel_ship.get("received_at"):
                    st.success(f"🟢 Received (marked {sel_ship['received_at'][:10]}). The "
                               f"inventory reports hold its goods.")
                    if st.button("↩️ Not received yet", key=f"ship_unrecv_{_ctx}"):
                        mark_received(_sid, False)
                        st.rerun()
                else:
                    _shipped_on = (sel_ship.get("updated_at") or "")[:10]
                    _cnt = (counted or {}).get(_sid, {})
                    _where = (f"{LOCATIONS.get(_cnt['seen'][0], {}).get('label', _cnt['seen'][0])} "
                              f"report of {_cnt['seen'][1]}" if _cnt.get("seen") else "")
                    if _cnt.get("status") == "arrived":
                        _how = (f"Its goods already show in the {_where}, so the Cash forecast "
                                f"counts it through that report, not on top of it. Mark it "
                                f"received once it is received there.")
                    else:
                        _how = ("Until its goods show in the destination's inventory report, the "
                                "Cash forecast adds it"
                                + (f" (${_cnt['value']:,.0f})" if _cnt.get("value") else "")
                                + " to the stock value. Once they are in, upload that report and "
                                "mark it received.")
                    st.info(
                        "🚢 On the way" + (f" — marked shipped on {_shipped_on}" if _shipped_on
                                          else "") + ". " + _how)
                    from db.cashflow_module import goes_to_spm as _to_spm
                    if (sel_ship.get("destination") or "").strip().upper() == "CA" \
                            and _cnt.get("status") not in ("arrived", "partial"):
                        st.caption(f"🇨🇦 Canada: {_CA_CUSTOMS_NOTE}. Until then the Cash "
                                   f"forecast counts it from this shipment, and the Stock "
                                   f"overview shows it in FBA CA.")
                    if (sel_ship.get("destination") or "").strip().upper() == "UK" \
                            and _to_spm(sel_ship.get("name"), sel_ship.get("address")) \
                            and _cnt.get("status") != "arrived":
                        st.caption(f"🇬🇧 SPM: {_UK_SPM_NOTE}. Until then the Stock overview "
                                   f"shows it in 3PL UK.")
                    if st.button("📥 Mark as received", type="primary", key=f"ship_recv_{_ctx}"):
                        mark_received(_sid)
                        st.rerun()
                # Freight / duty paid → Finance › Stock value counts them.
                # Each box saves its own flag (callback); each run shows what is saved.
                from db.stock_value import set_paid as _set_paid

                def _ship_tick(_id, _which, _key):
                    _set_paid(_id, **{_which: bool(st.session_state[_key])})
                _pc1, _pc2, _ = st.columns([2, 2, 6])
                for _pcol, _which, _lbl in ((_pc1, "freight_paid", "Freight paid"),
                                            (_pc2, "duty_paid", "Duty paid")):
                    _pk = f"ship_{_which}_{_ctx}_{_sid}"
                    st.session_state[_pk] = bool(sel_ship.get(_which))
                    _pcol.checkbox(_lbl, key=_pk, on_change=_ship_tick,
                                   args=(_sid, _which, _pk))
                st.caption(f"Freight and duty of the units still held count in "
                           f"{_nav_where('stock-value')} once ticked; enter the actual "
                           f"bills there. Canada: duty is in the freight.")

    with _ship_col_form:
        _ship_form(_sel_ship, _all_skus, _ship_counted)


    # ── RETURNS ───────────────────────────────────────────────────────────────
if _page == "returns":

    # Result of the last import survives the st.rerun() that resets the uploader
    _ret_msg = st.session_state.pop("ret_import_msg", None)
    if _ret_msg:
        st.success(_ret_msg)

    # ── Upload ────────────────────────────────────────────────────────────
    with st.expander("📤 Upload Returns CSV", expanded=False):
        st.markdown(
            "Download the **FBA Customer Returns** report from Seller Central "
            "(*Reports → Fulfillment → Customer Concessions → FBA Customer Returns*).  \n"
            "The country is **auto-detected** from the Fulfillment Center ID — "
            "just pick the region (NA or EU) as a fallback for unrecognised FCs."
        )
        _ru1, _ru2, _ru3, _ru4 = st.columns([2, 2, 2, 1])
        with _ru4:
            _ret_upload_region = st.selectbox(
                "Region",
                options=["NA", "EU"],
                key="ret_region_hint",
                help="Only used as a fallback when the FC code cannot be mapped to a country.",
            )
        with _ru2:
            _ret_rpt_from = st.date_input(
                "Report from",
                value=date.today().replace(day=1),
                key="ret_rpt_from",
                help="Start date of the report period you downloaded from Seller Central.",
            )
        with _ru3:
            _ret_rpt_to = st.date_input(
                "Report to",
                value=date.today(),
                key="ret_rpt_to",
                help="End date of the report period you downloaded from Seller Central.",
            )
        with _ru1:
            _ret_file = st.file_uploader(
                "Choose CSV file",
                type=["csv", "txt"],
                key=f"ret_upload_{st.session_state.get('ret_upload_key', 0)}",
            )
        if _ret_file is not None:
            if st.button("⬆️ Import Returns", key="ret_import_btn", type="primary"):
                try:
                    _ret_df = pd.read_csv(_ret_file, sep=None, engine="python",
                                          encoding_errors="replace")
                    _ret_imported, _ret_warns, _ret_new = import_returns_csv(
                        _ret_df, _ret_upload_region,
                        report_from=str(_ret_rpt_from),
                        report_to=str(_ret_rpt_to),
                    )
                    if _ret_warns:
                        # Shown now; the page stays put so the user can read them
                        st.warning(f"⚠️ {'; '.join(_ret_warns[:5])}")
                    if not _ret_imported:
                        st.info("No return rows found in the file.")
                    else:
                        _ret_dup = _ret_imported - _ret_new
                        _ret_done = (
                            f"✅ Read {_ret_imported:,} return rows "
                            f"({_ret_upload_region} · {_ret_rpt_from} → {_ret_rpt_to}): "
                            f"**{_ret_new:,} new**"
                            + (f", {_ret_dup:,} were already stored and were updated, "
                               f"not added twice." if _ret_dup else ".")
                        )
                        st.session_state["ret_upload_key"] = st.session_state.get("ret_upload_key", 0) + 1
                        if _ret_warns:
                            # No rerun, so the warnings above stay on screen with the result
                            st.success(_ret_done)
                        else:
                            st.session_state["ret_import_msg"] = _ret_done
                            st.rerun()
                except Exception as _re:
                    st.error(f"Import failed: {_re}")

        st.divider()
        st.markdown("**🗑️ Danger Zone**")
        if st.button("Delete All Returns Data", key="ret_del_all_btn",
                     help="Permanently removes every return record from the database."):
            st.session_state["ret_del_all_confirm"] = True

        if st.session_state.get("ret_del_all_confirm"):
            st.warning("This will permanently delete **all** returns records. Are you sure?")
            _rd1, _rd2, _ = st.columns([2, 2, 6])
            with _rd1:
                if st.button("Yes, delete all", type="primary", key="ret_del_all_yes"):
                    _deleted = clear_all_returns()
                    st.session_state.pop("ret_del_all_confirm", None)
                    st.success(f"✅ Deleted {_deleted:,} records.")
                    st.rerun()
            with _rd2:
                if st.button("Cancel", key="ret_del_all_cancel"):
                    st.session_state.pop("ret_del_all_confirm", None)
                    st.rerun()

    # ── Stored data coverage (what is in the database, not the last upload) ──
    _ret_cov_all = get_returns_coverage()
    if _ret_cov_all:
        _cov_parts = []
        for _rg in ("NA", "EU"):
            _m = _ret_cov_all.get(_rg)
            if _m and _m.get("first") and _m.get("last"):
                _cov_parts.append(
                    f"**{_rg}** {_m['first']} → {_m['last']} ({_m['rows']:,} returns"
                    + (f", last upload {_m['last_imported'][:10]}" if _m.get("last_imported") else "")
                    + ")"
                )
        if _cov_parts:
            st.info("📅 Returns stored: " + " &nbsp;|&nbsp; ".join(_cov_parts))

    st.divider()

    # ── Filters ───────────────────────────────────────────────────────────
    _ret_min_date, _ret_max_date = get_returns_date_range()

    _ret_f1, _ret_f2, _ret_f3, _ret_f4, _ = st.columns([1.5, 2, 2, 2, 2])
    with _ret_f1:
        _ret_region_filter = st.selectbox(
            "Region",
            options=["All", "NA", "EU"],
            key="ret_region_sel",
        )
    with _ret_f2:
        _ret_avail_countries = get_available_countries(   # countries orders were sold in
            _ret_region_filter if _ret_region_filter != "All" else None)
        _country_options = ["All"] + [
            f"{COUNTRY_FLAG.get(c, '')} {c}"
            for c in _ret_avail_countries
        ]
        _ret_country_disp = st.selectbox(
            "Country",
            options=_country_options,
            key="ret_country_sel",
        )
        # Strip flag prefix back to code
        _ret_country = None if _ret_country_disp == "All" else _ret_country_disp.split()[-1]
    with _ret_f3:
        _ret_start = st.date_input(
            "From",
            value=date.fromisoformat(_ret_min_date) if _ret_min_date else date.today() - timedelta(days=90),
            key="ret_start_date",
        )
    with _ret_f4:
        _ret_end = st.date_input(
            "To",
            value=date.fromisoformat(_ret_max_date) if _ret_max_date else date.today(),
            key="ret_end_date",
        )

    # ── Country breakdown mini-table ───────────────────────────────────────
    _ret_country_df = get_return_country_breakdown(str(_ret_start), str(_ret_end))
    if not _ret_country_df.empty:
        with st.expander("🌍 Returns by Country", expanded=False):
            st.caption("Orders placed in the selected period, by the country they were sold in "
                       "(all regions with returns uploaded). Returns are the returns of those orders.")
            st.dataframe(
                _ret_country_df,
                use_container_width=True,
                hide_index=True,
                column_config={
                    "Country":       st.column_config.TextColumn("Country",        width=90),
                    "Units Sold":    st.column_config.NumberColumn("Units Sold",    format="%d", width=90),
                    "Returns":       st.column_config.NumberColumn("Returns",       width=75),
                    "Rate %":        st.column_config.NumberColumn("Rate %",        format="%.1f%%", width=75),
                    "🔴 Amazon":     st.column_config.NumberColumn("🔴 Amazon",     width=90),
                    "🟠 Mfg Defect": st.column_config.NumberColumn("🟠 Mfg Defect", width=110),
                    "⚪ Customer":   st.column_config.NumberColumn("⚪ Customer",    width=100),
                    "Other":         st.column_config.NumberColumn("Other",          width=65),
                },
            )

    st.divider()

    # ── Report ────────────────────────────────────────────────────────────
    _ret_report = get_return_rate_report(
        region=_ret_region_filter if _ret_region_filter != "All" else None,
        country=_ret_country,
        start_date=str(_ret_start),
        end_date=str(_ret_end),
    )

    # What the period numbers can and can't see
    _ret_ctx = get_return_period_context(
        region=_ret_region_filter if _ret_region_filter != "All" else None,
        country=_ret_country,
        start_date=str(_ret_start),
        end_date=str(_ret_end),
    )
    _ret_missing = _ret_ctx["missing_regions"]
    _brk = get_breakage_report(
        region=_ret_region_filter if _ret_region_filter != "All" else None,
        country=_ret_country,
        start_date=str(_ret_start),
        end_date=str(_ret_end),
    )

    if _ret_report.empty:
        if not _ret_ctx["returns_stored"]:
            st.info("No returns uploaded yet. Upload a returns CSV to get started.")
        else:
            _ret_msgs = []
            for _rg in _ret_missing:
                _ret_msgs.append(f"No {_rg} returns uploaded yet — upload the {_rg} FBA Customer "
                                 f"Returns report; {_rg} orders are left out until then.")
            _ret_have = [_rg for _rg in _ret_ctx["coverage"] if _rg not in _ret_missing]
            if _ret_have:
                _ret_e = (f"No {' / '.join(_ret_have)} orders found for these filters placed "
                          f"{_ret_start} → {_ret_end}."
                          + (f" {' / '.join(_ret_have)} orders are uploaded through "
                             f"{_ret_ctx['orders_to']}." if _ret_ctx["orders_to"] else ""))
                if _ret_ctx["unmatched"]:
                    _ret_e += (f" {_ret_ctx['unmatched']:,} returns received in this period belong to "
                               "orders that aren't uploaded — upload the All Orders report that covers them "
                               "(Sales › Units sold → Import).")
                _ret_msgs.append(_ret_e)
            elif not _ret_missing:
                _ret_msgs.append("The selected Region and Country don't overlap — pick a country in "
                                 "that region, or set Region to All.")
            st.info("  \n".join(_ret_msgs))
    else:
        # Summary KPIs
        _ret_total_returned = int(_ret_report["Returns"].sum())
        _ret_total_sold     = int(_ret_report["Units Sold"].sum())
        _ret_overall_rate   = round(_ret_total_returned / _ret_total_sold * 100, 1) if _ret_total_sold else 0.0
        _ret_amazon_cnt     = int(_ret_report["🔴 Amazon"].sum())
        _ret_defect_cnt     = int(_ret_report["🟠 Mfg Defect"].sum())
        _ret_cust_cnt       = int(_ret_report["⚪ Customer"].sum())

        _rk1, _rk2, _rk3, _rk4, _rk5 = st.columns(5)
        _rk1.metric("Units Sold",        f"{_ret_total_sold:,}",
                    help=f"Units ordered {_ret_start} → {_ret_end} (order date), "
                         "Amazon channels, cancelled lines excluded.")
        _rk2.metric("Returned",          f"{_ret_total_returned:,}",
                    help="Units from those orders that came back — whenever they were returned, "
                         "even after the To date.")
        _rk3.metric("Return Rate",       f"{_ret_overall_rate}%",
                    help="Returned ÷ Units Sold, for the same orders.")
        _rk4.metric("🔴 Contact Amazon", f"{_ret_amazon_cnt:,}")
        _rk5.metric("🟠 Mfg Defects",   f"{_ret_defect_cnt:,}")

        _ret_notes = [
            f"Orders placed **{_ret_start} → {_ret_end}** and the returns of those same orders. "
            f"By return date instead, {_ret_ctx['received_in_period']:,} returns were received "
            "in this period — that count includes returns of orders placed earlier."
        ]
        for _rg in _ret_missing:
            _ret_notes.append(
                f"⚠️ No {_rg} returns uploaded — {_rg} orders are left out of these numbers.")
        for _rg, (_rg_first, _rg_last) in _ret_ctx["coverage"].items():
            if not _rg_first or not _rg_last:
                continue
            _rg_last_d = date.fromisoformat(_rg_last[:10])
            if _ret_start < date.fromisoformat(_rg_first[:10]) - timedelta(days=7):
                _ret_notes.append(
                    f"⚠️ {_rg} returns start at {_rg_first} — orders placed before then are "
                    "missing their earlier returns.")
            if _ret_end > _rg_last_d:
                _ret_notes.append(
                    f"⚠️ {_rg} returns are uploaded only through {_rg_last} — later returns "
                    "aren't counted yet.")
            _rg_open = _rg_last_d - timedelta(days=30)
            if _ret_end > _rg_open:
                _ret_notes.append(
                    f"⏳ {_rg}: orders placed after {_rg_open} (the last 30 days before the newest "
                    "uploaded return) can still come back, so their rate may still rise.")
        for _rg, _g0, _g1, _gn in _ret_ctx["gaps"]:
            _ret_notes.append(
                f"⚠️ No {_rg} returns at all from {_g0} to {_g1} ({_gn} days) — far fewer than usual, "
                "so part of a returns report is probably missing. Re-upload that period; "
                "overlapping rows are not duplicated.")
        if _ret_ctx["orders_to"] and _ret_end > date.fromisoformat(_ret_ctx["orders_to"][:10]):
            _ret_notes.append(
                f"⚠️ Orders are uploaded only through {_ret_ctx['orders_to']} — later days have "
                "no units sold yet.")
        if _ret_ctx["unmatched"]:
            _ret_un = _ret_ctx["unmatched"]
            _ret_notes.append(
                f"{_ret_un:,} return{'s' if _ret_un != 1 else ''} received in this period "
                f"belong{'s' if _ret_un == 1 else ''} to orders that aren't in the uploaded "
                "orders report, so they aren't counted above.")
        st.caption("  \n".join(_ret_notes))

        st.divider()

        # Color-code Return Rate %
        def _ret_rate_color(rate):
            if rate is None:
                return "color: #888"
            if rate >= 5:
                return "color: #e05252; font-weight: 700"
            if rate >= 2:
                return "color: #e09c52; font-weight: 600"
            return "color: #52a852"

        # Display the report table
        _ret_display = _ret_report.copy()
        _ret_img_map  = get_asin_image_map()
        _ret_display.insert(0, "Image",
            _ret_display["ASIN"].str.upper().map(_ret_img_map).fillna(""))
        # Keep Return Rate % and Units Sold NUMERIC so the table sorts them
        # numerically — NumberColumn (below) formats the display. Storing them
        # as strings made Streamlit sort "12.7%" below "2.x%" alphabetically.

        st.dataframe(
            _ret_display.style.apply(
                lambda _col: [_ret_rate_color(
                    float(_v) if isinstance(_v, (int, float)) and pd.notna(_v) else None
                ) for _v in _col]
                if _col.name == "Return Rate %"
                else [""] * len(_col),
                axis=0,
            ),
            use_container_width=True,
            hide_index=True,
            height=500,
            column_config={
                "Image":          st.column_config.ImageColumn("", width=55),
                "ASIN":           st.column_config.TextColumn("ASIN",          width=110),
                "Product":        st.column_config.TextColumn("Product",        width=200),
                "Units Sold":     st.column_config.NumberColumn("Units Sold",   format="%d", width=90),
                "Returns":        st.column_config.NumberColumn("Returns",      width=80),
                "Return Rate %":  st.column_config.NumberColumn("Return Rate %", format="%.1f%%", width=105),
                "Top Reason":     st.column_config.TextColumn("Top Reason",     width=160),
                "Action":         st.column_config.TextColumn("Action",         width=185),
                "🔴 Amazon":      st.column_config.NumberColumn("🔴 Amazon",    width=90),
                "🟠 Mfg Defect":  st.column_config.NumberColumn("🟠 Mfg Defect", width=105),
                "⚪ Customer":    st.column_config.NumberColumn("⚪ Customer",   width=100),
                "Other":          st.column_config.NumberColumn("Other",         width=70),
            },
        )

        st.caption(
            "**🔴 ≥ 5%** critical &nbsp;|&nbsp; **🟠 2–5%** elevated &nbsp;|&nbsp; **🟢 < 2%** normal &nbsp;|&nbsp; "
            "**🔴 Contact Amazon** — FC/carrier damage &nbsp;|&nbsp; "
            "**🟠 Contact Manufacturer** — product defect/quality &nbsp;|&nbsp; "
            "**⚪ Normal Return** — customer preference"
        )

        st.download_button(
            "⬇️ Download Returns Report CSV",
            data=_ret_report.to_csv(index=False),
            file_name=f"returns_report_{_ret_start}_{_ret_end}.csv",
            mime="text/csv",
            key="ret_dl_btn",
        )

        # ── Breakage ──────────────────────────────────────────────────────
        st.divider()
        st.markdown("### 💔 Breakage")
        _brk_rate = _brk["rate"]
        _brk_nb_pct = (_brk["not_back"] / _brk["returns"] * 100) if _brk["returns"] else 0.0
        _bk1, _bk2, _bk3, _ = st.columns([1, 1, 1, 2])
        _bk1.metric("💔 Arrived Damaged", f"{_brk['damaged']:,}",
                    help="Returns where the customer said the item arrived damaged (Amazon reason "
                         f"codes DAMAGED_BY_FC {_brk['damaged_fc']:,} · DAMAGED_BY_CARRIER "
                         f"{_brk['damaged_carrier']:,}). It's the customer's word — Amazon doesn't "
                         "check it, and the code doesn't prove who caused the damage.")
        _bk2.metric("Breakage Rate",
                    f"{_brk_rate:.2f}%" if _brk_rate is not None else "—",
                    help="Arrived Damaged ÷ Units Sold, for the same orders. Approximate: it "
                         "includes cosmetic and gift-box damage, and leaves out breakage reported "
                         "under other reasons and refunds where nothing was sent back.")
        _bk3.metric("Not Back to Stock", f"{_brk['not_back']:,} ({_brk_nb_pct:.0f}%)",
                    help="Returns that didn't go back to sellable stock (% of returns). "
                         "Not a breakage count — see the note below.")
        st.caption(
            "**Not back to stock ≠ broken.** Amazon's *CUSTOMER_DAMAGED* grade also covers opened "
            "packaging, and fulfillment centers differ in how strictly they grade change-of-mind "
            "returns — so the unsellable count can run well above the damage customers report. "
            "The breakage rate counts only “arrived damaged” returns."
            + (f" {_brk['broken_comments']:,} of these returns have a comment saying broken, "
               f"cracked or chipped; {_brk['damaged_with_comment']:,} of the {_brk['damaged']:,} "
               "“arrived damaged” returns carry any comment at all."
               if _brk["returns"] else ""))

        _bkl, _bkr = st.columns([1, 1])
        with _bkl:
            st.markdown("**Where the returned units went**")
            if _brk["outcomes"].empty:
                st.caption("No returns from these orders.")
            else:
                st.dataframe(
                    _brk["outcomes"], hide_index=True, use_container_width=True,
                    column_config={
                        "Outcome":      st.column_config.TextColumn("Outcome", width=280),
                        "Units":        st.column_config.NumberColumn("Units", format="%d", width=70),
                        "% of Returns": st.column_config.NumberColumn("% of Returns", format="%.1f%%", width=100),
                    })
        with _bkr:
            st.markdown("**Breakage by country sold in**")
            if not _brk["by_country"].empty:
                st.dataframe(
                    _brk["by_country"], hide_index=True, use_container_width=True,
                    column_config={
                        "Country":         st.column_config.TextColumn("Country", width=80),
                        "Units Sold":      st.column_config.NumberColumn("Units Sold", format="%d", width=90),
                        "Arrived Damaged": st.column_config.NumberColumn("Arrived Damaged", format="%d", width=120),
                        "Breakage %":      st.column_config.NumberColumn("Breakage %", format="%.2f%%", width=95),
                    })

        st.markdown("**Breakage by product**")
        _brk_min = st.number_input(
            "Min units sold", min_value=0, value=100, step=50, key="brk_min_units",
            help="Hide products that sold fewer units than this in the period — with few sales "
                 "one damaged return swings the rate wildly.")
        _brk_asin = _brk["by_asin"]
        if not _brk_asin.empty:
            _brk_asin = _brk_asin[_brk_asin["Units Sold"] >= _brk_min].copy()
        if _brk_asin.empty:
            st.info("No product sold that many units in this period.")
        else:
            _brk_asin.insert(0, "Image", _brk_asin["ASIN"].map(_ret_img_map).fillna(""))

            def _brk_x_color(v):
                if v is None or not isinstance(v, (int, float)) or pd.isna(v):
                    return "color: #888"
                if v >= 2:
                    return "color: #e05252; font-weight: 700"
                if v >= 1.5:
                    return "color: #e09c52; font-weight: 600"
                return ""

            st.dataframe(
                _brk_asin.style.apply(
                    lambda _col: [_brk_x_color(_v) for _v in _col]
                    if _col.name == "× Average" else [""] * len(_col),
                    axis=0,
                ),
                use_container_width=True,
                hide_index=True,
                height=min(500, 38 + 35 * len(_brk_asin)),
                column_config={
                    "Image":             st.column_config.ImageColumn("", width=55),
                    "ASIN":              st.column_config.TextColumn("ASIN", width=110),
                    "Product":           st.column_config.TextColumn("Product", width=220),
                    "Units Sold":        st.column_config.NumberColumn("Units Sold", format="%d", width=90),
                    "Arrived Damaged":   st.column_config.NumberColumn("Arrived Damaged", format="%d", width=120,
                                         help="Returns with an “arrived damaged” reason "
                                              "(DAMAGED_BY_FC / DAMAGED_BY_CARRIER)."),
                    "Breakage %":        st.column_config.NumberColumn("Breakage %", format="%.2f%%", width=95,
                                         help="Arrived Damaged ÷ Units Sold."),
                    "× Average":         st.column_config.NumberColumn("× Average", format="%.1f×", width=90,
                                         help="This product's breakage rate ÷ the rate of everything "
                                              "in the filters. 🔴 ≥ 2× · 🟠 ≥ 1.5×"),
                    "Returns":           st.column_config.NumberColumn("Returns", format="%d", width=75),
                    "Not Back to Stock": st.column_config.NumberColumn("Not Back to Stock", format="%d", width=130),
                },
            )

    # ── Breakage: action lists — every uploaded return in the Region/Country
    #    scope, whatever the dates, so they show even when the period is empty
    if _ret_ctx["returns_stored"]:
        if _ret_report.empty:
            st.divider()
            st.markdown("### 💔 Breakage")
        _brk_scope = f"{_ret_region_filter}_{_ret_country or 'All'}_{date.today()}"
        _brk_n = lambda n: f"{n:,} unit{'' if n == 1 else 's'}"
        st.markdown("**To act on** — every uploaded return for the Region / Country above, "
                    "whatever the dates")
        _brk_rb = _brk["restocked_broken"]
        with st.expander(f"🔁 Put back on sale although reported damaged — "
                         f"{_brk_n(_brk['restocked_broken_units'])}", expanded=False):
            if _brk_rb.empty:
                st.caption("None.")
            else:
                st.caption(
                    "Amazon graded these **SELLABLE** and returned them to sellable stock, although the "
                    "customer chose a “damaged” reason or wrote that the item was broken. Rows whose "
                    "comment says broken come first; the others may well be fine (a scuffed gift box, a "
                    "mark on the print). **Sold In** is the country of the order. **Sold Again** — the "
                    "same unit (LPN) was later returned by another customer, so it was sold again.")
                st.dataframe(
                    _brk_rb, hide_index=True, use_container_width=True,
                    column_config={
                        "Return Date":     st.column_config.TextColumn("Return Date", width=95),
                        "Sold In":         st.column_config.TextColumn("Sold In", width=70),
                        "ASIN":            st.column_config.TextColumn("ASIN", width=105),
                        "Product":         st.column_config.TextColumn("Product", width=180),
                        "LPN":             st.column_config.TextColumn("LPN", width=125),
                        "Customer Reason": st.column_config.TextColumn("Customer Reason", width=150),
                        "Comment":         st.column_config.TextColumn("Comment", width=320),
                        "Flagged Because": st.column_config.TextColumn("Flagged Because", width=170),
                        "Sold Again":      st.column_config.TextColumn("Sold Again", width=240),
                        "Units":           st.column_config.NumberColumn("Units", format="%d", width=60),
                    })
                st.download_button(
                    "⬇️ Download CSV", data=_brk_rb.to_csv(index=False),
                    file_name=f"returns_damaged_back_on_sale_{_brk_scope}.csv",
                    mime="text/csv", key="brk_rb_dl")

        _brk_uf = _brk["unfulfillable"]
        with st.expander(f"📦 Kept as unfulfillable inventory on return — {_brk_n(_brk['unfulfillable_units'])}, "
                         f"{_brk['unfulfillable_recent_units']:,} in the last 30 days",
                         expanded=False):
            if _brk_uf.empty:
                st.caption("None.")
            else:
                _brk_uf_by = (_brk_uf.groupby("Held At")["Units"].sum()
                              .sort_values(ascending=False))
                st.caption(
                    "Amazon graded these unsellable and kept them as **unfulfillable inventory** when "
                    "they came back (the ones it donated or disposed of straight away aren't listed — "
                    "nothing is left to remove). The returns report records only that moment — it "
                    "never shows a later removal or disposal. Amazon gives about 30 days to order a removal of a "
                    "Defective / Customer Damaged return; after that its automated unfulfillable "
                    "settings apply, so units older than that are most likely gone (newest first; see "
                    "*Days Since Return*). Check *Inventory → Manage FBA Inventory → Unfulfillable* "
                    "for what is really still there. A removal order brings a unit back to inspect; "
                    "keep its LPN if you contest the grade. **Sold In** is the country of the order. "
                    "**Held At** is the fulfillment center's country as read from its code (Slovak and "
                    "Czech FCs show as DE, an EU code Pounce doesn't know defaults to DE) — under "
                    "Pan-European FBA the unit may sit in another marketplace's stock, so look it up "
                    "by LPN.  \n"
                    + "Held at: " + " · ".join(f"{_k} {int(_v):,}" for _k, _v in _brk_uf_by.items()))
                st.dataframe(
                    _brk_uf, hide_index=True, use_container_width=True,
                    column_config={
                        "Sold In":           st.column_config.TextColumn("Sold In", width=70),
                        "Held At":           st.column_config.TextColumn("Held At", width=75),
                        "Return Date":       st.column_config.TextColumn("Return Date", width=95),
                        "Days Since Return": st.column_config.NumberColumn("Days Since Return", format="%d", width=130),
                        "ASIN":              st.column_config.TextColumn("ASIN", width=105),
                        "Product":           st.column_config.TextColumn("Product", width=200),
                        "LPN":               st.column_config.TextColumn("LPN", width=125),
                        "Grade":             st.column_config.TextColumn("Grade", width=140),
                        "Customer Reason":   st.column_config.TextColumn("Customer Reason", width=170),
                        "Comment":           st.column_config.TextColumn("Comment", width=300),
                        "Units":             st.column_config.NumberColumn("Units", format="%d", width=60),
                    })
                st.download_button(
                    "⬇️ Download CSV", data=_brk_uf.to_csv(index=False),
                    file_name=f"returns_unsellable_on_return_{_brk_scope}.csv",
                    mime="text/csv", key="brk_uf_dl")


# ══════════════════════════════════════════════════════════════════════════════
# INVENTORY SUB-TAB — LARGE ORDERS (return-risk)
# ══════════════════════════════════════════════════════════════════════════════
if _page == "large-orders":
    from db.large_orders import (full_analysis, get_lo_settings, save_lo_settings,
                                 import_reimbursements_csv, get_reimbursements_summary, case_text)
    from db.database import get_conn as _lo_get_conn
    _lo_conn = _lo_get_conn()

    _lo_f1, _lo_f2 = st.columns([1, 2])
    with _lo_f1:
        _lo_mps = ["(All)"] + [r[0] for r in _lo_conn.execute(
            "SELECT DISTINCT marketplace FROM orders WHERE marketplace IS NOT NULL "
            "AND marketplace NOT LIKE 'Non-Amazon%' ORDER BY 1").fetchall()]
        _lo_mp_sel = st.selectbox("Marketplace", _lo_mps, key="lo_mp",
                                  format_func=lambda m: "🌐 All" if m == "(All)" else m)
    _lo_mm = _lo_conn.execute("SELECT MIN(order_date), MAX(order_date) FROM orders").fetchone()
    _lo_min = (_lo_mm[0] or "2026-01-01")[:10]
    _lo_max = (_lo_mm[1] or date.today().isoformat())[:10]
    with _lo_f2:
        _lo_range = st.date_input("Order date range",
                                  value=(date.fromisoformat(_lo_min), date.fromisoformat(_lo_max)),
                                  key="lo_range")
    if isinstance(_lo_range, (list, tuple)) and len(_lo_range) == 2:
        _lo_start, _lo_end = _lo_range[0].isoformat(), _lo_range[1].isoformat()
    else:
        _lo_start, _lo_end = _lo_min, _lo_max

    with st.expander("⚙️ Settings — thresholds, caps, windows"):
        _s = get_lo_settings(_lo_conn)
        _sc1, _sc2 = st.columns(2)
        _s["large_threshold"] = _sc1.number_input("Large line threshold (qty ≥)",
            min_value=2, max_value=100, value=int(_s["large_threshold"]), step=1, key="lo_thr")
        _s["refund_no_return_days"] = _sc2.number_input("Refund-no-return overdue (days)",
            min_value=1, max_value=180, value=int(_s["refund_no_return_days"]), step=5, key="lo_rnr")
        st.markdown("**Per-marketplace** (major 3):")
        for _m in ["amazon.com", "amazon.ca", "amazon.co.uk"]:
            _mc = st.columns([2, 1, 1, 1, 1])
            _mc[0].markdown(f"`{_m}`")
            _s["max_order_qty"][_m] = _mc[1].number_input("Max qty", min_value=1, max_value=999,
                value=int(_s["max_order_qty"].get(_m, 15)), key=f"lo_cap_{_m}")
            _s["transit_days"][_m] = _mc[2].number_input("Transit d", min_value=0, max_value=60,
                value=int(_s["transit_days"].get(_m, 3)), key=f"lo_tr_{_m}")
            _s["return_window_days"][_m] = _mc[3].number_input("Return win d", min_value=0, max_value=180,
                value=int(_s["return_window_days"].get(_m, 30)), key=f"lo_rw_{_m}")
            _s["holiday_window"][_m] = _mc[4].checkbox("Holiday", value=bool(_s["holiday_window"].get(_m, False)),
                key=f"lo_hol_{_m}")
        if st.button("💾 Save settings", key="lo_save_settings"):
            save_lo_settings(_lo_conn, _s)
            st.success("Saved.")
            st.rerun()

    with st.expander("📤 Upload Reimbursements report (NA / UK — same format)"):
        _rsum = get_reimbursements_summary(_lo_conn)
        st.caption(f"Currently {_rsum['rows']} reimbursements loaded"
                   + (f" ({_rsum['earliest'][:10]} → {_rsum['latest'][:10]})" if _rsum['rows'] else ""))
        _rf = st.file_uploader("Reimbursements CSV", type=["csv"], accept_multiple_files=True, key="lo_reimb_up")
        if _rf and st.button("Import reimbursements", key="lo_reimb_btn", type="primary"):
            _rtot = 0
            for _one in _rf:
                _rn, _rw = import_reimbursements_csv(_one, _lo_conn)
                _rtot += _rn
                for _ww in _rw:
                    st.warning(_ww)
            st.session_state["_lo_reimb_msg"] = f"✅ Imported {_rtot} reimbursement rows."
            st.rerun()
        _rmsg = st.session_state.pop("_lo_reimb_msg", None)
        if _rmsg:
            st.success(_rmsg)

    _lo = full_analysis(_lo_conn, marketplace=None if _lo_mp_sel == "(All)" else _lo_mp_sel,
                        start=_lo_start, end=_lo_end)
    _k = _lo["kpis"]
    # Two aligned rows — money (USD) above units — so each ratio sits under its base:
    # revenue → refunds → open risk  /  units sold → returned → open risk.
    _lo_iso = lambda t: chr(0x2067) + t + chr(0x2069)
    _lo_pct = lambda a, b, what: f"{a / b * 100:.1f}% of {what}" if b else None
    _kr1 = st.columns(4)
    _kr1[0].metric("Large lines", f"{_k['large_lines']:,}",
                   help=_lo_iso(f"שורות הזמנה גדולות בטבלה ({_k['orders']:,} הזמנות)."))
    _kr1[1].metric("Revenue", f"${_k['revenue_usd']:,.0f}",
                   help=_lo_iso("סכום מחיר השורות בטבלה (Rev), מומר לדולר לפי שערי ההמרה (Finance › Exchange rates)."))
    _kr1[2].metric("Refunds", f"${_k['refunds_usd']:,.0f}",
                   _lo_pct(_k["refunds_usd"], _k["revenue_usd"], "revenue"),
                   delta_color="off", delta_arrow="off",
                   help=_lo_iso(f"החזרים כספיים ללקוחות על ההזמנות בטבלה ({_k['refund_orders']:,} הזמנות, "
                                "פעם אחת לכל הזמנה), בדולר. עשוי לכלול החזר על פריטים אחרים באותה הזמנה."))
    _kr1[3].metric("Open-risk revenue", f"${_k['open_risk_revenue']:,.0f}",
                   _lo_pct(_k["open_risk_revenue"], _k["revenue_usd"], "revenue"),
                   delta_color="off", delta_arrow="off",
                   help=_lo_iso("הכנסה מהשורות שעדיין בחלון ההחזרה (AT_RISK / RETURN_IN_PROGRESS), בדולר."))
    _kr2 = st.columns(4)
    _kr2[0].metric("Claim candidates", f"{_k['claim_candidates']:,}")
    _kr2[1].metric("Units sold", f"{_k['units_sold']:,}",
                   help=_lo_iso("סה״כ יחידות בשורות הגדולות בטבלה."))
    _kr2[2].metric("Units returned", f"{_k['units_returned']:,}",
                   _lo_pct(_k["units_returned"], _k["units_sold"], "units sold"),
                   delta_color="off", delta_arrow="off",
                   help=_lo_iso("יחידות שחזרו למחסן לפי דוח ההחזרות."))
    _kr2[3].metric("Open-risk units", f"{_k['open_risk_units']:,}",
                   _lo_pct(_k["open_risk_units"], _k["units_sold"], "units sold"),
                   delta_color="off", delta_arrow="off",
                   help=_lo_iso("יחידות שעוד יכולות לחזור: נמכרו פחות חזרו, בשורות שעדיין בחלון."))

    def _lo_csv(rows, label, fname):
        if rows:
            st.download_button(label, data=pd.DataFrame(rows).to_csv(index=False),
                               file_name=fname, mime="text/csv", key="dl_" + fname)

    _LO_VIEWS = {"📋 Tracker": ":material/list_alt: Tracker",
                 "👥 Customers": ":material/group: Customers",
                 "🏷️ Badge impact": ":material/verified: Badge impact",
                 "⚖️ Claims": ":material/gavel: Claims"}
    _lo_view = st.segmented_control("View", list(_LO_VIEWS), format_func=_LO_VIEWS.get,
                                    default="📋 Tracker", required=True, key="lo_view",
                                    label_visibility="collapsed")

    if _lo_view == "📋 Tracker":
        _rows = _lo["lines"]
        if not _rows:
            st.info("No large lines in this range. Lower the threshold in Settings, or widen the dates.")
        else:
            _df = pd.DataFrame([{
                "Status": l["status"], "MP": l["marketplace"], "Order": l["order_id"],
                "Date": l["order_date"], "SKU": l["sku"], "Qty": l["qty"], "Rev": l["revenue"],
                "City": l["city"], "State": l["state"], "Zip": l["zip"], "Received": l["received"],
                "Received detail": ", ".join(f"{k}:{v}" for k, v in l["by_disposition"].items()),
                "Refund": round(l["refund_amt"], 2) if l["refund_seen"] else None,
                "Reimb units": l["reimbursed_units"], "Days left": l["days_left"],
                "Window end": l["window_end"],
            } for l in _rows])
            st.dataframe(_df, use_container_width=True, hide_index=True, column_config={
                "Rev": st.column_config.NumberColumn(
                    "Rev", help=chr(0x2067) + "מחיר השורה מדוח All Orders (כל היחידות), במטבע השוק, "
                                "בלי מע״מ ומשלוח." + chr(0x2069)),
                "Refund": st.column_config.NumberColumn(
                    "Refund", format="%.2f",
                    help=chr(0x2067) + "החזר כספי ללקוח על ההזמנה, במטבע השוק." + chr(0x2069))})
            _lo_csv(_rows, "⬇️ Download tracker CSV", "large_orders_tracker.csv")

    elif _lo_view == "👥 Customers":
        _rows = _lo["customers"]
        if not _rows:
            st.info("No large-order customers in range.")
        else:
            _df = pd.DataFrame([{
                "MP": c["marketplace"], "City": c["city"], "State": c["state"], "Zip": c["zip"],
                "Orders": c["orders"], "Large lines": c["large_lines"], "Units": c["units"],
                "SKUs": c["skus"], "First": c["first_order"], "Last": c["last_order"],
                "Returned": c["units_returned"], "Refunds": c["refunds_seen"],
                "Repeat": "🔁" if c["repeat_large"] else "", "Split": "⏱️" if c["split_orders"] else "",
                "At-cap": "🎯" if c["at_cap"] else "", "Above-cap": "🚩" if c["above_cap"] else "",
            } for c in _rows])
            st.dataframe(_df, use_container_width=True, hide_index=True)
            st.caption("🔁 repeat large buyer (2+ large lines ≤60d) · ⏱️ split (orders ≤60 min apart — "
                       "needs re-imported timestamps) · 🎯 at cap · 🚩 above cap (limit not set on that SKU)")
            _lo_csv(_rows, "⬇️ Download customers CSV", "large_orders_customers.csv")

    elif _lo_view == "🏷️ Badge impact":
        _rows = _lo["badge"]
        st.caption("Trailing-90-day units shipped vs returned per ASIN. Returned is a **lower bound** "
                   "(Amazon also counts initiated returns that never arrive). Open large lines show how many "
                   "percentage points they'd add to the return rate if fully returned.")
        if not _rows:
            st.info("No badge data in range.")
        else:
            _df = pd.DataFrame([{
                "ASIN": b["asin"], "MP": b["marketplace"], "Units 90d": b["units_90d"],
                "Returned 90d (≥)": b["returns_90d_lowerbound"], "Rate %": b["return_rate_pct"],
                "Suggested thr %": b["suggested_threshold"], "Open lines": b["open_large_lines"],
                "Max +pp if returned": b["max_pp_if_returned"],
                "Would cross": "⚠️" if b["would_cross_threshold"] else "",
            } for b in _rows])
            st.dataframe(_df, use_container_width=True, hide_index=True)
            _lo_csv(_rows, "⬇️ Download badge CSV", "large_orders_badge.csv")

    else:
        _cl = _lo["claims"]
        def _rtl(md, muted=False, head=False):
            import re as _re
            h = _re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", md)
            h = _re.sub(r"`(.+?)`", r"<code>\1</code>", h)
            h = _re.sub(r"\*(.+?)\*", r"<em>\1</em>", h)
            h = h.replace("  \n", "<br>").replace("\n\n", "<br><br>").replace("\n", "<br>")
            _style = "direction:rtl;text-align:right"
            if head:
                _style += ";font-weight:700;font-size:1.05rem;margin:0.6rem 0 0.2rem"
            elif muted:
                _style += f";color:{T['text_secondary']};font-size:0.82rem"
            st.markdown(f"<div dir='rtl' style='{_style}'>{h}</div>", unsafe_allow_html=True)
        _rtl("כל רשומה כאן היא **מועמדת לבדיקה** מול אמזון — לא זיכוי שכבר אושר.  "
             "🔴 = פתוח (לא זוכה ברמת הזמנה)  ·  ✅ = כבר מכוסה ברמת הזמנה (בדוק לפני פתיחה).  "
             "פתח את ℹ️ בכל סעיף להסבר, ואת 📝 כדי ליצור טקסט מוכן לפי הזמנה.", muted=True)
        with st.expander("ℹ️ איך פותחים בקשה מול אמזון (כללי)"):
            _rtl(
                "בדרך כלל: **Seller Central → Help (?) → Get Support → Selling on Amazon / FBA**, "
                "בוחרים את הנושא (reimbursement / returns / FBA) ופותחים *case*. מצרפים את ה‑Order ID "
                "ואת פרטי ההחזרה (אפשר גם LPN). שומרים את מספר ה‑case למעקב.  \n\n"
                "המערכת **לא** פותחת בקשות באמזון בשבילך — היא מזהה מקרים, מצליבה מול הזיכויים, "
                "ומכינה טקסט מוכן. המסלול והמדיניות עשויים להשתנות — התאם לפי מה שאתה רואה ב‑Seller Central.")

        def _lo_case_picker(rows, kind, keyp, label_fn):
            openrows = [r for r in rows if r.get("open_units", r.get("shortfall", 1)) > 0]
            with st.expander("📝 טקסט לפתיחת בקשה — בחר הזמנה"):
                if not openrows:
                    st.caption("אין שורות פתוחות ליצירת טקסט.")
                    return
                _opts = {label_fn(r): r for r in openrows}
                _pick = st.selectbox("הזמנה", list(_opts.keys()), key=keyp)
                st.code(case_text(kind, _opts[_pick]), language="text")

        # ── 1. Contradiction ───────────────────────────────────────────────
        _rtl("⚖️ Contradiction — נזק באשמת מוביל/FC אבל סומן CUSTOMER_DAMAGED", head=True)
        with st.expander("ℹ️ מה זה · למה מגיע כסף · מה לבדוק"):
            _rtl(
                "**מה זה:** החזרה שאמזון סימנה כ‑`CUSTOMER_DAMAGED` (נזק באשמת הלקוח → אין זיכוי), "
                "אבל סיבת ההחזרה היא `DAMAGED_BY_CARRIER` / `DAMAGED_BY_FC` — נזק בהובלה או במרכז "
                "הלוגיסטי של אמזון, לא ע\"י הלקוח.  \n"
                "**למה מגיע כסף:** אם הנזק לא באשמת הלקוח, היחידה לא הייתה אמורה להיות CUSTOMER_DAMAGED "
                "(שנתרמת ללא פיצוי) — מגיע עליה זיכוי.  \n"
                "**מה לבדוק:** 🔴 `Open units` > 0 (לא זוכה ברמת הזמנה) · ✅ כבר מכוסה ברמת הזמנה.  \n"
                "עמודת 'SKU wh-reimb' = זיכויי מחסן לאותו SKU (מסלול נפרד — לידיעה בלבד).  \n"
                "**איך לפעול:** פתח case על *disposition / reimbursement* וצרף Order ID + פרטי ההחזרה.")
        _contra = _cl["contradiction"]
        if _contra:
            _n_open = sum(1 for c in _contra if c["open_units"] > 0)
            _n_cov  = sum(1 for c in _contra if c["open_units"] <= 0)
            _rtl(f"🔴 **{_n_open}** פתוחות (לא זוכו ברמת הזמנה)  ·  ✅ **{_n_cov}** כוסו ברמת הזמנה.  "
                 "עמודת 'SKU wh-reimb' = כמות זיכויי מחסן (Damaged/Lost_Warehouse) לאותו SKU בתקופה — "
                 "מסלול נפרד שאינו נושא order_id, לכן לידיעה בלבד, לא הוכחה שההחזרה הספציפית זוכתה.", muted=True)
            def _ct_flag(c):
                return "🔴" if c["open_units"] > 0 else "✅"
            _cdf = pd.DataFrame([{
                "": _ct_flag(c),
                "MP": c["marketplace"], "Order": c["order_id"], "SKU": c["sku"],
                "Units": c["units"], "Reimb units": c["reimbursed_units"],
                "Reimb net $": c["reimbursed_net"], "Open units": c["open_units"],
                "SKU wh-reimb": c["sku_wh_reimb_units"],
                "Reason": c["reason"], "Last return": c["last_return"],
            } for c in _contra])
            st.dataframe(_cdf, use_container_width=True, hide_index=True)
            _lo_case_picker(_contra, "contradiction", "ct_case_sel",
                            lambda c: f"{c['order_id']} · {c['sku']} · {c['open_units']} open")
            _lo_csv(_contra, "⬇️ CSV", "claims_contradiction.csv")
        else:
            st.caption("אין רשומות.")

        # ── 2. Refund, no return, overdue ──────────────────────────────────
        _rtl("💸 Refund, no return, overdue — החזר ללא החזרה שעבר זמן", head=True)
        with st.expander("ℹ️ מה זה · למה מגיע כסף · מה לבדוק"):
            _rtl(
                "**מה זה:** הלקוח קיבל החזר כספי, אבל היחידות לא חזרו ל‑FBA, עבר חלון הזמן, ולא ניתן זיכוי.  \n"
                "**למה מגיע כסף:** שילמת על המוצר וגם החזרת כסף ללקוח — בלי לקבל סחורה בחזרה ובלי פיצוי.  \n"
                "**מה לבדוק:** `Open` > 0 (הוזמן − חזר − זוכה), ושעברו מספיק ימים מתאריך ההחזר.  \n"
                "**איך לפעול:** פתח case על *refund without return / un-returned units*.")
        _overdue = _cl["refund_no_return_overdue"]
        if _overdue:
            for _l in _overdue:
                _l["open_units"] = max(0, _l["qty"] - _l["received"] - _l["reimbursed_units"])
            st.dataframe(pd.DataFrame([{
                "MP": l["marketplace"], "Order": l["order_id"], "SKU": l["sku"],
                "Qty": l["qty"], "Received": l["received"],
                "Refund $": l["refund_amt"], "Refund date": l["refund_date"],
                "Reimb units": l["reimbursed_units"], "Reimb net $": l.get("reimbursed_net", 0),
                "Open": l["open_units"],
            } for l in _overdue]), use_container_width=True, hide_index=True)
            _lo_case_picker(_overdue, "overdue", "ov_case_sel",
                            lambda l: f"{l['order_id']} · {l['sku']} · {l['open_units']} open")
            _lo_csv(_overdue, "⬇️ CSV", "claims_overdue.csv")
        else:
            st.caption("אין רשומות.")

        # ── 3. Shortfall ───────────────────────────────────────────────────
        _rtl("📦 Shortfall — יחידות חסרות בהזמנות שהוחזר עליהן כסף", head=True)
        with st.expander("ℹ️ מה זה · למה מגיע כסף · מה לבדוק"):
            _rtl(
                "**מה זה:** על הזמנה שהוחזר עליה כסף, המאזן לא מסתדר: **הוזמן − חזר − זוכה > 0**.  \n"
                "**למה מגיע כסף:** היחידות החסרות לא חזרו פיזית ולא זוכו — מגיע עליהן זיכוי.  \n"
                "**מה לבדוק:** `Shortfall` = החוסר (כבר אחרי קיזוז זיכויים). ודא שהוא עדיין > 0.  \n"
                "**איך לפעול:** פתח case על *missing units on a refunded order*.")
        _short = _cl["shortfall"]
        if _short:
            st.dataframe(pd.DataFrame([{
                "MP": l["marketplace"], "Order": l["order_id"], "SKU": l["sku"],
                "Qty": l["qty"], "Received": l["received"],
                "Reimb units": l["reimbursed_units"], "Reimb net $": l.get("reimbursed_net", 0),
                "Shortfall": l["shortfall"],
            } for l in _short]), use_container_width=True, hide_index=True)
            _lo_case_picker(_short, "shortfall", "sh_case_sel",
                            lambda l: f"{l['order_id']} · {l['sku']} · shortfall {l['shortfall']}")
            _lo_csv(_short, "⬇️ CSV", "claims_shortfall.csv")
        else:
            st.caption("אין רשומות.")

        # ── 4. Sellable returns to inspect (internal, not an Amazon claim) ──
        _rtl("🔍 Sellable returns — לבדיקה פנימית (לא תביעה מול אמזון)", head=True)
        with st.expander("ℹ️ מה זה · מה לעשות"):
            _rtl(
                "**מה זה:** יחידות שחזרו כ‑`SELLABLE` מהזמנות גדולות מסומנות — חוזרות למדף כ\"חדשות\".  \n"
                "**למה לבדוק:** בהזמנה גדולה חשודה ייתכן שהקופסה נפתחה או שהוחלף התוכן לפני שחוזרת למכירה.  \n"
                "**מה לעשות:** משוך את היחידות לבדיקה פיזית לפני החזרה למלאי. "
                "**זו משימה פנימית — אין כאן בקשה לאמזון.**")
        _inspect = _cl["inspect_sellable"]
        if _inspect:
            st.dataframe(pd.DataFrame([{"MP": l["marketplace"], "Order": l["order_id"], "SKU": l["sku"],
                "Qty": l["qty"], "Sellable back": l["sellable_back"]} for l in _inspect]),
                use_container_width=True, hide_index=True)
            _lo_csv(_inspect, "⬇️ CSV", "claims_inspect.csv")
        else:
            st.caption("אין רשומות.")
    _lo_conn.close()


if _page in ("units-sold", "bundles", "themes", "geography"):

    # ══════════════════════════════════════════════════════════════════════════
    # GEOGRAPHY VIEW — sales by state / province / city (where are we strong?)
    # ══════════════════════════════════════════════════════════════════════════
    if _page == "geography":
        from db.geography import geo_sales_by_region, geo_sales_by_city, geo_coverage
        from datetime import date as _gdate, timedelta as _gtd

        _gcc1, _gcc2 = st.columns([1.4, 1.4])
        with _gcc1:
            _geo_country_lbl = st.selectbox(
                "Country", ["🇺🇸 United States", "🇨🇦 Canada", "🇬🇧 United Kingdom"],
                key="geo_country",
            )
        with _gcc2:
            _geo_period_lbl = st.selectbox(
                "Period", ["Last 90 days", "Last 180 days", "Last 365 days", "All time"],
                key="geo_period",
            )
        _geo_cc = {"🇺🇸 United States": "US", "🇨🇦 Canada": "CA",
                   "🇬🇧 United Kingdom": "GB"}[_geo_country_lbl]
        _lvl = {"US": "State", "CA": "Province", "GB": "City"}[_geo_cc]

        if _geo_period_lbl == "All time":
            _g_start = None
        else:
            _g_days = {"Last 90 days": 90, "Last 180 days": 180, "Last 365 days": 365}[_geo_period_lbl]
            _g_start = (_gdate.today() - _gtd(days=_g_days)).isoformat()
        _g_end = _gdate.today().isoformat()

        _with_addr, _tot = geo_coverage(_geo_cc, _g_start, _g_end)
        _cov_pct = (100 * _with_addr / _tot) if _tot else 0
        st.caption(
            f"📍 Based on **{_with_addr:,}** orders that carry a shipping address "
            f"({_cov_pct:.0f}% of {_tot:,} in this period). Best for **relative** "
            f"strength — absolute totals are a lower bound."
        )

        _regions = geo_sales_by_region(_geo_cc, _g_start, _g_end)
        if not _regions:
            st.info("No location data for this country/period yet.")
        else:
            _rdf = pd.DataFrame(_regions)
            st.bar_chart(_rdf.head(15).set_index("region")["revenue"], height=280)

            _tbl = _rdf[["region", "revenue", "share_pct", "units", "orders"]].rename(
                columns={"region": _lvl, "revenue": "Revenue", "share_pct": "% of sales",
                         "units": "Units", "orders": "Orders"})
            _colcfg = {
                "Revenue":    st.column_config.NumberColumn(format="$%d"),
                "% of sales": st.column_config.NumberColumn(format="%.1f%%"),
            }
            if _geo_cc in ("US", "CA"):
                st.caption(f"💡 Click a {_lvl.lower()} row to drill into its cities.")
                _evt = st.dataframe(
                    _tbl, use_container_width=True, hide_index=True,
                    on_select="rerun", selection_mode="single-row",
                    key=f"geo_tbl_{_geo_cc}", column_config=_colcfg,
                )
                _sel = _evt.selection.rows if (_evt and _evt.selection) else []
                if _sel:
                    _row = _regions[_sel[0]]
                    _cities = geo_sales_by_city(_geo_cc, _row["key"], _g_start, _g_end)
                    st.markdown(f"#### 🏙️ Cities in **{_row['region']}**")
                    if not _cities:
                        st.caption("No city data.")
                    else:
                        _cdf = pd.DataFrame(_cities).rename(columns={
                            "region": "City", "revenue": "Revenue",
                            "units": "Units", "orders": "Orders"})
                        st.dataframe(
                            _cdf[["City", "Revenue", "Units", "Orders"]],
                            use_container_width=True, hide_index=True,
                            column_config={"Revenue": st.column_config.NumberColumn(format="$%d")},
                        )
            else:
                st.dataframe(_tbl, use_container_width=True, hide_index=True,
                             column_config=_colcfg)

    # ══════════════════════════════════════════════════════════════════════════
    # THEMES VIEW — which product niche drives the business + what to develop next
    # ══════════════════════════════════════════════════════════════════════════
    if _page == "themes":
        from db.themes import (
            get_theme_performance, get_themes, get_all_products, get_theme_skus,
            create_theme, rename_theme, delete_theme, set_theme_skus,
            get_order_months,
        )

        # ── Theme editor ───────────────────────────────────────────────────
        with st.expander("⚙️ Manage themes — create · rename · add/remove SKUs · delete"):
            _all_prod = get_all_products()                      # [(ASIN, name)]

            st.markdown("**➕ Create a new theme**")
            _nc1, _nc2, _nc3 = st.columns([2, 2, 1])
            _new_name  = _nc1.text_input("Name", key="theme_new_name",
                                         placeholder="e.g. Pet Lovers")
            _new_label = _nc2.text_input("Display label (emoji ok)", key="theme_new_label",
                                         placeholder="🐾 Pet Lovers")
            if _nc3.button("Create", key="theme_create_btn", use_container_width=True):
                _r = create_theme(_new_name, _new_label)
                if _r == "saved":      st.success(f"Created '{_new_name}'."); st.rerun()
                elif _r == "duplicate": st.warning("A theme with that name already exists.")
                else:                  st.error(_r)

            st.divider()
            _themes_list = get_themes()
            if _themes_list:
                st.markdown("**✏️ Edit a theme**")
                _opts = {t["id"]: t for t in _themes_list}
                _sel_id = st.selectbox(
                    "Theme to edit", list(_opts.keys()),
                    format_func=lambda i: f"{_opts[i]['label']}  ({_opts[i]['n_skus']} SKUs)",
                    key="theme_edit_sel",
                )
                _sel = _opts[_sel_id]
                _ec1, _ec2 = st.columns(2)
                _ed_name  = _ec1.text_input("Name", value=_sel["name"], key=f"theme_name_{_sel_id}")
                _ed_label = _ec2.text_input("Display label", value=_sel["label"],
                                            key=f"theme_label_{_sel_id}")
                _cur_skus = set(get_theme_skus(_sel_id))
                _theme_img_map = get_asin_image_map()

                st.markdown("**SKUs in this theme** — tick to include, see the photo to decide")
                _flt = st.text_input(
                    "🔎 Filter products", key=f"theme_filt_{_sel_id}",
                    placeholder="type part of a name or ASIN…",
                ).lower().strip()

                _ed_rows = []
                for a, n in _all_prod:
                    if _flt and _flt not in (n or "").lower() and _flt not in a.lower():
                        continue
                    _ed_rows.append({
                        "In theme": a in _cur_skus,
                        "Photo":    _theme_img_map.get(a.upper(), ""),
                        "Product":  n or "",
                        "ASIN":     a,
                    })
                # current members first, then alphabetical
                _ed_rows.sort(key=lambda r: (not r["In theme"], r["Product"].lower()))

                _edited = st.data_editor(
                    pd.DataFrame(_ed_rows, columns=["In theme", "Photo", "Product", "ASIN"]),
                    column_config={
                        "In theme": st.column_config.CheckboxColumn("In theme", width="small",
                                       help="Tick to include this product in the theme"),
                        "Photo":    st.column_config.ImageColumn("Photo", width="small"),
                        "Product":  st.column_config.TextColumn("Product", width="large"),
                        "ASIN":     st.column_config.TextColumn("ASIN", width="small"),
                    },
                    disabled=["Photo", "Product", "ASIN"],
                    hide_index=True, use_container_width=True, height=380,
                    key=f"theme_editor_{_sel_id}",
                )

                # Filter-safe membership: keep hidden members, apply checkboxes to visible rows
                _visible = {r["ASIN"] for r in _ed_rows}
                _checked = set(_edited.loc[_edited["In theme"], "ASIN"]) if not _edited.empty else set()
                _final_members = sorted(_checked | (_cur_skus - _visible))

                st.caption(
                    f"{len(_final_members)} SKU(s) in this theme"
                    + (f" · filtered to {len(_ed_rows)} shown" if _flt else "")
                    + ". Themes overlap — a product can belong to several."
                )

                _b1, _b2, _b3 = st.columns([1, 1, 1])
                if _b1.button("💾 Save", key=f"theme_save_{_sel_id}", use_container_width=True):
                    set_theme_skus(_sel_id, _final_members)
                    rename_theme(_sel_id, _ed_name, _ed_label)
                    st.success("Saved."); st.rerun()
                if _b3.button("🗑️ Delete theme", key=f"theme_del_{_sel_id}",
                              use_container_width=True):
                    delete_theme(_sel_id)
                    st.success(f"Deleted '{_sel['label']}'."); st.rerun()

        import calendar as _cal
        from datetime import date as _tdate
        # Period options: trailing windows + each calendar month that has orders
        _order_months = get_order_months()
        _month_labels = {f"{_cal.month_name[_mo]} {_y}": (_y, _mo)
                         for (_y, _mo) in _order_months}
        _period_opts = ["Last 90 days", "Last 180 days", "Last 365 days"] \
            + list(_month_labels.keys())

        _tc1, _tc2, _tc3 = st.columns([1.5, 1.6, 1.9])
        with _tc1:
            _sel_period = st.selectbox(
                "Period", _period_opts, index=2, key="theme_period",
            )
        with _tc2:
            _view_mode = st.radio(
                "View", ["Totals", "Per SKU (avg)"], horizontal=True,
                key="theme_view_mode",
                help="Per-SKU divides each theme by its number of SKUs so themes "
                     "with many vs few products can be compared fairly.",
            )
        _per_sku = _view_mode.startswith("Per SKU")

        if _sel_period.startswith("Last "):
            _theme_days = int(_sel_period.split()[1])
            _themes = get_theme_performance(days=_theme_days)
        else:
            _py, _pmo = _month_labels[_sel_period]
            _p_start = _tdate(_py, _pmo, 1)
            _p_end = _tdate(_py + 1, 1, 1) if _pmo == 12 else _tdate(_py, _pmo + 1, 1)
            _themes = get_theme_performance(
                start=_p_start.isoformat(), end=_p_end.isoformat())

        if not _themes:
            st.info("No order data in this period yet.")
        else:
            _tot_rev = sum(t["revenue"] for t in _themes) or 1
            # Headline picks
            _by_rev    = _themes[0]
            _by_effic  = max(_themes, key=lambda t: t["rev_per_sku"])
            _growers   = [t for t in _themes if t["growth_pct"] is not None]
            _by_growth = max(_growers, key=lambda t: t["growth_pct"]) if _growers else None

            _h1, _h2, _h3 = st.columns(3)
            _h1.metric("🏆 Biggest theme", _by_rev["label"].split(" ", 1)[-1],
                       f"${_by_rev['revenue']:,.0f}")
            _h2.metric("💡 Best $ / SKU (expand)", _by_effic["label"].split(" ", 1)[-1],
                       f"${_by_effic['rev_per_sku']:,.0f}/SKU")
            if _by_growth:
                _h3.metric("📈 Fastest growing (YoY)", _by_growth["label"].split(" ", 1)[-1],
                           f"{_by_growth['growth_pct']:+.0f}% vs last year")

            # "Develop next" callout: high $/SKU AND positive growth AND few SKUs
            _ranked_rps = sorted(_themes, key=lambda t: t["rev_per_sku"], reverse=True)
            _ideas = [t for t in _ranked_rps
                      if t["n_skus"] <= 6 and (t["growth_pct"] is None or t["growth_pct"] >= 0)][:3]
            if _ideas:
                _txt = " · ".join(
                    f"**{t['label']}** (\\${t['rev_per_sku']:,.0f}/SKU, {t['n_skus']} SKUs"
                    + (f", {t['growth_pct']:+.0f}%" if t['growth_pct'] is not None else "") + ")"
                    for t in _ideas
                )
                st.success(f"💡 **Develop next:** {_txt} — high revenue per product from few SKUs "
                           f"means room to add variations.")

            # Full table — Totals or Per-SKU average, depending on the view toggle
            if _per_sku:
                _rows = []
                for t in _themes:
                    _rows.append({
                        "Theme":            t["label"],
                        "SKUs":             t["n_skus"],
                        "Units / SKU":      t["units_per_sku"],
                        "Revenue / SKU":    t["rev_per_sku"],
                        "Gross profit / SKU": t["profit_per_sku"],
                        "Margin %":         t["margin_pct"],
                        "YoY %":            t["growth_pct"],
                    })
                # Default sort: best revenue per SKU first (the fair comparison)
                _rows.sort(key=lambda r: r["Revenue / SKU"], reverse=True)
                _colcfg = {
                    "Theme": st.column_config.TextColumn(
                        help="Gift niche, inferred from product names. Themes overlap — a "
                             "'Best Grandma' mug counts in both Grandparents and Grandma."),
                    "SKUs": st.column_config.NumberColumn(
                        help="Distinct products in this theme that sold during the period."),
                    "Units / SKU": st.column_config.NumberColumn(
                        format="%.1f",
                        help="Units sold ÷ number of SKUs — average units per product."),
                    "Revenue / SKU": st.column_config.NumberColumn(
                        format="$%d",
                        help="Revenue ÷ number of SKUs — average revenue per product. "
                             "Normalizes themes with many vs few SKUs so they compare fairly."),
                    "Gross profit / SKU": st.column_config.NumberColumn(
                        format="$%d",
                        help="Gross profit ÷ number of SKUs — average profit per product "
                             "(Revenue − COGS, before Amazon fees/ads)."),
                    "Margin %": st.column_config.NumberColumn(
                        format="%.1f%%",
                        help="Gross profit ÷ Revenue. A ratio, so it's the same in Totals and "
                             "Per-SKU views. Excludes Amazon fees and ad spend."),
                    "YoY %": st.column_config.NumberColumn(
                        format="%+.0f%%",
                        help="Year-over-year growth: this period vs the SAME window one year "
                             "ago. '—' = no sales in that window a year ago."),
                }
            else:
                _rows = []
                for t in _themes:
                    _rows.append({
                        "Theme":      t["label"],
                        "SKUs":       t["n_skus"],
                        "Units":      t["units"],
                        "Revenue":    t["revenue"],
                        "% of sales": round(100 * t["revenue"] / _tot_rev, 1),
                        "Gross profit": t["gross_profit"],
                        "Margin %":   t["margin_pct"],
                        "$ / SKU":    t["rev_per_sku"],
                        "YoY %":      t["growth_pct"],
                    })
                _colcfg = {
                    "Theme": st.column_config.TextColumn(
                        help="Gift niche, inferred from product names. Themes overlap — a "
                             "'Best Grandma' mug counts in both Grandparents and Grandma."),
                    "SKUs": st.column_config.NumberColumn(
                        help="Distinct products in this theme that sold during the period."),
                    "Units": st.column_config.NumberColumn(
                        help="Total units sold during the period."),
                    "Revenue": st.column_config.NumberColumn(
                        format="$%d",
                        help="Gross sales (item price × qty) during the period, converted to USD."),
                    "% of sales": st.column_config.NumberColumn(
                        format="%.1f%%",
                        help="This theme's revenue ÷ revenue across all themes. Sums to >100% "
                             "because themes overlap."),
                    "Gross profit": st.column_config.NumberColumn(
                        format="$%d",
                        help="Revenue − COGS (SellerBoard landed cost per unit). This is BEFORE "
                             "Amazon fees and advertising."),
                    "Margin %": st.column_config.NumberColumn(
                        format="%.1f%%",
                        help="Gross profit ÷ Revenue = (Revenue − COGS) ÷ Revenue. Product margin "
                             "only — it does NOT yet subtract Amazon fees or ad spend, so the real "
                             "take-home is lower."),
                    "$ / SKU": st.column_config.NumberColumn(
                        format="$%d",
                        help="Revenue ÷ number of SKUs. High revenue from few SKUs = an efficient "
                             "niche with room to add variations (your 'develop next' signal)."),
                    "YoY %": st.column_config.NumberColumn(
                        format="%+.0f%%",
                        help="Year-over-year growth: revenue this period vs the SAME calendar "
                             "window one year ago. Removes seasonality (Q4 gift peak). '—' = no "
                             "sales in that window a year ago."),
                }
            st.dataframe(
                pd.DataFrame(_rows), use_container_width=True, hide_index=True,
                column_config=_colcfg,
            )
            if _per_sku:
                st.caption(
                    "**Per-SKU view** — every $ column is divided by the theme's SKU count, "
                    "so a 3-SKU theme and an 11-SKU theme compare fairly (which product "
                    "*pulls its weight* best). Sorted by Revenue / SKU. Margin % is a ratio "
                    "so it's unchanged. Gross profit is **before** Amazon fees/ads."
                )
            else:
                st.caption(
                    "Themes overlap on purpose (a 'Best Grandma' mug counts in both Grandparents "
                    "and Grandma), so columns sum to more than 100%. Gross profit = revenue − COGS, "
                    "**before** Amazon fees/ads (so the ~90% margins are not take-home). "
                    "YoY % compares to the same window one year ago to neutralise seasonality."
                )

    # ══════════════════════════════════════════════════════════════════════════
    # BUNDLES VIEW
    # ══════════════════════════════════════════════════════════════════════════
    if _page == "bundles":
        # ── Import ────────────────────────────────────────────────────────────
        with st.expander("📤 Import Bundle Performance CSV", expanded=(count_bundle_rows() == 0)):
            st.markdown(
                f"<p style='color:{T['text_secondary']};font-size:0.85rem;'>"
                "Download from Seller Central → Reports → Business Reports → "
                "<b>Bundle Performance</b>. Duplicates are handled automatically.</p>",
                unsafe_allow_html=True,
            )
            _bundle_file = st.file_uploader("Upload Bundle CSV", type=["csv", "txt"], key="bundle_csv")
            if _bundle_file and st.button("📥 Import Bundles", type="primary", key="bundle_import_btn"):
                with st.spinner("Importing..."):
                    _bn, _bw = import_bundle_csv(_bundle_file)
                for w in _bw[:5]:
                    st.warning(w)
                if _bn > 0:
                    st.success(f"✅ Imported {_bn} rows.")
                    st.session_state.pop("cat_state", None)   # catalog may have new rows
                    st.session_state.pop("cat_ed", None)
                    st.rerun()
                else:
                    st.error("No rows imported. Check warnings above.")

        _b_total = count_bundle_rows()
        if _b_total == 0:
            st.info("No bundle data yet. Import an Amazon Bundle Performance CSV above.")
        else:
            _b_min, _b_max = get_bundle_date_range()

            # ── Image fetch ───────────────────────────────────────────────────
            _b_img_map_check = get_asin_image_map()
            _b_missing_imgs  = [a for a in get_bundle_asins() if a not in _b_img_map_check]
            if _b_missing_imgs:
                _bimg_col1, _bimg_col2 = st.columns([3, 1])
                with _bimg_col1:
                    st.caption(f"🖼️ {len(_b_missing_imgs)} bundle ASIN(s) are missing product images: "
                               f"{', '.join(_b_missing_imgs)}")
                with _bimg_col2:
                    if st.button("🔍 Fetch Bundle Images", key="bundle_fetch_imgs"):
                        with st.spinner(f"Fetching images for {len(_b_missing_imgs)} ASIN(s)…"):
                            _bimg_results = fetch_bundle_images()
                        _bfound = sum(1 for v in _bimg_results.values() if v != "NOT_FOUND")
                        st.success(f"✅ Found {_bfound} / {len(_bimg_results)} images.")
                        st.session_state.pop("cat_state", None)
                        st.session_state.pop("cat_ed", None)
                        st.rerun()

            # ── Period selector ───────────────────────────────────────────────
            _bp_col1, _bp_col2, _bp_col3 = st.columns([2, 2, 2])
            with _bp_col1:
                _b_period = st.selectbox(
                    "Period", [30, 60, 90, 180, 365], index=2,
                    format_func=lambda v: f"{v} days", key="bundle_period"
                )
            with _bp_col2:
                _b_metric = st.radio(
                    "Metric", ["Units", "Revenue"], horizontal=True, key="bundle_metric"
                )

            # ── KPI bar ───────────────────────────────────────────────────────
            _bsum = get_bundle_summary()
            _total_units   = int(_bsum["total_units"].sum())   if not _bsum.empty else 0
            _total_revenue = float(_bsum["total_revenue"].sum()) if not _bsum.empty else 0
            _num_asins     = len(_bsum) if not _bsum.empty else 0

            _bk1, _bk2, _bk3, _bk4 = st.columns(4)
            _bk1.markdown(f'<div class="metric-card"><p class="metric-val">{_total_units:,}</p><p class="metric-label">Bundles Sold</p></div>', unsafe_allow_html=True)
            _bk2.markdown(f'<div class="metric-card"><p class="metric-val">${_total_revenue:,.0f}</p><p class="metric-label">Total Revenue</p></div>', unsafe_allow_html=True)
            _bk3.markdown(f'<div class="metric-card"><p class="metric-val">{_num_asins}</p><p class="metric-label">Bundle ASINs</p></div>', unsafe_allow_html=True)
            _bk4.markdown(f'<div class="metric-card"><p class="metric-val">{_b_min} → {_b_max}</p><p class="metric-label">Date Range</p></div>', unsafe_allow_html=True)

            st.markdown("<div style='margin:10px 0 4px;'></div>", unsafe_allow_html=True)

            # ── Trend chart ───────────────────────────────────────────────────
            _b_trend_all = get_bundle_daily_trend(days=_b_period)
            _b_trend_per = get_bundle_per_asin_trend(days=_b_period)

            if not _b_trend_per.empty:
                _b_chart_df = _b_trend_per.pivot_table(
                    index="sale_date", columns="bundle_asin",
                    values="bundles_sold", aggfunc="sum", fill_value=0
                )
                _b_chart_df.index.name = "Date"
                st.line_chart(_b_chart_df, use_container_width=True, height=200)

            # ── Matrix table ──────────────────────────────────────────────────
            if _b_metric == "Units":
                _b_matrix = get_bundle_units_matrix(days=_b_period)
                _val_label = "units"
            else:
                _b_matrix = get_bundle_revenue_matrix(days=_b_period)
                _val_label = "$"

            if not _b_matrix.empty:
                # Attach product images from catalog
                _b_img_map = get_asin_image_map()
                _b_matrix.insert(0, "img", _b_matrix["bundle_asin"].map(_b_img_map))

                _b_date_cols = [c for c in _b_matrix.columns
                                if c not in ("bundle_asin", "title", "img", "Total")]
                _b_col_cfg = {
                    "img":          st.column_config.ImageColumn("", width=55),
                    "bundle_asin":  st.column_config.TextColumn("ASIN",    width="small"),
                    "title":        st.column_config.TextColumn("Title",   width="large"),
                    "Total":        st.column_config.NumberColumn("Total", format="%d" if _b_metric == "Units" else "$%.2f"),
                }
                for _dc in _b_date_cols:
                    _b_col_cfg[_dc] = st.column_config.NumberColumn(
                        _dc, format="%d" if _b_metric == "Units" else "$%.2f"
                    )

                st.dataframe(
                    _b_matrix,
                    use_container_width=True,
                    hide_index=True,
                    column_config=_b_col_cfg,
                )

                # ── Download ──────────────────────────────────────────────────
                st.download_button(
                    "⬇️ Download as CSV",
                    data=_b_matrix.drop(columns=["img"], errors="ignore").to_csv(index=False).encode(),
                    file_name=f"bundle_sales_{_b_metric.lower()}.csv",
                    mime="text/csv",
                    key="bundle_dl",
                )

            # ── Danger zone ───────────────────────────────────────────────────
            with st.expander("🗑️ Danger Zone", expanded=False):
                st.warning("This will permanently delete **all** bundle data.")
                if st.button("🗑️ Delete All Bundle Data", type="secondary", key="bundle_clear"):
                    _del_n = clear_all_bundles()
                    st.success(f"Deleted {_del_n} rows.")
                    st.rerun()

    # ══════════════════════════════════════════════════════════════════════════
    # ORDERS VIEW (original content)
    # ══════════════════════════════════════════════════════════════════════════

    if _page == "units-sold":
        # ── Import orders ─────────────────────────────────────────────────────────
        with st.expander("📤 Import Amazon Orders CSV", expanded=(count_orders() == 0)):
            st.markdown(
                f"<p style='color:{T['text_secondary']};font-size:0.85rem;'>"
                f"Download from Seller Central → Reports → Business Reports → Orders. "
                f"You can import multiple files — duplicates are handled automatically.</p>",
                unsafe_allow_html=True
            )
            st.markdown(
                f"<p style='color:{T['text_secondary']};font-size:0.82rem;'>"
                f"Marketplace is auto-detected from the <code>sales-channel</code> or <code>currency</code> column in your CSV. "
                f"No manual selection needed.</p>",
                unsafe_allow_html=True
            )
            orders_file = st.file_uploader("Upload Orders CSV", type=["csv", "txt"], key="orders_csv")

            if orders_file and st.button("📥 Import Orders", type="primary"):
                override = None  # always use CSV auto-detection
                with st.spinner("Importing..."):
                    n, warns = import_orders_csv(orders_file, marketplace_override=override)
                if warns:
                    for w in warns[:5]:
                        st.warning(w)
                if n > 0:
                    st.success(f"✅ Imported {n} orders.")
                    st.rerun()
                else:
                    st.error("No rows imported. Check warnings above.")

        # ── Stats bar ─────────────────────────────────────────────────────────────
        total_orders = count_orders()
        if total_orders == 0:
            st.info("No order data yet. Import an Amazon Orders CSV above to get started.")
        else:
            min_date, max_date = get_order_date_range()
            sc1, sc2, sc3 = st.columns(3)
            sc1.markdown(f'<div class="metric-card"><p class="metric-val">{total_orders:,}</p><p class="metric-label">Total Orders</p></div>', unsafe_allow_html=True)
            sc2.markdown(f'<div class="metric-card"><p class="metric-val">{min_date}</p><p class="metric-label">Earliest Date</p></div>', unsafe_allow_html=True)
            sc3.markdown(f'<div class="metric-card"><p class="metric-val">{max_date}</p><p class="metric-label">Latest Date</p></div>', unsafe_allow_html=True)

            st.markdown("<div style='margin: 6px 0 0;'></div>", unsafe_allow_html=True)

            # ── Order Search ──────────────────────────────────────────────────────
            with st.expander("🔍 Order Lookup — search by recipient / address / zip", expanded=False):
                st.markdown(
                    f"<p style='color:{T['text_secondary']};font-size:0.84rem;margin:0 0 10px;'>"
                    "Find a specific order when a customer contacts you with their address details. "
                    "Leave any field blank to ignore it. Returns up to 500 matches.</p>",
                    unsafe_allow_html=True,
                )
                _sc1, _sc2, _sc3 = st.columns(3)
                with _sc1:
                    _srch_name    = st.text_input("👤 Recipient / buyer name", key="srch_name",
                                                   placeholder="e.g. John Smith")
                    _srch_country = st.text_input("🌍 Country (code or name)", key="srch_country",
                                                   placeholder="e.g. US  or  United States")
                with _sc2:
                    _srch_address = st.text_input("🏠 Address / City / State", key="srch_address",
                                                   placeholder="e.g. Main St  or  Brooklyn")
                    _srch_zip     = st.text_input("📮 Zip / Postal code", key="srch_zip",
                                                   placeholder="e.g. 10001")
                with _sc3:
                    _srch_from = st.date_input("📅 Order from", value=None, key="srch_from")
                    _srch_to   = st.date_input("📅 Order to",   value=None, key="srch_to")

                _srch_btn = st.button("🔍 Search Orders", type="primary", key="srch_btn")

                if _srch_btn:
                    _any_filter = any([
                        _srch_name.strip(), _srch_address.strip(),
                        _srch_zip.strip(), _srch_country.strip(),
                        _srch_from, _srch_to,
                    ])
                    if not _any_filter:
                        st.warning("Please enter at least one search term.")
                    else:
                        with st.spinner("Searching..."):
                            _srch_df = search_orders_by_address(
                                name        = _srch_name,
                                address     = _srch_address,
                                zip_code    = _srch_zip,
                                country     = _srch_country,
                                date_from   = str(_srch_from) if _srch_from else "",
                                date_to     = str(_srch_to)   if _srch_to   else "",
                            )
                        if _srch_df.empty:
                            st.info("No orders found matching your search.")
                        else:
                            st.success(f"Found **{len(_srch_df)}** order line(s).")
                            # Friendly column labels
                            _srch_display = _srch_df.rename(columns={
                                "order_id":         "Order ID",
                                "order_date":       "Date",
                                "asin":             "ASIN",
                                "title":            "Product",
                                "marketplace":      "Marketplace",
                                "quantity":         "Qty",
                                "item_price":       "Price",
                                "currency":         "Currency",
                                "order_status":     "Status",
                                "ship_name":        "Ship-to Name",
                                "buyer_name":       "Buyer Name",
                                "ship_address_1":   "Address",
                                "ship_city":        "City",
                                "ship_state":       "State",
                                "ship_postal_code": "Zip",
                                "ship_country":     "Country",
                                "buyer_email":      "Email",
                            })
                            st.dataframe(
                                _srch_display,
                                use_container_width=True,
                                hide_index=True,
                                column_config={
                                    "Order ID":   st.column_config.TextColumn("Order ID", width="medium"),
                                    "Date":       st.column_config.TextColumn("Date",     width="small"),
                                    "Product":    st.column_config.TextColumn("Product",  width="large"),
                                    "Qty":        st.column_config.NumberColumn("Qty",    width="small"),
                                    "Price":      st.column_config.NumberColumn("Price",  format="%.2f"),
                                    "Address":    st.column_config.TextColumn("Address",  width="medium"),
                                },
                            )
                            # Download button
                            _csv_bytes = _srch_display.to_csv(index=False).encode()
                            st.download_button(
                                "⬇️ Download results as CSV",
                                data=_csv_bytes,
                                file_name="order_search_results.csv",
                                mime="text/csv",
                                key="srch_download",
                            )

            # ── Filters ───────────────────────────────────────────────────────────
            available_markets = get_marketplaces()
            _PRIORITY = ["amazon.com", "amazon.ca", "amazon.co.uk"]
            _SEP      = "── Other ──────────────"
            _main     = [m for m in _PRIORITY if m in available_markets]
            _others   = sorted(m for m in available_markets if m not in _PRIORITY)
            mkt_options = ["all"] + _main + ([_SEP] + _others if _others else [])

            fcol1, fcol2, fcol3, fcol4 = st.columns([2, 2, 2, 1])
            with fcol1:
                sel_market_raw = st.selectbox("Marketplace", mkt_options, key="dash_market")
                # Treat separator as "all"
                if sel_market_raw == _SEP:
                    sel_market_raw = "all"
                sel_market = None if sel_market_raw == "all" else sel_market_raw
            with fcol2:
                view_mode = st.radio("View", ["Daily", "Weekly"], horizontal=True, key="dash_view")
            with fcol3:
                period_opts = [7, 14, 30, 60, 90] if view_mode == "Daily" else [4, 8, 12, 26, 52]
                period_labels = [f"{v} days" for v in period_opts] if view_mode == "Daily" else [f"{v} weeks" for v in period_opts]
                period_idx = 2
                days_back_raw = st.selectbox("Period", period_opts, index=period_idx,
                                             format_func=lambda v: f"{v} {'days' if view_mode == 'Daily' else 'weeks'}",
                                             key="dash_days")
            with fcol4:
                if view_mode == "Weekly":
                    yoy_mode = st.checkbox("YoY", value=False, key="dash_yoy",
                                           help="Compare to same week last year")
                else:
                    yoy_mode = False

            # ── ASIN / product search + pending toggle ────────────────────────────
            _dash_s1, _dash_s2 = st.columns([5, 2])
            with _dash_s1:
                _asin_search = st.text_input(
                    "🔍 Search ASIN or product name",
                    value="",
                    placeholder="Filter rows by ASIN or title…",
                    key="dash_asin_search",
                )
            with _dash_s2:
                st.markdown("<div style='margin-top:28px'>", unsafe_allow_html=True)
                _include_pending = st.checkbox(
                    "Include Pending orders",
                    value=True,
                    key="dash_include_pending",
                    help="Pending orders are real orders but not yet shipped. "
                         "Uncheck to see confirmed/shipped only.",
                )
                st.markdown("</div>", unsafe_allow_html=True)

            # ── Load change log early so matrix can use it ────────────────────────
            cl_df = get_change_log(marketplace=sel_market, days=days_back_raw if view_mode == "Daily" else days_back_raw * 7)

            def _to_week_start(date_str: str) -> str:
                """Monday of the week containing d (Mon-start, Monday included) —
                matches SQLite date(d,'-6 days','weekday 1')."""
                d = pd.Timestamp(date_str)
                return (d - pd.Timedelta(days=d.weekday())).strftime("%Y-%m-%d")

            if not cl_df.empty:
                if view_mode == "Daily":
                    change_set = {(str(r.asin), str(r.log_date)) for _, r in cl_df.iterrows()}
                else:
                    change_set = {(str(r.asin), _to_week_start(str(r.log_date))) for _, r in cl_df.iterrows()}
            else:
                change_set = set()

            # ── Units matrix ──────────────────────────────────────────────────────
            st.divider()
            if yoy_mode:
                st.markdown("### Units Sold — Δ vs same week LY "
                            "<span style='font-size:0.8rem;color:#888;font-weight:400'>"
                            "(this year − last year)</span>", unsafe_allow_html=True)
            else:
                compare_label = "vs prev week" if view_mode == "Weekly" else "vs prev day"
                st.markdown(f"### Units Sold — color coded {compare_label}")
            # Days are purchase days in each marketplace's local time (see
            # db/marketplace_tz.py). A column is "partial" when a marketplace selling in
            # the period was last imported before that column's last day ended in ITS zone.
            import datetime as _dt
            _span_days = days_back_raw * 7 if view_mode == "Weekly" else days_back_raw
            _today_d   = _dt.date.today()
            _cutoff_d  = _today_d - _dt.timedelta(days=_span_days)
            _ty_win    = (_cutoff_d, _today_d + _dt.timedelta(days=1))   # +1: zones ahead of the server
            _cov       = get_orders_coverage(sel_market, windows=[_ty_win],
                                             include_pending=_include_pending)
            _untimed   = _cov["untimed"]
            if yoy_mode:   # last year's rows feed the YoY deltas too
                _ly_win  = (_cutoff_d - _dt.timedelta(days=364), _today_d - _dt.timedelta(days=364))
                _untimed += get_orders_coverage(sel_market, windows=[_ly_win],
                                                include_pending=_include_pending)["untimed"]
            # Latin tokens are wrapped in <bdi> so the RTL line doesn't reorder them.
            _cap_style = f"color:{T['text_secondary']};font-size:0.82rem;margin:0 0 0.4rem"
            _tz_note   = ("לפי יום הרכישה <b>בשעון המקומי של ה-<bdi>marketplace</bdi></b>. "
                          "ב-<bdi>amazon.com</bdi> זה שעון החוף המערבי, כמו ב-"
                          "<bdi style='white-space:nowrap'>Seller Central</bdi>.")
            if view_mode == "Weekly":
                st.markdown(
                    f"<div dir='rtl' style='{_cap_style}'>כל עמודה = שבוע <b>שני→ראשון</b> "
                    f"המתויג לפי יום שני (כולל אותו), {_tz_note} ריחוף על כותרת מראה את "
                    "התאריכים. מבוטלות לא נספרות; ממתינות לפי הסימון.</div>",
                    unsafe_allow_html=True,
                )
            else:
                st.markdown(
                    f"<div dir='rtl' style='{_cap_style}'>כל עמודה = יום רכישה מלא, {_tz_note} "
                    "ריחוף על כותרת מראה פרטים.</div>",
                    unsafe_allow_html=True,
                )
            if _untimed:
                st.markdown(
                    f"<div dir='rtl' style='color:{T['score_mid']};font-size:0.82rem;"
                    f"margin:0 0 0.4rem'>⚠ {_untimed:,} שורות הזמנה בתקופה נשמרו בלי שעת רכישה, "
                    "ולכן נספרות לפי התאריך שבקובץ בלי התאמת שעון. העלאה מחדש של דוח "
                    "<bdi style='white-space:nowrap'>All Orders</bdi> תתקן אותן.</div>",
                    unsafe_allow_html=True,
                )

            ly_matrix = None
            if view_mode == "Daily":
                matrix = get_units_matrix(marketplace=sel_market, days=days_back_raw,
                                          include_pending=_include_pending)
                threshold = 30
            elif yoy_mode:
                matrix, ly_matrix = get_weekly_units_matrix_yoy(
                    marketplace=sel_market, weeks=days_back_raw,
                    include_pending=_include_pending,
                )
                threshold = 20
            else:
                matrix = get_weekly_units_matrix(marketplace=sel_market, weeks=days_back_raw,
                                                 include_pending=_include_pending)
                threshold = 20

            # Apply ASIN / title search filter
            if _asin_search.strip():
                _q = _asin_search.strip().upper()
                _mask = (
                    matrix["asin"].str.upper().str.contains(_q, na=False) |
                    matrix["title"].str.upper().str.contains(_q, na=False)
                )
                matrix = matrix[_mask].reset_index(drop=True)
                if yoy_mode and ly_matrix is not None and not ly_matrix.empty:
                    _ly_mask = (
                        ly_matrix["asin"].str.upper().str.contains(_q, na=False) |
                        ly_matrix["title"].str.upper().str.contains(_q, na=False)
                    )
                    ly_matrix = ly_matrix[_ly_mask].reset_index(drop=True)

            if matrix.empty:
                st.info("No data for the selected filters.")
            else:
                date_cols = [c for c in matrix.columns if c not in ("asin", "title")]

                # Build pct_change matrix aligned to matrix index
                pct = pd.DataFrame(index=matrix.index, columns=date_cols, dtype=float)
                for i, col in enumerate(date_cols):
                    if yoy_mode and ly_matrix is not None and col in ly_matrix.columns:
                        ly_by_asin = ly_matrix.groupby("asin")[col].sum()
                        ly_vals = ly_by_asin.reindex(matrix["asin"].values).values
                        cur_vals = matrix[col].values.astype(float)
                        pct[col] = pd.Series(
                            [(c - l) / l * 100 if l and l > 0 else None
                             for c, l in zip(cur_vals, ly_vals)],
                            index=matrix.index
                        )
                    elif i + 1 < len(date_cols):
                        prev = matrix[date_cols[i + 1]].replace(0, None)
                        pct[col] = (matrix[col] - matrix[date_cols[i + 1]]) / prev * 100
                    else:
                        pct[col] = None

                pct_indexed = pct  # shares integer index with matrix

                # ── YoY delta matrix (this year − same week last year) ────────────
                # In YoY mode the cells (and totals) show the signed difference in
                # units vs the same week last year, coloured by sign.
                _delta = None
                if yoy_mode and ly_matrix is not None and not ly_matrix.empty:
                    _delta = pd.DataFrame(index=matrix.index, columns=date_cols, dtype=float)
                    for col in date_cols:
                        cur_vals = matrix[col].values.astype(float)
                        if col in ly_matrix.columns:
                            ly_by_asin = ly_matrix.groupby("asin")[col].sum()
                            ly_vals = ly_by_asin.reindex(matrix["asin"].values).fillna(0).values
                        else:
                            ly_vals = 0.0
                        _delta[col] = cur_vals - ly_vals

                # ── Latest change log per ASIN ────────────────────────────────────
                from db.database import get_conn as _gcl
                _cl_conn = _gcl()
                if sel_market:
                    # Notes are per-marketplace — show only the selected market's latest
                    _lc_rows = _cl_conn.execute("""
                        SELECT asin, log_date, change_type, notes
                        FROM change_log
                        WHERE id IN (
                            SELECT MAX(id) FROM change_log
                            WHERE marketplace = ? GROUP BY asin
                        )
                    """, (sel_market,)).fetchall()
                else:
                    _lc_rows = _cl_conn.execute("""
                        SELECT asin, log_date, change_type, notes
                        FROM change_log
                        WHERE id IN (SELECT MAX(id) FROM change_log GROUP BY asin)
                    """).fetchall()
                _cl_conn.close()
                _last_change_map = {}
                for _r in _lc_rows:
                    _note = (str(_r["notes"] or "")).strip()[:35]
                    _note_part = f" · {_note}" if _note else ""
                    _last_change_map[str(_r["asin"])] = f"{_r['log_date']} · {_r['change_type']}{_note_part}"

                # ── Stock-limited days (Inventory › Stock-outs) ───────────────────
                # A cell is grey when stock cost it a real share of its sales: the units
                # lost that day (any day of that week) in the marketplaces shown are at
                # least _SO_GREY_SHARE of what it sold plus what it lost.
                _so_res = _so_get()
                _so_mkts = [sel_market] if sel_market else list(_SO_MKT)
                _so_dl = _so_day_lost(_so_res) if _so_res else {}
                _so_cells = set()
                if _so_dl:
                    _so_span_n = 7 if view_mode == "Weekly" else 1
                    for _i, _a in enumerate(matrix["asin"].astype(str)):
                        _au = _a.upper()
                        _dls = [_so_dl[(_au, _m)] for _m in _so_mkts if (_au, _m) in _so_dl]
                        if not _dls:
                            continue
                        for _c in date_cols:
                            try:
                                _c0 = date.fromisoformat(str(_c)[:10])
                            except ValueError:
                                continue
                            _lost = sum(_dl.get((_c0 + timedelta(days=_k)).isoformat(), 0.0)
                                        for _dl in _dls for _k in range(_so_span_n))
                            if _lost <= 0:
                                continue
                            _units = pd.to_numeric(matrix[_c].iloc[_i], errors="coerce")
                            _units = 0.0 if pd.isna(_units) else max(float(_units), 0.0)
                            if _lost >= _SO_GREY_SHARE * (_units + _lost):
                                _so_cells.add((_a, _c))
                _so_held, _so_short = _so_now(_so_res, _so_mkts) if _so_res else ([], [])
                _so_held_by, _so_short_by, _so_ev_by = {}, {}, {}
                for _r in _so_held:
                    _so_held_by.setdefault(str(_r["asin"]).upper(), []).append(_r)
                for _r in _so_short:
                    _so_short_by.setdefault(str(_r["asin"]).upper(), []).append(_r)
                for _ev in (_so_events(_so_res) if _so_res else []):
                    if _ev["marketplace"] in _so_mkts:
                        _so_ev_by.setdefault(str(_ev["asin"]).upper(), []).append(_ev)
                _SO_NOW_LBL = {"stockout": "out", "out_no_drop_yet": "out",
                               "projected_out": "projected out", "rationing": "short"}
                _SO_SEV = {"stockout": 0, "out_no_drop_yet": 1, "projected_out": 2, "rationing": 3}

                def _so_stock_text(asin) -> str:
                    _au = str(asin).upper()
                    _held = sorted(_so_held_by.get(_au, []),
                                   key=lambda r: (_SO_SEV.get(r.get("status"), 9),
                                                  -float(r.get("lost_per_day_7d") or 0)))
                    if _held:
                        _r = _held[0]
                        _t = (f"🔻 {_SO_MKT.get(_r['marketplace'], '')} "
                              f"{_SO_NOW_LBL.get(_r.get('status'), _r.get('status'))}")
                        if _r.get("since"):
                            _t += f" since {_so_short_date(_r['since'])}"
                        if float(_r.get("lost_so_far") or 0) >= 1:
                            _t += f" · ~{float(_r['lost_so_far']):,.0f} lost"
                        return _t + (f" (+{len(_held) - 1} mkt)" if len(_held) > 1 else "")
                    _last = ""
                    _evs = [e for e in _so_ev_by.get(_au, []) if e["end"] >= _cutoff_d.isoformat()]
                    if _evs:
                        _e = max(_evs, key=lambda e: e["end"])
                        _what = "out" if _e["cause"] == "stockout" else "short"
                        _when = (f"since {_so_short_date(_e['start'])} (ongoing)" if _e.get("ongoing")
                                 else f"{_so_short_date(_e['start'])}–{_so_short_date(_e['end'])}")
                        _last = (f"{_SO_MKT.get(_e['marketplace'], '')} {_what} {_when}"
                                 f" · ~{float(_e['lost_units']):,.0f} lost")
                    _sh = _so_short_by.get(_au)
                    if _sh:
                        _parts = []
                        for _st, _w in (("running_short", "running short"),
                                        ("out_not_counted", "out, not counted (your ✘ or low confidence)")):
                            _ms = sorted(_SO_MKT.get(r["marketplace"], "") for r in _sh if r["status"] == _st)
                            if _ms:
                                _parts.append(f"{', '.join(_ms)} {_w}")
                        return "🟡 " + "; ".join(_parts) + (f"; last {_last}" if _last else "")
                    return _last

                # Freeze asin + title by setting them as the DataFrame index
                display = matrix.set_index(["asin", "title"])

                # Pre-format cell values: numbers with commas, ⚑ appended for changed cells
                display_marked = display.copy().astype(object)

                # Insert image thumbnail as column 0, then "Last Change"
                _sales_img_map = get_asin_image_map()
                display_marked.insert(0, "Image", [
                    _sales_img_map.get(str(asin).upper(), "")
                    for asin, _ in display_marked.index
                ])
                display_marked.insert(1, "Last Change", [
                    _last_change_map.get(str(asin), "—")
                    for asin, _ in display_marked.index
                ])

                # Store date columns as integers (enables numeric sort).
                # Changed cells are still highlighted yellow by _color_matrix below.
                for col in date_cols:
                    col_idx = display_marked.columns.get_loc(col)
                    for pos, (asin, title) in enumerate(display_marked.index):
                        # YoY → show the signed delta; otherwise the absolute count
                        val = _delta[col].iloc[pos] if _delta is not None \
                            else display_marked.iloc[pos, col_idx]
                        try:
                            display_marked.iloc[pos, col_idx] = int(float(val)) if pd.notna(val) else 0
                        except (ValueError, TypeError):
                            display_marked.iloc[pos, col_idx] = 0

                # ── Per-ASIN row totals — inserted right after "Last Change" ──────
                _totals_src = _delta if _delta is not None else matrix
                asin_row_totals = _totals_src[date_cols].sum(axis=1).astype(int)
                _lc_pos = display_marked.columns.get_loc("Last Change")
                display_marked.insert(_lc_pos + 1, "Total", asin_row_totals.values)
                if _so_res is not None:
                    display_marked.insert(_lc_pos + 1, "Stock", [
                        _so_stock_text(asin) for asin, _ in display_marked.index])

                col_cfg = {
                    "Image":       st.column_config.ImageColumn("",           width=55),
                    "asin":        st.column_config.TextColumn("ASIN",        width=120),
                    "title":       st.column_config.TextColumn("Title",       width=200),
                    "Last Change": st.column_config.TextColumn("Last Change", width=220),
                    "Total":       st.column_config.NumberColumn("Total",      width=90),
                    "Stock":       st.column_config.TextColumn(
                        "Stock", width=210,
                        help="Out or short now, or the last stock-caused drop in the period "
                             "(Inventory › Stock-outs). Grey cells = sales held back by stock."),
                }
                # ── Per-column tooltips: the exact date window each column covers ──
                # (_cutoff_d / _cov are computed above, next to the caption)
                def _is_partial(last_day) -> bool:
                    return any(pd.Timestamp(cov, tz="UTC") < local_day_end_utc(last_day, m)
                               for m, cov in _cov["coverage"].items())

                def _col_help(dc: str) -> str:
                    try:
                        start = _dt.date.fromisoformat(str(dc))
                    except ValueError:
                        return ""
                    if view_mode == "Weekly":
                        end = start + _dt.timedelta(days=6)
                        parts = [f"שבוע: שני {start:%d.%m} עד ראשון {end:%d.%m} (כולל), "
                                 "לפי יום הרכישה בשעון המקומי."]
                        if yoy_mode:
                            parts.append("התא = השנה פחות שבוע מקביל אשתקד.")
                        if _is_partial(end):
                            parts.append("⚠ חלקי — הייבוא האחרון היה לפני סוף השבוע.")
                        if start < _cutoff_d:
                            parts.append("⚠ נחתך בסף התקופה.")
                        body = " ".join(parts)
                    else:
                        body = f"{start:%d.%m} — יום רכישה מלא בשעון המקומי."
                        if _is_partial(start):
                            body += " ⚠ חלקי — הייבוא האחרון היה לפני סוף היום."
                    # RTL-isolate so Hebrew orders correctly inside the LTR tooltip
                    # (tooltip bottom spacing is handled in CSS via .e1bi6yfx2).
                    return chr(0x2067) + body + chr(0x2069)   # RLI … PDI

                for _dc in date_cols:
                    col_cfg[_dc] = st.column_config.NumberColumn(_dc, width=80, help=_col_help(_dc))

                # ── Totals row — prepended as row 0 in the same dataframe ─────────
                _col_sums    = {col: int(_totals_src[col].sum()) for col in date_cols}
                _grand_total = sum(_col_sums.values())
                _totals_row  = pd.DataFrame(
                    [{
                        "Image":       "",
                        "Last Change": "",
                        **({"Stock": ""} if _so_res is not None else {}),
                        "Total":       _grand_total,
                        **{col: _col_sums[col] for col in date_cols},
                    }],
                    index=pd.MultiIndex.from_tuples(
                        [("📊 TOTAL", "")], names=display_marked.index.names
                    ),
                )
                display_with_totals = pd.concat([_totals_row, display_marked])

                def _color_matrix(df):
                    styles = pd.DataFrame("", index=df.index, columns=df.columns)
                    # Row 0 is always the totals row — bold gray, no pct coloring
                    for col_name in df.columns:
                        styles.iloc[0, styles.columns.get_loc(col_name)] = (
                            "background-color:#e8edf2;color:#24292f;font-weight:700;"
                        )
                    # Rows 1+ are data rows — color by day-over-day pct change
                    for col in date_cols:
                        if col not in df.columns:
                            continue
                        for data_pos, idx in enumerate(matrix.index):
                            df_pos = data_pos + 1  # +1 because row 0 is totals
                            col_loc = styles.columns.get_loc(col)
                            _green = "background-color:#1a7f3733;color:#1a7f37;font-weight:600"
                            _red   = "background-color:#cf222e22;color:#cf222e;font-weight:600"
                            if _delta is not None:
                                # YoY: colour by the sign of the unit difference
                                try:
                                    dv = float(_delta.loc[idx, col])
                                except (TypeError, ValueError):
                                    continue
                                if dv > 0:
                                    styles.iloc[df_pos, col_loc] = _green
                                elif dv < 0:
                                    styles.iloc[df_pos, col_loc] = _red
                            else:
                                p = pct_indexed.loc[idx, col]
                                try:
                                    p = float(p)
                                except (TypeError, ValueError):
                                    continue
                                if p >= threshold:
                                    styles.iloc[df_pos, col_loc] = _green
                                elif p <= -threshold:
                                    styles.iloc[df_pos, col_loc] = _red
                    # Change-set highlighting (skip totals row at pos 0)
                    if change_set:
                        for pos, (asin, _title) in enumerate(df.index):
                            if pos == 0:
                                continue
                            for col in date_cols:
                                if col in df.columns and (str(asin), col) in change_set:
                                    col_loc = styles.columns.get_loc(col)
                                    if styles.iloc[pos, col_loc] == "":
                                        styles.iloc[pos, col_loc] = "background-color:#fff3b0;color:#7d4e00;font-weight:700"
                    # Stock-limited cells: grey wins over the change colours (the drop
                    # is explained), a change-log day keeps its yellow
                    if _so_cells:
                        _yellow = "background-color:#fff3b0;color:#7d4e00;font-weight:700"
                        for pos, (asin, _title) in enumerate(df.index):
                            if pos == 0:
                                continue
                            for col in date_cols:
                                if col in df.columns and (str(asin), col) in _so_cells:
                                    col_loc = styles.columns.get_loc(col)
                                    if styles.iloc[pos, col_loc] != _yellow:
                                        styles.iloc[pos, col_loc] = (
                                            "background-color:#d8dee4;color:#57606a;"
                                            "font-weight:600")
                    return styles

                # ── Held back by stock now (banner) ───────────────────────────────
                # Every product stock holds back in the marketplaces shown (same count as
                # Inventory › Stock-outs), not only those with a row: a product fully out
                # may have sold nothing in the period.
                _so_q = _asin_search.strip().upper()
                _so_vis = [r for r in _so_held
                           if not _so_q or _so_q in str(r["asin"]).upper()
                           or _so_q in str(r.get("name") or "").upper()]
                if _so_vis or _so_cells:
                    _so_shown = set(matrix["asin"].astype(str).str.upper())
                    st.markdown(_so_banner_he(_so_vis, _so_shown, view_mode == "Weekly",
                                              bool(_so_cells), _nav_where("stock-outs")),
                                unsafe_allow_html=True)
                elif _so_res is None and st.session_state.get("_so_error"):
                    st.caption("⚠️ Stock-out marks are not shown: the stock-out detector could not "
                               f"run (see {_nav_where('stock-outs')}).")

                # ── Single dataframe: totals row + all data rows ───────────────────
                styled = display_with_totals.style.apply(_color_matrix, axis=None)
                st.dataframe(styled, use_container_width=True, column_config=col_cfg)

                # ── Change log grouped by ASIN ────────────────────────────────────
                if change_set and not cl_df.empty:
                    visible_asins   = set(matrix["asin"].astype(str))
                    visible_changes = cl_df[cl_df["asin"].astype(str).isin(visible_asins)].sort_values(["asin", "log_date"])
                    if not visible_changes.empty:
                        blocks = ""
                        for asin_val, grp in visible_changes.groupby("asin"):
                            rows_html = "".join(
                                f"<tr>"
                                f"<td style='padding:2px 12px 2px 0;color:#888;font-size:0.81rem;'>{r.log_date}</td>"
                                f"<td style='padding:2px 12px 2px 0;'><span style='background:#fff3b0;padding:1px 7px;"
                                f"border-radius:4px;font-size:0.79rem;font-weight:600;color:#7d4e00;'>"
                                f"{r.change_type.capitalize()}</span></td>"
                                f"<td style='padding:2px 0;color:#444;font-size:0.81rem;'>{r.get('notes') or ''}</td>"
                                f"</tr>"
                                for _, r in grp.iterrows()
                            )
                            blocks += (
                                f"<div style='margin-bottom:8px;'>"
                                f"<span style='font-weight:700;font-size:0.82rem;'>⚑ {asin_val}</span>"
                                f"<table style='border-collapse:collapse;margin-top:3px;'>{rows_html}</table></div>"
                            )
                        st.markdown(
                            f"<div style='margin-top:8px;padding:10px 14px;border-left:3px solid #d4a72c;"
                            f"background:#fffdf0;border-radius:4px;'>{blocks}</div>",
                            unsafe_allow_html=True
                        )

                # ── Legend ────────────────────────────────────────────────────────
                if yoy_mode:
                    st.markdown(
                        "<p style='font-size:0.78rem;color:#888;margin-top:6px;'>"
                        "Each cell = <b>units this year − same week last year</b>. &nbsp;·&nbsp; "
                        "🟢 Green = sold more (e.g. <b>8</b> = 8 more) &nbsp;·&nbsp; "
                        "🔴 Red = sold fewer (e.g. <b>−5</b> = 5 fewer) &nbsp;·&nbsp; "
                        "⬜ White 0 = same as last year &nbsp;·&nbsp; "
                        "Same week = shifted by exactly 364 days (52 weeks)"
                        + (" &nbsp;·&nbsp; ⬜ Grey = this year's sales held back by stock (any day "
                           "of the week)" if _so_cells else "")
                        + "</p>",
                        unsafe_allow_html=True
                    )
                else:
                    period = "previous day" if view_mode == "Daily" else "previous week"
                    st.markdown(
                        f"<p style='font-size:0.78rem;color:#888;margin-top:6px;'>"
                        f"🟢 Green = &gt;+{threshold}% vs {period} &nbsp;·&nbsp; "
                        f"🔴 Red = &gt;−{threshold}% vs {period}"
                        + (" &nbsp;·&nbsp; ⬜ Grey = sales held back by stock"
                           + (" (any day of the week)" if view_mode == "Weekly" else "")
                           + (" in US / CA / UK" if not sel_market else "")
                           if _so_cells else "")
                        + "</p>",
                        unsafe_allow_html=True
                    )

                if not cl_df.empty:
                    st.markdown("<p style='font-size:0.78rem;color:#888;margin-top:4px;'>🟡 Yellow cell = change logged on that date</p>", unsafe_allow_html=True)

            # ── Change log per product ────────────────────────────────────────────
            st.divider()
            st.markdown("### 📝 Change Log")
            st.markdown(
                f"<p style='color:{T['text_secondary']};font-size:0.85rem;'>"
                f"Record manual changes (price, image, title, deal) to track their sales impact.</p>",
                unsafe_allow_html=True
            )

            with st.form("change_log_form"):
                cl1, cl2, cl3 = st.columns([2, 2, 3])
                with cl1:
                    cl_asin = st.text_input("ASIN", placeholder="B0XXXXXXXX")
                with cl2:
                    cl_type = st.selectbox("Change Type", ["bid", "price", "image", "title", "deal", "listing", "other"])
                with cl3:
                    cl_notes = st.text_input("Notes", placeholder="Reduced price from $29.99 to $24.99")
                cl_date = st.date_input("Date", value=date.today())
                cl_mkt  = st.selectbox("Marketplace", ["amazon.com", "amazon.co.uk", "amazon.ca", "amazon.com.au", "amazon.de"], key="cl_market")

                if st.form_submit_button("➕ Add Entry"):
                    if cl_asin.strip():
                        from db.database import get_conn
                        conn2 = get_conn()
                        with conn2:
                            conn2.execute(
                                "INSERT INTO change_log (log_date, asin, marketplace, change_type, notes) VALUES (?,?,?,?,?)",
                                (str(cl_date), cl_asin.strip().upper(), cl_mkt, cl_type, cl_notes)
                            )
                        conn2.close()
                        st.success("✅ Logged.")
                        st.rerun()
                    else:
                        st.warning("ASIN is required.")

            # ── Manage existing entries: edit / delete / add (Excel-like) ──────
            from db.database import get_conn as _clm_conn_fn
            _clm_conn = _clm_conn_fn()
            _clm_rows = _clm_conn.execute(
                "SELECT id, log_date, asin, marketplace, change_type, notes "
                "FROM change_log ORDER BY log_date DESC, id DESC LIMIT 200"
            ).fetchall()
            _clm_conn.close()

            if _clm_rows:
                with st.expander(f"✏️ Edit / delete entries ({len(_clm_rows)})", expanded=False):
                    st.caption(
                        "Edit any cell, delete a row with the trash icon on its left, or add a "
                        "row at the bottom — then click Save changes."
                    )
                    _cl_orig = pd.DataFrame(
                        [dict(r) for r in _clm_rows],
                        columns=["id", "log_date", "asin", "marketplace", "change_type", "notes"],
                    )
                    _CL_MKTS  = ["amazon.com", "amazon.co.uk", "amazon.ca", "amazon.com.au", "amazon.de"]
                    _CL_TYPES = ["bid", "price", "image", "title", "deal", "listing", "other"]
                    _cl_ver = st.session_state.get("cl_editor_ver", 0)
                    _cl_edited = st.data_editor(
                        _cl_orig, key=f"cl_manage_editor_{_cl_ver}", num_rows="dynamic",
                        hide_index=True, use_container_width=True,
                        column_config={
                            "id": None,
                            "log_date":    st.column_config.TextColumn("Date", help="YYYY-MM-DD"),
                            "asin":        st.column_config.TextColumn("ASIN"),
                            "marketplace": st.column_config.SelectboxColumn("Marketplace", options=_CL_MKTS),
                            "change_type": st.column_config.SelectboxColumn("Type", options=_CL_TYPES),
                            "notes":       st.column_config.TextColumn("Notes", width="large"),
                        },
                    )
                    if st.button("💾 Save changes", key="cl_manage_save", type="primary"):
                        _orig_by_id = {int(r["id"]): dict(r) for r in _clm_rows}
                        _seen, _upd, _del, _ins = set(), 0, 0, 0
                        _cw = _clm_conn_fn()
                        with _cw:
                            for _row in _cl_edited.to_dict("records"):
                                _rid  = _row.get("id")
                                _asin = str(_row.get("asin") or "").strip().upper()
                                if _rid is None or (isinstance(_rid, float) and pd.isna(_rid)):
                                    if _asin:  # newly added row
                                        _cw.execute(
                                            "INSERT INTO change_log (log_date, asin, marketplace, change_type, notes) VALUES (?,?,?,?,?)",
                                            (str(_row.get("log_date") or date.today()), _asin,
                                             _row.get("marketplace") or "amazon.com",
                                             _row.get("change_type") or "other",
                                             str(_row.get("notes") or "")))
                                        _ins += 1
                                    continue
                                _rid = int(_rid); _seen.add(_rid)
                                _o = _orig_by_id.get(_rid)
                                if not _o:
                                    continue
                                _new = (str(_row.get("log_date") or ""), _asin,
                                        str(_row.get("marketplace") or ""), str(_row.get("change_type") or ""),
                                        str(_row.get("notes") or ""))
                                _old = (str(_o["log_date"] or ""), str(_o["asin"] or "").upper(),
                                        str(_o["marketplace"] or ""), str(_o["change_type"] or ""),
                                        str(_o["notes"] or ""))
                                if _new != _old:
                                    _cw.execute(
                                        "UPDATE change_log SET log_date=?, asin=?, marketplace=?, change_type=?, notes=? WHERE id=?",
                                        (*_new, _rid))
                                    _upd += 1
                            for _rid in _orig_by_id:            # rows removed in the editor
                                if _rid not in _seen:
                                    _cw.execute("DELETE FROM change_log WHERE id=?", (_rid,))
                                    _del += 1
                        _cw.close()
                        st.session_state["cl_editor_ver"] = _cl_ver + 1   # reset editor
                        st.success(f"✅ Saved — {_upd} updated, {_del} deleted, {_ins} added.")
                        st.rerun()


# ══════════════════════════════════════════════════════════════════════════════
# TAB — ADS
# ══════════════════════════════════════════════════════════════════════════════
if _page == "ads":
    _placement_tab, = st.tabs(["📍 Placement"])

    with _placement_tab:
        _recs_view, _scoreboard_view, _history_view, _alerts_view, _analysis_view, _campaigns_view = st.tabs(
            ["🔧 Workbench", "💵 Scoreboard", "📜 History", "🔔 Alerts", "📤 Upload Reports", "📋 Campaigns"]
        )

        with _scoreboard_view:
            # ── DECISION SCOREBOARD ───────────────────────────────────────────
            # Change Attribution ($) + settle-time verdicts. Scores every
            # documented bid change by the dollar-profit it caused.
            from db.attribution import (
                get_change_attribution, summarize_attribution, undo_hint,
            )

            st.markdown("# 💵 Decision Scoreboard")
            st.markdown(
                f"<p style='color:{T['text_secondary']};font-size:0.92rem;'>"
                "Every documented bid change, scored by the <b>dollar profit</b> it caused — "
                "not just a ROAS arrow. Profit is read from your 30-day placement reports.</p>",
                unsafe_allow_html=True,
            )

            _sb1, _sb2, _sb3 = st.columns([2, 1, 1])
            with _sb1:
                _sb_mkt = st.selectbox(
                    "Marketplace",
                    ["all", "amazon.com", "amazon.co.uk", "amazon.ca",
                     "amazon.com.au", "amazon.de"],
                    key="sb_market",
                )
                _sb_mkt = None if _sb_mkt == "all" else _sb_mkt
            with _sb2:
                _sb_settle = st.number_input(
                    "Settle window (days)", min_value=7, max_value=60, value=30, step=1,
                    key="sb_settle",
                    help="Reports are 30-day trailing, so a change only reads 'clean' "
                         "in a snapshot this many days after it. Verdicts stay locked "
                         "as ⏳ Settling until then.",
                )
            with _sb3:
                _sb_thresh = st.number_input(
                    "Win/Loss threshold ($/mo)", min_value=0, max_value=2000,
                    value=20, step=10, key="sb_thresh",
                    help="Monthly profit change smaller than this counts as Flat.",
                )

            _attr = get_change_attribution(_sb_mkt, int(_sb_settle), float(_sb_thresh))

            if not _attr:
                st.info("No documented bid changes yet. Log changes in the Workbench / "
                        "History tab, then upload follow-up reports to see their $ impact here.")
            else:
                _sum = summarize_attribution(_attr)

                # ── Headline ───────────────────────────────────────────────
                _realized = _sum["realized_usd"]
                _rcolor = "#1a7f37" if _realized >= 0 else "#cf222e"
                _rsign  = "+" if _realized >= 0 else "−"
                st.markdown(
                    f"<div style='background:#f6f8fa;border:1px solid #d0d7de;border-radius:10px;"
                    f"padding:14px 18px;margin-bottom:10px;'>"
                    f"<span style='font-size:0.85rem;color:#666;'>Realized impact of settled changes "
                    f"(accrued since each change)</span><br>"
                    f"<span style='font-size:2rem;font-weight:800;color:{_rcolor};'>"
                    f"{_rsign}${abs(_realized):,.0f}</span> "
                    f"<span style='font-size:0.9rem;color:#666;'>"
                    f"&nbsp;·&nbsp; run-rate {('+' if _sum['monthly_run_rate']>=0 else '−')}"
                    f"${abs(_sum['monthly_run_rate']):,.0f}/mo</span>"
                    f"</div>",
                    unsafe_allow_html=True,
                )

                _m1, _m2, _m3, _m4, _m5, _m6 = st.columns(6)
                _m1.metric("🏆 Wins",      _sum["wins"])
                _m2.metric("🔻 Losses",    _sum["losses"])
                _m3.metric("➖ Flat",       _sum["flat"])
                _m4.metric("⏳ Settling",   _sum["settling"])
                _m5.metric("🕓 Pending",    _sum["pending"])
                _m6.metric("📈 Win rate",
                           f"{_sum['win_rate']:.0f}%" if _sum["win_rate"] is not None else "—")
                if _sum["no_baseline"]:
                    st.caption(f"ℹ️ {_sum['no_baseline']} change(s) have no pre-change snapshot "
                               "to compare against (uploaded after the change). They'll score "
                               "once an earlier baseline exists.")

                _VERDICT = {
                    "win":         ("🏆 WIN",       "#1a7f37"),
                    "loss":        ("🔻 LOSS",      "#cf222e"),
                    "flat":        ("➖ FLAT",       "#57606a"),
                    "settling":    ("⏳ SETTLING",   "#9a6700"),
                    "pending":     ("🕓 PENDING",    "#57606a"),
                    "no_baseline": ("∅ NO BASELINE", "#8c959f"),
                }

                # ── Best & worst decisions ─────────────────────────────────
                _scored = [r for r in _attr if r["monthly_delta"] is not None]
                _best  = sorted([r for r in _scored if r["monthly_delta"] > 0],
                                key=lambda r: r["monthly_delta"], reverse=True)[:5]
                _worst = sorted([r for r in _scored if r["monthly_delta"] < 0],
                                key=lambda r: r["monthly_delta"])[:5]

                def _delta_str(r):
                    d = r["monthly_delta"]
                    s = "+" if d >= 0 else "−"
                    prelim = "" if r["settled"] else " <i>(prelim)</i>"
                    return f"{s}${abs(d):,.0f}/mo{prelim}"

                _bw1, _bw2 = st.columns(2)
                with _bw1:
                    st.markdown("##### 🏆 Best decisions")
                    if not _best:
                        st.caption("None yet.")
                    for r in _best:
                        st.markdown(
                            f"<div style='border-left:3px solid #1a7f37;padding:4px 10px;margin:4px 0;"
                            f"font-size:0.85rem;'>"
                            f"<b>{_delta_str(r)}</b> &nbsp;·&nbsp; {r['campaign']}<br>"
                            f"<span style='color:#666;'>{r['placement']} "
                            f"{r['bid_before']}%→{r['bid_after']}% · {r['change_date']}</span></div>",
                            unsafe_allow_html=True,
                        )
                with _bw2:
                    st.markdown("##### 🔻 Worst decisions")
                    if not _worst:
                        st.caption("None yet.")
                    for r in _worst:
                        st.markdown(
                            f"<div style='border-left:3px solid #cf222e;padding:4px 10px;margin:4px 0;"
                            f"font-size:0.85rem;'>"
                            f"<b>{_delta_str(r)}</b> &nbsp;·&nbsp; {r['campaign']}<br>"
                            f"<span style='color:#666;'>{r['placement']} "
                            f"{r['bid_before']}%→{r['bid_after']}% · {r['change_date']}</span><br>"
                            f"<span style='color:#cf222e;font-size:0.78rem;'>↩️ "
                            f"Undo: revert to {r['bid_before']}%</span></div>",
                            unsafe_allow_html=True,
                        )

                # ── Full ledger ────────────────────────────────────────────
                st.markdown("##### 📋 All changes")
                from datetime import date as _sb_date
                _today_sb = _sb_date.today()

                def _clean_countdown(r):
                    if r["settled"] or r["verdict"] == "no_baseline":
                        return ""
                    try:
                        rd = _sb_date.fromisoformat(r["clean_read_date"])
                        days = (rd - _today_sb).days
                        return f"clean read in {days}d ({r['clean_read_date']})" if days > 0 \
                            else f"clean read ready ({r['clean_read_date']})"
                    except Exception:
                        return ""

                _table = []
                for r in _attr:
                    _vlabel, _ = _VERDICT.get(r["verdict"], (r["verdict"], "#000"))
                    _table.append({
                        "Verdict":   _vlabel,
                        "Date":      r["change_date"],
                        "Campaign":  r["campaign"],
                        "Placement": r["placement"],
                        "Bid":       f"{r['bid_before']}%→{r['bid_after']}%",
                        "Profit before": r["profit_p1"],
                        "Profit after":  r["profit_p2"],
                        "Δ $/mo":    r["monthly_delta"],
                        "Cumulative $": r["cumulative_usd"],
                        "Status":    _clean_countdown(r),
                    })
                st.dataframe(
                    pd.DataFrame(_table),
                    use_container_width=True, hide_index=True,
                    column_config={
                        "Profit before": st.column_config.NumberColumn(format="$%.0f"),
                        "Profit after":  st.column_config.NumberColumn(format="$%.0f"),
                        "Δ $/mo":        st.column_config.NumberColumn(format="$%.0f"),
                        "Cumulative $":  st.column_config.NumberColumn(format="$%.0f"),
                    },
                )
                st.caption(
                    "Δ $/mo = post-change 30-day profit − pre-change 30-day profit for that "
                    "placement. Cumulative = Δ accrued since the change (settled only). "
                    "'Prelim' marks reads whose 30-day window still overlaps pre-change days."
                )

                # ── Keyword bid changes scoreboard ────────────────────────────
                st.divider()
                st.markdown("### 🔑 Keyword Bid Changes")
                st.markdown(
                    f"<p style='color:{T['text_secondary']};font-size:0.9rem;'>"
                    "Auto-detected from Campaign Manager CSV. "
                    "Scored by ROAS before vs after the bid change.</p>",
                    unsafe_allow_html=True,
                )
                _kw_attr = get_keyword_attribution(_sb_mkt)
                if not _kw_attr:
                    st.info("No keyword bid changes detected yet. Upload a CSV today as baseline, then upload again next week after Rotem adjusts bids.")
                else:
                    _kw_summary = summarize_keyword_attribution(_kw_attr)
                    _kws1, _kws2, _kws3, _kws4, _kws5 = st.columns(5)
                    _kws1.metric("Total changes", _kw_summary["total"])
                    _kws2.metric("Wins", _kw_summary["wins"])
                    _kws3.metric("Losses", _kw_summary["losses"])
                    _kws4.metric("Settling", _kw_summary["settling"] + _kw_summary["pending"])
                    _kws5.metric("Win rate", f"{int(_kw_summary['win_rate'])}%" if _kw_summary["win_rate"] else "—")

                    _VERDICT_ICON = {
                        "win": "✅ Win", "loss": "❌ Loss", "flat": "➡️ Flat",
                        "settling": "⏳ Settling", "pending": "⏳ Pending",
                        "no_baseline": "— No baseline",
                    }
                    _kw_rows = []
                    for r in _kw_attr:
                        _kw_rows.append({
                            "Date":         r["change_date"],
                            "Campaign":     r["campaign"],
                            "Marketplace":  r["marketplace"],
                            "Bid Before":   f"{r['currency']} {r['bid_before']:.2f}" if r["bid_before"] else "—",
                            "Bid After":    f"{r['currency']} {r['bid_after']:.2f}",
                            "ROAS P1":      r["roas_p1"],
                            "ROAS P2":      r["roas_p2"],
                            "ROAS Δ":       r["roas_delta"],
                            "P2 Days":      r["p2_days"],
                            "Verdict":      _VERDICT_ICON.get(r["verdict"], r["verdict"]),
                        })
                    st.dataframe(
                        _kw_rows,
                        column_config={
                            "ROAS P1":  st.column_config.NumberColumn(format="%.2fx"),
                            "ROAS P2":  st.column_config.NumberColumn(format="%.2fx"),
                            "ROAS Δ":   st.column_config.NumberColumn(format="%.2fx"),
                        },
                        use_container_width=True,
                        hide_index=True,
                    )

        with _recs_view:
            # ── WORKBENCH ─────────────────────────────────────────────────────
            st.markdown("# 🔧 Campaign Workbench")
            st.markdown(
                f"<p style='color:{T['text_secondary']};'>Auto-generated placement bid recommendations. "
                f"Select a row to see bid history, effectiveness, and add a note.</p>",
                unsafe_allow_html=True
            )

            # ── Filters ───────────────────────────────────────────────────────
            rhf1, rhf2, rhf3, rhf4, rhf5 = st.columns(5)
            with rhf1:
                rh_market = st.selectbox("Marketplace", ["all", "amazon.com", "amazon.co.uk", "amazon.ca", "amazon.com.au", "amazon.de"], key="rh_market")
                rh_market = None if rh_market == "all" else rh_market
            with rhf2:
                hide_paused = st.checkbox(
                    "⏸ Hide paused",
                    value=True,
                    key="rh_hide_paused",
                    help="Hide campaigns whose End Date is 21+ days old (likely paused)"
                )
            with rhf3:
                show_critical_recs = st.checkbox(
                    "🚨 Critical only",
                    value=False,
                    key="rh_critical",
                    help="🔴 Losing money (ROAS < breakeven)  ·  🟢 High-opportunity"
                )
            with rhf4:
                show_pending = st.checkbox("⏰ Pending review only", value=False)
            with rhf5:
                show_untreated = st.checkbox(
                    "🕰️ Untreated only",
                    value=False,
                    key="rh_untreated",
                    help="Losing campaigns with no bid action in the last 30 days"
                )

            recs_df = get_recommendations_history(marketplace=rh_market)
            # Auto-generated only
            if not recs_df.empty and "source" in recs_df.columns:
                recs_df = recs_df[recs_df["source"].fillna("auto") == "auto"]

            if not recs_df.empty:
                recs_df["score"] = pd.to_numeric(recs_df["score"], errors="coerce").fillna(0)

                # Hide paused
                if hide_paused and "end_date" in recs_df.columns:
                    _cutoff = str(date.today() - timedelta(days=21))
                    _has_end = recs_df["end_date"].notna() & (recs_df["end_date"] != "")
                    recs_df = recs_df[~(_has_end & (recs_df["end_date"] < _cutoff))]

                # Critical only
                if show_critical_recs:
                    _rsn_col   = recs_df["reasoning"].fillna("").str.upper()
                    _is_losing = _rsn_col.str.startswith("LOSING")
                    _is_oppty  = recs_df["score"] >= 70
                    recs_df = recs_df[_is_losing | _is_oppty]

                # Pending review only
                if show_pending:
                    _today_s = str(date.today())
                    recs_df = recs_df[recs_df["review_date"].fillna("") <= _today_s]

                # Untreated only — losing + no bid action in last 30 days
                if show_untreated:
                    _untreated_keys = get_untreated_losing(marketplace=rh_market)
                    recs_df = recs_df[
                        recs_df.apply(
                            lambda r: (r["campaign_name"], r["placement_type"], r["marketplace"])
                                      in _untreated_keys,
                            axis=1
                        )
                    ]

                # ── Sort: Isolation (losing) first by loss size, then Optimization by opportunity
                def _sort_key(row):
                    rsn = str(row.get("reasoning") or "").upper()
                    spend = float(row.get("spend") or 0)
                    if rsn.startswith("LOSING"):
                        # Extract ROAS gap from reasoning if possible — use score as proxy
                        return (0, -(row.get("score") or 0), -spend)
                    else:
                        return (1, -(row.get("score") or 0), -spend)

                recs_df = recs_df.iloc[
                    pd.DataFrame([_sort_key(r) for r in recs_df.to_dict("records")],
                                 columns=["_tier", "_score", "_spend"])
                    .sort_values(["_tier", "_score", "_spend"]).index
                ].reset_index(drop=True)

            def _fmt_change(row):
                action = str(row.get("recommended_action") or "").strip()
                mult   = row.get("recommended_multiplier")
                try:
                    pct = int(round(float(mult)))
                except (TypeError, ValueError):
                    pct = None
                if action.lower() == "increase" and pct is not None:
                    return f"+{pct}%"
                elif action.lower() in ("decrease", "reduce to 0%") and pct is not None:
                    return f"{pct}%"
                return action or "—"

            if recs_df.empty:
                st.info("No recommendations yet. Run an analysis to generate them.")
            else:
                recs_display = recs_df.copy()
                recs_display["change"] = recs_display.apply(_fmt_change, axis=1)
                # Notes column (may not exist in old rows)
                if "notes" not in recs_display.columns:
                    recs_display["notes"] = ""

                # ── Last Result column (effectiveness of most recent bid action) ──
                _eff_map = get_last_effectiveness_bulk(marketplace=rh_market)
                recs_display["last_result"] = recs_display.apply(
                    lambda r: _eff_map.get(
                        (r["campaign_name"], r["placement_type"], r["marketplace"]), "—"
                    ),
                    axis=1,
                )

                _ads_img_map = get_asin_image_map()
                recs_display.insert(0, "image",
                    recs_display["asin"].str.upper().map(_ads_img_map).fillna(""))

                display_cols = [
                    "image", "date_given", "end_date", "asin", "marketplace", "campaign_name",
                    "placement_type", "campaign_type", "change", "last_result", "reasoning", "notes"
                ]
                existing_cols = [c for c in display_cols if c in recs_display.columns]

                st.markdown(
                    f"<p style='font-size:0.8rem;color:{T['text_secondary']};margin-bottom:4px;'>"
                    "💡 Select a row to view bid history and add a note. "
                    "<b>Last Result</b> = ROAS change after the most recent bid action.</p>",
                    unsafe_allow_html=True,
                )
                _sel = st.dataframe(
                    recs_display[existing_cols],
                    use_container_width=True,
                    hide_index=True,
                    on_select="rerun",
                    selection_mode="single-row",
                    column_config={
                        "image":          st.column_config.ImageColumn("", width=55),
                        "date_given":     st.column_config.TextColumn("Date", width=95),
                        "end_date":       st.column_config.TextColumn("📅 End Date", width=95),
                        "asin":           st.column_config.TextColumn("ASIN", width=110),
                        "campaign_name":  st.column_config.TextColumn("Campaign", width=240),
                        "placement_type": st.column_config.TextColumn("Placement", width=120),
                        "campaign_type":  st.column_config.TextColumn("Type", width=55),
                        "change":         st.column_config.TextColumn("Rec. Change", width=100),
                        "last_result":    st.column_config.TextColumn("Last Result", width=105),
                        "reasoning":      st.column_config.TextColumn("Reasoning", width=340),
                        "notes":          st.column_config.TextColumn("📝 Notes", width=180),
                    },
                    key="recs_table_sel",
                )

                # ── Selection panel ────────────────────────────────────────────
                _sel_rows = _sel.selection.rows if _sel and hasattr(_sel, "selection") else []
                if _sel_rows and _sel_rows[0] < len(recs_df):
                    _sel_data  = recs_df.iloc[_sel_rows[0]].to_dict()
                    _sel_id    = int(_sel_data.get("id") or 0)
                    _sel_camp  = str(_sel_data.get("campaign_name") or "")
                    _sel_place = str(_sel_data.get("placement_type") or "")
                    _sel_mkt   = str(_sel_data.get("marketplace") or "")

                    # Card
                    st.markdown(
                        f"<div style='background:{T['card_bg']};border:1px solid {T['card_border']};"
                        f"border-radius:8px;padding:0.6rem 1rem;margin:8px 0;font-size:0.85rem;'>"
                        f"<strong>{_sel_camp[:70]}</strong> &nbsp;·&nbsp; {_sel_place} &nbsp;·&nbsp; {_sel_mkt}"
                        f"</div>",
                        unsafe_allow_html=True,
                    )

                    # ── Unified: Note + Applied in one action ──────────────────
                    _raw_note = _sel_data.get("notes")
                    _existing_note = "" if (_raw_note is None or (isinstance(_raw_note, float) and pd.isna(_raw_note))) else str(_raw_note)
                    _rec_after  = int(round(float(_sel_data.get("recommended_multiplier") or 0)))
                    _rec_before = int(round(float(_sel_data.get("current_multiplier")     or 0)))

                    # ── Narrow log panel (≈ 1/3 width) ───────────────────────
                    _log_col, _ = st.columns([1, 2])
                    with _log_col:
                        st.markdown("##### ✍️ Document This Change")

                        # — Note —
                        st.markdown("**📝 Note**")
                        _note_val = st.text_area(
                            "Note",
                            value=_existing_note,
                            placeholder="e.g. Seasonal campaign, competitor left…",
                            label_visibility="collapsed",
                            key=f"note_{_sel_id}",
                            height=80,
                        )
                        _apply_all = st.checkbox(
                            "Apply note to all placements of this campaign",
                            value=True,
                            key=f"note_all_{_sel_id}",
                        )

                        st.divider()

                        # — Applied in Amazon? —
                        st.markdown(
                            f"**☑️ Applied in Amazon?** &nbsp; "
                            f"<span style='color:#888;font-size:0.85em'>rec: {_fmt_change(_sel_data)}</span>",
                            unsafe_allow_html=True,
                        )
                        _did_apply = st.checkbox(
                            "Yes, I changed the bid",
                            value=False,
                            key=f"did_apply_{_sel_id}",
                        )
                        if _did_apply:
                            _ab1, _ab2 = st.columns(2)
                            with _ab1:
                                _applied_before = st.number_input(
                                    "Was %", min_value=0, max_value=900,
                                    value=_rec_before, step=10,
                                    key=f"applied_before_{_sel_id}",
                                )
                            with _ab2:
                                _applied_after = st.number_input(
                                    "Now %", min_value=0, max_value=900,
                                    value=_rec_after, step=10,
                                    key=f"applied_after_{_sel_id}",
                                )
                        else:
                            _applied_before = _rec_before
                            _applied_after  = _rec_after

                    # ── Single Save button (same 1/3 width) ────────────────────
                    with st.columns([1, 2])[0]:
                      if st.button("💾 Save", key=f"save_btn_{_sel_id}",
                                   type="primary", use_container_width=True):
                        _note_saved = False
                        _bid_saved  = False
                        _msg_parts  = []

                        # Save note if not empty
                        if _note_val.strip():
                            if _apply_all:
                                _n = save_campaign_note(_sel_camp, _sel_mkt, _note_val)
                                _msg_parts.append(f"note saved to {_n} placements")
                            else:
                                save_recommendation_note(_sel_id, _note_val)
                                _msg_parts.append("note saved")
                            _note_saved = True

                        # Log bid change only if checkbox ticked
                        if _did_apply:
                            _applied_status = log_manual_bid_change(
                                campaign_name=_sel_camp,
                                placement_type=_sel_place,
                                marketplace=_sel_mkt,
                                change_date=str(date.today()),
                                bid_before=int(_applied_before),
                                bid_after=int(_applied_after),
                                notes=_note_val.strip() or None,
                            )
                            if _applied_status == "saved":
                                _msg_parts.append(f"{_applied_before}% → {_applied_after}% logged")
                                _bid_saved = True
                            elif _applied_status == "duplicate":
                                _msg_parts.append("bid change already logged for today")
                            else:
                                st.error(_applied_status)

                        if _note_saved or _bid_saved:
                            st.success("✅ " + " · ".join(_msg_parts))
                            st.rerun()
                        elif not _note_val.strip() and not _did_apply:
                            st.warning("Nothing to save — add a note or tick 'Applied in Amazon?'")

                    # ── Bid history + effectiveness timeline ───────────────────
                    with st.container():
                        st.markdown("**📈 Bid History & Effectiveness**")
                        _bid_eff = get_bid_effectiveness(_sel_camp, _sel_place, _sel_mkt)
                        if not _bid_eff:
                            st.caption("No bid changes detected yet for this campaign/placement.")
                        else:
                            _cur_sym = "£" if "co.uk" in _sel_mkt else "$"
                            _bh_df = pd.DataFrame(_bid_eff)
                            # Format display columns
                            _bh_df["bid_before"]     = _bh_df["bid_before"].apply(lambda x: f"{int(x)}%")
                            _bh_df["bid_after"]      = _bh_df["bid_after"].apply(lambda x: f"{int(x)}%")
                            _bh_df["roas_at_change"] = _bh_df["roas_at_change"].apply(lambda x: f"{x:.2f}x")
                            _bh_df["roas_after"]     = _bh_df["roas_after"].apply(
                                lambda x: f"{x:.2f}x" if x is not None else "⏳"
                            )
                            _bh_df["delta"] = _bh_df["delta"].apply(
                                lambda x: (f"+{x:.2f}x" if x > 0 else f"{x:.2f}x") if x is not None else "—"
                            )
                            _bh_df["profit"] = _bh_df["profit"].apply(
                                lambda x: f"{_cur_sym}{x:.2f}" if x else "—"
                            )
                            st.dataframe(
                                _bh_df[[
                                    "report_date", "bid_before", "bid_after",
                                    "roas_at_change", "roas_after", "delta", "result",
                                    "spend", "purchases", "profit",
                                ]],
                                use_container_width=True,
                                hide_index=True,
                                column_config={
                                    "report_date":    st.column_config.TextColumn("Date",       width=95),
                                    "bid_before":     st.column_config.TextColumn("Before",     width=70),
                                    "bid_after":      st.column_config.TextColumn("After",      width=70),
                                    "roas_at_change": st.column_config.TextColumn("ROAS then",  width=85),
                                    "roas_after":     st.column_config.TextColumn("ROAS next",  width=85),
                                    "delta":          st.column_config.TextColumn("Δ ROAS",     width=80),
                                    "result":         st.column_config.TextColumn("Result",     width=65),
                                    "spend":          st.column_config.NumberColumn("Spend",    format=f"{_cur_sym}%.2f", width=80),
                                    "purchases":      st.column_config.NumberColumn("Purchases",width=85),
                                    "profit":         st.column_config.TextColumn("Profit",     width=80),
                                },
                            )
                            st.caption(
                                "**Result:** ✅ ROAS improved · ❌ worsened · "
                                "➡️ flat · ⏳ awaiting next upload"
                            )

                    # ── Debug cost breakdown panel ─────────────────────────────
                    _dbg_raw = _sel_data.get("debug_json") or ""
                    if _dbg_raw and _dbg_raw not in ("{}", "null", ""):
                        try:
                            _dbg = json.loads(_dbg_raw)
                        except Exception:
                            _dbg = {}
                        if _dbg:
                            with st.expander("🔍 Cost Breakdown (Debug)", expanded=False):
                                _mkt = _dbg.get("marketplace", "")
                                _cur = (
                                    "£" if "co.uk" in _mkt
                                    else "€" if any(x in _mkt for x in [".de", ".fr", ".es", ".it"])
                                    else "CA$" if ".ca" in _mkt
                                    else "$"
                                )

                                st.markdown("**How the breakeven ROAS was calculated:**")

                                _rows = []
                                avg_p = _dbg.get("avg_price", 0)
                                if avg_p:
                                    _rows.append({"Item": "Avg Sale Price", "Value": f"{_cur}{avg_p:.2f}", "Notes": "from placement report"})

                                lc_usd = _dbg.get("landed_cost_usd", 0)
                                fx     = _dbg.get("fx_rate", 1.0)
                                ll     = _dbg.get("landed_local", 0)
                                if lc_usd:
                                    pc = _dbg.get("product_cost_usd", 0)
                                    sc = _dbg.get("shipping_cost_usd", 0)
                                    cc = _dbg.get("customs_cost_usd", 0)
                                    _rows.append({"Item": "  Product Cost",  "Value": f"${pc:.2f} USD", "Notes": ""})
                                    _rows.append({"Item": "  Shipping Cost", "Value": f"${sc:.2f} USD", "Notes": ""})
                                    _rows.append({"Item": "  Customs Cost",  "Value": f"${cc:.2f} USD", "Notes": ""})
                                    _rows.append({"Item": "Landed Cost (converted)", "Value": f"{_cur}{ll:.2f}", "Notes": f"${lc_usd:.2f} x {fx:.4f} FX rate"})

                                pp     = _dbg.get("pick_pack_fee", 0)
                                pp_src = _dbg.get("pick_pack_source", "")
                                _rows.append({"Item": "Pick & Pack", "Value": f"{_cur}{pp:.2f}", "Notes": pp_src})

                                rf     = _dbg.get("referral_fee", 0)
                                rf_src = _dbg.get("referral_source", "")
                                _rows.append({"Item": "Referral Fee", "Value": f"{_cur}{rf:.2f}", "Notes": rf_src})

                                tc  = _dbg.get("total_costs_local", 0)
                                mg  = _dbg.get("margin_local", 0)
                                be  = _dbg.get("breakeven_roas", 0)
                                pr  = _dbg.get("placement_roas", 0)
                                sp  = _dbg.get("placement_spend", 0)
                                pur = _dbg.get("placement_purchases", 0)
                                cf  = _dbg.get("confidence", 0)

                                _rows.append({"Item": "----------------", "Value": "", "Notes": ""})
                                _rows.append({"Item": "Total Costs",    "Value": f"{_cur}{tc:.2f}", "Notes": ""})
                                _rows.append({"Item": "Margin",         "Value": f"{_cur}{mg:.2f}", "Notes": f"{(mg / avg_p * 100):.1f}% of price" if avg_p else ""})
                                _rows.append({"Item": "Breakeven ROAS", "Value": f"{be:.2f}x",      "Notes": "min ROAS to cover costs"})
                                _rows.append({"Item": "----------------", "Value": "", "Notes": ""})
                                _rows.append({"Item": "Placement ROAS", "Value": f"{pr:.2f}x",      "Notes": "Profitable" if pr >= be else "Losing"})
                                _rows.append({"Item": "Spend",          "Value": f"{_cur}{sp:.2f}", "Notes": ""})
                                _rows.append({"Item": "Purchases",      "Value": str(int(pur)),     "Notes": f"confidence: {int(cf * 100)}%"})

                                st.dataframe(
                                    pd.DataFrame(_rows),
                                    use_container_width=True,
                                    hide_index=True,
                                    height=480,
                                    column_config={
                                        "Item":  st.column_config.TextColumn(width=200),
                                        "Value": st.column_config.TextColumn(width=150),
                                        "Notes": st.column_config.TextColumn(width=300),
                                    },
                                )

        with _history_view:
            # ── HISTORY content ───────────────────────────────────────────────
            st.markdown("## 📊 Change Log & Impact")
            st.markdown(
                f"<p style='color:{T['text_secondary']};font-size:0.9rem;margin:0 0 12px;'>"
                "Every documented bid change and campaign note — with ROAS, spend, and orders "
                "<b>before</b> (Period 1) and <b>after</b> (Period 2) to measure real impact.</p>",
                unsafe_allow_html=True,
            )

            # ── Manual Bid Change Logger ───────────────────────────────────────
            with st.expander("➕ Log a Retroactive Bid Change", expanded=False):
                _log_camps = get_campaigns_with_snapshots()
                _log_markets_all = []
                try:
                    _lm_conn = __import__("db.database", fromlist=["get_conn"]).get_conn()
                    _log_markets_all = sorted(
                        r[0] for r in _lm_conn.execute(
                            "SELECT DISTINCT marketplace FROM placement_snapshots ORDER BY marketplace"
                        ).fetchall()
                    )
                    _lm_conn.close()
                except Exception:
                    pass

                _lc1, _lc2 = st.columns(2)
                with _lc1:
                    _log_mkt = st.selectbox(
                        "Marketplace",
                        _log_markets_all or ["amazon.com"],
                        key="log_bc_marketplace",
                    )
                    _log_date = st.date_input(
                        "Date of change",
                        value=None,
                        key="log_bc_date",
                        help="The date you applied the change in Amazon's Advertising Console.",
                    )
                    _log_pl = st.selectbox(
                        "Placement",
                        ["Top of Search", "Rest of Search", "Product Pages"],
                        key="log_bc_placement",
                    )

                with _lc2:
                    # If we have campaign names from snapshots, show a selectbox with free-text option
                    _log_camp_input = st.selectbox(
                        "Campaign",
                        [""] + get_campaigns_with_snapshots(_log_mkt),
                        key="log_bc_campaign",
                        help="Pick from campaigns that already have uploaded report data.",
                    )
                    _lb3, _lb4 = st.columns(2)
                    with _lb3:
                        _log_bid_before = st.number_input(
                            "Bid % Before",
                            min_value=0, max_value=900, value=0, step=10,
                            key="log_bc_before",
                            help="e.g. 0 = no adjustment, 100 = +100%",
                        )
                    with _lb4:
                        _log_bid_after = st.number_input(
                            "Bid % After",
                            min_value=0, max_value=900, value=0, step=10,
                            key="log_bc_after",
                            help="e.g. 50 = +50%, 0 = removed adjustment",
                        )

                _log_note = st.text_area(
                    "📝 Note (optional)",
                    placeholder="e.g. Reduced bid after ROAS dropped below breakeven…",
                    key="log_bc_note",
                    height=68,
                )

                st.caption(
                    "💡 ROAS and spend for Period 1 will be pulled automatically "
                    "from the most recent uploaded report on or before the change date."
                )

                if st.button("💾 Save Bid Change", key="log_bc_save", type="primary"):
                    if not _log_camp_input:
                        st.error("Please select a campaign.")
                    elif _log_date is None:
                        st.error("Please pick a date.")
                    elif _log_bid_before == _log_bid_after:
                        st.error("Before and After bid % are the same — nothing to record.")
                    else:
                        _log_status = log_manual_bid_change(
                            campaign_name=_log_camp_input,
                            placement_type=_log_pl,
                            marketplace=_log_mkt,
                            change_date=str(_log_date),
                            bid_before=int(_log_bid_before),
                            bid_after=int(_log_bid_after),
                            notes=_log_note.strip() or None,
                        )
                        if _log_status == "saved":
                            st.success(
                                f"✅ Logged: **{_log_camp_input}** / {_log_pl} — "
                                f"{_log_bid_before}% → {_log_bid_after}% on {_log_date}"
                            )
                            st.rerun()
                        elif _log_status == "duplicate":
                            st.warning("⚠️ This exact change was already recorded.")
                        else:
                            st.error(_log_status)

            st.divider()

            # ── Marketplace filter ─────────────────────────────────────────────
            _uc_all = get_unified_changes()
            _bc_mp  = "All"
            if not _uc_all.empty:
                _uc_markets = ["All"] + sorted(_uc_all["marketplace"].dropna().unique().tolist())
                _bc_mp = st.selectbox("Marketplace", _uc_markets, key="history_marketplace_filter")

            _imp_df = get_all_bid_effectiveness(None if _bc_mp == "All" else _bc_mp)
            if _imp_df.empty:
                st.info("No bid changes to show impact for yet.")
            else:
                # Summary KPIs
                _n_total    = len(_imp_df)
                _n_improved = (_imp_df["result"] == "✅").sum()
                _n_worsened = (_imp_df["result"] == "❌").sum()
                _n_flat     = (_imp_df["result"] == "➡️").sum()
                _n_pending  = (_imp_df["result"] == "⏳").sum()
                _n_noted    = (_imp_df["result"] == "📝").sum()

                _ik1, _ik2, _ik3, _ik4, _ik5, _ik6 = st.columns(6)
                _ik1.metric("Total",        _n_total)
                _ik2.metric("✅ Improved",  _n_improved)
                _ik3.metric("❌ Worsened",  _n_worsened)
                _ik4.metric("➡️ Flat",      _n_flat)
                _ik5.metric("⏳ Pending",   _n_pending)
                _ik6.metric("📝 Note only", _n_noted)

                st.markdown("<div style='margin:8px 0;'></div>", unsafe_allow_html=True)

                # Filters: result + source
                _f1, _f2 = st.columns([2, 1])
                with _f1:
                    _imp_filter = st.multiselect(
                        "Filter by result",
                        ["✅", "❌", "➡️", "⏳", "📝"],
                        default=[],
                        key="impact_filter",
                        placeholder="All results",
                    )
                with _f2:
                    _src_filter = st.radio(
                        "Source",
                        ["All", "✅ Manual", "🤖 Auto"],
                        horizontal=True,
                        key="impact_source_filter",
                        help="Manual = logged by the team · Auto = detected from a report (legacy)",
                    )
                _imp_show = _imp_df
                if _imp_filter:
                    _imp_show = _imp_show[_imp_show["result"].isin(_imp_filter)]
                if _src_filter != "All" and "source" in _imp_show.columns:
                    _want = "manual" if _src_filter.endswith("Manual") else "auto"
                    _imp_show = _imp_show[_imp_show["source"] == _want]

                _cur_sym = "£" if (_bc_mp not in ("All", "amazon.com", None)) else "$"

                st.dataframe(
                    _imp_show,
                    use_container_width=True,
                    hide_index=True,
                    column_config={
                        "change_date":   st.column_config.TextColumn("Date",         width=100),
                        "campaign":      st.column_config.TextColumn("Campaign",     width=230),
                        "placement":     st.column_config.TextColumn("Placement",    width=110),
                        "marketplace":   st.column_config.TextColumn("Marketplace",  width=100),
                        "source":        st.column_config.TextColumn("Source",       width=75,
                                            help="manual = logged by the team · auto = detected from a report (legacy)"),
                        "notes":         st.column_config.TextColumn("📝 Note",      width=180),
                        "bid_before":    st.column_config.NumberColumn("Was %",      format="%d%%", width=65),
                        "bid_after":     st.column_config.NumberColumn("Now %",      format="%d%%", width=65),
                        "roas_p1":       st.column_config.NumberColumn("ROAS P1",   format="%.2fx", width=82),
                        "spend_p1":      st.column_config.NumberColumn("Spend P1",  format=f"{_cur_sym}%.2f", width=85),
                        "purchases_p1":  st.column_config.NumberColumn("Orders P1", format="%d",   width=78),
                        "p2_date":       st.column_config.TextColumn("P2 Date",     width=95),
                        "roas_p2":       st.column_config.NumberColumn("ROAS P2",   format="%.2fx", width=82),
                        "spend_p2":      st.column_config.NumberColumn("Spend P2",  format=f"{_cur_sym}%.2f", width=85),
                        "purchases_p2":  st.column_config.NumberColumn("Orders P2", format="%d",   width=78),
                        "delta_roas":    st.column_config.NumberColumn("Δ ROAS",    format="%+.2fx", width=82),
                        "result":        st.column_config.TextColumn("Result",      width=60),
                    },
                )

                st.download_button(
                    "⬇️ Download Impact Report",
                    data=_imp_show.to_csv(index=False).encode(),
                    file_name="bid_impact_report.csv",
                    mime="text/csv",
                    key="impact_dl",
                )

                # ── Delete a logged bid-change entry ──────────────────────────
                _bc_only = _imp_df[_imp_df["bid_before"].notna()].copy()
                if not _bc_only.empty:
                    def _fmt_bid(v):
                        try:
                            return f"{int(round(float(v)))}%"
                        except (TypeError, ValueError):
                            return "N/A"
                    with st.expander("🗑️ Delete a logged bid change", expanded=False):
                        _bc_only["_label"] = (
                            _bc_only["change_date"].astype(str) + "  ·  " +
                            _bc_only["campaign"].str[:50] + "  ·  " +
                            _bc_only["placement"] + "  ·  " +
                            _bc_only["bid_before"].apply(_fmt_bid) + " → " +
                            _bc_only["bid_after"].apply(_fmt_bid)
                        )
                        _del_choice = st.selectbox(
                            "Select entry to delete",
                            options=_bc_only.index.tolist(),
                            format_func=lambda i: _bc_only.loc[i, "_label"],
                            key="del_bc_choice",
                        )
                        _del_row = _bc_only.loc[_del_choice]
                        if st.button("🗑️ Delete", key="del_bc_confirm", type="secondary"):
                            _n_del = delete_bid_change(
                                campaign_name=_del_row["campaign"],
                                placement_type=_del_row["placement"],
                                marketplace=_del_row["marketplace"],
                                report_date=_del_row["change_date"],
                            )
                            if _n_del:
                                st.success("✅ Deleted.")
                                st.rerun()
                            else:
                                st.error("Not found — may already be deleted.")

        with _alerts_view:
            # ── ALERTS content ────────────────────────────────────────────────
            st.markdown("# 🔔 Performance Alerts")
            st.markdown(
                f"<p style='color:{T['text_secondary']};font-size:0.95rem;'>"
                "Compares the two most recent snapshots for every campaign. "
                "Snapshots are saved automatically each time you run an analysis.</p>",
                unsafe_allow_html=True,
            )
            st.divider()

            # Pick marketplace from available snapshots
            from db.database import get_conn as _alerts_get_conn
            _snap_markets = [
                r[0] for r in _alerts_get_conn().execute(
                    "SELECT DISTINCT marketplace FROM campaign_performance ORDER BY marketplace"
                ).fetchall()
            ]

            if not _snap_markets:
                st.info("No snapshots yet. Run an analysis first to start tracking campaign performance over time.")
            else:
                _alerts_market = st.selectbox(
                    "Marketplace", _snap_markets, key="alerts_market_sel"
                )
                _thresh = get_alert_thresholds()
                _all_perf_alerts = get_performance_alerts(_alerts_market, _thresh)
                # Worst regression first (biggest ROAS drop, then biggest profit loss)
                _neg_alerts = sorted(
                    [a for a in _all_perf_alerts if a["type"] == "regression"],
                    key=lambda x: (x["roas_chg_pct"], x["before_profit"] - x["after_profit"]),
                    reverse=True,
                )
                # Best improvement first (biggest ROAS gain, then biggest profit gain)
                _pos_alerts = sorted(
                    [a for a in _all_perf_alerts if a["type"] == "improvement"],
                    key=lambda x: (x["roas_chg_pct"], x["after_profit"] - x["before_profit"]),
                    reverse=True,
                )

                _bad_roas_alerts = get_bad_roas_campaigns(_alerts_market)

                _ac1, _ac2, _ac3, _ac4 = st.columns(4)
                _ac1.metric("📸 Snapshots stored",
                    _alerts_get_conn().execute(
                        "SELECT COUNT(DISTINCT snapshot_date) FROM campaign_performance WHERE marketplace = ?",
                        (_alerts_market,)
                    ).fetchone()[0]
                )
                _ac2.metric("🔴 Regressions",    len(_neg_alerts))
                _ac3.metric("🟢 Improvements",   len(_pos_alerts))
                _ac4.metric("🟠 Chronic Bad ROAS", len(_bad_roas_alerts))

                st.divider()

                # ── Threshold editor — wrapped in st.form so +/- clicks don't rerun ──
                with st.expander("⚙️ Alert Thresholds", expanded=False):
                    st.caption(
                        "Saved to the database — changes apply immediately to the alerts above without re-uploading."
                    )
                    with st.form("alert_thresholds_form"):
                        _at1, _at2 = st.columns(2)
                        with _at1:
                            st.markdown("##### 🔴 Negative alert (regression)")
                            _rd = st.number_input(
                                "ROAS drop % to trigger alert",
                                min_value=5, max_value=90, step=5,
                                value=int(_thresh.get("alert_roas_drop_pct", 30)),
                                help="Alert fires when ROAS drops by this % or more vs the previous snapshot."
                            )
                            _pd = st.number_input(
                                "Profit drop % to trigger alert",
                                min_value=5, max_value=90, step=5,
                                value=int(_thresh.get("alert_profit_drop_pct", 20)),
                                help="Both ROAS AND profit must drop to fire a negative alert."
                            )
                        with _at2:
                            st.markdown("##### 🟢 Positive alert (improvement)")
                            _rg = st.number_input(
                                "ROAS gain % to trigger alert",
                                min_value=5, max_value=90, step=5,
                                value=int(_thresh.get("alert_roas_gain_pct", 30)),
                                help="Alert fires when ROAS rises by this % or more vs the previous snapshot."
                            )
                            _pg = st.number_input(
                                "Profit gain % to trigger alert",
                                min_value=5, max_value=90, step=5,
                                value=int(_thresh.get("alert_profit_gain_pct", 20)),
                                help="Both ROAS AND profit must rise to fire a positive alert."
                            )
                        if st.form_submit_button("💾 Save Thresholds"):
                            save_setting("alert_roas_drop_pct",   _rd)
                            save_setting("alert_profit_drop_pct", _pd)
                            save_setting("alert_roas_gain_pct",   _rg)
                            save_setting("alert_profit_gain_pct", _pg)
                            st.rerun()

                st.divider()

                if not _neg_alerts and not _pos_alerts:
                    st.success("✅ No significant changes detected between the last two snapshots.")

                # ── Debug: show raw snapshot comparison ───────────────────────
                with st.expander("🔍 Debug — raw snapshot comparison", expanded=False):
                    _dbg_conn = _alerts_get_conn()
                    _dbg_dates = [r[0] for r in _dbg_conn.execute(
                        "SELECT DISTINCT snapshot_date FROM campaign_performance WHERE marketplace = ? ORDER BY snapshot_date DESC LIMIT 2",
                        (_alerts_market,)
                    ).fetchall()]
                    st.caption(f"Two most recent snapshot dates: **{' → '.join(reversed(_dbg_dates))}**")
                    if len(_dbg_dates) >= 2:
                        _dbg_rows = _dbg_conn.execute("""
                            SELECT campaign_name, placement_type, snapshot_date,
                                   roas, spend, sales, purchases, total_profit, breakeven_roas
                            FROM campaign_performance
                            WHERE marketplace = ? AND snapshot_date IN (?, ?)
                            ORDER BY campaign_name, placement_type, snapshot_date
                        """, (_alerts_market, _dbg_dates[0], _dbg_dates[1])).fetchall()
                        import pandas as _dbg_pd
                        _dbg_df = _dbg_pd.DataFrame([dict(r) for r in _dbg_rows])
                        st.dataframe(_dbg_df, use_container_width=True, hide_index=True)
                    _dbg_conn.close()

                if _neg_alerts:
                    st.error(
                        f"⚠️ **{len(_neg_alerts)} placement(s) regressed** — "
                        f"ROAS dropped >{int(_thresh['alert_roas_drop_pct'])}% AND "
                        f"profit dropped >{int(_thresh['alert_profit_drop_pct'])}% vs previous snapshot."
                    )
                    for _bf in _neg_alerts:
                        with st.expander(
                            f"🔴 {_bf['campaign']} — {_bf['placement']} "
                            f"({_bf['before_date']} → {_bf['after_date']})", expanded=True
                        ):
                            st.code(_bf["campaign"], language=None)
                            _nc1, _nc2, _nc3, _nc4, _nc5 = st.columns(5)
                            _nc1.metric("ROAS Before", f"{_bf['before_roas']}x")
                            _nc2.metric("ROAS After",  f"{_bf['after_roas']}x",
                                        delta=f"-{_bf['roas_chg_pct']}%", delta_color="inverse")
                            if _bf.get("profit_data"):
                                _nc3.metric("Profit Before", f"${_bf['before_profit']:.0f}")
                                _nc4.metric("Profit After",  f"${_bf['after_profit']:.0f}",
                                            delta=f"{_bf['after_profit'] - _bf['before_profit']:.0f}",
                                            delta_color="inverse")
                            else:
                                _nc3.metric("Profit Before", "—")
                                _nc4.metric("Profit After",  "—", help="Re-run analysis to populate profit data")
                            _nc5.metric("Spend", f"${_bf['spend']:.2f}")
                            st.caption(
                                f"Purchases: {_bf['purchases']} · "
                                f"Snapshots: {_bf['before_date']} → {_bf['after_date']}"
                                + ("" if _bf.get("profit_data") else " · ⚠️ ROAS-only (no profit data — re-run analysis to fix)")
                            )
                            st.caption("💡 Consider reverting the bid multiplier for this placement.")

                if _pos_alerts:
                    st.success(
                        f"🚀 **{len(_pos_alerts)} placement(s) improved significantly** — "
                        f"ROAS rose >{int(_thresh['alert_roas_gain_pct'])}% AND "
                        f"profit rose >{int(_thresh['alert_profit_gain_pct'])}% vs previous snapshot."
                    )
                    for _imp in _pos_alerts:
                        with st.expander(
                            f"🟢 {_imp['campaign']} — {_imp['placement']} "
                            f"({_imp['before_date']} → {_imp['after_date']})", expanded=False
                        ):
                            st.code(_imp["campaign"], language=None)
                            _pc1, _pc2, _pc3, _pc4, _pc5 = st.columns(5)
                            _pc1.metric("ROAS Before", f"{_imp['before_roas']}x")
                            _pc2.metric("ROAS After",  f"{_imp['after_roas']}x",
                                        delta=f"+{_imp['roas_chg_pct']}%")
                            if _imp.get("profit_data"):
                                _pc3.metric("Profit Before", f"${_imp['before_profit']:.0f}")
                                _pc4.metric("Profit After",  f"${_imp['after_profit']:.0f}",
                                            delta=f"+{_imp['after_profit'] - _imp['before_profit']:.0f}")
                            else:
                                _pc3.metric("Profit Before", "—")
                                _pc4.metric("Profit After",  "—", help="Re-run analysis to populate profit data")
                            _pc5.metric("Spend", f"${_imp['spend']:.2f}")
                            st.caption(
                                f"Purchases: {_imp['purchases']} · "
                                f"Snapshots: {_imp['before_date']} → {_imp['after_date']}"
                            )
                            st.caption("✅ Consider locking in or scaling this placement.")

                # ── Chronic Bad ROAS block ─────────────────────────────────────
                if _bad_roas_alerts:
                    st.divider()
                    st.warning(
                        f"🟠 **{len(_bad_roas_alerts)} placement(s) with chronic bad ROAS** — "
                        f"below breakeven in both the current and previous snapshot (no dramatic change, just consistently losing)."
                    )
                    for _br in _bad_roas_alerts:
                        with st.expander(
                            f"🟠 {_br['campaign']} — {_br['placement']} "
                            f"(ROAS {_br['before_roas']}x → {_br['after_roas']}x, breakeven {_br['breakeven_roas']}x)",
                            expanded=False
                        ):
                            st.code(_br["campaign"], language=None)
                            _br1, _br2, _br3, _br4 = st.columns(4)
                            _br1.metric("ROAS (prev)",    f"{_br['before_roas']}x")
                            _br2.metric("ROAS (latest)",  f"{_br['after_roas']}x",
                                        delta=f"{_br['after_roas'] - _br['before_roas']:+.2f}x",
                                        delta_color="off")
                            _br3.metric("Breakeven ROAS", f"{_br['breakeven_roas']}x")
                            _br4.metric("Spend",          f"${_br['spend']:.2f}")
                            st.caption(
                                f"Purchases: {_br['purchases']} · "
                                f"Profit: ${_br['total_profit']:.0f} · "
                                f"Snapshots: {_br['before_date']} → {_br['after_date']}"
                            )
                            st.caption("💡 Review placement bid or consider pausing this placement.")

        # ── Wasted Spend alert (Campaign Manager data) ───────────────────────
        with _alerts_view:
            _ws_mp = _sb_mkt if "_sb_mkt" in dir() else None
            _ws_df = get_wasted_spend(
                marketplace=None if not _ws_mp or _ws_mp == "All" else _ws_mp,
                min_spend=3.0,
            )
            if not _ws_df.empty:
                st.divider()
                st.markdown("### 🔥 Wasted Spend — Zero-Purchase Keywords")
                st.markdown(
                    f"<p style='color:{T['text_secondary']};font-size:0.9rem;'>"
                    f"Keywords/targets with ≥$3 spend and 0 purchases in the latest Campaign Manager snapshot. "
                    f"Prime candidates for negative keywords or bid reduction.</p>",
                    unsafe_allow_html=True,
                )
                # spend is in each marketplace's currency — total in USD at the latest ECB month
                from db.fx import Rates as _WsR, MP_TO_CURRENCY as _WS_MP_CCY
                _wsc = get_conn(); _wsr = _WsR(_wsc); _wsc.close()
                _ws_total = sum(_wsr.to_usd(a, _WS_MP_CCY.get(m, "USD"))
                                for a, m in zip(_ws_df["spend"], _ws_df["marketplace"]))
                st.metric("Total wasted spend", f"${_ws_total:,.2f}",
                          help="Across all zero-purchase keywords in latest snapshot "
                               "(each marketplace's spend converted to USD)")
                _ws_display = _ws_df[[
                    "campaign_name", "keyword_text", "match_type",
                    "marketplace", "spend", "clicks", "impressions",
                ]].rename(columns={
                    "campaign_name": "Campaign",
                    "keyword_text":  "Keyword / Target",
                    "match_type":    "Match Type",
                    "marketplace":   "Marketplace",
                    "spend":         "Spend",
                    "clicks":        "Clicks",
                    "impressions":   "Impressions",
                })
                st.dataframe(_ws_display, use_container_width=True, hide_index=True)

        with _analysis_view:
            # ── ANALYSIS content ──────────────────────────────────────────────
            st.markdown("# 📊 Amazon Ads Placement Analyzer")
            st.markdown(
                f"<p style='color:{T['text_secondary']};font-size:0.95rem;'>"
                f"Upload your 30-day placement reports. Get scores, bid recommendations, alerts, and AI comments.</p>",
                unsafe_allow_html=True
            )

            if products_exist_db():
                # Unit cost = the one the stock value uses (BOM / Sellerboard);
                # FBA fee and "new product" from the catalog.
                cost_map = get_ads_cost_map()
                _n_costed = sum(1 for _e in cost_map.values() if _e["landed_cost"] > 0)
                _n_uncosted = len(cost_map) - _n_costed
                st.success(f"✅ Unit costs loaded for {_n_costed} products — "
                           f"break-even ROAS includes the product cost.")
                if _n_uncosted:
                    st.caption(f"{_n_uncosted} catalog product(s) have no unit cost "
                               f"(no BOM parts or Sellerboard COGS): their campaigns' "
                               f"break-even leaves product cost out.")
            else:
                st.warning("⚠️ No product cost data found. Using default ROAS target. Set it up in **Catalog › Products**.")
                cost_map = {}

            st.divider()

            # Sponsored Products: ONE combined report covering all marketplaces
            st.markdown("**📦 Sponsored Products** — one report for **all marketplaces**")
            sp_file = st.file_uploader(
                "Sponsored Products — Placement Report (all marketplaces in one .xlsx)",
                type=["xlsx"], key="sp", label_visibility="collapsed",
            )

            # Sponsored Brands: one Campaign Placement report per marketplace
            st.markdown("**🏷️ Sponsored Brands** — one Campaign Placement report "
                        "per marketplace (optional)")
            _SB_UPLOADERS = [
                ("🇺🇸 US", "amazon.com",   "sb_us"),
                ("🇨🇦 CA", "amazon.ca",    "sb_ca"),
                ("🇬🇧 UK", "amazon.co.uk", "sb_uk"),
            ]
            sb_files = {}   # marketplace -> UploadedFile
            _sb_cols = st.columns(len(_SB_UPLOADERS))
            for _sbcol, (_lbl, _mp, _key) in zip(_sb_cols, _SB_UPLOADERS):
                with _sbcol:
                    _sbf = st.file_uploader(_lbl, type=["xlsx"], key=_key)
                    if _sbf:
                        sb_files[_mp] = _sbf

            # Optional: let the user back-date the snapshot when uploading old reports
            with st.expander("📅 Snapshot date (optional — set only when uploading old reports)", expanded=False):
                st.caption(
                    "By default the snapshot is saved with **today's date**. "
                    "If you're uploading a report from an earlier date (e.g. May 13) set that date here "
                    "so the regression comparison timeline stays accurate."
                )
                _snap_date_override = st.date_input(
                    "Report date",
                    value=date.today(),
                    max_value=date.today(),
                    key="snap_date_override",
                    label_visibility="collapsed",
                )
                _use_date_override = st.checkbox("Use this date for the snapshot", value=False, key="use_snap_override")

            st.divider()

            # ── Analysis parameters ───────────────────────────────────────────────────
            pc1, pc2, pc3 = st.columns(3)
            with pc1:
                target_roas = st.number_input(
                    "Default Target ROAS",
                    min_value=1.0, max_value=20.0, value=float(TARGET_ROAS), step=0.5,
                    help="Used for campaigns without a matching ASIN in Catalog › Products."
                )
            with pc2:
                low_impr = st.number_input(
                    "Low Impressions Alert (Top)",
                    min_value=100, max_value=50000, value=LOW_IMPR_THRESHOLD, step=100,
                )
            with pc3:
                min_margin_pct = st.number_input(
                    "Minimum Profit Margin %",
                    min_value=5, max_value=80, value=25, step=5,
                    help="Bid recommendations will never exceed this margin floor."
                ) / 100

            if sp_file:
                if st.button("🚀 Run Analysis", type="primary", use_container_width=True):

                    with st.spinner("Loading and analyzing data..."):
                        sp_path = os.path.join(SESSION_DIR, "sp_report.xlsx")
                        with open(sp_path, "wb") as f: f.write(sp_file.read())

                        # One Sponsored Brands report per marketplace (optional)
                        sb_paths = {}   # marketplace -> path
                        for _mp, _sbf in sb_files.items():
                            _sbp = os.path.join(
                                SESSION_DIR, f"sb_{_mp.replace('.', '_')}.xlsx")
                            with open(_sbp, "wb") as f: f.write(_sbf.read())
                            sb_paths[_mp] = _sbp

                        _snap_date = (
                            str(_snap_date_override)
                            if _use_date_override and _snap_date_override
                            else str(date.today())
                        )

                        try:
                            _fx_rates = get_fx_rates()
                            from analyzer import get_countries_from_report, report_has_bid_adjustment
                            _countries = get_countries_from_report(sp_path)
                            # Amazon placement reports carry no bid-adjustment column,
                            # so auto bid-change detection is skipped (manual logging only).
                            _has_badj = report_has_bid_adjustment(sp_path)

                            if len(_countries) > 1:
                                # Multi-country SP report — analyse each country with
                                # its own marketplace's Sponsored Brands file (if any).
                                results = []
                                _mp_list = []
                                for _country, _mp in _countries.items():
                                    _fx_rate = _fx_rates.get(_mp, 1.0)
                                    _fba_map = get_fba_fees_map(_mp)
                                    _r = analyze_with_products(
                                        sp_path, sb_paths.get(_mp),
                                        target_roas, low_impr, cost_map,
                                        min_margin_pct, _mp,
                                        fba_fees_map=_fba_map,
                                        fx_rate=_fx_rate,
                                        country_filter=_country,
                                    )
                                    for _res in _r:
                                        _res.marketplace = _mp
                                    results.extend(_r)
                                    _mp_list.append(_mp)
                                    save_performance_snapshot(_r, _snap_date, _mp)
                                    record_placement_snapshots(_r, _snap_date, _mp)
                                    record_bid_changes(_r, _snap_date, _mp, has_bid_adj=_has_badj)
                                detected_marketplace = _mp_list[0] if _mp_list else "amazon.com"
                                _sb_note = (f" · SB for: {', '.join(sb_files.keys())}"
                                            if sb_files else " · no SB files")
                                st.info(f"Multi-country report detected: "
                                        f"{', '.join(_countries.keys())}{_sb_note}")
                            else:
                                # Single-country SP report — use the matching SB file,
                                # falling back to whichever single SB file was uploaded.
                                detected_marketplace = detect_marketplace_from_xlsx(sp_path)
                                _sb_single = sb_paths.get(detected_marketplace) or (
                                    next(iter(sb_paths.values())) if sb_paths else None)
                                _fx_rate  = _fx_rates.get(detected_marketplace, 1.0)
                                _fba_map  = get_fba_fees_map(detected_marketplace)
                                results = analyze_with_products(
                                    sp_path, _sb_single, target_roas, low_impr, cost_map,
                                    min_margin_pct, detected_marketplace,
                                    fba_fees_map=_fba_map,
                                    fx_rate=_fx_rate,
                                )
                        finally:
                            for p in [sp_path, *sb_paths.values()]:
                                if os.path.exists(p): os.unlink(p)

                    # ── Save performance snapshot for backfire detection ──────────────
                    if len(_countries) <= 1:
                        save_performance_snapshot(results, _snap_date, detected_marketplace)
                        record_placement_snapshots(results, _snap_date, detected_marketplace)
                        record_bid_changes(results, _snap_date, detected_marketplace, has_bid_adj=_has_badj)

                    # ── Auto-save recommendations to DB (batched) ────────────────────
                    today_str  = str(date.today())
                    review_str = str(date.today() + timedelta(days=14))
                    _rec_batch = []
                    for r in results:
                        if r.is_paused:
                            continue
                        asin = next(
                            (a for a in cost_map if a.upper() in r.campaign.upper()),
                            None
                        )
                        for pl_rec in r.bid_recs_data:
                            _rec_batch.append({
                                "date_given":             today_str,
                                "asin":                   asin,
                                "marketplace":            r.marketplace,
                                "campaign_name":          r.campaign,
                                "placement_type":         pl_rec["placement_type"],
                                "campaign_type":          r.ad_type,
                                "current_multiplier":     None,
                                "recommended_action":     pl_rec["recommended_action"],
                                "recommended_multiplier": pl_rec["recommended_multiplier"],
                                "reasoning":              pl_rec["reasoning"],
                                "window_days":            14,
                                "review_date":            review_str,
                                "score":                  r.score,
                                "end_date":               r.end_date or None,
                                "debug":                  pl_rec.get("debug", {}),
                            })
                    saved_count = save_recommendations_batch(_rec_batch)
                    if saved_count:
                        st.success(f"✅ {saved_count} placement recommendations auto-saved to history.")

                    if api_key:
                        st.markdown("### 🤖 Generating AI Comments...")
                        progress_bar = st.progress(0)
                        status_text  = st.empty()

                        def on_progress(i, total, camp):
                            progress_bar.progress(i / total if total > 0 else 0)
                            status_text.markdown(
                                f"<span style='color:{T['text_secondary']};font-size:0.8rem;'>({i}/{total}) {camp}</span>",
                                unsafe_allow_html=True
                            )

                        results = generate_comments(results, api_key, target_roas, progress_callback=on_progress)
                        progress_bar.progress(1.0)
                        status_text.markdown(f"<span style='color:{T['score_hi']};font-size:0.8rem;'>✓ Comments ready</span>", unsafe_allow_html=True)
                    else:
                        st.info("ℹ️ No API key — skipping AI comments.")

                    st.divider()
                    st.caption(f"🌍 Marketplace auto-detected: **{detected_marketplace}**")
                    st.markdown("### 📈 Summary")

                    sp_count  = sum(1 for r in results if r.ad_type == "SP")
                    sb_count  = sum(1 for r in results if r.ad_type == "SB")
                    hi_count  = sum(1 for r in results if r.score >= 80)
                    alert_cnt = sum(1 for r in results if r.alert)

                    mc1, mc2, mc3, mc4 = st.columns(4)
                    for col, val, label in [
                        (mc1, sp_count, "SP Campaigns"),
                        (mc2, sb_count, "SB Campaigns"),
                        (mc3, hi_count, "Score ≥ 80"),
                        (mc4, alert_cnt, "🚨 Alerts"),
                    ]:
                        col.markdown(
                            f'<div class="metric-card"><p class="metric-val">{val}</p>'
                            f'<p class="metric-label">{label}</p></div>',
                            unsafe_allow_html=True
                        )

                    alerts = [r for r in results if r.alert]
                    if alerts:
                        st.divider()
                        st.markdown("### 🚨 Campaigns Requiring Immediate Attention")
                        for r in alerts[:10]:
                            score_cls = "score-hi" if r.score >= 70 else "score-mid"
                            tag = '<span class="tag-sp">SP</span>' if r.ad_type == "SP" else '<span class="tag-sb">SB</span>'
                            auto_tag = '<span class="tag-auto">AUTO</span>' if r.targeting == "Auto" else ""
                            st.markdown(
                                f'<div class="alert-box">{tag} {auto_tag} '
                                f'<strong>{r.campaign}</strong> — '
                                f'Score: <span class="{score_cls}">{r.score}</span> — {r.alert}<br>'
                                f'<span style="color:{T["text_secondary"]};font-size:0.8rem;">Bid rec: {r.bid_rec}</span>'
                                f'</div>',
                                unsafe_allow_html=True
                            )

                    # ── Snapshot-based alerts live in the 🔔 Alerts tab ──────────────
                    _snap_alert_count = len(get_performance_alerts(detected_marketplace))
                    if _snap_alert_count:
                        st.info(
                            f"🔔 **{_snap_alert_count} performance alert(s)** detected vs the previous snapshot. "
                            f"See the **🔔 Alerts** tab for details."
                        )

                    st.divider()
                    st.markdown("### 🏆 All Campaigns — Ranked by Score")

                    table_data = []
                    for r in results:
                        table_data.append({
                            "Marketplace": r.marketplace,
                            "Campaign": r.campaign, "Type": r.ad_type, "Targeting": r.targeting,
                            "Score": r.score, "Label": r.score_label,
                            "Top ROAS": round(r.top.roas, 2) if r.top.roas else None,
                            "Rest ROAS": round(r.rest.roas, 2) if r.rest.roas else None,
                            "Top Impr.": r.top.impressions, "Bid Rec": r.bid_rec,
                            "Alert": "🚨" if r.alert else "",
                        })

                    st.dataframe(
                        pd.DataFrame(table_data),
                        use_container_width=True, hide_index=True,
                        column_config={
                            "Score": st.column_config.ProgressColumn("Score", min_value=0, max_value=100, format="%d"),
                            "Top Impr.": st.column_config.NumberColumn(format="%d"),
                        }
                    )

                    # ── Placement Algorithm Results ───────────────────────────────────
                    st.divider()
                    st.markdown("### 📍 Placement Algorithm")

                    _algo_counts = {"isolation": 0, "optimization": 0, "learning": 0, "no_data": 0}
                    for _r in results:
                        _m = _r.mode or "no_data"
                        _algo_counts[_m] = _algo_counts.get(_m, 0) + 1

                    _ac1, _ac2, _ac3, _ac4 = st.columns(4)
                    for _col, _mode, _label, _color in [
                        (_ac1, "isolation",    "🔴 Isolation",    "#FFC7CE"),
                        (_ac2, "optimization", "🟢 Optimization", "#C6EFCE"),
                        (_ac3, "learning",     "🚼 Learning",     "#FFEB9C"),
                        (_ac4, "no_data",      "⚫ No Data",      "#D9D9D9"),
                    ]:
                        _cnt = _algo_counts.get(_mode, 0)
                        _col.markdown(
                            f'<div style="background:{_color};border-radius:8px;padding:10px;text-align:center;">'
                            f'<p style="font-size:1.6rem;font-weight:700;margin:0;">{_cnt}</p>'
                            f'<p style="font-size:0.8rem;margin:0;">{_label}</p></div>',
                            unsafe_allow_html=True
                        )

                    st.markdown("")

                    # ── Critical filter ───────────────────────────────────
                    _n_risk  = sum(1 for _r in results if _r.mode == "isolation" and not _r.is_paused)
                    _n_opp   = sum(1 for _r in results if _r.is_critical and _r.mode == "optimization" and not _r.is_paused)
                    _n_paused = sum(1 for _r in results if _r.is_paused)
                    _n_crit  = _n_risk + _n_opp

                    _crit_col, _crit_info = st.columns([3, 7])
                    with _crit_col:
                        _show_critical = st.checkbox(
                            f"🚨 Critical only  ({_n_crit})",
                            value=False,
                            key="show_critical_only",
                            help="Show only campaigns losing money (🔴 Isolation) or high-confidence opportunities (🟢 score ≥ 70)"
                        )
                    with _crit_info:
                        parts = []
                        if _n_risk:  parts.append(f"🔴 **{_n_risk}** losing money")
                        if _n_opp:   parts.append(f"🟢 **{_n_opp}** high-opportunity")
                        if _n_paused: parts.append(f"⏸ **{_n_paused}** paused (excluded)")
                        if parts:
                            st.caption(" &nbsp;·&nbsp; ".join(parts))

                    _display_results = [_r for _r in results if _r.is_critical] if _show_critical else results

                    _MODE_COLORS = {
                        "isolation":    ("#FFC7CE", "🔴 ISOLATION"),
                        "optimization": ("#C6EFCE", "🟢 OPTIMIZATION"),
                        "learning":     ("#FFEB9C", "🚼 LEARNING"),
                        "no_data":      ("#D9D9D9", "⚫ NO DATA"),
                    }
                    _ACTION_COLORS = {
                        "increase":  "#C6EFCE",
                        "reduce":    "#FCE4D6",
                        "keep":      "#F2F2F2",
                    }

                    for _r in _display_results:
                        _algo   = _r.placement_algorithm or {}
                        _mode   = _r.mode or "no_data"
                        _mc, _ml = _MODE_COLORS.get(_mode, ("#D9D9D9", _mode.upper()))
                        _base   = _algo.get("base_bid_change_pct", 0)
                        _rsn    = _algo.get("reasoning", "")
                        _pls    = _algo.get("placements", [])
                        _sc     = _algo.get("score", 0)

                        _base_txt = (
                            f"⬇️ Reduce all keyword bids **{abs(_base)}%**" if _base < 0
                            else "No base bid change" if _base == 0
                            else f"⬆️ Increase base bids {_base}%"
                        )
                        _paused_badge = " &nbsp;⏸ PAUSED" if _r.is_paused else ""
                        _end_txt = f" &nbsp;|&nbsp; 📅 {_r.end_date}" if _r.end_date else ""
                        _exp_label = (
                            f"{_ml}{_paused_badge} &nbsp;|&nbsp; {_r.campaign} &nbsp;|&nbsp; {_base_txt} &nbsp;|&nbsp; Score: {_sc}/10{_end_txt}"
                        )
                        with st.expander(_exp_label, expanded=(_mode == "isolation")):
                            st.markdown(
                                f'<div style="background:{_mc};border-radius:6px;padding:8px 12px;'
                                f'font-size:0.85rem;">{_rsn}</div>',
                                unsafe_allow_html=True
                            )
                            if _pls:
                                st.markdown("")
                                _pl_cols = st.columns(len(_pls))
                                for _ci, _p in enumerate(_pls):
                                    with _pl_cols[_ci]:
                                        _act = (_p.get("recommended_action") or "").lower()
                                        _abg = (
                                            "#C6EFCE" if "increase" in _act
                                            else "#FCE4D6" if "reduce" in _act
                                            else "#F2F2F2"
                                        )
                                        _conf_pct = int(_p.get("confidence", 0) * 100)
                                        _conf_bar = "🟢" if _conf_pct >= 67 else "🟡" if _conf_pct >= 33 else "🔴"
                                        st.markdown(
                                            f'<div style="border:1px solid #ddd;border-radius:8px;padding:10px;">'
                                            f'<p style="font-weight:700;font-size:0.9rem;margin:0 0 6px;">{_p["label"]}</p>'
                                            f'<table style="width:100%;font-size:0.8rem;border-collapse:collapse;">'
                                            f'<tr><td style="color:#666;">ROAS</td><td style="text-align:right;font-weight:600;">{_p.get("roas", 0):.2f}</td></tr>'
                                            f'<tr><td style="color:#666;">Current %</td><td style="text-align:right;">{int(round(_p.get("current_adj",0)*100))}%</td></tr>'
                                            f'<tr><td style="color:#666;">Confidence</td><td style="text-align:right;">{_conf_bar} {_conf_pct}%</td></tr>'
                                            f'<tr><td style="color:#666;">Purchases</td><td style="text-align:right;">{_p.get("purchases", 0)}</td></tr>'
                                            f'</table>'
                                            f'<div style="margin-top:8px;background:{_abg};border-radius:5px;padding:6px 8px;'
                                            f'font-size:0.82rem;font-weight:700;text-align:center;">'
                                            f'{_p.get("recommended_action","—")} → {_p.get("recommended_multiplier","—")}%'
                                            f'</div>'
                                            f'<p style="font-size:0.72rem;color:#555;margin-top:6px;">{_p.get("reasoning","")}</p>'
                                            f'</div>',
                                            unsafe_allow_html=True
                                        )
                            elif _mode == "learning":
                                st.info("🚼 No placement recommendations during launch phase.")
                            else:
                                st.caption("No placement data available.")

                    st.divider()
                    st.markdown("### 📥 Download Excel Report")
                    with st.spinner("Building Excel..."):
                        excel_bytes = build_excel(results)

                    st.download_button(
                        label="⬇️ Download Amazon_Ads_Analysis.xlsx",
                        data=excel_bytes,
                        file_name="Amazon_Ads_Analysis.xlsx",
                        mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                        type="primary",
                        use_container_width=True,
                    )

        # ── Campaign Manager CSV upload ───────────────────────────────────────
        with _analysis_view:
            st.divider()
            st.markdown("### 📥 Campaign Manager CSV")
            st.markdown(
                f"<p style='color:{T['text_secondary']};font-size:0.9rem;'>"
                "Download from Amazon Ads → Campaign Manager → <b>Export all</b>. "
                "Set date range to <b>Last 90 days</b>. "
                "Upload once a week — Pounce compares consecutive uploads to detect keyword bid changes automatically. "
                "<b>The export date (= when you downloaded the file) is used as the bid snapshot date.</b></p>",
                unsafe_allow_html=True,
            )
            _last_cm = get_campaign_manager_last_import()
            if _last_cm:
                st.caption(f"Latest snapshot: {_last_cm}")

            _cm_file = st.file_uploader(
                "Campaign Manager CSV", type=["csv"],
                key=f"cm_csv_{st.session_state.get('cm_import_key', 0)}",
            )
            if _cm_file:
                import datetime as _dt
                _cm_export_date = st.date_input(
                    "Export date (when you downloaded this file)",
                    value=_dt.date.today(),
                    help="Amazon's bid column reflects the bid at the moment of export, not the report end date. "
                         "Change this only if you're uploading a file downloaded on a different day.",
                )
                if st.button("📥 Import Campaign Manager CSV", type="primary"):
                    with st.spinner("Importing…"):
                        _cm_rows, _cm_changes, _cm_warns = import_campaign_manager_csv(
                            _cm_file, export_date=str(_cm_export_date)
                        )
                    st.session_state["cm_import_key"] = st.session_state.get("cm_import_key", 0) + 1
                    if _cm_warns:
                        for w in _cm_warns[:3]:
                            st.warning(w)
                    st.success(
                        f"✅ {_cm_rows:,} rows imported · "
                        f"{_cm_changes} keyword bid change(s) detected"
                    )
                    st.rerun()

        # ── Campaigns overview tab ────────────────────────────────────────────
        with _campaigns_view:
            st.markdown("### 📋 Campaigns")
            _last_cm2 = get_campaign_manager_last_import()
            if not _last_cm2:
                st.info("No Campaign Manager CSV imported yet. Upload one in the **📤 Upload Reports** tab.")
            else:
                st.caption(f"Data from report period ending: {_last_cm2}")

                # marketplace filter
                _camp_mp_options = ["All"]
                try:
                    from db.database import get_conn as _gcm
                    _conn_cm = _gcm()
                    _camp_mp_options += [
                        r[0] for r in _conn_cm.execute(
                            "SELECT DISTINCT marketplace FROM campaign_targets ORDER BY marketplace"
                        ).fetchall()
                    ]
                    _conn_cm.close()
                except Exception:
                    pass

                _camp_mp_sel = st.selectbox("Marketplace", _camp_mp_options, key="camp_mp_filter")
                _camp_df = get_campaign_overview(
                    None if _camp_mp_sel == "All" else _camp_mp_sel
                )

                if _camp_df.empty:
                    st.info("No campaign data for this marketplace.")
                else:
                    # Status badge
                    _camp_df["campaign_status"] = _camp_df["campaign_status"].apply(
                        lambda s: "🟢 " + s if str(s).upper() == "ENABLED"
                        else ("⏸️ " + s if str(s).upper() == "PAUSED" else str(s))
                    )
                    st.dataframe(
                        _camp_df.rename(columns={
                            "campaign_name":    "Campaign",
                            "marketplace":      "Marketplace",
                            "ad_product":       "Type",
                            "campaign_status":  "Status",
                            "bid_strategy":     "Bid Strategy",
                            "campaign_budget":  "Daily Budget",
                            "currency":         "Currency",
                            "total_spend":      "Spend",
                            "total_sales":      "Sales",
                            "total_purchases":  "Orders",
                            "roas":             "ROAS",
                            "import_date":      "Imported",
                        }).drop(columns=["import_date"], errors="ignore"),
                        use_container_width=True,
                        hide_index=True,
                    )

                    # Keyword bid changes
                    st.divider()
                    st.markdown("#### 🔑 Auto-detected Keyword Bid Changes")
                    _kw_df = get_keyword_bid_changes(
                        None if _camp_mp_sel == "All" else _camp_mp_sel
                    )
                    if _kw_df.empty:
                        st.info(
                            "No keyword bid changes detected yet. "
                            "Upload a CSV today as baseline, then upload again next week after Rotem adjusts bids — "
                            "changes will appear automatically."
                        )
                    else:
                        _kw_df["direction"] = _kw_df.apply(
                            lambda r: "⬆️ raised" if r["bid_after"] > r["bid_before"]
                            else "⬇️ lowered", axis=1
                        )
                        for _col in ("notes", "currency", "keyword_text", "match_type"):
                            if _col in _kw_df.columns:
                                _kw_df[_col] = _kw_df[_col].replace({None: "", "None": "", "nan": ""})
                        # Show keyword text when available, fall back to target_id
                        _kw_df["keyword"] = _kw_df.apply(
                            lambda r: (
                                f"{r['keyword_text']} ({r['match_type']})"
                                if r.get("keyword_text") and r.get("match_type")
                                else r.get("keyword_text") or r.get("target_id", "")
                            ), axis=1
                        )
                        _kw_display_cols = [
                            "change_date", "campaign_name", "keyword", "marketplace",
                            "ad_product", "bid_before", "bid_after", "currency", "direction", "notes",
                        ]
                        _kw_display = _kw_df[_kw_display_cols].rename(columns={
                            "change_date":   "Date",
                            "campaign_name": "Campaign",
                            "keyword":       "Keyword / Target",
                            "marketplace":   "Marketplace",
                            "ad_product":    "Type",
                            "bid_before":    "Bid Before",
                            "bid_after":     "Bid After",
                            "currency":      "Currency",
                            "direction":     "Direction",
                            "notes":         "Notes",
                        })
                        st.dataframe(
                            _kw_display,
                            use_container_width=True,
                            hide_index=True,
                        )

# ══════════════════════════════════════════════════════════════════════════════
# TAB 5 — AMAZON TRANSACTIONS
# ══════════════════════════════════════════════════════════════════════════════
if _page == "amazon-pnl":
    from db.amazon_module import (render_amazon_upload_ui, init_amazon_tables, MONTHS,
                                  NET_EX_TAX_SQL, TAX_OWED_SQL, TAX_COLLECTED_SQL,
                                  TAX_AD_ITC_SQL)
    from db.database import get_conn as _amz_get_conn
    from db.fx import Rates as _FxRates

    _amz_conn = _amz_get_conn()
    init_amazon_tables(_amz_conn)   # no-op if tables exist

    # ── FX: the ECB monthly average of each amount's month (db/fx.py — one source
    #    for every screen); `when` = (year, month name) or 'YYYY-MM'.
    _amz_fx = _FxRates(_amz_conn)

    def _to_usd(amount, currency, when=None):
        return _amz_fx.to_usd(amount, currency or "USD", when)

    # ── Upload section ────────────────────────────────────────────────────────────
    with st.expander("📤 Upload Transaction View", expanded=False):
        render_amazon_upload_ui(_amz_conn)

    st.divider()

    # ── Check data ────────────────────────────────────────────────────────────────
    _tx_count = _amz_conn.execute("SELECT COUNT(*) FROM amazon_transactions").fetchone()[0]
    if _tx_count == 0:
        st.info("No transactions yet — upload Transaction View files above.")
    else:
        # ── Filters ───────────────────────────────────────────────────────────────
        _amz_years = [r[0] for r in _amz_conn.execute(
            "SELECT DISTINCT year FROM amazon_transactions ORDER BY year DESC"
        ).fetchall()]
        _amz_all_mps = [r[0] for r in _amz_conn.execute(
            "SELECT DISTINCT marketplace FROM amazon_transactions ORDER BY marketplace"
        ).fetchall()]
        # Drop stray EU-country marketplaces — we only operate US / CA / UK (+ NON-AMAZ)
        _amz_all_mps = [m for m in _amz_all_mps
                        if str(m).strip().upper() not in _EU_MP_CODES]

        _fa1, _fa2 = st.columns([1, 3])
        with _fa1:
            _sel_year = st.selectbox("Year", _amz_years, key="amz_year")
        with _fa2:
            st.markdown("Marketplaces")
            _sel_mps = mp_quick_selector(_amz_all_mps, key="amz_mps")

        _mp_ph = ",".join("?" * len(_sel_mps))
        _amz_params = [_sel_year] + _sel_mps

        # ── Aggregate by type/month/currency ──────────────────────────────────────
        # net = net_total minus Canada's GST/HST (owed to CRA, not income — see
        # amazon_module.TAX_OWED_SQL); tax_coll / tax_itc keep it visible.
        _rows = _amz_conn.execute(f"""
            SELECT tx_type, month, currency,
                   SUM(gross_sales)   AS gross,
                   SUM(promo_rebates) AS promos,
                   SUM(amazon_fees)   AS fees,
                   SUM(withheld_tax)  AS withheld,
                   SUM({NET_EX_TAX_SQL}) AS net,
                   SUM({TAX_COLLECTED_SQL}) AS tax_coll,
                   SUM({TAX_AD_ITC_SQL})    AS tax_itc,
                   COUNT(*)           AS cnt
            FROM amazon_transactions
            WHERE year=?
              AND tx_type NOT IN ('Transfer','Debt')
              AND marketplace IN ({_mp_ph})
            GROUP BY tx_type, month, currency
        """, _amz_params).fetchall()

        # Totals + monthly buckets
        _gross_tot = _promos_tot = _fees_tot = _net_tot = _ref_tot = 0.0
        _tax_coll_tot = _tax_itc_tot = 0.0
        _monthly = {m: {"gross": 0.0, "fees": 0.0, "refunds": 0.0, "net": 0.0}
                    for m in MONTHS}

        for r in _rows:
            m, cur = r["month"], r["currency"]
            if m not in MONTHS:
                continue
            _w  = (_sel_year, m)
            g   = _to_usd(r["gross"]   or 0, cur, _w)
            f   = _to_usd(r["fees"]    or 0, cur, _w)
            n   = _to_usd(r["net"]     or 0, cur, _w)
            pr  = _to_usd(r["promos"]  or 0, cur, _w)
            _tax_coll_tot += _to_usd(r["tax_coll"] or 0, cur, _w)
            _tax_itc_tot  += _to_usd(r["tax_itc"]  or 0, cur, _w)
            _net_tot   += n
            _fees_tot  += f
            _promos_tot += pr
            _monthly[m]["net"]  += n
            _monthly[m]["fees"] += f
            if r["tx_type"] == "Order":
                _gross_tot         += g
                _monthly[m]["gross"] += g
            if r["tx_type"] == "Refund":
                _ref_tot              += n
                _monthly[m]["refunds"] += abs(n)

        # ── KPI row ───────────────────────────────────────────────────────────────
        _k1, _k2, _k3, _k4, _k5 = st.columns(5)
        _k1.metric("💵 Gross Sales",  f"${_gross_tot:,.0f}")
        _k2.metric("🔁 Refunds",      f"${abs(_ref_tot):,.0f}")
        _k3.metric("💸 Amazon Fees",  f"${abs(_fees_tot):,.0f}")
        _k4.metric("🏷️ Promos",       f"${abs(_promos_tot):,.0f}")
        _k5.metric("✅ Net Received",  f"${_net_tot:,.0f}",
                   help="What Amazon paid for the period's activity, minus Canada's "
                        "GST/HST (owed to CRA, not income).")
        if abs(_tax_coll_tot) >= 0.5 or abs(_tax_itc_tot) >= 0.5:
            _amz_owed = _tax_coll_tot + _tax_itc_tot
            st.markdown(
                f"<div dir='rtl' style='font-size:0.85rem;color:{T['text_secondary']};margin:0.2rem 0'>"
                f"<b>מס לרשות המסים בקנדה (<bdi>CRA</bdi>): ${_amz_owed:,.0f}</b> — לא נספר כהכנסה. "
                f"<bdi>GST/HST</bdi> שאמזון גבתה מהלקוחות והעבירה אליך עם התשלום: ${_tax_coll_tot:,.0f}, "
                f"פחות <bdi>HST</bdi> ששולם על חשבוניות הפרסום בקנדה (מקוזז כ-<bdi>ITC</bdi>): "
                f"${-_tax_itc_tot + 0.0:,.0f}. הוא כן מגיע לבנק, ולכן נשאר בתחזית המזומנים."
                f"</div>", unsafe_allow_html=True)

        st.markdown("<div style='margin:4px 0'></div>", unsafe_allow_html=True)

        # ── MoM Alerts ───────────────────────────────────────────────────────────
        def _build_alerts(conn, threshold, all_mps, ya, ma, yb, mb):
            """Compare month (ya,ma) [newer] vs (yb,mb) [baseline]."""
            _ST = "','".join([
                "FBA Inventory Fee","Versand durch Amazon Lagergebühr",
                "Tarifas de inventario de Logística de Amazon",
                "Frais de stock Expédié par Amazon","Costo di stoccaggio Logistica di Amazon",
            ])
            # Match old (dedicated tx_type) AND new (2026+) format where storage
            # is tx_type "FBA Transaction Fees" with the name in the description.
            _STORAGE_PRED = (
                f"((tx_type IN ('{_ST}') AND LOWER(COALESCE(product_details,'')) NOT LIKE '%long%') "
                f"OR LOWER(COALESCE(product_details,'')) LIKE '%inventory storage fee%')"
            )
            _LT_STORAGE_PRED = (
                f"((tx_type IN ('{_ST}') AND LOWER(COALESCE(product_details,'')) LIKE '%long%') "
                f"OR LOWER(COALESCE(product_details,'')) LIKE '%long term storage%')"
            )
            _AV = ("LOWER(product_details) LIKE '%advertis%' OR product_details='Werbekosten' "
                   "OR product_details LIKE '%publicité%' OR product_details LIKE '%pubblicità%' "
                   "OR product_details='Koszt reklamy'")

            def _usd_sum(rows, when):
                return sum(_to_usd(float(r[1] or 0), r[0], when) for r in rows)

            def _q(sql, p):
                return conn.execute(sql, p).fetchall()

            def _vals(y, m_name, mp):
                p = [y, m_name, mp]
                _usd_sum_w = lambda rows: _usd_sum(rows, (y, m_name))
                sales = _usd_sum_w(_q(
                    "SELECT currency,SUM(gross_sales) FROM amazon_transactions "
                    "WHERE year=? AND month=? AND tx_type='Order' AND marketplace=? GROUP BY currency", p))
                fees = _usd_sum_w(_q(
                    "SELECT currency,SUM(ABS(amazon_fees)) FROM amazon_transactions "
                    "WHERE year=? AND month=? AND tx_type='Order' AND marketplace=? GROUP BY currency", p))
                refunds = _usd_sum_w(_q(
                    f"SELECT currency,ABS(SUM({NET_EX_TAX_SQL})) FROM amazon_transactions "
                    "WHERE year=? AND month=? AND tx_type='Refund' AND marketplace=? GROUP BY currency", p))
                adv = _usd_sum_w(_q(
                    f"SELECT currency,SUM(ABS({NET_EX_TAX_SQL})) FROM amazon_transactions "
                    f"WHERE year=? AND month=? AND tx_type='Service Fee' AND ({_AV}) "
                    f"AND marketplace=? GROUP BY currency", p))
                storage = _usd_sum_w(_q(
                    f"SELECT currency,SUM(ABS(net_total)) FROM amazon_transactions "
                    f"WHERE year=? AND month=? AND {_STORAGE_PRED} "
                    f"AND marketplace=? GROUP BY currency", p))
                lt_storage = _usd_sum_w(_q(
                    f"SELECT currency,SUM(ABS(net_total)) FROM amazon_transactions "
                    f"WHERE year=? AND month=? AND {_LT_STORAGE_PRED} "
                    f"AND marketplace=? GROUP BY currency", p))
                coupons = _usd_sum_w(_q(
                    "SELECT currency,SUM(ABS(net_total)) FROM amazon_transactions "
                    "WHERE year=? AND month=? AND tx_type='Service Fee' "
                    "AND LOWER(product_details) LIKE '%coupon%' "
                    "AND marketplace=? GROUP BY currency", p))
                return {
                    "sales": sales, "fees": fees, "refunds": refunds,
                    "adv": adv, "storage": storage, "lt_storage": lt_storage,
                    "coupons": coupons,
                }

            ma_name = MONTHS[ma - 1]
            mb_name = MONTHS[mb - 1]
            alerts = []
            for mp in all_mps:
                va = _vals(ya, ma_name, mp)
                vb = _vals(yb, mb_name, mp)

                rate_metrics = []
                if vb["sales"] > 10 and va["sales"] > 10:
                    rate_metrics += [
                        ("fee_rate",    "🏦 Fee Rate",    va["fees"]/va["sales"],    vb["fees"]/vb["sales"],    True),
                        ("refund_rate", "🔁 Refund Rate", va["refunds"]/va["sales"], vb["refunds"]/vb["sales"], True),
                    ]

                abs_metrics = [
                    ("sales",      "💵 Sales",       va["sales"],      vb["sales"],      False),
                    ("adv",        "📢 Advertising", va["adv"],        vb["adv"],        True),
                    ("storage",    "📦 Storage",     va["storage"],    vb["storage"],    True),
                    ("lt_storage", "📦 LT Storage",  va["lt_storage"], vb["lt_storage"], True),
                    ("coupons",    "🏷️ Coupons",     va["coupons"],    vb["coupons"],    True),
                ]

                for mkey, mlabel, v_new, v_old, is_cost in rate_metrics + abs_metrics:
                    if v_old < 5:
                        continue
                    pct = (v_new - v_old) / v_old
                    if abs(pct) < threshold:
                        continue
                    bad = (pct > 0) == is_cost
                    is_rate = mkey in ("fee_rate", "refund_rate")
                    alerts.append({
                        "mp": mp, "metric": mlabel, "is_rate": is_rate,
                        "val_a": v_new, "val_b": v_old, "pct": pct, "bad": bad,
                    })

            return sorted(alerts, key=lambda x: abs(x["pct"]), reverse=True)

        with st.expander("🔔 Month-over-Month Alerts", expanded=True):
            from datetime import date as _date
            _today = _date.today()
            _cy, _cm = _today.year, _today.month

            def _prev_ym(y, m):
                return (y-1, 12) if m == 1 else (y, m-1)

            _py, _pm   = _prev_ym(_cy, _cm)   # last full month
            _p2y, _p2m = _prev_ym(_py, _pm)   # month before that

            _cmp_options = [
                "Last month vs previous month",
                "Last month vs same month last year",
                "Current month vs last month",
            ]
            _ctrl_col, _thr_col = st.columns([4, 1])
            with _ctrl_col:
                _cmp_mode = st.radio(
                    "Compare", _cmp_options, index=0,
                    horizontal=True, key="alert_cmp_mode",
                    label_visibility="collapsed",
                )
            with _thr_col:
                _alert_thr = st.number_input(
                    "Threshold %", min_value=5, max_value=200, value=50,
                    step=5, key="alert_threshold",
                    help="Alert when change exceeds this %"
                ) / 100.0

            # Resolve (year_a, month_a) [newer] vs (year_b, month_b) [baseline]
            if _cmp_mode == _cmp_options[0]:   # last month vs previous month
                _ya, _ma = _py,  _pm
                _yb, _mb = _p2y, _p2m
            elif _cmp_mode == _cmp_options[1]: # last month vs same month last year
                _ya, _ma = _py,      _pm
                _yb, _mb = _py - 1,  _pm
            else:                              # current month vs last month
                _ya, _ma = _cy, _cm
                _yb, _mb = _py, _pm

            _period_label = (
                f"{MONTHS[_mb-1]} {_yb} → {MONTHS[_ma-1]} {_ya}"
            )
            st.caption(f"📅 Comparing **{_period_label}**")

            _alerts = _build_alerts(_amz_conn, _alert_thr, _sel_mps, _ya, _ma, _yb, _mb)
            if not _alerts:
                st.success(f"✅ No significant changes above {int(_alert_thr*100)}% threshold.")
            else:
                _alert_cols = st.columns(min(len(_alerts), 3))
                for i, al in enumerate(_alerts):
                    pct_str = f"+{al['pct']*100:.0f}%" if al['pct'] > 0 else f"{al['pct']*100:.0f}%"
                    arrow   = "↑" if al['pct'] > 0 else "↓"
                    is_adv  = al["metric"] == "📢 Advertising"
                    color   = "#fff3cd" if is_adv else ("#ffd7d7" if al['bad'] else "#d4edda")
                    icon    = "🟠" if is_adv else ("🔴" if al['bad'] else "🟢")
                    if al.get("is_rate"):
                        val_fmt = f"{al['val_b']*100:.1f}% → {al['val_a']*100:.1f}%"
                    else:
                        val_fmt = f"${al['val_b']:,.0f} → ${al['val_a']:,.0f}"
                    _alert_cols[i % 3].markdown(
                        f"<div style='background:{color};padding:8px 10px;border-radius:6px;"
                        f"margin-bottom:6px;font-size:0.82rem'>"
                        f"{icon} <b>{al['mp']} · {al['metric']}</b><br>"
                        f"{arrow} {pct_str}<br>"
                        f"<span style='color:#555'>{val_fmt}</span>"
                        f"</div>", unsafe_allow_html=True
                    )

        # ── Chart controls ────────────────────────────────────────────────────────
        _METRIC_LABELS = {
            "💵 Sales":             "sales",
            "🔁 Refunds":           "refunds",
            "🏭 COGS":              "cogs",
            "📢 Advertising":       "advertising",
            "🏦 Amazon Fees":       "amazon_fees",
            "📦 Storage":           "storage",
            "📦 Long-term Storage": "lt_storage",
            "🧾 VAT / Tax":         "vat",
            "🍁 GST/HST owed (CA)": "gst_owed",
            "✅ Net Revenue":       "net",
            "🏷️ Promos":            "promos",
        }

        _gc1, _gc2 = st.columns([3, 1])
        with _gc1:
            _metric_label = st.radio(
                "Show", list(_METRIC_LABELS.keys()),
                horizontal=True, key="amz_metric",
                index=0,
            )
        with _gc2:
            _yoy = st.checkbox("Compare to last year", value=False, key="amz_yoy")

        _sel_metric = _METRIC_LABELS[_metric_label]

        def _monthly_metric(conn, year, metric, mps):
            """Return {month: usd_value} for the given metric/year/marketplaces."""
            # COGS: same cost map as Inventory tab (part_id_1/part_id_2 via calc_product_cost)
            # amazon_transactions → orders (asin+qty) → get_asin_cost_map() for unit cost
            if metric == "cogs":
                from db.amazon_module import get_sellerboard_cost_map as _get_sb_costs
                # Only use SellerBoard costs (full landed COGS per unit).
                # ASINs not in sellerboard_cogs contribute 0 (old DB costs excluded).
                _sb_map = _get_sb_costs(conn)        # {ASIN_UPPER: cost_usd}
                ph = ",".join("?" * len(mps))
                # Each order once, in the month of its first Order row: joining
                # every Order row counted an order's units once per row (Amazon
                # prints a row per shipped item/unit) — units were ~5-15% high.
                _unit_rows = conn.execute(f"""
                    SELECT t.mm, o.asin, SUM(o.quantity) AS units
                    FROM (SELECT order_id, CAST(substr(MIN(tx_date), 6, 2) AS INTEGER) AS mm
                          FROM amazon_transactions
                          WHERE tx_type = 'Order' AND marketplace IN ({ph})
                            AND COALESCE(order_id, '') NOT IN ('', '---')
                          GROUP BY order_id
                          HAVING substr(MIN(tx_date), 1, 4) = ?) t
                    JOIN orders o ON o.order_id = t.order_id
                    WHERE o.order_status NOT IN ('Cancelled', 'Pending')
                    GROUP BY t.mm, o.asin
                """, mps + [str(year)]).fetchall()
                _monthly_cogs: dict = {}
                for _ur in _unit_rows:
                    _m = MONTHS[int(_ur[0]) - 1] if _ur[0] else None
                    if _m not in MONTHS:
                        continue
                    _asin = str(_ur[1] or "").upper()
                    _unit_cost = _sb_map.get(_asin, 0.0)
                    _monthly_cogs[_m] = _monthly_cogs.get(_m, 0.0) + float(_ur[2] or 0) * _unit_cost
                return _monthly_cogs

            ph = ",".join("?" * len(mps))
            p  = [year] + mps
            # Storage tx_type variants across all Amazon marketplaces
            _STORAGE_TYPES = "','".join([
                "FBA Inventory Fee",                               # EN
                "Versand durch Amazon Lagergebühr",                # DE
                "Tarifas de inventario de Logística de Amazon",    # ES
                "Frais de stock Expédié par Amazon",               # FR
                "Costo di stoccaggio Logistica di Amazon",         # IT
                "FBA Inventory Fee - Correction",
                "FBA Inventory Fee - Reversal",
            ])
            # Also match the new (2026+) format: storage billed under tx_type
            # "FBA Transaction Fees" with the name in the description.
            _STORAGE_PRED = (
                f"((tx_type IN ('{_STORAGE_TYPES}') AND LOWER(COALESCE(product_details,'')) NOT LIKE '%long%') "
                f"OR LOWER(COALESCE(product_details,'')) LIKE '%inventory storage fee%')"
            )
            _LT_STORAGE_PRED = (
                f"((tx_type IN ('{_STORAGE_TYPES}') AND LOWER(COALESCE(product_details,'')) LIKE '%long%') "
                f"OR LOWER(COALESCE(product_details,'')) LIKE '%long term storage%')"
            )
            # Transfer/Debt equivalents to exclude from net
            _TRANSFER_TYPES = "','".join([
                "Transfer","Debt",
                "Übertrag","Verbindlichkeit",    # DE
                "Transfert","Solde négatif",      # FR
                "Transferir","Saldo descubierto", # ES
                "Overboeking","Schuld",           # NL
                "Saldo negativo",                  # IT
            ])
            # Inbound logistics (AGL international freight) — one-time shipping cost,
            # not operational Amazon outcome. Excluded from operational "net" so
            # KPIs (Net Payout Margin, True Net Margin, Real Profit) reflect ops.
            # Same charges the Cash Forecast plans separately (_AGL_PRODUCT_DETAILS).
            _FREIGHT_EXCLUDE = "','".join([
                "FBA International Freight Shipping Charge",
                "FBA International Freight Duties and Taxes Charge",
            ])
            # All queries group by month + currency so we can apply FX → USD
            _Q = {
                "sales":        f"SELECT month, currency, SUM(gross_sales)    FROM amazon_transactions WHERE year=? AND tx_type='Order' AND marketplace IN ({ph}) GROUP BY month, currency",
                "refunds":      f"SELECT month, currency, ABS(SUM({NET_EX_TAX_SQL})) FROM amazon_transactions WHERE year=? AND tx_type='Refund' AND marketplace IN ({ph}) GROUP BY month, currency",
                "amazon_fees":  f"SELECT month, currency, SUM(ABS(amazon_fees)) FROM amazon_transactions WHERE year=? AND tx_type='Order' AND marketplace IN ({ph}) GROUP BY month, currency",
                "advertising": f"""SELECT month, currency, SUM(ABS({NET_EX_TAX_SQL}))
                    FROM amazon_transactions
                    WHERE year=? AND tx_type='Service Fee'
                      AND (
                        LOWER(product_details) LIKE '%advertis%'
                        OR product_details = 'Werbekosten'
                        OR product_details LIKE '%publicité%'
                        OR product_details LIKE '%pubblicità%'
                        OR product_details = 'Koszt reklamy'
                      )
                      AND marketplace IN ({ph})
                    GROUP BY month, currency""",
                "storage":    f"SELECT month, currency, SUM(ABS(net_total)) FROM amazon_transactions WHERE year=? AND {_STORAGE_PRED} AND marketplace IN ({ph}) GROUP BY month, currency",
                "lt_storage": f"SELECT month, currency, SUM(ABS(net_total)) FROM amazon_transactions WHERE year=? AND {_LT_STORAGE_PRED} AND marketplace IN ({ph}) GROUP BY month, currency",
                "vat":        f"SELECT month, currency, SUM(ABS(withheld_tax)) FROM amazon_transactions WHERE year=? AND marketplace IN ({ph}) GROUP BY month, currency",
                "net":        f"SELECT month, currency, SUM({NET_EX_TAX_SQL}) FROM amazon_transactions WHERE year=? AND tx_type NOT IN ('{_TRANSFER_TYPES}') AND COALESCE(product_details,'') NOT IN ('{_FREIGHT_EXCLUDE}') AND marketplace IN ({ph}) GROUP BY month, currency",
                "gst_owed":   f"SELECT month, currency, SUM({TAX_OWED_SQL}) FROM amazon_transactions WHERE year=? AND marketplace IN ({ph}) GROUP BY month, currency",
                "promos":     f"SELECT month, currency, SUM(ABS(promo_rebates)) FROM amazon_transactions WHERE year=? AND marketplace IN ({ph}) GROUP BY month, currency",
            }
            rows = conn.execute(_Q[metric], p).fetchall()
            _out: dict = {}
            for r in rows:
                _m, _cur, _val = r[0], r[1], float(r[2] or 0)
                if _m not in MONTHS:
                    continue
                _out[_m] = _out.get(_m, 0.0) + _to_usd(_val, _cur or "USD", (year, _m))
            return _out

        # Query data for chart
        _curr_vals = _monthly_metric(_amz_conn, _sel_year,     _sel_metric, _sel_mps)
        _prev_vals = _monthly_metric(_amz_conn, _sel_year - 1, _sel_metric, _sel_mps) if _yoy else {}

        _chart_months = [m for m in MONTHS if m in _curr_vals or m in _prev_vals]

        if _chart_months:
            import altair as alt
            _chart_rows = []
            for m in _chart_months:
                if m in _curr_vals:
                    _chart_rows.append({"Month": m, "Year": str(_sel_year),     "Value": _curr_vals[m]})
                if m in _prev_vals:
                    _chart_rows.append({"Month": m, "Year": str(_sel_year - 1), "Value": _prev_vals[m]})

            _chart_df = pd.DataFrame(_chart_rows)
            _year_domain = [str(_sel_year), str(_sel_year - 1)] if _yoy else [str(_sel_year)]
            _year_colors = ["#0969da", "#cf222e"] if _yoy else ["#0969da"]

            _chart = (
                alt.Chart(_chart_df)
                .mark_line(point=alt.OverlayMarkDef(size=60))
                .encode(
                    x=alt.X("Month:O", sort=MONTHS, title="",
                             axis=alt.Axis(labelAngle=0)),
                    y=alt.Y("Value:Q", title="USD",
                             axis=alt.Axis(format="$,.0f", labelFontSize=11)),
                    color=alt.Color("Year:N",
                        scale=alt.Scale(domain=_year_domain, range=_year_colors),
                        legend=alt.Legend(title="Year", orient="top-right")
                    ),
                    tooltip=[
                        alt.Tooltip("Month:O"),
                        alt.Tooltip("Year:N"),
                        alt.Tooltip("Value:Q", format="$,.0f", title=_metric_label),
                    ]
                )
                .properties(height=280)
            )
            st.altair_chart(_chart, use_container_width=True)

        # ── Business KPIs (ratios) ─────────────────────────────────────────────────
        st.divider()
        st.markdown("### 📊 Business KPIs")
        st.caption(
            "COGS = SellerBoard landed cost per unit × units ordered.  "
            "Net = operational Amazon payout after all fees, ads, refunds & taxes, "
            "**excluding** one-time inbound freight (FBA International Freight shipping + duties/taxes) "
            "and Canada's GST/HST (collected from buyers and owed to CRA; the HST on CA ad invoices "
            "is claimed back, so ads count without it).  "
            "Period = selected year + marketplaces above."
        )

        def _kpi_components(year):
            return {
                "sales":   _monthly_metric(_amz_conn, year, "sales",       _sel_mps),
                "cogs":    _monthly_metric(_amz_conn, year, "cogs",        _sel_mps),
                "net":     _monthly_metric(_amz_conn, year, "net",         _sel_mps),
                "fees":    _monthly_metric(_amz_conn, year, "amazon_fees", _sel_mps),
                "adv":     _monthly_metric(_amz_conn, year, "advertising", _sel_mps),
                "refunds": _monthly_metric(_amz_conn, year, "refunds",     _sel_mps),
            }

        _comp = _kpi_components(_sel_year)

        def _tot(d):  return sum(d.values())
        def _safe(n, d):  return (n / d) if d else 0.0

        _sales_t = _tot(_comp["sales"]);  _cogs_t = _tot(_comp["cogs"])
        _net_t   = _tot(_comp["net"]);    _fees_t = _tot(_comp["fees"])
        _adv_t   = _tot(_comp["adv"]);    _ref_t2 = _tot(_comp["refunds"])

        # KPI summary cards (period totals)
        _kp1, _kp2, _kp3, _kp4, _kp5, _kp6 = st.columns(6)
        _kp1.metric("📈 Markup",            f"{_safe(_sales_t, _cogs_t):.2f}×",
                    help="Sales ÷ COGS — how many times you sell over product cost (e.g. 3× = sell for triple cost)")
        _kp2.metric("💹 Gross ROI",         f"{_safe(_sales_t - _cogs_t, _cogs_t)*100:.0f}%",
                    help="(Sales − COGS) ÷ COGS — gross return per $ of product cost (before Amazon fees)")
        _kp3.metric("🟢 Gross Margin",      f"{_safe(_sales_t - _cogs_t, _sales_t)*100:.0f}%",
                    help="(Sales − COGS) ÷ Sales — product profit as % of sales")
        _kp4.metric("💰 Net Payout Margin", f"{_safe(_net_t, _sales_t)*100:.0f}%",
                    help="Net Amazon payout ÷ Sales — % of every sales $ you keep from Amazon "
                         "(Canada's GST/HST excluded: it reaches your account but is owed to CRA)")
        _kp5.metric("🎯 True Net Margin",   f"{_safe(_net_t - _cogs_t, _sales_t)*100:.0f}%",
                    help="(Net − COGS) ÷ Sales — real bottom-line % after BOTH Amazon fees and product cost")
        _kp6.metric("🪙 Real Profit",       f"${_net_t - _cogs_t:,.0f}",
                    help="Net payout − COGS — actual $ profit for the period (excludes off-Amazon costs like salary/logistics)")

        _kq1, _kq2, _kq3 = st.columns(3)
        _kq1.metric("🏦 Fee Rate",     f"{_safe(_fees_t, _sales_t)*100:.0f}%",
                    help="Amazon fees ÷ Sales")
        _kq2.metric("📢 Ad Rate / TACOS", f"{_safe(_adv_t, _sales_t)*100:.0f}%",
                    help="Advertising ÷ Sales — total ad cost of sales")
        _kq3.metric("🔁 Refund Rate",  f"{_safe(_ref_t2, _sales_t)*100:.0f}%",
                    help="Refunds ÷ Sales")

        # KPI trend chart
        _RATIO_DEFS = {
            "📈 Markup (Sales÷COGS)":              ("markup",       "×"),
            "💹 Gross ROI ((Sales−COGS)÷COGS)":    ("gross_roi",    "%"),
            "🟢 Gross Margin ((Sales−COGS)÷Sales)": ("gross_margin", "%"),
            "💰 Net Payout Margin (Net÷Sales)":    ("net_margin",   "%"),
            "🎯 True Net Margin ((Net−COGS)÷Sales)": ("contribution", "%"),
            "🏦 Fee Rate (Fees÷Sales)":            ("fee_rate",     "%"),
            "📢 Ad Rate / TACOS (Ads÷Sales)":      ("ad_rate",      "%"),
            "🔁 Refund Rate (Refunds÷Sales)":      ("refund_rate",  "%"),
        }
        _rc1, _rc2 = st.columns([3, 1])
        with _rc1:
            _ratio_label = st.radio("KPI trend", list(_RATIO_DEFS.keys()),
                                    horizontal=True, key="amz_ratio_metric")
        with _rc2:
            _ratio_yoy = st.checkbox("Compare to last year", value=False, key="amz_ratio_yoy")
        _ratio_key, _ratio_unit = _RATIO_DEFS[_ratio_label]

        def _ratio_series(comp, key, unit):
            out = {}
            for m in MONTHS:
                s = comp["sales"].get(m, 0.0);  c = comp["cogs"].get(m, 0.0)
                n = comp["net"].get(m, 0.0);    f = comp["fees"].get(m, 0.0)
                a = comp["adv"].get(m, 0.0);    r = comp["refunds"].get(m, 0.0)
                v = None
                if   key == "markup":       v = (s / c) if c else None
                elif key == "gross_roi":    v = ((s - c) / c) if c else None
                elif key == "gross_margin": v = ((s - c) / s) if s else None
                elif key == "net_margin":   v = (n / s) if s else None
                elif key == "contribution": v = ((n - c) / s) if s else None
                elif key == "fee_rate":     v = (f / s) if s else None
                elif key == "ad_rate":      v = (a / s) if s else None
                elif key == "refund_rate":  v = (r / s) if s else None
                if v is not None:
                    out[m] = v if unit == "×" else v * 100
            return out

        _ratio_curr = _ratio_series(_comp, _ratio_key, _ratio_unit)
        _ratio_prev = (_ratio_series(_kpi_components(_sel_year - 1), _ratio_key, _ratio_unit)
                       if _ratio_yoy else {})
        _ratio_months = [m for m in MONTHS if m in _ratio_curr or m in _ratio_prev]

        if _ratio_months:
            import altair as alt
            _rrows = []
            for m in _ratio_months:
                if m in _ratio_curr:
                    _rrows.append({"Month": m, "Year": str(_sel_year),     "Value": _ratio_curr[m]})
                if m in _ratio_prev:
                    _rrows.append({"Month": m, "Year": str(_sel_year - 1), "Value": _ratio_prev[m]})
            _rdf  = pd.DataFrame(_rrows)
            _ydom = [str(_sel_year), str(_sel_year - 1)] if _ratio_yoy else [str(_sel_year)]
            _ycol = ["#0969da", "#cf222e"] if _ratio_yoy else ["#0969da"]
            _yfmt = ".2f" if _ratio_unit == "×" else ".0f"
            _rchart = (
                alt.Chart(_rdf)
                .mark_line(point=alt.OverlayMarkDef(size=60))
                .encode(
                    x=alt.X("Month:O", sort=MONTHS, title="", axis=alt.Axis(labelAngle=0)),
                    y=alt.Y("Value:Q", title=_ratio_unit,
                            axis=alt.Axis(format=_yfmt, labelFontSize=11)),
                    color=alt.Color("Year:N",
                        scale=alt.Scale(domain=_ydom, range=_ycol),
                        legend=alt.Legend(title="Year", orient="top-right")),
                    tooltip=[alt.Tooltip("Month:O"), alt.Tooltip("Year:N"),
                             alt.Tooltip("Value:Q", format=_yfmt, title=_ratio_label)],
                )
                .properties(height=260)
            )
            st.altair_chart(_rchart, use_container_width=True)
        else:
            st.info("Not enough data for the KPI trend (need both Sales and COGS for the period).")

        # ── Monthly summary table ─────────────────────────────────────────────────
        _active = [m for m in MONTHS if _monthly[m]["net"] != 0]
        if _active:
            with st.expander("📋 Monthly P&L Table", expanded=False):
                _mdf = pd.DataFrame([{
                    "Month":         m,
                    "Gross $":       round(_monthly[m]["gross"]),
                    "Refunds $":     round(_monthly[m]["refunds"]),
                    "Amazon Fees $": round(abs(_monthly[m]["fees"])),
                    "Net $":         round(_monthly[m]["net"]),
                } for m in _active])
                st.dataframe(
                    _mdf, use_container_width=True, hide_index=True,
                    column_config={
                        "Month":         st.column_config.TextColumn(width=60),
                        "Gross $":       st.column_config.NumberColumn(format="$%d", width=100),
                        "Refunds $":     st.column_config.NumberColumn(format="$%d", width=90),
                        "Amazon Fees $": st.column_config.NumberColumn(format="$%d", width=110),
                        "Net $":         st.column_config.NumberColumn(format="$%d", width=90),
                    }
                )

        # ── By marketplace ────────────────────────────────────────────────────────
        # per month too, so each month converts at its own rate
        _mp_rows = _amz_conn.execute(f"""
            SELECT marketplace, currency, month,
                   SUM(CASE WHEN tx_type='Order' THEN gross_sales ELSE 0 END) AS gross,
                   SUM(CASE WHEN tx_type='Refund' THEN {NET_EX_TAX_SQL} ELSE 0 END) AS refunds,
                   SUM(amazon_fees)  AS fees,
                   SUM({NET_EX_TAX_SQL}) AS net,
                   SUM({TAX_OWED_SQL})   AS tax,
                   COUNT(*)          AS cnt
            FROM amazon_transactions
            WHERE year=?
              AND tx_type NOT IN ('Transfer','Debt')
              AND marketplace IN ({_mp_ph})
            GROUP BY marketplace, currency, month
        """, _amz_params).fetchall()

        if _mp_rows:
            st.markdown("**By Marketplace (USD)**")
            _mp_acc = {}
            for r in _mp_rows:
                cur, _w = r["currency"], (_sel_year, r["month"])
                if r["month"] not in MONTHS:
                    continue
                _a = _mp_acc.setdefault((r["marketplace"], cur), {
                    "Marketplace": r["marketplace"], "Cur": cur, "Gross $": 0.0,
                    "Refunds $": 0.0, "Fees $": 0.0, "Net $": 0.0, "GST/HST owed $": 0.0,
                    "Txns": 0})
                _a["Gross $"]        += _to_usd(r["gross"]   or 0, cur, _w)
                _a["Refunds $"]      += _to_usd(r["refunds"] or 0, cur, _w)
                _a["Fees $"]         += _to_usd(r["fees"]    or 0, cur, _w)
                _a["Net $"]          += _to_usd(r["net"]     or 0, cur, _w)
                _a["GST/HST owed $"] += _to_usd(r["tax"]     or 0, cur, _w)
                _a["Txns"]           += r["cnt"]
            _mp_data = sorted(_mp_acc.values(), key=lambda d: -abs(d["Net $"]))
            for _a in _mp_data:
                for _k in ("Gross $", "Net $", "GST/HST owed $"):
                    _a[_k] = round(_a[_k])
                for _k in ("Refunds $", "Fees $"):
                    _a[_k] = round(abs(_a[_k]))
            if not any(_a["GST/HST owed $"] for _a in _mp_data):
                for _a in _mp_data:
                    _a.pop("GST/HST owed $")
            st.dataframe(
                pd.DataFrame(_mp_data), use_container_width=True, hide_index=True,
                column_config={
                    "Marketplace": st.column_config.TextColumn(width=80),
                    "Cur":         st.column_config.TextColumn(width=50),
                    "Gross $":     st.column_config.NumberColumn(format="$%d", width=90),
                    "Refunds $":   st.column_config.NumberColumn(format="$%d", width=90),
                    "Fees $":      st.column_config.NumberColumn(format="$%d", width=90),
                    "Net $":       st.column_config.NumberColumn(format="$%d", width=90),
                    "GST/HST owed $": st.column_config.NumberColumn(
                        format="$%d", width=110,
                        help="Canada: GST/HST Amazon paid out with the sales, minus HST paid on "
                             "ad invoices — owed to CRA, not in Net."),
                    "Txns":        st.column_config.NumberColumn(format="%d",  width=70),
                }
            )

        # ── Transaction detail search ─────────────────────────────────────────────
        with st.expander("🔍 Transaction Search", expanded=False):
            _sq1, _sq2, _sq3 = st.columns(3)
            with _sq1:
                _s_type = st.selectbox("Type", ["All","Order","Refund","Amazon Fees",
                                                 "Service Fee","Adjustment","FBA Inventory Fee"],
                                       key="amz_s_type")
            with _sq2:
                _s_month = st.selectbox("Month", ["All"] + MONTHS, key="amz_s_month")
            with _sq3:
                _s_mp = st.selectbox("Marketplace", ["All"] + _sel_mps, key="amz_s_mp")

            _s_clauses = ["year=?"]
            _s_params  = [_sel_year]
            if _s_type  != "All": _s_clauses.append("tx_type=?");      _s_params.append(_s_type)
            if _s_month != "All": _s_clauses.append("month=?");        _s_params.append(_s_month)
            if _s_mp    != "All": _s_clauses.append("marketplace=?");  _s_params.append(_s_mp)

            _s_df = pd.read_sql_query(f"""
                SELECT tx_date AS Date, tx_type AS Type, marketplace AS Mkt,
                       currency AS Cur, product_details AS Description,
                       gross_sales AS Gross, promo_rebates AS Promos,
                       amazon_fees AS Fees, net_total AS Net
                FROM amazon_transactions
                WHERE {' AND '.join(_s_clauses)}
                ORDER BY tx_date DESC LIMIT 500
            """, _amz_conn, params=_s_params)

            st.caption(f"{len(_s_df):,} transactions (max 500)")
            st.dataframe(
                _s_df, use_container_width=True, hide_index=True,
                column_config={
                    "Date":        st.column_config.TextColumn(width=90),
                    "Type":        st.column_config.TextColumn(width=120),
                    "Mkt":         st.column_config.TextColumn(width=55),
                    "Cur":         st.column_config.TextColumn(width=45),
                    "Description": st.column_config.TextColumn(width=260),
                    "Gross":       st.column_config.NumberColumn(format="%.2f", width=80),
                    "Promos":      st.column_config.NumberColumn(format="%.2f", width=75),
                    "Fees":        st.column_config.NumberColumn(format="%.2f", width=75),
                    "Net":         st.column_config.NumberColumn(format="%.2f", width=75),
                }
            )

    _amz_conn.close()


# ══════════════════════════════════════════════════════════════════════════════
# TAB — MONTHLY SUMMARY (deterministic stats + cached AI narrative)
# ══════════════════════════════════════════════════════════════════════════════
if _page == "monthly-review":
    from db.database import get_conn as _sum_get_conn
    from db.summary_module import (
        build_summary_stats, available_months, all_marketplaces,
        get_cached_summary, save_summary, MONTHS as _SUM_MONTHS,
    )

    _sum_conn = _sum_get_conn()
    _sum_months = available_months(_sum_conn)

    if not _sum_months:
        st.info("No Amazon Order data yet — upload the Amazon transaction reports in "
                "Finance › Amazon P&L first.")
    else:
        _sc1, _sc3 = st.columns([2, 1])
        with _sc1:
            _sum_pick = st.selectbox(
                "Month", _sum_months,
                format_func=lambda p: f"{p[1]} {p[0]}",
                key="sum_month",
            )
        with _sc3:
            _sum_thr = st.number_input(
                "Flag %", min_value=10, max_value=200, value=40, step=5,
                key="sum_threshold",
                help="Flag a change as dramatic when it exceeds this %.",
            ) / 100.0
        _sum_all_mps = all_marketplaces(_sum_conn)
        # Drop stray EU-country marketplaces (same as the P&L selector)
        _sum_all_mps = [m for m in _sum_all_mps
                        if str(m).strip().upper() not in _EU_MP_CODES]
        st.markdown("Marketplaces &nbsp;<span style='color:#999;font-size:0.8rem'>"
                    "(combined, converted to USD)</span>", unsafe_allow_html=True)
        _sum_mps = mp_quick_selector(_sum_all_mps, key="sum_mps")

        _sum_y, _sum_mname = _sum_pick
        _sum_ym = f"{_sum_y:04d}-{_SUM_MONTHS.index(_sum_mname)+1:02d}"

        # Deterministic stats — always fresh, no LLM, cheap.
        _stats = build_summary_stats(_sum_conn, _sum_ym, _sum_mps, threshold_pct=_sum_thr)

        st.caption(
            f"📅 **{_stats['month_label']}** vs {_stats['prev_label']} (MoM) "
            f"vs {_stats['last_year_label']} (YoY) · "
            f"{len(_sum_mps)}/{len(_sum_all_mps)} marketplaces"
        )

        # ── Headline KPIs ───────────────────────────────────────────────────────
        def _mget(key):
            return next(m for m in _stats["metrics"] if m["key"] == key)

        def _pct_str(p):
            if p is None:
                return "—"
            return f"{'+' if p >= 0 else ''}{p*100:.0f}%"

        _kpi_keys = ["sales", "net_payout", "advertising", "orders"]
        _kcols = st.columns(len(_kpi_keys))
        for _kc, _kk in zip(_kcols, _kpi_keys):
            _m = _mget(_kk)
            _is_orders = _kk == "orders"
            _val = f"{_m['current']:,.0f}" if _is_orders else f"${_m['current']:,.0f}"
            _kc.metric(
                _m["label"], _val,
                _pct_str(_m["mom_pct"]) if _m["mom_pct"] is not None else None,
                delta_color="inverse" if _m["is_cost"] else "normal",
            )

        # ── Comparison table ────────────────────────────────────────────────────
        def _flag_cell(pct, flag):
            txt = _pct_str(pct)
            if flag == "bad":
                return f"<span style='color:#c0392b;font-weight:600'>🔴 {txt}</span>"
            if flag == "good":
                return f"<span style='color:#1e8449;font-weight:600'>🟢 {txt}</span>"
            return f"<span style='color:#666'>{txt}</span>"

        def _money(v, key):
            return f"{v:,.0f}" if key == "orders" else f"${v:,.0f}"

        _rows_html = ""
        for _m in _stats["metrics"]:
            _rows_html += (
                "<tr>"
                f"<td style='text-align:left;padding:5px 8px'>{_m['label']}</td>"
                f"<td style='text-align:right;padding:5px 8px;font-weight:600'>{_money(_m['current'],_m['key'])}</td>"
                f"<td style='text-align:right;padding:5px 8px;color:#666'>{_money(_m['previous'],_m['key'])}</td>"
                f"<td style='text-align:right;padding:5px 8px'>{_flag_cell(_m['mom_pct'],_m['flag_mom'])}</td>"
                f"<td style='text-align:right;padding:5px 8px;color:#666'>{_money(_m['last_year'],_m['key'])}</td>"
                f"<td style='text-align:right;padding:5px 8px'>{_flag_cell(_m['yoy_pct'],_m['flag_yoy'])}</td>"
                "</tr>"
            )
        st.markdown(
            "<table style='width:100%;border-collapse:collapse;font-size:0.86rem'>"
            "<thead><tr style='border-bottom:2px solid #ddd'>"
            "<th style='text-align:left;padding:5px 8px'>Metric</th>"
            f"<th style='text-align:right;padding:5px 8px'>{_stats['month_label']}</th>"
            f"<th style='text-align:right;padding:5px 8px'>{_stats['prev_label']}</th>"
            "<th style='text-align:right;padding:5px 8px'>MoM</th>"
            f"<th style='text-align:right;padding:5px 8px'>{_stats['last_year_label']}</th>"
            "<th style='text-align:right;padding:5px 8px'>YoY</th>"
            "</tr></thead><tbody>" + _rows_html + "</tbody></table>",
            unsafe_allow_html=True,
        )
        if not _stats["cogs_available"]:
            st.caption("ℹ️ COGS unavailable (no per-order units imported) — Profit shown "
                       "equals Net Payout, before product cost.")

        # ── Product movers ──────────────────────────────────────────────────────
        def _mover_list(items, positive):
            if not items:
                st.caption("— none —")
                return
            for it in items:
                _arrow = "▲" if positive else "▼"
                _col = "#1e8449" if positive else "#c0392b"
                _pctv = _pct_str(it["delta_pct"]) if it["delta_pct"] is not None else "new"
                _img = it.get("image") or ""
                _thumb = (f"<img src='{_img}' style='height:30px;width:30px;object-fit:cover;"
                          f"border-radius:4px;vertical-align:middle;margin-right:6px'>") if _img else \
                         ("<span style='display:inline-block;width:30px;height:30px;"
                          "background:#eee;border-radius:4px;vertical-align:middle;margin-right:6px'></span>")
                _asin = it.get("asin", "")
                _sku = it.get("sku", "")
                _idlabel = _asin + (f" · {_sku}" if _sku else "")
                # Where the change happened — per-marketplace breakdown.
                _mps = [b for b in (it.get("mp_breakdown") or [])
                        if b["now"] or b["prev"]]
                if len(_mps) == 1:
                    _mp_html = f"📍 {_mps[0]['mp']}"
                elif len(_mps) > 1:
                    _parts = [f"{b['mp']} {'+' if b['delta'] >= 0 else '−'}${abs(b['delta']):,.0f}"
                              for b in _mps[:4]]
                    _mp_html = "📍 " + " · ".join(_parts)
                else:
                    _mp_html = ""
                _mp_line = (f"<br><span style='color:#999;font-size:0.72rem'>{_mp_html}</span>"
                            if _mp_html else "")
                st.markdown(
                    f"<div style='font-size:0.82rem;margin-bottom:5px;display:flex;align-items:center'>"
                    f"{_thumb}"
                    f"<span>"
                    f"<span style='color:{_col};font-weight:600'>{_arrow} ${abs(it['delta_abs']):,.0f}</span> "
                    f"<span style='color:#888'>({_pctv})</span> "
                    f"<span style='font-family:monospace;font-size:0.72rem;color:#2563eb'>{_idlabel}</span> "
                    f"{it['product']} "
                    f"<span style='color:#aaa'>· ${it['sales_prev']:,.0f}→${it['sales_now']:,.0f}</span>"
                    f"{_mp_line}"
                    f"</span></div>", unsafe_allow_html=True,
                )

        def _render_improved_declined(pm):
            """Existing SKUs only — improvements vs declines."""
            _gcol, _lcol = st.columns(2)
            with _gcol:
                st.markdown("**📈 Improved — existing SKUs**")
                _mover_list(pm["gainers"], True)
            with _lcol:
                st.markdown("**📉 Declined — existing SKUs**")
                _mover_list(pm["losers"], False)

        def _render_new_dropped(pm, new_label, dropped_label):
            _ncol, _dcol = st.columns(2)
            with _ncol:
                st.markdown(f"**{new_label}**")
                _mover_list(pm["new_products"], True)
            with _dcol:
                st.markdown(f"**{dropped_label}**")
                _mover_list(pm["dropped_products"], False)

        # MoM
        st.markdown("#### 🚀 Product Movers (by sales, vs previous month)")
        st.caption("Existing SKUs shown as improved/declined; brand-new SKUs are "
                   "listed separately so they don't hide the real movers. "
                   "ASIN · SKU · all marketplaces.")
        _pm = _stats["product_movers"]
        _render_improved_declined(_pm)
        if _pm["new_products"] or _pm["dropped_products"]:
            with st.expander("🆕 New & 🛑 dropped SKUs (vs previous month)"):
                _render_new_dropped(_pm, "🆕 New this month",
                                    "🛑 Dropped (no sales this month)")

        # YoY — same month last year (seasonality-aware, key for gift/holiday sales)
        _pm_yoy = _stats.get("product_movers_yoy")
        if _pm_yoy:
            st.markdown(
                f"#### 🚀 Product Movers (by sales, vs {_stats['last_year_label']})")
            st.caption("Same month last year — the right lens for seasonal gifts "
                       "(holidays recur in the same month). Existing SKUs (improved/"
                       "declined) are separated from brand-new SKUs below. "
                       "ASIN · SKU · all marketplaces.")
            _render_improved_declined(_pm_yoy)
            # New SKUs shown INLINE — the whole point: don't let new products bury
            # the genuinely improved ones.
            st.markdown("<div style='margin-top:6px'></div>", unsafe_allow_html=True)
            _render_new_dropped(
                _pm_yoy,
                f"🆕 New SKUs (no sales in {_stats['last_year_label']})",
                f"🛑 Dropped since {_stats['last_year_label']}")

        # ── Theme movers ────────────────────────────────────────────────────────
        _tm = _stats.get("theme_movers") or {}

        def _theme_list(items, positive):
            if not items:
                st.caption("— none —")
                return
            for it in items:
                _arrow = "▲" if positive else "▼"
                _col = "#1e8449" if positive else "#c0392b"
                _pctv = _pct_str(it["delta_pct"]) if it["delta_pct"] is not None else "new"
                st.markdown(
                    f"<div style='font-size:0.82rem;margin-bottom:3px'>"
                    f"<span style='color:{_col};font-weight:600'>{_arrow} ${abs(it['delta_abs']):,.0f}</span> "
                    f"<span style='color:#888'>({_pctv})</span> "
                    f"{it['theme']} "
                    f"<span style='color:#aaa'>· ${it['revenue_prev']:,.0f}→${it['revenue_now']:,.0f}"
                    f" · ${it['rev_per_sku']:,.0f}/SKU</span>"
                    f"</div>", unsafe_allow_html=True,
                )

        def _render_theme_movers(block):
            _tgcol, _tlcol = st.columns(2)
            with _tgcol:
                st.markdown("**Top gainers**")
                _theme_list(block["gainers"], True)
            with _tlcol:
                st.markdown("**Top losers**")
                _theme_list(block["losers"], False)

        _tm_mom = _tm.get("mom") or {}
        _tm_yoy = _tm.get("yoy") or {}
        if _tm_mom.get("all") or _tm_yoy.get("all"):
            # MoM
            st.markdown("#### 🎯 Theme Movers (revenue vs previous month)")
            st.caption("Curated gift-niche themes, across **all marketplaces** "
                       "(from Sales › Themes) — regardless of the scope above.")
            _render_theme_movers(_tm_mom)

            # YoY — same month last year
            st.markdown(
                f"#### 🎯 Theme Movers (revenue vs {_stats['last_year_label']})")
            st.caption("Same month last year — the seasonality-aware view for "
                       "gift themes.")
            _render_theme_movers(_tm_yoy)

        # ── AI narrative (cached once per month/scope) ──────────────────────────
        st.divider()
        st.markdown("### 🤖 AI Executive Summary")

        _cached = get_cached_summary(_sum_conn, _sum_ym, _sum_mps)
        _hcol, _bcol = st.columns([4, 1])

        if _cached and _cached.get("summary_text"):
            with _hcol:
                st.caption(f"Generated {_cached['generated_at']} · {_cached.get('model','')}")
            with _bcol:
                _regen = st.button("🔄 Regenerate", key="sum_regen",
                                   use_container_width=True)
            st.markdown(_cached["summary_text"])
        else:
            _regen = False
            with _hcol:
                st.caption("Not generated yet for this month/scope.")
            with _bcol:
                _gen = st.button("✨ Generate", key="sum_gen",
                                 type="primary", use_container_width=True,
                                 disabled=not api_key)
            if not api_key:
                st.info("Enter your Anthropic API key in the sidebar to generate the summary.")
            if _gen and api_key:
                _regen = True

        if (_regen and api_key):
            from claude_client import generate_monthly_summary
            with st.spinner("Writing summary…"):
                try:
                    _text = generate_monthly_summary(_stats, api_key)
                    save_summary(_sum_conn, _sum_ym, _sum_mps, _stats, _text,
                                 "claude-opus-4-8")
                    st.rerun()
                except Exception as _e:
                    st.error(f"Summary generation failed: {_e}")

    _sum_conn.close()


# ══════════════════════════════════════════════════════════════════════════════
# TAB 6 — CASH FORECAST
# ══════════════════════════════════════════════════════════════════════════════
    # ── STOCK VALUE (products / freight / duty) ───────────────────────────────
if _page == "stock-value":
    from db import stock_value as _sv
    import datetime as _sv_dt

    _sv_today = _sv_dt.date.today()
    _sv_rates = _sv.get_rates()
    _svc1, _svc2, _svc3, _svc4 = st.columns(4)
    with _svc1:
        _sv_day = st.date_input(
            "Value on", value=_sv_today, min_value=_sv_today, key="sv_day",
            help="Today, or a later day to project to (for example the year end).")
    with _svc2:
        _sv_look = st.selectbox(
            "Sales pace", [7, 14, 30], index=2, key="sv_look",
            format_func=lambda d: f"Last {d} days",
            help="Days not imported yet, and the days of a projection, sell at the "
                 "average daily sales of these days.")
    # The saved rates are what the inputs show; an edit saves through its callback.
    def _sv_save_rates():
        _sv.set_rates(st.session_state["sv_fr"], st.session_state["sv_du"])
    st.session_state["sv_fr"] = float(_sv_rates["freight_per_unit"])
    st.session_state["sv_du"] = min(500.0, float(_sv_rates["duty_pct"]))
    with _svc3:
        st.number_input(
            "Freight per unit ($)", min_value=0.0, step=0.05, format="%.2f", key="sv_fr",
            on_change=_sv_save_rates,
            help="Counted on units whose shipment's freight is paid and has no actual "
                 "freight entered below.")
    with _svc4:
        st.number_input(
            "Duty (% of product value)", min_value=0.0, max_value=500.0, step=1.0,
            format="%.1f", key="sv_du", on_change=_sv_save_rates,
            help="Counted on the product value of units whose shipment's duty is paid and "
                 "has no actual duty entered below. Not on Canada: its duty is in the "
                 "freight.")

    _svr = _sv.stock_value(as_of=_sv_day, lookback_days=int(_sv_look))
    _sv_total = _svr["products"] + _svr["freight"] + _svr["duty"]
    _svm1, _svm2, _svm3, _svm4 = st.columns(4)
    _svm1.metric("Products (supplier cost)", f"${_svr['products']:,.0f}",
                 help=f"{_svr['units']:,} units × unit cost")
    _svm2.metric("Freight", f"${_svr['freight']:,.0f}")
    _svm3.metric("Duty", f"${_svr['duty']:,.0f}")
    _svm4.metric("Total", f"${_sv_total:,.0f}")

    _sv_now = _svr["now"]
    _sv_imp = ", ".join(f"{m} {d}" for m, d in sorted(_sv_now.get("imported_to", {}).items())
                        if m in _sv_now.get("starts", {}))
    st.caption(
        f"**{_svr['units']:,} units held on {_svr['as_of']}**: the latest stock reports "
        f"(FBA, AWD, 3PL; reserved units left out — they are mostly orders not shipped "
        f"yet) plus shipments not in the reports yet, less what sold since each report's "
        f"day" + (f" (orders imported to {_sv_imp})" if _sv_imp else "")
        + f"; days not imported yet at the pace of the last {_sv_look} days. "
        f"Unit cost as in the Cash forecast.")
    _sv_proj = _svr.get("projection")
    if _sv_proj:
        st.info(
            f"📈 Projection to {_sv_proj['to']}: {_sv_proj['sold']:,} units sell in the "
            f"{_sv_proj['days']} days after today, at the pace of the last {_sv_look} days, "
            f"each marketplace from its own FBA stock (AWD and 3PL stock reach FBA later; "
            f"shipments not received yet don't sell; Walmart sales aren't imported, so WFS "
            f"stock stays as its report shows it)."
            + (f" {_sv_proj['short']:,} more would sell at that pace but FBA runs out."
               if _sv_proj["short"] else "")
            + " A pace measured before a holiday peak overstates the days after it.")
    if not (_svr["rates"]["freight_per_unit"] or _svr["rates"]["duty_pct"]):
        st.warning("Set the freight per unit and the duty % above to see freight and duty.")
    for _sv_st in _svr["basis"].get("stale", []):
        st.caption(f"⚠️ {_sv_st['location']} (report of {_sv_st['date']}) is too old to "
                   f"count: {_sv_st['units']:,} units left out. Upload a fresh report in "
                   f"{_nav_where('stock-upload')}.")

    # ── Paid or not ──
    st.subheader("Paid or not")
    _sv_mark = lambda b: "✅ Paid" if b else "❌ Not paid"
    _sv_all_paid = all(g["freight_paid"] and g["duty_paid"] for g in _svr["by_status"])
    _sv_bs = pd.DataFrame([{
        "Freight": _sv_mark(g["freight_paid"]),
        "Duty": _sv_mark(g["duty_paid"]),
        "Units": int(g["units"]),
        "Products ($)": round(g["products"], 2),
        "Freight ($)": round(g["freight"], 2),
        "Duty ($)": round(g["duty"], 2),
        "Total ($)": round(g["products"] + g["freight"] + g["duty"], 2),
        "Stock": (("All the stock" if _sv_all_paid else "The rest of the stock")
                  if g["freight_paid"] and g["duty_paid"]
                  else " · ".join(f"{x['name']} ({x['units']:,})" for x in g["shipments"])),
    } for g in _svr["by_status"]])
    if _sv_bs.empty:
        st.caption("No stock held.")
    else:
        st.dataframe(_sv_bs, hide_index=True, use_container_width=True, column_config={
            "Units": st.column_config.NumberColumn(format="%d"),
            "Products ($)": st.column_config.NumberColumn(format="$%.2f"),
            "Freight ($)": st.column_config.NumberColumn(format="$%.2f"),
            "Duty ($)": st.column_config.NumberColumn(format="$%.2f"),
            "Total ($)": st.column_config.NumberColumn(format="$%.2f"),
        })
    st.caption(
        "The stock reports count units per product, not per shipment. So per product: a "
        "shipment not paid is counted in full while it is on the way (its units can't sell "
        "before they land); stock never shipped (China / factory) has no freight or duty; "
        "a received shipment's units are the last of that product to sell. All other stock "
        "of the product is from shipments that are paid, or older.")

    # ── Shipments: tick what is paid, enter the actual bills ──
    st.subheader("Shipments — what is paid, and the actual bills")
    st.caption(
        "**Freight bill / Duty bill** = what the shipment really cost (the whole shipment, "
        "$): type it in from the forwarder's bill or Amazon's AGL charge. **An empty box "
        "means no bill entered yet** — the value then uses an estimate from the rates above, "
        "shown in grey (“est.”). A bill is shared over the units the shipment brought (duty "
        "by product value), so only the units still held carry their share. Entering an "
        "amount ticks it paid; empty the box to go back to the estimate. 🇨🇦 Canada has no "
        "duty of its own — it is in the freight.")
    _sv_kind = {"received": "🟢 Received", "on_the_way": "🚢 On the way", "draft": "📝 Draft"}
    _sv_ships = _svr["shipments"]
    if not _sv_ships:
        st.caption("No shipments yet.")
    else:
        # One checkbox per shipment and flag: an edit saves that flag only
        # (callback); each run shows what is saved.
        def _sv_tick(_sid, _which, _key):
            _sv.set_paid(_sid, **{_which: bool(st.session_state[_key])})

        def _sv_actual(_sid, _which, _key):
            _v = st.session_state[_key]
            _sv.set_actual(_sid, _which, None if _v is None else float(_v))
        _sv_md = lambda t: str(t or "").replace("\\", "\\\\").replace("*", "\\*") \
            .replace("_", "\\_").replace("`", "\\`")
        _sv_w = [3.2, 1.6, 1.3, 1.1, 0.9, 1.6, 0.9, 1.6, 1.5]
        for _c, _h in zip(st.columns(_sv_w), (
                "Shipment", "Status", "Shipped", "Units shipped", "Freight paid",
                "Freight bill ($)", "Duty paid", "Duty bill ($)", "In the value now")):
            _c.markdown(f"**{_h}**")
        for _s in _sv_ships:
            _c = st.columns(_sv_w)
            _c[0].markdown(("🇨🇦 " if _s["canada"] else "") + _sv_md(_s["name"]))
            _c[1].markdown(_sv_kind.get(_s["kind"], _s["kind"]))
            _c[2].markdown(_s["date"] if _s["kind"] != "draft" else "")
            _c[3].markdown(f"{int(_s['units_shipped']):,}")
            _sv_cells = [(_c[4], _c[5], "freight", "Freight")]
            if not _s["canada"]:
                _sv_cells.append((_c[6], _c[7], "duty", "Duty"))
            else:
                _c[6].markdown("—")
                _c[7].caption("In the freight")
            for _tcol, _acol, _which, _lbl in _sv_cells:
                _k = f"sv_{_which}_paid_{_s['id']}"
                st.session_state[_k] = bool(_s[f"{_which}_paid"])
                _tcol.checkbox(f"{_lbl} paid — {_s['name']}", key=_k,
                               label_visibility="collapsed", on_change=_sv_tick,
                               args=(_s["id"], f"{_which}_paid", _k))
                _ak = f"sv_{_which}_actual_{_s['id']}"
                _av = _s[f"{_which}_actual"]
                # No bill yet: the box shows the estimate the value uses instead.
                _est = (_s["units_shipped"] * _svr["rates"]["freight_per_unit"]
                        if _which == "freight"
                        else _s["value_shipped"] * _svr["rates"]["duty_pct"] / 100)
                st.session_state[_ak] = None if _av is None else float(_av)
                # value=None: the box can be emptied (None = back to the rate); without
                # it an emptied box comes back as 0.0 and would save a $0 bill.
                _acol.number_input(
                    f"{_lbl} bill ($) — {_s['name']}", value=None, min_value=0.0, step=100.0,
                    format="%.2f", key=_ak, label_visibility="collapsed",
                    placeholder=f"est. {_est:,.0f}", on_change=_sv_actual,
                    args=(_s["id"], _which, _ak))
            _sv_src = lambda b: "the bill" if b == "actual" else (
                "in the freight" if b == "in freight" else "the estimate")
            _c[8].markdown(f"${_s['freight'] + _s['duty']:,.2f}" if _s["units"] else "—",
                           help=(f"Freight ${_s['freight']:,.2f} ({_sv_src(_s['freight_basis'])})"
                                 f" + duty ${_s['duty']:,.2f} ({_sv_src(_s['duty_basis'])}) on "
                                 f"the {_s['units']:,} units of this shipment still held. Only "
                                 f"paid (ticked) amounts count."
                                 if _s["units"] else "None of this shipment's units are held."))
    _sv_f = _svr["factory"]
    if _sv_f["units"]:
        st.caption(
            f"🏭 **Not counted above — at the factory** (productions not in any shipment, "
            f"{_nav_where('ready-to-ship')}): {_sv_f['units']:,} units, "
            f"${_sv_f['products']:,.2f} at supplier cost. Not shipped: no freight or duty yet.")

    # ── By product ──
    st.subheader("By product")
    _sv_conn = get_conn()
    _sv_names = {r[0]: (r[1] or "", r[2] or "") for r in _sv_conn.execute(
        "SELECT UPPER(asin), MAX(sku), MAX(name) FROM products_catalog "
        "WHERE COALESCE(asin, '') <> '' GROUP BY UPPER(asin)").fetchall()}
    _sv_conn.close()
    _sv_rate_f = _svr["rates"]["freight_per_unit"]
    _sv_rate_d = _svr["rates"]["duty_pct"]
    _sv_pdf = pd.DataFrame([{
        "ASIN": a,
        "SKU": _sv_names.get(a, ("", ""))[0],
        "Product": _sv_names.get(a, ("", ""))[1],
        "Units": int(r["units"]),
        "Unit cost ($)": round(r["unit_cost"], 4),
        "Products ($)": round(r["products"], 2),
        "Freight paid (units)": int(r["freight_paid_units"]),
        "Freight not paid (units)": int(r["freight_unpaid_units"]),
        "Freight ($)": round(r["freight"], 2),
        "Duty paid (units)": int(r["duty_paid_units"]),
        "Duty not paid (units)": int(r["duty_unpaid_units"]),
        "Duty ($)": round(r["duty"], 2),
        "Total ($)": round(r["products"] + r["freight"] + r["duty"], 2),
    } for a, r in _svr["by_asin"].items() if r["units"] > 0])
    if _sv_pdf.empty:
        st.caption("No stock held.")
    else:
        _sv_pdf = _sv_pdf.sort_values("Total ($)", ascending=False)
        _sv_units_cfg = {c: st.column_config.NumberColumn(format="%d") for c in (
            "Units", "Freight paid (units)", "Freight not paid (units)",
            "Duty paid (units)", "Duty not paid (units)")}
        _sv_money_cfg = {c: st.column_config.NumberColumn(format="$%.2f") for c in (
            "Products ($)", "Freight ($)", "Duty ($)", "Total ($)")}
        st.dataframe(_sv_pdf, hide_index=True, use_container_width=True, column_config={
            **_sv_units_cfg, **_sv_money_cfg,
            "Unit cost ($)": st.column_config.NumberColumn(format="$%.4f"),
        })
        _sv_ba = [r for r in _svr["by_asin"].values() if r["units"] > 0]
        _sv_fru = int(sum(r["freight_rate_units"] for r in _sv_ba))
        _sv_fa = sum(r["freight_actual"] for r in _sv_ba)
        _sv_drp = sum(r["duty_rate_products"] for r in _sv_ba)
        _sv_da = sum(r["duty_actual"] for r in _sv_ba)
        # the rate as stored (0.375 stays 0.375), at least 2 decimals
        _sv_rf = f"{_sv_rate_f:,.6f}".rstrip("0")
        _sv_rf = _sv_rf if len(_sv_rf.split(".")[1]) >= 2 else f"{_sv_rate_f:,.2f}"
        st.caption(
            f"Check: Freight = units at the rate × ${_sv_rf} "
            f"({_sv_fru:,} × ${_sv_rf} = ${_sv_fru * _sv_rate_f:,.2f})"
            + (f" + the held units' share of actual freight bills (${_sv_fa:,.2f})"
               if _sv_fa else "")
            + f". Duty = {_sv_rate_d:g}% of the product value at the rate "
            f"({_sv_rate_d:g}% × ${_sv_drp:,.2f} = ${_sv_drp * _sv_rate_d / 100:,.2f})"
            + (f" + the held units' share of actual duty bills (${_sv_da:,.2f})"
               if _sv_da else "")
            + (". Canada has no duty of its own (it is in the freight): its units count as "
               "duty paid, at $0" if any(s["canada"] and s["units"] for s in _sv_ships) else "")
            + ". Paid + not paid = Units, for freight and for duty. Where each product's units "
            "come from: the table below.")
        st.download_button("⬇️ Download CSV", _sv_pdf.to_csv(index=False).encode("utf-8"),
                           file_name=f"stock_value_{_svr['as_of']}.csv", mime="text/csv",
                           key="sv_csv")

        # ── By product and shipment: the parts each product row adds up ──
        _sv_kind_txt = {"received": "🟢 Received", "on_the_way": "🚢 On the way",
                        "draft": "📝 Draft", "unshipped": "🏭 Not shipped",
                        "earlier": "🟢 Older stock"}
        _sv_how = {"rate": "✅ rate", "actual": "✅ actual bill", "in freight": "✅ in freight"}
        _sv_yn = lambda paid, how: _sv_how.get(how or "rate", "✅") if paid else "❌"
        _sv_parts = pd.DataFrame([{
            "ASIN": a,
            "SKU": _sv_names.get(a, ("", ""))[0],
            "Product": _sv_names.get(a, ("", ""))[1],
            "Counted as from": p["source"],
            "Status": _sv_kind_txt.get(p["kind"], p["kind"]),
            "Units": int(p["units"]),
            "Freight paid": _sv_yn(p["freight_paid"], p.get("freight_basis")),
            "Duty paid": _sv_yn(p["duty_paid"], p.get("duty_basis")),
            "Products ($)": round(p["products"], 2),
            "Freight ($)": round(p["freight"], 2),
            "Duty ($)": round(p["duty"], 2),
            "_total": r["products"] + r["freight"] + r["duty"],
        } for a, r in _svr["by_asin"].items() if r["units"] > 0
            for p in r["parts"] if p["units"] > 0])
        with st.expander(f"🔎 By product and shipment — {len(_sv_parts):,} rows: where each "
                         f"product's units are counted from"):
            st.caption(
                "Each product row above is the sum of its rows here. The stock reports count "
                "a product's units, not which shipment they came from, so they are assigned "
                "in this order: shipments not received yet (in full), stock never shipped, "
                "received shipments from the newest back (up to what each shipment brought), "
                "and what is left to older shipments (paid). A row names the shipment the "
                "units are counted against, not where they are now; among received "
                "shipments that are all paid, which one is named changes no number.")
            _sv_parts = _sv_parts.sort_values(["_total", "ASIN"], ascending=[False, True],
                                              kind="stable").drop(columns="_total")
            st.dataframe(_sv_parts, hide_index=True, use_container_width=True, column_config={
                "Units": st.column_config.NumberColumn(format="%d"),
                "Products ($)": st.column_config.NumberColumn(format="$%.2f"),
                "Freight ($)": st.column_config.NumberColumn(format="$%.2f"),
                "Duty ($)": st.column_config.NumberColumn(format="$%.2f"),
            })
            st.download_button("⬇️ Download CSV (by product and shipment)",
                               _sv_parts.to_csv(index=False).encode("utf-8"),
                               file_name=f"stock_value_by_shipment_{_svr['as_of']}.csv",
                               mime="text/csv", key="sv_parts_csv")
    if _sv_f["by_sku"]:
        with st.expander(f"🏭 At the factory — {len(_sv_f['by_sku'])} products"):
            st.dataframe(pd.DataFrame([{
                "SKU": r["sku"], "Product": r["name"], "Units": r["units"],
                "Unit cost ($)": round(r["unit_cost"], 4), "Products ($)": round(r["products"], 2),
            } for r in _sv_f["by_sku"]]), hide_index=True, use_container_width=True,
                column_config={
                    "Units": st.column_config.NumberColumn(format="%d"),
                    "Unit cost ($)": st.column_config.NumberColumn(format="$%.4f"),
                    "Products ($)": st.column_config.NumberColumn(format="$%.2f"),
                })


if _page == "cash-forecast":
    from db.cashflow_module import (
        init_cashflow_tables, get_accounts, update_account_balance,
        get_items as _cf_get_items, add_item, update_item, delete_item, change_from_month, add_account,
        build_forecast, _CATEGORIES, MONTHS as CF_MONTHS, COMPANY_LABELS,
        get_setting, set_setting,
        get_inventory_value_forecast, get_inventory_value_basis,
        get_measured_cogs_pct, adopt_measured_cogs_pct, _ON_THE_WAY_DAYS, CA_FROM_US,
    )
    import sqlite3 as _cf_sqlite

    # Cache connection in session_state — avoids reconnecting on every render
    if "_cf_conn" not in st.session_state:
        _cf_conn_new = _cf_sqlite.connect(
            __import__("db.database", fromlist=["DB_PATH"]).DB_PATH,
            check_same_thread=False
        )
        init_cashflow_tables(_cf_conn_new)
        st.session_state["_cf_conn"] = _cf_conn_new
    _cf_conn = st.session_state["_cf_conn"]

    # ── Settings bar (persisted in DB) ───────────────────────────────────────
    _s1, _s2, _s3, _s4 = st.columns([1, 1, 1, 1])
    with _s1:
        # The one NIS rate of the Cash Forecast: flows, opening balance and the
        # Accounts totals all convert ILS with it.
        _saved_rate = get_setting(_cf_conn, "usd_nis") or "3.62"
        _cf_usd_nis = st.number_input(
            "USD / NIS rate", min_value=2.0, max_value=6.0,
            value=float(_saved_rate),
            step=0.01, key="cf_usd_nis",
            help="Converts ILS ↔ USD everywhere in the Cash Forecast: flows, opening balance "
                 "and the Accounts & Balances totals"
        )
        if str(_cf_usd_nis) != st.session_state.get("_cf_saved_usd_nis", ""):
            set_setting(_cf_conn, "usd_nis", _cf_usd_nis)
            st.session_state["_cf_saved_usd_nis"] = str(_cf_usd_nis)
    with _s2:
        _cf_growth = st.number_input(
            "Amazon growth %", min_value=-50, max_value=200,
            value=int(get_setting(_cf_conn, "amz_growth")),
            step=5, key="cf_growth",
            help="Applied to last year's Amazon payout as forecast base — and to last year's "
                 "sales that the 📦 stock value takes off (the rest of this month and each later "
                 "month's 🏭 Monthly COGS), so it also moves the month the stock runs out."
        ) / 100.0
        _cf_growth_pct = round(_cf_growth * 100)
        if str(_cf_growth_pct) != st.session_state.get("_cf_saved_amz_growth", ""):
            set_setting(_cf_conn, "amz_growth", _cf_growth_pct)
            st.session_state["_cf_saved_amz_growth"] = str(_cf_growth_pct)
    with _s3:
        _horizon_opts = [6, 9, 12, 18, 24]
        _saved_horizon = int(get_setting(_cf_conn, "cf_months"))
        _cf_months = st.selectbox(
            "Forecast horizon", _horizon_opts,
            index=_horizon_opts.index(_saved_horizon) if _saved_horizon in _horizon_opts else 2,
            key="cf_months"
        )
        if str(_cf_months) != st.session_state.get("_cf_saved_cf_months", ""):
            set_setting(_cf_conn, "cf_months", _cf_months)
            st.session_state["_cf_saved_cf_months"] = str(_cf_months)
    with _s4:
        _cf_warn_usd = st.number_input(
            "⚠️ Low cash threshold (USD)", min_value=0,
            value=int(get_setting(_cf_conn, "warn_usd")),
            step=5000, key="cf_warn",
            help="Highlight months where total USD equivalent drops below this"
        )
        if str(_cf_warn_usd) != st.session_state.get("_cf_saved_warn_usd", ""):
            set_setting(_cf_conn, "warn_usd", _cf_warn_usd)
            st.session_state["_cf_saved_warn_usd"] = str(_cf_warn_usd)

    st.divider()

    # ── Sub-tabs ──────────────────────────────────────────────────────────────
    _cf_tab_forecast, _cf_tab_deposits, _cf_tab_accounts, _cf_tab_items = st.tabs([
        "📊 Forecast", "🏧 Amazon Deposits", "🏦 Accounts & Balances", "📋 Scheduled Items"
    ])

    # ════════════════════════════════════════════════════════════════════════
    # FORECAST VIEW
    # ════════════════════════════════════════════════════════════════════════
    with _cf_tab_forecast:
        import pandas as _cf_pd

        # Use the most recent balance_date across all accounts for proration
        _all_accs_raw = _cf_conn.execute(
            "SELECT balance_date FROM cashflow_accounts WHERE is_active=1 AND balance_date IS NOT NULL "
            "ORDER BY balance_date DESC LIMIT 1"
        ).fetchone()
        _cf_balance_date = _all_accs_raw[0] if _all_accs_raw else None

        _cf_accounts, _cf_result = build_forecast(
            _cf_conn, _cf_months, _cf_usd_nis, _cf_growth, _cf_balance_date
        )

        # ── Single opening balance = all accounts converted to USD ────────
        # ILS at the USD/NIS setting above — the same rate as the flows and the
        # Accounts & Balances totals (it used a hardcoded 3.7 before 2026-12).
        def _to_usd_display(amount, currency, rate):
            if currency == "USD":  return amount
            if currency == "ILS":  return amount / rate if rate else 0.0
            return amount

        _ob_ils_rate = float(_cf_usd_nis)

        _opening_usd = sum(
            _to_usd_display(a[4], a[3], _ob_ils_rate) for a in _cf_accounts
        )

        if not _cf_result:
            st.info("No forecast data yet.")
        else:
            _col_labels = [f"{CF_MONTHS[r['month']-1]} {r['year']}" for r in _cf_result]

            # ── Collect all unique income / expense item names ─────────────
            _income_names  = []
            _expense_keys  = []   # (name, company) — keyed by BOTH so items that
                                  # share a name across companies don't merge
            _reference_names = set()  # income rows shown as reference only
            for r in _cf_result:
                for f in r["flows"]:
                    if f["direction"] == "in"  and f["name"] not in _income_names:
                        _income_names.append(f["name"])
                    if f.get("reference"):
                        _reference_names.add(f["name"])
                    if f["direction"] == "out":
                        _ek = (f["name"], f.get("company", "LLC"))
                        if _ek not in _expense_keys:
                            _expense_keys.append(_ek)

            # Split expenses by company (US = LLC, IL = EOS TRADE LTD)
            _us_exp_keys = [k for k in _expense_keys if k[1] != "IL"]
            _il_exp_keys = [k for k in _expense_keys if k[1] == "IL"]

            # ── Inventory value depletion (COGS ≈ cash tied up in stock) ────
            try:
                _cogs_measured = get_measured_cogs_pct(_cf_conn, _cf_usd_nis)
                adopt_measured_cogs_pct(_cf_conn, _cogs_measured)
            except Exception:
                _cogs_measured = None
            _cogs_pct_val = int(get_setting(_cf_conn, "cogs_pct"))
            _cw_cogs, _ = st.columns([1, 4])
            with _cw_cogs:
                _cogs_pct = st.number_input(
                    "📦 COGS % of sales",
                    min_value=0, max_value=100, value=_cogs_pct_val, step=1,
                    help="Share of gross sales that leaves stock as cost of goods: units "
                         "sold × unit cost ÷ gross sales. Drives the stock depletion below. "
                         + (f"Measured over the last 12 months of transactions: {_cogs_measured:.1f}% "
                            "(returns put back on sale not netted out)."
                            if _cogs_measured else ""),
                    key="cf_cogs_pct"
                )
            if _cogs_pct != _cogs_pct_val:
                set_setting(_cf_conn, "cogs_pct", _cogs_pct)

            # Stock value at each month's end: start from the latest inventory
            # reports + draft shipments, take off what sold since the report date,
            # then each month's COGS. A failure shows, not a silent zero.
            try:
                _inv_basis = get_inventory_value_basis(_cf_conn)
                _inv_forecast = get_inventory_value_forecast(
                    _cf_conn, _cf_months, _cf_growth, _cf_usd_nis, _cogs_pct / 100.0,
                    basis=_inv_basis,
                )
            except Exception as _inv_err:
                _inv_basis, _inv_forecast = None, []
                st.warning(f"📦 Stock value could not be computed: {_inv_err}")
            # Map ym → projected inventory value + monthly COGS (aligned to _cf_result)
            _inv_by_ym  = {r["ym"]: r["inventory_value"] for r in _inv_forecast}
            _cogs_by_ym = {r["ym"]: r["cogs"] for r in _inv_forecast}
            _has_inv    = bool(_inv_forecast)
            _onhand_inv = _inv_basis["onhand_value"] if _has_inv else 0.0
            _draft_inv  = _inv_basis["incoming_value"] if _has_inv else 0.0
            _current_inv = _onhand_inv + _draft_inv

            # ── Build cash-flow statement table ───────────────────────────
            # Compact main table: Opening | income | Total Income |
            #   US Expenses subtotal | IL Expenses subtotal | Total Expenses |
            #   Closing (+ inventory rows). Per-item detail lives in two
            #   collapsed expanders below (US / IL).
            _cf_row_labels = (
                ["📊 Opening Balance"]
                + [f"  ↑ {n}" for n in _income_names]
                + ["= Total Income"]
                + ["= 🇺🇸 US Expenses (LLC)", "= 🇮🇱 IL Expenses"]
                + ["= Total Expenses"]
                + ["💰 Closing Balance"]
                + (["🏭 Monthly COGS", "📦 Inventory Value", "💎 Cash + Inventory"]
                   if _has_inv else [])
            )
            _cf_data   = {lbl: [] for lbl in _cf_row_labels}
            _us_exp_data = {k: [] for k in _us_exp_keys}   # detail (US), keyed (name,company)
            _il_exp_data = {k: [] for k in _il_exp_keys}   # detail (IL)
            _warn_cols = []
            opening    = _opening_usd

            _paid_set = set()  # (name, ym) for strikethrough styling
            for r in _cf_result:
                # Map flows to USD amounts by name+direction
                # Paid items contribute 0 to totals; reference items are display-only
                flow_usd: dict[tuple, float] = {}
                for f in r["flows"]:
                    # Income keyed by name; expenses keyed by (name, company) so
                    # same-named items in different companies stay separate.
                    if f["direction"] == "in":
                        key = ("in", f["name"])
                    else:
                        key = ("out", f["name"], f.get("company", "LLC"))
                    if f.get("paid"):
                        _paid_set.add((f["name"], r["ym"]))
                        amt = 0.0
                    else:
                        amt = _to_usd_display(f["amount"], f["currency"], _cf_usd_nis)
                    flow_usd[key] = flow_usd.get(key, 0.0) + amt

                # Exclude reference rows (e.g. "Amazon Payout (auto)") from totals
                total_in  = sum(v for k, v in flow_usd.items()
                                if k[0] == "in" and k[1] not in _reference_names)
                us_out = sum(v for k, v in flow_usd.items()
                             if k[0] == "out" and k[2] != "IL")
                il_out = sum(v for k, v in flow_usd.items()
                             if k[0] == "out" and k[2] == "IL")
                total_out = us_out + il_out
                closing   = opening + total_in - total_out
                if closing < _cf_warn_usd:
                    _warn_cols.append(r["ym"])

                _cf_data["📊 Opening Balance"].append(opening)
                for n in _income_names:
                    _cf_data[f"  ↑ {n}"].append(flow_usd.get(("in", n), 0.0))
                _cf_data["= Total Income"].append(total_in)
                _cf_data["= 🇺🇸 US Expenses (LLC)"].append(us_out)
                _cf_data["= 🇮🇱 IL Expenses"].append(il_out)
                _cf_data["= Total Expenses"].append(total_out)
                _cf_data["💰 Closing Balance"].append(closing)
                if _has_inv:
                    _inv_v = _inv_by_ym.get(r["ym"], 0.0)
                    _cf_data["🏭 Monthly COGS"].append(_cogs_by_ym.get(r["ym"], 0.0))
                    _cf_data["📦 Inventory Value"].append(_inv_v)
                    _cf_data["💎 Cash + Inventory"].append(closing + _inv_v)
                # Per-item detail (USD)
                for k in _us_exp_keys:
                    _us_exp_data[k].append(flow_usd.get(("out", k[0], k[1]), 0.0))
                for k in _il_exp_keys:
                    _il_exp_data[k].append(flow_usd.get(("out", k[0], k[1]), 0.0))
                opening = closing

            _df_cf = _cf_pd.DataFrame(_cf_data, index=_col_labels).T

            # ── Style ─────────────────────────────────────────────────────
            def _fmt_usd(v):
                if not isinstance(v, (int, float)):  return v
                if v == 0:  return "—"
                return f"${v:,.0f}" if v >= 0 else f"(${abs(v):,.0f})"

            def _style_cf(df):
                s = _cf_pd.DataFrame("", index=df.index, columns=df.columns)
                for col in df.columns:
                    # Opening / closing rows — bold
                    s.loc["📊 Opening Balance", col] = "font-weight:bold;background:#f0f4ff"
                    # Closing: green or red
                    closing_val = df.loc["💰 Closing Balance", col]
                    if isinstance(closing_val, (int, float)):
                        if closing_val < _cf_warn_usd:
                            s.loc["💰 Closing Balance", col] = "font-weight:bold;background:#ffd7d7"
                        else:
                            s.loc["💰 Closing Balance", col] = "font-weight:bold;background:#d4edda"
                    # Reference rows — grey italic
                    for _rn in _reference_names:
                        _rl = f"  ↑ {_rn}"
                        if _rl in df.index:
                            s.loc[_rl, col] = "color:#aaa;font-style:italic"
                    # Paid income items — strikethrough + light green tint
                    for (_pn, _pym) in _paid_set:
                        _col_label = f"{CF_MONTHS[int(_pym[5:7])-1]} {_pym[:4]}"
                        _rl = f"  ↑ {_pn}"
                        if _rl in df.index and _col_label == col:
                            s.loc[_rl, col] = "text-decoration:line-through;color:#888;background:#f0fdf0"
                    # Totals — slightly shaded
                    s.loc["= Total Income",    col] = "font-weight:bold;background:#f8fff8"
                    s.loc["= 🇺🇸 US Expenses (LLC)", col] = "background:#fffaf5"
                    s.loc["= 🇮🇱 IL Expenses", col]      = "background:#fffaf5"
                    s.loc["= Total Expenses",  col] = "font-weight:bold;background:#fff8f8"
                    # Inventory rows — amber (asset, not cash)
                    if "📦 Inventory Value" in df.index:
                        s.loc["🏭 Monthly COGS", col]     = "background:#fdf3f3;color:#9a3a3a"
                        s.loc["📦 Inventory Value", col]  = "background:#fff8e8;color:#8a6d00"
                        s.loc["💎 Cash + Inventory", col] = "font-weight:bold;background:#eef6ff"
                return s

            st.dataframe(
                _df_cf.style.apply(_style_cf, axis=None).format(_fmt_usd),
                use_container_width=True,
                height=min(80 + 35 * len(_cf_row_labels), 700)
            )
            # How the balance month's payout was split (cashflow_module._month_rest_share)
            for _r in _cf_result:
                _sp = next((f.get("split") for f in _r["flows"]
                            if f.get("name") == "Amazon Payout (auto) Left" and f.get("split")), None)
                if not _sp:
                    continue
                _mn = CF_MONTHS[_r["month"] - 1]
                _after = date.fromisoformat(_sp["after"])
                if _sp["share"] is not None:
                    st.caption(
                        f"💵 **Amazon Payout (auto) Left**, {_mn} {_r['year']}: the payout still to "
                        f"come after the balance date ({_after.day} {_mn}) — "
                        f"**{_sp['share']:.0%}** of the month, the share {_mn} {_sp['year']} "
                        f"took in after {_after.day} {_mn} "
                        f"(by days left it would be {_sp['by_days']:.0%}).")
                else:
                    st.caption(
                        f"💵 **Amazon Payout (auto) Left**, {_mn} {_r['year']}: the payout still to "
                        f"come after the balance date ({_after.day} {_mn}) — "
                        f"{_sp['by_days']:.0%} of the month by days left: no earlier {_mn} has "
                        f"daily data to split it by.")
                break

            # ── Expense detail (grouped by company, collapsed by default) ──
            def _render_exp_detail(data, keys, label):
                if not keys:
                    st.caption(f"No {label} expenses.")
                    return
                # Display rows by item name (company is fixed per side)
                _named = {k[0]: data[k] for k in keys}
                _dfd = _cf_pd.DataFrame(_named, index=_col_labels).T
                st.dataframe(
                    _dfd.style.format(_fmt_usd),
                    use_container_width=True,
                    height=min(80 + 35 * len(keys), 600)
                )

            with st.expander("🇺🇸 US (LLC) expense detail", expanded=False):
                _render_exp_detail(_us_exp_data, _us_exp_keys, "US")
            with st.expander("🇮🇱 IL expense detail", expanded=False):
                _render_exp_detail(_il_exp_data, _il_exp_keys, "IL")

            # ── Mark as Paid (isolated fragment: switching month only reruns
            #    this block, not the whole app — keeps it snappy) ─────────────
            @st.fragment
            def _mark_as_paid_fragment(_ym_options):
                from db.cashflow_module import (
                    get_items_for_month, mark_item_paid, unmark_item_paid
                )
                with st.expander("✅ Mark as Paid", expanded=True):
                    _today_ym   = __import__("datetime").date.today().strftime("%Y-%m")
                    _default_idx = _ym_options.index(_today_ym) if _today_ym in _ym_options else 0
                    _sel_ym = st.selectbox(
                        "Month", _ym_options,
                        index=_default_idx,
                        format_func=lambda ym: f"{CF_MONTHS[int(ym[5:7])-1]} {ym[:4]}",
                        key="cf_paid_month"
                    )

                    _mp_conn = get_conn()
                    try:
                        _month_items = get_items_for_month(_mp_conn, _sel_ym)
                        _exp_items = [i for i in _month_items if i["direction"] == "out"]
                        _inc_items = [i for i in _month_items if i["direction"] == "in"]

                        if not _exp_items and not _inc_items:
                            st.caption("No scheduled items for this month.")
                        else:
                            with st.form("cf_mark_paid_form"):
                                _checks = {}
                                if _exp_items:
                                    st.markdown("**Expenses**")
                                    _p_cols = st.columns(3)
                                    for _idx, _itm in enumerate(_exp_items):
                                        _sym = "$" if _itm["currency"] == "USD" else "₪"
                                        _label = f"{_itm['name']}  {_sym}{_itm['amount']:,.0f}"
                                        _checks[_itm["item_id"]] = _p_cols[_idx % 3].checkbox(
                                            _label, value=_itm["paid"],
                                            key=f"paid_{_itm['item_id']}_{_sel_ym}"
                                        )
                                if _inc_items:
                                    st.markdown("**Income**")
                                    _p_inc_cols = st.columns(3)
                                    for _idx, _itm in enumerate(_inc_items):
                                        _sym = "$" if _itm["currency"] == "USD" else "₪"
                                        _label = f"{_itm['name']}  {_sym}{_itm['amount']:,.0f}"
                                        _checks[_itm["item_id"]] = _p_inc_cols[_idx % 3].checkbox(
                                            _label, value=_itm["paid"],
                                            key=f"paid_{_itm['item_id']}_{_sel_ym}"
                                        )
                                if st.form_submit_button("💾 Save Payments", type="primary"):
                                    for _iid, _is_paid in _checks.items():
                                        if _is_paid:
                                            mark_item_paid(_mp_conn, _iid, _sel_ym)
                                        else:
                                            unmark_item_paid(_mp_conn, _iid, _sel_ym)
                                    # Full rerun so the forecast table reflects
                                    # the new paid state.
                                    st.rerun()
                    finally:
                        _mp_conn.close()

            _mark_as_paid_fragment([r["ym"] for r in _cf_result])

            # ── Warnings ──────────────────────────────────────────────────
            if _warn_cols:
                _warn_labels = [f"{CF_MONTHS[int(c[5:7])-1]} {c[:4]}" for c in _warn_cols]
                st.warning(f"⚠️ Closing balance drops below ${_cf_warn_usd:,} in: **{', '.join(_warn_labels)}**")

            # ── Inventory depletion note ───────────────────────────────────
            if _inv_basis is not None and not _inv_basis["snapshot_date"]:
                st.caption("📦 No inventory reports yet — upload them in Inventory › Upload "
                           "stock reports to see the stock value here.")
            if _has_inv:
                import datetime as _inv_dt
                from db.inventory import LOCATIONS as _INV_LOCS

                def _inv_d(iso):
                    return _inv_dt.date.fromisoformat(iso).strftime("%-d %b %Y")

                def _inv_lbl(loc):
                    return _INV_LOCS.get(loc, {}).get("label", loc)

                _f0 = _inv_forecast[0]
                _snap = _inv_basis["snapshot_date"]

                def _n(k, one, many=None):
                    return f"{k:,} {one if k == 1 else (many or one + 's')}"

                _cap = [
                    "📦 **Stock value** at unit cost from Products (BOM manufacturer + service; "
                    "Sellerboard cost where there is none). "
                    + "That is factory cost: freight, duty and inbound fees are not in it "
                    f"({_nav_where('stock-value')} adds freight and duty per shipment; the "
                    "Landed ($) in Products adds a flat placeholder, not used here). "
                    + "The table shows it at each month's end."
                ]
                # Shown parts add up to the shown total (rounded once).
                _start_r = round(_f0["start_value"])
                _onhand_r = round(_onhand_inv)
                # Drafts + on the way, split so the shown parts add up (one
                # part takes the rounding).
                _inc_r = _start_r - _onhand_r
                _has_dr, _has_tr = (bool(_inv_basis["draft_value"]),
                                    bool(_inv_basis["transit_value"]))
                _draft_r = (round(_inv_basis["draft_value"]) if _has_tr else _inc_r) if _has_dr else 0
                _transit_r = _inc_r - _draft_r if _has_tr else 0
                _incoming_parts = (
                    ([f"${_draft_r:,} in draft shipments"] if _has_dr else [])
                    + ([f"${_transit_r:,} in shipments on the way (marked shipped, not in the "
                        f"destination's report yet)"] if _has_tr else []))
                _manual_locs = [_l for _l in _inv_basis["location_dates"]
                                if _INV_LOCS.get(_l, {}).get("type") in ("Production", "Warehouse")]
                _other_dates = ", ".join(
                    f"{_inv_lbl(_l)}: {_inv_d(_d)}"
                    for _l, _d in sorted(_inv_basis["location_dates"].items())
                    if _d != _snap and _l not in _manual_locs)
                _cap.append(
                    f"Start: ${_onhand_r:,} on hand in the inventory reports of "
                    f"{_inv_d(_snap)}" + (f" ({_other_dates})" if _other_dates else "")
                    + (" and manual entries (" + ", ".join(_inv_lbl(_l) for _l in _manual_locs) + ")"
                       if _manual_locs else "")
                    + " — available + inbound —"
                    + "".join(f" + {_p}" for _p in _incoming_parts)
                    + f" = **${_start_r:,}**."
                    + (f" FBA 'reserved' ({_n(_inv_basis['reserved']['units'], 'unit')}, "
                       f"${_inv_basis['reserved']['value']:,.0f}) is left out: mostly "
                       f"customer orders waiting to ship — sold already. Part of it can be "
                       f"stock Amazon is moving between its warehouses, so the start may be "
                       f"a little low."
                       if _inv_basis.get("reserved", {}).get("units") else ""))
                try:
                    from db.occasions import stock_value_now as _sv_now
                    _now_v = _sv_now(_inv_basis, _cf_conn)
                    _cap.append(
                        f"**Now ({_inv_d(_inv_dt.date.today().isoformat())}): about "
                        f"${round(_now_v['value']):,}** — the start less what was ordered since "
                        f"each report's day"
                        + (" (the days whose orders are not fully imported yet at the recent "
                           "pace)" if _now_v["now"]["est_days"] and _now_v["now"]["daily"] else "")
                        + "."
                        + (" No orders are imported for "
                           + ", ".join(_now_v["now"]["no_orders"])
                           + ": nothing is taken off for "
                           + ("it" if len(_now_v["now"]["no_orders"]) == 1 else "them") + "."
                           if _now_v["now"].get("no_orders") else ""))
                except Exception as _now_err:
                    _cap.append(f"Now: could not be computed ({_now_err}).")
                for _pa in _inv_basis.get("pairs_aligned", []):
                    _cap.append(
                        f"{_inv_lbl(_pa['location'])} is read at its {_inv_d(_pa['date'])} report "
                        f"(not the newer {_inv_d(_pa['newer'])} one), in step with "
                        f"{_inv_lbl(_pa['with'])}: stock moving between the two in between would "
                        f"otherwise count twice or not at all.")
                _cogs_r = round(_f0["cogs"])
                _actual_r = round(_f0["actual_value"])
                _sold_parts = []
                _win = _f0["actual_windows"]
                if _win:
                    _units_txt = (
                        f"{_n(_f0['actual_units_raw'], 'unit')} ordered on Amazon; "
                        f"{_f0['actual_units']:,} counted, as no product goes below its stock"
                        if _f0["actual_units_raw"] != _f0["actual_units"]
                        else f"{_n(_f0['actual_units'], 'unit')} ordered on Amazon")
                    _spans = {(_lo, _hi) for _lo, _hi in _win.values()}
                    _when = (f"{_inv_d(next(iter(_spans))[0])} – {_inv_d(next(iter(_spans))[1])}"
                             if len(_spans) == 1 else
                             "(" + "; ".join(f"{_m} {_inv_d(_lo)} – {_inv_d(_hi)}"
                                             for _m, (_lo, _hi) in sorted(_win.items())) + ")")
                    _sold_parts.append(
                        f"${_actual_r:,} of stock (at unit cost) sold {_when} ({_units_txt})")
                if _f0["estimate_value"]:
                    _sold_parts.append(
                        f"${_cogs_r - _actual_r:,} estimated for "
                        f"{_inv_d(_f0['estimate_from'])} – {_inv_d(_f0['estimate_to'])} from "
                        f"the same days' orders a year earlier × unit cost × "
                        f"{1 + _cf_growth:.2f} (growth {_cf_growth_pct}%)")
                _cap.append(
                    f"{_f0['label']}: minus " + " and ".join(_sold_parts or ["nothing"])
                    + f" — ${_cogs_r:,} in all, its 🏭 Monthly COGS.")
                if len(set(_f0["starts"].values())) > 1:
                    _cap.append(
                        "Each marketplace counts from its own FBA report's date: "
                        + ", ".join(f"{_m} {_inv_d(_d)}" for _m, _d in sorted(_f0["starts"].items()))
                        + ".")
                if len(set(_f0["imported_to"].values())) > 1:
                    _cap.append(
                        "Orders are imported to "
                        + ", ".join(f"{_m} {_inv_d(_d)}" for _m, _d in sorted(_f0["imported_to"].items()))
                        + " — each marketplace's sales from that day on are estimated.")
                if _f0["left_out"]:
                    _cap.append(
                        "Sales on " + ", ".join(_f0["left_out"]) + " are not taken off: "
                        "the FBA report they sell from is not counted."
                        + (" Canada orders of products that repeat US stock in the Canada "
                           "report (Remote Fulfillment) still are: they ship from FBA US."
                           if "amazon.ca" in _f0["left_out"]
                           and CA_FROM_US in _f0["starts"] else "")
                        + (" Nor are Canada orders of products that repeat US stock in the "
                           "Canada report (Remote Fulfillment): they ship from FBA US."
                           if "amazon.com" in _f0["left_out"] and "amazon.ca" not in _f0["left_out"]
                           and _inv_basis.get("ca_copies") else ""))
                _cap.append(
                    f"Each later month: minus 🏭 Monthly COGS = gross sales of the same month a "
                    f"year earlier × {1 + _cf_growth:.2f} (growth {_cf_growth_pct}%) × "
                    f"{_cogs_pct}% (two years earlier, grown twice, while that month isn't fully "
                    f"imported) — for all products together, not product by product.")
                _cap.append("**💎 Cash + Inventory** = closing balance + stock value.")
                _narf = _inv_basis["narf"]
                if _narf["units"]:
                    _cap.append(
                        f"Not counted: {_n(_narf['units'], 'unit')} (${_narf['value']:,.0f}) in the "
                        f"FBA CA report that repeat US stock — Remote Fulfillment, the same units.")
                _today_inv = _inv_dt.date.today()
                _counted_drafts = [_dr for _dr in _inv_basis["incoming"]
                                   if _dr["kind"] == "draft" and _dr["status"] != "arrived"
                                   and _dr["value"]]
                if _counted_drafts:
                    _cap.append(
                        ("Draft shipment counted" if len(_counted_drafts) == 1
                         else "Draft shipments counted")
                        + " — mark a draft shipped in Supply › Shipments once it is sent:")
                    for _dr in _counted_drafts:
                        _note = ""
                        if _dr["status"] == "partial":
                            _note = (f" ({_dr['matched_pct']:.0f}% of its units already show as "
                                     f"new inbound in the reports — if that part was sent, edit "
                                     f"the draft down to what is still to come)")
                        elif _dr["status"] == "unclear":
                            _note = (f" (the {_inv_lbl(_dr['seen'][0])} report of "
                                     f"{_inv_d(_dr['seen'][1])} lists inbound of these products "
                                     f"covering {min(_dr['matched_pct'], 100):.0f}% of it; that can "
                                     f"be an earlier shipment — if this one was sent, mark it shipped)")
                        _cap.append(
                            f"• {_dr['name']} ${_dr['value']:,.0f}"
                            + (f", created {_inv_d(_dr['created'])}" if _dr["created"] else "")
                            + _note)
                # On the way: counted until the destination's report shows the
                # goods (then held by it) or the shipment is marked received.
                _on_way = [_dr for _dr in _inv_basis["incoming"]
                           if _dr["kind"] == "in_transit" and _dr["value"]]
                _long_way = []
                if _on_way:
                    _cap.append(
                        "Shipments on the way — counted until their goods show in the "
                        "destination's report, or until marked received in Supply › Shipments:")
                    for _dr in _on_way:
                        _days = ((_today_inv - _inv_dt.date.fromisoformat(_dr["shipped"])).days
                                 if _dr["shipped"] else None)
                        _since = (f", marked shipped {_inv_d(_dr['shipped'])}"
                                  if _dr["shipped"] else "")
                        if _dr["status"] == "arrived":
                            _seen_loc, _seen_day = _dr["seen"]
                            _cap.append(
                                f"• {_dr['name']} ${_dr['value']:,.0f}{_since} — already in the "
                                f"{_inv_lbl(_seen_loc)} report of {_inv_d(_seen_day)}, so that "
                                f"report holds it: not added again")
                            continue
                        _note = ""
                        if _dr["status"] == "partial":
                            _note = (f" ({_dr['matched_pct']:.0f}% of its units already show as "
                                     f"new stock in the reports)")
                        elif _dr["status"] == "unclear":
                            _note = (f" (the {_inv_lbl(_dr['seen'][0])} report of "
                                     f"{_inv_d(_dr['seen'][1])} lists inbound of these products "
                                     f"covering {min(_dr['matched_pct'], 100):.0f}% of it; that can "
                                     f"be an earlier shipment — if this one is in, mark it received)")
                        if (_dr["destination"] or "").strip().upper() == "CA":
                            _note += f" — Canada: {_CA_CUSTOMS_NOTE}"
                        elif _dr.get("to_spm"):
                            _note += f" — SPM: {_UK_SPM_NOTE}"
                        _cap.append(f"• {_dr['name']} ${_dr['value']:,.0f}{_since}{_note}")
                        if _days is not None and _days > _ON_THE_WAY_DAYS:
                            _long_way.append((_dr, _days))
                st.caption("  \n".join(_cap))

                for _dr, _days in _long_way:
                    st.warning(
                        f"🚢 **{_dr['name']}** (${_dr['value']:,.0f}) was marked shipped on "
                        f"{_inv_d(_dr['shipped'])} ({_days} days ago) and still counts on top of the "
                        f"inventory reports. If it was received, mark it received in "
                        f"{_nav_where('shipments')} — the reports hold it from then on."
                    )
                for _dr in _inv_basis["incoming"]:
                    if _dr["kind"] == "draft" and _dr["status"] == "arrived":
                        _seen_loc, _seen_day = _dr["seen"]
                        st.warning(
                            f"🚚 Draft shipment **{_dr['name']}** ({_n(_dr['units'], 'unit')}, "
                            f"${_dr['value']:,.0f}) already showed as inbound in the "
                            f"{_inv_lbl(_seen_loc)} report of {_inv_d(_seen_day)}, so the reports "
                            f"hold it and it is not counted again. Mark it shipped in "
                            f"Supply › Shipments."
                        )
                for _st in _inv_basis["stale"]:
                    _lbl = _inv_lbl(_st["location"])
                    if _st.get("manual"):
                        st.warning(
                            f"🕰️ Not counted: **{_lbl}** — "
                            + (f"its entry from {_inv_d(_st['date'])}" if _st["products"] == 1 else
                               f"entries for {_st['products']:,} products from "
                               f"{_inv_d(_st['date'])} or earlier")
                            + f" ({_n(_st['units'], 'unit')}, ${_st['value']:,.0f}), more than a "
                            f"week before the inventory reports ({_inv_d(_snap)}). Stock that moved "
                            f"or sold since would be counted twice, so "
                            + ("it is" if _st["products"] == 1 else "they are")
                            + " left out. "
                            + (f"Upload a fresh China warehouse CSV in {_nav_where('stock-upload')}, listing "
                               f"every ASIN still shown there (0 for any no longer in the warehouse)."
                               if _st["location"] == "WH_CN" else
                               f"Update it in {_nav_where('production-stock')}.")
                        )
                    else:
                        st.warning(
                            f"🕰️ Not counted: **{_lbl}** — its last report is from "
                            f"{_inv_d(_st['date'])} ({_n(_st['units'], 'unit')}, "
                            f"${_st['value']:,.0f}), more than a week before the other inventory "
                            f"reports ({_inv_d(_snap)}). Stock that moved or sold since would be "
                            f"counted twice, so it is left out. Upload a fresh {_lbl} report — "
                            f"best on the same day as the others — in {_nav_where('stock-upload')}."
                        )
                for _pg in _inv_basis.get("pair_gaps", []):
                    st.warning(
                        f"📅 {_inv_lbl(_pg['to'])} ({_inv_d(_pg['to_date'])}) and "
                        f"{_inv_lbl(_pg['from'])} ({_inv_d(_pg['from_date'])}) are read from reports "
                        f"more than two days apart: stock that moved from {_inv_lbl(_pg['from'])} to "
                        f"{_inv_lbl(_pg['to'])} in between is counted twice or not at all. Upload "
                        f"both on the same day."
                    )
                if (_inv_basis.get("ca_without_us")
                        and _inv_basis["location_dates"].get("FBA_CA") == _inv_basis["ca_without_us"]):
                    st.warning(_ca_alone_text(_inv_basis["ca_without_us"]))
                _snap_age = (_inv_dt.date.today() - _inv_dt.date.fromisoformat(_snap)).days
                if _snap_age > 14:
                    st.info(
                        f"📦 The inventory reports are from {_inv_d(_snap)}, {_snap_age} days ago. "
                        + ("Sales since then are taken off, but goods shipped or received since "
                           "then are not added" if _f0["starts"] else
                           "Goods shipped or received since then are not added")
                        + " (draft and on-the-way shipments aside). Upload fresh reports."
                    )
                _zero_months = [r["label"] for r in _inv_forecast if r["inventory_value"] <= 0]
                if _zero_months:
                    st.warning(
                        f"⚠️ The stock value may reach $0 by **{_zero_months[0]}** at the forecast "
                        f"sales pace (last year × growth). That is all products together, at cost: "
                        f"single products run out earlier or later — the "
                        f"{_nav_where('occasions')} has them product by product. "
                        f"New production counts here once it is entered — as a draft shipment "
                        f"({_nav_where('shipments')}) or in {_nav_where('production-stock')} (not both)."
                    )

    # ════════════════════════════════════════════════════════════════════════
    # ACCOUNTS & BALANCES — wrapped in @st.fragment for fast saves
    # ════════════════════════════════════════════════════════════════════════
    @st.fragment
    def _cf_accounts_fragment(cf_conn):
        import datetime as _dt
        from db.cashflow_module import get_accounts, update_account_balance, add_account

        _cf_accs = get_accounts(cf_conn)

        st.markdown("### Current Balances")
        st.caption("Enter all balances as of the same date, then Save All.")

        with st.form("cf_all_accounts_form", border=False):
            _new_bals = {}
            for acc in _cf_accs:
                aid, aname, acompany, acur, abal, alimit, asort, aupdated, abaldate = acc
                sym = "$" if acur == "USD" else "₪"
                _date_label = abaldate[:10] if abaldate else (aupdated[:10] if aupdated else "—")
                col_name, col_bal = st.columns([3, 2])
                col_name.markdown(
                    f"**{aname}** &nbsp; <span style='color:#888;font-size:0.8rem'>"
                    f"{acompany} · {acur}"
                    + (f" · limit {sym}{alimit:,.0f}" if alimit else "")
                    + f" · as of {_date_label}</span>",
                    unsafe_allow_html=True
                )
                _new_bals[aid] = col_bal.number_input(
                    f"Balance {aname}", value=float(abal),
                    step=100.0, label_visibility="collapsed",
                    key=f"cf_bal_{aid}", format="%.0f"
                )

            st.divider()
            _save_col, _date_col = st.columns([1, 2])
            _save_col.markdown("**Balance date**")
            _today = _dt.date.today()
            _bdate_input = _date_col.date_input(
                "Balance date", value=_today,
                label_visibility="collapsed", key="cf_balance_date"
            )
            if st.form_submit_button("💾 Save All", use_container_width=True, type="primary"):
                _bdate_str = _bdate_input.isoformat()
                for _aid, _nbal in _new_bals.items():
                    update_account_balance(cf_conn, _aid, _nbal, _bdate_str)
                st.success(f"✅ All balances saved as of {_bdate_str}")
                st.rerun()  # full-app rerun so Forecast/balance summary reflect the change

        for acc in _cf_accs:
            aid, aname, acompany, acur, abal, alimit, asort, aupdated, abaldate = acc
            sym = "$" if acur == "USD" else "₪"
            if alimit and abal < -alimit:
                st.warning(f"⚠️ {aname} is below credit limit! {sym}{abal:,.0f} (limit {sym}{alimit:,.0f})")

        # ── Balance summary ───────────────────────────────────────────────────
        _sum_usd = sum(float(a[4]) for a in _cf_accs if a[3] == "USD")
        _sum_ils = sum(float(a[4]) for a in _cf_accs if a[3] == "ILS")
        # the Cash Forecast's USD/NIS setting (same rate as the forecast + opening balance)
        _ils_rate = float(get_setting(cf_conn, "usd_nis") or 3.62)
        _sum_ils_in_usd = _sum_ils / _ils_rate
        _grand_total_usd = _sum_usd + _sum_ils_in_usd
        _grand_total_ils = _sum_ils + (_sum_usd * _ils_rate)

        st.divider()
        st.markdown("#### 💰 Total Balance")
        _sb1, _sb2, _sb3, _sb4 = st.columns(4)
        _sb1.metric("USD accounts", f"${_sum_usd:,.0f}")
        _sb2.metric("ILS accounts", f"₪{_sum_ils:,.0f}")
        _sb3.metric("Grand total (USD)", f"${_grand_total_usd:,.0f}",
                    help=f"ILS converted at ₪{_ils_rate:.2f}/$")
        _sb4.metric("Grand total (NIS)", f"₪{_grand_total_ils:,.0f}",
                    help=f"USD converted at ₪{_ils_rate:.2f}/$")

        st.divider()
        st.markdown("### Add Account")
        with st.form("cf_add_account"):
            _ac1, _ac2, _ac3, _ac4, _ac5 = st.columns([2,1,1,1,1])
            _new_aname  = _ac1.text_input("Name", placeholder="e.g. Mercury")
            _new_acomp  = _ac2.selectbox("Company", ["LLC","IL"])
            _new_acur   = _ac3.selectbox("Currency", ["USD","ILS"])
            _new_abal   = _ac4.number_input("Balance", value=0.0, step=100.0, format="%.0f")
            _new_alimit = _ac5.number_input("Credit limit", value=0.0, step=1000.0, format="%.0f")
            if st.form_submit_button("➕ Add Account"):
                if _new_aname:
                    add_account(cf_conn, _new_aname, _new_acomp, _new_acur, _new_abal, _new_alimit)
                    st.success(f"✅ Account '{_new_aname}' added.")
                    st.rerun()  # full-app rerun so Forecast/balance summary reflect the change

    # ════════════════════════════════════════════════════════════════════════
    # AMAZON DEPOSITS — what actually reached the bank, vs. the forecast's base
    # ════════════════════════════════════════════════════════════════════════
    with _cf_tab_deposits:
        import altair as _dp_alt
        import pandas as _dp_pd
        from db.cashflow_module import (get_amazon_deposits, get_amazon_monthly_net,
                                        get_agl_monthly, get_sales_tax_owed_monthly)

        def _dp_rtl(html, color=None):
            st.markdown(f"<div dir='rtl' style='color:{color or T['text_secondary']};"
                        f"font-size:0.85rem;margin:0 0 0.6rem'>{html}</div>", unsafe_allow_html=True)

        # Right-to-left isolate (RLI…PDI) for Hebrew+Latin text where HTML isn't
        # available (tile labels/help, table rows, chart tooltips): reads in typed order.
        _dp_iso = lambda s: chr(0x2067) + s + chr(0x2069)

        _dp = get_amazon_deposits(_cf_usd_nis)
        _dp_thru = _cf_conn.execute("SELECT MAX(tx_date) FROM amazon_transactions").fetchone()[0]
        if _dp.empty or not _dp_thru:
            _dp_rtl("לא נמצאו העברות של אמזון לבנק. העלו את דוחות העסקאות של אמזון בעמוד "
                    "<bdi>Finance › Amazon P&amp;L</bdi>.")
        else:
            _DEP, _CARD, _BASE, _FC = "הפקדות בפועל", "חיובי כרטיס", "פוטנציאל", "תחזית"
            _dp_hist = st.selectbox("History", [12, 18, 24], index=1, key="cf_dep_hist",
                                    format_func=lambda n: f"{n} months")
            _dp_end    = _dp_pd.Period(_dp_thru[:7], freq="M")
            _dp_months = [str(_dp_end - i) for i in range(_dp_hist - 1, -1, -1)]   # 'YYYY-MM'
            _dp_lbl    = lambda ym: f"{ym[5:7]}/{ym[2:4]}"
            # Is the last month fully covered? Every marketplace still active (data in
            # the last two months) must have reports up to the month's last day.
            _dp_last     = _dp_months[-1]
            _dp_last_end = _dp_end.end_time.date().isoformat()           # e.g. '2026-10-31'
            _dp_cov = {mk: d for mk, d in _cf_conn.execute(
                "SELECT marketplace, MAX(tx_date) FROM amazon_transactions GROUP BY marketplace")
                if d and d[:7] >= str(_dp_end - 1)}
            _dp_cov_min = min(_dp_cov.values()) if _dp_cov else _dp_thru
            _dp_partial = _dp_cov_min < _dp_last_end
            _dp_ddmm    = lambda d: f"{d[8:10]}.{d[5:7]}"
            # "עד 20.10" when every active marketplace reaches into the month
            _dp_pnote   = f"עד {_dp_ddmm(_dp_cov_min)}" if _dp_cov_min[:7] == _dp_last else "חלקי"

            # Actual bank-side flows per month (+ deposited, − charged to the card)
            _dp["ym"] = _dp["tx_date"].str[:7]
            _dp_m = (_dp[_dp["ym"].isin(_dp_months)].groupby(["ym", "kind"])["usd"].sum()
                     .unstack(fill_value=0.0)
                     .reindex(index=_dp_months, columns=["deposit", "card"], fill_value=0.0))
            # Income potential per month = the forecast's base: net activity excl.
            # transfers, with AGL NOT deducted (AGL is shown as its own rows below)
            _dp_base = {}
            for _dp_y in sorted({int(m[:4]) for m in _dp_months}):
                for _dp_mi, _dp_v in get_amazon_monthly_net(_cf_conn, _dp_y, _cf_usd_nis).items():
                    _dp_base[f"{_dp_y}-{_dp_mi:02d}"] = _dp_v
            # AGL that Amazon actually took from the balance: shipping / customs, USD (+ = charged)
            _dp_agl  = get_agl_monthly(_cf_usd_nis)
            _dp_ship = {m: _dp_agl.get(m, {}).get("ship", 0.0) for m in _dp_months}
            _dp_duty = {m: _dp_agl.get(m, {}).get("duty", 0.0) for m in _dp_months}
            # Canada's GST/HST inside the potential: it reaches the bank but is owed to
            # CRA (collected from buyers, minus the HST paid on CA ad invoices)
            _dp_gst  = get_sales_tax_owed_monthly(_cf_usd_nis)
            # Forward: the forecast's own Amazon payout per month (last year × growth)
            _dp_fc = [(r["ym"], f["amount"]) for r in _cf_result for f in r["flows"]
                      if f.get("name") == "Amazon Payout (auto)" and f.get("reference")]

            # ── Monthly statement (USD; negative = taken off). One source for the
            #    tiles and the table, so their totals always agree. A month with no
            #    report rows has no potential → NaN ("—"), and no "after AGL"/gap.
            _dp_nan = float("nan")
            _st_pot  = [_dp_base.get(m, _dp_nan) for m in _dp_months]
            _st_ship = [-_dp_ship[m] for m in _dp_months]
            _st_duty = [-_dp_duty[m] for m in _dp_months]
            _st_aft  = [p + s + d for p, s, d in zip(_st_pot, _st_ship, _st_duty)]
            # memo row, not part of the arithmetic: how much of the potential is owed to CRA
            _st_gst  = [_dp_gst[m]["owed"] if m in _dp_gst and m in _dp_base else _dp_nan
                        for m in _dp_months]
            _st_dep  = [float(_dp_m.at[m, "deposit"]) for m in _dp_months]
            _st_card = [float(_dp_m.at[m, "card"]) for m in _dp_months]
            _st_net  = [a + b for a, b in zip(_st_dep, _st_card)]
            # no potential that month → the whole net is unexplained (keeps total gap = net − after)
            _st_gap  = [n - (0.0 if _dp_pd.isna(a) else a) for n, a in zip(_st_net, _st_aft)]
            _dp_tot  = lambda xs: float(_dp_pd.Series(xs, dtype=float).sum(skipna=True))

            # ── Stat tiles for the shown window ──────────────────────────────
            _dp_w_ship, _dp_w_duty = -_dp_tot(_st_ship) + 0.0, -_dp_tot(_st_duty) + 0.0   # +0.0: no "$-0"
            _dp_w_gst = _dp_tot(_st_gst)
            _dp_has_gst = abs(_dp_w_gst) >= 0.5
            _dp_k = st.columns(6 if _dp_has_gst else 5)
            _dp_k[0].metric(_BASE, f"${_dp_tot(_st_pot):,.0f}",
                            help=_dp_iso("ההכנסה מאמזון בחודשים המוצגים, בלי לנכות AGL. "
                                         "זה הבסיס שהתחזית מגדילה."))
            _dp_k[1].metric("AGL", f"${_dp_w_ship + _dp_w_duty:,.0f}",
                            # \$: two bare "$" in help markdown would render as inline math
                            help=_dp_iso(f"מה שאמזון ניכתה מהיתרה בפועל: שילוח \\${_dp_w_ship:,.0f}, "
                                         f"מכס \\${_dp_w_duty:,.0f}."))
            _dp_k[2].metric(_DEP, f"${_dp_tot(_st_dep):,.0f}",
                            help=_dp_iso("ההעברות מאמזון לבנק, כל השווקים."))
            _dp_k[3].metric(_CARD, f"${-_dp_tot(_st_card) + 0.0:,.0f}",
                            help=_dp_iso("מה שאמזון חייבה בכרטיס כשהיתרה הייתה שלילית."))
            _dp_w_gap = _dp_tot(_st_gap)
            _dp_k[4].metric("הפרש", f"{'-' if _dp_w_gap <= -0.5 else ''}${abs(_dp_w_gap):,.0f}",
                            help=_dp_iso("נטו לבנק פחות הפוטנציאל אחרי AGL. בעיקר תזמון: "
                                         "אמזון מעבירה את הכסף כמה ימים אחרי המכירות."))
            if len(_dp_k) == 6:
                _dp_k[5].metric(_dp_iso("מזה מס לקנדה"), f"${_dp_w_gst:,.0f}",
                                help=_dp_iso("חלק מהפוטנציאל שייך לרשות המסים בקנדה (CRA): GST/HST "
                                             "שאמזון גבתה מהלקוחות והעבירה עם התשלום, פחות HST ששולם "
                                             "על חשבוניות הפרסום בקנדה. הכסף מגיע לבנק, אבל צריך "
                                             "להעביר אותו ל-CRA. ב-P&L הוא לא נספר כהכנסה."))

            # ── Chart: one USD axis — deposits up, card charges down, base/forecast lines ──
            _dp_rows = []
            for _ym in _dp_months:
                _dp_rows += [{"ym": _ym, "series": _DEP,  "value": float(_dp_m.at[_ym, "deposit"])},
                             {"ym": _ym, "series": _CARD, "value": float(_dp_m.at[_ym, "card"])}]
                if _ym in _dp_base:
                    _dp_rows.append({"ym": _ym, "series": _BASE, "value": float(_dp_base[_ym])})
            _dp_rows += [{"ym": _ym, "series": _FC, "value": float(_v)} for _ym, _v in _dp_fc]
            _dp_long = _dp_pd.DataFrame(_dp_rows)
            _dp_long["label"] = _dp_long["ym"].map(_dp_lbl)
            _dp_long["partial"] = (_dp_partial & (_dp_long["ym"] == _dp_last)
                                   & (_dp_long["series"] != _FC))
            _dp_order = [_dp_lbl(m) for m in sorted(_dp_long["ym"].unique())]
            _dp_wide = (_dp_long.pivot_table(index=["ym", "label"], columns="series",
                                             values="value", aggfunc="sum")
                        .reindex(columns=[_DEP, _CARD, _BASE, _FC]).reset_index())

            _dp_H   = 320
            _dp_ink = T["text_secondary"]
            _dp_X = _dp_alt.X("label:O", sort=_dp_order, title=None,
                              scale=_dp_alt.Scale(paddingInner=0.3),
                              axis=_dp_alt.Axis(labelAngle=0, labelColor=_dp_ink, ticks=False,
                                                domainColor="#d0d7de"))
            _dp_Y = _dp_alt.Y("value:Q", title=None,
                              axis=_dp_alt.Axis(format="$~s", gridColor="#eeeeec", domain=False,
                                                ticks=False, labelColor=_dp_ink, tickCount=6))
            _dp_color = _dp_alt.Color(
                "series:N", title=None,
                scale=_dp_alt.Scale(domain=[_DEP, _CARD, _BASE, _FC],
                                    range=["#2a78d6", "#eb6834", "#1baf7a", "#1baf7a"]),
                legend=_dp_alt.Legend(orient="top", labelColor=_dp_ink, symbolStrokeWidth=2))
            _dp_c  = _dp_alt.Chart(_dp_long)
            # partial month: lighter bars and a hollow potential point
            _dp_op = _dp_alt.condition("datum.partial", _dp_alt.value(0.4), _dp_alt.value(1.0))
            _dp_is = lambda s: _dp_alt.datum.series == s
            _dp_dep_bars = (_dp_c.transform_filter(_dp_is(_DEP))
                            .mark_bar(cornerRadiusTopLeft=4, cornerRadiusTopRight=4)
                            .encode(x=_dp_X, y=_dp_Y, color=_dp_color, opacity=_dp_op))
            _dp_card_bars = (_dp_c.transform_filter(_dp_is(_CARD))
                             .mark_bar(cornerRadiusBottomLeft=4, cornerRadiusBottomRight=4)
                             .encode(x=_dp_X, y=_dp_Y, color=_dp_color, opacity=_dp_op))
            _dp_base_line = (_dp_c.transform_filter(_dp_is(_BASE))
                             .mark_line(strokeWidth=2)
                             .encode(x=_dp_X, y=_dp_Y, color=_dp_color))
            _dp_base_pts = (_dp_c.transform_filter(_dp_is(_BASE))
                            .mark_point(size=60, filled=False, strokeWidth=2, opacity=1)
                            .encode(x=_dp_X, y=_dp_Y, color=_dp_color,
                                    fill=_dp_alt.condition("datum.partial", _dp_alt.value("white"),
                                                           _dp_alt.value("#1baf7a"))))
            _dp_fc_line = (_dp_c.transform_filter(_dp_is(_FC))
                           .mark_line(strokeWidth=2, strokeDash=[5, 4],
                                      point=_dp_alt.OverlayMarkDef(size=60, filled=False, fill="white"))
                           .encode(x=_dp_X, y=_dp_Y, color=_dp_color))
            # Direct labels at the line ends (text in ink, not series color)
            _dp_ends = (_dp_long[_dp_long["series"].isin([_BASE, _FC])]
                        .sort_values("ym").groupby("series").tail(1))
            # base ends where the forecast begins → label centred above its last point;
            # the forecast ends at the plot edge → label right-aligned above, inside the plot.
            # A white halo layer underneath keeps the text legible where it crosses a bar.
            _dp_end_lbl = _dp_alt.layer(*[
                (_dp_alt.Chart(_dp_ends[_dp_ends["series"] == s])
                 .mark_text(align=a, dx=dx, dy=-14, fontSize=11, color=_dp_ink, **halo)
                 .encode(x=_dp_X, y=_dp_Y, text="series:N"))
                for s, a, dx in ((_BASE, "center", 0), (_FC, "right", -2))
                for halo in ({"stroke": "white", "strokeWidth": 4}, {})])
            # "partial" note at the top of the partial month's column (the axis shows every
            # other month, so its own label may be hidden)
            _dp_pmark = (_dp_alt.Chart(_dp_pd.DataFrame(
                             {"label": [_dp_lbl(_dp_last)], "t": [_dp_iso(f"חלקי · {_dp_pnote}")]}))
                         .mark_text(fontSize=11, color=_dp_ink, baseline="top")
                         .encode(x=_dp_X, y=_dp_alt.value(2), text="t:N"))
            _dp_zero = (_dp_alt.Chart(_dp_pd.DataFrame({"v": [0]}))
                        .mark_rule(color="#8c8b87", strokeWidth=1).encode(y="v:Q"))
            # Hover: the whole month band is the hit target; a rule marks the hovered month
            _dp_hover = _dp_alt.selection_point(fields=["label"], nearest=True, on="pointerover",
                                                clear="pointerout", empty=False)
            # AGL rows for the tooltip (negative = taken off); none for forecast months
            _dp_wide["agl_ship"] = _dp_wide["ym"].map(
                lambda m: -_dp_agl[m]["ship"] if m in _dp_agl else float("nan")).astype(float)
            _dp_wide["agl_duty"] = _dp_wide["ym"].map(
                lambda m: -_dp_agl[m]["duty"] if m in _dp_agl else float("nan")).astype(float)
            _dp_wide["agl_after"] = (_dp_wide[_BASE] + _dp_wide["agl_ship"].fillna(0.0)
                                     + _dp_wide["agl_duty"].fillna(0.0))
            _dp_wide["gst"] = _dp_wide["ym"].map(
                lambda m: _dp_gst[m]["owed"] if m in _dp_gst and m in _dp_base else float("nan")
            ).astype(float)
            # pre-formatted text so a month without a value shows "—", not "null"
            _dp_tip_rows = [(_BASE, _BASE), ("agl_ship", _dp_iso("− שילוח AGL")),
                            ("agl_duty", _dp_iso("− מכס AGL")), ("agl_after", _dp_iso("= אחרי AGL"))] + (
                           [("gst", _dp_iso("מזה מס לקנדה"))] if _dp_has_gst else []) + [
                            (_DEP, _DEP), (_CARD, _CARD), (_FC, _FC)]
            for _dp_i, (_dp_s, _) in enumerate(_dp_tip_rows):
                _dp_wide[f"t{_dp_i}"] = _dp_wide[_dp_s].map(
                    lambda v: "—" if _dp_pd.isna(v) or abs(v) < 0.5
                    else f"{'-' if v < 0 else ''}${abs(v):,.0f}")
            _dp_wide["tlabel"] = [_dp_iso(f"{l} · חלקי, {_dp_pnote}") if _dp_partial and y == _dp_last
                                  else l for l, y in zip(_dp_wide["label"], _dp_wide["ym"])]
            _dp_tip = [_dp_alt.Tooltip("tlabel:N", title="חודש")] + [
                _dp_alt.Tooltip(f"t{i}:N", title=t) for i, (_, t) in enumerate(_dp_tip_rows)]
            _dp_catch = (_dp_alt.Chart(_dp_wide).mark_bar(color="white", opacity=0.001)
                         .encode(x=_dp_X, y=_dp_alt.value(0), y2=_dp_alt.value(_dp_H), tooltip=_dp_tip)
                         .add_params(_dp_hover))
            _dp_rule = (_dp_alt.Chart(_dp_wide).mark_rule(color="#8c8b87", strokeWidth=1)
                        .encode(x=_dp_X).transform_filter(_dp_hover))
            st.altair_chart(
                _dp_alt.layer(_dp_zero, _dp_dep_bars, _dp_card_bars, _dp_base_line, _dp_base_pts, _dp_fc_line,
                              _dp_end_lbl, *([_dp_pmark] if _dp_partial else []), _dp_rule, _dp_catch)
                .properties(height=_dp_H).configure_view(strokeWidth=0),
                use_container_width=True)

            _dp_rtl(
                "העמודות הכחולות הן ההעברות שאמזון ביצעה בפועל לבנק (שורות <bdi>Transfer</bdi> "
                "בדוחות העסקאות), והכתומות — חיובים בכרטיס כשהיתרה באמזון הייתה שלילית. הקו הירוק "
                "הוא פוטנציאל ההכנסה של אותו חודש: הפעילות נטו (בלי ההעברות), בלי לנכות "
                "<bdi>AGL</bdi>. כל הפרסום, כולל ארה״ב, נחשב כיורד מהיתרה. הפוטנציאל הוא גם הבסיס של התחזית "
                "— הקו המקווקו (חודש מקביל אשתקד × צמיחה). סכומים בדולר קנדי, ליש״ט ויורו מומרים "
                "לפי ממוצע שער ה-<bdi>ECB</bdi> של אותו חודש. " + (
                    "השורה „מזה <bdi>GST/HST</bdi>” היא החלק מהפוטנציאל ששייך לרשות המסים בקנדה: "
                    "הוא מגיע לבנק, אבל צריך להעביר אותו ל-<bdi>CRA</bdi>. " if _dp_has_gst else "") +
                "בטבלה מתחת: השילוח והמכס של "
                "<bdi>AGL</bdi> כפי שאמזון ניכתה אותם בפועל, ומה שנשאר אחריהם. ההפרש מול מה "
                "שהגיע לבנק נובע בעיקר מתזמון: אמזון מעבירה את הכסף כמה ימים אחרי המכירות, כך "
                "שמכירות של סוף החודש נכנסות בחודש שאחריו. " + (
                    f"<b>החודש האחרון (<bdi>{_dp_lbl(_dp_last)}</bdi>) חלקי:</b> הדוחות שהועלו מגיעים עד "
                    f"{_dp_ddmm(_dp_cov_min)}.{_dp_cov_min[:4]}"
                    + ("" if len(set(_dp_cov.values())) <= 1 else
                       " (" + ", ".join(f"<bdi dir='rtl'><bdi>{mk}</bdi> עד {_dp_ddmm(d)}</bdi>"
                                        for mk, d in sorted(_dp_cov.items())) + ")")
                    + ", ולכן הוא נראה נמוך. העלו את הדוחות עד סוף החודש כדי לראות אותו מלא."
                    if _dp_partial else
                    f"הנתונים מהדוחות שהועלו עד {_dp_thru[8:10]}.{_dp_thru[5:7]}.{_dp_thru[:4]}."))

            # ── Monthly statement: rows = items, columns = months (+ total) ─────
            _dp_rtl("<b>פירוט חודשי</b>", color=T["text"])
            _R_POT, _R_SHIP, _R_DUTY, _R_AFT = (_dp_iso("פוטנציאל (ללא AGL)"), _dp_iso("− שילוח AGL"),
                                                _dp_iso("− מכס AGL"), _dp_iso("= אחרי AGL"))
            _R_DEP, _R_CARD, _R_NET = _dp_iso(_DEP), _dp_iso(_CARD), _dp_iso("= נטו לבנק")
            _R_GAP = _dp_iso("הפרש (נטו לבנק − אחרי AGL)")
            _R_GST = _dp_iso("מזה GST/HST לרשות המסים בקנדה")
            _dp_stmt = _dp_pd.DataFrame(
                [_st_pot, _st_ship, _st_duty, _st_aft] + ([_st_gst] if _dp_has_gst else [])
                + [_st_dep, _st_card, _st_net, _st_gap],
                index=[_R_POT, _R_SHIP, _R_DUTY, _R_AFT] + ([_R_GST] if _dp_has_gst else [])
                + [_R_DEP, _R_CARD, _R_NET, _R_GAP],
                columns=[_dp_iso(f"{_dp_lbl(m)} · {_dp_pnote}") if _dp_partial and m == _dp_last
                         else _dp_lbl(m) for m in _dp_months], dtype=float)
            _DP_TOTAL = "סה״כ"
            _dp_stmt[_DP_TOTAL] = _dp_stmt.sum(axis=1, skipna=True)

            def _dp_fmt(v):
                if _dp_pd.isna(v) or abs(v) < 0.5:
                    return "—"
                return f"${v:,.0f}" if v > 0 else f"(${-v:,.0f})"

            def _dp_style(df):
                s = _dp_pd.DataFrame("", index=df.index, columns=df.columns)
                s.loc[_R_POT] = "font-weight:bold;background-color:#f8fff8"
                s.loc[[_R_SHIP, _R_DUTY]] = "color:#9a3a3a;background-color:#fdf3f3"
                s.loc[_R_AFT] = "font-weight:bold;background-color:#eef9f0"
                if _R_GST in df.index:
                    s.loc[_R_GST] = "font-style:italic;color:#6b6a66"
                s.loc[_R_NET] = "font-weight:bold;background-color:#f0f4ff"
                s[_DP_TOTAL] = s[_DP_TOTAL].where(s[_DP_TOTAL] != "", "background-color:#f6f8fa")
                return s

            # total pinned beside the labels, so it's visible without scrolling the months
            st.dataframe(_dp_stmt.style.apply(_dp_style, axis=None).format(_dp_fmt),
                         use_container_width=True,
                         column_config={_DP_TOTAL: st.column_config.Column(_DP_TOTAL, pinned=True)})
            with st.expander(f"🧾 All transfers ({len(_dp):,})", expanded=False):
                _dp_list = _dp.sort_values("tx_date", ascending=False)[
                    ["tx_date", "marketplace", "currency", "amount", "usd", "kind"]].copy()
                _dp_list["kind"] = _dp_list["kind"].map({"deposit": "הפקדה", "card": "חיוב כרטיס"})
                st.dataframe(_dp_list, hide_index=True, use_container_width=True, column_config={
                    "tx_date":     st.column_config.TextColumn("תאריך"),
                    "marketplace": st.column_config.TextColumn("שוק"),
                    "currency":    st.column_config.TextColumn("מטבע"),
                    "amount":      st.column_config.NumberColumn("סכום", format="%,.2f"),
                    "usd":         st.column_config.NumberColumn("USD", format="$%,.0f"),
                    "kind":        st.column_config.TextColumn("סוג"),
                })

    with _cf_tab_accounts:
        _cf_accounts_fragment(_cf_conn)

    # ════════════════════════════════════════════════════════════════════════
    # SCHEDULED ITEMS  — wrapped in @st.fragment so add/edit/delete only
    # reruns this section, not the entire app (skips build_forecast etc.)
    # ════════════════════════════════════════════════════════════════════════
    @st.fragment
    def _cf_items_fragment(cf_conn):
        from db.cashflow_module import (
            get_items as _cf_get_items, add_item, update_item, delete_item,
            change_from_month, _CATEGORIES,
        )
        import pandas as _cf_pd2

        _co_opts  = {"LLC": "EOS ONLINE LLC", "IL": "EOS TRADE LTD"}
        _today_ym = __import__("datetime").date.today().strftime("%Y-%m")
        _cf_items = _cf_get_items(cf_conn)

        # ── Items table ───────────────────────────────────────────────────
        if _cf_items:
            _item_rows = []
            for item in _cf_items:
                iid, name, direction, category, amount, currency, frequency, \
                    company, start_ym, end_ym, notes = item
                sym = "$" if currency == "USD" else "₪"
                _item_rows.append({
                    "ID": iid,
                    "↕": "↑" if direction == "in" else "↓",
                    "Name": name,
                    "Category": category,
                    "Amount": f"{sym}{amount:,.0f}",
                    "Freq": frequency.capitalize(),
                    "Company": _co_opts.get(company, company),
                    "From": start_ym,
                    "Until": end_ym or "∞",
                    "Notes": notes or "",
                })
            st.dataframe(
                _cf_pd2.DataFrame(_item_rows).drop(columns=["ID"]),
                use_container_width=True, hide_index=True
            )

            # ── Select item to act on ─────────────────────────────────────
            _sel_label = st.selectbox(
                "Select item to Edit / Change / Delete",
                [None] + [f"{r['ID']} – {r['↕']} {r['Name']}  ({r['From']} → {r['Until']})"
                          for r in _item_rows],
                key="cf_sel_item"
            )

            if _sel_label:
                _sel_id   = int(_sel_label.split(" – ")[0])
                _sel_item = next(i for i in _cf_items if i[0] == _sel_id)
                (_, _sname, _sdir, _scat, _samt, _scur,
                 _sfreq, _sco, _sstart, _send, _snotes) = _sel_item

                _act_tab_edit, _act_tab_change, _act_tab_delete = st.tabs(
                    ["✏️ Edit", "📅 Change from month", "🗑️ Delete"]
                )

                # ── EDIT ──────────────────────────────────────────────────
                with _act_tab_edit:
                    with st.form("cf_edit_item"):
                        _e1, _e2, _e3 = st.columns([3,1,1])
                        _ename = _e1.text_input("Name", value=_sname)
                        _edir  = _e2.selectbox("Direction", ["out","in"],
                            index=0 if _sdir=="out" else 1,
                            format_func=lambda x: "↓ Expense" if x=="out" else "↑ Income")
                        _ecat  = _e3.selectbox("Category", _CATEGORIES,
                            index=_CATEGORIES.index(_scat) if _scat in _CATEGORIES else 0)

                        _e4, _e5, _e6, _e7 = st.columns([1,1,1,2])
                        _eamt  = _e4.number_input("Amount", value=float(_samt),
                                                   min_value=0.0, step=100.0, format="%.0f")
                        _ecur  = _e5.selectbox("Currency", ["USD","ILS"],
                                               index=0 if _scur=="USD" else 1)
                        _efreq = _e6.selectbox("Frequency",
                            ["monthly","quarterly","annual","once"],
                            index=["monthly","quarterly","annual","once"].index(_sfreq),
                            format_func=lambda x: x.capitalize())
                        _eco_label = _e7.selectbox("Company", list(_co_opts.values()),
                            index=list(_co_opts.keys()).index(_sco) if _sco in _co_opts else 0)
                        _eco = next(k for k, v in _co_opts.items() if v == _eco_label)

                        _e8, _e9, _e10 = st.columns([1,1,2])
                        _estart = _e8.text_input("Start (YYYY-MM)", value=_sstart or "")
                        _eend   = _e9.text_input("End (YYYY-MM)", value=_send or "",
                                                  placeholder="blank = forever")
                        _enotes = _e10.text_input("Notes", value=_snotes or "")

                        if st.form_submit_button("💾 Save changes"):
                            update_item(cf_conn, _sel_id, _ename, _edir, _ecat,
                                        _eamt, _ecur, _efreq, _eco,
                                        _estart, _eend or None, _enotes or None)
                            st.success("✅ Item updated.")
                            st.rerun()  # full-app rerun so Forecast/balance summary reflect the change

                # ── CHANGE FROM MONTH ─────────────────────────────────────
                with _act_tab_change:
                    st.caption(
                        f"Closes **{_sname}** at the month before, then creates a new "
                        f"entry with the updated amount from the chosen month onwards."
                    )
                    with st.form("cf_change_from"):
                        _cf1, _cf2 = st.columns([1,1])
                        _chg_from = _cf1.text_input(
                            "Change from (YYYY-MM) *",
                            value=_today_ym,
                            help="New amount starts this month; old amount ends the month before"
                        )
                        _chg_amt = _cf2.number_input(
                            "New amount *",
                            value=float(_samt), min_value=0.0,
                            step=100.0, format="%.0f"
                        )
                        sym = "$" if _scur == "USD" else "₪"
                        st.caption(
                            f"Result: **{_sname}** {sym}{_samt:,.0f} until "
                            f"{_chg_from[:4]}-{int(_chg_from[5:7])-1 if len(_chg_from)==7 else '?':02d} "
                            f"→ {sym}{_chg_amt:,.0f} from {_chg_from} onwards"
                        )
                        if st.form_submit_button("✂️ Apply change"):
                            if _chg_from and _chg_amt > 0:
                                change_from_month(cf_conn, _sel_id, _chg_from, _chg_amt)
                                st.success(f"✅ Done — {_sname} split at {_chg_from}.")
                                st.rerun()  # full-app rerun so Forecast/balance summary reflect the change
                            else:
                                st.error("Month and new amount are required.")

                # ── DELETE ────────────────────────────────────────────────
                with _act_tab_delete:
                    st.warning(
                        f"Delete **{_sname}** ({_sstart} → {_send or '∞'})? "
                        f"This cannot be undone."
                    )
                    if st.button("🗑️ Confirm Delete", key="cf_confirm_del"):
                        delete_item(cf_conn, _sel_id)
                        st.success("Deleted.")
                        st.rerun()  # full-app rerun so Forecast/balance summary reflect the change

        st.divider()
        st.markdown("### ➕ Add Scheduled Item")

        with st.form("cf_add_item"):
            _i1, _i2, _i3 = st.columns([3,1,1])
            _iname = _i1.text_input("Name *", placeholder="e.g. Yaniv Salary")
            _idir  = _i2.selectbox("Direction", ["out","in"],
                                    format_func=lambda x: "↓ Expense" if x=="out" else "↑ Income")
            _icat  = _i3.selectbox("Category", _CATEGORIES)

            _i4, _i5, _i6, _i7 = st.columns([1,1,1,2])
            _iamount   = _i4.number_input("Amount *", min_value=0.0, step=100.0, format="%.0f")
            _icur      = _i5.selectbox("Currency", ["USD","ILS"])
            _ifreq     = _i6.selectbox("Frequency", ["monthly","quarterly","annual","once"],
                                        format_func=lambda x: x.capitalize())
            _ico_label = _i7.selectbox("Company", list(_co_opts.values()))
            _ico = next(k for k, v in _co_opts.items() if v == _ico_label)

            _i8, _i9, _i10 = st.columns([1,1,2])
            _istart = _i8.text_input("Start (YYYY-MM) *", value=_today_ym)
            _iend   = _i9.text_input("End (YYYY-MM)", placeholder="blank = forever")
            _inotes = _i10.text_input("Notes", placeholder="optional")

            if st.form_submit_button("➕ Add Item"):
                if _iname and _iamount > 0 and _istart:
                    add_item(cf_conn, _iname, _idir, _icat, _iamount, _icur,
                             _ifreq, _ico, _istart, _iend or None, _inotes or None)
                    st.success(f"✅ '{_iname}' added.")
                    st.rerun()  # full-app rerun so Forecast/balance summary reflect the change
                else:
                    st.error("Name, Amount and Start date are required.")

    with _cf_tab_items:
        _cf_items_fragment(_cf_conn)

# ══════════════════════════════════════════════════════════════════════════════
# TAB 7 — DATA HEALTH
# ══════════════════════════════════════════════════════════════════════════════
if _page == "data-health":
    from datetime import date as _dh_date
    from db.database import get_report_freshness


    _dh_reports = get_report_freshness()
    _dh_today   = _dh_date.today()

    def _dh_days_ago(d_str):
        if not d_str:
            return None
        try:
            from datetime import datetime
            return (_dh_today - datetime.strptime(d_str, "%Y-%m-%d").date()).days
        except Exception:
            return None

    def _dh_flag(days, cadence):
        if days is None:       return "⚫", "Never uploaded", "#888"
        if days <= cadence:    return "🟢", f"{days}d ago", "#1a7f4b"
        if days <= cadence*2:  return "🟡", f"{days}d ago", "#b07d00"
        return "🔴", f"{days}d ago — overdue", "#b00000"

    # Group reports
    _dh_groups = {}
    for r in _dh_reports:
        _dh_groups.setdefault(r["group"], []).append(r)

    _GROUP_ORDER = ["Orders", "Inventory", "Amazon Transactions", "Reimbursements", "FBA Fees",
                    "Aged Inventory", "Returns", "Advertising"]
    # Where each report group is uploaded (page ids from _NAV_PAGES).
    _DH_UPLOAD_PAGE = {"Orders": "units-sold", "Inventory": "stock-upload", "Amazon Transactions": "amazon-pnl",
                       "Reimbursements": "large-orders", "FBA Fees": "fba-fees",
                       "Aged Inventory": "aged-stock", "Returns": "returns", "Advertising": "ads"}

    for _grp in _GROUP_ORDER:
        if _grp not in _dh_groups:
            continue
        st.markdown(f"### {_grp}")
        _dh_pid = _DH_UPLOAD_PAGE.get(_grp)
        if _dh_pid in _NAV_BY_ID:
            st.page_link(_NAV_BY_ID[_dh_pid],
                         label=f"Upload in {_nav_where(_dh_pid)}"
                               + (" — Upload Reports tab" if _dh_pid == "ads" else ""),
                         icon=":material/upload:")
        _grp_rows = _dh_groups[_grp]
        _cols = st.columns(min(len(_grp_rows), 3))
        for i, rep in enumerate(_grp_rows):
            days = _dh_days_ago(rep["last_date"])
            icon, age_label, color = _dh_flag(days, rep["cadence_days"])
            with _cols[i % 3]:
                st.markdown(
                    f"""<div style="
                        border:0.5px solid {color}40;
                        border-left:3px solid {color};
                        border-radius:6px;
                        padding:10px 14px;
                        margin-bottom:10px;
                        background:{'#fff8f8' if color=='#b00000' else '#fffdf0' if color=='#b07d00' else 'var(--color-background-secondary)'};
                    ">
                    <div style="font-size:13px;font-weight:500;color:var(--color-text-primary);">{icon} {rep['label']}</div>
                    <div style="font-size:12px;color:{color};margin-top:4px;">{age_label}</div>
                    <div style="font-size:11px;color:var(--color-text-secondary);margin-top:2px;">
                        Last: {rep['last_date'] or '—'} &nbsp;·&nbsp; Cadence: {rep['cadence_days']}d
                    </div>
                    </div>""",
                    unsafe_allow_html=True
                )

    # Summary bar
    _total  = len(_dh_reports)
    _ok     = sum(1 for r in _dh_reports if _dh_days_ago(r["last_date"]) is not None and _dh_days_ago(r["last_date"]) <= r["cadence_days"])
    _yellow = sum(1 for r in _dh_reports if _dh_days_ago(r["last_date"]) is not None and r["cadence_days"] < _dh_days_ago(r["last_date"]) <= r["cadence_days"]*2)
    _red    = sum(1 for r in _dh_reports if _dh_days_ago(r["last_date"]) is None or _dh_days_ago(r["last_date"]) > r["cadence_days"]*2)

    st.divider()
    _s1, _s2, _s3, _s4 = st.columns(4)
    _s1.metric("Total Reports",  _total)
    _s2.metric("🟢 Up to date",  _ok)
    _s3.metric("🟡 Overdue",     _yellow)
    _s4.metric("🔴 Critical",    _red)

# ══════════════════════════════════════════════════════════════════════════════
# TAB 8 — ADMIN  (admin role only)
# ══════════════════════════════════════════════════════════════════════════════
if tab_admin is not None:
    if _page == "admin":

        st.markdown("### 🗑️ Reset Data")

        from db.database import get_conn as _get_conn

        def _count(table):
            conn = _get_conn()
            n = conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
            conn.close()
            return n

        rec_count = _count("recommendations")
        log_count = _count("change_log")

        st.markdown(
            f"Current records: &nbsp;"
            f"<strong>{rec_count:,}</strong> recommendations &nbsp;·&nbsp; "
            f"<strong>{log_count:,}</strong> change log entries",
            unsafe_allow_html=True,
        )
        st.divider()

        col_r, col_c = st.columns(2)

        with col_r:
            st.markdown("#### Recommendations")
            del_scope = st.radio(
                "Scope",
                ["All", "Auto only", "Manual only"],
                horizontal=True,
                key="del_rec_scope",
                label_visibility="collapsed",
            )
            confirm_recs = st.checkbox("Yes, delete selected recommendations", key="confirm_recs")
            if st.button("🗑️ Delete Recommendations", type="primary", disabled=not confirm_recs):
                conn = _get_conn()
                with conn:
                    if del_scope == "Auto only":
                        conn.execute("DELETE FROM recommendations WHERE source = 'auto'")
                    elif del_scope == "Manual only":
                        conn.execute("DELETE FROM recommendations WHERE source = 'manual'")
                    else:
                        conn.execute("DELETE FROM recommendations")
                conn.close()
                st.success(f"✅ Deleted recommendations ({del_scope.lower()}).")
                st.rerun()

        with col_c:
            st.markdown("#### Change Log")
            confirm_log = st.checkbox("Yes, delete all change log entries", key="confirm_log")
            if st.button("🗑️ Delete All Change Log", type="primary", disabled=not confirm_log):
                conn = _get_conn()
                with conn:
                    conn.execute("DELETE FROM change_log")
                conn.close()
                st.success(f"✅ Deleted {log_count:,} change log entries.")
                st.rerun()

        # ── Performance Snapshots ─────────────────────────────────────────────
        st.divider()
        st.markdown("### 📸 Performance Snapshots")
        st.markdown(
            f"<p style='color:{T['text_secondary']};font-size:0.9rem;'>"
            "Snapshots are saved per marketplace automatically on every analysis run. "
            "Reset a marketplace when you want a fresh comparison baseline — e.g. after a major campaign restructure. "
            "Each marketplace is fully independent.</p>",
            unsafe_allow_html=True,
        )

        _snap_summary = get_snapshot_summary()

        if not _snap_summary:
            st.info("No snapshots stored yet. Run an analysis to create the first baseline.")
        else:
            # Summary table
            import pandas as _spd
            _snap_df = _spd.DataFrame(_snap_summary).rename(columns={
                "marketplace":    "Marketplace",
                "distinct_dates": "Snapshots",
                "campaign_count": "Campaigns",
                "latest_date":    "Latest snapshot",
            })
            st.dataframe(_snap_df, use_container_width=True, hide_index=True)

            st.markdown("#### Reset snapshots for a marketplace")
            _snap_markets = [r["marketplace"] for r in _snap_summary]
            _reset_market = st.selectbox(
                "Select marketplace to reset",
                ["— All marketplaces —"] + _snap_markets,
                key="reset_snap_market",
            )
            confirm_snaps = st.checkbox("Yes, I want to reset these snapshots", key="confirm_snaps")
            if st.button("🗑️ Reset Snapshots", type="primary", disabled=not confirm_snaps):
                if _reset_market == "— All marketplaces —":
                    reset_snapshots()
                    st.success("✅ All snapshots deleted across all marketplaces.")
                else:
                    reset_snapshots(_reset_market)
                    st.success(f"✅ Snapshots for **{_reset_market}** deleted. Next upload will be the new baseline.")
                st.rerun()

        # ── Session Management ────────────────────────────────────────────────
        st.divider()
        st.markdown("### 🔌 Session Management")
        st.markdown(
            f"<p style='color:{T['text_secondary']};font-size:0.85rem;'>"
            "End a team member's active session. They will be logged out on their next page load.</p>",
            unsafe_allow_html=True,
        )

        _all_users = list(st.secrets["auth"]["credentials"]["usernames"].keys())
        _team_users = [u for u in _all_users if u != current_username]  # can't end your own session here
        _pending_logout = list_force_logout_users()

        if _team_users:
            _sess_cols = st.columns(len(_team_users))
            for _col, _uname in zip(_sess_cols, _team_users):
                _uinfo = st.secrets["auth"]["credentials"]["usernames"][_uname]
                _is_pending = _uname in _pending_logout
                with _col:
                    st.markdown(
                        f"<div style='border:1px solid {T['card_border']};border-radius:8px;"
                        f"padding:0.75rem 1rem;background:{T['card_bg']};'>"
                        f"<strong>{_uinfo['name']}</strong><br>"
                        f"<span style='font-size:0.75rem;color:{T['text_secondary']};'>{_uinfo['role']}</span><br>"
                        + (f"<span style='font-size:0.72rem;color:{T['score_lo']};'>⏳ Pending logout</span>" if _is_pending else "")
                        + "</div>",
                        unsafe_allow_html=True,
                    )
                    st.markdown("<div style='height:6px'></div>", unsafe_allow_html=True)
                    if _is_pending:
                        if st.button(f"↩️ Cancel", key=f"cancel_logout_{_uname}"):
                            _c = _get_conn()
                            with _c:
                                _c.execute("DELETE FROM force_logout WHERE username=?", (_uname,))
                            _c.close()
                            st.rerun()
                    else:
                        if st.button(f"🔌 End Session", key=f"end_session_{_uname}"):
                            flag_force_logout(_uname)
                            st.success(f"✅ {_uinfo['name']}'s session will end on next page load.")
                            st.rerun()

        # ── Password Reset ────────────────────────────────────────────────────
        st.divider()
        st.markdown("### 🔑 Reset Password")
        st.markdown(
            f"<p style='color:{T['text_secondary']};font-size:0.85rem;'>"
            "Set a new password for any team member. Takes effect immediately on next login.</p>",
            unsafe_allow_html=True,
        )

        import bcrypt as _bcrypt

        def _update_secrets_password(username: str, new_hash: str) -> bool:
            """Rewrite secrets.toml replacing only the target user's hashed_password line."""
            import os as _os
            _path = _os.path.join(_os.path.dirname(__file__), ".streamlit", "secrets.toml")
            if not _os.path.exists(_path):
                return False
            lines = open(_path).readlines()
            in_block = False
            new_lines = []
            for line in lines:
                if f"[auth.credentials.usernames.{username}]" in line:
                    in_block = True
                elif line.strip().startswith("[") and in_block:
                    in_block = False
                if in_block and line.strip().startswith("hashed_password"):
                    line = f'hashed_password  = "{new_hash}"\n'
                new_lines.append(line)
            with open(_path, "w") as f:
                f.writelines(new_lines)
            return True

        _pw_user = st.selectbox("User", _all_users,
                                format_func=lambda u: st.secrets["auth"]["credentials"]["usernames"][u]["name"],
                                key="pw_reset_user")
        _pw1, _pw2 = st.columns(2)
        with _pw1:
            _new_pw = st.text_input("New Password", type="password", key="pw_reset_new")
        with _pw2:
            _confirm_pw = st.text_input("Confirm Password", type="password", key="pw_reset_confirm")

        if st.button("🔑 Reset Password", type="primary"):
            if not _new_pw:
                st.error("Enter a new password.")
            elif _new_pw != _confirm_pw:
                st.error("Passwords do not match.")
            elif len(_new_pw) < 8:
                st.error("Password must be at least 8 characters.")
            else:
                _new_hash = _bcrypt.hashpw(_new_pw.encode(), _bcrypt.gensalt()).decode()
                _ok = _update_secrets_password(_pw_user, _new_hash)
                if _ok:
                    _uname_display = st.secrets["auth"]["credentials"]["usernames"][_pw_user]["name"]
                    st.success(f"✅ Password for {_uname_display} updated. They can log in with the new password immediately.")
                else:
                    st.error("Could not find secrets.toml on this server. Update the file manually.")
