"""
The Market Oracle — v2 Quantitative Equity & Intraday Desk UI.
Thin Streamlit presentation layer reading dbt-tested Gold marts, Silver history,
and Ops telemetry via oracle_core.
"""

from __future__ import annotations

import datetime
import hmac
import json
import os
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Final
from urllib.parse import urlparse
from zoneinfo import ZoneInfo

import pandas as pd
import plotly.express as px
import plotly.graph_objects as go
import streamlit as st
from plotly.subplots import make_subplots
from sqlalchemy import text

from oracle_core.db import get_engine
from oracle_core.serving import (
    load_active_portfolio,
    load_closed_trade_history,
    load_daily_pnl_curve,
    load_intraday_radar,
    load_market_breadth_history,
    load_pipeline_health,
    load_screener_latest,
    set_active_data_source,
)

IST: Final[ZoneInfo] = ZoneInfo("Asia/Kolkata")
BENCHMARK_TICKER: Final[str] = "NIFTYBEES.NS"
KNOWN_ETFS: Final[frozenset[str]] = frozenset(
    {
        "SILVERBEES.NS",
        "GOLDBEES.NS",
        "NIFTYBEES.NS",
        "BANKBEES.NS",
        "ITBEES.NS",
        "LIQUIDBEES.NS",
    }
)
PAGES: Final[list[str]] = ["Overview", "Screener", "Charts", "Portfolio", "System"]

THEMES: Final[dict[str, dict[str, str]]] = {
    "dark": {
        "bg": "#0B0E11",
        "surface": "#131720",
        "surface_alt": "#1A202C",
        "border": "#232A36",
        "border_strong": "#475569",
        "text": "#E6EAF0",
        "muted": "#8B95A5",
        "accent": "#3B82F6",
        "pos": "#26A69A",
        "neg": "#EF5350",
        "warn": "#D99A26",
        "grid": "#1F2633",
        "plotly_template": "plotly_dark",
    },
    "light": {
        "bg": "#F7F8FA",
        "surface": "#FFFFFF",
        "surface_alt": "#EEF1F6",
        "border": "#D8DEE8",
        "border_strong": "#94A3B8",
        "text": "#111827",
        "muted": "#5C6675",
        "accent": "#1D4ED8",
        "pos": "#0F766E",
        "neg": "#C0392B",
        "warn": "#B45309",
        "grid": "#E7EBF0",
        "plotly_template": "plotly_white",
    },
}

st.set_page_config(
    page_title="The Market Oracle",
    layout="wide",
    initial_sidebar_state="collapsed",
)


# ==========================================
# 1. SECRETS, ENGINE & HELPERS
# ==========================================
def _sync_streamlit_secrets() -> None:
    """Bridges st.secrets into NEON_* env vars; safely no-ops without secrets.toml."""
    try:
        secrets = dict(st.secrets)
    except Exception:
        return

    for key in ("NEON_HOST", "NEON_USER", "NEON_PASSWORD", "NEON_DB", "NEON_PORT"):
        if key not in os.environ and key in secrets:
            os.environ[key] = str(secrets[key])

    legacy_map = {
        "NEON_HOST": "DB_HOST",
        "NEON_PORT": "DB_PORT",
        "NEON_USER": "DB_USER",
        "NEON_PASSWORD": "DB_PASS",
    }
    for new_key, old_key in legacy_map.items():
        if new_key not in os.environ and old_key in secrets:
            os.environ[new_key] = str(secrets[old_key])

    if ("NEON_HOST" not in os.environ or "NEON_PASSWORD" not in os.environ) and (
        "DATABASE_URL" in secrets
    ):
        parsed = urlparse(str(secrets["DATABASE_URL"]))
        if parsed.hostname and "NEON_HOST" not in os.environ:
            os.environ["NEON_HOST"] = parsed.hostname
        if parsed.username and "NEON_USER" not in os.environ:
            os.environ["NEON_USER"] = parsed.username
        if parsed.password and "NEON_PASSWORD" not in os.environ:
            os.environ["NEON_PASSWORD"] = parsed.password
        if parsed.port and "NEON_PORT" not in os.environ:
            os.environ["NEON_PORT"] = str(parsed.port)
        db_name = parsed.path.lstrip("/")
        if db_name and "NEON_DB" not in os.environ:
            os.environ["NEON_DB"] = db_name


def _get_admin_passcode() -> str:
    """Reads optional ADMIN_PASSCODE from env or st.secrets."""
    env_val = os.environ.get("ADMIN_PASSCODE", "").strip()
    if env_val:
        return env_val
    try:
        return str(st.secrets.get("ADMIN_PASSCODE", "")).strip()
    except Exception:
        return ""


@st.cache_resource
def get_db_engine():
    _sync_streamlit_secrets()
    return get_engine(driver="psycopg2")


def run_query(sql_str: str, params: dict[str, Any] | None = None) -> pd.DataFrame:
    with get_db_engine().connect() as conn:
        return pd.read_sql(text(sql_str), conn, params=params or {})


def upsert_system_config(key_name: str, key_value: str) -> None:
    sql = text("""
        INSERT INTO ops.system_config (key_name, key_value, updated_at)
        VALUES (:k, :v, NOW())
        ON CONFLICT (key_name) DO UPDATE SET
            key_value  = EXCLUDED.key_value,
            updated_at = NOW()
    """)
    with get_db_engine().begin() as conn:
        conn.execute(sql, {"k": key_name, "v": key_value})


def _safe_float(val: Any, default: float = 0.0) -> float:
    if val is None or pd.isna(val):
        return default
    return float(val)


def _format_inr(amount: float) -> str:
    sign = "-" if amount < 0 else ""
    return f"{sign}₹{abs(amount):,.2f}"


def _section_label(label: str) -> None:
    st.markdown(
        f'<div class="oracle-section-label">{label}</div>',
        unsafe_allow_html=True,
    )


def _market_status_ist() -> tuple[str, str]:
    now_ist = datetime.datetime.now(IST)
    if now_ist.weekday() >= 5:
        return "NSE CLOSED", "Weekend"
    hour_dec = now_ist.hour + (now_ist.minute / 60.0)
    if 9.25 <= hour_dec <= 15.50:
        return "NSE OPEN", "Live session"
    return "NSE CLOSED", "After hours"


def _is_etf(ticker: str) -> bool:
    return ticker in KNOWN_ETFS or ticker.endswith("BEES.NS")


def _parse_dq_warnings(raw: Any) -> list[dict[str, Any]]:
    if raw is None or (isinstance(raw, float) and pd.isna(raw)):
        return []
    if isinstance(raw, list):
        return [item for item in raw if isinstance(item, dict)]
    if isinstance(raw, str):
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, list):
                return [item for item in parsed if isinstance(item, dict)]
        except Exception:
            return []
    return []


