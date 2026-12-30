import datetime
import os
from urllib.parse import urlparse
from zoneinfo import ZoneInfo

import pandas as pd
import plotly.express as px
import plotly.graph_objects as go
import streamlit as st
from plotly.subplots import make_subplots
from sqlalchemy import text

from oracle_core.db import get_engine
from oracle_core.serving import set_active_data_source

IST = ZoneInfo("Asia/Kolkata")
UTC = ZoneInfo("UTC")

# ==========================================
# 1. PAGE CONFIGURATION & CONNECTION POOL
# ==========================================
st.set_page_config(page_title="The Oracle: Global Intelligence", page_icon="⚖️", layout="wide")


def _sync_streamlit_secrets() -> None:
    """
    Bridges Streamlit Cloud st.secrets into NEON_* env vars for oracle_core.get_engine().
    Safely no-ops locally when no .streamlit/secrets.toml file exists.
    """
    try:
        secrets = dict(st.secrets)
    except Exception:
        return

    direct_keys = ("NEON_HOST", "NEON_USER", "NEON_PASSWORD", "NEON_DB", "NEON_PORT")
    for key in direct_keys:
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



@st.cache_resource
def get_db_engine():
    _sync_streamlit_secrets()
    return get_engine(driver="psycopg2")


def run_query(sql_str: str, params: dict | None = None) -> pd.DataFrame:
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


st.markdown(
    """
    <style>
    .main { background-color: #0e1117; }
    .stMetric {
        background-color: #161b22;
        border: 1px solid #30363d;
        padding: 15px;
        border-radius: 10px;
    }
    </style>
    """,
    unsafe_allow_html=True,
)


# ==========================================
# 2. DATA LOADERS (v2 Gold / Silver / Ops)
# ==========================================
@st.cache_data(ttl=900)
def load_market_breadth() -> pd.DataFrame:
    try:
        return run_query("""
            SELECT
                snapshot_ts,
                universe_size,
                elite_bulls,
                terminal_bears,
                elite_bullish_percentage,
                terminal_bearish_percentage,
                macro_toxicity_penalty
            FROM gold.market_breadth_history
            ORDER BY snapshot_ts DESC
            LIMIT 1
        """)
    except Exception:
        return pd.DataFrame()


@st.cache_data(ttl=900)
def load_ledger_scoreboard() -> pd.DataFrame:
    try:
        return run_query("""
            SELECT
                COUNT(*) AS total_signals,
                COALESCE(SUM(CASE WHEN net_realized_pnl > 0 THEN 1 ELSE 0 END), 0) AS total_wins,
                ROUND(AVG(pnl_percentage)::numeric, 2) AS average_return
            FROM gold.trade_ledger
            WHERE status = 'CLOSED'
        """)
    except Exception as e:
        st.error(f"Ledger Scoreboard SQL Error: {e}")
        return pd.DataFrame()


@st.cache_data(ttl=60)
def load_wallet_metrics(timeframe: str) -> dict[str, float]:
    cfg_key = (
        "STARTING_INTRADAY_CAPITAL" if timeframe == "15m" else "STARTING_MACRO_CAPITAL"
    )
    default_seed = 50000.0 if timeframe == "15m" else 100000.0

    df = run_query(
        """
        SELECT
            COALESCE(
                (
                    SELECT key_value::numeric
                    FROM ops.system_config
                    WHERE key_name = :cfg_key
                ),
                :default_seed
            ) AS seed_capital,
            COALESCE(
                (
                    SELECT SUM(net_realized_pnl)
                    FROM gold.trade_ledger
                    WHERE strategy_timeframe = :tf AND status = 'CLOSED'
                ),
                0.0
            ) AS realized_pnl,
            COALESCE(
                (
                    SELECT SUM(allocated_capital)
                    FROM gold.gold_active_portfolio
                    WHERE strategy_timeframe = :tf
                ),
                0.0
            ) AS invested_capital,
            COALESCE(
                (
                    SELECT SUM(unrealized_pnl)
                    FROM gold.gold_active_portfolio
                    WHERE strategy_timeframe = :tf
                ),
                0.0
            ) AS unrealized_pnl
        """,
        {"cfg_key": cfg_key, "default_seed": default_seed, "tf": timeframe},
    )
    row = df.iloc[0]
    return {
        "seed_capital": float(row["seed_capital"] or default_seed),
        "realized_pnl": float(row["realized_pnl"] or 0.0),
        "invested_capital": float(row["invested_capital"] or 0.0),
        "unrealized_pnl": float(row["unrealized_pnl"] or 0.0),
    }


@st.cache_data(ttl=60)
def load_active_portfolio(timeframe: str) -> pd.DataFrame:
    try:
        df = run_query(
            """
            SELECT
                ticker AS "Ticker",
                CASE
                    WHEN strategy_timeframe = '1d' THEN 'Macro (1D)'
                    WHEN strategy_timeframe = '15m' THEN 'Intraday (15m)'
                    ELSE strategy_timeframe
                END AS "Category",
                1 AS "Signal Count",
                ROUND(allocated_capital::numeric, 2) AS "Invested Amount",
                TO_CHAR(
                    entry_ts AT TIME ZONE 'Asia/Kolkata',
                    'Mon DD, YYYY - HH12:MI AM'
                ) AS "Entry Time",
                ROUND(entry_price::numeric, 2) AS "Avg Entry Price",
                ROUND(mark_price::numeric, 2) AS "Current Price",
                ROUND(unrealized_pnl_pct::numeric, 2) AS "Unrealized PNL (%)"
            FROM gold.gold_active_portfolio
            WHERE strategy_timeframe = :tf
            ORDER BY unrealized_pnl_pct DESC NULLS LAST
            """,
            {"tf": timeframe},
        )
        return df
    except Exception as e:
        st.error(f"Portfolio Load Error: {e}")
        return pd.DataFrame()


