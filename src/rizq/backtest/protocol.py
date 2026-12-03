from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date
from typing import Protocol, runtime_checkable

import pandas as pd

from rizq.backtest.schemas import EnterLong, ExitLong, Intent, PositionView, Signal


class SignalFunction(Protocol):
    """The original per-ticker contract: one ticker's bars in, enter/exit out.

    `bars` is the per-ticker DataFrame filtered to rows where session_date <= asof.
    The harness enforces this — signal authors never get to see the future.

    Kept because it is enough for simple signals. Anything that ranks across tickers,
    places a stop, or enters on a trigger price needs `Strategy`. `PerTickerStrategy`
    adapts one to the other.
    """

    name: str

    def __call__(self, asof: date, bars: pd.DataFrame) -> Signal | None: ...


@dataclass(frozen=True)
class MarketView:
    """Everything knowable at the close of `asof`.

    `bars[ticker]` holds that ticker's rows with session_date <= asof, for every ticker
    that has traded at least once. `traded_today` is the subset with a bar on `asof`.
    """

    asof: date
    bars: Mapping[str, pd.DataFrame]
    traded_today: frozenset[str]


@runtime_checkable
class Strategy(Protocol):
    """Called once per session, after the close. Orders it returns trade next session.

    It sees the whole market at once, so it can rank across tickers, and its own open
    positions, so it can manage stops and exits.

    The order of the returned intents is their priority: entries are sized and filled
    in that order, so put the best candidates first.
    """

    name: str

    def on_close(
        self, market: MarketView, positions: Mapping[str, PositionView]
    ) -> Sequence[Intent]: ...


class PerTickerStrategy:
    """Run a `SignalFunction` as a `Strategy`: market-on-open entries, no stops."""

    def __init__(self, signal: SignalFunction) -> None:
        self.signal = signal
        self.name = signal.name

    def on_close(
        self, market: MarketView, positions: Mapping[str, PositionView]
    ) -> Sequence[Intent]:
        intents: list[Intent] = []
        for ticker in sorted(market.traded_today):
            sig = self.signal(market.asof, market.bars[ticker])
            if sig is None:
                continue
            if sig.action == "enter_long":
                intents.append(EnterLong(ticker=ticker, reasons=sig.reasons, flags=sig.flags))
            else:
                intents.append(ExitLong(ticker=ticker, reasons=sig.reasons, flags=sig.flags))
        return intents
