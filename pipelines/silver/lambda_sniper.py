"""
Serverless AWS Lambda Intraday Sniper Engine (v2).
Responsibilities per 15m cycle:
  1. Market-hours gate + Highlander concurrency lock (ops.system_config)
  2. 14-day Bronze 15m warmup read + DQ freshness & completeness checks
  3. Shared oracle_core 15m indicator math + incremental 3-bar upsert to silver.indicators_15m
  4. Global Macro Shield penalty scan from bronze.raw_ohlcv (1d_macro_index)
  5. 3:00 PM IST square-off + Omni-Matrix 1D & 15m execution (gold.trade_ledger)
  6. Append-only Market Breadth snapshot (gold.market_breadth_history)
  7. Post-commit Telegram alerts & structured JSON CloudWatch telemetry
"""

from __future__ import annotations

import json
import os
import time
from datetime import datetime
from typing import Final
from zoneinfo import ZoneInfo

import pandas as pd
import requests
from sqlalchemy import text
from sqlalchemy.engine import Connection

from oracle_core import (
    PipelineRunTracker,
    check_freshness,
    check_universe_completeness,
    get_engine,
)
from pipelines.silver.intraday_transforms import (
    calculate_trade_settlement,
    compute_macro_toxicity_penalty,
    sanitize_records_for_pg,
    transform_intraday_partition,
)

IST: Final[ZoneInfo] = ZoneInfo("Asia/Kolkata")
BENCHMARK_TICKER: Final[str] = "NIFTYBEES.NS"
SLIPPAGE_MACRO_1D: Final[float] = 0.0025  # 0.25% delivery STT/brokerage/slippage
SLIPPAGE_INTRADAY_15M: Final[float] = 0.0006  # 0.06% intraday brokerage/slippage
MAX_1D_POSITIONS: Final[int] = 30
INTRADAY_ALLOCATION_CAP: Final[float] = 25000.0

# ============================================================
# SQL STATEMENTS (All parameterized, aligned to Module 1 DDLs)
# ============================================================
ACQUIRE_LOCK_SQL = text("""
    UPDATE ops.system_config
    SET key_value = :lock_val, updated_at = NOW()
    WHERE key_name = 'SNIPER_EXECUTION_LOCK'
      AND (
          key_value = 'UNLOCKED'
          OR updated_at < NOW() - INTERVAL '4 minutes'
      )
""")

RELEASE_LOCK_SQL = text("""
    UPDATE ops.system_config
    SET key_value = 'UNLOCKED', updated_at = NOW()
    WHERE key_name = 'SNIPER_EXECUTION_LOCK'
""")

FETCH_BRONZE_15M_SQL = text("""
    SELECT ticker, candle_ts, open, high, low, close, volume
    FROM bronze.raw_ohlcv
    WHERE timeframe = '15m'
      AND candle_ts >= NOW() - INTERVAL '14 days'
""")

FETCH_MACRO_INDEX_RETURNS_SQL = text("""
    WITH ranked AS (
        SELECT
            ticker,
            close,
            ROW_NUMBER() OVER (PARTITION BY ticker ORDER BY candle_ts DESC) AS rn
        FROM bronze.raw_ohlcv
        WHERE timeframe = '1d_macro_index'
          AND candle_ts >= NOW() - INTERVAL '15 days'
    )
    SELECT
        cur.ticker,
        ROUND(
            (((cur.close - prev.close) / NULLIF(prev.close, 0)) * 100.0)::numeric,
            4
        ) AS pct_chg
    FROM ranked cur
    JOIN ranked prev ON cur.ticker = prev.ticker
    WHERE cur.rn = 1 AND prev.rn = 2
""")

