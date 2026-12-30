"""
Read-only Gold & Ops serving queries for the Streamlit UI.
Replaces inline SQL CTEs in app.py with thin lookups against dbt-materialized Gold marts.
"""

from __future__ import annotations

from typing import Final, Literal

import pandas as pd
from sqlalchemy import text
from sqlalchemy.engine import Engine

VALID_DATA_SOURCES: Final[set[str]] = {"YAHOO", "FYERS"}

SILVER_CHART_SQL: Final[dict[str, str]] = {
    "15m": """
        SELECT candle_ts, close, vwap, rsi_14, rsi_2, stochrsi_k, stochrsi_d,
               macd_black, macd_red, rs_nifty
        FROM silver.indicators_15m
        WHERE ticker = :ticker
        ORDER BY candle_ts DESC
        LIMIT :limit
    """,
    "1d": """
        SELECT candle_ts, close, nvi_black, nvi_red, rsi_14, rsi_2,
               stochrsi_k, stochrsi_d, macd_black, macd_red, rs_nifty
        FROM silver.indicators_1d
        WHERE ticker = :ticker
        ORDER BY candle_ts DESC
        LIMIT :limit
    """,
}


def load_screener_latest(engine: Engine) -> pd.DataFrame:
    """Loads the 1D macro screener mart (gold.gold_screener_latest)."""
    sql = text("""
        SELECT *
        FROM gold.gold_screener_latest
        ORDER BY buy_long_term_score DESC, ticker ASC
    """)
    with engine.connect() as conn:
        return pd.read_sql(sql, conn)


def load_intraday_radar(engine: Engine) -> pd.DataFrame:
    """Loads the live 15m Sniper radar mart (gold.gold_intraday_radar)."""
    sql = text("""
        SELECT *
        FROM gold.gold_intraday_radar
        ORDER BY buy_intraday_score DESC, pct_from_vwap DESC NULLS LAST
    """)
    with engine.connect() as conn:
        return pd.read_sql(sql, conn)


def load_active_portfolio(engine: Engine) -> pd.DataFrame:
    """Loads live mark-to-market open positions (gold.gold_active_portfolio)."""
    sql = text("""
        SELECT *
        FROM gold.gold_active_portfolio
        ORDER BY strategy_timeframe ASC, unrealized_pnl_pct DESC NULLS LAST
    """)
    with engine.connect() as conn:
        return pd.read_sql(sql, conn)


def load_daily_pnl_curve(engine: Engine) -> pd.DataFrame:
    """Loads daily realized PnL and equity curve per wallet (gold.gold_daily_pnl_curve)."""
    sql = text("""
        SELECT *
        FROM gold.gold_daily_pnl_curve
        ORDER BY strategy_timeframe ASC, trade_date_ist ASC
    """)
    with engine.connect() as conn:
        return pd.read_sql(sql, conn)


def load_closed_trade_history(engine: Engine, limit: int = 200) -> pd.DataFrame:
    """Loads settled trades from gold.trade_ledger (1 row per round-trip trade)."""
    sql = text("""
        SELECT
            trade_id, ticker, strategy_timeframe, entry_ts, exit_ts,
            entry_signal, exit_signal, entry_score, entry_price, exit_price,
            quantity, allocated_capital, slippage_and_charges,
            net_realized_pnl, pnl_percentage, outcome
        FROM gold.trade_ledger
        WHERE status = 'CLOSED'
        ORDER BY exit_ts DESC NULLS LAST
        LIMIT :limit
    """)
    with engine.connect() as conn:
        return pd.read_sql(sql, conn, params={"limit": int(limit)})


def load_market_breadth_history(engine: Engine, days: int = 30) -> pd.DataFrame:
    """Loads append-only intraday market breadth & Macro Shield history."""
    sql = text("""
        SELECT
            snapshot_ts, universe_size, elite_bulls, terminal_bears,
            elite_bullish_percentage, terminal_bearish_percentage,
            macro_toxicity_penalty
        FROM gold.market_breadth_history
        WHERE snapshot_ts >= NOW() - (CAST(:days AS INT) * INTERVAL '1 day')
        ORDER BY snapshot_ts ASC
    """)
    with engine.connect() as conn:
        return pd.read_sql(sql, conn, params={"days": int(days)})


def load_pipeline_health(engine: Engine, limit: int = 25) -> pd.DataFrame:
    """Loads recent Bronze/Silver/Lambda execution telemetry from ops.pipeline_runs."""
    sql = text("""
        SELECT
            run_id, job_name, timeframe, status,
            started_at, finished_at, rows_read, rows_written,
            dq_warnings, error_message
        FROM ops.pipeline_runs
        ORDER BY run_id DESC
        LIMIT :limit
    """)
    with engine.connect() as conn:
        return pd.read_sql(sql, conn, params={"limit": int(limit)})


def load_ticker_chart_history(
    engine: Engine,
    ticker: str,
    timeframe: Literal["15m", "1d"] = "15m",
    limit: int = 120,
) -> pd.DataFrame:
    """Fetches chronological Silver indicator history for single-stock chart drilldowns."""
    if timeframe not in SILVER_CHART_SQL:
        raise ValueError(f"Unsupported timeframe '{timeframe}'. Expected '15m' or '1d'.")

    sql = text(SILVER_CHART_SQL[timeframe])
    with engine.connect() as conn:
        df = pd.read_sql(sql, conn, params={"ticker": ticker, "limit": int(limit)})

    if not df.empty and "candle_ts" in df.columns:
        df = df.sort_values("candle_ts").reset_index(drop=True)
    return df


def set_active_data_source(engine: Engine, source: str) -> None:
    """Updates ACTIVE_DATA_SOURCE in ops.system_config with strict allowlist validation."""
    cleaned = source.strip().upper()
    if cleaned not in VALID_DATA_SOURCES:
        raise ValueError(f"Invalid data source '{source}'. Allowed: {sorted(VALID_DATA_SOURCES)}")

    sql = text("""
        UPDATE ops.system_config
        SET key_value = :src, updated_at = NOW()
        WHERE key_name = 'ACTIVE_DATA_SOURCE'
    """)
    with engine.begin() as conn:
        conn.execute(sql, {"src": cleaned})
