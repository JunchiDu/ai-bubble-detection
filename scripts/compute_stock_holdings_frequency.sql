-- compute_stock_holdings_frequency.sql
--
-- (Re)builds bubble_detection.stock_holdings_frequency from the current
-- state of raw_data.etf_holdings. Re-run this any time
-- import_etf_holdings_to_sql.py has been re-run (e.g. after updating
-- KNOWN_TICKER_ALIASES), so the frequency table reflects the corrected
-- ticker mapping rather than a stale snapshot.
--
-- Method: for each stock, count how many of the six ETFs hold it
-- (times_held) and its average portfolio weight across the funds that
-- hold it (avg_weight_pct). Only stocks held by at least 4 of the 6 funds
-- are retained, on the reasoning that a stock must be common to a
-- majority of the universe to plausibly represent it as a single-name
-- proxy for the "individual stock" layer of the three-tier signal
-- attenuation design.
--
-- Sorted by avg_weight_pct (not times_held) as the primary key, since
-- portfolio weight more directly reflects a stock's economic influence on
-- each ETF's price -- and therefore its relevance to a signal-attenuation
-- argument -- than raw appearance count alone (e.g. MRVL appeared in 6/6
-- funds but at a consistently low weight, versus AVGO at 5/6 funds but a
-- much higher average weight).

DROP TABLE IF EXISTS bubble_detection.stock_holdings_frequency;

CREATE TABLE bubble_detection.stock_holdings_frequency AS
SELECT
    ticker,
    COUNT(DISTINCT fund)                    AS times_held,
    ROUND(AVG(weight_pct)::numeric, 2)      AS avg_weight_pct,
    STRING_AGG(fund, ', ' ORDER BY fund)    AS funds
FROM raw_data.etf_holdings
GROUP BY ticker
HAVING COUNT(DISTINCT fund) >= 4
ORDER BY avg_weight_pct DESC;

-- Quick sanity check after rebuilding: view the result.
SELECT * FROM bubble_detection.stock_holdings_frequency;
