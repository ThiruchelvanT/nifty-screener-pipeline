"""
Pure per-ticker Pandas transformation for the 1D Macro Silver layer.
Executed inside PySpark's groupBy('ticker').applyInPandas(...) and unit-tested
directly in pytest without requiring a JVM.
"""

from __future__ import annotations

from typing import Final

import numpy as np
import pandas as pd

from oracle_core.indicators import (
    compute_macd,
    compute_nvi,
    compute_relative_strength,
    compute_stoch_rsi,
    compute_wilder_rsi,
)

MACRO_OUTPUT_COLUMNS: Final[list[str]] = [
    "ticker",
    "candle_ts",
    "close",
    "nvi_black",
    "nvi_red",
    "rs_nifty",
    "macd_black",
    "macd_red",
    "rsi_2",
    "rsi_14",
    "stochrsi_k",
    "stochrsi_d",
]

MACRO_SPARK_SCHEMA: Final[str] = (
    "ticker string, "
    "candle_ts timestamp, "
    "close double, "
    "nvi_black double, "
    "nvi_red double, "
    "rs_nifty double, "
    "macd_black double, "
    "macd_red double, "
    "rsi_2 double, "
    "rsi_14 double, "
    "stochrsi_k double, "
    "stochrsi_d double"
)


def transform_macro_partition(pdf: pd.DataFrame) -> pd.DataFrame:
    """
    Computes all 1D institutional macro indicators for a single ticker partition.
    Input columns required: ticker, candle_ts, close, volume, nifty_close.
    """
    if pdf.empty:
        return pd.DataFrame(columns=MACRO_OUTPUT_COLUMNS)

    work = (
        pdf.sort_values("candle_ts")
        .drop_duplicates(subset=["candle_ts"], keep="last")
        .reset_index(drop=True)
    )

    work["close"] = pd.to_numeric(work["close"], errors="coerce").astype(np.float64)
    work["volume"] = pd.to_numeric(work["volume"], errors="coerce").fillna(0.0).astype(np.float64)
    work["nifty_close"] = pd.to_numeric(work["nifty_close"], errors="coerce").astype(np.float64)

    close_series = work["close"]
    volume_series = work["volume"]

    # 1. Relative Strength vs NIFTYBEES.NS
    work["rs_nifty"] = compute_relative_strength(close_series, work["nifty_close"])

    # 2. MACD (12, 26, 9)
    work["macd_black"], work["macd_red"] = compute_macd(close_series)

    # 3. TradingView-parity Wilder RSI(14) & RSI(2)
    closes_np = close_series.to_numpy(dtype=np.float64)
    work["rsi_14"] = compute_wilder_rsi(closes_np, period=14)
    work["rsi_2"] = compute_wilder_rsi(closes_np, period=2)

    # 4. Stochastic RSI (14, 14, 3, 3) with neutral-50 flatline guard
    work["stochrsi_k"], work["stochrsi_d"] = compute_stoch_rsi(work["rsi_14"])

    # 5. Institutional NVI & EMA(255)
    work["nvi_black"], work["nvi_red"] = compute_nvi(closes_np, volume_series.to_numpy())

    # Replace +/-inf with NaN so Postgres staging merge maps them cleanly to NULL
    out = work[MACRO_OUTPUT_COLUMNS].replace([np.inf, -np.inf], np.nan)
    return out
