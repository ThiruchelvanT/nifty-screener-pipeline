"""
Reusable Data Quality (DQ) gates for Bronze ingestion and Silver compute.
Every warning returned is a JSON-serializable dict for ops.pipeline_runs.dq_warnings.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

import numpy as np
import pandas as pd


def validate_and_clean_ohlcv(df: pd.DataFrame) -> tuple[pd.DataFrame, list[dict[str, Any]]]:
    """
    Mirrors the exact Postgres CHECK constraints on bronze.raw_ohlcv so bad vendor
    candles are quarantined and logged instead of crashing an entire batch upsert.
    """
    if df.empty:
        return df.copy(), [
            {"check": "non_empty_batch", "severity": "ERROR", "message": "Empty OHLCV dataframe"}
        ]

    warnings: list[dict[str, Any]] = []
    work = df.copy()

    for col in ("open", "high", "low", "close"):
        work[col] = pd.to_numeric(work[col], errors="coerce")
    work["volume"] = pd.to_numeric(work["volume"], errors="coerce").fillna(0)

    null_mask = work[["ticker", "candle_ts", "open", "high", "low", "close"]].isna().any(axis=1)

    non_pos_mask = (
        (work["open"] <= 0)
        | (work["high"] <= 0)
        | (work["low"] <= 0)
        | (work["close"] <= 0)
        | (work["volume"] < 0)
    )

    row_max = work[["open", "close", "low"]].max(axis=1)
    row_min = work[["open", "close", "high"]].min(axis=1)
    envelope_bad_mask = (work["high"] < row_max) | (work["low"] > row_min)

    bad_mask = null_mask | non_pos_mask | envelope_bad_mask
    bad_count = int(bad_mask.sum())

    if bad_count > 0:
        sample_tickers = work.loc[bad_mask, "ticker"].dropna().unique().tolist()[:10]
        warnings.append(
            {
                "check": "ohlcv_invariants",
                "severity": "WARN",
                "dropped_rows": bad_count,
                "null_rows": int(null_mask.sum()),
                "non_positive_rows": int(non_pos_mask.sum()),
                "inverted_envelope_rows": int(envelope_bad_mask.sum()),
                "sample_tickers": sample_tickers,
            }
        )
        work = work.loc[~bad_mask].copy()

    work["volume"] = np.floor(work["volume"]).astype(np.int64)
    return work, warnings


def check_universe_completeness(
    df: pd.DataFrame,
    min_expected_tickers: int = 400,
) -> dict[str, Any] | None:
    """Flags silent vendor outages when fetched ticker coverage drops sharply."""
    observed = int(df["ticker"].nunique()) if not df.empty and "ticker" in df.columns else 0
    if observed < min_expected_tickers:
        return {
            "check": "universe_completeness",
            "severity": "WARN",
            "observed_tickers": observed,
            "min_expected_tickers": min_expected_tickers,
        }
    return None


def check_freshness(
    latest_ts: pd.Timestamp | datetime | None,
    max_age_minutes: float = 30.0,
    now_utc: datetime | None = None,
) -> tuple[bool, dict[str, Any] | None]:
    """
    Verifies latest market candle age against current UTC clock.
    Returns (is_fresh, warning_dict_or_none).
    """
    if latest_ts is None or pd.isna(latest_ts):
        return False, {
            "check": "freshness",
            "severity": "ERROR",
            "message": "No timestamps found in dataset",
        }

    ref_now = now_utc or datetime.now(timezone.utc)
    if ref_now.tzinfo is None:
        ref_now = ref_now.replace(tzinfo=timezone.utc)

    ts = pd.Timestamp(latest_ts)
    if ts.tzinfo is None:
        ts = ts.tz_localize(timezone.utc)
    else:
        ts = ts.tz_convert(timezone.utc)

    age_minutes = (ref_now - ts.to_pydatetime()).total_seconds() / 60.0
    if age_minutes > max_age_minutes:
        return False, {
            "check": "freshness",
            "severity": "ERROR",
            "latest_candle_utc": ts.isoformat(),
            "age_minutes": round(age_minutes, 2),
            "max_age_minutes": max_age_minutes,
        }

    return True, None
