# Explosive Price Dynamics in the AI Boom

A signal-attenuation analysis of AI stocks, AI-themed ETFs and broad market indices, using the GSADF/BSADF tests of Phillips, Shi and Yu (2015). Based on my MSc dissertation.

## Question

Do explosive price dynamics weaken as diversification increases?

| Level | Assets |
|---|---|
| Individual stocks | NVDA, AVGO, MU |
| AI-themed ETFs | AIQ, CHAT, WTAI, THNQ, TRFK, AIFD |
| Broad indices | Nasdaq Composite, S&P 500 |

## Main findings

| Asset | Episodes (90% level) | Episodes (95% level) |
|---|---|---|
| MU | 4 | 1 |
| NVDA | 3 | 1 |
| TRFK | 1 | 0 |
| AVGO, other five ETFs, both indices | 0 | 0 |

Explosive episodes appear mainly in individual stocks, only once among the ETFs, and not in the indices.

"Explosive" is a statistical property of the price series. It does not mean the price is above fundamental value.

![NVDA BSADF](figures/nvda_bsadf.jpg)

## Pipeline

Python (data) → PostgreSQL (storage) → R (tests) → Power BI (charts)

Run in this order:

1. `scripts/build_price_panel.ipynb`: download prices and load log prices
2. `scripts/import_etf_holdings_to_sql.py`: clean and load ETF holdings
3. `scripts/find_ticker_aliases.py`: list possible duplicate tickers for review
4. `scripts/compute_stock_holdings_frequency.sql`: rank stocks held across the ETFs
5. `scripts/gsadf_critical_value_simulation.R`: compute BSADF and critical values
6. `scripts/gsadf_bubble_episode_detection.R`: date the episodes

Series longer than five years are cut to start on 12 August 2021 before testing.

## Setup

- Python packages: `pip install -r requirements.txt`
- R packages: `DBI`, `RPostgres`, `exuber`, `dplyr`
- PostgreSQL database `msc_dissertation` with schemas `raw_data` and `bubble_detection`
- Replace `<YOUR_PROJECT_ROOT>` in the scripts with your own folder, and create `data/process` and `data/results` inside it
- Environment variables: `DISSERTATION_DB_URL` (Python holdings scripts) and `MSC_DISSERTATION_DB_PASSWORD` (notebook and R). R also accepts `MSC_DISSERTATION_DB_USER` and `MSC_DISSERTATION_DB_HOST`

## Data

Raw data is not included. Prices come from Yahoo Finance and are downloaded by the notebook. ETF holdings files come from the fund issuers; put them in `data/raw_data/etf_holdings`. Both change over time, so new results may differ.
