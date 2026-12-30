-- ============================================================
-- FILE: sql/03_gold_ddl.sql
-- PURPOSE: Stateful Gold execution ledger (1 row = 1 trade
--          lifecycle) and append-only Market Breadth history.
-- ============================================================

-- 1. Trade Lifecycle Ledger (1 Row = Entry + Exit)
CREATE TABLE IF NOT EXISTS gold.trade_ledger (
    trade_id             BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    ticker               TEXT NOT NULL,
    strategy_timeframe   TEXT NOT NULL,

    -- Entry Attributes (Immutable once opened)
    entry_ts             TIMESTAMPTZ NOT NULL,
    entry_signal         TEXT NOT NULL,
    entry_score          SMALLINT NOT NULL,
    entry_price          NUMERIC(14, 4) NOT NULL,
    quantity             INTEGER NOT NULL,
    allocated_capital    NUMERIC(16, 2) NOT NULL,

    -- Lifecycle State
    status               TEXT NOT NULL DEFAULT 'OPEN',

    -- Exit Attributes (Populated atomically on close)
    exit_ts              TIMESTAMPTZ,
    exit_signal          TEXT,
    exit_price           NUMERIC(14, 4),
    slippage_and_charges NUMERIC(14, 2),
    net_realized_pnl     NUMERIC(16, 2),
    pnl_percentage       NUMERIC(8, 2),

    -- Auto-computed Outcome (Impossible to drift from net_realized_pnl!)
    outcome              TEXT GENERATED ALWAYS AS (
                             CASE
                                 WHEN status = 'OPEN'        THEN NULL
                                 WHEN net_realized_pnl > 0   THEN 'WIN'
                                 WHEN net_realized_pnl < 0   THEN 'LOSS'
                                 ELSE 'BREAKEVEN'
                             END
                         ) STORED,

    created_at           TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at           TIMESTAMPTZ NOT NULL DEFAULT NOW(),

    -- Domain Checks
    CONSTRAINT chk_trade_timeframe
        CHECK (strategy_timeframe IN ('15m', '1d')),
    CONSTRAINT chk_trade_entry_signal
        CHECK (entry_signal IN ('LONG_TERM_BULL', 'INTRADAY_SNIPER')),
    CONSTRAINT chk_trade_entry_score
        CHECK (entry_score BETWEEN 0 AND 100),
    CONSTRAINT chk_trade_entry_amounts
        CHECK (entry_price > 0 AND quantity > 0 AND allocated_capital > 0),
    CONSTRAINT chk_trade_status
        CHECK (status IN ('OPEN', 'CLOSED')),
    CONSTRAINT chk_trade_exit_signal
        CHECK (
            exit_signal IS NULL
            OR exit_signal IN ('SELL_HARVEST', 'SELL_EVACUATION', 'SELL_AUTO_SQUAREOFF', 'MANUAL_EXIT')
        ),
    CONSTRAINT chk_trade_charges_non_neg
        CHECK (slippage_and_charges IS NULL OR slippage_and_charges >= 0),

    -- State-Machine Invariant: OPEN rows must have NULL exits; CLOSED rows must be complete
    CONSTRAINT chk_trade_lifecycle_consistency
        CHECK (
            (
                status = 'OPEN'
                AND exit_ts IS NULL
                AND exit_signal IS NULL
                AND exit_price IS NULL
                AND slippage_and_charges IS NULL
                AND net_realized_pnl IS NULL
                AND pnl_percentage IS NULL
            )
            OR
            (
                status = 'CLOSED'
                AND exit_ts IS NOT NULL
                AND exit_ts >= entry_ts
                AND exit_signal IS NOT NULL
                AND exit_price IS NOT NULL
                AND exit_price > 0
                AND slippage_and_charges IS NOT NULL
                AND net_realized_pnl IS NOT NULL
                AND pnl_percentage IS NOT NULL
            )
        )
);

-- THE CONCURRENCY GUARD: Physically prevents double-buying the same
-- stock on the same timeframe, even under a Lambda race condition.
CREATE UNIQUE INDEX IF NOT EXISTS uq_gold_trade_one_open
    ON gold.trade_ledger (ticker, strategy_timeframe)
    WHERE status = 'OPEN';

-- Fast lookup for Active Portfolio & Today's Order Book
CREATE INDEX IF NOT EXISTS idx_gold_trade_tf_status_entry
    ON gold.trade_ledger (strategy_timeframe, status, entry_ts DESC);

-- Partial Index: Fast 7D/30D Equity Curve & Win-Rate aggregations on closed trades only
CREATE INDEX IF NOT EXISTS idx_gold_trade_closed_exit
    ON gold.trade_ledger (strategy_timeframe, exit_ts DESC)
    WHERE status = 'CLOSED';


-- 2. Historical Market Breadth Time-Series (Append-Only / Idempotent)
CREATE TABLE IF NOT EXISTS gold.market_breadth_history (
    snapshot_ts                 TIMESTAMPTZ PRIMARY KEY,
    universe_size               INTEGER NOT NULL,
    elite_bulls                 INTEGER NOT NULL,
    terminal_bears              INTEGER NOT NULL,
    elite_bullish_percentage    NUMERIC(5, 2) NOT NULL,
    terminal_bearish_percentage NUMERIC(5, 2) NOT NULL,
    macro_toxicity_penalty      SMALLINT NOT NULL DEFAULT 0,
    computed_at                 TIMESTAMPTZ NOT NULL DEFAULT NOW(),

    CONSTRAINT chk_breadth_counts
        CHECK (
            universe_size >= 0
            AND elite_bulls >= 0
            AND terminal_bears >= 0
            AND elite_bulls <= universe_size
            AND terminal_bears <= universe_size
        ),
    CONSTRAINT chk_breadth_percentages
        CHECK (
            elite_bullish_percentage BETWEEN 0 AND 100
            AND terminal_bearish_percentage BETWEEN 0 AND 100
        ),
    CONSTRAINT chk_breadth_penalty
        CHECK (macro_toxicity_penalty BETWEEN 0 AND 50)
);
