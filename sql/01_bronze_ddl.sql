-- ============================================================
-- FILE: sql/01_bronze_ddl.sql
-- PURPOSE: Raw OHLCV ingestion vault for NSE equities, ETFs,
--          and global macro indices (DXY, Crude, USD/INR).
-- ============================================================

CREATE TABLE IF NOT EXISTS bronze.raw_ohlcv (
    ticker       TEXT NOT NULL,
    timeframe    TEXT NOT NULL,
    candle_ts    TIMESTAMPTZ NOT NULL,
    open         NUMERIC(14, 4) NOT NULL,
    high         NUMERIC(14, 4) NOT NULL,
    low          NUMERIC(14, 4) NOT NULL,
    close        NUMERIC(14, 4) NOT NULL,
    volume       BIGINT NOT NULL DEFAULT 0,
    data_source  TEXT NOT NULL,
    ingested_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),

    -- Composite PK ordered for equality-first access & zero-sort watermarks
    CONSTRAINT pk_bronze_raw_ohlcv
        PRIMARY KEY (timeframe, ticker, candle_ts),

    -- Domain constraints
    CONSTRAINT chk_bronze_timeframe
        CHECK (timeframe IN ('15m', '1d', '1d_macro_index')),
    CONSTRAINT chk_bronze_data_source
        CHECK (data_source IN ('YAHOO', 'FYERS')),

    -- OHLC Data Quality Guardrails
    CONSTRAINT chk_bronze_positive_prices
        CHECK (open > 0 AND high > 0 AND low > 0 AND close > 0),
    CONSTRAINT chk_bronze_high_valid
        CHECK (high >= GREATEST(open, close, low)),
    CONSTRAINT chk_bronze_low_valid
        CHECK (low <= LEAST(open, close, high)),
    CONSTRAINT chk_bronze_volume_non_negative
        CHECK (volume >= 0)
);

-- Secondary B-Tree index for cross-ticker time-window scans
-- (Lambda 14-day warmup & PySpark 1-year macro fetch)
CREATE INDEX IF NOT EXISTS idx_bronze_ohlcv_tf_ts
    ON bronze.raw_ohlcv (timeframe, candle_ts DESC);

