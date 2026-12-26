"""
import_etf_holdings_to_sql.py

Cleans and loads holdings data for six AI-themed ETFs (AIFD, AIQ, CHAT, THNQ,
TRFK, WTAI) from heterogeneous issuer-format CSV files into a PostgreSQL
table (raw_data.etf_holdings), as part of a dissertation on speculative
bubble detection in AI-themed ETFs.

Each issuer publishes holdings in a different format (column names, weight
representation, header offset, non-security rows). This script normalizes
all six into a single long-format table:

    fund | ticker | raw_ticker | name | weight_pct

Usage
-----
    python import_etf_holdings_to_sql.py

Environment variables
----------------------
    DISSERTATION_DB_URL : SQLAlchemy connection string, e.g.
        postgresql+psycopg2://username:password@localhost:5432/msc_dissertation
    If not set, the script falls back to an interactive prompt so the
    database password is never hard-coded in source control.
"""

from __future__ import annotations

import glob
import logging
import os
import re
from dataclasses import dataclass
from getpass import getpass
from pathlib import Path

import pandas as pd
from sqlalchemy import create_engine
from sqlalchemy.engine import Engine

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

HOLDINGS_DIR = Path("<YOUR_PROJECT_ROOT>/data/raw_data/etf_holdings")

TARGET_SCHEMA = "raw_data"
TARGET_TABLE = "etf_holdings"

# Bloomberg-style single/double-letter US exchange suffixes that some
# issuers (e.g. WisdomTree) append to otherwise plain US tickers, separated
# by whitespace (e.g. "NVDA UQ" -> "NVDA"). Foreign-listed tickers such as
# "005930 KS" (Samsung, Korea) or "2330 TT" (TSMC, Taiwan) are intentionally
# left untouched, since the exchange code there is part of the security's
# canonical identifier across data providers, not a formatting artifact.
US_BLOOMBERG_SUFFIXES = {"UQ", "UN", "UW", "UR", "US", "UA", "UZ"}
_TICKER_SUFFIX_PATTERN = re.compile(r"^([A-Z.]{1,6})\s+([A-Z]{1,2})$")

# Case-insensitive substrings that identify non-equity cash/receivable/
# money-market "holdings" rows, which several issuers include alongside
# real security positions (e.g. ticker "Cash&Other", name "CASHUSD",
# "OTHER PAYABLE & RECEIVABLES", "U.S. Bank Money Market Deposit Account").
# These are dropped because they are not tradable equities and would
# otherwise inflate a stock's apparent cross-fund frequency.
_NON_SECURITY_MARKERS = ("CASH", "PAYABLE", "RECEIVABLE", "MONEY MARKET", "DEPOSIT")

# Known same-company aliases: the same underlying company recorded under
# different ticker strings across issuers. Confirmed via a two-step process
# -- automated fuzzy name-matching (find_ticker_aliases.py, rapidfuzz
# token_sort_ratio, threshold 80) followed by manual review -- since the
# automated pass has a known blind spot: abbreviated naming conventions
# (e.g. "TSM-SP ADR") can fall below the similarity threshold against a
# full legal name for the same company, so this list also includes at
# least one alias (2330 TT -> TSM) found only through manual inspection.
# Maps: alternate ticker string (as it appears in a raw export) -> the
# canonical ticker to standardize on. Applied as an exact-match lookup in
# normalize_ticker(), before the Bloomberg-suffix-stripping logic, since
# none of these follow that pattern (their base contains digits).
KNOWN_TICKER_ALIASES: dict[str, str] = {
    "2330 TT": "TSM",  # Taiwan Semiconductor: local listing -> ADR
    "HY9H GR": "000660 KS",  # SK Hynix: Frankfurt listing -> Korean primary listing
    "US5128073062": "LRCX",  # Lam Research: ISIN leaked into ticker field (WTAI export)
    "6857 JT": "6857 JP",  # Advantest: same Tokyo listing, inconsistent exchange-suffix notation
    "9984 JT": "9984 JP",  # SoftBank Group: same Tokyo listing, inconsistent exchange-suffix notation
}


