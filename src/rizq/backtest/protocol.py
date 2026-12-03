from __future__ import annotations

from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass
from datetime import date
from functools import cached_property
from typing import Protocol, runtime_checkable

import numpy as np
import pandas as pd
from numpy.typing import NDArray

from rizq.backtest.schemas import EnterLong, ExitLong, Intent, PositionView, Signal
from rizq.data.panel import Panel

FloatArray = NDArray[np.float64]
BoolArray = NDArray[np.bool_]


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


class _BarsThroughToday(Mapping[str, pd.DataFrame]):
    """`bars[ticker]` as a DataFrame of that ticker's rows through today, built on demand.

    Only tickers that have traded at least once are keys. Fine for a handful of names;
    a strategy that scans thousands should read the arrays on `MarketView` instead.
    """

    def __init__(self, panel: Panel, t: int) -> None:
        self._panel = panel
        self._t = t

    def __getitem__(self, ticker: str) -> pd.DataFrame:
        n = int(self._panel.bar_count[self._t, self._panel.column[ticker]])
        if n == 0:
            raise KeyError(ticker)
        return self._panel.frame(ticker).iloc[:n]

    def __iter__(self) -> Iterator[str]:
        counts = self._panel.bar_count[self._t]
        return (self._panel.symbols[j] for j in np.flatnonzero(counts > 0))

    def __len__(self) -> int:
        return int((self._panel.bar_count[self._t] > 0).sum())


@dataclass(frozen=True, eq=False)
class MarketView:
    """Everything knowable at the close of `asof`.

    The arrays are sessions x symbols, cut off at `asof`: the last row is today, and a
    symbol's column is `column[ticker]`. NaN means no bar that session. Prices and
    volume are split-adjusted (see `rizq.data.panel`); `raw_close` is the price as it
    was on the day, for price floors, and is None when the data source has no raw
    prices. `eligible` is today's row of the universe filter, or None when the run has
    no universe; the engine refuses entries outside it either way.

    The set of columns is itself chosen with hindsight on a broad panel (every name
    that was ever liquid enough to be in the file), so anything computed *across*
    symbols, such as breadth or a relative-strength percentile, must be taken over
    `eligible`, never over every column with a bar.

    `bars[ticker]` is the same data as a per-ticker DataFrame, for every ticker that has
    traded at least once. `traded_today` is the subset with a bar on `asof`.
    """

    asof: date
    symbols: tuple[str, ...]
    column: Mapping[str, int]
    open: FloatArray
    high: FloatArray
    low: FloatArray
    close: FloatArray
    volume: FloatArray
    raw_close: FloatArray | None
    eligible: BoolArray | None
    bars: Mapping[str, pd.DataFrame]

    @classmethod
    def at(cls, panel: Panel, t: int, eligible: BoolArray | None = None) -> MarketView:
        def cut(a: FloatArray) -> FloatArray:
            v = a[: t + 1]
            v.flags.writeable = False
            return v

        return cls(
            asof=panel.dates[t],
            symbols=panel.symbols,
            column=panel.column,
            open=cut(panel.open),
            high=cut(panel.high),
            low=cut(panel.low),
            close=cut(panel.close),
            volume=cut(panel.volume),
            raw_close=None if panel.raw_close is None else cut(panel.raw_close),
            eligible=eligible,
            bars=_BarsThroughToday(panel, t),
        )

    @cached_property
    def traded_mask(self) -> BoolArray:
        """One entry per symbol: True where it has a bar today."""
        mask: BoolArray = np.isfinite(self.close[-1])
        return mask

    @cached_property
    def traded_today(self) -> frozenset[str]:
        return frozenset(self.symbols[j] for j in np.flatnonzero(self.traded_mask))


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
