SELECT trade_date_ist, strategy_timeframe, COUNT(*) AS row_count
FROM {{ ref('gold_daily_pnl_curve') }}
GROUP BY 1, 2
HAVING COUNT(*) > 1
