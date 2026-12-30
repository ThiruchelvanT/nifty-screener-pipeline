import datetime
from zoneinfo import ZoneInfo

import pandas as pd

from pipelines.bronze.vendors import (
    drop_incomplete_intraday_candle,
    normalize_candle_timestamps,
)

UTC = ZoneInfo("UTC")


def test_daily_normalization_aligns_fyers_and_yahoo_to_same_pk():
    # Fyers daily bar for 2026-12-30 arrives as UTC midnight epoch (2026-12-30 00:00:00 UTC)
    fyers_epoch = int(datetime.datetime(2026, 12, 30, 0, 0, tzinfo=UTC).timestamp())
    fyers_df = pd.DataFrame({"candle_ts": [fyers_epoch]})
    fyers_norm = normalize_candle_timestamps(fyers_df, timeframe="1d", from_utc_epoch=True)

    # Yahoo daily bar for 2026-12-30 arrives as 2026-12-30 00:00:00+05:30
    yahoo_df = pd.DataFrame({"candle_ts": [pd.Timestamp("2026-12-30 00:00:00+05:30")]})
    yahoo_norm = normalize_candle_timestamps(yahoo_df, timeframe="1d", from_utc_epoch=False)

    # Both must resolve to the exact same TIMESTAMPTZ instant (2026-12-29 18:30:00+00:00)
    assert fyers_norm["candle_ts"].iloc[0] == yahoo_norm["candle_ts"].iloc[0]
    assert fyers_norm["candle_ts"].iloc[0] == pd.Timestamp("2026-12-29 18:30:00+00:00")


def test_intraday_normalization_preserves_exact_15m_utc_instant():
    # 09:30 IST = 04:00 UTC
    epoch = int(datetime.datetime(2026, 12, 30, 4, 0, tzinfo=UTC).timestamp())
    df = pd.DataFrame({"candle_ts": [epoch]})
    norm = normalize_candle_timestamps(df, timeframe="15m", from_utc_epoch=True)
    assert norm["candle_ts"].iloc[0] == pd.Timestamp("2026-12-30 04:00:00+00:00")


def test_drop_incomplete_intraday_candle_during_live_nse_hours():
    # Simulated live time: Wednesday 10:22 IST (04:52 UTC)
    # #current forming bar starts 10:15 IST (04:45 UTC)
    now_utc = datetime.datetime(2026, 12, 30, 4, 52, tzinfo=UTC)
    df = pd.DataFrame(
        {
            "candle_ts": pd.to_datetime(
                [
                    "2026-12-30 04:15:00+00:00",  # 09:45 IST (closed -> keep)
                    "2026-12-30 04:30:00+00:00",  # 10:00 IST (closed -> keep)
                    "2026-12-30 04:45:00+00:00",  # 10:15 IST (forming -> DROP!)
                ]
            )
        }
    )
    filtered, dropped = drop_incomplete_intraday_candle(df, now_utc=now_utc)
    assert dropped == 1
    assert len(filtered) == 2


def test_drop_incomplete_intraday_candle_keeps_all_after_market_close():
    # Simulated time: Wednesday 16:00 IST (10:30 UTC) -> market closed, keep 15:15 IST bar
    now_utc = datetime.datetime(2026, 12, 30, 10, 30, tzinfo=UTC)
    df = pd.DataFrame(
        {"candle_ts": pd.to_datetime(["2026-12-30 09:45:00+00:00"])}  # 15:15 IST
    )
    filtered, dropped = drop_incomplete_intraday_candle(df, now_utc=now_utc)
    assert dropped == 0
    assert len(filtered) == 1
