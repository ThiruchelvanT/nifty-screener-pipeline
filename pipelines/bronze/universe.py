"""
Asset universe registry for The Market Oracle.
Manages:
  - Dynamic Nifty 500 equity list (live from NSE archives with core fallback)
  - Core Indian ETFs (Nifty, Bank, IT, Gold, Silver, Liquid)
  - Global Macro Shield indices (DXY, WTI Crude, USD/INR)
"""

from __future__ import annotations

import io
from typing import Final

import pandas as pd
import requests

NSE_NIFTY500_URL: Final[str] = (
    "https://archives.nseindia.com/content/indices/ind_nifty500list.csv"
)

NSE_ETFS: Final[list[str]] = [
    "SILVERBEES",
    "GOLDBEES",
    "NIFTYBEES",
    "BANKBEES",
    "ITBEES",
    "LIQUIDBEES",
]

FALLBACK_CORE_EQUITIES: Final[list[str]] = [
    "RELIANCE",
    "TCS",
    "HDFCBANK",
    "ICICIBANK",
    "INFY",
]

# Global Macro Shield tickers (Yahoo Finance symbols -> stored under timeframe='1d_macro_index')
GLOBAL_MACRO_INDICES: Final[dict[str, str]] = {
    "DX-Y.NYB": "US Dollar Index (DXY)",
    "CL=F": "WTI Crude Oil Futures",
    "INR=X": "USD / INR Exchange Rate",
}


def fetch_nse_symbols(timeout_sec: int = 15) -> tuple[list[str], dict | None]:
    """
    Returns (unique_nse_symbols_without_suffix, optional_dq_warning).
    Falls back gracefully to core equities + ETFs if NSE archives are unreachable.
    """
    try:
        resp = requests.get(
            NSE_NIFTY500_URL,
            headers={"User-Agent": "Mozilla/5.0"},
            timeout=timeout_sec,
        )
        resp.raise_for_status()
        nifty_df = pd.read_csv(io.StringIO(resp.text))
        symbols = nifty_df["Symbol"].dropna().astype(str).str.strip().tolist()
        unique_symbols = list(dict.fromkeys(symbols + NSE_ETFS))
        return unique_symbols, None
    except Exception as exc:
        warning = {
            "check": "nse_universe_fetch",
            "severity": "WARN",
            "message": f"NSE archive fetch failed; using fallback core list: {exc}",
        }
        fallback = list(dict.fromkeys(FALLBACK_CORE_EQUITIES + NSE_ETFS))
        return fallback, warning


def get_macro_index_tickers() -> list[str]:
    """Returns Yahoo Finance symbols for Global Macro Shield ingestion."""
    return list(GLOBAL_MACRO_INDICES.keys())
