from __future__ import annotations

from datetime import date, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pandas as pd
import pytest

from rizq.data.alpaca_source import (
    ACTION_COLUMNS,
    BAR_COLUMNS,
    _normalize_actions,
    _normalize_bars,
    fetch_alpaca_daily,
)
from rizq.data.ingest import write_corporate_actions, write_curated_bars


def _sample_curated_df() -> pd.DataFrame:
    return pd.DataFrame(
        {
            "ticker": ["AMD", "AMD", "MU", "MU"],
            "session_date": pd.to_datetime(
                [date(2024, 1, 1), date(2024, 1, 2), date(2024, 1, 1), date(2024, 1, 2)]
            ),
            "open": [100.0, 101.0, 50.0, 51.0],
            "high": [102.0, 103.0, 52.0, 53.0],
            "low": [99.0, 100.0, 49.0, 50.0],
            "close": [101.0, 102.0, 51.0, 52.0],
            "volume": [1_000_000, 1_100_000, 500_000, 600_000],
        }
    )


def test_write_curated_bars_partitions_by_ticker(tmp_path: Path) -> None:
    counts = write_curated_bars(
        _sample_curated_df(),
        tmp_path,
        source="alpaca_sip",
        observed_at=datetime(2026, 5, 13, 12, 0, 0),
    )

    assert counts == {"AMD": 2, "MU": 2}
    assert (tmp_path / "bars" / "ticker=AMD" / "data.parquet").exists()
    assert (tmp_path / "bars" / "ticker=MU" / "data.parquet").exists()

    amd = pd.read_parquet(tmp_path / "bars" / "ticker=AMD" / "data.parquet")
    assert list(amd.columns) == [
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
    assert len(amd) == 2
    assert (amd["adjusted"] == False).all()  # noqa: E712


def test_write_curated_bars_rejects_missing_columns(tmp_path: Path) -> None:
    df = _sample_curated_df().drop(columns=["volume"])
    with pytest.raises(ValueError, match="missing required columns"):
        write_curated_bars(df, tmp_path, source="x")


def test_write_curated_bars_empty_returns_empty_counts(tmp_path: Path) -> None:
    df = _sample_curated_df().iloc[0:0]
    assert write_curated_bars(df, tmp_path, source="x") == {}


def test_write_curated_bars_merges_instead_of_overwriting(tmp_path: Path) -> None:
    """A second ingest for a shorter range must not drop history, and a re-fetched
    session replaces the stored row."""
    write_curated_bars(_sample_curated_df(), tmp_path, source="old_feed")

    update = pd.DataFrame(
        {
            "ticker": ["AMD", "AMD"],
            "session_date": pd.to_datetime([date(2024, 1, 2), date(2024, 1, 3)]),
            "open": [201.0, 202.0],
            "high": [203.0, 204.0],
            "low": [200.0, 201.0],
            "close": [202.0, 203.0],
            "volume": [9, 9],
        }
    )
    counts = write_curated_bars(update, tmp_path, source="alpaca_sip")

    assert counts == {"AMD": 2}
    amd = pd.read_parquet(tmp_path / "bars" / "ticker=AMD" / "data.parquet")
    assert [d.date() for d in amd["session_date"]] == [
        date(2024, 1, 1),
        date(2024, 1, 2),
        date(2024, 1, 3),
    ]
    assert amd["close"].tolist() == [101.0, 202.0, 203.0]
    assert amd["source"].tolist() == ["old_feed", "alpaca_sip", "alpaca_sip"]
    mu = pd.read_parquet(tmp_path / "bars" / "ticker=MU" / "data.parquet")
    assert len(mu) == 2


def test_write_corporate_actions_dedupes_and_writes_even_when_empty(tmp_path: Path) -> None:
    empty = pd.DataFrame(columns=ACTION_COLUMNS)
    assert write_corporate_actions(empty, tmp_path) == 0
    assert (tmp_path / "corporate_actions" / "data.parquet").exists()

    split = pd.DataFrame(
        [
            {
                "ticker": "TTD",
                "effective_date": pd.Timestamp("2021-06-17"),
                "kind": "split",
                "split_ratio": 10.0,
                "cash_amount": None,
            }
        ],
        columns=ACTION_COLUMNS,
    )
    assert write_corporate_actions(split, tmp_path) == 1
    assert write_corporate_actions(split, tmp_path) == 1


def test_normalize_alpaca_bars_uses_new_york_session_date() -> None:
    # alpaca-py returns a (symbol, timestamp) index; daily bars are stamped at midnight
    # New York time, i.e. 05:00 UTC in winter and 04:00 UTC in summer.
    index = pd.MultiIndex.from_tuples(
        [
            ("AMD", pd.Timestamp("2024-01-02 05:00", tz="UTC")),
            ("AMD", pd.Timestamp("2024-07-01 04:00", tz="UTC")),
        ],
        names=["symbol", "timestamp"],
    )
    raw = pd.DataFrame(
        {
            "open": [100.0, 101.0],
            "high": [102.0, 103.0],
            "low": [99.0, 100.0],
            "close": [101.0, 102.0],
            "volume": [1_000_000.0, 1_100_000.0],
            "trade_count": [1.0, 1.0],
            "vwap": [100.5, 101.5],
        },
        index=index,
    )

    out = _normalize_bars(raw)

    assert list(out.columns) == BAR_COLUMNS
    assert [d.date() for d in out["session_date"]] == [date(2024, 1, 2), date(2024, 7, 1)]
    assert out["volume"].tolist() == [1_000_000, 1_100_000]


def test_normalize_alpaca_actions_split_ratio_is_new_per_old() -> None:
    data = {
        "forward_splits": [
            SimpleNamespace(symbol="TTD", ex_date=date(2021, 6, 17), new_rate=10.0, old_rate=1.0)
        ],
        "reverse_splits": [
            SimpleNamespace(symbol="XYZ", ex_date=date(2022, 1, 3), new_rate=1.0, old_rate=20.0)
        ],
        "cash_dividends": [SimpleNamespace(symbol="MU", ex_date=date(2024, 1, 5), rate=0.115)],
    }

    out = _normalize_actions(data)

    by_ticker = {r.ticker: r for r in out.itertuples()}
    assert by_ticker["TTD"].split_ratio == pytest.approx(10.0)
    assert by_ticker["XYZ"].split_ratio == pytest.approx(0.05)
    assert by_ticker["MU"].kind == "dividend"
    assert by_ticker["MU"].cash_amount == pytest.approx(0.115)


def _alpaca_df(rows: list[tuple[str, str, float]]) -> pd.DataFrame:
    index = pd.MultiIndex.from_tuples(
        [(sym, pd.Timestamp(f"{d} 05:00", tz="UTC")) for sym, d, _ in rows],
        names=["symbol", "timestamp"],
    )
    px = [p for _, _, p in rows]
    return pd.DataFrame(
        {"open": px, "high": px, "low": px, "close": px, "volume": [1000.0] * len(rows)},
        index=index,
    )


def test_fetch_alpaca_daily_keeps_only_sessions_of_the_current_holder() -> None:
    """IOT in January belonged to another company (as-of fetch has it, today's security
    does not). ASTS in January was a SPAC shell under another ticker (today's security
    has it, the as-of fetch does not). Neither row may survive."""
    as_of = {
        "2024-01-31": _alpaca_df([("IOT", "2024-01-10", 12.0), ("AMD", "2024-01-10", 100.0)]),
        "2024-02-29": _alpaca_df(
            [("IOT", "2024-02-12", 25.0), ("ASTS", "2024-02-12", 9.0), ("AMD", "2024-02-12", 101.0)]
        ),
    }
    today = _alpaca_df(
        [
            ("ASTS", "2024-01-10", 10.0),
            ("AMD", "2024-01-10", 100.0),
            ("IOT", "2024-02-12", 25.0),
            ("ASTS", "2024-02-12", 9.0),
            ("AMD", "2024-02-12", 101.0),
        ]
    )
    fake_client = MagicMock()
    fake_client.get_stock_bars.side_effect = lambda req: MagicMock(
        df=today if req.asof is None else as_of[req.asof]
    )

    out = fetch_alpaca_daily(
        ["AMD", "ASTS", "IOT"], date(2024, 1, 1), date(2024, 2, 29), "k", "s", client=fake_client
    )

    got = sorted((r.ticker, r.session_date.date().isoformat()) for r in out.itertuples())
    assert got == [
        ("AMD", "2024-01-10"),
        ("AMD", "2024-02-12"),
        ("ASTS", "2024-02-12"),
        ("IOT", "2024-02-12"),
    ]

    requests = [c.args[0] for c in fake_client.get_stock_bars.call_args_list]
    assert [r.asof for r in requests] == ["2024-01-31", "2024-02-29", None]
    assert all(r.adjustment.value == "raw" and r.feed.value == "sip" for r in requests)
