"""
Shared, TradingView-parity technical indicator library.
Pure functions only: zero DB calls, zero network I/O, deterministic outputs.
Imported identically by PySpark EOD (1D) and AWS Lambda Intraday (15m).
"""

from __future__ import annotations

import numpy as np
import pandas as pd

IST_TZ = "Asia/Kolkata"


def compute_wilder_rsi(
    close: pd.Series | np.ndarray,
    period: int = 14,
) -> np.ndarray:
    """
    Exact Wilder RMA RSI seeded with the initial `period`-bar SMA.
    - Returns NaN for warmup indices [0 .. period - 1].
    - Returns 50.0 on flatlines (avg_gain == 0 and avg_loss == 0) to avoid false extremes.
    - Clipped to [0.0, 100.0] to prevent IEEE-754 drift violating Postgres CHECK bounds.
    """
    if period < 1:
        raise ValueError(f"RSI period must be >= 1, got {period}")

    values = np.asarray(close, dtype=np.float64)
    n = len(values)
    rsi = np.full(n, np.nan, dtype=np.float64)
    if n <= period:
        return rsi

    deltas = np.diff(values)
    gains = np.where(deltas > 0.0, deltas, 0.0)
    losses = np.where(deltas < 0.0, -deltas, 0.0)

    avg_gain = float(np.mean(gains[:period]))
    avg_loss = float(np.mean(losses[:period]))

    def _calc(ag: float, al: float) -> float:
        if ag == 0.0 and al == 0.0:
            return 50.0
        if al == 0.0:
            return 100.0
        val = 100.0 - (100.0 / (1.0 + (ag / al)))
        return float(np.clip(val, 0.0, 100.0))

    rsi[period] = _calc(avg_gain, avg_loss)
    for i in range(period, len(deltas)):
        avg_gain = (avg_gain * (period - 1) + gains[i]) / period
        avg_loss = (avg_loss * (period - 1) + losses[i]) / period
        rsi[i + 1] = _calc(avg_gain, avg_loss)

    return rsi


def compute_macd(
    close: pd.Series,
    fast: int = 12,
    slow: int = 26,
    signal: int = 9,
) -> tuple[pd.Series, pd.Series]:
    """Standard recursive MACD (12, 26, 9) returning (macd_black, macd_red)."""
    close_f = close.astype(np.float64)
    ema_fast = close_f.ewm(span=fast, adjust=False).mean()
    ema_slow = close_f.ewm(span=slow, adjust=False).mean()
    macd_line = ema_fast - ema_slow
    signal_line = macd_line.ewm(span=signal, adjust=False).mean()
    return macd_line, signal_line


def compute_stoch_rsi(
    rsi: pd.Series,
    stoch_window: int = 14,
    k_smooth: int = 3,
    d_smooth: int = 3,
) -> tuple[pd.Series, pd.Series]:
    """
    Stochastic RSI (14, 14, 3, 3) with neutral 50.0 fallback on zero-range flatlines.
    Returns (stochrsi_k, stochrsi_d), clipped to [0.0, 100.0].
    """
    rsi_f = rsi.astype(np.float64)
    min_rsi = rsi_f.rolling(window=stoch_window, min_periods=stoch_window).min()
    max_rsi = rsi_f.rolling(window=stoch_window, min_periods=stoch_window).max()
    range_rsi = max_rsi - min_rsi

    is_flat = np.isclose(range_rsi, 0.0, atol=1e-12)
    with np.errstate(divide="ignore", invalid="ignore"):
        scaled = ((rsi_f - min_rsi) / range_rsi) * 100.0

    raw_stoch = np.where(
        range_rsi.isna(),
        np.nan,
        np.where(is_flat, 50.0, np.clip(scaled, 0.0, 100.0)),
    )

    k_line = (
        pd.Series(raw_stoch, index=rsi.index, dtype=np.float64)
        .rolling(window=k_smooth, min_periods=k_smooth)
        .mean()
        .clip(0.0, 100.0)
    )
    d_line = k_line.rolling(window=d_smooth, min_periods=d_smooth).mean().clip(0.0, 100.0)
    return k_line, d_line


def compute_intraday_vwap(
    df: pd.DataFrame,
    ts_col: str = "candle_ts",
) -> pd.Series:
    """
    Session-anchored daily VWAP reset at midnight IST (Asia/Kolkata).
    Returns NaN when cumulative session volume is 0 (satisfies Postgres vwap > 0 CHECK).
    Assumes `df` is sorted chronologically for a single ticker.
    """
    ts = pd.to_datetime(df[ts_col])
    if ts.dt.tz is None:
        ts_ist = ts.dt.tz_localize(IST_TZ)
    else:
        ts_ist = ts.dt.tz_convert(IST_TZ)

    session_dates = ts_ist.dt.date
    typical_price = (
        df["high"].astype(np.float64)
        + df["low"].astype(np.float64)
        + df["close"].astype(np.float64)
    ) / 3.0
    volume = df["volume"].astype(np.float64)

    cum_vol = volume.groupby(session_dates).cumsum()
    cum_tp_vol = (typical_price * volume).groupby(session_dates).cumsum()

    vwap = np.where(cum_vol > 0.0, cum_tp_vol / cum_vol, np.nan)
    return pd.Series(vwap, index=df.index, dtype=np.float64)


def compute_nvi(
    close: pd.Series | np.ndarray,
    volume: pd.Series | np.ndarray,
    ema_span: int = 255,
    seed: float = 1000.0,
) -> tuple[np.ndarray, np.ndarray]:
    """
    Institutional Negative Volume Index (NVI) and its EMA(255) signal line.
    Updates only on sessions where volume strictly decreases vs the prior bar.
    """
    closes = np.asarray(close, dtype=np.float64)
    volumes = np.asarray(volume, dtype=np.float64)
    n = len(closes)

    if n == 0:
        empty = np.array([], dtype=np.float64)
        return empty, empty

    nvi_black = np.empty(n, dtype=np.float64)
    nvi_black[0] = seed

    for i in range(1, n):
        if volumes[i] < volumes[i - 1] and closes[i - 1] > 0.0:
            pct_return = (closes[i] - closes[i - 1]) / closes[i - 1]
            nvi_black[i] = nvi_black[i - 1] * (1.0 + pct_return)
        else:
            nvi_black[i] = nvi_black[i - 1]

    nvi_red = (
        pd.Series(nvi_black, dtype=np.float64)
        .ewm(span=ema_span, adjust=False)
        .mean()
        .to_numpy(dtype=np.float64)
    )
    return nvi_black, nvi_red


def compute_relative_strength(
    close: pd.Series,
    benchmark_close: pd.Series,
    scale: float = 1000.0,
) -> pd.Series:
    """
    Relative Strength ratio vs benchmark (NIFTYBEES.NS), scaled by 1000.
    Forward-fills missing benchmark prints after chronological sort; returns NaN if <= 0.
    """
    c = close.astype(np.float64)
    b = pd.to_numeric(benchmark_close, errors="coerce").ffill().astype(np.float64)
    rs = np.where(b > 0.0, (c / b) * scale, np.nan)
    return pd.Series(rs, index=close.index, dtype=np.float64)