@st.cache_data(ttl=60)
def load_daily_executions(timeframe: str) -> pd.DataFrame:
    try:
        return run_query(
            """
            SELECT
                ticker AS "Ticker",
                COALESCE(exit_signal, entry_signal) AS "Action",
                ROUND(entry_price::numeric, 2) AS "Execution Price",
                ROUND(exit_price::numeric, 2) AS "Exit Price",
                TO_CHAR(entry_ts AT TIME ZONE 'Asia/Kolkata', 'HH12:MI AM') AS "Execution Time",
                COALESCE(
                    TO_CHAR(exit_ts AT TIME ZONE 'Asia/Kolkata', 'HH12:MI AM'),
                    'Active'
                ) AS "Exit Time",
                CASE
                    WHEN status = 'OPEN' THEN 'PENDING'
                    ELSE COALESCE(outcome, status)
                END AS "Status",
                COALESCE(ROUND(pnl_percentage::numeric, 2), 0.00) AS "PNL (%)"
            FROM gold.trade_ledger
            WHERE strategy_timeframe = :tf
              AND (
                  DATE(entry_ts AT TIME ZONE 'Asia/Kolkata') =
                      DATE(NOW() AT TIME ZONE 'Asia/Kolkata')
                  OR DATE(exit_ts AT TIME ZONE 'Asia/Kolkata') =
                      DATE(NOW() AT TIME ZONE 'Asia/Kolkata')
              )
            ORDER BY COALESCE(exit_ts, entry_ts) DESC
            """,
            {"tf": timeframe},
        )
    except Exception as e:
        st.error(f"Executions Load Error: {e}")
        return pd.DataFrame()


@st.cache_data(ttl=300)
def load_period_performance(timeframe: str, days: int) -> pd.DataFrame:
    try:
        return run_query(
            """
            SELECT
                trade_date_ist AS "Date",
                COALESCE(
                    ROUND((daily_realized_pnl / NULLIF(starting_capital, 0) * 100.0)::numeric, 2),
                    0.00
                ) AS "Daily PNL (%)"
            FROM gold.gold_daily_pnl_curve
            WHERE strategy_timeframe = :tf
              AND trade_date_ist >= (DATE(NOW() AT TIME ZONE 'Asia/Kolkata') - CAST(:days AS INT))
            ORDER BY trade_date_ist ASC
            """,
            {"tf": timeframe, "days": int(days)},
        )
    except Exception as e:
        st.error(f"Performance Graph Error: {e}")
        return pd.DataFrame()


@st.cache_data(ttl=60, show_spinner=False)
def fetch_macro_trade_lifecycle(timeframe: str, days: int) -> pd.DataFrame:
    try:
        return run_query(
            """
            SELECT
                ticker AS "Ticker",
                TO_CHAR(entry_ts AT TIME ZONE 'Asia/Kolkata', 'Mon DD - HH12:MI AM') AS "Buy Time",
                ROUND(entry_price::numeric, 2) AS "Buy Price",
                COALESCE(
                    TO_CHAR(exit_ts AT TIME ZONE 'Asia/Kolkata', 'Mon DD - HH12:MI AM'),
                    CASE WHEN status != 'OPEN' THEN 'Closed' ELSE 'Active' END
                ) AS "Sold Time",
                ROUND(exit_price::numeric, 2) AS "Sold Price",
                COALESCE(ROUND(pnl_percentage::numeric, 2), 0.00) AS "Net Return",
                CASE
                    WHEN status = 'OPEN' THEN 'PENDING'
                    ELSE COALESCE(outcome, status)
                END AS "Status"
            FROM gold.trade_ledger
            WHERE strategy_timeframe = :tf
              AND (
                  entry_ts >= NOW() - (CAST(:days AS INT) * INTERVAL '1 day')
                  OR COALESCE(exit_ts, entry_ts) >= NOW() - (CAST(:days AS INT) * INTERVAL '1 day')
              )
            ORDER BY ticker ASC, COALESCE(exit_ts, entry_ts) DESC
            """,
            {"tf": timeframe, "days": int(days)},
        )
    except Exception:
        return pd.DataFrame()


@st.cache_data(ttl=900)
def load_gold_data():
    try:
        df = run_query("""
            SELECT
                s.ticker,
                ROUND(s.ltp::numeric, 2) AS latest_close,
                ROUND(COALESCE(r.stochrsi_k, s.stochrsi_k_1d)::numeric, 2) AS stochrsi_15m,
                CASE
                    WHEN COALESCE(r.macd_black > r.macd_red, s.macd_bullish_1d)
                        THEN 'BULLISH'
                    ELSE 'BEARISH'
                END AS trend_15m,
                CASE
                    WHEN s.nvi_bullish THEN 'ACCUMULATION'
                    ELSE 'DISTRIBUTION'
                END AS smart_money_daily,
                s.buy_long_term_score,
                s.action_tag,
                s.data_as_of_ts
            FROM gold.gold_screener_latest s
            LEFT JOIN gold.gold_intraday_radar r ON s.ticker = r.ticker
            ORDER BY s.buy_long_term_score DESC, s.ticker ASC
        """)
        if df.empty:
            return None, None

        latest_date = pd.to_datetime(df["data_as_of_ts"], utc=True).max()
        ts_ist = latest_date.tz_convert(IST) if pd.notna(latest_date) else None
        return df.drop(columns=["data_as_of_ts"]), ts_ist
    except Exception:
        return None, None


