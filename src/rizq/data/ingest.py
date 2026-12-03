from __future__ import annotations

from datetime import UTC, date, datetime
from pathlib import Path

import pandas as pd
import structlog

from rizq.config import Settings
from rizq.data.alpaca_source import (
    ACTION_COLUMNS,
    fetch_alpaca_corporate_actions,
    fetch_alpaca_daily,
)
from rizq.data.schemas import Bar

log = structlog.get_logger(__name__)

REQUIRED_COLUMNS = {"ticker", "session_date", "open", "high", "low", "close", "volume"}
STORED_COLUMNS = [
    "session_date",
    "open",
    "high",
    "low",
    "close",
    "volume",
    "as_of",
    "observed_at",
    "adjusted",
    "source",
]


def write_curated_bars(
    df: pd.DataFrame,
    curated_zone: Path,
    source: str,
    observed_at: datetime | None = None,
) -> dict[str, int]:
    """Merge normalized daily bars into the curated zone, one file per ticker.

    Expects columns: ticker, session_date, open, high, low, close, volume.

    Existing rows for other sessions are kept, so ingesting a short date range never
    drops history. A session that is already stored is replaced by the new row, and
    `source` records where each row came from. Returns the rows written per ticker in
    this call (not the file's total).
    """
    missing = REQUIRED_COLUMNS - set(df.columns)
    if missing:
        raise ValueError(f"DataFrame missing required columns: {sorted(missing)}")
    if df.empty:
        return {}

    when = observed_at or datetime.now()

    out = df.copy()
    out["session_date"] = pd.to_datetime(out["session_date"]).dt.normalize()
    out["as_of"] = out["session_date"]
    out["observed_at"] = when
    out["adjusted"] = False
    out["source"] = source

    first = out.iloc[0]
    Bar(
        ticker=str(first["ticker"]),
        session_date=pd.Timestamp(first["session_date"]).date(),
        open=float(first["open"]),
        high=float(first["high"]),
        low=float(first["low"]),
        close=float(first["close"]),
        volume=int(first["volume"]),
        as_of=pd.Timestamp(first["session_date"]).date(),
        observed_at=when,
    )

    bars_dir = curated_zone / "bars"
    counts: dict[str, int] = {}
    for ticker, group in out.groupby("ticker"):
        ticker_str = str(ticker)
        ticker_dir = bars_dir / f"ticker={ticker_str}"
        ticker_dir.mkdir(parents=True, exist_ok=True)
        path = ticker_dir / "data.parquet"

        new_rows = group[STORED_COLUMNS]
        if path.exists():
            existing = pd.read_parquet(path)
            if "source" not in existing.columns:
                existing["source"] = "unknown"
            kept = existing[~existing["session_date"].isin(new_rows["session_date"])]
            merged = pd.concat([kept[STORED_COLUMNS], new_rows], ignore_index=True)
        else:
            merged = new_rows
        merged = merged.sort_values("session_date").reset_index(drop=True)
        merged.to_parquet(path, index=False)

        counts[ticker_str] = len(group)
        log.info(
            "curated_bars_written",
            ticker=ticker_str,
            rows=len(group),
            total_rows=len(merged),
            source=source,
            path=str(path),
        )

    return counts


def write_corporate_actions(
    df: pd.DataFrame,
    curated_zone: Path,
    observed_at: datetime | None = None,
) -> int:
    """Merge corporate actions into the curated zone. Returns the file's total row count.

    An empty `df` still writes the file: "we asked and there were none" must be
    distinguishable from "we never asked", because `get_bars(adjusted=True)` refuses to
    run without it.
    """
    out_dir = curated_zone / "corporate_actions"
    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / "data.parquet"

    new_rows = df[ACTION_COLUMNS].copy()
    new_rows["effective_date"] = pd.to_datetime(new_rows["effective_date"])
    new_rows["observed_at"] = observed_at or datetime.now()

    if path.exists():
        merged = pd.concat([pd.read_parquet(path), new_rows], ignore_index=True)
    else:
        merged = new_rows
    merged = (
        merged.drop_duplicates(subset=["ticker", "effective_date", "kind"], keep="last")
        .sort_values(["ticker", "effective_date"])
        .reset_index(drop=True)
    )
    merged.to_parquet(path, index=False)
    log.info("corporate_actions_written", rows=len(new_rows), total_rows=len(merged))
    return len(merged)


def _archive_raw(df: pd.DataFrame, raw_dir: Path, name: str) -> None:
    raw_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    path = raw_dir / f"{name}_{stamp}.parquet"
    df.to_parquet(path, index=False)
    log.info("raw_archived", path=str(path), rows=len(df))


def ingest_daily_bars(
    tickers: list[str],
    start: date,
    end: date,
    settings: Settings,
) -> dict[str, int]:
    """Fetch raw daily bars and corporate actions from Alpaca and merge them into curated.

    Corporate actions are always fetched from 2000-01-01, not from `start`: a split that
    happened before the requested window still has to be known for adjustment to be right.
    """
    bars = fetch_alpaca_daily(
        tickers=tickers,
        start=start,
        end=end,
        api_key=settings.alpaca_paper_api_key,
        secret_key=settings.alpaca_paper_secret_key,
    )
    actions = fetch_alpaca_corporate_actions(
        tickers=tickers,
        start=date(2000, 1, 1),
        end=end,
        api_key=settings.alpaca_paper_api_key,
        secret_key=settings.alpaca_paper_secret_key,
    )

    raw_dir = settings.raw_zone / "alpaca"
    _archive_raw(bars, raw_dir, f"bars_{start.isoformat()}_{end.isoformat()}")
    _archive_raw(actions, raw_dir, f"corporate_actions_{end.isoformat()}")

    write_corporate_actions(actions, settings.curated_zone)
    return write_curated_bars(bars, settings.curated_zone, source="alpaca_sip")