UPSERT_SILVER_15M_SQL = text("""
    INSERT INTO silver.indicators_15m (
        ticker, candle_ts, close, vwap, rs_nifty,
        macd_black, macd_red, rsi_2, rsi_14,
        stochrsi_k, stochrsi_d, computed_at
    )
    VALUES (
        :ticker, :candle_ts, ROUND(CAST(:close AS NUMERIC), 4), :vwap, :rs_nifty,
        :macd_black, :macd_red, :rsi_2, :rsi_14,
        :stochrsi_k, :stochrsi_d, NOW()
    )
    ON CONFLICT (ticker, candle_ts) DO UPDATE SET
        close       = EXCLUDED.close,
        vwap        = EXCLUDED.vwap,
        rs_nifty    = EXCLUDED.rs_nifty,
        macd_black  = EXCLUDED.macd_black,
        macd_red    = EXCLUDED.macd_red,
        rsi_2       = EXCLUDED.rsi_2,
        rsi_14      = EXCLUDED.rsi_14,
        stochrsi_k  = EXCLUDED.stochrsi_k,
        stochrsi_d  = EXCLUDED.stochrsi_d,
        computed_at = NOW()
""")

FETCH_WALLET_STATS_SQL = text("""
    SELECT
        COALESCE(
            (
                SELECT key_value::numeric
                FROM ops.system_config
                WHERE key_name = 'STARTING_MACRO_CAPITAL'
            ),
            100000.0
        ) AS seed_macro,
        COALESCE(
            (
                SELECT key_value::numeric
                FROM ops.system_config
                WHERE key_name = 'STARTING_INTRADAY_CAPITAL'
            ),
            50000.0
        ) AS seed_id,
        COALESCE(
            SUM(net_realized_pnl) FILTER (
                WHERE strategy_timeframe = '1d' AND status = 'CLOSED'
            ),
            0.0
        ) AS pnl_macro,
        COALESCE(
            SUM(allocated_capital) FILTER (
                WHERE strategy_timeframe = '1d' AND status = 'OPEN'
            ),
            0.0
        ) AS inv_macro,
        COALESCE(
            SUM(net_realized_pnl) FILTER (
                WHERE strategy_timeframe = '15m' AND status = 'CLOSED'
            ),
            0.0
        ) AS pnl_id,
        COALESCE(
            SUM(allocated_capital) FILTER (
                WHERE strategy_timeframe = '15m' AND status = 'OPEN'
            ),
            0.0
        ) AS inv_id,
        COUNT(*) FILTER (WHERE strategy_timeframe = '1d' AND status = 'OPEN') AS open_1d_count
    FROM gold.trade_ledger
""")

