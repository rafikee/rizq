from __future__ import annotations

from datetime import date
from typing import Any

import pandas as pd

from rizq.data.minute_bars import fetch_alpaca_minutes


class FakeClient:
    def __init__(self, df: pd.DataFrame) -> None:
        self.df = df
        self.request: Any = None

    def get_stock_bars(self, request: Any) -> Any:
        self.request = request
        return type("Response", (), {"df": self.df})()


def test_only_the_regular_session_is_kept_in_new_york_time() -> None:
    # 2024-01-02 is winter time: 09:30 New York is 14:30 UTC, 16:00 is 21:00 UTC.
    stamps = ["13:00", "14:29", "14:30", "20:59", "21:00"]
    idx = pd.MultiIndex.from_tuples(
        [("AAA", pd.Timestamp(f"2024-01-02 {t}", tz="UTC")) for t in stamps],
        names=["symbol", "timestamp"],
    )
    df = pd.DataFrame(
        {"open": 1.0, "high": 2.0, "low": 0.5, "close": 1.5, "volume": 10, "vwap": 1.2}, index=idx
    )
    client = FakeClient(df)
    out = fetch_alpaca_minutes("AAA", date(2024, 1, 2), "k", "s", client=client)
    assert [t.strftime("%H:%M") for t in out["timestamp"]] == ["09:30", "15:59"]
    assert list(out.columns) == ["timestamp", "open", "high", "low", "close", "volume"]
    assert client.request.asof == "2024-01-02"
    assert str(client.request.adjustment.value) == "raw"


def test_no_bars_gives_an_empty_frame_with_the_right_columns() -> None:
    out = fetch_alpaca_minutes("AAA", date(2024, 1, 2), "k", "s", client=FakeClient(pd.DataFrame()))
    assert out.empty and list(out.columns) == [
        "timestamp",
        "open",
        "high",
        "low",
        "close",
        "volume",
    ]
