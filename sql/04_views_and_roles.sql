-- ============================================================
-- FILE: sql/04_views_and_roles.sql
-- PURPOSE: Serving views for the UI + least-privilege RBAC
--          role for the Streamlit dashboard.
-- ============================================================

-- 1. Latest Market Breadth Snapshot (Uses PK index directly)
CREATE OR REPLACE VIEW gold.v_market_breadth_latest AS
SELECT
    snapshot_ts,
    universe_size,
    elite_bulls,
    terminal_bears,
    elite_bullish_percentage,
    terminal_bearish_percentage,
    macro_toxicity_penalty,
    computed_at
FROM gold.market_breadth_history
ORDER BY snapshot_ts DESC
LIMIT 1;


-- 2. True Settled Win-Rate & PnL Scoreboard
CREATE OR REPLACE VIEW gold.v_ledger_scoreboard AS
SELECT
    COUNT(*) AS total_signals,
    COUNT(*) FILTER (WHERE outcome = 'WIN') AS total_wins,
    COUNT(*) FILTER (WHERE outcome = 'LOSS') AS total_losses,
    COALESCE(
        ROUND(
            (COUNT(*) FILTER (WHERE outcome = 'WIN')::numeric / NULLIF(COUNT(*), 0)) * 100.0,
            2
        ),
        0.00
    ) AS win_rate_pct,
    COALESCE(ROUND(AVG(pnl_percentage)::numeric, 2), 0.00) AS average_return_pct,
    COALESCE(ROUND(SUM(net_realized_pnl)::numeric, 2), 0.00) AS total_net_pnl_inr
FROM gold.trade_ledger
WHERE status = 'CLOSED';


-- 3. Least-Privilege Dashboard Role (Idempotent creation)
-- Note: Replace the password or set it via Neon Console / ALTER ROLE after running.
DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'oracle_ui_reader') THEN
        CREATE ROLE oracle_ui_reader LOGIN PASSWORD 'ORACLE@2345';
    END IF;
END
$$;

-- Schema traversal permissions
GRANT USAGE ON SCHEMA bronze, silver, gold, ops TO oracle_ui_reader;

-- Read-only access to all analytical layers
GRANT SELECT ON ALL TABLES IN SCHEMA bronze, silver, gold TO oracle_ui_reader;

-- Narrow config access: UI needs to read/update wallet seeds & data source toggle
-- (Zero write access to bronze, silver, gold, or ops.pipeline_runs!)
GRANT SELECT, INSERT, UPDATE ON ops.system_config TO oracle_ui_reader;
GRANT SELECT ON ops.pipeline_runs TO oracle_ui_reader;

-- Future-proofing: Automatically grant SELECT on new tables/views created later
-- (e.g., when dbt creates Gold models in Module 5)
ALTER DEFAULT PRIVILEGES IN SCHEMA bronze, silver, gold
    GRANT SELECT ON TABLES TO oracle_ui_reader;
