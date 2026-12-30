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
open_1d AS (
    SELECT DISTINCT ticker
    FROM {{ source('gold_raw', 'trade_ledger') }}
    WHERE status = 'OPEN'
      AND strategy_timeframe = '1d'
),
scored AS (
    SELECT
        d.ticker,
        COALESCE(m.close, d.close) AS ltp,
        d.close AS eod_close,
        d.candle_ts AS macro_candle_ts,
        m.candle_ts AS intraday_candle_ts,
        COALESCE(m.candle_ts, d.candle_ts) AS data_as_of_ts,
        d.nvi_black,
        d.nvi_red,
        d.rs_nifty AS rs_nifty_1d,
        m.rs_nifty AS rs_nifty_15m,
        d.macd_black AS macd_black_1d,
        d.macd_red AS macd_red_1d,
        d.rsi_2 AS rsi_2_1d,
        d.rsi_14 AS rsi_14_1d,
        d.stochrsi_k AS stochrsi_k_1d,
        d.stochrsi_d AS stochrsi_d_1d,
        m.vwap AS vwap_15m,
        ROUND(
            ((m.close - m.vwap) / NULLIF(m.vwap, 0) * 100.0)::numeric,
            2
        ) AS pct_from_vwap,
        (d.nvi_black > d.nvi_red) AS nvi_bullish,
        (d.macd_black > d.macd_red) AS macd_bullish_1d,
        (o.ticker IS NOT NULL) AS has_open_1d,
        mp.penalty AS macro_toxicity_penalty,
        GREATEST(
            0,
            (
                CASE WHEN d.nvi_black > d.nvi_red THEN 40 ELSE 0 END +
                CASE WHEN d.rsi_14 > 50 THEN 20 ELSE 0 END +
                CASE WHEN d.macd_black > d.macd_red THEN 20 ELSE 0 END +
                CASE WHEN m.rs_nifty > d.rs_nifty THEN 20 ELSE 0 END
            ) - mp.penalty
        )::int AS buy_long_term_score
    FROM {{ ref('stg_latest_1d') }} d
    LEFT JOIN {{ ref('stg_latest_15m') }} m ON d.ticker = m.ticker
    LEFT JOIN open_1d o ON d.ticker = o.ticker
    CROSS JOIN macro_penalty mp
)
SELECT
    *,
    CASE
        WHEN has_open_1d AND macd_black_1d < macd_red_1d AND nvi_black < nvi_red
            THEN 'SELL_EVACUATION'
        WHEN has_open_1d AND rsi_14_1d > 70 AND macd_black_1d < macd_red_1d
            THEN 'SELL_HARVEST'
        WHEN has_open_1d
            THEN 'HOLD_OPEN'
        WHEN buy_long_term_score >= 75
            THEN 'BUY_CANDIDATE'
        WHEN buy_long_term_score >= 50
            THEN 'WATCH'
        ELSE 'AVOID'
    END AS action_tag,
    NOW() AS built_at
FROM scored
ORDER BY buy_long_term_score DESC, ticker ASC
