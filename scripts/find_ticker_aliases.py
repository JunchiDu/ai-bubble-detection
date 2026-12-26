"""
find_ticker_aliases.py

Scans raw_data.etf_holdings for candidate ticker aliases: cases where the
same underlying company appears to be recorded under different ticker
strings, either across funds (e.g. an ADR code in one issuer's export vs.
a local-exchange code in another's) or within a single fund (a data-export
artifact producing two rows for one true position).

This is a discovery tool, not a fix: it prints candidate pairs for manual
review. Confirmed aliases should be added to KNOWN_TICKER_ALIASES in
import_etf_holdings_to_sql.py, after which that script should be re-run so
the correction is applied at the source (the cleaning pipeline) rather than
patched into the database directly.

Usage
-----
    python find_ticker_aliases.py [--threshold 80] [--out candidates.csv]

Environment variables
----------------------
    DISSERTATION_DB_URL : SQLAlchemy connection string. If not set, falls
        back to an interactive prompt (see import_etf_holdings_to_sql.py).
"""

from __future__ import annotations

import argparse
import os
from getpass import getpass
from itertools import combinations

import pandas as pd
from rapidfuzz import fuzz
from sqlalchemy import create_engine
from sqlalchemy.engine import Engine

pd.set_option("display.max_colwidth", 60)
pd.set_option("display.width", 140)


def get_engine() -> Engine:
    """Build a SQLAlchemy engine from an environment variable, prompting
    interactively if it is not set, so credentials are never hard-coded.
    """
    db_url = os.environ.get("DISSERTATION_DB_URL")
    if not db_url:
        print("DISSERTATION_DB_URL not set. Enter connection details manually.")
        user = input("Postgres username: ").strip()
        password = getpass("Postgres password: ")
        host = input("Host [localhost]: ").strip() or "localhost"
        port = input("Port [5432]: ").strip() or "5432"
        database = input("Database [msc_dissertation]: ").strip() or "msc_dissertation"
        db_url = f"postgresql+psycopg2://{user}:{password}@{host}:{port}/{database}"
    return create_engine(db_url)


def load_holdings(engine: Engine) -> pd.DataFrame:
    """Load the current cleaned holdings table."""
    return pd.read_sql("SELECT * FROM raw_data.etf_holdings;", engine)


def find_within_fund_dupes(df: pd.DataFrame, threshold: int) -> pd.DataFrame:
    """Flag same-fund row pairs with near-identical names but different
    tickers -- a likely single-position data artifact, not two genuinely
    distinct holdings (e.g. a fund listing one company under both its
    Korean-exchange code and a secondary Frankfurt-listing code).
    """
    rows = []
    for fund, group in df.groupby("fund"):
        records = group[["ticker", "name", "weight_pct"]].to_dict("records")
        for a, b in combinations(records, 2):
            if a["ticker"] == b["ticker"]:
                continue
            score = fuzz.token_sort_ratio(str(a["name"]).upper(), str(b["name"]).upper())
            if score >= threshold:
                rows.append(
                    {
                        "fund": fund,
                        "ticker_a": a["ticker"],
                        "name_a": a["name"],
                        "weight_a": a["weight_pct"],
                        "ticker_b": b["ticker"],
                        "name_b": b["name"],
                        "weight_b": b["weight_pct"],
                        "score": round(score, 1),
                    }
                )
    return pd.DataFrame(rows).sort_values("score", ascending=False).reset_index(drop=True)


def find_cross_fund_candidates(df: pd.DataFrame, threshold: int) -> pd.DataFrame:
    """Flag pairs of distinct tickers (dataset-wide) whose company names are
    similar enough to suggest the same underlying company recorded under two
    different ticker conventions.

    token_sort_ratio is used because it is insensitive to word order and to
    minor punctuation/suffix differences (e.g. "CO LTD" vs. "CO. LTD."),
    which is the dominant source of formatting noise across these six
    issuers' exports. A high score is a candidate, not a confirmed match --
    e.g. "Arista Networks" and "A10 Networks" score highly on word overlap
    despite being unrelated companies, so results still require manual
    review before being added to KNOWN_TICKER_ALIASES.
    """
    per_ticker = (
        df[["ticker", "name"]]
        .drop_duplicates()
        .groupby("ticker")["name"]
        .first()
        .reset_index()
        .to_dict("records")
    )

    rows = []
    for a, b in combinations(per_ticker, 2):
        score = fuzz.token_sort_ratio(str(a["name"]).upper(), str(b["name"]).upper())
        if score >= threshold:
            rows.append(
                {
                    "ticker_a": a["ticker"],
                    "name_a": a["name"],
                    "ticker_b": b["ticker"],
                    "name_b": b["name"],
                    "score": round(score, 1),
                }
            )
    return pd.DataFrame(rows).sort_values("score", ascending=False).reset_index(drop=True)


def find_suspicious_ticker_formats(df: pd.DataFrame) -> pd.DataFrame:
    """Flag tickers that do not look like plausible ticker symbols at all --
    e.g. an ISIN/CUSIP string sitting in the ticker column, a data-quality
    artifact rather than a naming-convention difference. Such rows will not
    necessarily be caught by name-similarity scoring if the paired row's
    name text differs.

    Heuristic: no space (genuine exchange-qualified codes like "2330 TT" or
    "005930 KS" contain a space and are left alone), longer than 6
    characters, and containing at least one digit.
    """
    per_ticker = df[["ticker", "name"]].drop_duplicates().groupby("ticker")["name"].first().reset_index()
    mask = (
        (~per_ticker["ticker"].str.contains(" "))
        & (per_ticker["ticker"].str.len() > 6)
        & (per_ticker["ticker"].str.contains(r"\d"))
    )
    return per_ticker[mask].reset_index(drop=True)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--threshold",
        type=int,
        default=80,
        help="Minimum name-similarity score (0-100) to flag a candidate pair. Default: 80.",
    )
    parser.add_argument(
        "--out",
        type=str,
        default=None,
        help="Optional path to write cross-fund candidates to a CSV for offline review.",
    )
    args = parser.parse_args()

    engine = get_engine()
    holdings = load_holdings(engine)
    print(f"Loaded {len(holdings)} rows, {holdings['ticker'].nunique()} unique tickers.\n")

    print("=" * 70)
    print("WITHIN-FUND NEAR-DUPLICATE POSITIONS")
    print("=" * 70)
    within_fund = find_within_fund_dupes(holdings, threshold=90)
    if within_fund.empty:
        print("None found.")
    else:
        print(within_fund.to_string(index=False))

    print()
    print("=" * 70)
    print(f"CROSS-FUND NAME-SIMILARITY CANDIDATES (score >= {args.threshold})")
    print("=" * 70)
    cross_fund = find_cross_fund_candidates(holdings, threshold=args.threshold)
    if cross_fund.empty:
        print("None found.")
    else:
        print(cross_fund.to_string(index=False))
        print(f"\n{len(cross_fund)} candidate pair(s) -- review manually before "
              f"adding any to KNOWN_TICKER_ALIASES.")

    print()
    print("=" * 70)
    print("TICKERS WITH A SUSPICIOUS (NON-STANDARD) FORMAT")
    print("=" * 70)
    suspicious = find_suspicious_ticker_formats(holdings)
    if suspicious.empty:
        print("None found.")
    else:
        print(suspicious.to_string(index=False))

    if args.out and not cross_fund.empty:
        cross_fund.to_csv(args.out, index=False)
        print(f"\nCross-fund candidates written to {args.out}")


if __name__ == "__main__":
    main()