def _inject_theme_css(palette: dict[str, str]) -> None:
    css = f"""
    <style>
    :root,
    [data-testid="stAppViewContainer"] {{
        --bg: {palette["bg"]};
        --surface: {palette["surface"]};
        --surface-alt: {palette["surface_alt"]};
        --border: {palette["border"]};
        --border-strong: {palette["border_strong"]};
        --text: {palette["text"]};
        --muted: {palette["muted"]};
        --accent: {palette["accent"]};
        --pos: {palette["pos"]};
        --neg: {palette["neg"]};
        --warn: {palette["warn"]};
        --st-background-color: {palette["bg"]};
        --st-secondary-background-color: {palette["surface"]};
        --st-text-color: {palette["text"]};
        --st-border-color: {palette["border"]};
        --st-primary-color: {palette["accent"]};
        --st-gray-background-color: {palette["surface_alt"]};
        --st-gray-text-color: {palette["muted"]};
    }}
    html, body, .stApp, [data-testid="stAppViewContainer"], [data-testid="stMain"] {{
        background-color: var(--bg) !important;
        color: var(--text) !important;
        font-variant-numeric: tabular-nums;
    }}
    header[data-testid="stHeader"],
    [data-testid="stHeader"] {{
        background-color: transparent !important;
        background: transparent !important;
    }}
    [data-testid="stSidebar"] {{
        display: none;
    }}
    [data-testid="stMainBlockContainer"] {{
        padding-top: 3.25rem !important;
        padding-bottom: 2.5rem;
        max-width: 1440px;
    }}
    [data-testid="stMain"] h1,
    [data-testid="stMain"] h2,
    [data-testid="stMain"] h3,
    [data-testid="stMain"] p,
    [data-testid="stMain"] label {{
        color: var(--text);
    }}
    [data-testid="stCaptionContainer"] p {{
        color: var(--muted) !important;
    }}
    /* Navbar & standard buttons */
    .st-key-oracle_nav,
    .st-key-oracle_nav > div,
    [data-testid="stSegmentedControl"],
    [data-testid="stButtonGroup"],
    [data-baseweb="button-group"] {{
        background-color: transparent !important;
        border-color: transparent !important;
    }}
    .st-key-oracle_nav button,
    .st-key-oracle_refresh button,
    [data-testid="stButtonGroup"] button,
    [data-baseweb="button-group"] button,
    button[data-testid^="stBaseButton-"],
    button[data-testid="stNumberInputStepDown"],
    button[data-testid="stNumberInputStepUp"] {{
        background-color: var(--surface) !important;
        color: var(--text) !important;
        border: 1px solid var(--border) !important;
    }}
    .st-key-oracle_nav button:hover,
    .st-key-oracle_refresh button:hover,
    [data-testid="stButtonGroup"] button:hover,
    button[data-testid^="stBaseButton-"]:hover,
    button[data-testid="stNumberInputStepDown"]:hover,
    button[data-testid="stNumberInputStepUp"]:hover {{
        background-color: var(--surface-alt) !important;
        border-color: var(--accent) !important;
    }}
    .st-key-oracle_nav button *,
    .st-key-oracle_refresh button *,
    button[data-testid^="stBaseButton-"] *,
    button[data-testid="stNumberInputStepDown"] svg,
    button[data-testid="stNumberInputStepUp"] svg {{
        color: var(--text) !important;
        fill: var(--text) !important;
    }}
    /* Active nav pill / primary button */
    .st-key-oracle_nav button[aria-checked="true"],
    .st-key-oracle_nav button[aria-pressed="true"],
    .st-key-oracle_nav button[data-testid*="Active"],
    button[data-testid="stBaseButton-segmented_controlActive"],
    button[data-testid="stBaseButton-pillsActive"],
    button[data-testid="stBaseButton-primary"],
    [data-testid="stSegmentedControl"] button[aria-checked="true"],
    [data-testid="stButtonGroup"] button[aria-checked="true"],
    [data-testid="stButtonGroup"] button[aria-pressed="true"] {{
        background-color: var(--accent) !important;
        border-color: var(--accent) !important;
        color: #FFFFFF !important;
    }}
    .st-key-oracle_nav button[aria-checked="true"] *,
    .st-key-oracle_nav button[aria-pressed="true"] *,
    .st-key-oracle_nav button[data-testid*="Active"] *,
    button[data-testid="stBaseButton-segmented_controlActive"] *,
    button[data-testid="stBaseButton-pillsActive"] *,
    button[data-testid="stBaseButton-primary"] *,
    [data-testid="stSegmentedControl"] button[aria-checked="true"] *,
    [data-testid="stButtonGroup"] button[aria-checked="true"] *,
    [data-testid="stButtonGroup"] button[aria-pressed="true"] * {{
        color: #FFFFFF !important;
        fill: #FFFFFF !important;
    }}
    /* Keep top-right Streamlit toolbar transparent */
    header[data-testid="stHeader"] button,
    [data-testid="stToolbar"] button {{
        background-color: transparent !important;
        border-color: transparent !important;
        color: var(--muted) !important;
    }}
    header[data-testid="stHeader"] button *,
    [data-testid="stToolbar"] button * {{
        color: var(--muted) !important;
        fill: var(--muted) !important;
    }}
    /* Radio buttons (fixes solid black unselected dot) */
    [data-testid="stRadio"] label[data-baseweb="radio"] > div:first-child {{
        background-color: var(--surface) !important;
        border: 2px solid var(--border-strong) !important;
    }}
    [data-testid="stRadio"] label[data-baseweb="radio"] > div:first-child > div {{
        background-color: var(--surface) !important;
    }}
    [data-testid="stRadio"] label:has(input:checked) > div:first-child {{
        background-color: var(--accent) !important;
        border-color: var(--accent) !important;
    }}
    [data-testid="stRadio"] label:has(input:checked) > div:first-child > div {{
        background-color: #FFFFFF !important;
    }}
    /* Checkboxes (excludes st.toggle) */
    label[data-baseweb="checkbox"]:not(:has(input[role="switch"])) > span:first-of-type {{
        background-color: var(--surface) !important;
        border: 1.5px solid var(--border-strong) !important;
    }}
    label[data-baseweb="checkbox"]:has(input:checked):not(:has(input[role="switch"])) > span {{
        background-color: var(--accent) !important;
        border-color: var(--accent) !important;
    }}
    /* Toggle switch */
    label[data-baseweb="checkbox"]:has(input[role="switch"]) > div:first-of-type {{
        background-color: var(--border-strong) !important;
    }}
    label[data-baseweb="checkbox"]:has(input[role="switch"]:checked) > div:first-of-type {{
        background-color: var(--accent) !important;
    }}
    label[data-baseweb="checkbox"]:has(input[role="switch"]) > div:first-of-type > div {{
        background-color: #FFFFFF !important;
    }}
        /* Selectboxes, multiselects, text/number inputs & dropdown menus */
    .stSelectbox [data-baseweb="select"],
    .stSelectbox [data-baseweb="select"] div,
    [data-testid="stSelectbox"] [data-baseweb="select"],
    [data-testid="stSelectbox"] [data-baseweb="select"] div,
    [data-testid="stMultiSelect"] [data-baseweb="select"],
    [data-testid="stMultiSelect"] [data-baseweb="select"] div,
    [data-testid="stTextInput"] [data-baseweb="input"],
    [data-testid="stTextInput"] [data-baseweb="base-input"],
    [data-testid="stTextInput"] input,
    [data-testid="stNumberInput"] [data-baseweb="input"],
    [data-testid="stNumberInput"] [data-baseweb="base-input"],
    [data-testid="stNumberInput"] input,
    [data-baseweb="select"],
    [data-baseweb="select"] div,
    [data-baseweb="input"],
    [data-baseweb="input"] div,
    [data-baseweb="base-input"],
    [data-baseweb="base-input"] input {{
        background-color: var(--surface) !important;
        background: var(--surface) !important;
        color: var(--text) !important;
        -webkit-text-fill-color: var(--text) !important;
        box-shadow: none !important;
    }}
    [data-testid="stSelectbox"] [data-baseweb="select"],
    [data-testid="stMultiSelect"] [data-baseweb="select"],
    [data-testid="stTextInput"] [data-baseweb="input"],
    [data-testid="stNumberInput"] [data-baseweb="input"] {{
        border: 1px solid var(--border) !important;
        border-radius: 8px !important;
        overflow: hidden;
    }}
    [data-testid="stSelectbox"] [data-baseweb="select"] div,
    [data-testid="stMultiSelect"] [data-baseweb="select"] div,
    [data-baseweb="base-input"] {{
        border: none !important;
    }}
    [data-baseweb="select"] span,
    [data-baseweb="select"] input {{
        background-color: transparent !important;
        color: var(--text) !important;
        -webkit-text-fill-color: var(--text) !important;
    }}
    [data-baseweb="base-input"] input::placeholder,
    [data-baseweb="select"] input::placeholder {{
        color: var(--muted) !important;
        -webkit-text-fill-color: var(--muted) !important;
        opacity: 1 !important;
    }}
    [data-baseweb="select"] svg,
    [data-baseweb="input"] svg {{
        fill: var(--muted) !important;
        color: var(--muted) !important;
    }}
    [data-baseweb="popover"],
    [data-baseweb="popover"] div,
    [data-baseweb="menu"],
    [data-testid="stSelectboxVirtualDropdown"],
    [data-testid="stSelectboxVirtualDropdown"] li,
    [data-testid="stSelectboxVirtualDropdown"] div,
    ul[role="listbox"],
    ul[role="listbox"] li,
    [role="option"] {{
        background-color: var(--surface) !important;
        color: var(--text) !important;
    }}
    [data-baseweb="popover"] {{
        border: 1px solid var(--border) !important;
        border-radius: 8px !important;
    }}
    [data-testid="stSelectboxVirtualDropdown"] li *,
    [data-baseweb="menu"] li *,
    ul[role="listbox"] li *,
    [role="option"] * {{
        color: var(--text) !important;
    }}
    [data-testid="stSelectboxVirtualDropdown"] li:hover,
    [data-baseweb="menu"] li:hover,
    ul[role="listbox"] li:hover,
    [role="option"]:hover,
    [role="option"][aria-selected="true"] {{
        background-color: var(--surface-alt) !important;
    }}
    [data-baseweb="tag"] {{
        background-color: var(--surface-alt) !important;
        border: 1px solid var(--border) !important;
        color: var(--text) !important;
    }}
    [data-baseweb="tag"] span,
    [data-baseweb="tag"] svg {{
        color: var(--text) !important;
        fill: var(--muted) !important;
    }}
    /* Sub-tabs */
    [data-testid="stTabs"] button[role="tab"] {{
        background-color: transparent !important;
        border: none !important;
        color: var(--muted) !important;
    }}
    [data-testid="stTabs"] button[role="tab"] * {{
        color: var(--muted) !important;
    }}
    [data-testid="stTabs"] button[role="tab"][aria-selected="true"],
    [data-testid="stTabs"] button[role="tab"][aria-selected="true"] * {{
        color: var(--accent) !important;
    }}
    /* Metrics & Metric Delta badges */
    [data-testid="stMetric"] {{
        background-color: var(--surface) !important;
        border: 1px solid var(--border) !important;
        border-radius: 10px;
        padding: 14px 16px;
    }}
    [data-testid="stMetricLabel"] p {{
        color: var(--muted) !important;
        font-size: 0.78rem !important;
        font-weight: 500;
        letter-spacing: 0.02em;
        text-transform: uppercase;
    }}
    [data-testid="stMetricValue"] {{
        color: var(--text) !important;
        font-size: 1.35rem !important;
        font-weight: 600;
        font-variant-numeric: tabular-nums;
    }}
    [data-testid="stMetricDelta"] {{
        background-color: var(--surface-alt) !important;
        border: 1px solid var(--border) !important;
        border-radius: 6px !important;
        padding: 2px 8px !important;
        width: fit-content !important;
        color: var(--muted) !important;
    }}
    [data-testid="stMetricDelta"] > div {{
        background-color: transparent !important;
        color: var(--muted) !important;
    }}
    [data-testid="stMetricDelta"] svg {{
        fill: currentColor !important;
        color: var(--muted) !important;
    }}
    /* Expanders, Alerts, Code & JSON */
    [data-testid="stExpander"],
    [data-testid="stExpander"] summary,
    [data-testid="stExpander"] details {{
        background-color: var(--surface) !important;
        border-color: var(--border) !important;
        border-radius: 10px;
        color: var(--text) !important;
    }}
    [data-testid="stAlert"],
    [data-testid="stAlert"] > div,
    [data-testid="stCode"],
    [data-testid="stJson"] {{
        background-color: var(--surface) !important;
        border: 1px solid var(--border) !important;
        border-radius: 8px;
        color: var(--text) !important;
    }}
    [data-testid="stAlert"] > div {{
        border: none !important;
    }}
    [data-testid="stAlert"] p {{
        color: var(--text) !important;
    }}
    .oracle-title {{
        font-size: 1.45rem;
        font-weight: 650;
        letter-spacing: -0.02em;
        color: var(--text);
        margin: 0;
        line-height: 1.2;
    }}
    .oracle-subtitle {{
        font-size: 0.82rem;
        color: var(--muted);
        margin: 2px 0 0 0;
    }}
    .oracle-status-row {{
        display: flex;
        flex-wrap: wrap;
        gap: 8px;
        justify-content: flex-end;
        align-items: center;
        margin-top: 4px;
    }}
    .oracle-pill {{
        display: inline-flex;
        align-items: center;
        gap: 6px;
        padding: 4px 10px;
        border-radius: 999px;
        background-color: var(--surface);
        border: 1px solid var(--border);
        color: var(--muted);
        font-size: 0.74rem;
        font-weight: 500;
        white-space: nowrap;
    }}
    .oracle-pill strong {{
        color: var(--text);
        font-weight: 600;
    }}
    .dot-pos {{
        width: 7px; height: 7px; border-radius: 50%;
        background-color: var(--pos); display: inline-block;
    }}
    .dot-warn {{
        width: 7px; height: 7px; border-radius: 50%;
        background-color: var(--warn); display: inline-block;
    }}
    .dot-muted {{
        width: 7px; height: 7px; border-radius: 50%;
        background-color: var(--muted); display: inline-block;
    }}
    .oracle-strip-grid {{
        display: grid;
        grid-template-columns: repeat(6, minmax(0, 1fr));
        gap: 10px;
        margin: 0.5rem 0 1rem 0;
    }}
    .oracle-ticker-card {{
        background-color: var(--surface);
        border: 1px solid var(--border);
        border-radius: 8px;
        padding: 10px 12px;
    }}
    .oracle-ticker-name {{
        font-size: 0.70rem;
        color: var(--muted);
        text-transform: uppercase;
        letter-spacing: 0.04em;
    }}
    .oracle-ticker-val {{
        font-size: 0.98rem;
        font-weight: 600;
        color: var(--text);
        margin-top: 2px;
        font-variant-numeric: tabular-nums;
    }}
    .oracle-ticker-delta-pos {{
        font-size: 0.74rem; font-weight: 600; color: var(--pos);
    }}
    .oracle-ticker-delta-neg {{
        font-size: 0.74rem; font-weight: 600; color: var(--neg);
    }}
    .oracle-ticker-delta-flat {{
        font-size: 0.74rem; font-weight: 500; color: var(--muted);
    }}
    .oracle-section-label {{
        font-size: 0.78rem;
        font-weight: 600;
        text-transform: uppercase;
        letter-spacing: 0.06em;
        color: var(--muted);
        margin: 0.6rem 0 0.4rem 0;
    }}
    .oracle-divider {{
        border: none;
        border-top: 1px solid var(--border);
        margin: 0.9rem 0 1.1rem 0;
    }}
    .oracle-arch-row {{
        display: grid;
        grid-template-columns: repeat(4, minmax(0, 1fr));
        gap: 10px;
        margin: 0.4rem 0 1rem 0;
    }}
    .oracle-arch-card {{
        background-color: var(--surface);
        border: 1px solid var(--border);
        border-radius: 8px;
        padding: 12px 14px;
    }}
    .oracle-arch-step {{
        font-size: 0.68rem;
        color: var(--accent);
        text-transform: uppercase;
        letter-spacing: 0.06em;
        font-weight: 600;
    }}
    .oracle-arch-title {{
        font-size: 0.92rem;
        font-weight: 600;
        color: var(--text);
        margin-top: 2px;
    }}
    .oracle-arch-desc {{
        font-size: 0.76rem;
        color: var(--muted);
        margin-top: 3px;
        line-height: 1.35;
    }}
    .oracle-score-strip {{
        display: flex;
        flex-wrap: wrap;
        gap: 8px;
        margin: 0.4rem 0 0.8rem 0;
    }}
    @media (max-width: 900px) {{
        .oracle-strip-grid, .oracle-arch-row {{
            grid-template-columns: repeat(2, minmax(0, 1fr));
        }}
        .oracle-status-row {{
            justify-content: flex-start;
        }}
    }}
    </style>
    """
    if hasattr(st, "html"):
        st.html(css)
    else:
        st.markdown(css, unsafe_allow_html=True)




