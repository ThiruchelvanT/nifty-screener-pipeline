"""
Market data vendor adapters (Yahoo Finance & Fyers API v3) plus
timezone-safe normalization and live partial-candle guards.
"""

from __future__ import annotations

import datetime
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Final
from zoneinfo import ZoneInfo

import pandas as pd

IST: Final[ZoneInfo] = ZoneInfo("Asia/Kolkata")
UTC: Final[ZoneInfo] = ZoneInfo("UTC")

BRONZE_COLUMNS: Final[list[str]] = [
    "ticker",
    "timeframe",
    "candle_ts",
    "open",
    "high",
    "low",
    "close",
    "volume",
    "data_source",
]


def normalize_candle_timestamps(
    df: pd.DataFrame,
    timeframe: str,
    from_utc_epoch: bool = False,
) -> pd.DataFrame:
    """
    Standardizes vendor timestamps to tz-aware UTC (ready for Postgres TIMESTAMPTZ).
    - 15m candles: exact UTC bar-open instant.
    - 1d / 1d_macro_index candles: normalized to 00:00:00 IST, converted to UTC,
      so Yahoo and Fyers always resolve to the exact same composite PK.
    """
    if df.empty:
        return df.copy()

    work = df.copy()
    if from_utc_epoch:
        ts = pd.to_datetime(work["candle_ts"], unit="s", utc=True)
    else:
        ts = pd.to_datetime(work["candle_ts"])
        if ts.dt.tz is None:
            default_tz = UTC if timeframe == "1d_macro_index" else IST
            ts = ts.dt.tz_localize(default_tz)
        ts = ts.dt.tz_convert(UTC)

    if timeframe in ("1d", "1d_macro_index"):
        ts = ts.dt.tz_convert(IST).dt.normalize().dt.tz_convert(UTC)

    work["candle_ts"] = ts
    return work


