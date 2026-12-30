from decimal import Decimal

import numpy as np
import pandas as pd
import pytest

from pipelines.silver.macro_transforms import (
    MACRO_OUTPUT_COLUMNS,
    transform_macro_partition,
)


def test_transform_macro_partition_handles_decimals_sorting_and_bounds():
    dates = pd.date_range("2026-01-01 18:30:00+00:00", periods=40, freq="D")
    # Deliberately shuffle input rows and pass Decimal closes (like Postgres JDBC)
    closes = [Decimal(str(100 + i + (i % 3))) for i in range(40)]
    volumes = [1000 if i % 2 == 0 else 800 for i in range(40)]
    nifty = [Decimal("250.00") if i != 10 else None for i in range(40)]

    pdf = pd.DataFrame(
        {
            "ticker": ["RELIANCE.NS"] * 40,
            "candle_ts": dates,
            "close": closes,
            "volume": volumes,
            "nifty_close": nifty,
        }
    ).iloc[::-1]  # Reversed order to verify chronological sorting

    out = transform_macro_partition(pdf)

    assert list(out.columns) == MACRO_OUTPUT_COLUMNS
    assert len(out) == 40
    assert out["candle_ts"].is_monotonic_increasing

    # Check warmup NaNs and strict [0, 100] bounds for Postgres CHECK constraints
    assert out["rsi_14"].iloc[:14].isna().all()
    valid_rsi = out["rsi_14"].dropna()
    assert ((valid_rsi >= 0.0) & (valid_rsi <= 100.0)).all()

    valid_k = out["stochrsi_k"].dropna()
    assert not valid_k.empty
    assert ((valid_k >= 0.0) & (valid_k <= 100.0)).all()

    # Missing benchmark on index 10 should forward-fill cleanly (no NaN)
    assert not out["rs_nifty"].isna().any()


def test_transform_macro_partition_flatline_stays_neutral():
    dates = pd.date_range("2026-01-01 18:30:00+00:00", periods=35, freq="D")
    pdf = pd.DataFrame(
        {
            "ticker": ["FLAT.NS"] * 35,
            "candle_ts": dates,
            "close": [150.0] * 35,
            "volume": [500] * 35,
            "nifty_close": [200.0] * 35,
        }
    )

    out = transform_macro_partition(pdf)
    assert np.allclose(out["rsi_14"].dropna(), 50.0)
    assert np.allclose(out["stochrsi_k"].dropna(), 50.0)
    assert out["nvi_black"].iloc[-1] == pytest.approx(1000.0)
    assert out["rs_nifty"].iloc[-1] == pytest.approx(750.0)


def test_transform_macro_partition_empty_returns_empty_schema():
    empty_in = pd.DataFrame(columns=["ticker", "candle_ts", "close", "volume", "nifty_close"])
    out = transform_macro_partition(empty_in)
    assert out.empty
    assert list(out.columns) == MACRO_OUTPUT_COLUMNS
