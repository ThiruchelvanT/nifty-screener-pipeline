WITH seeds AS (
    SELECT
        '1d'::text AS strategy_timeframe,
        COALESCE(
            (
                SELECT key_value::numeric
                FROM {{ source('ops', 'system_config') }}
                WHERE key_name = 'STARTING_MACRO_CAPITAL'
            ),
            100000.00
        ) AS starting_capital
    UNION ALL
    SELECT
        '15m'::text AS strategy_timeframe,
        COALESCE(
            (
                SELECT key_value::numeric
                FROM {{ source('ops', 'system_config') }}
                WHERE key_name = 'STARTING_INTRADAY_CAPITAL'
            ),
            50000.00
        ) AS starting_capital
),
daily_agg AS (
    SELECT
        DATE(exit_ts AT TIME ZONE 'Asia/Kolkata') AS trade_date_ist,
        strategy_timeframe,
        COUNT(*) AS closed_trades,
        COUNT(*) FILTER (WHERE net_realized_pnl > 0) AS winning_trades,
        COUNT(*) FILTER (WHERE net_realized_pnl <= 0) AS losing_trades,
        ROUND(SUM(net_realized_pnl)::numeric, 2) AS daily_realized_pnl,
        ROUND(SUM(slippage_and_charges)::numeric, 2) AS daily_charges,
        ROUND(
            (COUNT(*) FILTER (WHERE net_realized_pnl > 0)::numeric / NULLIF(COUNT(*), 0)) * 100.0,
            2
        ) AS win_rate_pct
    FROM {{ source('gold_raw', 'trade_ledger') }}
    WHERE status = 'CLOSED'
      AND exit_ts IS NOT NULL
    GROUP BY 1, 2
)
SELECT
    d.trade_date_ist,
    d.strategy_timeframe,
    d.closed_trades,
    d.winning_trades,
    d.losing_trades,
    d.daily_realized_pnl,
    d.daily_charges,
    d.win_rate_pct,
    s.starting_capital,
    ROUND(
        (
            SUM(d.daily_realized_pnl) OVER (
                PARTITION BY d.strategy_timeframe
                ORDER BY d.trade_date_ist
                ROWS BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW
            )
        )::numeric,
        2
    ) AS cumulative_realized_pnl,
    ROUND(
        (
            s.starting_capital + SUM(d.daily_realized_pnl) OVER (
                PARTITION BY d.strategy_timeframe
                ORDER BY d.trade_date_ist
                ROWS BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW
            )
        )::numeric,
        2
    ) AS ending_equity,
    NOW() AS built_at
FROM daily_agg d
INNER JOIN seeds s ON d.strategy_timeframe = s.strategy_timeframe
ORDER BY d.strategy_timeframe ASC, d.trade_date_ist ASC