OMNI_MATRIX_SCORING_SQL = text("""
    WITH recent_15m AS (
        SELECT
            ticker, close, candle_ts, rsi_2, rsi_14, stochrsi_k, stochrsi_d,
            macd_black, macd_red, vwap, rs_nifty,
            ROW_NUMBER() OVER (PARTITION BY ticker ORDER BY candle_ts DESC) AS rn,
            MIN(rsi_2) OVER (
                PARTITION BY ticker ORDER BY candle_ts DESC
                ROWS BETWEEN CURRENT ROW AND 3 FOLLOWING
            ) AS min_rsi_2,
            MIN(stochrsi_k) OVER (
                PARTITION BY ticker ORDER BY candle_ts DESC
                ROWS BETWEEN CURRENT ROW AND 3 FOLLOWING
            ) AS min_stoch_k
        FROM silver.indicators_15m
        WHERE candle_ts >= NOW() - INTERVAL '5 days'
    ),
    latest_15m AS (
        SELECT * FROM recent_15m WHERE rn = 1
    ),
    latest_1d AS (
        SELECT ticker, nvi_black, nvi_red, rsi_14, macd_black, macd_red, rs_nifty
        FROM (
            SELECT
                ticker, nvi_black, nvi_red, rsi_14, macd_black, macd_red, rs_nifty,
                ROW_NUMBER() OVER (PARTITION BY ticker ORDER BY candle_ts DESC) AS rn
            FROM silver.indicators_1d
            WHERE candle_ts >= NOW() - INTERVAL '15 days'
        ) sub
        WHERE rn = 1
    ),
    open_positions AS (
        SELECT
            ticker,
            BOOL_OR(strategy_timeframe = '1d')  AS has_open_1d,
            BOOL_OR(strategy_timeframe = '15m') AS has_open_15m
        FROM gold.trade_ledger
        WHERE status = 'OPEN'
        GROUP BY ticker
    ),
    scored AS (
        SELECT
            m.ticker,
            m.close,
            m.candle_ts,
            GREATEST(
                0,
                (
                    CASE WHEN d.nvi_black > d.nvi_red THEN 40 ELSE 0 END +
                    CASE WHEN d.rsi_14 > 50 THEN 20 ELSE 0 END +
                    CASE WHEN d.macd_black > d.macd_red THEN 20 ELSE 0 END +
                    CASE WHEN m.rs_nifty > d.rs_nifty THEN 20 ELSE 0 END
                ) - :penalty
            ) AS buy_long_term_score,
            GREATEST(
                0,
                (
                    CASE WHEN d.nvi_black > d.nvi_red THEN 10 ELSE 0 END +
                    CASE WHEN m.macd_black > m.macd_red THEN 20 ELSE 0 END +
                    CASE WHEN m.rsi_14 > 45 THEN 20 ELSE 0 END +
                    CASE WHEN m.min_rsi_2 < 15 AND m.min_stoch_k < 20 THEN 20 ELSE 0 END +
                    CASE WHEN m.close > m.vwap THEN 30 ELSE 0 END
                ) - (:penalty / 2)
            ) AS buy_intraday_score,
            CASE
                WHEN COALESCE(p.has_open_1d, FALSE)
                    AND d.rsi_14 > 70
                    AND d.macd_black < d.macd_red
                THEN 100 ELSE 0
            END AS sell_harvest_1d,
            CASE
                WHEN COALESCE(p.has_open_1d, FALSE)
                    AND d.macd_black < d.macd_red
                    AND d.nvi_black < d.nvi_red
                THEN 100 ELSE 0
            END AS sell_evac_1d,
            CASE
                WHEN COALESCE(p.has_open_15m, FALSE)
                    AND m.rsi_14 > 70
                    AND m.macd_black < m.macd_red
                THEN 100 ELSE 0
            END AS sell_harvest_15m,
            CASE
                WHEN COALESCE(p.has_open_15m, FALSE)
                    AND m.macd_black < m.macd_red
                    AND m.close < m.vwap
                THEN 100 ELSE 0
            END AS sell_evac_15m
        FROM latest_15m m
        JOIN latest_1d d ON m.ticker = d.ticker
        LEFT JOIN open_positions p ON m.ticker = p.ticker
    )
    SELECT *
    FROM scored
    WHERE buy_long_term_score >= 75
       OR buy_intraday_score >= 80
       OR sell_harvest_1d >= 100
       OR sell_evac_1d >= 100
       OR sell_harvest_15m >= 100
       OR sell_evac_15m >= 100
    ORDER BY buy_long_term_score DESC, buy_intraday_score DESC
""")

INSERT_OPEN_TRADE_SQL = text("""
    INSERT INTO gold.trade_ledger (
        ticker, strategy_timeframe, entry_ts, entry_signal,
        entry_score, entry_price, quantity, allocated_capital, status
    )
    SELECT
        :ticker, :tf, :entry_ts, :entry_signal,
        :entry_score, ROUND(CAST(:entry_price AS NUMERIC), 4),
        :quantity, ROUND(CAST(:allocated_capital AS NUMERIC), 2), 'OPEN'
    WHERE NOT EXISTS (
        SELECT 1
        FROM gold.trade_ledger
        WHERE ticker = :ticker
          AND strategy_timeframe = :tf
          AND status = 'CLOSED'
          AND DATE(exit_ts AT TIME ZONE 'Asia/Kolkata') =
              DATE(CAST(:entry_ts AS TIMESTAMPTZ) AT TIME ZONE 'Asia/Kolkata')
    )
    ON CONFLICT (ticker, strategy_timeframe) WHERE status = 'OPEN' DO NOTHING
""")

