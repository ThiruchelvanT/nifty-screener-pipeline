SELECT
    t.trade_id,
    t.ticker,
    t.strategy_timeframe,
    t.entry_ts,
    t.entry_signal,
    t.entry_score,
    t.entry_price,
    t.quantity,
    t.allocated_capital,
    COALESCE(m.close, d.close, t.entry_price) AS mark_price,
    COALESCE(m.candle_ts, d.candle_ts, t.entry_ts) AS mark_ts,
    CASE
        WHEN m.close IS NOT NULL THEN '15m'
        WHEN d.close IS NOT NULL THEN '1d'
        ELSE 'entry_fallback'
    END AS mark_source,
    ROUND((t.quantity * COALESCE(m.close, d.close, t.entry_price))::numeric, 2) AS current_value,
    ROUND(
        ((COALESCE(m.close, d.close, t.entry_price) - t.entry_price) * t.quantity)::numeric,
        2
    ) AS unrealized_pnl,
    ROUND(
        (
            (COALESCE(m.close, d.close, t.entry_price) - t.entry_price)
            / NULLIF(t.entry_price, 0) * 100.0
        )::numeric,
        2
    ) AS unrealized_pnl_pct,
    ROUND((EXTRACT(EPOCH FROM (NOW() - t.entry_ts)) / 3600.0)::numeric, 1) AS holding_hours,
    NOW() AS built_at
FROM {{ source('gold_raw', 'trade_ledger') }} t
LEFT JOIN {{ ref('stg_latest_15m') }} m ON t.ticker = m.ticker
LEFT JOIN {{ ref('stg_latest_1d') }} d ON t.ticker = d.ticker
WHERE t.status = 'OPEN'
ORDER BY t.strategy_timeframe ASC, unrealized_pnl_pct DESC NULLS LAST