# ==========================================
# 2. DB DIAGNOSTIC & CACHED DATA LOADERS
# ==========================================
@st.cache_data(ttl=60, show_spinner=False)
def check_db_status() -> dict[str, Any]:
    """Distinguishes connection errors, missing v2 schemas, and unhydrated Gold marts."""
    try:
        meta = run_query("""
            SELECT
                current_database() AS db_name,
                to_regclass('gold.gold_screener_latest') IS NOT NULL AS has_screener,
                to_regclass('gold.gold_intraday_radar') IS NOT NULL AS has_radar,
                to_regclass('ops.pipeline_runs') IS NOT NULL AS has_ops
        """)
        row = meta.iloc[0]
        has_screener = bool(row["has_screener"])
        has_radar = bool(row["has_radar"])
        has_ops = bool(row["has_ops"])
        if not (has_screener and has_radar and has_ops):
            missing = [
                name
                for name, ok in (
                    ("gold.gold_screener_latest", has_screener),
                    ("gold.gold_intraday_radar", has_radar),
                    ("ops.pipeline_runs", has_ops),
                )
                if not ok
            ]
            return {
                "state": "missing_schema",
                "db_name": str(row["db_name"]),
                "detail": f"Missing v2 tables/marts: {', '.join(missing)}",
            }

        counts = run_query("""
            SELECT
                (SELECT COUNT(*) FROM gold.gold_screener_latest) AS screener_rows,
                (SELECT COUNT(*) FROM gold.gold_intraday_radar) AS radar_rows
        """)
        s_rows = int(counts.iloc[0]["screener_rows"])
        r_rows = int(counts.iloc[0]["radar_rows"])
        if s_rows == 0 and r_rows == 0:
            return {
                "state": "empty",
                "db_name": str(row["db_name"]),
                "detail": "v2 schemas exist, but Gold marts currently have 0 rows.",
            }
        return {"state": "ok", "db_name": str(row["db_name"]), "detail": ""}
    except Exception as exc:
        msg = str(exc).splitlines()[0][:220]
        return {
            "state": "error",
            "db_name": "",
            "detail": f"{type(exc).__name__}: {msg}",
        }


@st.cache_data(ttl=300, show_spinner=False)
def fetch_masthead_meta() -> tuple[str, int]:
    """Lightweight 1-row query for the header status strip."""
    try:
        df = run_query("""
            SELECT
                (SELECT MAX(data_as_of_ts) FROM gold.gold_screener_latest) AS last_ts,
                COALESCE(
                    (
                        SELECT macro_toxicity_penalty
                        FROM gold.market_breadth_history
                        ORDER BY snapshot_ts DESC
                        LIMIT 1
                    ),
                    0
                ) AS macro_toxicity_penalty
        """)
        if df.empty:
            return "Awaiting data", 0
        row = df.iloc[0]
        last_ts = pd.to_datetime(row["last_ts"], utc=True, errors="coerce")
        ts_str = (
            last_ts.tz_convert(IST).strftime("%d %b, %I:%M %p IST")
            if pd.notna(last_ts)
            else "Awaiting data"
        )
        return ts_str, int(_safe_float(row["macro_toxicity_penalty"], 0))
    except Exception:
        return "Awaiting data", 0


@st.cache_data(ttl=600, show_spinner=False)
def fetch_screener_df() -> pd.DataFrame:
    try:
        return load_screener_latest(get_db_engine())
    except Exception:
        return pd.DataFrame()


@st.cache_data(ttl=300, show_spinner=False)
def fetch_radar_df() -> pd.DataFrame:
    try:
        return load_intraday_radar(get_db_engine())
    except Exception:
        return pd.DataFrame()


@st.cache_data(ttl=300, show_spinner=False)
def fetch_portfolio_df() -> pd.DataFrame:
    try:
        return load_active_portfolio(get_db_engine())
    except Exception:
        return pd.DataFrame()


@st.cache_data(ttl=600, show_spinner=False)
def fetch_pnl_curve_df() -> pd.DataFrame:
    try:
        return load_daily_pnl_curve(get_db_engine())
    except Exception:
        return pd.DataFrame()


@st.cache_data(ttl=600, show_spinner=False)
def fetch_closed_trades_df(limit: int = 500) -> pd.DataFrame:
    try:
        return load_closed_trade_history(get_db_engine(), limit=limit)
    except Exception:
        return pd.DataFrame()


@st.cache_data(ttl=600, show_spinner=False)
def fetch_breadth_df(days: int = 30) -> pd.DataFrame:
    try:
        return load_market_breadth_history(get_db_engine(), days=days)
    except Exception:
        return pd.DataFrame()


@st.cache_data(ttl=300, show_spinner=False)
def fetch_pipeline_health_df(limit: int = 40) -> pd.DataFrame:
    try:
        return load_pipeline_health(get_db_engine(), limit=limit)
    except Exception:
        return pd.DataFrame()


@st.cache_data(ttl=600, show_spinner=False)
def fetch_system_config_map() -> dict[str, str]:
    try:
        df = run_query("SELECT key_name, key_value FROM ops.system_config")
        if df.empty:
            return {}
        return {str(r["key_name"]): str(r["key_value"]) for _, r in df.iterrows()}
    except Exception:
        return {}


@st.cache_data(ttl=300, show_spinner=False)
def fetch_today_orders_df() -> pd.DataFrame:
    try:
        return run_query("""
            SELECT
                trade_id,
                ticker,
                strategy_timeframe,
                entry_ts,
                exit_ts,
                entry_signal,
                exit_signal,
                entry_price,
                exit_price,
                quantity,
                allocated_capital,
                net_realized_pnl,
                pnl_percentage,
                status,
                outcome
            FROM gold.trade_ledger
            WHERE DATE(entry_ts AT TIME ZONE 'Asia/Kolkata') =
                  DATE(NOW() AT TIME ZONE 'Asia/Kolkata')
               OR DATE(exit_ts AT TIME ZONE 'Asia/Kolkata') =
                  DATE(NOW() AT TIME ZONE 'Asia/Kolkata')
            ORDER BY COALESCE(exit_ts, entry_ts) DESC
        """)
    except Exception:
        return pd.DataFrame()


