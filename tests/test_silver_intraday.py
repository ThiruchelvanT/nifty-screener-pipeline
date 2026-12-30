import numpy as np
import pandas as pd
import pytest

from pipelines.silver.intraday_transforms import (
    INTRADAY_OUTPUT_COLUMNS,
    calculate_trade_settlement,
    compute_macro_toxicity_penalty,
    sanitize_records_for_pg,
    transform_intraday_partition,
)


def test_transform_intraday_partition_computes_bounded_indicators():
    # 40 bars of 15m data across 2 IST sessions
    ts = pd.date_range("2026-12-29 03:45:00+00:00", periods=40, freq="15min")
    pdf = pd.DataFrame(
        {
            "candle_ts": ts,
            "high": [102.0 + i * 0.5 for i in range(40)],
            "low": [98.0 + i * 0.5 for i in range(40)],
            "close": [100.0 + i * 0.5 for i in range(40)],
            "volume": [1000 + i * 10 for i in range(40)],
            "nifty_close": [250.0] * 40,
        }
    )

    out = transform_intraday_partition(pdf, ticker="TCS.NS")
    assert list(out.columns) == INTRADAY_OUTPUT_COLUMNS
    assert len(out) == 40
    assert (out["ticker"] == "TCS.NS").all()
    assert out["vwap"].gt(0).all()
    assert ((out["rsi_14"].dropna() >= 0.0) & (out["rsi_14"].dropna() <= 100.0)).all()
    assert ((out["stochrsi_k"].dropna() >= 0.0) & (out["stochrsi_k"].dropna() <= 100.0)).all()


def test_macro_toxicity_penalty_tiers_and_50pt_cap():
    assert compute_macro_toxicity_penalty({}) == 0
    assert compute_macro_toxicity_penalty({"DX-Y.NYB": 0.2, "CL=F": 1.0, "INR=X": 0.1}) == 0
    # Moderate toxicity: DXY +0.6% (+10), Crude +2.0% (+10), INR +0.4% (+5) = 25
    assert compute_macro_toxicity_penalty({"DX-Y.NYB": 0.6, "CL=F": 2.0, "INR=X": 0.4}) == 25
    # Extreme shock: +20 + 20 + 10 = 50 (capped at 50)
    assert compute_macro_toxicity_penalty({"DX-Y.NYB": 2.0, "CL=F": 5.0, "INR=X": 1.2}) == 50


def test_calculate_trade_settlement_deducts_round_trip_slippage():
    # Buy 10 shares @ ₹100 (₹1,000 allocated), sell @ ₹110 (₹1,100 gross)
    # Round-trip 0.25% charges = (1000 + 1100) * 0.0025 = ₹5.25
    # Net PnL = (1100 - 1000) - 5.25 = ₹94.75 -> 9.48%
    res = calculate_trade_settlement(
        quantity=10,
        allocated_capital=1000.0,
        exit_price=110.0,
        slippage_rate=0.0025,
    )
    assert res["slippage_and_charges"] == pytest.approx(5.25)
    assert res["net_realized_pnl"] == pytest.approx(94.75)
    assert res["pnl_percentage"] == pytest.approx(9.48)


def test_sanitize_records_for_pg_maps_nan_and_inf_to_none():
    df = pd.DataFrame(
        {
            "ticker": ["INFY.NS"],
            "candle_ts": [pd.Timestamp("2026-12-30 04:00:00+00:00")],
            "close": [np.float64(1500.25)],
            "rsi_14": [np.nan],
            "vwap": [np.inf],
        }
    )
    records = sanitize_records_for_pg(df)
    assert len(records) == 1
    rec = records[0]
    assert rec["close"] == 1500.25
    assert isinstance(rec["close"], float)
    assert rec["rsi_14"] is None
    assert rec["vwap"] is None