@dataclass(frozen=True)
class FundConfig:
    """Column mapping and parsing rules for a single ETF's holdings CSV."""

    fund: str
    filename_glob: str
    ticker_col: str
    name_col: str
    weight_col: str
    weight_format: str  # "percent_string" or "numeric_percent"
    skiprows: int = 0


FUND_CONFIGS: list[FundConfig] = [
    FundConfig(
        fund="AIFD",
        filename_glob="aifd*holdings*.csv",
        ticker_col="Ticker",
        name_col="Description",
        weight_col="Market Value Weight",
        weight_format="percent_string",
    ),
    FundConfig(
        fund="AIQ",
        filename_glob="aiq*holdings*.csv",
        ticker_col="Ticker",
        name_col="Name",
        weight_col="% of Net Assets",
        weight_format="numeric_percent",
        # The Global X export has two free-text lines (fund name, "as of"
        # date) above the real header row.
        skiprows=2,
    ),
    FundConfig(
        fund="CHAT",
        filename_glob="chat*holdings*.csv",
        ticker_col="Ticker",
        name_col="Name",
        weight_col="Weight",
        weight_format="percent_string",
    ),
    FundConfig(
        fund="THNQ",
        filename_glob="thnq*holdings*.csv",
        ticker_col="TICKER",
        name_col="COMPANY NAME",
        weight_col="% OF NET ASSET VALUES",
        weight_format="percent_string",
    ),
    FundConfig(
        fund="TRFK",
        filename_glob="trfk*old*ings*.csv",  # tolerant of the "oldings" typo
        ticker_col="StockTicker",
        name_col="SecurityName",
        weight_col="Weightings",
        weight_format="percent_string",
    ),
    FundConfig(
        fund="WTAI",
        filename_glob="wtai*holdings*.csv",
        ticker_col="Security Ticker",
        name_col="Name",
        weight_col="Weight",
        weight_format="percent_string",
    ),
]

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)-8s | %(message)s",
    datefmt="%H:%M:%S",
)
logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# File discovery
# ---------------------------------------------------------------------------


def resolve_file(config: FundConfig, directory: Path) -> Path:
    """Find the holdings CSV for a fund using a case-insensitive glob.

    Using a glob rather than a hard-coded filename makes the script
    resilient to minor, issuer-driven or human naming inconsistencies
    (e.g. hyphens vs. underscores, or a typo such as "trfk_oldings.csv").
    """
    pattern = str(directory / config.filename_glob)
    matches = glob.glob(pattern, recursive=False)
    if not matches:
        # Fall back to a case-insensitive scan of all CSVs in the directory.
        candidates = [
            p
            for p in directory.glob("*.csv")
            if config.fund.lower() in p.name.lower()
        ]
        if not candidates:
            raise FileNotFoundError(
                f"No holdings file found for fund '{config.fund}' in {directory} "
                f"(tried pattern '{config.filename_glob}')."
            )
        matches = [str(candidates[0])]

    if len(matches) > 1:
        logger.warning(
            "Multiple files matched fund '%s': %s. Using the first match.",
            config.fund,
            matches,
        )
    return Path(matches[0])


# ---------------------------------------------------------------------------
# Cleaning
# ---------------------------------------------------------------------------


def normalize_ticker(raw_ticker: str) -> str:
    """Standardize a ticker for cross-fund matching.

    First checks KNOWN_TICKER_ALIASES for an exact match (manually
    confirmed same-company aliases, e.g. a local listing vs. an ADR, or a
    data-quality artifact such as an ISIN leaking into the ticker field).
    If no alias applies, strips Bloomberg-style US exchange suffixes
    (e.g. "NVDA UQ" -> "NVDA"). Foreign-listed tickers not covered by
    either rule (e.g. "005930 KS", "1729 HK") are returned unchanged,
    since the exchange code there is part of the security's canonical
    identifier, not a formatting artifact.
    """
    ticker = str(raw_ticker).strip().upper()

    if ticker in KNOWN_TICKER_ALIASES:
        return KNOWN_TICKER_ALIASES[ticker]

    match = _TICKER_SUFFIX_PATTERN.match(ticker)
    if match:
        base, suffix = match.groups()
        if suffix in US_BLOOMBERG_SUFFIXES:
            return base
    return ticker


