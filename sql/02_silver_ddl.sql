-- ============================================================
-- FILE: sql/02_silver_ddl.sql
-- PURPOSE: Strictly separated Silver feature tables for 15m
--          intraday (AWS Lambda) and 1D macro (PySpark EOD).
-- ============================================================

-- 1. Intraday 15m Technical Features (Owned by AWS Lambda)
CREATE TABLE IF NOT EXISTS silver.indicators_15m (
    ticker       TEXT NOT NULL,
    candle_ts    TIMESTAMPTZ NOT NULL,
    close        NUMERIC(14, 4) NOT NULL,
    vwap         DOUBLE PRECISION,
    rs_nifty     DOUBLE PRECISION,
    macd_black   DOUBLE PRECISION,
    macd_red     DOUBLE PRECISION,
    rsi_2        DOUBLE PRECISION,
    rsi_14       DOUBLE PRECISION,
    stochrsi_k   DOUBLE PRECISION,
    stochrsi_d   DOUBLE PRECISION,
    computed_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),

    CONSTRAINT pk_silver_indicators_15m
        PRIMARY KEY (ticker, candle_ts),

    -- Mathematical Domain Guardrails (NULL allowed during warmup bars)
    CONSTRAINT chk_s15m_close_pos
        CHECK (close > 0),
    CONSTRAINT chk_s15m_vwap_pos
        CHECK (vwap IS NULL OR vwap > 0),
    CONSTRAINT chk_s15m_rsi_bounds
        CHECK (
            (rsi_2 IS NULL OR (rsi_2 >= 0 AND rsi_2 <= 100))
            AND (rsi_14 IS NULL OR (rsi_14 >= 0 AND rsi_14 <= 100))
        ),
    CONSTRAINT chk_s15m_stoch_bounds
        CHECK (
            (stochrsi_k IS NULL OR (stochrsi_k >= 0 AND stochrsi_k <= 100))
            AND (stochrsi_d IS NULL OR (stochrsi_d >= 0 AND stochrsi_d <= 100))
        )
);

-- Fast time-window lookups for Lambda scoring, Market Breadth & MAX(candle_ts) HUD
CREATE INDEX IF NOT EXISTS idx_silver_15m_ts_ticker
    ON silver.indicators_15m (candle_ts DESC, ticker);


-- 2. Daily Macro Features (Owned by PySpark EOD Engine)
CREATE TABLE IF NOT EXISTS silver.indicators_1d (
    ticker       TEXT NOT NULL,
    candle_ts    TIMESTAMPTZ NOT NULL,
    close        NUMERIC(14, 4) NOT NULL,
    nvi_black    DOUBLE PRECISION,
    nvi_red      DOUBLE PRECISION,
    rs_nifty     DOUBLE PRECISION,
    macd_black   DOUBLE PRECISION,
    macd_red     DOUBLE PRECISION,
    rsi_2        DOUBLE PRECISION,
    rsi_14       DOUBLE PRECISION,
    stochrsi_k   DOUBLE PRECISION,
    stochrsi_d   DOUBLE PRECISION,
    computed_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),

    CONSTRAINT pk_silver_indicators_1d
        PRIMARY KEY (ticker, candle_ts),

    CONSTRAINT chk_s1d_close_pos
        CHECK (close > 0),
    CONSTRAINT chk_s1d_rsi_bounds
        CHECK (
            (rsi_2 IS NULL OR (rsi_2 >= 0 AND rsi_2 <= 100))
            AND (rsi_14 IS NULL OR (rsi_14 >= 0 AND rsi_14 <= 100))
        ),
    CONSTRAINT chk_s1d_stoch_bounds
        CHECK (
            (stochrsi_k IS NULL OR (stochrsi_k >= 0 AND stochrsi_k <= 100))
            AND (stochrsi_d IS NULL OR (stochrsi_d >= 0 AND stochrsi_d <= 100))
        )
);

CREATE INDEX IF NOT EXISTS idx_silver_1d_ts_ticker
    ON silver.indicators_1d (candle_ts DESC, ticker);