@st.cache_data(ttl=300, show_spinner=False)
def fetch_ohlc_silver_history(ticker: str, timeframe: str) -> pd.DataFrame:
    """Joins Bronze OHLC bars with Silver indicators for chart drilldowns."""
    try:
        if timeframe == "1d":
            sql = """
                SELECT
                    b.candle_ts AS datetime,
                    b.open, b.high, b.low, b.close, b.volume,
                    NULL::double precision AS vwap,
                    s.macd_black, s.macd_red, s.rsi_2,
                    s.stochrsi_k, s.stochrsi_d, s.rsi_14,
                    s.nvi_black, s.nvi_red
                FROM bronze.raw_ohlcv b
                LEFT JOIN silver.indicators_1d s
                    ON b.ticker = s.ticker AND b.candle_ts = s.candle_ts
                WHERE b.ticker = :ticker AND b.timeframe = '1d'
                ORDER BY b.candle_ts DESC
                LIMIT 260
            """
            df = run_query(sql, {"ticker": ticker})
        else:
            row_limit = 600 if timeframe == "1h" else 260
            sql = """
                SELECT
                    b.candle_ts AS datetime,
                    b.open, b.high, b.low, b.close, b.volume,
                    s.vwap,
                    s.macd_black, s.macd_red, s.rsi_2,
                    s.stochrsi_k, s.stochrsi_d, s.rsi_14,
                    NULL::double precision AS nvi_black,
                    NULL::double precision AS nvi_red
                FROM bronze.raw_ohlcv b
                LEFT JOIN silver.indicators_15m s
                    ON b.ticker = s.ticker AND b.candle_ts = s.candle_ts
                WHERE b.ticker = :ticker AND b.timeframe = '15m'
                ORDER BY b.candle_ts DESC
                LIMIT :limit
            """
            df = run_query(sql, {"ticker": ticker, "limit": row_limit})

        if df.empty:
            return df

        num_cols = [
            "open",
            "high",
            "low",
            "close",
            "volume",
            "vwap",
            "macd_black",
            "macd_red",
            "rsi_2",
            "stochrsi_k",
            "stochrsi_d",
            "rsi_14",
            "nvi_black",
            "nvi_red",
        ]
        for col in num_cols:
            if col in df.columns:
                df[col] = pd.to_numeric(df[col], errors="coerce")

        df["datetime"] = (
            pd.to_datetime(df["datetime"], utc=True)
            .dt.tz_convert(IST)
            .dt.tz_localize(None)
        )
        df = df.sort_values("datetime", ascending=True)

        if timeframe == "1h":
            df = (
                df.set_index("datetime")
                .resample("1h", offset="15min")
                .agg(
                    {
                        "open": "first",
                        "high": "max",
                        "low": "min",
                        "close": "last",
                        "volume": "sum",
                        "vwap": "last",
                        "macd_black": "last",
                        "macd_red": "last",
                        "rsi_2": "last",
                        "stochrsi_k": "last",
                        "stochrsi_d": "last",
                        "rsi_14": "last",
                        "nvi_black": "last",
                        "nvi_red": "last",
                    }
                )
                .dropna(subset=["close"])
                .reset_index()
            )
        return df.reset_index(drop=True)
    except Exception:
        return pd.DataFrame()


@st.cache_data(ttl=600, show_spinner=False)
def fetch_global_macro_pulse() -> dict[str, dict[str, float | None]]:
    """Fetches Indian & global benchmarks via batched yfinance with HTTP JSON fallback."""
    symbols = {
        "NIFTY 50": "^NSEI",
        "SENSEX": "^BSESN",
        "S&P 500": "^GSPC",
        "USD / INR": "INR=X",
        "WTI Crude": "CL=F",
        "Bitcoin": "BTC-USD",
    }
    results: dict[str, dict[str, float | None]] = {}

    try:
        import yfinance as yf

        data = yf.download(
            tickers=list(symbols.values()),
            period="5d",
            interval="1d",
            group_by="ticker",
            auto_adjust=False,
            progress=False,
            threads=False,
        )
        if data is not None and not data.empty:
            for label, sym in symbols.items():
                try:
                    sub = data[sym] if isinstance(data.columns, pd.MultiIndex) else data
                    closes = pd.to_numeric(sub["Close"], errors="coerce").dropna()
                    if len(closes) >= 2:
                        prev = float(closes.iloc[-2])
                        curr = float(closes.iloc[-1])
                        delta = ((curr - prev) / prev * 100.0) if prev else 0.0
                        results[label] = {"value": curr, "delta": delta}
                    elif len(closes) == 1:
                        results[label] = {"value": float(closes.iloc[-1]), "delta": 0.0}
                except Exception:
                    continue
    except Exception:
        pass

    missing = {lbl: sym for lbl, sym in symbols.items() if lbl not in results}
    if missing:
        import urllib.request
        from urllib.parse import quote

        headers = {"User-Agent": "Mozilla/5.0"}
        for label, sym in missing.items():
            try:
                url = (
                    "https://query1.finance.yahoo.com/v8/finance/chart/"
                    f"{quote(sym)}?range=5d&interval=1d"
                )
                req = urllib.request.Request(url, headers=headers)
                with urllib.request.urlopen(req, timeout=5) as resp:
                    payload = json.loads(resp.read().decode("utf-8"))
                meta = payload["chart"]["result"][0]["meta"]
                curr = meta.get("regularMarketPrice")
                prev = meta.get("chartPreviousClose") or meta.get("previousClose")
                if curr is not None:
                    curr_f = float(curr)
                    prev_f = float(prev) if prev else curr_f
                    delta = ((curr_f - prev_f) / prev_f * 100.0) if prev_f else 0.0
                    results[label] = {"value": curr_f, "delta": delta}
            except Exception:
                continue

    return {label: results.get(label, {"value": None, "delta": None}) for label in symbols}



def compute_wallet_summary(
    cfg_map: dict[str, str],
    closed_df: pd.DataFrame,
    portfolio_df: pd.DataFrame,
    scope: str = "all",
) -> dict[str, float]:
    seed_1d = _safe_float(cfg_map.get("STARTING_MACRO_CAPITAL"), 100000.0)
    seed_15m = _safe_float(cfg_map.get("STARTING_INTRADAY_CAPITAL"), 50000.0)

    if scope == "1d":
        seed = seed_1d
        tfs = ("1d",)
    elif scope == "15m":
        seed = seed_15m
        tfs = ("15m",)
    else:
        seed = seed_1d + seed_15m
        tfs = ("1d", "15m")

    realized = 0.0
    if not closed_df.empty and "strategy_timeframe" in closed_df.columns:
        sub_c = closed_df[closed_df["strategy_timeframe"].isin(tfs)]
        realized = _safe_float(pd.to_numeric(sub_c["net_realized_pnl"], errors="coerce").sum())

    invested = 0.0
    unrealized = 0.0
    open_count = 0
    if not portfolio_df.empty and "strategy_timeframe" in portfolio_df.columns:
        sub_p = portfolio_df[portfolio_df["strategy_timeframe"].isin(tfs)]
        open_count = len(sub_p)
        invested = _safe_float(pd.to_numeric(sub_p["allocated_capital"], errors="coerce").sum())
        unrealized = _safe_float(pd.to_numeric(sub_p["unrealized_pnl"], errors="coerce").sum())

    equity = seed + realized + unrealized
    cash = (seed + realized) - invested
    ret_pct = ((equity - seed) / seed * 100.0) if seed > 0 else 0.0
    return {
        "seed": seed,
        "realized": realized,
        "invested": invested,
        "unrealized": unrealized,
        "equity": equity,
        "cash": cash,
        "ret_pct": ret_pct,
        "open_count": float(open_count),
    }


def _apply_plotly_theme(fig: go.Figure, palette: dict[str, str], height: int = 320) -> go.Figure:
    fig.update_layout(
        template=palette["plotly_template"],
        height=height,
        paper_bgcolor="rgba(0,0,0,0)",
        plot_bgcolor="rgba(0,0,0,0)",
        font=dict(color=palette["text"], size=12),
        margin=dict(l=8, r=12, t=28, b=8),
        hoverlabel=dict(bgcolor=palette["surface"], font_color=palette["text"]),
        legend=dict(orientation="h", yanchor="bottom", y=1.02, xanchor="right", x=1.0),
    )
    fig.update_xaxes(gridcolor=palette["grid"], zerolinecolor=palette["border"])
    fig.update_yaxes(gridcolor=palette["grid"], zerolinecolor=palette["border"])
    return fig


def _render_macro_strip(macro_data: dict[str, dict[str, float | None]]) -> None:
    if not macro_data:
        return
    cards: list[str] = []
    inverse_assets = {"USD / INR", "WTI Crude"}
    for label, stats in macro_data.items():
        val = stats.get("value")
        delta = stats.get("delta")
        if val is None or delta is None:
            cards.append(
                f'<div class="oracle-ticker-card">'
                f'<div class="oracle-ticker-name">{label}</div>'
                f'<div class="oracle-ticker-val">—</div>'
                f'<div class="oracle-ticker-delta-flat">Unavailable</div>'
                f"</div>"
            )
            continue
        is_inv = label in inverse_assets
        if abs(delta) < 0.005:
            d_cls = "oracle-ticker-delta-flat"
        elif (delta > 0 and not is_inv) or (delta < 0 and is_inv):
            d_cls = "oracle-ticker-delta-pos"
        else:
            d_cls = "oracle-ticker-delta-neg"
        sign = "+" if delta > 0 else ""
        cards.append(
            f'<div class="oracle-ticker-card">'
            f'<div class="oracle-ticker-name">{label}</div>'
            f'<div class="oracle-ticker-val">{val:,.2f}</div>'
            f'<div class="{d_cls}">{sign}{delta:.2f}%</div>'
            f"</div>"
        )
    st.markdown(f'<div class="oracle-strip-grid">{"".join(cards)}</div>', unsafe_allow_html=True)


# ==========================================
# 3. THEME TOGGLE, MASTHEAD & TOP NAVBAR
# ==========================================
if "light_mode" not in st.session_state:
    st.session_state["light_mode"] = False
if "active_page" not in st.session_state:
    st.session_state["active_page"] = "Overview"

active_palette = THEMES["light"] if st.session_state["light_mode"] else THEMES["dark"]
_inject_theme_css(active_palette)

db_status = check_db_status()
last_ts_str, macro_penalty = (
    fetch_masthead_meta() if db_status["state"] == "ok" else ("Awaiting data", 0)
)

mkt_label, _ = _market_status_ist()
mkt_dot = "dot-pos" if mkt_label == "NSE OPEN" else "dot-muted"
pen_dot = "dot-warn" if macro_penalty >= 20 else "dot-pos"

