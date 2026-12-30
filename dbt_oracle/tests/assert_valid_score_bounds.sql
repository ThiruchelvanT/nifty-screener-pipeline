SELECT 'gold_screener_latest' AS model_name, ticker, buy_long_term_score AS score
FROM {{ ref('gold_screener_latest') }}
WHERE buy_long_term_score < 0 OR buy_long_term_score > 100

UNION ALL

SELECT 'gold_intraday_radar' AS model_name, ticker, buy_intraday_score AS score
FROM {{ ref('gold_intraday_radar') }}
WHERE buy_intraday_score < 0 OR buy_intraday_score > 100
