"""
Database watermark loader, corporate-action split detector, incremental delta filter,
and idempotent Postgres upsert for bronze.raw_ohlcv.
"""

from __future__ import annotations

import datetime
from typing import Any

import pandas as pd
from sqlalchemy import func, text
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.engine import Engine

WATERMARK_SQL = text("""
    SELECT DISTINCT ON (ticker)
        ticker,
        candle_ts AS db_max_ts,
        close     AS db_close
    FROM bronze.raw_ohlcv
    WHERE timeframe = :tf
    ORDER BY ticker, candle_ts DESC
""")

ACTIVE_SOURCE_SQL = text("""
    SELECT key_value
    FROM ops.system_config
    WHERE key_name = 'ACTIVE_DATA_SOURCE'
""")


def get_active_data_source(engine: Engine) -> str:
    """Reads ACTIVE_DATA_SOURCE from ops.system_config; defaults cleanly to YAHOO."""
    try:
        with engine.connect() as conn:
            row = conn.execute(ACTIVE_SOURCE_SQL).fetchone()
            if row and row[0] in ("YAHOO", "FYERS"):
                return str(row[0])
    except Exception as exc:
        print(f"⚠️ Could not read ops.system_config ({exc}); defaulting to YAHOO.")
    return "YAHOO"


def fetch_watermarks(engine: Engine, timeframe: str) -> pd.DataFrame:
    """
    Fetches the latest stored candle timestamp and close price per ticker for `timeframe`.
    Directly hits pk_bronze_raw_ohlcv (timeframe, ticker, candle_ts) with zero full sort.
    """
    with engine.connect() as conn:
        df = pd.read_sql(WATERMARK_SQL, conn, params={"tf": timeframe})

    if df.empty:
        return pd.DataFrame(columns=["ticker", "db_max_ts", "db_close"])

    df["db_max_ts"] = pd.to_datetime(df["db_max_ts"], utc=True)
    df["db_close"] = pd.to_numeric(df["db_close"], errors="coerce")
    return df


def detect_corporate_actions(
    fetched_df: pd.DataFrame,
    watermarks_df: pd.DataFrame,
    drift_threshold: float = 0.02,
) -> list[str]:
    """
    Pure detector for retroactive splits/bonuses on 1D Yahoo history.
    Compares the overlapping bar at each ticker's previous watermark: if the newly
    adjusted close differs by > `drift_threshold` (default 2%), flags for 3y backfill.
    """
    if fetched_df.empty or watermarks_df.empty:
        return []

    overlap = fetched_df.merge(
        watermarks_df,
        left_on=["ticker", "candle_ts"],
        right_on=["ticker", "db_max_ts"],
        how="inner",
    )
    overlap = overlap[overlap["db_close"] > 0]
    if overlap.empty:
        return []

    drift = (overlap["close"].astype(float) - overlap["db_close"].astype(float)).abs() / overlap[
        "db_close"
    ].astype(float)
    split_tickers = sorted(overlap.loc[drift > drift_threshold, "ticker"].unique().tolist())
    return split_tickers


def filter_incremental_delta(
    fetched_df: pd.DataFrame,
    watermarks_df: pd.DataFrame,
    timeframe: str,
) -> pd.DataFrame:
    """
    Keeps brand-new tickers plus candles within a short overlap buffer before each
    ticker's latest DB timestamp so late vendor bar revisions self-heal via upsert.
    """
    if fetched_df.empty or watermarks_df.empty:
        return fetched_df.copy()

    recheck_buffer = (
        datetime.timedelta(minutes=30) if timeframe == "15m" else datetime.timedelta(days=2)
    )
    merged = fetched_df.merge(
        watermarks_df[["ticker", "db_max_ts"]],
        on="ticker",
        how="left",
    )
    keep_mask = merged["db_max_ts"].isna() | (
        merged["candle_ts"] >= (merged["db_max_ts"] - recheck_buffer)
    )
    return merged.loc[keep_mask].drop(columns=["db_max_ts"]).copy()


def _to_python_scalar(value: Any) -> Any:
    """Converts pandas/numpy scalars to native Python types for psycopg2 safety."""
    if isinstance(value, pd.Timestamp):
        return value.to_pydatetime()
    if hasattr(value, "item"):
        return value.item()
    return value


def _postgres_upsert_bronze(table, conn, keys, data_iter) -> None:
    """SQLAlchemy to_sql method: atomic ON CONFLICT DO UPDATE on pk_bronze_raw_ohlcv."""
    rows = [
        {k: _to_python_scalar(v) for k, v in zip(keys, row)}
        for row in data_iter
    ]
    if not rows:
        return

    stmt = insert(table.table).values(rows)
    upsert_stmt = stmt.on_conflict_do_update(
        index_elements=["timeframe", "ticker", "candle_ts"],
        set_={
            "open": stmt.excluded.open,
            "high": stmt.excluded.high,
            "low": stmt.excluded.low,
            "close": stmt.excluded.close,
            "volume": stmt.excluded.volume,
            "data_source": stmt.excluded.data_source,
            "ingested_at": func.now(),
        },
    )
    conn.execute(upsert_stmt)


def upsert_bronze_ohlcv(
    engine: Engine,
    df: pd.DataFrame,
    chunksize: int = 2000,
) -> int:
    """Atomically upserts cleaned Bronze rows into bronze.raw_ohlcv."""
    if df.empty:
        return 0

    with engine.begin() as conn:
        df.to_sql(
            name="raw_ohlcv",
            con=conn,
            schema="bronze",
            if_exists="append",
            index=False,
            method=_postgres_upsert_bronze,
            chunksize=chunksize,
        )
    return len(df)