head_left, head_right, head_toggle = st.columns([4.2, 4.8, 1.3], vertical_alignment="center")
with head_left:
    st.markdown(
        '<div class="oracle-title">The Market Oracle</div>'
        '<div class="oracle-subtitle">'
        "NSE Quantitative Equity & Intraday Lakehouse (Bronze / Silver / Gold)"
        "</div>",
        unsafe_allow_html=True,
    )
with head_right:
    st.markdown(
        '<div class="oracle-status-row">'
        f'<span class="oracle-pill"><span class="{mkt_dot}"></span>'
        f"<strong>{mkt_label}</strong></span>"
        f'<span class="oracle-pill">Data: <strong>{last_ts_str}</strong></span>'
        f'<span class="oracle-pill"><span class="{pen_dot}"></span>'
        f"Macro Shield: <strong>-{macro_penalty} pts</strong></span>"
        "</div>",
        unsafe_allow_html=True,
    )
with head_toggle:
    st.toggle("Light mode", key="light_mode")

nav_left, nav_right = st.columns([8.5, 1.5], vertical_alignment="center")
with nav_left:
    if hasattr(st, "segmented_control"):
        picked = st.segmented_control(
            "Navigation",
            options=PAGES,
            default=st.session_state["active_page"],
            label_visibility="collapsed",
        )
        if picked is not None:
            st.session_state["active_page"] = picked
    else:
        st.session_state["active_page"] = st.radio(
            "Navigation",
            options=PAGES,
            index=PAGES.index(st.session_state["active_page"]),
            horizontal=True,
            label_visibility="collapsed",
        )
with nav_right:
    if st.button("Refresh data", use_container_width=True):
        st.cache_data.clear()
        st.rerun()

st.markdown('<hr class="oracle-divider">', unsafe_allow_html=True)

if db_status["state"] == "error":
    st.error(
        f"Database connection error — {db_status['detail']}. "
        "Verify NEON_HOST, NEON_USER, NEON_PASSWORD, NEON_DB in Streamlit Secrets."
    )
elif db_status["state"] == "missing_schema":
    st.warning(
        f"Connected to `{db_status['db_name']}`, but v2 tables are not initialized "
        f"({db_status['detail']}). Run `sql/00`–`sql/04` and `dbt run` against this Neon branch."
    )
elif db_status["state"] == "empty":
    st.info(
        f"Connected to `{db_status['db_name']}` — v2 schemas exist with 0 rows. "
        "Trigger the EOD Lakehouse DAG and Intraday Pipeline to populate Gold marts."
    )

page = st.session_state["active_page"]


# ==========================================
# 4. PAGE: OVERVIEW
# ==========================================
if page == "Overview":
    screener_df = fetch_screener_df()
    radar_df = fetch_radar_df()
    portfolio_df = fetch_portfolio_df()
    breadth_df = fetch_breadth_df(days=30)
    closed_df = fetch_closed_trades_df(limit=500)
    cfg_map = fetch_system_config_map()

    _render_macro_strip(fetch_global_macro_pulse())

    combined = compute_wallet_summary(cfg_map, closed_df, portfolio_df, scope="all")
    total_closed = len(closed_df)
    if total_closed > 0:
        pnl_vals = pd.to_numeric(closed_df["net_realized_pnl"], errors="coerce").fillna(0.0)
        win_rate = float((pnl_vals > 0).mean() * 100.0)
        avg_ret = float(pd.to_numeric(closed_df["pnl_percentage"], errors="coerce").mean() or 0.0)
        win_value = f"{win_rate:.1f}%"
        win_delta = f"{total_closed} closed · avg {avg_ret:.2f}%"
    else:
        win_value = "—"
        win_delta = "Forward-testing active"

    if not breadth_df.empty:
        bull_pct = _safe_float(breadth_df["elite_bullish_percentage"].iloc[-1])
        elite_bulls = int(_safe_float(breadth_df["elite_bulls"].iloc[-1]))
        breadth_val = f"{bull_pct:.1f}%"
        breadth_delta = f"{elite_bulls} elite bulls"
    else:
        breadth_val = "—"
        breadth_delta = "Awaiting breadth snapshot"

    k1, k2, k3, k4 = st.columns(4)
    k1.metric(
        "Combined Equity",
        _format_inr(combined["equity"]),
        f"{combined['ret_pct']:+.2f}% vs seed",
    )
    k2.metric("Closed Win Rate", win_value, win_delta, delta_color="off")
    k3.metric(
        "Open Exposure",
        _format_inr(combined["invested"]),
        f"{int(combined['open_count'])} open · unrealised {_format_inr(combined['unrealized'])}",
        delta_color="normal" if combined["unrealized"] >= 0 else "inverse",
    )
    k4.metric("Elite Bullish Breadth", breadth_val, breadth_delta, delta_color="off")

    chart_col, breadth_col = st.columns([1.45, 1.0])
    with chart_col:
        _section_label("Cumulative Return Curve")
        pnl_curve_df = fetch_pnl_curve_df()
        if not pnl_curve_df.empty:
            curve = pnl_curve_df.copy()
            curve["return_pct"] = (
                pd.to_numeric(curve["cumulative_realized_pnl"], errors="coerce")
                / pd.to_numeric(curve["starting_capital"], errors="coerce").replace(0, pd.NA)
                * 100.0
            ).fillna(0.0)
            curve["Strategy"] = curve["strategy_timeframe"].map(
                {"1d": "Macro (1D)", "15m": "Intraday (15m)"}
            )
            fig_eq = px.line(
                curve,
                x="trade_date_ist",
                y="return_pct",
                color="Strategy",
                markers=True,
                color_discrete_map={
                    "Macro (1D)": active_palette["accent"],
                    "Intraday (15m)": active_palette["pos"],
                },
                labels={"trade_date_ist": "Date (IST)", "return_pct": "Net Return (%)"},
            )
            _apply_plotly_theme(fig_eq, active_palette, height=300)
            st.plotly_chart(fig_eq, use_container_width=True)
        else:
            st.info("No closed trades recorded yet. Cumulative return curve starts on first exit.")

    with breadth_col:
        _section_label("Market Breadth (30D)")
        if not breadth_df.empty:
            b_plot = breadth_df.copy()
            b_plot["ts_ist"] = (
                pd.to_datetime(b_plot["snapshot_ts"], utc=True)
                .dt.tz_convert(IST)
                .dt.tz_localize(None)
            )
            fig_b = go.Figure()
            fig_b.add_trace(
                go.Scatter(
                    x=b_plot["ts_ist"],
                    y=b_plot["elite_bullish_percentage"],
                    name="Elite Bull %",
                    line=dict(color=active_palette["pos"], width=2),
                )
            )
            fig_b.add_trace(
                go.Scatter(
                    x=b_plot["ts_ist"],
                    y=b_plot["terminal_bearish_percentage"],
                    name="Terminal Bear %",
                    line=dict(color=active_palette["neg"], width=2),
                )
            )
            _apply_plotly_theme(fig_b, active_palette, height=300)
            fig_b.update_yaxes(title_text="% of Universe")
            st.plotly_chart(fig_b, use_container_width=True)
        else:
            st.info("Breadth history is empty until the first intraday Lambda snapshot runs.")

    st.markdown('<hr class="oracle-divider">', unsafe_allow_html=True)

    bench_row = (
        screener_df[screener_df["ticker"] == BENCHMARK_TICKER]
        if not screener_df.empty
        else pd.DataFrame()
    )
    if not bench_row.empty:
        br = bench_row.iloc[0]
        regime = "Accumulation (NVI Bullish)" if bool(br["nvi_bullish"]) else "Distribution"
        rsi_txt = f"{_safe_float(br['rsi_14_1d']):.1f}"
        st.caption(
            f"Benchmark ({BENCHMARK_TICKER}): LTP {_format_inr(_safe_float(br['ltp']))} "
            f"| Regime: {regime} | Daily RSI(14): {rsi_txt} | Action: {br['action_tag']}"
        )

    left_tbl, right_tbl = st.columns(2)
    with left_tbl:
        _section_label("Top Macro Setups (1D)")
        if not screener_df.empty:
            top_m = screener_df.head(8)[
                ["ticker", "ltp", "buy_long_term_score", "action_tag", "rsi_14_1d"]
            ].copy()
            st.dataframe(
                top_m,
                use_container_width=True,
                hide_index=True,
                column_config={
                    "ticker": "Ticker",
                    "ltp": st.column_config.NumberColumn("LTP", format="₹%.2f"),
                    "buy_long_term_score": st.column_config.ProgressColumn(
                        "Score", min_value=0, max_value=100, format="%d"
                    ),
                    "action_tag": "Status",
                    "rsi_14_1d": st.column_config.NumberColumn("RSI 14", format="%.1f"),
                },
            )
        else:
            st.info("gold.gold_screener_latest is currently empty.")

    with right_tbl:
        _section_label("Top Intraday Setups (15m)")
        if not radar_df.empty:
            top_i = radar_df.head(8)[
                ["ticker", "ltp", "buy_intraday_score", "radar_status", "pct_from_vwap"]
            ].copy()
            st.dataframe(
                top_i,
                use_container_width=True,
                hide_index=True,
                column_config={
                    "ticker": "Ticker",
                    "ltp": st.column_config.NumberColumn("LTP", format="₹%.2f"),
                    "buy_intraday_score": st.column_config.ProgressColumn(
                        "Score", min_value=0, max_value=100, format="%d"
                    ),
                    "radar_status": "Status",
                    "pct_from_vwap": st.column_config.NumberColumn("vs VWAP", format="%.2f%%"),
                },
            )
        else:
            st.info("gold.gold_intraday_radar is currently empty.")


