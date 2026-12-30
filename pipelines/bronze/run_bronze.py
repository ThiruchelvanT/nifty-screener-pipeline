"""
Unified CLI entrypoint for Bronze OHLCV ingestion.
Usage:
  python -m pipelines.bronze.run_bronze --mode 15m
  python -m pipelines.bronze.run_bronze --mode 1d
  python -m pipelines.bronze.run_bronze --mode macro_index
  python -m pipelines.bronze.run_bronze --mode macro_index --dry-run
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from typing import Final

import pandas as pd

from oracle_core import (
    PipelineRunTracker,
    check_universe_completeness,
    get_engine,
    validate_and_clean_ohlcv,
)
from pipelines.bronze.loader import (
    detect_corporate_actions,
    fetch_watermarks,
    filter_incremental_delta,
    get_active_data_source,
    upsert_bronze_ohlcv,
)
from pipelines.bronze.universe import fetch_nse_symbols, get_macro_index_tickers
from pipelines.bronze.vendors import (
    BRONZE_COLUMNS,
    drop_incomplete_intraday_candle,
    fetch_via_fyers,
    fetch_via_yahoo,
)

MODE_CONFIG: Final[dict[str, dict]] = {
    "15m": {
        "job_name": "bronze_15m",
        "timeframe": "15m",
        "yahoo_period": "5d",
        "fyers_lookback_days": 5,
        "min_tickers": 400,
    },
    "1d": {
        "job_name": "bronze_1d",
        "timeframe": "1d",
        "yahoo_period": "60d",
        "fyers_lookback_days": 60,
        "min_tickers": 400,
    },
    "macro_index": {
        "job_name": "bronze_macro_index",
        "timeframe": "1d_macro_index",
        "yahoo_period": "60d",
        "fyers_lookback_days": 60,
        "min_tickers": 3,
    },
}


def resolve_vendor(
    engine,
    mode: str,
) -> tuple[str, str | None, str | None, dict | None]:
    """
    Decides between FYERS and YAHOO cleanly without reading plaintext tokens from Postgres.
    Broker credentials must come from environment / AWS SSM / GitHub Secrets.
    """
    if mode == "macro_index":
        return "YAHOO", None, None, None

    requested = get_active_data_source(engine)
    if requested == "FYERS":
        client_id = os.getenv("FYERS_CLIENT_ID", "").strip()
        access_token = os.getenv("FYERS_ACCESS_TOKEN", "").strip()
        if client_id and access_token:
            return "FYERS", client_id, access_token, None
        return (
            "YAHOO",
            None,
            None,
            {
                "check": "vendor_failover",
                "severity": "WARN",
                "message": "FYERS requested in ops.system_config but env credentials missing; "
                "auto-failed over to YAHOO.",
            },
        )
    return "YAHOO", None, None, None


def run_ingestion(mode: str, dry_run: bool = False) -> dict:
    start_ts = time.time()
    cfg = MODE_CONFIG[mode]
    timeframe = cfg["timeframe"]
    engine = get_engine(driver="psycopg2")

    with PipelineRunTracker(engine, job_name=cfg["job_name"], timeframe=timeframe) as run:
        # 1. Resolve vendor & asset universe
        vendor, client_id, access_token, failover_warn = resolve_vendor(engine, mode)
        run.add_warning(failover_warn)

        if mode == "macro_index":
            tickers = get_macro_index_tickers()
            nse_symbols: list[str] = []
        else:
            nse_symbols, uni_warn = fetch_nse_symbols()
            run.add_warning(uni_warn)
            tickers = [f"{s}.NS" for s in nse_symbols]

        # 2. Fetch raw OHLCV from active vendor
        if vendor == "FYERS" and client_id and access_token:
            raw_df = fetch_via_fyers(
                symbols=nse_symbols,
                timeframe=timeframe,
                lookback_days=cfg["fyers_lookback_days"],
                client_id=client_id,
                access_token=access_token,
            )
        else:
            raw_df = fetch_via_yahoo(
                tickers=tickers,
                timeframe=timeframe,
                period=cfg["yahoo_period"],
            )

        run.rows_read = len(raw_df)
        if raw_df.empty:
            raise RuntimeError(f"Zero candles fetched for mode={mode} via vendor={vendor}.")

        # 3. Validate OHLC invariants & guard partial live candles
        clean_df, dq_warnings = validate_and_clean_ohlcv(raw_df)
        run.add_warnings(dq_warnings)

        dropped_live = 0
        if timeframe == "15m":
            clean_df, dropped_live = drop_incomplete_intraday_candle(clean_df)

        clean_df = clean_df.drop_duplicates(
            subset=["timeframe", "ticker", "candle_ts"],
            keep="last",
        )[BRONZE_COLUMNS]

        run.add_warning(
            check_universe_completeness(clean_df, min_expected_tickers=cfg["min_tickers"])
        )

        # 4. Watermark delta filter & 1D corporate-action split healing
        watermarks = fetch_watermarks(engine, timeframe=timeframe)
        split_tickers: list[str] = []
        backfill_df = pd.DataFrame(columns=BRONZE_COLUMNS)

        if mode == "1d" and vendor == "YAHOO":
            split_tickers = detect_corporate_actions(clean_df, watermarks)
            if split_tickers:
                run.add_warning(
                    {
                        "check": "corporate_action_backfill",
                        "severity": "INFO",
                        "tickers": split_tickers[:20],
                        "count": len(split_tickers),
                    }
                )
                raw_backfill = fetch_via_yahoo(
                    tickers=split_tickers,
                    timeframe="1d",
                    period="3y",
                    chunk_size=25,
                )
                if not raw_backfill.empty:
                    backfill_df, bf_warnings = validate_and_clean_ohlcv(raw_backfill)
                    run.add_warnings(bf_warnings)
                    backfill_df = backfill_df[BRONZE_COLUMNS]

        delta_df = filter_incremental_delta(clean_df, watermarks, timeframe=timeframe)
        if not backfill_df.empty:
            delta_df = pd.concat([delta_df, backfill_df], ignore_index=True)

        delta_df = delta_df.drop_duplicates(
            subset=["timeframe", "ticker", "candle_ts"],
            keep="last",
        )[BRONZE_COLUMNS]

        # 5. Atomic Postgres upsert
        if dry_run:
            run.mark_skipped(f"Dry run complete: {len(delta_df)} candidate rows validated.")
            written = 0
        else:
            written = upsert_bronze_ohlcv(engine, delta_df)
            run.rows_written = written

        summary = {
            "event": "bronze_ingestion_complete",
            "run_id": run.run_id,
            "mode": mode,
            "timeframe": timeframe,
            "vendor": vendor,
            "dry_run": dry_run,
            "rows_read": run.rows_read,
            "rows_written": written,
            "dropped_live_candles": dropped_live,
            "split_backfill_tickers": len(split_tickers),
            "dq_warning_count": len(run.dq_warnings),
            "duration_sec": round(time.time() - start_ts, 2),
        }
        print(json.dumps(summary))
        return summary


def main() -> int:
    parser = argparse.ArgumentParser(description="Run Bronze OHLCV ingestion pipeline.")
    parser.add_argument(
        "--mode",
        choices=list(MODE_CONFIG.keys()),
        required=True,
        help="Ingestion cadence: 15m (intraday), 1d (EOD macro), or macro_index (DXY/Crude/INR).",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Fetch, validate, and compute incremental delta without writing to bronze.raw_ohlcv.",
    )
    args = parser.parse_args()
    run_ingestion(mode=args.mode, dry_run=args.dry_run)
    return 0


if __name__ == "__main__":
    sys.exit(main())
