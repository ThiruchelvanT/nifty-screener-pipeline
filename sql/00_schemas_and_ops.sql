-- ============================================================
-- FILE: sql/00_schemas_and_ops.sql
-- PURPOSE: Initialize Medallion schemas, runtime config, and
--          pipeline observability/audit tables.
-- ============================================================

-- 1. Logical Medallion Isolation
CREATE SCHEMA IF NOT EXISTS bronze;
CREATE SCHEMA IF NOT EXISTS silver;
CREATE SCHEMA IF NOT EXISTS gold;
CREATE SCHEMA IF NOT EXISTS ops;

-- 2. Runtime Configuration (Non-Secret Operational Flags & Seeds)
CREATE TABLE IF NOT EXISTS ops.system_config (
    key_name    TEXT PRIMARY KEY,
    key_value   TEXT NOT NULL,
    description TEXT,
    updated_at  TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- Idempotent default seeds (safe to re-run without overwriting live changes)
INSERT INTO ops.system_config (key_name, key_value, description)
VALUES
    ('ACTIVE_DATA_SOURCE',        'YAHOO',    'Active market data vendor: YAHOO or FYERS'),
    ('STARTING_MACRO_CAPITAL',    '100000',   'Seed capital (INR) for 1D macro paper portfolio'),
    ('STARTING_INTRADAY_CAPITAL', '50000',    'Seed capital (INR) for 15m intraday paper portfolio'),
    ('SNIPER_EXECUTION_LOCK',     'UNLOCKED', 'Fallback DB mutex for Lambda execution guard')
ON CONFLICT (key_name) DO NOTHING;

-- 3. Pipeline Observability & Audit Ledger
CREATE TABLE IF NOT EXISTS ops.pipeline_runs (
    run_id        BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    job_name      TEXT NOT NULL,
    timeframe     TEXT,
    started_at    TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    finished_at   TIMESTAMPTZ,
    status        TEXT NOT NULL DEFAULT 'RUNNING',
    rows_read     INTEGER NOT NULL DEFAULT 0,
    rows_written  INTEGER NOT NULL DEFAULT 0,
    dq_warnings   JSONB NOT NULL DEFAULT '[]'::jsonb,
    error_message TEXT,

    CONSTRAINT chk_pipeline_runs_timeframe
        CHECK (timeframe IS NULL OR timeframe IN ('15m', '1d', '1d_macro_index')),
    CONSTRAINT chk_pipeline_runs_status
        CHECK (status IN ('RUNNING', 'SUCCESS', 'FAILED', 'SKIPPED')),
    CONSTRAINT chk_pipeline_runs_counts
        CHECK (rows_read >= 0 AND rows_written >= 0),
    CONSTRAINT chk_pipeline_runs_timestamps
        CHECK (finished_at IS NULL OR finished_at >= started_at)
);

-- Fast lookup for: "What was the latest run / SLA of job X?"
CREATE INDEX IF NOT EXISTS idx_pipeline_runs_job_started
    ON ops.pipeline_runs (job_name, started_at DESC);