UPSERT_BREADTH_SQL = text("""
    WITH latest_1d AS (
        SELECT ticker, nvi_black, nvi_red
        FROM (
            SELECT ticker, nvi_black, nvi_red,
                   ROW_NUMBER() OVER (PARTITION BY ticker ORDER BY candle_ts DESC) AS rn
            FROM silver.indicators_1d
            WHERE candle_ts >= NOW() - INTERVAL '15 days'
        ) sub WHERE rn = 1
    ),
    latest_15m AS (
        SELECT
            ticker, candle_ts, rsi_14, rsi_2,
            stochrsi_k, stochrsi_d, macd_black, macd_red
        FROM (
            SELECT
                ticker, candle_ts, rsi_14, rsi_2,
                stochrsi_k, stochrsi_d, macd_black, macd_red,
                ROW_NUMBER() OVER (PARTITION BY ticker ORDER BY candle_ts DESC) AS rn
            FROM silver.indicators_15m
            WHERE candle_ts >= NOW() - INTERVAL '5 days'
        ) sub WHERE rn = 1
    ),
    breadth_scan AS (
        SELECT
            m.ticker,
            m.candle_ts,
            (
                CASE WHEN d.nvi_black > d.nvi_red THEN 1 ELSE 0 END +
                CASE WHEN m.macd_black > m.macd_red THEN 1 ELSE 0 END +
                CASE WHEN m.rsi_14 > 45 THEN 1 ELSE 0 END +
                CASE
                    WHEN m.rsi_2 < 5 AND m.stochrsi_k < 10 AND m.stochrsi_d < 10
                    THEN 1 ELSE 0
                END
            ) AS confluence_score
        FROM latest_15m m
        JOIN latest_1d d ON m.ticker = d.ticker
    ),
    agg AS (
        SELECT
            MAX(candle_ts) AS snapshot_ts,
            COUNT(*) AS universe_size,
            COUNT(*) FILTER (WHERE confluence_score = 4) AS elite_bulls,
            COUNT(*) FILTER (WHERE confluence_score = 0) AS terminal_bears
        FROM breadth_scan
    )
    INSERT INTO gold.market_breadth_history (
        snapshot_ts, universe_size, elite_bulls, terminal_bears,
        elite_bullish_percentage, terminal_bearish_percentage,
        macro_toxicity_penalty, computed_at
    )
    SELECT
        snapshot_ts,
        universe_size,
        elite_bulls,
        terminal_bears,
        COALESCE(ROUND((elite_bulls::numeric / NULLIF(universe_size, 0)) * 100.0, 2), 0.00),
        COALESCE(ROUND((terminal_bears::numeric / NULLIF(universe_size, 0)) * 100.0, 2), 0.00),
        :penalty,
        NOW()
    FROM agg
    WHERE snapshot_ts IS NOT NULL
    ON CONFLICT (snapshot_ts) DO UPDATE SET
        universe_size               = EXCLUDED.universe_size,
        elite_bulls                 = EXCLUDED.elite_bulls,
        terminal_bears              = EXCLUDED.terminal_bears,
        elite_bullish_percentage    = EXCLUDED.elite_bullish_percentage,
        terminal_bearish_percentage = EXCLUDED.terminal_bearish_percentage,
        macro_toxicity_penalty      = EXCLUDED.macro_toxicity_penalty,
        computed_at                 = NOW()
""")


def send_telegram_signal(message: str) -> None:
    bot_token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
    if not bot_token or not chat_id:
        return

    url = f"https://api.telegram.org/bot{bot_token}/sendMessage"
    try:
        resp = requests.post(
            url,
            json={"chat_id": chat_id, "text": message, "parse_mode": "Markdown"},
            timeout=5,
        )
        if resp.status_code != 200:
            print(json.dumps({"event": "telegram_rejected", "body": resp.text}))
    except Exception as exc:
        print(json.dumps({"event": "telegram_error", "error": str(exc)}))


