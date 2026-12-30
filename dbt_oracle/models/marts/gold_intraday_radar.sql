WITH macro_penalty AS (
    SELECT COALESCE(
        (
            SELECT macro_toxicity_penalty
            FROM {{ source('gold_raw', 'market_breadth_history') }}
            ORDER BY snapshot_ts DESC
            LIMIT 1
        ),
        0
    ) AS penalty
),
open_15m AS (
    SELECT DISTINCT ticker
    FROM {{ source('gold_raw', 'trade_ledger') }}
    WHERE status = 'OPEN'
      AND strategy_timeframe = '15m'
),
scored AS (
    SELECT
        m.ticker,
        m.candle_ts AS intraday_candle_ts,
        m.close AS ltp,
        m.vwap,
        ROUND(
            ((m.close - m.vwap) / NULLIF(m.vwap, 0) * 100.0)::numeric,
            2
        ) AS pct_from_vwap,
        m.rsi_2,
        m.rsi_14,
        m.stochrsi_k,
        m.stochrsi_d,
        m.min_rsi_2_4bar,
        m.min_stoch_k_4bar,
        m.macd_black,
        m.macd_red,
        (d.nvi_black > d.nvi_red) AS nvi_bullish_1d,
        (m.close > m.vwap) AS above_vwap,
        (o.ticker IS NOT NULL) AS has_open_15m,
        mp.penalty AS macro_toxicity_penalty,
        GREATEST(
            0,
            (
                CASE WHEN d.nvi_black > d.nvi_red THEN 10 ELSE 0 END +
                CASE WHEN m.macd_black > m.macd_red THEN 20 ELSE 0 END +
                CASE WHEN m.rsi_14 > 45 THEN 20 ELSE 0 END +
                CASE WHEN m.min_rsi_2_4bar < 15 AND m.min_stoch_k_4bar < 20 THEN 20 ELSE 0 END +
                CASE WHEN m.close > m.vwap THEN 30 ELSE 0 END
            ) - (mp.penalty / 2)
        )::int AS buy_intraday_score
    FROM {{ ref('stg_latest_15m') }} m
    INNER JOIN {{ ref('stg_latest_1d') }} d ON m.ticker = d.ticker
    LEFT JOIN open_15m o ON m.ticker = o.ticker
    CROSS JOIN macro_penalty mp
)
SELECT
    *,
    CASE
        WHEN has_open_15m AND macd_black < macd_red AND ltp < vwap
            THEN 'SELL_EVACUATION'
        WHEN has_open_15m AND rsi_14 > 70 AND macd_black < macd_red
            THEN 'SELL_HARVEST'
        WHEN has_open_15m
            THEN 'HOLD_OPEN'
        WHEN buy_intraday_score >= 80
            THEN 'SNIPER_READY'
        WHEN buy_intraday_score >= 60
            THEN 'SETUP_FORMING'
        ELSE 'NEUTRAL'
    END AS radar_status,
    NOW() AS built_at
FROM scored
ORDER BY buy_intraday_score DESC, pct_from_vwap DESC NULLS LAST
