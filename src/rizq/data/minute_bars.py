"""1-minute bars from Alpaca, one ticker and one session at a time.

Read-only market data, same as `alpaca_source`. Used to settle what a daily bar cannot
(see `rizq.backtest.entry_day`), so it is fetched only for the few ticker-days that
need it.
"""

from __future__ import annotations

from datetime import date, datetime, time
from typing import Any
from zoneinfo import ZoneInfo

import pandas as pd

from rizq.backtest.entry_day import MINUTE_COLUMNS

MARKET_TZ = ZoneInfo("America/New_York")
SESSION_OPEN, SESSION_CLOSE = time(9, 30), time(16, 0)


def fetch_alpaca_minutes(
    symbol: str, day: date, api_key: str, secret_key: str, client: Any | None = None
) -> pd.DataFrame:
    """Raw regular-session 1-minute SIP bars for `symbol` on `day`, oldest first.

    `asof=day` asks for whoever held the ticker that day. Timestamps are New York wall
    time. Empty when Alpaca has nothing.
    """
    from alpaca.data.enums import Adjustment, DataFeed
    from alpaca.data.requests import StockBarsRequest
    from alpaca.data.timeframe import TimeFrame

    data_client: Any = client
    if data_client is None:
        from alpaca.data.historical import StockHistoricalDataClient

        data_client = StockHistoricalDataClient(api_key=api_key, secret_key=secret_key)

    request = StockBarsRequest(
        symbol_or_symbols=symbol,
        timeframe=TimeFrame.Minute,
        start=datetime.combine(day, SESSION_OPEN, MARKET_TZ),
        end=datetime.combine(day, SESSION_CLOSE, MARKET_TZ),
        adjustment=Adjustment.RAW,
        feed=DataFeed.SIP,
        asof=day.isoformat(),
    )
    df = data_client.get_stock_bars(request).df
    if df.empty:
        return pd.DataFrame(columns=MINUTE_COLUMNS)
    flat = df.reset_index()
    local = pd.to_datetime(flat["timestamp"], utc=True).dt.tz_convert(MARKET_TZ)
    flat["timestamp"] = local.dt.tz_localize(None)
    in_session = (local.dt.time >= SESSION_OPEN) & (local.dt.time < SESSION_CLOSE)
    out = flat.loc[in_session, MINUTE_COLUMNS].sort_values("timestamp").reset_index(drop=True)
    for column in MINUTE_COLUMNS[1:]:
        out[column] = out[column].astype(float)
    return pd.DataFrame(out)