def settle_open_position(
    conn: Connection,
    ticker: str,
    strategy_tf: str,
    exit_price: float,
    exit_ts: datetime,
    exit_signal: str,
    slippage_rate: float,
) -> dict | None:
    """Atomically settles the single OPEN trade for (ticker, strategy_tf)."""
    row = conn.execute(
        text("""
            SELECT trade_id, quantity, allocated_capital
            FROM gold.trade_ledger
            WHERE ticker = :ticker
              AND strategy_timeframe = :tf
              AND status = 'OPEN'
        """),
        {"ticker": ticker, "tf": strategy_tf},
    ).mappings().first()

    if not row:
        return None

    settled = calculate_trade_settlement(
        quantity=int(row["quantity"]),
        allocated_capital=float(row["allocated_capital"]),
        exit_price=exit_price,
        slippage_rate=slippage_rate,
    )

    conn.execute(
        text("""
            UPDATE gold.trade_ledger
            SET status               = 'CLOSED',
                exit_ts              = GREATEST(entry_ts, CAST(:exit_ts AS TIMESTAMPTZ)),
                exit_signal          = :exit_signal,
                exit_price           = ROUND(CAST(:exit_price AS NUMERIC), 4),
                slippage_and_charges = :charges,
                net_realized_pnl     = :net_pnl,
                pnl_percentage       = :pct_pnl,
                updated_at           = NOW()
            WHERE trade_id = :trade_id
        """),
        {
            "exit_ts": exit_ts,
            "exit_signal": exit_signal,
            "exit_price": exit_price,
            "charges": settled["slippage_and_charges"],
            "net_pnl": settled["net_realized_pnl"],
            "pct_pnl": settled["pnl_percentage"],
            "trade_id": row["trade_id"],
        },
    )
    return {"trade_id": row["trade_id"], **settled}