def parse_weight(raw_value, weight_format: str) -> float:
    """Convert a fund's raw weight cell to a float expressed in percent.

    "percent_string" handles values like "7.12%" -> 7.12.
    "numeric_percent" handles values already numeric in percent-point
    scale (e.g. Global X's "% of Net Assets" column, where 3.87 means
    3.87%, not a fraction of 1).
    """
    if pd.isna(raw_value):
        return float("nan")

    if weight_format == "percent_string":
        cleaned = str(raw_value).strip().replace("%", "").replace(",", "")
    elif weight_format == "numeric_percent":
        cleaned = str(raw_value).strip()
    else:
        raise ValueError(f"Unknown weight_format: {weight_format}")

    try:
        return float(cleaned)
    except ValueError:
        # Malformed cell (e.g. stray footer text). Returned as NaN and
        # handled by the caller's safety-net filter rather than raised,
        # so one bad row does not abort the whole file's load.
        return float("nan")


def load_single_fund(config: FundConfig, directory: Path) -> pd.DataFrame:
    """Load, clean, and standardize one fund's holdings CSV.

    Returns a DataFrame with columns: fund, ticker, raw_ticker, name,
    weight_pct. Non-security rows (cash, receivables/payables, blank
    tickers) are dropped.
    """
    filepath = resolve_file(config, directory)
    logger.info("Loading %s from %s", config.fund, filepath.name)

    df = pd.read_csv(filepath, skiprows=config.skiprows)

    missing_cols = {config.ticker_col, config.name_col, config.weight_col} - set(
        df.columns
    )
    if missing_cols:
        raise KeyError(
            f"{config.fund}: expected column(s) {missing_cols} not found. "
            f"Actual columns: {list(df.columns)}"
        )

    out = pd.DataFrame(
        {
            "fund": config.fund,
            "raw_ticker": df[config.ticker_col].astype(str).str.strip(),
            "name": df[config.name_col].astype(str).str.strip(),
            "raw_weight": df[config.weight_col],
        }
    )

    # Drop non-security rows BEFORE parsing weights, so that malformed
    # trailing rows (e.g. a free-text legal disclaimer with no commas,
    # which some issuer exports append after the last real holding and
    # which pandas parses as a single misaligned field) are removed
    # without ever reaching the numeric weight parser. Blank/placeholder
    # tickers (e.g. Global X's CASH and OTHER PAYABLE & RECEIVABLES rows)
    # are dropped the same way. Comparison is case-insensitive because a
    # missing raw value becomes the literal string "nan" after astype(str).
    before = len(out)
    ticker_upper = out["raw_ticker"].str.upper()
    out = out[
        (ticker_upper.str.len() > 0) & (~ticker_upper.isin(["", "NAN", "NONE"]))
    ]
    dropped = before - len(out)
    if dropped:
        logger.info("%s: dropped %d blank-ticker row(s)", config.fund, dropped)

    # Second pass: drop cash / payable / receivable rows that have a
    # non-blank but non-equity ticker or name (e.g. "Cash&Other", "USD" /
    # "CASHUSD"), which the blank-ticker filter above does not catch.
    before = len(out)
    is_non_security = out["raw_ticker"].str.upper().str.contains(
        "|".join(_NON_SECURITY_MARKERS)
    ) | out["name"].str.upper().str.contains("|".join(_NON_SECURITY_MARKERS))
    out = out[~is_non_security]
    dropped = before - len(out)
    if dropped:
        logger.info("%s: dropped %d cash/other row(s)", config.fund, dropped)

    out["weight_pct"] = out["raw_weight"].apply(
        lambda v: parse_weight(v, config.weight_format)
    )

    # Safety net: any remaining row whose weight still failed to parse
    # (e.g. further unforeseen formatting noise) is dropped rather than
    # silently propagated as NaN, with a warning so it is not missed.
    bad_weight = out["weight_pct"].isna()
    if bad_weight.any():
        logger.warning(
            "%s: dropping %d row(s) with unparseable weight: %s",
            config.fund,
            bad_weight.sum(),
            out.loc[bad_weight, "raw_ticker"].tolist(),
        )
        out = out[~bad_weight]

    out["ticker"] = out["raw_ticker"].apply(normalize_ticker)
    out = out[["fund", "ticker", "raw_ticker", "name", "weight_pct"]]

    # Applying KNOWN_TICKER_ALIASES can merge two rows within the same fund
    # into one ticker (e.g. TRFK recorded SK Hynix under both "000660 KS"
    # and "HY9H GR"). Collapse any such duplicates by summing their
    # weights, and log exactly what was merged so it can be manually
    # spot-checked -- summing is treated as the more conservative default
    # here (preserving total reported exposure) since it is not certain
    # from the export alone whether these represent one position recorded
    # twice or two genuinely distinct line items.
    dup_mask = out.duplicated(subset=["ticker"], keep=False)
    if dup_mask.any():
        for tkr, grp in out[dup_mask].groupby("ticker"):
            logger.warning(
                "%s: merging %d rows into ticker '%s' (raw: %s, weights: %s)",
                config.fund,
                len(grp),
                tkr,
                grp["raw_ticker"].tolist(),
                grp["weight_pct"].tolist(),
            )
        out = (
            out.groupby("ticker", as_index=False)
            .agg(
                fund=("fund", "first"),
                raw_ticker=("raw_ticker", lambda s: "; ".join(s)),
                name=("name", "first"),
                weight_pct=("weight_pct", "sum"),
            )
        )
        out = out[["fund", "ticker", "raw_ticker", "name", "weight_pct"]]

    logger.info("%s: %d holdings retained", config.fund, len(out))
    return out.reset_index(drop=True)


