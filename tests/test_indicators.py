import numpy as np
import pandas as pd
import pytest

from oracle_core.indicators import (
    compute_intraday_vwap,
    compute_macd,
    compute_nvi,
    compute_relative_strength,
    compute_stoch_rsi,
    compute_wilder_rsi,
)


def test_wilder_rsi_flatline_is_neutral_50():
    closes = np.full(30, 100.0)
    rsi = compute_wilder_rsi(closes, period=14)
    assert np.isnan(rsi[:14]).all()
    assert np.allclose(rsi[14:], 50.0)


def test_wilder_rsi_monotonic_rise_is_100():
    closes = np.arange(1.0, 31.0)
    rsi = compute_wilder_rsi(closes, period=14)
    assert np.allclose(rsi[14:], 100.0)


def test_wilder_rsi_monotonic_drop_is_0():
    closes = np.arange(30.0, 0.0, -1.0)
    rsi = compute_wilder_rsi(closes, period=14)
    assert np.allclose(rsi[14:], 0.0)


def test_wilder_rsi_exact_manual_period_2():
    # Closes: [10, 12, 11, 13] -> deltas: [+2, -1, +2]
    # Seed at idx=2: avg_gain=(2+0)/2=1.0, avg_loss=(0+1)/2=0.5 -> RS=2 -> RSI=66.6667
    # Next at idx=3: avg_gain=(1*1+2)/2=1.5, avg_loss=(0.5*1+0)/2=0.25 -> RS=6 -> RSI=85.7143
    closes = np.array([10.0, 12.0, 11.0, 13.0])
    rsi = compute_wilder_rsi(closes, period=2)
    assert np.isnan(rsi[0]) and np.isnan(rsi[1])
    assert rsi[2] == pytest.approx(100.0 - 100.0 / 3.0, rel=1e-6)
    assert rsi[3] == pytest.approx(100.0 - 100.0 / 7.0, rel=1e-6)


def test_stoch_rsi_flatline_does_not_trigger_false_oversold():
    rsi_series = pd.Series([np.nan] * 14 + [50.0] * 25)
    k, d = compute_stoch_rsi(rsi_series)
    valid_k = k.dropna()
    valid_d = d.dropna()
    assert not valid_k.empty
    assert np.allclose(valid_k, 50.0)
    assert np.allclose(valid_d, 50.0)


def test_macd_constant_price_is_zero():
    closes = pd.Series([250.0] * 40)
    macd_black, macd_red = compute_macd(closes)
    assert np.allclose(macd_black, 0.0)
    assert np.allclose(macd_red, 0.0)


def test_intraday_vwap_resets_per_ist_session_and_guards_zero_volume():
    df = pd.DataFrame(
        {
            "candle_ts": pd.to_datetime(
                [
                    "2026-12-28 03:45:00+00:00",  # Day 1 09:15 IST
                    "2026-12-28 04:00:00+00:00",  # Day 1 09:30 IST
                    "2026-12-29 03:45:00+00:00",  # Day 2 09:15 IST (0 volume)
                    "2026-12-29 04:00:00+00:00",  # Day 2 09:30 IST
                ]
            ),
            "high": [103.0, 113.0, 200.0, 203.0],
            "low": [97.0, 107.0, 200.0, 197.0],
            "close": [100.0, 110.0, 200.0, 200.0],
            "volume": [100, 300, 0, 100],
        }
    )
    vwap = compute_intraday_vwap(df)
    assert vwap.iloc[0] == pytest.approx(100.0)
    # Day 1 bar 2: (100*100 + 110*300) / 400 = 107.5
    assert vwap.iloc[1] == pytest.approx(107.5)
    # Day 2 bar 1 has 0 cumulative volume -> NaN
    assert np.isnan(vwap.iloc[2])
    # Day 2 bar 2 resets cleanly to 200.0 (no bleed from Day 1!)
    assert vwap.iloc[3] == pytest.approx(200.0)


def test_nvi_updates_only_on_volume_decrease():
    closes = np.array([100.0, 110.0, 121.0, 133.1])
    volumes = np.array([1000, 1200, 800, 800])  # Only index 2 has vol < prev_vol
    nvi_black, nvi_red = compute_nvi(closes, volumes)
    assert nvi_black[0] == pytest.approx(1000.0)
    assert nvi_black[1] == pytest.approx(1000.0)  # Volume increased -> flat
    assert nvi_black[2] == pytest.approx(1100.0)  # +10% on lower volume -> +10%
    assert nvi_black[3] == pytest.approx(1100.0)  # Volume equal -> flat
    assert len(nvi_red) == 4


def test_relative_strength_ffills_benchmark():
    close = pd.Series([200.0, 220.0])
    bench = pd.Series([100.0, np.nan])
    rs = compute_relative_strength(close, bench)
    assert rs.iloc[0] == pytest.approx(2000.0)
    assert rs.iloc[1] == pytest.approx(2200.0)