def lambda_handler(event: dict, context) -> dict:
    start_ts = time.time()
    ist_now = datetime.now(IST)

    # 1. Weekend & Market-Hours Gates (Exit fast before touching DB)
    if ist_now.weekday() >= 5:
        return {"statusCode": 200, "body": f"Market closed ({ist_now.strftime('%A')})."}

    hour_dec = ist_now.hour + (ist_now.minute / 60.0)
    if not (9.25 <= hour_dec <= 16.00):
        return {"statusCode": 200, "body": "Outside NSE market window."}

    is_intraday_golden_window = 9.50 <= hour_dec <= 14.75
    request_id = getattr(context, "aws_request_id", "local-invoke")
    engine = get_engine(driver="pg8000")

    # 2. Highlander Concurrency Guard (4-minute stale expiry; pairs with Reserved Concurrency=1)
    with engine.begin() as conn:
        lock_res = conn.execute(ACQUIRE_LOCK_SQL, {"lock_val": f"LOCKED:{request_id}"})
        if lock_res.rowcount == 0:
            return {"statusCode": 429, "body": "Duplicate invocation blocked by Highlander lock."}

    pending_alerts: list[str] = []
    metrics = {"buys_1d": 0, "buys_15m": 0, "exits_1d": 0, "exits_15m": 0, "penalty": 0}

    try:
        with PipelineRunTracker(engine, job_name="sniper_lambda", timeframe="15m") as run:
            # 3. Fetch 14-day Bronze 15m warmup batch + DQ Gates
            with engine.connect() as conn:
                df = pd.read_sql(FETCH_BRONZE_15M_SQL, conn)
                macro_rows = conn.execute(FETCH_MACRO_INDEX_RETURNS_SQL).fetchall()

            run.rows_read = len(df)
            if df.empty:
                run.mark_skipped("No 15m candles in bronze.raw_ohlcv.")
                return {"statusCode": 200, "body": "No 15m data."}

            df["candle_ts"] = pd.to_datetime(df["candle_ts"], utc=True)

            run.add_warning(check_universe_completeness(df, min_expected_tickers=400))
            is_fresh, fresh_warn = check_freshness(df["candle_ts"].max(), max_age_minutes=30.0)
            if not is_fresh and hour_dec <= 15.50:
                run.add_warning(fresh_warn)
                run.mark_skipped("Aborted scoring: Bronze 15m feed is stale (>30m).")
                print(json.dumps({"event": "sniper_aborted_stale", "warning": fresh_warn}))
                return {"statusCode": 200, "body": "Stale Bronze 15m data; aborted safely."}

            # 4. Compute 15m Indicators via Shared oracle_core Math
            nifty_proxy = (
                df.loc[df["ticker"] == BENCHMARK_TICKER, ["candle_ts", "close"]]
                .drop_duplicates(subset=["candle_ts"], keep="last")
                .rename(columns={"close": "nifty_close"})
            )
            merged = df.merge(nifty_proxy, on="candle_ts", how="left")

            frames = [
                transform_intraday_partition(grp, ticker=str(tkr))
                for tkr, grp in merged.groupby("ticker", sort=False)
            ]
            micro_df = pd.concat(frames, ignore_index=True)

            # Incremental Upsert: Only trailing 3 candles per ticker (~1,500 rows vs ~35,000!)
            delta_silver = (
                micro_df.sort_values("candle_ts")
                .groupby("ticker", as_index=False)
                .tail(3)
                .copy()
            )
            upsert_records = sanitize_records_for_pg(delta_silver)

            with engine.begin() as conn:
                for i in range(0, len(upsert_records), 500):
                    conn.execute(UPSERT_SILVER_15M_SQL, upsert_records[i : i + 500])
            run.rows_written = len(upsert_records)

            # 5. Global Macro Shield Penalty
            macro_pct = {str(r[0]): float(r[1]) for r in macro_rows if r[1] is not None}
            penalty = compute_macro_toxicity_penalty(macro_pct)
            metrics["penalty"] = penalty

            # 6. 3:00 PM IST Auto-Square-Off
            if hour_dec >= 15.00:
                with engine.begin() as conn:
                    open_15m = conn.execute(
                        text("""
                            WITH latest_p AS (
                                SELECT DISTINCT ON (ticker) ticker, close, candle_ts
                                FROM silver.indicators_15m
                                WHERE candle_ts >= NOW() - INTERVAL '3 days'
                                ORDER BY ticker, candle_ts DESC
                            )
                            SELECT g.ticker, lp.close, lp.candle_ts
                            FROM gold.trade_ledger g
                            JOIN latest_p lp ON g.ticker = lp.ticker
                            WHERE g.status = 'OPEN' AND g.strategy_timeframe = '15m'
                        """)
                    ).fetchall()
                    for sq_ticker, sq_close, sq_ts in open_15m:
                        res = settle_open_position(
                            conn=conn,
                            ticker=sq_ticker,
                            strategy_tf="15m",
                            exit_price=float(sq_close),
                            exit_ts=sq_ts,
                            exit_signal="SELL_AUTO_SQUAREOFF",
                            slippage_rate=SLIPPAGE_INTRADAY_15M,
                        )
                        if res:
                            metrics["exits_15m"] += 1

            # 7. Omni-Matrix Dual-Wallet Execution
            with engine.begin() as conn:
                w = conn.execute(FETCH_WALLET_STATS_SQL).mappings().one()
                macro_equity = float(w["seed_macro"]) + float(w["pnl_macro"])
                macro_cash = macro_equity - float(w["inv_macro"])
                id_equity = float(w["seed_id"]) + float(w["pnl_id"])
                id_cash = id_equity - float(w["inv_id"])

                capital_per_trade = macro_equity / MAX_1D_POSITIONS
                available_1d_slots = max(0, MAX_1D_POSITIONS - int(w["open_1d_count"]))

                targets = (
                    conn.execute(OMNI_MATRIX_SCORING_SQL, {"penalty": penalty})
                    .mappings()
                    .all()
                )

                for row in targets:
                    ticker = str(row["ticker"])
                    close_price = float(row["close"])
                    candle_ts = row["candle_ts"]
                    buy_lt = int(row["buy_long_term_score"])
                    buy_id = int(row["buy_intraday_score"])
                    exited_1d = False
                    exited_15m = False

                    # A. 1D Exits
                    if int(row["sell_evac_1d"]) >= 100 or int(row["sell_harvest_1d"]) >= 100:
                        is_evac = int(row["sell_evac_1d"]) >= 100
                        sig = "SELL_EVACUATION" if is_evac else "SELL_HARVEST"
                        res = settle_open_position(
                            conn=conn,
                            ticker=ticker,
                            strategy_tf="1d",
                            exit_price=close_price,
                            exit_ts=candle_ts,
                            exit_signal=sig,
                            slippage_rate=SLIPPAGE_MACRO_1D,
                        )
                        if res:
                            exited_1d = True
                            available_1d_slots += 1
                            metrics["exits_1d"] += 1
                            net_pct = res["pnl_percentage"]
                            net_inr = res["net_realized_pnl"]
                            pending_alerts.append(
                                f"🔴 *MACRO SELL ({sig})*\n"
                                f"*Stock:* {ticker} @ ₹{close_price:.2f}\n"
                                f"*Net PNL:* {net_pct:.2f}% (₹{net_inr:,.2f})"
                            )

                    # B. 15m Exits
                    if int(row["sell_evac_15m"]) >= 100 or int(row["sell_harvest_15m"]) >= 100:
                        is_evac_15m = int(row["sell_evac_15m"]) >= 100
                        sig = "SELL_EVACUATION" if is_evac_15m else "SELL_HARVEST"
                        res = settle_open_position(
                            conn=conn,
                            ticker=ticker,
                            strategy_tf="15m",
                            exit_price=close_price,
                            exit_ts=candle_ts,
                            exit_signal=sig,
                            slippage_rate=SLIPPAGE_INTRADAY_15M,
                        )
                        if res:
                            exited_15m = True
                            metrics["exits_15m"] += 1

                    # C. 1D Buy Gate
                    if not exited_1d and buy_lt >= 75 and (9.50 <= hour_dec <= 15.50):
                        if available_1d_slots > 0 and macro_cash >= close_price > 0:
                            qty = int(min(capital_per_trade, macro_cash) // close_price)
                            if qty > 0:
                                invested = round(qty * close_price, 2)
                                ins = conn.execute(
                                    INSERT_OPEN_TRADE_SQL,
                                    {
                                        "ticker": ticker,
                                        "tf": "1d",
                                        "entry_ts": candle_ts,
                                        "entry_signal": "LONG_TERM_BULL",
                                        "entry_score": buy_lt,
                                        "entry_price": close_price,
                                        "quantity": qty,
                                        "allocated_capital": invested,
                                    },
                                )
                                if ins.rowcount > 0:
                                    available_1d_slots -= 1
                                    macro_cash -= invested
                                    metrics["buys_1d"] += 1
                                    pending_alerts.append(
                                        f"🟢 *MACRO BUY* | {ticker} (Score {buy_lt}/100)\n"
                                        f"Entry: ₹{close_price:.2f} | ₹{invested:,.2f} ({qty} qty)"
                                    )

                    # D. 15m Buy Gate
                    if not exited_15m and buy_id >= 80 and is_intraday_golden_window:
                        if id_cash >= close_price > 0:
                            qty = int(min(INTRADAY_ALLOCATION_CAP, id_cash) // close_price)
                            if qty > 0:
                                invested = round(qty * close_price, 2)
                                ins = conn.execute(
                                    INSERT_OPEN_TRADE_SQL,
                                    {
                                        "ticker": ticker,
                                        "tf": "15m",
                                        "entry_ts": candle_ts,
                                        "entry_signal": "INTRADAY_SNIPER",
                                        "entry_score": buy_id,
                                        "entry_price": close_price,
                                        "quantity": qty,
                                        "allocated_capital": invested,
                                    },
                                )
                                if ins.rowcount > 0:
                                    id_cash -= invested
                                    metrics["buys_15m"] += 1
                                    pending_alerts.append(
                                        f"⚡ *INTRADAY BUY* | {ticker} (Score {buy_id}/100)\n"
                                        f"Entry: ₹{close_price:.2f} | ₹{invested:,.2f} ({qty} qty)"
                                    )

            # 8. Append-Only Market Breadth Snapshot
            with engine.begin() as conn:
                conn.execute(UPSERT_BREADTH_SQL, {"penalty": penalty})

            summary = {
                "event": "sniper_lambda_complete",
                "run_id": run.run_id,
                "request_id": request_id,
                "rows_read": run.rows_read,
                "silver_rows_upserted": run.rows_written,
                "alerts_queued": len(pending_alerts),
                "duration_sec": round(time.time() - start_ts, 2),
                **metrics,
            }
            print(json.dumps(summary))

    finally:
        try:
            with engine.begin() as conn:
                conn.execute(RELEASE_LOCK_SQL)
        except Exception as exc:
            print(json.dumps({"event": "lock_release_failed", "error": str(exc)}))

    # Dispatch Telegram alerts ONLY after all DB transactions committed cleanly
    for msg in pending_alerts:
        send_telegram_signal(msg)

    return {"statusCode": 200, "body": json.dumps({"alerts": len(pending_alerts), **metrics})}
