WITH windowed AS (
    SELECT
        ticker,
        candle_ts,
        close,
        vwap,
        rs_nifty,
        macd_black,
        macd_red,
        rsi_2,
        rsi_14,
        stochrsi_k,
        stochrsi_d,
        computed_at,
        ROW_NUMBER() OVER (PARTITION BY ticker ORDER BY candle_ts DESC) AS rn,
        MIN(rsi_2) OVER (
            PARTITION BY ticker
            ORDER BY candle_ts DESC
            ROWS BETWEEN CURRENT ROW AND 3 FOLLOWING
        ) AS min_rsi_2_4bar,
        MIN(stochrsi_k) OVER (
            PARTITION BY ticker
            ORDER BY candle_ts DESC
            ROWS BETWEEN CURRENT ROW AND 3 FOLLOWING
        ) AS min_stoch_k_4bar
    FROM {{ source('silver', 'indicators_15m') }}
    WHERE candle_ts >= NOW() - INTERVAL '7 days'
)
SELECT
    ticker,
    candle_ts,
    close,
    vwap,
    rs_nifty,
    macd_black,
    macd_red,
    rsi_2,
    rsi_14,
    stochrsi_k,
    stochrsi_d,
    min_rsi_2_4bar,
    min_stoch_k_4bar,
    computed_at
FROM windowed
WHERE rn = 1
