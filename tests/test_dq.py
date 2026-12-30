from datetime import datetime, timezone

import pandas as pd

from oracle_core.dq import (
    check_freshness,
    check_universe_completeness,
    validate_and_clean_ohlcv,
)


def test_validate_and_clean_ohlcv_quarantines_corrupt_candles():
    df = pd.DataFrame(
        {
            "ticker": ["GOOD.NS", "INVERTED.NS", "ZERO.NS"],
            "candle_ts": pd.to_datetime(
                ["2026-12-29 04:00:00+00:00"] * 3
            ),
            "open": [100.0, 100.0, 0.0],
            "high": [105.0, 95.0, 10.0],   # INVERTED has high < low
            "low": [98.0, 99.0, 0.0],
            "close": [102.0, 97.0, 5.0],
            "volume": [1000, 500, 100],
        }
    )
    clean_df, warnings = validate_and_clean_ohlcv(df)
    assert len(clean_df) == 1
    assert clean_df.iloc[0]["ticker"] == "GOOD.NS"
    assert len(warnings) == 1
    assert warnings[0]["dropped_rows"] == 2
    assert warnings[0]["inverted_envelope_rows"] == 1


def test_universe_completeness_warns_below_threshold():
    df = pd.DataFrame({"ticker": ["RELIANCE.NS", "TCS.NS"]})
    warn = check_universe_completeness(df, min_expected_tickers=400)
    assert warn is not None
    assert warn["observed_tickers"] == 2


def test_freshness_flags_stale_data():
    now = datetime(2026, 12, 29, 5, 0, 0, tzinfo=timezone.utc)
    stale_bar = datetime(2026, 12, 29, 4, 0, 0, tzinfo=timezone.utc)
    is_fresh, warn = check_freshness(stale_bar, max_age_minutes=30.0, now_utc=now)
    assert is_fresh is False
    assert warn is not None
    assert warn["age_minutes"] == 60.0
