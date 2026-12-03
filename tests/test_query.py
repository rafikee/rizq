from __future__ import annotations

from datetime import date, datetime, timedelta
from pathlib import Path

import pandas as pd
import pytest

from rizq.data.query import (
    MissingCorporateActionsError,
    _apply_splits,
    get_bars,
    get_sessions,
)


def _write_bars(curated: Path, ticker: str, start: date, prices: list[float]) -> None:
    sessions = [start + timedelta(days=i) for i in range(len(prices))]
    df = pd.DataFrame(
        {
            "session_date": pd.to_datetime(sessions),
            "open": prices,
            "high": [p * 1.01 for p in prices],
            "low": [p * 0.99 for p in prices],
            "close": prices,
            "volume": [1_000_000] * len(prices),
            "as_of": pd.to_datetime(sessions),
            "observed_at": [datetime.now()] * len(prices),
            "adjusted": [False] * len(prices),
        }
    )
    out_dir = curated / "bars" / f"ticker={ticker}"
    out_dir.mkdir(parents=True, exist_ok=True)
    df.to_parquet(out_dir / "data.parquet", index=False)


def _write_splits(curated: Path, rows: list[dict[str, object]]) -> None:
    out_dir = curated / "corporate_actions"
    out_dir.mkdir(parents=True, exist_ok=True)
    pd.DataFrame(rows).to_parquet(out_dir / "data.parquet", index=False)


def test_get_bars_unadjusted_returns_raw_prices(tmp_path: Path) -> None:
    _write_bars(tmp_path, "AMD", date(2024, 1, 1), [100.0, 110.0, 120.0])

    df = get_bars("AMD", date(2024, 1, 1), date(2024, 1, 3), tmp_path, adjusted=False)

    assert len(df) == 3
    assert list(df.columns) == ["ticker", "session_date", "open", "high", "low", "close", "volume"]
    assert df["close"].tolist() == [100.0, 110.0, 120.0]
    assert df["ticker"].iloc[0] == "AMD"


def test_get_bars_filters_by_date_range(tmp_path: Path) -> None:
    _write_bars(tmp_path, "AMD", date(2024, 1, 1), [100.0, 101.0, 102.0, 103.0, 104.0])

    df = get_bars("AMD", date(2024, 1, 2), date(2024, 1, 4), tmp_path)

    assert len(df) == 3
    assert df["close"].tolist() == [101.0, 102.0, 103.0]


def test_get_bars_adjusted_applies_split(tmp_path: Path) -> None:
    _write_bars(tmp_path, "AMD", date(2024, 1, 1), [100.0, 100.0, 100.0, 100.0])
    _write_splits(
        tmp_path,
        [
            {
                "ticker": "AMD",
                "effective_date": date(2024, 1, 3),
                "kind": "split",
                "split_ratio": 2.0,
                "cash_amount": None,
                "observed_at": datetime.now(),
            }
        ],
    )

    df = get_bars("AMD", date(2024, 1, 1), date(2024, 1, 4), tmp_path, adjusted=True)

    assert df["close"].tolist() == pytest.approx([50.0, 50.0, 100.0, 100.0])
    assert df["volume"].tolist() == [2_000_000, 2_000_000, 1_000_000, 1_000_000]


def test_get_bars_missing_ticker_returns_empty(tmp_path: Path) -> None:
    _write_bars(tmp_path, "AMD", date(2024, 1, 1), [100.0])

    df = get_bars("MU", date(2024, 1, 1), date(2024, 1, 5), tmp_path)

    assert df.empty


def test_get_sessions_returns_sorted_union(tmp_path: Path) -> None:
    _write_bars(tmp_path, "AMD", date(2024, 1, 1), [100.0, 100.0])
    _write_bars(tmp_path, "MU", date(2024, 1, 2), [50.0, 50.0])

    sessions = get_sessions(["AMD", "MU"], date(2024, 1, 1), date(2024, 1, 3), tmp_path)

    assert sessions == [date(2024, 1, 1), date(2024, 1, 2), date(2024, 1, 3)]


def test_apply_splits_compounds_multiple_splits() -> None:
    bars = pd.DataFrame(
        {
            "ticker": ["AMD"] * 5,
            "session_date": pd.to_datetime(
                [
                    date(2024, 1, 1),
                    date(2024, 6, 1),
                    date(2024, 6, 2),
                    date(2025, 1, 1),
                    date(2025, 1, 2),
                ]
            ),
            "open": [100.0] * 5,
            "high": [100.0] * 5,
            "low": [100.0] * 5,
            "close": [100.0] * 5,
            "volume": [1_000_000] * 5,
        }
    )
    splits = pd.DataFrame(
        {
            "effective_date": [date(2025, 1, 1), date(2024, 6, 1)],
            "split_ratio": [3.0, 2.0],
        }
    )

    adjusted = _apply_splits(bars, splits)

    assert adjusted["close"].tolist() == pytest.approx(
        [100.0 / 6, 100.0 / 3, 100.0 / 3, 100.0, 100.0]
    )


def test_get_bars_adjusted_without_corporate_actions_fails_closed(tmp_path: Path) -> None:
    _write_bars(tmp_path, "AMD", date(2024, 1, 1), [100.0, 110.0])
    with pytest.raises(MissingCorporateActionsError):
        get_bars("AMD", date(2024, 1, 1), date(2024, 1, 2), tmp_path, adjusted=True)


def test_engine_on_adjusted_bars_sees_no_gap_across_a_split(tmp_path: Path) -> None:
    """A position held through a 10-for-1 split must not be stopped out by it."""
    from rizq.backtest.engine import run_backtest
    from rizq.backtest.schemas import BacktestConfig, EnterLong

    start = date(2024, 1, 1)
    _write_bars(tmp_path, "TTD", start, [600.0, 600.0, 600.0, 60.0, 61.0])
    _write_splits(
        tmp_path,
        [
            {
                "ticker": "TTD",
                "effective_date": pd.Timestamp(start + timedelta(days=3)),
                "kind": "split",
                "split_ratio": 10.0,
                "cash_amount": None,
            }
        ],
    )
    sessions = get_sessions(["TTD"], start, start + timedelta(days=4), tmp_path)

    class BuyOnce:
        name = "buy_once"

        def on_close(self, market, positions):  # type: ignore[no-untyped-def]
            if market.asof == sessions[0]:
                return [EnterLong(ticker="TTD", stop_price=55.0, reasons=["x"])]
            return []

    result = run_backtest(
        signal=BuyOnce(),
        tickers=["TTD"],
        sessions=sessions,
        bars_loader=lambda t: get_bars(t, start, sessions[-1], tmp_path, adjusted=True),
        cfg=BacktestConfig(initial_capital=100_000.0, slippage_bps=0.0, position_pct=0.10),
    )

    (trade,) = result.trades
    assert trade.status == "open"
    assert trade.entry_price == pytest.approx(60.0)
    assert trade.qty == 166
    assert trade.exit_price == pytest.approx(61.0)