@st.cache_data(ttl=900)
def load_silver_history(ticker: str, timeframe: str) -> pd.DataFrame:
    try:
        if timeframe == "1d":
            sql = """
                SELECT
                    b.candle_ts AS datetime,
                    b.open, b.high, b.low, b.close,
                    s.macd_black, s.macd_red, s.rsi_2,
                    s.stochrsi_k, s.stochrsi_d, s.rsi_14,
                    s.nvi_black, s.nvi_red
                FROM bronze.raw_ohlcv b
                LEFT JOIN silver.indicators_1d s
                    ON b.ticker = s.ticker AND b.candle_ts = s.candle_ts
                WHERE b.ticker = :ticker AND b.timeframe = '1d'
                ORDER BY b.candle_ts DESC
                LIMIT 300
            """
            df = run_query(sql, {"ticker": ticker})
        else:
            # Supports both 15m natively and 1h by resampling 15m bars cleanly
            row_limit = 600 if timeframe == "1h" else 300
            sql = """
                SELECT
                    b.candle_ts AS datetime,
                    b.open, b.high, b.low, b.close,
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

        df["datetime"] = (
            pd.to_datetime(df["datetime"], utc=True).dt.tz_convert(IST).dt.tz_localize(None)
        )
        df = df.sort_values(by="datetime", ascending=True)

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

        return df
    except Exception:
        return pd.DataFrame()


@st.cache_data(ttl=60)
def load_etf_sniper_radar() -> pd.DataFrame:
    try:
        df = run_query("""
            SELECT DISTINCT ON (ticker)
                ticker AS "ETF Ticker",
                TO_CHAR(
                    entry_ts AT TIME ZONE 'Asia/Kolkata',
                    'Mon DD, YYYY - HH12:MI AM'
                ) AS "Time Locked",
                entry_ts,
                COALESCE(exit_signal, entry_signal) AS "Signal Type",
                ROUND(entry_price::numeric, 2) AS "Entry Price",
                strategy_timeframe AS "Timeframe",
                CASE
                    WHEN status = 'OPEN' THEN 'PENDING'
                    ELSE COALESCE(outcome, status)
                END AS "Status"
            FROM gold.trade_ledger
            WHERE ticker IN (
                'SILVERBEES.NS', 'GOLDBEES.NS', 'NIFTYBEES.NS',
                'BANKBEES.NS', 'ITBEES.NS', 'LIQUIDBEES.NS'
            )
              AND entry_ts >= NOW() - INTERVAL '30 days'
            ORDER BY ticker, entry_ts DESC
        """)
        if not df.empty:
            df = df.sort_values(by="entry_ts", ascending=False).drop(columns=["entry_ts"])
        return df
    except Exception:
        return pd.DataFrame()


@st.cache_data(ttl=60)
def load_live_intraday_signals() -> pd.DataFrame:
    try:
        return run_query("""
            SELECT
                ticker AS "Stock",
                ROUND(ltp::numeric, 2) AS "Current Price",
                buy_intraday_score AS "Raw Intraday Score",
                CASE
                    WHEN has_open_15m THEN '🟢 BOUGHT (Active)'
                    WHEN buy_intraday_score >= 80 THEN '⚡ LOCK (Pending Macro Check)'
                    WHEN buy_intraday_score >= 70 THEN '🔥 HEATING UP'
                    ELSE '⏳ WAITING'
                END AS "Signal Status"
            FROM gold.gold_intraday_radar
            WHERE buy_intraday_score >= 50
            ORDER BY buy_intraday_score DESC, pct_from_vwap DESC NULLS LAST
            LIMIT 15
        """)
    except Exception:
        return pd.DataFrame()


@st.cache_data(ttl=300)
def load_global_macro_pulse() -> dict:

    tickers = {
        "NIFTY 50": "^NSEI",
        "S&P 500": "^GSPC",
        "USD / INR": "INR=X",
        "Crude Oil": "CL=F",
        "Bitcoin": "BTC-USD",
    }
    results = {}
    try:
        import yfinance as yf
        for name, symbol in tickers.items():
            t = yf.Ticker(symbol)
            hist = t.history(period="5d")
            if len(hist) >= 2:
                pct_change = (
                    (hist["Close"].iloc[-1] - hist["Close"].iloc[-2]) / hist["Close"].iloc[-2]
                ) * 100
                results[name] = {"value": hist["Close"].iloc[-1], "delta": pct_change}
            elif len(hist) == 1:
                results[name] = {"value": hist["Close"].iloc[-1], "delta": 0.0}
        return results
    except Exception:
        return {}


# ==========================================
# 3. TOP LEVEL: BREADTH RADAR
# ==========================================
st.markdown("### 📡 Institutional Market Breadth")
breadth_df = load_market_breadth()
try:
    if not breadth_df.empty:
        col1, col2, col3 = st.columns(3)
        col1.metric(
            label="🐂 Elite Bullish %",
            value=f"{breadth_df['elite_bullish_percentage'].iloc[0]}%",
            delta="Strict Confluence",
        )
        col2.metric(
            label="🐻 Terminal Bearish %",
            value=f"{breadth_df['terminal_bearish_percentage'].iloc[0]}%",
            delta="-Avoid",
            delta_color="inverse",
        )
        col3.metric(
            label="🎯 Active Targets",
            value=f"{breadth_df['elite_bulls'].iloc[0]} Stocks",
            delta="Ready for Screener",
        )
        st.divider()
except Exception as e:
    st.warning(f"Market Breadth Radar offline: {e}")


# ==========================================
# 4. SIDEBAR
# ==========================================
data_result = load_gold_data()
st.sidebar.divider()
st.sidebar.subheader("🔀 Data Source Router")
try:
    src_df = run_query("""
        SELECT key_value
        FROM ops.system_config
        WHERE key_name = 'ACTIVE_DATA_SOURCE'
    """)
    current_source = str(src_df.iloc[0]["key_value"]) if not src_df.empty else "YAHOO"
    if current_source not in ("YAHOO", "FYERS"):
        current_source = "YAHOO"

    new_source = st.sidebar.radio(
        "Active Pipeline Source:",
        ["YAHOO (Default / Free)", "FYERS (Requires Daily Token)"],
        index=0 if current_source == "YAHOO" else 1,
    )
    chosen = "YAHOO" if "YAHOO" in new_source else "FYERS"
    if chosen != current_source:
        set_active_data_source(get_db_engine(), chosen)
        st.sidebar.success(f"Switched ACTIVE_DATA_SOURCE to {chosen}.")
except Exception:
    pass

st.sidebar.divider()
st.sidebar.subheader("🔑 Fyers API Forge")
with st.sidebar.expander("Authenticate Broker"):
    fyers_client_id = st.text_input("App ID (client_id)").strip()
    fyers_secret = st.text_input("Secret Key", type="password").strip()
    if fyers_client_id and fyers_secret:
        try:
            from fyers_apiv3 import fyersModel

            session = fyersModel.SessionModel(
                client_id=fyers_client_id,
                secret_key=fyers_secret,
                redirect_uri="https://127.0.0.1",
                response_type="code",
                grant_type="authorization_code",
            )
            st.markdown(f"**1. [🔗 CLICK HERE TO LOGIN]({session.generate_authcode()})**")
            auth_code = st.text_input("2. Paste Auth Code Here:").strip()
            if st.button("3. Forge Master Token"):
                session.set_token(auth_code)
                response = session.generate_token()
                if "access_token" in response:
                    set_active_data_source(get_db_engine(), "FYERS")
                    st.success("✅ Token Forged & Router Switched to FYERS!")
                    st.caption(
                        "v2 Security: Plaintext tokens are no longer stored in Postgres. "
                        "Copy this token into your GitHub Secret `FYERS_ACCESS_TOKEN`:"
                    )
                    st.code(response["access_token"], language="text")
                else:
                    st.error(f"Fyers auth failed: {response}")
        except ImportError:
            st.warning("`fyers-apiv3` is not installed in this environment.")

st.sidebar.divider()
df = data_result[0] if data_result[0] is not None else pd.DataFrame()

st.sidebar.title("🌍 Global Sentinel")
if st.sidebar.button("🔄 Clear Oracle Cache"):
    st.cache_data.clear()
    st.rerun()

nifty_proxy = (
    df[df["ticker"] == "RELIANCE.NS"].iloc[0]
    if not df.empty and "RELIANCE.NS" in df["ticker"].values
    else None
)
if nifty_proxy is not None:
    st.sidebar.metric(
        "Nifty Health Proxy",
        "✅ STABLE" if nifty_proxy["smart_money_daily"] == "ACCUMULATION" else "⚠️ WEAK",
    )

st.sidebar.divider()
st.sidebar.subheader("🌐 Global Macro Radar")
macro_data = load_global_macro_pulse()
if macro_data:
    for asset, data in macro_data.items():
        st.sidebar.metric(
            label=asset,
            value=f"{data['value']:,.2f}",
            delta=f"{data['delta']:.2f}%",
            delta_color="inverse" if asset in ["USD / INR", "Crude Oil"] else "normal",
        )


# ==========================================
# 5. MAIN UI (Tabs)
# ==========================================
st.title("⚖️ The Market Oracle")

# --- 🚀 FLOATING TIME HUD ---
if data_result[1] is not None:
    ts_ist = data_result[1]
    last_refresh_str = ts_ist.strftime("%d %b %Y, %I:%M %p")

    minutes = ts_ist.minute
    next_min = ((minutes // 15) + 1) * 15

    if next_min >= 60:
        valid_till_ts = ts_ist.replace(minute=0, second=0, microsecond=0) + datetime.timedelta(
            hours=1
        )
    else:
        valid_till_ts = ts_ist.replace(minute=next_min, second=0, microsecond=0)

    if valid_till_ts.hour > 15 or (valid_till_ts.hour == 15 and valid_till_ts.minute >= 30):
        valid_till_str = "Next Trading Day 09:15 AM"
    else:
        valid_till_str = valid_till_ts.strftime("%d %b %Y, %I:%M %p")
else:
    last_refresh_str = "Awaiting Data"
    valid_till_str = "Awaiting Data"

st.markdown(
    f"""
    <div style="position: absolute; top: -45px; right: 0px; text-align: right; font-size: 13px;
                color: #a0a0a0; background-color: #161b22; padding: 8px 15px; border-radius: 8px;
                border: 1px solid #30363d; z-index: 100; box-shadow: 0 4px 6px rgba(0,0,0,0.3);">
        <span style="color:#E0E0E0;">🔄 <b>Last Refresh:</b></span> {last_refresh_str}<br>
        <span style="color:#26A69A;">⏳ <b>Valid Till:</b></span> {valid_till_str}
    </div>
    """,
    unsafe_allow_html=True,
)

tab1, tab2, tab3, tab4, tab5 = st.tabs(
    [
        "📊 The Screener",
        "📈 The X-Ray Sandbox",
        "⚡ Intraday Ledger",
        "🏛️ Macro Ledger",
        "🎯 ETF Sniper Radar",
    ]
)

# ------------------------------------------
# TAB 1: THE SCREENER
# ------------------------------------------
with tab1:
    st.subheader("🏆 The Oracle's True Win Rate")
    try:
        ledger_df = load_ledger_scoreboard()
        if (
            ledger_df is not None
            and not ledger_df.empty
            and ledger_df["total_signals"].iloc[0] > 0
        ):
            total_sig = ledger_df["total_signals"].iloc[0]
            total_wins = ledger_df["total_wins"].iloc[0]
            avg_ret = ledger_df["average_return"].iloc[0]
            st.metric(
                label=f"System Accuracy ({total_sig} Settled Trades)",
                value=f"{(total_wins / total_sig) * 100:.1f}%",
                delta=f"Avg Return: {avg_ret}%",
            )
        else:
            st.info("📊 Forward-Testing Engine Active. Awaiting first settlements...")
    except Exception as e:
        st.warning(f"Ledger Database Offline. Error: {e}")

    st.divider()
    if df.empty:
        st.warning(
            "⚠️ Screener vault (`gold.gold_screener_latest`) is empty or initializing. "
            "Check your DB ingestion pipelines."
        )
    else:
        signal_type = st.radio(
            "⚔️ **SIGNAL SELECTION:**",
            ["BUY (The Rebound)", "SELL (The Collapse)"],
            horizontal=True,
        )
        is_buy = "BUY" in signal_type
        st.subheader("🔥 THE ELITE BULLS" if is_buy else "💀 THE FALLEN")
        top_10 = (
            df[df["trend_15m"] == ("BULLISH" if is_buy else "BEARISH")]
            .sort_values(by="stochrsi_15m", ascending=is_buy)
            .head(10)
        )
        if not top_10.empty:
            cols = st.columns(5)
            for idx, (_, row) in enumerate(top_10.iterrows()):
                cols[idx % 5].metric(
                    label=row["ticker"],
                    value=f"₹{row['latest_close']}",
                    delta="REBOUND" if is_buy else "COLLAPSE",
                    delta_color="normal" if is_buy else "inverse",
                )
            st.dataframe(
                top_10[
                    [
                        "ticker",
                        "latest_close",
                        "stochrsi_15m",
                        "smart_money_daily",
                        "trend_15m",
                    ]
                ],
                use_container_width=True,
            )
        else:
            st.error("### 🚫 NO TRADE ZONE")

        st.divider()
        search_query = st.text_input("🔍 Search Stock Symbol", "").upper()
        display_cols = [
            "ticker",
            "latest_close",
            "stochrsi_15m",
            "smart_money_daily",
            "trend_15m",
        ]
        st.dataframe(
            df[df["ticker"].str.contains(search_query, na=False)][display_cols]
            if search_query
            else df[display_cols],
            use_container_width=True,
            height=400,
        )

# ------------------------------------------
# TAB 2: THE X-RAY SANDBOX
# ------------------------------------------
with tab2:
    st.subheader("🔬 Institutional Indicator X-Ray")
    ctrl_col1, ctrl_col2 = st.columns([2, 1])
    with ctrl_col1:
        target_ticker = st.selectbox(
            "Select Asset to Analyze:",
            df["ticker"].sort_values().unique() if not df.empty else [],
        )
    with ctrl_col2:
        tf_choice = st.radio(
            "Lens (Timeframe):",
            ["15m (Intraday)", "1h (Swing)", "1d (Macro)"],
            horizontal=True,
        )
        target_timeframe = {
            "15m (Intraday)": "15m",
            "1h (Swing)": "1h",
            "1d (Macro)": "1d",
        }[tf_choice]

    if target_ticker:
        chart_df = load_silver_history(target_ticker, target_timeframe)
        if not chart_df.empty:
            chart_df["rsi_2_over"] = chart_df["rsi_2"].clip(lower=75)
            chart_df["rsi_2_under"] = chart_df["rsi_2"].clip(upper=20)
            fmt = "%b %d, %Y" if target_timeframe == "1d" else "%b %d, %H:%M"
            chart_df["display_time"] = chart_df["datetime"].dt.strftime(fmt)

            fig = make_subplots(
                rows=6,
                cols=1,
                shared_xaxes=True,
                vertical_spacing=0.03,
                row_heights=[0.25, 0.15, 0.15, 0.15, 0.15, 0.15],
                subplot_titles=(
                    f"{target_ticker} - Close Price",
                    "MACD",
                    "RSI (2)",
                    "Stochastic RSI",
                    "RSI (14)",
                    "NVI",
                ),
            )
            fig.add_trace(
                go.Candlestick(
                    x=chart_df["display_time"],
                    open=chart_df["open"],
                    high=chart_df["high"],
                    low=chart_df["low"],
                    close=chart_df["close"],
                    name="Price",
                    increasing_line_color="#26A69A",
                    decreasing_line_color="#EF5350",
                ),
                row=1,
                col=1,
            )
            fig.add_trace(
                go.Scatter(
                    x=chart_df["display_time"],
                    y=chart_df["macd_black"],
                    name="MACD Line",
                    line=dict(color="white", width=1.5),
                ),
                row=2,
                col=1,
            )
            fig.add_trace(
                go.Scatter(
                    x=chart_df["display_time"],
                    y=chart_df["macd_red"],
                    name="Signal Line",
                    line=dict(color="red", width=1.5),
                ),
                row=2,
                col=1,
            )
            fig.add_trace(
                go.Scatter(
                    x=chart_df["display_time"],
                    y=chart_df["rsi_2"],
                    name="RSI(2)",
                    line=dict(color="#FFA500", width=1.5),
                ),
                row=3,
                col=1,
            )
            fig.add_trace(
                go.Scatter(
                    x=chart_df["display_time"],
                    y=chart_df["stochrsi_k"],
                    name="%K Line (Blue)",
                    line=dict(color="#0055FF", width=1.5),
                ),
                row=4,
                col=1,
            )
            fig.add_trace(
                go.Scatter(
                    x=chart_df["display_time"],
                    y=chart_df["stochrsi_d"],
                    name="%D Line (Orange)",
                    line=dict(color="#FF9900", width=1.2, dash="dot"),
                ),
                row=4,
                col=1,
            )
            fig.add_trace(
                go.Scatter(
                    x=chart_df["display_time"],
                    y=chart_df["rsi_14"],
                    name="RSI(14)",
                    line=dict(color="#E0E0E0", width=1.5),
                ),
                row=5,
                col=1,
            )
            fig.add_trace(
                go.Scatter(
                    x=chart_df["display_time"],
                    y=chart_df["nvi_black"],
                    name="NVI Raw",
                    line=dict(color="white", width=1.5),
                ),
                row=6,
                col=1,
            )
            fig.add_trace(
                go.Scatter(
                    x=chart_df["display_time"],
                    y=chart_df["nvi_red"],
                    name="NVI EMA(255)",
                    line=dict(color="#FF3333", width=1.5),
                ),
                row=6,
                col=1,
            )

            fig.update_layout(
                height=1200,
                template="plotly_dark",
                paper_bgcolor="rgba(0,0,0,0)",
                plot_bgcolor="rgba(0,0,0,0)",
                showlegend=False,
                margin=dict(l=0, r=90, t=30, b=0),
                dragmode="pan",
                xaxis_rangeslider_visible=False,
            )
            fig.update_xaxes(
                type="category",
                nticks=12,
                tickangle=-45,
                categoryorder="array",
                categoryarray=chart_df["display_time"],
            )
            st.plotly_chart(
                fig,
                use_container_width=True,
                config={"scrollZoom": False, "displayModeBar": False},
            )
        else:
            st.warning("Historical data is still warming up for this asset.")

# ------------------------------------------
# TAB 3: INTRADAY LEDGER (15m)
# ------------------------------------------
with tab3:
    st.subheader("⚡ Intraday Command Center")

    try:
        w_id = load_wallet_metrics("15m")
        seed_capital_id = w_id["seed_capital"]
        realized_pnl_id = w_id["realized_pnl"]
        invested_capital_id = w_id["invested_capital"]
        unrealized_pnl_id = w_id["unrealized_pnl"]

        current_equity_id = seed_capital_id + realized_pnl_id + unrealized_pnl_id
        available_cash_id = (seed_capital_id + realized_pnl_id) - invested_capital_id
        total_growth_pct_id = (
            ((current_equity_id - seed_capital_id) / seed_capital_id) * 100
            if seed_capital_id > 0
            else 0.0
        )

        st.markdown(
            "<style>.big-font {font-size:30px !important; font-weight: bold; color: #E0E0E0;}</style>",
            unsafe_allow_html=True,
        )

        id_c1, id_c2, id_c3, id_c4, id_c5 = st.columns(5)
        id_c1.metric(
            label="💰 Total Intraday Equity",
            value=f"₹{current_equity_id:,.2f}",
            delta=f"{total_growth_pct_id:.2f}% Net Return",
        )
        id_c2.metric(label="💵 Available Cash", value=f"₹{available_cash_id:,.2f}")
        id_c3.metric(label="🔒 Invested Capital", value=f"₹{invested_capital_id:,.2f}")
        id_c4.metric(
            label="📈 Live Unrealized PNL",
            value=f"₹{unrealized_pnl_id:,.2f}",
            delta="Fluctuating",
            delta_color="off",
        )
        id_c5.metric(label="💸 Net Realized Profit", value=f"₹{realized_pnl_id:,.2f}")
        st.divider()

        with st.expander("🏦 Manage Intraday Capital Wallet"):
            col_a_id, col_b_id = st.columns([3, 1])
            with col_a_id:
                new_capital_id = st.number_input(
                    "Update Intraday Seed Capital (₹)",
                    min_value=10000,
                    value=int(seed_capital_id),
                    step=10000,
                )
            with col_b_id:
                st.write("")
                st.write("")
                if st.button("Inject Intraday Capital"):
                    try:
                        upsert_system_config("STARTING_INTRADAY_CAPITAL", str(new_capital_id))
                        st.success(
                            f"✅ Intraday Capital successfully updated to ₹{new_capital_id:,.2f}"
                        )
                        st.cache_data.clear()
                        st.rerun()
                    except Exception as e:
                        st.error(f"Failed to inject capital: {e}")

    except Exception as e:
        st.warning(f"Failed to load Intraday Portfolio Metrics: {e}")

    df_intra_today = load_daily_executions("15m")
    if not df_intra_today.empty:
        df_intra_today = df_intra_today.dropna(subset=["Execution Price"])

    intra_pnl_today = 0.00
    if not df_intra_today.empty:
        settled_df = df_intra_today.dropna(subset=["Exit Price"]).copy()
        if not settled_df.empty:
            intra_pnl_today = float(settled_df["PNL (%)"].astype(float).sum())

    df_intra_portfolio = load_active_portfolio("15m")
    intra_avg_pnl = (
        float(df_intra_portfolio["Unrealized PNL (%)"].mean())
        if not df_intra_portfolio.empty
        else 0.00
    )

    c1, c2, c3, c4 = st.columns(4)
    c1.metric("Today's Executions", len(df_intra_today))
    c2.metric("Today's Settled PNL", f"{intra_pnl_today:.2f}%", delta=f"{intra_pnl_today:.2f}%")
    c3.metric("Open Intraday Positions", len(df_intra_portfolio))
    c4.metric(
        "Avg Unrealized PNL",
        f"{intra_avg_pnl:.2f}%",
        delta="Profitable" if intra_avg_pnl > 0 else "Drawdown",
        delta_color="normal" if intra_avg_pnl > 0 else "inverse",
    )
    st.divider()

    st.markdown("### 📡 Live Signal Radar")
    df_live_signals = load_live_intraday_signals()
    if not df_live_signals.empty:
        st.dataframe(
            df_live_signals.style.map(
                lambda val: (
                    "background-color: rgba(9, 171, 59, 0.2); color: #09ab3b; font-weight: bold;"
                    if "BOUGHT" in str(val).upper()
                    else "background-color: rgba(255, 75, 75, 0.2); color: #ff4b4b; font-weight: bold;"
                    if "LOCK" in str(val).upper() or "TRIGGERED" in str(val).upper()
                    else "color: #FFA500; font-weight: bold;"
                    if "HEATING" in str(val).upper()
                    else "color: gray;"
                ),
                subset=["Signal Status"],
            ),
            use_container_width=True,
            hide_index=True,
        )
    else:
        st.info("Radar is quiet.")
    st.divider()

    st.markdown("### 🟢 Active Open Intraday")
    if not df_intra_portfolio.empty:
        st.dataframe(
            df_intra_portfolio.style.map(
                lambda val: (
                    f"color: {'#26A69A' if val > 0 else '#EF5350' if val < 0 else 'gray'}; "
                    "font-weight: bold;"
                ),
                subset=["Unrealized PNL (%)"],
            ),
            use_container_width=True,
            hide_index=True,
            column_config={
                "Invested Amount": st.column_config.NumberColumn("Invested Amount", format="₹%.2f"),
                "Avg Entry Price": st.column_config.NumberColumn("Avg Entry Price", format="₹%.2f"),
                "Current Price": st.column_config.NumberColumn("Current Price", format="₹%.2f"),
            },
        )
    else:
        st.info("No active open intraday positions.")
    st.divider()

    st.markdown("### 📋 Today's Order Book")
    if not df_intra_today.empty:
        st.dataframe(
            df_intra_today[
                [
                    "Ticker",
                    "Action",
                    "Execution Price",
                    "Exit Price",
                    "Execution Time",
                    "Exit Time",
                    "Status",
                    "PNL (%)",
                ]
            ],
            use_container_width=True,
            hide_index=True,
        )
    else:
        st.info("No intraday actions executed yet today.")
    st.divider()

    st.markdown("### 📈 Weekly Performance Curve")
    df_intra_weekly = load_period_performance("15m", 7)
    if not df_intra_weekly.empty:
        df_intra_weekly["Cumulative Growth (%)"] = df_intra_weekly["Daily PNL (%)"].cumsum()
        st.plotly_chart(
            px.line(
                df_intra_weekly,
                x="Date",
                y="Cumulative Growth (%)",
                title="Intraday Cumulative Variance",
                markers=True,
            ),
            use_container_width=True,
        )
    else:
        st.warning("Insufficient baseline data.")

# ------------------------------------------
# TAB 4: MACRO LEDGER (1D)
# ------------------------------------------
with tab4:
    st.subheader("🏛️ Macro Portfolio Command Center")

    try:
        w_1d = load_wallet_metrics("1d")
        seed_capital = w_1d["seed_capital"]
        realized_pnl = w_1d["realized_pnl"]
        invested_capital = w_1d["invested_capital"]
        unrealized_pnl = w_1d["unrealized_pnl"]

        current_equity = seed_capital + realized_pnl + unrealized_pnl
        available_cash = (seed_capital + realized_pnl) - invested_capital
        total_growth_pct = (
            ((current_equity - seed_capital) / seed_capital) * 100 if seed_capital > 0 else 0.0
        )

        st.markdown(
            "<style>.big-font {font-size:30px !important; font-weight: bold; color: #E0E0E0;}</style>",
            unsafe_allow_html=True,
        )

        dash_c1, dash_c2, dash_c3, dash_c4, dash_c5 = st.columns(5)
        dash_c1.metric(
            label="💰 Total Macro Equity",
            value=f"₹{current_equity:,.2f}",
            delta=f"{total_growth_pct:.2f}% Net Return",
        )
        dash_c2.metric(label="💵 Available Cash", value=f"₹{available_cash:,.2f}")
        dash_c3.metric(label="🔒 Invested Capital", value=f"₹{invested_capital:,.2f}")
        dash_c4.metric(
            label="📈 Live Unrealized PNL",
            value=f"₹{unrealized_pnl:,.2f}",
            delta="Fluctuating",
            delta_color="off",
        )
        dash_c5.metric(
            label="💸 Net Realized Profit",
            value=f"₹{realized_pnl:,.2f}",
            help=(
                "Total harvested profit with 0.25% brokerage, taxes, "
                "and slippage already deducted."
            ),
        )
        st.divider()

        with st.expander("🏦 Manage Portfolio Capital"):
            col_a, col_b = st.columns([3, 1])
            with col_a:
                new_capital = st.number_input(
                    "Update Total Seed Capital (₹)",
                    min_value=10000,
                    value=int(seed_capital),
                    step=10000,
                )
            with col_b:
                st.write("")
                st.write("")
                if st.button("Inject Capital"):
                    try:
                        upsert_system_config("STARTING_MACRO_CAPITAL", str(new_capital))
                        st.success(f"✅ Capital successfully updated to ₹{new_capital:,.2f}")
                        st.cache_data.clear()
                        st.rerun()
                    except Exception as e:
                        st.error(f"Failed to inject capital: {e}")

    except Exception as e:
        st.warning(f"Failed to load Portfolio Metrics: {e}")

    df_macro_portfolio = load_active_portfolio("1d")
    if not df_macro_portfolio.empty:
        st.dataframe(
            df_macro_portfolio.style.map(
                lambda val: (
                    f"color: {'#26A69A' if val > 0 else '#EF5350' if val < 0 else 'gray'}; "
                    "font-weight: bold;"
                ),
                subset=["Unrealized PNL (%)"],
            ),
            use_container_width=True,
            hide_index=True,
            column_config={
                "Invested Amount": st.column_config.NumberColumn("Invested Amount", format="₹%.2f"),
                "Avg Entry Price": st.column_config.NumberColumn("Avg Entry Price", format="₹%.2f"),
                "Current Price": st.column_config.NumberColumn("Current Price", format="₹%.2f"),
            },
        )
    else:
        st.info("No active open macro positions.")
    st.divider()

    st.subheader("📅 Historical Macro Performance")
    lookback_label = st.radio(
        "Select Lookback Period:",
        ["Last 7 Days", "Last 30 Days"],
        horizontal=True,
    )
    days_lookback = 7 if "7" in lookback_label else 30
    df_macro_history = fetch_macro_trade_lifecycle("1d", days_lookback)

    if not df_macro_history.empty:
        st.dataframe(df_macro_history, use_container_width=True, hide_index=True)
    else:
        st.info("No systemic macro shifts or settled trades detected.")
    st.divider()

    df_macro_curve = load_period_performance("1d", days_lookback)
    if not df_macro_curve.empty:
        df_macro_curve["Structural Growth (%)"] = df_macro_curve["Daily PNL (%)"].cumsum()
        st.plotly_chart(
            px.area(
                df_macro_curve,
                x="Date",
                y="Structural Growth (%)",
                title="Macro Framework Long-Term Equity Curve",
            ),
            use_container_width=True,
        )
    else:
        st.info(
            "📈 Equity Curve Standby: No settled 1D macro trades closed within this lookback window."
        )

# ------------------------------------------
# TAB 5: ETF SNIPER RADAR
# ------------------------------------------
with tab5:
    st.subheader("🎯 Institutional ETF Sniper Radar")
    etf_df = load_etf_sniper_radar()
    if not etf_df.empty:
        c1, c2, c3 = st.columns(3)
        c1.metric("Total ETF Locks", len(etf_df))
        c2.metric(
            "Intraday Snipes",
            len(etf_df[etf_df["Signal Type"].str.contains("INTRADAY", na=False)]),
        )
        c3.metric(
            "Macro Bull Locks",
            len(etf_df[etf_df["Signal Type"].str.contains("LONG_TERM", na=False)]),
        )
        st.divider()
        st.dataframe(
            etf_df.style.map(
                lambda val: (
                    "background-color: rgba(255, 215, 0, 0.2); color: #ffd700; font-weight: bold;"
                    if "SELL_HARVEST" in str(val).upper()
                    else "background-color: rgba(255, 100, 100, 0.2); color: #ff0000; font-weight: bold;"
                    if "SELL_EVAC" in str(val).upper()
                    else "background-color: rgba(255, 75, 75, 0.2); color: #ff4b4b; font-weight: bold;"
                    if "INTRADAY" in str(val).upper()
                    else "background-color: rgba(9, 171, 59, 0.2); color: #09ab3b; font-weight: bold;"
                    if "LONG_TERM" in str(val).upper()
                    else ""
                ),
                subset=["Signal Type"],
            ),
            use_container_width=True,
            hide_index=True,
        )
        if st.button("🔄 Force Radar Sweep"):
            st.cache_data.clear()
            st.rerun()
    else:
        st.info("🛡️ ETF Radar Clear.")
