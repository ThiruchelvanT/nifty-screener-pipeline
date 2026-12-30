"""
PySpark EOD Macro Engine (Bronze 1D -> Silver silver.indicators_1d).
Uses a zero-downtime staging-table merge pattern so readers never see an empty table
and warmup NaNs convert safely to SQL NULL before hitting Postgres CHECK constraints.

Usage:
  python -m pipelines.silver.eod_macro_spark --lookback-days 420
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from typing import Final

from sqlalchemy import text

from oracle_core import PipelineRunTracker, get_engine, get_jdbc_config
from pipelines.silver.macro_transforms import (
    MACRO_SPARK_SCHEMA,
    transform_macro_partition,
)

BENCHMARK_TICKER: Final[str] = "NIFTYBEES.NS"
STAGING_TABLE: Final[str] = "silver._staging_indicators_1d"

# Atomic zero-downtime merge: converts Spark NaN -> SQL NULL and casts close -> NUMERIC(14,4)
MERGE_STAGING_SQL = text(f"""
    INSERT INTO silver.indicators_1d (
        ticker, candle_ts, close,
        nvi_black, nvi_red, rs_nifty,
        macd_black, macd_red, rsi_2, rsi_14,
        stochrsi_k, stochrsi_d, computed_at
    )
    SELECT
        ticker,
        candle_ts AT TIME ZONE 'UTC',
        ROUND(CAST(close AS NUMERIC), 4),
        NULLIF(nvi_black,  'NaN'::double precision),
        NULLIF(nvi_red,    'NaN'::double precision),
        NULLIF(rs_nifty,   'NaN'::double precision),
        NULLIF(macd_black, 'NaN'::double precision),
        NULLIF(macd_red,   'NaN'::double precision),
        NULLIF(rsi_2,      'NaN'::double precision),
        NULLIF(rsi_14,     'NaN'::double precision),
        NULLIF(stochrsi_k, 'NaN'::double precision),
        NULLIF(stochrsi_d, 'NaN'::double precision),
        NOW()
    FROM {STAGING_TABLE}
    WHERE close IS NOT NULL AND close > 0
    ON CONFLICT (ticker, candle_ts) DO UPDATE SET
        close       = EXCLUDED.close,
        nvi_black   = EXCLUDED.nvi_black,
        nvi_red     = EXCLUDED.nvi_red,
        rs_nifty    = EXCLUDED.rs_nifty,
        macd_black  = EXCLUDED.macd_black,
        macd_red    = EXCLUDED.macd_red,
        rsi_2       = EXCLUDED.rsi_2,
        rsi_14      = EXCLUDED.rsi_14,
        stochrsi_k  = EXCLUDED.stochrsi_k,
        stochrsi_d  = EXCLUDED.stochrsi_d,
        computed_at = NOW();
""")

DROP_STAGING_SQL = text(f"DROP TABLE IF EXISTS {STAGING_TABLE};")


def run_eod_macro(lookback_days: int = 420) -> dict:
    from pyspark.sql import SparkSession

    start_ts = time.time()
    engine = get_engine(driver="psycopg2")
    jdbc_url, jdbc_props = get_jdbc_config(fetchsize=10000)

    jar_path = os.getenv(
        "POSTGRES_JDBC_JAR",
        os.path.join(os.getcwd(), "jars", "postgresql-42.7.11.jar"),
    )

    with PipelineRunTracker(engine, job_name="silver_eod_spark", timeframe="1d") as run:
        spark = (
            SparkSession.builder.appName("OracleSilverEODMacro")
            .config("spark.jars", jar_path)
            .config("spark.sql.execution.arrow.pyspark.enabled", "true")
            .config("spark.sql.session.timeZone", "UTC")
            .getOrCreate()
        )

        try:
            # 1. Read 1D Bronze history (~420 days ensures full EMA(255) NVI convergence)
            bronze_subquery = (
                "(SELECT ticker, candle_ts, close, volume "
                "FROM bronze.raw_ohlcv "
                "WHERE timeframe = '1d' "
                f"AND candle_ts >= NOW() - INTERVAL '{int(lookback_days)} days') AS macro_bronze"
            )
            df = spark.read.jdbc(url=jdbc_url, table=bronze_subquery, properties=jdbc_props)
            rows_read = df.count()
            run.rows_read = rows_read

            if rows_read == 0:
                run.mark_skipped("No 1D Bronze rows found in lookback window.")
                return {"event": "silver_eod_skipped", "run_id": run.run_id}

            # 2. Broadcast-join benchmark close (NIFTYBEES.NS) for Relative Strength
            nifty_df = (
                df.filter(df.ticker == BENCHMARK_TICKER)
                .select("candle_ts", "close")
                .withColumnRenamed("close", "nifty_close")
            )
            if nifty_df.isEmpty():
                run.add_warning(
                    {
                        "check": "benchmark_present",
                        "severity": "WARN",
                        "message": f"Benchmark {BENCHMARK_TICKER} missing; rs_nifty will be NULL.",
                    }
                )

            joined_df = df.join(nifty_df, on="candle_ts", how="left")

            # 3. Distributed per-ticker indicator compute via shared oracle_core math
            macro_df = joined_df.groupBy("ticker").applyInPandas(
                transform_macro_partition,
                schema=MACRO_SPARK_SCHEMA,
            )

            # 4. Write to isolated staging table (zero impact on live readers)
            staging_props = jdbc_props.copy()
            staging_props["batchsize"] = "5000"
            macro_df.write.jdbc(
                url=jdbc_url,
                table=STAGING_TABLE,
                mode="overwrite",
                properties=staging_props,
            )
        finally:
            spark.stop()

        # 5. Atomic Postgres Merge (Staging -> silver.indicators_1d) + Cleanup
        with engine.begin() as conn:
            res = conn.execute(MERGE_STAGING_SQL)
            rows_written = res.rowcount if res.rowcount and res.rowcount > 0 else rows_read
            conn.execute(DROP_STAGING_SQL)

        run.rows_written = rows_written

        summary = {
            "event": "silver_eod_macro_complete",
            "run_id": run.run_id,
            "lookback_days": lookback_days,
            "rows_read": rows_read,
            "rows_written": rows_written,
            "duration_sec": round(time.time() - start_ts, 2),
        }
        print(json.dumps(summary))
        return summary


def main() -> int:
    parser = argparse.ArgumentParser(description="Run PySpark EOD 1D Silver macro engine.")
    parser.add_argument(
        "--lookback-days",
        type=int,
        default=420,
        help="Calendar lookback window from bronze.raw_ohlcv (default: 420 for EMA-255 NVI).",
    )
    args = parser.parse_args()
    run_eod_macro(lookback_days=args.lookback_days)
    return 0


if __name__ == "__main__":
    sys.exit(main())
