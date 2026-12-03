from __future__ import annotations

from datetime import date
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from rizq.data.panel import Panel


def frame(ticker: str, days: list[int], closes: list[float]) -> pd.DataFrame:
    return pd.DataFrame(
        {
            "ticker": ticker,
            "session_date": pd.to_datetime([date(2024, 1, d) for d in days]),
            "open": closes,
            "high": [c + 1 for c in closes],
            "low": [c - 1 for c in closes],
            "close": closes,
            "volume": [100] * len(days),
        }
    )


def small() -> Panel:
    adjusted = {
        "AAA": frame("AAA", [2, 3, 4], [10.0, 11.0, 12.0]),
        "BBB": frame("BBB", [3, 5], [50.0, 52.0]),
    }
    raw = {
        "AAA": frame("AAA", [2, 3, 4], [20.0, 22.0, 12.0]),
        "BBB": frame("BBB", [3, 5], [50.0, 52.0]),
    }
    return Panel.from_bars(adjusted, raw, extra_dates=[date(2024, 1, 8)])


def test_from_bars_aligns_tickers_on_one_calendar() -> None:
    p = small()
    assert p.dates == tuple(date(2024, 1, d) for d in (2, 3, 4, 5, 8))
    assert p.symbols == ("AAA", "BBB")
    np.testing.assert_array_equal(p.close[:, 0], [10.0, 11.0, 12.0, np.nan, np.nan])
    np.testing.assert_array_equal(p.close[:, 1], [np.nan, 50.0, np.nan, 52.0, np.nan])
    assert p.raw_close is not None
    np.testing.assert_array_equal(p.raw_close[:, 0], [20.0, 22.0, 12.0, np.nan, np.nan])
    np.testing.assert_array_equal(p.bar_count[:, 1], [0, 1, 1, 2, 2])
    assert p.sessions(date(2024, 1, 3), date(2024, 1, 5)) == [date(2024, 1, d) for d in (3, 4, 5)]


def test_frame_returns_only_the_sessions_with_a_bar() -> None:
    f = small().frame("BBB")
    assert [ts.date() for ts in f["session_date"]] == [date(2024, 1, 3), date(2024, 1, 5)]
    assert f["close"].tolist() == [50.0, 52.0]
    assert f["high"].tolist() == [51.0, 53.0]


def test_save_and_load_round_trip_is_read_only(tmp_path: Path) -> None:
    p = small()
    p.save(tmp_path / "panel")
    q = Panel.load(tmp_path / "panel")
    assert q.dates == p.dates and q.symbols == p.symbols
    for name in ("open", "high", "low", "close", "volume", "raw_close"):
        np.testing.assert_array_equal(getattr(q, name), getattr(p, name))
    with pytest.raises(ValueError):
        q.close[0, 0] = 1.0


def test_truncate_drops_later_sessions_only() -> None:
    p = small().truncate(date(2024, 1, 3))
    assert p.dates == (date(2024, 1, 2), date(2024, 1, 3))
    np.testing.assert_array_equal(p.close[:, 0], [10.0, 11.0])


def test_duplicate_sessions_are_rejected() -> None:
    with pytest.raises(ValueError, match="no duplicate sessions"):
        Panel.from_bars({"AAA": frame("AAA", [2, 2], [1.0, 2.0])})
