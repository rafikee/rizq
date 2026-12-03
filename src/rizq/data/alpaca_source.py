"""Alpaca market data: the price source for rizq.

Read-only. This module talks to Alpaca's *data* API only and never touches the trading API.

Why Alpaca and not Databento for prices: Databento's per-exchange daily bars
(`XNAS.ITCH`, `XNYS.PILLAR`) include extended-hours prints in open/high/low/close and carry
only that venue's volume. Alpaca's SIP daily bars are the regular session with consolidated
volume, which is what a pivot, a stop check or a volume rule actually needs. Bars are fetched
raw (unadjusted); splits are stored separately and applied at query time.
"""

from __future__ import annotations

from datetime import date, datetime, time, timedelta
from typing import Any

import pandas as pd
import structlog

log = structlog.get_logger(__name__)

BAR_COLUMNS = ["ticker", "session_date", "open", "high", "low", "close", "volume"]
ACTION_COLUMNS = ["ticker", "effective_date", "kind", "split_ratio", "cash_amount"]
MARKET_TZ = "America/New_York"


def _normalize_bars(df: pd.DataFrame) -> pd.DataFrame:
    """Map an alpaca-py bars DataFrame (index: symbol, timestamp) to curated columns."""
    if df.empty:
        return pd.DataFrame(columns=BAR_COLUMNS)
    flat = df.reset_index()
    missing = {"symbol", "timestamp", "open", "high", "low", "close", "volume"} - set(flat.columns)
    if missing:
        raise RuntimeError(f"Alpaca bars response missing columns: {sorted(missing)}")
    ts = pd.to_datetime(flat["timestamp"], utc=True)
    # Daily bars are stamped at midnight New York time, which is 04:00 or 05:00 UTC.
    session = ts.dt.tz_convert(MARKET_TZ).dt.tz_localize(None).dt.normalize()
    return pd.DataFrame(
        {
            "ticker": flat["symbol"].astype(str).to_numpy(),
            "session_date": session.to_numpy(),
            "open": flat["open"].astype(float).to_numpy(),
            "high": flat["high"].astype(float).to_numpy(),
            "low": flat["low"].astype(float).to_numpy(),
            "close": flat["close"].astype(float).to_numpy(),
            "volume": flat["volume"].astype("int64").to_numpy(),
        }
    )


def _month_chunks(start: date, end: date) -> list[tuple[date, date]]:
    chunks: list[tuple[date, date]] = []
    cursor = start
    while cursor <= end:
        next_month = (cursor.replace(day=1) + timedelta(days=32)).replace(day=1)
        chunks.append((cursor, min(next_month - timedelta(days=1), end)))
        cursor = next_month
    return chunks


def fetch_alpaca_daily(
    tickers: list[str],
    start: date,
    end: date,
    api_key: str,
    secret_key: str,
    client: Any | None = None,
) -> pd.DataFrame:
    """Raw (unadjusted) regular-session daily bars with consolidated volume, for the
    company that holds each ticker today, over the dates it traded under that ticker.

    Alpaca can answer "bars for symbol X" two ways and each is wrong alone:

    - Without `asof` it resolves X as of today and returns that security's whole
      history, including bars from before it carried the ticker. ASTS, HIMS and MVST
      came back with years of pre-merger SPAC-shell bars.
    - With `asof` inside the period it returns whoever held X then. IOT before
      December 2021 is a different company from Samsara.

    So both are fetched (the `asof` one a month at a time) and only sessions present
    in both are kept. A month is the resolution: up to a month of predecessor-ticker
    bars can remain at a ticker change.

    This is right for names that are listed today. It cannot fetch a dead company
    whose ticker has since been reassigned; the survivorship-free universe in Phase 2
    needs the as-of path plus an independent check on who traded (spec section 17).
    """
    from alpaca.data.enums import Adjustment, DataFeed
    from alpaca.data.requests import StockBarsRequest
    from alpaca.data.timeframe import TimeFrame

    data_client: Any = client
    if data_client is None:
        from alpaca.data.historical import StockHistoricalDataClient

        data_client = StockHistoricalDataClient(api_key=api_key, secret_key=secret_key)

    log.info(
        "alpaca_bars_fetch_start",
        symbols=tickers,
        start=start.isoformat(),
        end=end.isoformat(),
    )

    def fetch(chunk_start: date, chunk_end: date, asof: str | None) -> pd.DataFrame:
        request = StockBarsRequest(
            symbol_or_symbols=tickers,
            timeframe=TimeFrame.Day,
            start=datetime.combine(chunk_start, time.min),
            end=datetime.combine(chunk_end, time.max),
            adjustment=Adjustment.RAW,
            feed=DataFeed.SIP,
            asof=asof,
        )
        return _normalize_bars(data_client.get_stock_bars(request).df)

    as_held_then = [
        f for f in (fetch(a, b, b.isoformat()) for a, b in _month_chunks(start, end)) if not f.empty
    ]
    current_security = fetch(start, end, None)
    if not as_held_then or current_security.empty:
        return pd.DataFrame(columns=BAR_COLUMNS)

    bars = pd.concat(as_held_then, ignore_index=True)
    keys = current_security[["ticker", "session_date"]]
    kept = bars.merge(keys, on=["ticker", "session_date"], how="inner")
    dropped = len(bars) - len(kept)
    if dropped:
        log.info("alpaca_bars_other_holder_dropped", rows=dropped)
    return kept[BAR_COLUMNS]


def _normalize_actions(data: dict[str, list[Any]]) -> pd.DataFrame:
    rows: list[dict[str, object]] = []
    for kind in ("forward_splits", "reverse_splits"):
        for a in data.get(kind, []):
            rows.append(
                {
                    "ticker": str(a.symbol),
                    "effective_date": pd.Timestamp(a.ex_date),
                    "kind": "split",
                    # new shares per old share: 10.0 for a 10-for-1, 0.1 for a 1-for-10 reverse
                    "split_ratio": float(a.new_rate) / float(a.old_rate),
                    "cash_amount": None,
                }
            )
    for a in data.get("cash_dividends", []):
        rows.append(
            {
                "ticker": str(a.symbol),
                "effective_date": pd.Timestamp(a.ex_date),
                "kind": "dividend",
                "split_ratio": None,
                "cash_amount": float(a.rate),
            }
        )
    out = pd.DataFrame(rows, columns=ACTION_COLUMNS)
    out["split_ratio"] = out["split_ratio"].astype(float)
    out["cash_amount"] = out["cash_amount"].astype(float)
    return out


def fetch_alpaca_corporate_actions(
    tickers: list[str],
    start: date,
    end: date,
    api_key: str,
    secret_key: str,
    client: Any | None = None,
) -> pd.DataFrame:
    """Splits (forward and reverse) and cash dividends by ex-date.

    Dividends are stored but not yet applied to prices; see `rizq.data.query.get_bars`.
    """
    from alpaca.data.enums import CorporateActionsType
    from alpaca.data.requests import CorporateActionsRequest

    actions_client: Any = client
    if actions_client is None:
        from alpaca.data.historical.corporate_actions import CorporateActionsClient

        actions_client = CorporateActionsClient(api_key=api_key, secret_key=secret_key)

    request = CorporateActionsRequest(
        symbols=tickers,
        types=[
            CorporateActionsType.FORWARD_SPLIT,
            CorporateActionsType.REVERSE_SPLIT,
            CorporateActionsType.CASH_DIVIDEND,
        ],
        start=start,
        end=end,
    )
    response = actions_client.get_corporate_actions(request)
    return _normalize_actions(response.data)