def build_combined_holdings(directory: Path) -> pd.DataFrame:
    """Load and concatenate all six funds' holdings into one long table."""
    frames = [load_single_fund(cfg, directory) for cfg in FUND_CONFIGS]
    combined = pd.concat(frames, ignore_index=True)

    n_dupes = combined.duplicated(subset=["fund", "ticker"]).sum()
    if n_dupes:
        logger.warning(
            "%d duplicate (fund, ticker) row(s) found; keeping first occurrence.",
            n_dupes,
        )
        combined = combined.drop_duplicates(subset=["fund", "ticker"], keep="first")

    logger.info(
        "Combined holdings table: %d rows across %d funds",
        len(combined),
        combined["fund"].nunique(),
    )
    return combined


# ---------------------------------------------------------------------------
# Database
# ---------------------------------------------------------------------------


def get_engine() -> Engine:
    """Build a SQLAlchemy engine from an environment variable, prompting
    interactively if it is not set, so credentials are never hard-coded.
    """
    db_url = os.environ.get("DISSERTATION_DB_URL")
    if not db_url:
        logger.info(
            "DISSERTATION_DB_URL not set. Enter connection details manually."
        )
        user = input("Postgres username: ").strip()
        password = getpass("Postgres password: ")
        host = input("Host [localhost]: ").strip() or "localhost"
        port = input("Port [5432]: ").strip() or "5432"
        database = input("Database [msc_dissertation]: ").strip() or "msc_dissertation"
        db_url = f"postgresql+psycopg2://{user}:{password}@{host}:{port}/{database}"
    return create_engine(db_url)


def load_to_postgres(df: pd.DataFrame, engine: Engine) -> None:
    """Write the combined holdings table to raw_data.etf_holdings.

    Uses if_exists="replace" so the table always reflects the most recent
    holdings snapshot; historical snapshots are not retained by this
    script. If a time-series of holdings is later required, switch to
    if_exists="append" and add a snapshot_date column.
    """
    df.to_sql(
        TARGET_TABLE,
        engine,
        schema=TARGET_SCHEMA,
        if_exists="replace",
        index=False,
    )
    logger.info(
        "Wrote %d rows to %s.%s", len(df), TARGET_SCHEMA, TARGET_TABLE
    )


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------


def main() -> None:
    combined = build_combined_holdings(HOLDINGS_DIR)
    engine = get_engine()
    load_to_postgres(combined, engine)


if __name__ == "__main__":
    main()
