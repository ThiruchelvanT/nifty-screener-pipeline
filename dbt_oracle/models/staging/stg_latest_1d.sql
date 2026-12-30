WITH ranked AS (
    SELECT
        ticker,
        candle_ts,
        close,
        nvi_black,
        nvi_red,
        rs_nifty,
        macd_black,
        macd_red,
        rsi_2,
        rsi_14,
        stochrsi_k,
        stochrsi_d,
        computed_at,
        ROW_NUMBER() OVER (PARTITION BY ticker ORDER BY candle_ts DESC) AS rn
    FROM {{ source('silver', 'indicators_1d') }}
    WHERE candle_ts >= NOW() - INTERVAL '30 days'
)
SELECT
    ticker,
    candle_ts,
    close,
    nvi_black,
    nvi_red,
    rs_nifty,
    macd_black,
    macd_red,
    rsi_2,
    rsi_14,
    stochrsi_k,
    stochrsi_d,
    computed_at
FROM ranked
WHERE rn = 1
