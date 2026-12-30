"""
Pure analytical helpers for the 15m Intraday Silver layer & Sniper execution math.
Zero database or network I/O — 100% unit-testable in pytest.
"""

from __future__ import annotations

import math
from decimal import ROUND_HALF_UP, Decimal
from typing import Any, Final

import numpy as np
import pandas as pd

from oracle_core.indicators import (
    compute_intraday_vwap,
    compute_macd,
    compute_relative_strength,
    compute_stoch_rsi,
    compute_wilder_rsi,
)

INTRADAY_OUTPUT_COLUMNS: Final[list[str]] = [
    "ticker",
    "candle_ts",
    "close",
    "vwap",
    "rs_nifty",
    "macd_black",
    "macd_red",
    "rsi_2",
    "rsi_14",
    "stochrsi_k",
    "stochrsi_d",
]


def transform_intraday_partition(pdf: pd.DataFrame, ticker: str) -> pd.DataFrame:
    """
    Computes 15m institutional features for one ticker using shared oracle_core math.
    Required input columns: candle_ts, high, low, close, volume, nifty_close.
    """
    if pdf.empty:
        return pd.DataFrame(columns=INTRADAY_OUTPUT_COLUMNS)

    work = (
        pdf.sort_values("candle_ts")
        .drop_duplicates(subset=["candle_ts"], keep="last")
        .reset_index(drop=True)
    )
    work["ticker"] = ticker

    for col in ("high", "low", "close", "volume"):
        work[col] = pd.to_numeric(work[col], errors="coerce").astype(np.float64)
    work["volume"] = work["volume"].fillna(0.0)
    work["nifty_close"] = pd.to_numeric(work["nifty_close"], errors="coerce").astype(np.float64)

    close_series = work["close"]
    closes_np = close_series.to_numpy(dtype=np.float64)

    work["vwap"] = compute_intraday_vwap(work, ts_col="candle_ts")
    work["rs_nifty"] = compute_relative_strength(close_series, work["nifty_close"])
    work["macd_black"], work["macd_red"] = compute_macd(close_series)
    work["rsi_14"] = compute_wilder_rsi(closes_np, period=14)
    work["rsi_2"] = compute_wilder_rsi(closes_np, period=2)
    work["stochrsi_k"], work["stochrsi_d"] = compute_stoch_rsi(work["rsi_14"])

    out = work[INTRADAY_OUTPUT_COLUMNS].replace([np.inf, -np.inf], np.nan)
    return out


def compute_macro_toxicity_penalty(macro_pct_changes: dict[str, float]) -> int:
    """
    Computes the Global Macro Shield penalty (0..50 pts) from 1-day % changes
    of DXY ('DX-Y.NYB'), WTI Crude ('CL=F'), and USD/INR ('INR=X').
    Rising dollar, spiking crude, or a sharply weakening rupee tighten buy gates.
    """
    penalty = 0

    dxy_chg = macro_pct_changes.get("DX-Y.NYB", 0.0)
    if dxy_chg >= 1.0:
        penalty += 20
    elif dxy_chg >= 0.5:
        penalty += 10

    crude_chg = macro_pct_changes.get("CL=F", 0.0)
    if crude_chg >= 3.0:
        penalty += 20
    elif crude_chg >= 1.5:
        penalty += 10

    inr_chg = macro_pct_changes.get("INR=X", 0.0)
    if inr_chg >= 0.6:
        penalty += 10
    elif inr_chg >= 0.3:
        penalty += 5

    return min(50, max(0, int(penalty)))


def calculate_trade_settlement(
    quantity: int,
    allocated_capital: float,
    exit_price: float,
    slippage_rate: float,
) -> dict[str, float]:
    """
    Calculates round-trip brokerage/STT/slippage, net rupee PnL, and net % return
    using exact Decimal arithmetic (ROUND_HALF_UP, matching Postgres NUMERIC ROUND).
    """
    if quantity <= 0 or allocated_capital <= 0 or exit_price <= 0:
        raise ValueError("Settlement inputs (quantity, allocated_capital, exit_price) must be > 0.")

    alloc = Decimal(str(allocated_capital))
    exit_p = Decimal(str(exit_price))
    rate = Decimal(str(slippage_rate))
    two_dp = Decimal("0.01")

    gross_exit_value = Decimal(quantity) * exit_p
    charges = ((alloc + gross_exit_value) * rate).quantize(two_dp, rounding=ROUND_HALF_UP)
    net_rupee_pnl = (gross_exit_value - alloc - charges).quantize(two_dp, rounding=ROUND_HALF_UP)
    net_pct_pnl = ((net_rupee_pnl / alloc) * Decimal("100")).quantize(
        two_dp, rounding=ROUND_HALF_UP
    )

    return {
        "slippage_and_charges": float(charges),
        "net_realized_pnl": float(net_rupee_pnl),
        "pnl_percentage": float(net_pct_pnl),
    }



def sanitize_records_for_pg(df: pd.DataFrame) -> list[dict[str, Any]]:
    """
    Converts a DataFrame into pg8000/psycopg2-safe dicts:
      - NaN / Inf / pd.NA -> Python None (SQL NULL, never Postgres 'NaN')
      - pd.Timestamp -> native Python datetime
      - numpy scalars -> native Python float/int
    """
    records: list[dict[str, Any]] = []
    for row in df.to_dict(orient="records"):
        clean: dict[str, Any] = {}
        for k, v in row.items():
            if v is None or pd.isna(v):
                clean[k] = None
            elif isinstance(v, pd.Timestamp):
                clean[k] = v.to_pydatetime()
            elif isinstance(v, (float, np.floating)):
                fval = float(v)
                clean[k] = None if (math.isnan(fval) or math.isinf(fval)) else fval
            elif hasattr(v, "item"):
                clean[k] = v.item()
            else:
                clean[k] = v
        records.append(clean)
    return records
