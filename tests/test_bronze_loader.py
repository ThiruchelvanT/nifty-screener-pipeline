import pandas as pd

from pipelines.bronze.loader import (
    detect_corporate_actions,
    filter_incremental_delta,
)


def test_detect_corporate_actions_flags_retroactive_split_over_2_pct():
    ts = pd.Timestamp("2026-12-29 18:30:00+00:00")
    watermarks = pd.DataFrame(
        {
            "ticker": ["SPLIT.NS", "NORMAL.NS"],
            "db_max_ts": [ts, ts],
            "db_close": [1000.0, 500.0],
        }
    )
    fetched = pd.DataFrame(
        {
            "ticker": ["SPLIT.NS", "NORMAL.NS"],
            "candle_ts": [ts, ts],
            "close": [500.0, 505.0],  # 50% drop (2:1 split) vs 1% dividend drift
        }
    )
    flagged = detect_corporate_actions(fetched, watermarks, drift_threshold=0.02)
    assert flagged == ["SPLIT.NS"]


def test_filter_incremental_delta_keeps_new_tickers_and_overlap_buffer():
    t_old = pd.Timestamp("2026-12-30 03:45:00+00:00")  # 09:15 IST (before 30m buffer)
    t_buf = pd.Timestamp("2026-12-30 04:15:00+00:00")  # 09:45 IST (within 30m of 10:15)
    t_wm = pd.Timestamp("2026-12-30 04:45:00+00:00")   # 10:15 IST (DB watermark)
    t_new = pd.Timestamp("2026-12-30 05:00:00+00:00")  # 10:30 IST (new candle)

    watermarks = pd.DataFrame(
        {"ticker": ["RELIANCE.NS"], "db_max_ts": [t_wm], "db_close": [2500.0]}
    )
    fetched = pd.DataFrame(
        {
            "ticker": [
                "RELIANCE.NS",
                "RELIANCE.NS",
                "RELIANCE.NS",
                "BRANDNEW.NS",
            ],
            "candle_ts": [t_old, t_buf, t_new, t_old],
            "close": [2490.0, 2495.0, 2510.0, 120.0],
        }
    )
    delta = filter_incremental_delta(fetched, watermarks, timeframe="15m")

    # t_old for RELIANCE.NS is dropped; t_buf, t_new, and BRANDNEW.NS are kept
    assert len(delta) == 3
    rel_ts = set(delta.loc[delta["ticker"] == "RELIANCE.NS", "candle_ts"])
    assert rel_ts == {t_buf, t_new}
    assert "BRANDNEW.NS" in set(delta["ticker"])