def drop_incomplete_intraday_candle(
    df: pd.DataFrame,
    now_utc: datetime.datetime | None = None,
) -> tuple[pd.DataFrame, int]:
    """
    Drops any currently-forming 15m candle during live NSE hours (09:15–15:30 IST).
    Accepts `now_utc` for deterministic unit testing.
    Returns (filtered_df, dropped_count).
    """
    if df.empty:
        return df.copy(), 0

    ref_utc = now_utc or datetime.datetime.now(UTC)
    if ref_utc.tzinfo is None:
        ref_utc = ref_utc.replace(tzinfo=UTC)
    now_ist = ref_utc.astimezone(IST)

    market_open = now_ist.replace(hour=9, minute=15, second=0, microsecond=0)
    market_close = now_ist.replace(hour=15, minute=30, second=0, microsecond=0)

    if now_ist.weekday() < 5 and market_open <= now_ist < market_close:
        current_bar_start_ist = now_ist.replace(
            minute=(now_ist.minute // 15) * 15,
            second=0,
            microsecond=0,
        )
        cutoff_utc = pd.Timestamp(current_bar_start_ist.astimezone(UTC))
        keep_mask = df["candle_ts"] < cutoff_utc
        dropped = int((~keep_mask).sum())
        return df.loc[keep_mask].copy(), dropped

    return df.copy(), 0


def fetch_via_fyers(
    symbols: list[str],
    timeframe: str,
    lookback_days: int,
    client_id: str,
    access_token: str,
    max_workers: int = 4,
) -> pd.DataFrame:
    """Rate-limited multi-threaded OHLCV fetcher for Fyers API v3 (NSE equities/ETFs)."""
    from fyers_apiv3 import fyersModel

    fyers = fyersModel.FyersModel(
        client_id=client_id,
        is_async=False,
        token=access_token,
        log_path="",
    )
    resolution = "15" if timeframe == "15m" else "D"
    today_ist = datetime.datetime.now(IST).date()
    end_str = today_ist.strftime("%Y-%m-%d")
    start_str = (today_ist - datetime.timedelta(days=lookback_days)).strftime("%Y-%m-%d")

    def _fetch_one(sym: str) -> pd.DataFrame | None:
        payload = {
            "symbol": f"NSE:{sym}-EQ",
            "resolution": resolution,
            "date_format": "1",
            "range_from": start_str,
            "range_to": end_str,
            "cont_flag": "1",
        }
        try:
            resp = fyers.history(data=payload)
            if resp.get("s") == "ok" and resp.get("candles"):
                sub = pd.DataFrame(
                    resp["candles"],
                    columns=["candle_ts", "open", "high", "low", "close", "volume"],
                )
                sub = normalize_candle_timestamps(sub, timeframe, from_utc_epoch=True)
                sub["ticker"] = f"{sym}.NS"
                sub["timeframe"] = timeframe
                sub["data_source"] = "FYERS"
                return sub[BRONZE_COLUMNS]
        except Exception as exc:
            print(f"⚠️ Fyers fetch failed for {sym}: {exc}")
        finally:
            time.sleep(0.12)  # Stay safely under Fyers 10 req/sec limit
        return None

    frames: list[pd.DataFrame] = []
    with ThreadPoolExecutor(max_workers=max_workers) as pool:
        futures = [pool.submit(_fetch_one, s) for s in symbols]
        for fut in as_completed(futures):
            res = fut.result()
            if res is not None and not res.empty:
                frames.append(res)

    return pd.concat(frames, ignore_index=True) if frames else pd.DataFrame(columns=BRONZE_COLUMNS)


def fetch_via_yahoo(
    tickers: list[str],
    timeframe: str,
    period: str,
    chunk_size: int = 50,
) -> pd.DataFrame:
    """
    Batched Yahoo Finance downloader supporting both NSE tickers (e.g. 'RELIANCE.NS')
    and global macro indices (e.g. 'CL=F', 'DX-Y.NYB').
    """
    import yfinance as yf

    yf_interval = "1d" if timeframe == "1d_macro_index" else timeframe

    frames: list[pd.DataFrame] = []

    try:
        from curl_cffi import requests as cffi_requests

        ghost_session = cffi_requests.Session(impersonate="chrome")
    except ImportError:
        ghost_session = None

    for idx in range(0, len(tickers), chunk_size):
        chunk = tickers[idx : idx + chunk_size]
        dl_kwargs = {
            "tickers": chunk,
            "period": period,
            "interval": yf_interval,
            "group_by": "ticker",
            "auto_adjust": True,
            "threads": True,
            "progress": False,
        }
        try:
            raw = (
                yf.download(**dl_kwargs, session=ghost_session)
                if ghost_session is not None
                else yf.download(**dl_kwargs)
            )
        except TypeError:
            raw = yf.download(**dl_kwargs)
        except Exception as exc:
            print(f"⚠️ Yahoo chunk {idx}-{idx + len(chunk)} failed: {exc}")
            continue

        if raw is None or raw.empty:
            continue

        if isinstance(raw.columns, pd.MultiIndex):
            lvl0 = set(raw.columns.get_level_values(0))
            for sym in chunk:
                if sym not in lvl0:
                    continue
                sub = raw[sym].dropna(subset=["Close"]).reset_index()
                if sub.empty:
                    continue
                frames.append(_format_yahoo_frame(sub, sym, timeframe))
        else:
            sub = raw.dropna(subset=["Close"]).reset_index()
            if not sub.empty:
                frames.append(_format_yahoo_frame(sub, chunk[0], timeframe))

        if idx + chunk_size < len(tickers):
            time.sleep(0.5)

    return pd.concat(frames, ignore_index=True) if frames else pd.DataFrame(columns=BRONZE_COLUMNS)


def _format_yahoo_frame(sub: pd.DataFrame, ticker: str, timeframe: str) -> pd.DataFrame:
    date_col = "Datetime" if "Datetime" in sub.columns else "Date"
    renamed = sub.rename(
        columns={
            date_col: "candle_ts",
            "Open": "open",
            "High": "high",
            "Low": "low",
            "Close": "close",
            "Volume": "volume",
        }
    )
    if "volume" not in renamed.columns:
        renamed["volume"] = 0
    normalized = normalize_candle_timestamps(renamed, timeframe, from_utc_epoch=False)
    normalized["ticker"] = ticker
    normalized["timeframe"] = timeframe
    normalized["data_source"] = "YAHOO"
    return normalized[BRONZE_COLUMNS]