# ==========================================
# 5. PAGE: SCREENER (UNIFIED EQUITIES + ETFs)
# ==========================================
elif page == "Screener":
    _section_label("Signal Screener")

    f1, f2, f3, f4 = st.columns([1.4, 1.2, 1.4, 2.0])
    with f1:
        strategy = st.radio(
            "Strategy",
            ["Macro (1D)", "Intraday (15m)"],
            horizontal=True,
            label_visibility="collapsed",
        )
    with f2:
        universe_filter = st.selectbox(
            "Universe",
            ["All Instruments", "Equities Only", "ETFs Only"],
            label_visibility="collapsed",
        )

    is_macro = strategy == "Macro (1D)"
    base_df = fetch_screener_df().copy() if is_macro else fetch_radar_df().copy()
    status_col = "action_tag" if is_macro else "radar_status"
    score_col = "buy_long_term_score" if is_macro else "buy_intraday_score"

    status_options = ["All Statuses"]
    if not base_df.empty and status_col in base_df.columns:
        status_options += sorted(base_df[status_col].dropna().unique().tolist())

    with f3:
        status_filter = st.selectbox(
            "Status",
            status_options,
            label_visibility="collapsed",
        )
    with f4:
        search = (
            st.text_input(
                "Search ticker",
                placeholder="Filter symbol (e.g. TCS, NIFTYBEES)...",
                label_visibility="collapsed",
            )
            .strip()
            .upper()
        )

    if base_df.empty:
        st.info("No rows available in the selected Gold mart yet. Run the pipeline to hydrate.")
    else:
        total_n = len(base_df)
        if universe_filter == "Equities Only":
            base_df = base_df[~base_df["ticker"].apply(_is_etf)]
        elif universe_filter == "ETFs Only":
            base_df = base_df[base_df["ticker"].apply(_is_etf)]

        if status_filter != "All Statuses":
            base_df = base_df[base_df[status_col] == status_filter]
        if search:
            base_df = base_df[base_df["ticker"].str.contains(search, na=False)]

        pen_display = macro_penalty if is_macro else (macro_penalty // 2)
        st.caption(
            f"Showing {len(base_df)} of {total_n} instruments "
            f"| Applied Macro Shield penalty: -{pen_display} pts"
        )

        if is_macro:
            cols = [
                "ticker",
                "ltp",
                score_col,
                status_col,
                "nvi_bullish",
                "macd_bullish_1d",
                "rsi_14_1d",
                "stochrsi_k_1d",
                "pct_from_vwap",
            ]
            st.dataframe(
                base_df[[c for c in cols if c in base_df.columns]],
                use_container_width=True,
                hide_index=True,
                height=580,
                column_config={
                    "ticker": "Ticker",
                    "ltp": st.column_config.NumberColumn("LTP", format="₹%.2f"),
                    score_col: st.column_config.ProgressColumn(
                        "Score", min_value=0, max_value=100, format="%d"
                    ),
                    status_col: "Action",
                    "nvi_bullish": "NVI Bull",
                    "macd_bullish_1d": "MACD Bull",
                    "rsi_14_1d": st.column_config.NumberColumn("RSI 14", format="%.1f"),
                    "stochrsi_k_1d": st.column_config.NumberColumn("Stoch %K", format="%.1f"),
                    "pct_from_vwap": st.column_config.NumberColumn("vs VWAP", format="%.2f%%"),
                },
            )
        else:
            cols = [
                "ticker",
                "ltp",
                "vwap",
                "pct_from_vwap",
                score_col,
                status_col,
                "above_vwap",
                "rsi_14",
                "rsi_2",
                "stochrsi_k",
            ]
            st.dataframe(
                base_df[[c for c in cols if c in base_df.columns]],
                use_container_width=True,
                hide_index=True,
                height=580,
                column_config={
                    "ticker": "Ticker",
                    "ltp": st.column_config.NumberColumn("LTP", format="₹%.2f"),
                    "vwap": st.column_config.NumberColumn("VWAP", format="₹%.2f"),
                    "pct_from_vwap": st.column_config.NumberColumn("vs VWAP", format="%.2f%%"),
                    score_col: st.column_config.ProgressColumn(
                        "Score", min_value=0, max_value=100, format="%d"
                    ),
                    status_col: "Radar Status",
                    "above_vwap": "Above VWAP",
                    "rsi_14": st.column_config.NumberColumn("RSI 14", format="%.1f"),
                    "rsi_2": st.column_config.NumberColumn("RSI 2", format="%.1f"),
                    "stochrsi_k": st.column_config.NumberColumn("Stoch %K", format="%.1f"),
                },
            )


# ==========================================
# 6. PAGE: CHARTS (DYNAMIC PANES + SCORE BREAKDOWN)
# ==========================================
elif page == "Charts":
    screener_df = fetch_screener_df()
    radar_df = pd.DataFrame()
    if screener_df.empty:
        radar_df = fetch_radar_df()

    all_tickers = (
        sorted(screener_df["ticker"].dropna().unique().tolist())
        if not screener_df.empty
        else (
            sorted(radar_df["ticker"].dropna().unique().tolist())
            if not radar_df.empty
            else []
        )
    )
    if not all_tickers:
        st.info("No tickers available yet. Run Bronze, Silver, and dbt models first.")
    else:
        default_idx = all_tickers.index(BENCHMARK_TICKER) if BENCHMARK_TICKER in all_tickers else 0
        c_tkr, c_tf, c_panes, c_vwap = st.columns(
            [2.0, 1.5, 3.5, 1.0],
            vertical_alignment="bottom",
        )
        with c_tkr:
            selected_ticker = st.selectbox("Instrument", all_tickers, index=default_idx)
        with c_tf:
            tf = st.radio("Timeframe", ["15m", "1h", "1d"], horizontal=True, index=2)
        with c_panes:
            available_panes = ["MACD", "RSI (14)", "RSI (2)", "StochRSI"]
            if tf == "1d":
                available_panes.append("NVI")
            default_panes = ["MACD", "RSI (14)", "NVI"] if tf == "1d" else ["MACD", "RSI (14)"]
            active_panes = st.multiselect(
                "Indicator panes",
                options=available_panes,
                default=default_panes,
            )
        with c_vwap:
            show_vwap = st.checkbox("VWAP", value=(tf != "1d"), disabled=(tf == "1d"))

        if tf != "1d" and radar_df.empty:
            radar_df = fetch_radar_df()

        # Inline Omni-Matrix score breakdown
        pills: list[str] = []
        if tf == "1d" and not screener_df.empty:
            sr = screener_df[screener_df["ticker"] == selected_ticker]
            if not sr.empty:
                r = sr.iloc[0]
                rs_ok = _safe_float(r.get("rs_nifty_15m")) > _safe_float(r.get("rs_nifty_1d"))
                items = [
                    ("NVI Trend", 40 if bool(r.get("nvi_bullish")) else 0),
                    ("RSI 14 > 50", 20 if _safe_float(r.get("rsi_14_1d")) > 50 else 0),
                    ("MACD Bull", 20 if bool(r.get("macd_bullish_1d")) else 0),
                    ("RS 15m > 1D", 20 if rs_ok else 0),
                ]
                for lbl, pts in items:
                    dot = "dot-pos" if pts > 0 else "dot-muted"
                    pills.append(
                        f'<span class="oracle-pill"><span class="{dot}"></span>'
                        f"{lbl}: <strong>+{pts}</strong></span>"
                    )
                pen = int(_safe_float(r.get("macro_toxicity_penalty"), 0))
                tot = int(_safe_float(r.get("buy_long_term_score"), 0))
                pills.append(
                    f'<span class="oracle-pill">Shield: <strong>-{pen}</strong></span>'
                )
                pills.append(
                    f'<span class="oracle-pill">1D Score: <strong>{tot}/100</strong></span>'
                )
        elif tf != "1d" and not radar_df.empty:
            rr = radar_df[radar_df["ticker"] == selected_ticker]
            if not rr.empty:
                r = rr.iloc[0]
                pullback_ok = (
                    _safe_float(r.get("min_rsi_2_4bar"), 100) < 15
                    and _safe_float(r.get("min_stoch_k_4bar"), 100) < 20
                )
                macd_ok = _safe_float(r.get("macd_black")) > _safe_float(r.get("macd_red"))
                items = [
                    ("1D NVI", 10 if bool(r.get("nvi_bullish_1d")) else 0),
                    ("MACD Bull", 20 if macd_ok else 0),
                    ("RSI 14 > 45", 20 if _safe_float(r.get("rsi_14")) > 45 else 0),
                    ("4-Bar Pullback", 20 if pullback_ok else 0),
                    ("Above VWAP", 30 if bool(r.get("above_vwap")) else 0),
                ]
                for lbl, pts in items:
                    dot = "dot-pos" if pts > 0 else "dot-muted"
                    pills.append(
                        f'<span class="oracle-pill"><span class="{dot}"></span>'
                        f"{lbl}: <strong>+{pts}</strong></span>"
                    )
                pen = int(_safe_float(r.get("macro_toxicity_penalty"), 0)) // 2
                tot = int(_safe_float(r.get("buy_intraday_score"), 0))
                pills.append(
                    f'<span class="oracle-pill">Shield: <strong>-{pen}</strong></span>'
                )
                pills.append(
                    f'<span class="oracle-pill">15m Score: <strong>{tot}/100</strong></span>'
                )
        if pills:
            st.markdown(
                f'<div class="oracle-score-strip">{"".join(pills)}</div>',
                unsafe_allow_html=True,
            )

        chart_df = fetch_ohlc_silver_history(selected_ticker, tf)
        if chart_df.empty:
            st.warning("OHLC history is still warming up for this instrument/timeframe.")
        else:
            fmt = "%b %d, %Y" if tf == "1d" else "%b %d, %H:%M"
            chart_df["display_time"] = chart_df["datetime"].dt.strftime(fmt)

            pane_count = 1 + len(active_panes)
            price_weight = 0.50 if len(active_panes) <= 2 else 0.36
            other_weight = (1.0 - price_weight) / len(active_panes) if active_panes else 0.0
            row_heights = [price_weight] + [other_weight] * len(active_panes)
            titles = [f"{selected_ticker} ({tf.upper()})"] + active_panes

            fig = make_subplots(
                rows=pane_count,
                cols=1,
                shared_xaxes=True,
                vertical_spacing=0.04,
                row_heights=row_heights,
                subplot_titles=titles,
            )
            fig.add_trace(
                go.Candlestick(
                    x=chart_df["display_time"],
                    open=chart_df["open"],
                    high=chart_df["high"],
                    low=chart_df["low"],
                    close=chart_df["close"],
                    name="Price",
                    increasing_line_color=active_palette["pos"],
                    decreasing_line_color=active_palette["neg"],
                ),
                row=1,
                col=1,
            )
            if show_vwap and tf != "1d" and chart_df["vwap"].notna().any():
                fig.add_trace(
                    go.Scatter(
                        x=chart_df["display_time"],
                        y=chart_df["vwap"],
                        name="VWAP",
                        line=dict(color=active_palette["accent"], width=1.6),
                    ),
                    row=1,
                    col=1,
                )

            for idx, pane_name in enumerate(active_panes, start=2):
                if pane_name == "MACD":
                    fig.add_trace(
                        go.Scatter(
                            x=chart_df["display_time"],
                            y=chart_df["macd_black"],
                            name="MACD",
                            line=dict(color=active_palette["text"], width=1.4),
                        ),
                        row=idx,
                        col=1,
                    )
                    fig.add_trace(
                        go.Scatter(
                            x=chart_df["display_time"],
                            y=chart_df["macd_red"],
                            name="Signal",
                            line=dict(color=active_palette["neg"], width=1.3),
                        ),
                        row=idx,
                        col=1,
                    )
                elif pane_name == "RSI (14)":
                    fig.add_trace(
                        go.Scatter(
                            x=chart_df["display_time"],
                            y=chart_df["rsi_14"],
                            name="RSI 14",
                            line=dict(color=active_palette["accent"], width=1.5),
                        ),
                        row=idx,
                        col=1,
                    )
                    fig.add_hline(
                        y=70, line_dash="dot", line_color=active_palette["neg"], row=idx
                    )
                    fig.add_hline(
                        y=30, line_dash="dot", line_color=active_palette["pos"], row=idx
                    )
                elif pane_name == "RSI (2)":
                    fig.add_trace(
                        go.Scatter(
                            x=chart_df["display_time"],
                            y=chart_df["rsi_2"],
                            name="RSI 2",
                            line=dict(color=active_palette["warn"], width=1.5),
                        ),
                        row=idx,
                        col=1,
                    )
                    fig.add_hline(
                        y=15, line_dash="dot", line_color=active_palette["pos"], row=idx
                    )
                elif pane_name == "StochRSI":
                    fig.add_trace(
                        go.Scatter(
                            x=chart_df["display_time"],
                            y=chart_df["stochrsi_k"],
                            name="%K",
                            line=dict(color=active_palette["accent"], width=1.4),
                        ),
                        row=idx,
                        col=1,
                    )
                    fig.add_trace(
                        go.Scatter(
                            x=chart_df["display_time"],
                            y=chart_df["stochrsi_d"],
                            name="%D",
                            line=dict(color=active_palette["warn"], width=1.2, dash="dot"),
                        ),
                        row=idx,
                        col=1,
                    )
                elif pane_name == "NVI":
                    fig.add_trace(
                        go.Scatter(
                            x=chart_df["display_time"],
                            y=chart_df["nvi_black"],
                            name="NVI",
                            line=dict(color=active_palette["text"], width=1.5),
                        ),
                        row=idx,
                        col=1,
                    )
                    fig.add_trace(
                        go.Scatter(
                            x=chart_df["display_time"],
                            y=chart_df["nvi_red"],
                            name="NVI EMA(255)",
                            line=dict(color=active_palette["neg"], width=1.4),
                        ),
                        row=idx,
                        col=1,
                    )

            total_height = 460 + (175 * len(active_panes))
            _apply_plotly_theme(fig, active_palette, height=total_height)
            fig.update_layout(showlegend=False, xaxis_rangeslider_visible=False)
            fig.update_xaxes(
                type="category",
                nticks=10,
                tickangle=-35,
                categoryorder="array",
                categoryarray=chart_df["display_time"],
            )
            st.plotly_chart(
                fig,
                use_container_width=True,
                config={"scrollZoom": False, "displayModeBar": False},
            )


# ==========================================
# 7. PAGE: PORTFOLIO (MERGED 1D + 15m)
# ==========================================
elif page == "Portfolio":
    portfolio_df = fetch_portfolio_df()
    closed_df = fetch_closed_trades_df(limit=500)
    cfg_map = fetch_system_config_map()

    _section_label("Portfolio & Execution Ledger")
    p_left, p_right = st.columns([2.2, 1.5])
    with p_left:
        scope_label = st.radio(
            "Strategy scope",
            ["All Strategies", "Macro (1D)", "Intraday (15m)"],
            horizontal=True,
            label_visibility="collapsed",
        )
    with p_right:
        lookback_label = st.radio(
            "History lookback",
            ["7D", "30D", "All"],
            horizontal=True,
            index=1,
            label_visibility="collapsed",
        )

    scope_key = {"All Strategies": "all", "Macro (1D)": "1d", "Intraday (15m)": "15m"}[scope_label]
    wallet = compute_wallet_summary(cfg_map, closed_df, portfolio_df, scope=scope_key)

    w1, w2, w3, w4, w5 = st.columns(5)
    w1.metric("Total Equity", _format_inr(wallet["equity"]), f"{wallet['ret_pct']:+.2f}%")
    w2.metric("Available Cash", _format_inr(wallet["cash"]))
    w3.metric("Invested Capital", _format_inr(wallet["invested"]))
    w4.metric(
        "Unrealised P&L",
        _format_inr(wallet["unrealized"]),
        delta_color="normal" if wallet["unrealized"] >= 0 else "inverse",
    )
    w5.metric("Realised P&L (Net)", _format_inr(wallet["realized"]))

    st.markdown('<hr class="oracle-divider">', unsafe_allow_html=True)

    sub_open, sub_today, sub_hist, sub_curve = st.tabs(
        ["Open Positions", "Today's Orders", "Trade History", "Equity Curve"]
    )

    with sub_open:
        if portfolio_df.empty:
            st.info("No active open positions.")
        else:
            view_open = portfolio_df.copy()
            if scope_key != "all":
                view_open = view_open[view_open["strategy_timeframe"] == scope_key]
            if view_open.empty:
                st.info(f"No open positions under {scope_label}.")
            else:
                view_open["entry_ist"] = (
                    pd.to_datetime(view_open["entry_ts"], utc=True)
                    .dt.tz_convert(IST)
                    .dt.strftime("%d %b, %H:%M")
                )
                cols = [
                    "ticker",
                    "strategy_timeframe",
                    "entry_ist",
                    "entry_price",
                    "mark_price",
                    "mark_source",
                    "quantity",
                    "allocated_capital",
                    "unrealized_pnl",
                    "unrealized_pnl_pct",
                    "holding_hours",
                ]
                st.dataframe(
                    view_open[[c for c in cols if c in view_open.columns]],
                    use_container_width=True,
                    hide_index=True,
                    column_config={
                        "ticker": "Ticker",
                        "strategy_timeframe": "TF",
                        "entry_ist": "Entry (IST)",
                        "entry_price": st.column_config.NumberColumn("Entry", format="₹%.2f"),
                        "mark_price": st.column_config.NumberColumn("Mark", format="₹%.2f"),
                        "mark_source": "Mark Src",
                        "quantity": "Qty",
                        "allocated_capital": st.column_config.NumberColumn(
                            "Allocated", format="₹%.2f"
                        ),
                        "unrealized_pnl": st.column_config.NumberColumn(
                            "Unrl P&L", format="₹%.2f"
                        ),
                        "unrealized_pnl_pct": st.column_config.NumberColumn(
                            "Unrl %", format="%.2f%%"
                        ),
                        "holding_hours": st.column_config.NumberColumn("Held (h)", format="%.1f"),
                    },
                )

    with sub_today:
        today_df = fetch_today_orders_df()
        if scope_key != "all" and not today_df.empty:
            today_df = today_df[today_df["strategy_timeframe"] == scope_key]
        if today_df.empty:
            st.info("No orders entered or settled today (IST).")
        else:
            t_view = today_df.copy()
            t_view["entry_ist"] = (
                pd.to_datetime(t_view["entry_ts"], utc=True)
                .dt.tz_convert(IST)
                .dt.strftime("%H:%M")
            )
            exit_parsed = pd.to_datetime(t_view["exit_ts"], utc=True, errors="coerce")
            t_view["exit_ist"] = exit_parsed.dt.tz_convert(IST).dt.strftime("%H:%M").fillna("Open")
            st.dataframe(
                t_view[
                    [
                        "ticker",
                        "strategy_timeframe",
                        "entry_signal",
                        "exit_signal",
                        "entry_ist",
                        "exit_ist",
                        "entry_price",
                        "exit_price",
                        "status",
                        "pnl_percentage",
                    ]
                ],
                use_container_width=True,
                hide_index=True,
                column_config={
                    "ticker": "Ticker",
                    "strategy_timeframe": "TF",
                    "entry_signal": "Entry Signal",
                    "exit_signal": "Exit Signal",
                    "entry_ist": "Entry",
                    "exit_ist": "Exit",
                    "entry_price": st.column_config.NumberColumn("Entry ₹", format="₹%.2f"),
                    "exit_price": st.column_config.NumberColumn("Exit ₹", format="₹%.2f"),
                    "status": "Status",
                    "pnl_percentage": st.column_config.NumberColumn("Net %", format="%.2f%%"),
                },
            )

    with sub_hist:
        if closed_df.empty:
            st.info("No settled trades recorded yet.")
        else:
            h_df = closed_df.copy()
            if scope_key != "all":
                h_df = h_df[h_df["strategy_timeframe"] == scope_key]
            if lookback_label != "All":
                days = 7 if lookback_label == "7D" else 30
                cutoff = pd.Timestamp.now(tz="UTC") - pd.Timedelta(days=days)
                h_df = h_df[pd.to_datetime(h_df["exit_ts"], utc=True) >= cutoff]
            if h_df.empty:
                st.info("No settled trades in this lookback window.")
            else:
                h_df["exit_ist"] = (
                    pd.to_datetime(h_df["exit_ts"], utc=True)
                    .dt.tz_convert(IST)
                    .dt.strftime("%d %b, %H:%M")
                )
                st.dataframe(
                    h_df[
                        [
                            "ticker",
                            "strategy_timeframe",
                            "exit_ist",
                            "entry_price",
                            "exit_price",
                            "quantity",
                            "slippage_and_charges",
                            "net_realized_pnl",
                            "pnl_percentage",
                            "outcome",
                        ]
                    ],
                    use_container_width=True,
                    hide_index=True,
                    column_config={
                        "ticker": "Ticker",
                        "strategy_timeframe": "TF",
                        "exit_ist": "Closed (IST)",
                        "entry_price": st.column_config.NumberColumn("Entry", format="₹%.2f"),
                        "exit_price": st.column_config.NumberColumn("Exit", format="₹%.2f"),
                        "quantity": "Qty",
                        "slippage_and_charges": st.column_config.NumberColumn(
                            "Charges", format="₹%.2f"
                        ),
                        "net_realized_pnl": st.column_config.NumberColumn(
                            "Net P&L", format="₹%.2f"
                        ),
                        "pnl_percentage": st.column_config.NumberColumn("Net %", format="%.2f%%"),
                        "outcome": "Outcome",
                    },
                )

    with sub_curve:
        pnl_df = fetch_pnl_curve_df()
        if scope_key != "all" and not pnl_df.empty:
            pnl_df = pnl_df[pnl_df["strategy_timeframe"] == scope_key]
        if lookback_label != "All" and not pnl_df.empty:
            days = 7 if lookback_label == "7D" else 30
            cutoff_date = (datetime.datetime.now(IST) - datetime.timedelta(days=days)).date()
            pnl_df = pnl_df[pd.to_datetime(pnl_df["trade_date_ist"]).dt.date >= cutoff_date]
        if pnl_df.empty:
            st.info("No realised daily P&L records in this window yet.")
        else:
            p_plot = pnl_df.copy()
            p_plot["Strategy"] = p_plot["strategy_timeframe"].map(
                {"1d": "Macro (1D)", "15m": "Intraday (15m)"}
            )
            fig_c = px.line(
                p_plot,
                x="trade_date_ist",
                y="ending_equity",
                color="Strategy",
                markers=True,
                color_discrete_map={
                    "Macro (1D)": active_palette["accent"],
                    "Intraday (15m)": active_palette["pos"],
                },
                labels={"trade_date_ist": "Date (IST)", "ending_equity": "Equity (INR)"},
            )
            _apply_plotly_theme(fig_c, active_palette, height=340)
            st.plotly_chart(fig_c, use_container_width=True)


# ==========================================
# 8. PAGE: SYSTEM (PIPELINE HEALTH + GATED ADMIN)
# ==========================================
elif page == "System":
    _section_label("Lakehouse Architecture")
    st.markdown(
        '<div class="oracle-arch-row">'
        '<div class="oracle-arch-card">'
        '<div class="oracle-arch-step">Layer 1 · Bronze</div>'
        '<div class="oracle-arch-title">Raw OHLCV Ingestion</div>'
        '<div class="oracle-arch-desc">'
        "Yahoo / Fyers adapters, UTC TIMESTAMPTZ normalization, corporate-action split healing."
        "</div></div>"
        '<div class="oracle-arch-card">'
        '<div class="oracle-arch-step">Layer 2 · Silver</div>'
        '<div class="oracle-arch-title">Indicator Engines</div>'
        '<div class="oracle-arch-desc">'
        "PySpark 1D macro engine (staging merge) + AWS Lambda 15m sniper with Macro Shield."
        "</div></div>"
        '<div class="oracle-arch-card">'
        '<div class="oracle-arch-step">Layer 3 · Gold</div>'
        '<div class="oracle-arch-title">dbt-core Serving Marts</div>'
        '<div class="oracle-arch-desc">'
        "Screener, Intraday Radar, Portfolio, and Daily P&L Curve validated with dbt tests."
        "</div></div>"
        '<div class="oracle-arch-card">'
        '<div class="oracle-arch-step">Layer 4 · Ops</div>'
        '<div class="oracle-arch-title">Audit & DQ Telemetry</div>'
        '<div class="oracle-arch-desc">'
        "Row-level OHLC invariant quarantines, freshness gates, and JSONB run history."
        "</div></div>"
        "</div>",
        unsafe_allow_html=True,
    )

    runs_df = fetch_pipeline_health_df(limit=40)
    if runs_df.empty:
        st.info("No execution telemetry found in ops.pipeline_runs yet.")
    else:
        total_runs = len(runs_df)
        ok_runs = int((runs_df["status"] == "SUCCESS").sum())
        success_rate = (ok_runs / total_runs * 100.0) if total_runs else 0.0
        warning_lists = runs_df["dq_warnings"].apply(_parse_dq_warnings)
        dq_events = int(warning_lists.apply(len).sum())
        latest_status = str(runs_df["status"].iloc[0])
        latest_job = str(runs_df["job_name"].iloc[0])

        s1, s2, s3, s4 = st.columns(4)
        s1.metric("Latest Run", latest_status, latest_job, delta_color="off")
        s2.metric("Recent Runs", str(total_runs), f"{ok_runs} succeeded", delta_color="off")
        s3.metric("Success Rate", f"{success_rate:.1f}%")
        s4.metric("DQ Warning Events", str(dq_events), "Quarantined & logged", delta_color="off")

        r_view = runs_df.copy()
        started_utc = pd.to_datetime(r_view["started_at"], utc=True, errors="coerce")
        finished_utc = pd.to_datetime(r_view["finished_at"], utc=True, errors="coerce")
        r_view["started_ist"] = started_utc.dt.tz_convert(IST).dt.strftime("%d %b, %H:%M")
        r_view["duration_s"] = (finished_utc - started_utc).dt.total_seconds().round(1)
        r_view["dq_count"] = warning_lists.apply(len)

        _section_label("Recent Pipeline Runs")
        st.dataframe(
            r_view[
                [
                    "run_id",
                    "job_name",
                    "timeframe",
                    "status",
                    "started_ist",
                    "duration_s",
                    "rows_read",
                    "rows_written",
                    "dq_count",
                    "error_message",
                ]
            ],
            use_container_width=True,
            hide_index=True,
            column_config={
                "run_id": "Run ID",
                "job_name": "Job",
                "timeframe": "TF",
                "status": "Status",
                "started_ist": "Started (IST)",
                "duration_s": st.column_config.NumberColumn("Sec", format="%.1f"),
                "rows_read": "Rows Read",
                "rows_written": "Rows Written",
                "dq_count": "DQ Alerts",
                "error_message": "Error",
            },
        )

        with st.expander("Inspect DQ Quarantine & Warning Payloads"):
            flagged = r_view[r_view["dq_count"] > 0]
            if flagged.empty:
                st.caption("No DQ warnings recorded in the recent run window.")
            else:
                for idx, row in flagged.head(10).iterrows():
                    st.caption(
                        f"Run #{row['run_id']} · {row['job_name']} · {row['started_ist']} IST"
                    )
                    st.json(warning_lists.loc[idx])

    st.markdown('<hr class="oracle-divider">', unsafe_allow_html=True)
    _section_label("Admin Controls")

    configured_code = _get_admin_passcode()
    if not configured_code:
        st.info(
            "Write controls are locked in read-only mode. Set `ADMIN_PASSCODE` in Streamlit "
            "Secrets (or environment variables) to enable router, capital, and broker actions."
        )
    else:
        entered = st.text_input("Admin passcode", type="password", key="admin_pass_input")
        is_authed = bool(entered) and hmac.compare_digest(entered, configured_code)
        if entered and not is_authed:
            st.error("Passcode did not match.")
        elif is_authed:
            cfg_map = fetch_system_config_map()
            adm_left, adm_right = st.columns(2)
            with adm_left:
                current_src = cfg_map.get("ACTIVE_DATA_SOURCE", "YAHOO")
                if current_src not in ("YAHOO", "FYERS"):
                    current_src = "YAHOO"
                new_src = st.radio(
                    "Active Bronze Data Source",
                    ["YAHOO", "FYERS"],
                    index=0 if current_src == "YAHOO" else 1,
                    horizontal=True,
                )
                if st.button("Apply Data Source"):
                    set_active_data_source(get_db_engine(), new_src)
                    st.cache_data.clear()
                    st.success(f"ACTIVE_DATA_SOURCE updated to {new_src}.")
                    st.rerun()

                seed_1d = int(_safe_float(cfg_map.get("STARTING_MACRO_CAPITAL"), 100000.0))
                seed_15m = int(_safe_float(cfg_map.get("STARTING_INTRADAY_CAPITAL"), 50000.0))
                upd_1d = st.number_input(
                    "Macro Seed Capital (INR)", min_value=10000, value=seed_1d, step=10000
                )
                upd_15m = st.number_input(
                    "Intraday Seed Capital (INR)", min_value=10000, value=seed_15m, step=10000
                )
                if st.button("Update Seed Capital"):
                    upsert_system_config("STARTING_MACRO_CAPITAL", str(int(upd_1d)))
                    upsert_system_config("STARTING_INTRADAY_CAPITAL", str(int(upd_15m)))
                    st.cache_data.clear()
                    st.success("Seed capital values saved.")
                    st.rerun()

            with adm_right:
                st.caption("Fyers Daily Token Forge (copy token into GitHub Secret; never DB)")
                f_id = st.text_input("App ID (client_id)").strip()
                f_sec = st.text_input("Secret Key", type="password").strip()
                if f_id and f_sec:
                    try:
                        from fyers_apiv3 import fyersModel

                        session = fyersModel.SessionModel(
                            client_id=f_id,
                            secret_key=f_sec,
                            redirect_uri="https://127.0.0.1",
                            response_type="code",
                            grant_type="authorization_code",
                        )
                        st.markdown(f"[1. Open Fyers Login]({session.generate_authcode()})")
                        auth_code = st.text_input("2. Paste Auth Code").strip()
                        if st.button("3. Generate Token") and auth_code:
                            session.set_token(auth_code)
                            resp = session.generate_token()
                            if "access_token" in resp:
                                set_active_data_source(get_db_engine(), "FYERS")
                                st.success("Token generated; router set to FYERS.")
                                st.caption("Save as GitHub Secret `FYERS_ACCESS_TOKEN`:")
                                st.code(resp["access_token"], language="text")
                            else:
                                st.error(f"Auth failed: {resp}")
                    except ImportError:
                        st.warning("`fyers-apiv3` is not installed in this runtime.")
