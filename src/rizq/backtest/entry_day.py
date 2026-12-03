"""Did the stop come before or after the entry? Asked of minute bars.

A buy-stop that triggers intraday on a day whose low is at or below the new position's
stop, but whose close is above it, cannot be settled from the daily bar: the low may
have printed before the trigger (the trade survives the day) or after it (stopped out).
The engine asks an `EntryDayResolver`; when it answers None the engine falls back to
`BacktestConfig.ambiguous_entry_day_stop` and counts the case as before.

All prices in a question are the day's real prices, not split-adjusted ones, because
that is what minute bars are in.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Literal, Protocol

import pandas as pd

Verdict = Literal["stopped", "survived"]
MINUTE_COLUMNS = ["timestamp", "open", "high", "low", "close", "volume"]


@dataclass(frozen=True)
class EntryDayQuestion:
    ticker: str
    day: date
    trigger: float
    stop: float
    day_high: float
    day_low: float


class EntryDayResolver(Protocol):
    def __call__(self, question: EntryDayQuestion) -> Verdict | None: ...


TIE = 1e-6
"""Prices are compared with this much slack, in dollars. A trigger built as 30.89 + 0.01
is 30.900000000000002 in floating point, and a print at exactly 30.90 has to count."""


def walk_minutes(minutes: pd.DataFrame, trigger: float, stop: float) -> Verdict | None:
    """Walk one session's minute bars in order.

    The entry is the first minute whose high reaches the trigger. A low at or below the
    stop in any later minute is a stop-out. Inside the entry minute itself the order of
    prints is unknown again, so it is settled only where the bar leaves no doubt: the
    minute opened at or above the trigger (everything in it follows the fill), or it
    closed at or below the stop (the close follows the fill). Otherwise None.

    "Survived" needs the low to be *seen* before the entry. If no minute reaches the
    stop at all, the minute bars are missing the print the daily bar is built on, and
    the answer is None, not survival.
    """
    hit = minutes["high"].to_numpy(float) >= trigger - TIE
    if not hit.any():
        return None
    i = int(hit.argmax())
    at_stop = minutes["low"].to_numpy(float) <= stop + TIE
    if at_stop[i + 1 :].any():
        return "stopped"
    if at_stop[i]:
        opened_through = float(minutes["open"].iloc[i]) >= trigger - TIE
        closed_under = float(minutes["close"].iloc[i]) <= stop + TIE
        return "stopped" if opened_through or closed_under else None
    return "survived" if at_stop[:i].any() else None


class MinuteBarResolver:
    """Answers from 1-minute bars, fetched once per ticker-day and cached on disk.

    A panel label is the company's *latest* ticker (`META` for the years it was FB),
    sometimes with a suffix (`AKTS~2018`), so it is not always what the company traded
    under on the day. `aliases` maps a label to every ticker the company has had; each
    is tried, and the first whose minute bars reproduce the daily bar's high and low
    to within `tolerance` is used. Bars that do not match belong to another company
    or another session and are never walked. `stats` counts every outcome.

    An empty answer from the source is cached like any other; delete the file to ask
    again.
    """

    def __init__(
        self,
        cache_dir: Path,
        fetch: Callable[[str, date], pd.DataFrame],
        aliases: Mapping[str, Sequence[str]] | None = None,
        tolerance: float = 0.001,
    ) -> None:
        self.cache_dir = cache_dir
        self.fetch = fetch
        self.aliases = aliases or {}
        self.tolerance = tolerance
        self.stats: Counter[str] = Counter()

    def symbols(self, ticker: str) -> list[str]:
        """Tickers to try, the label's own first."""
        own = ticker.split("~")[0]
        return list(dict.fromkeys([own, *self.aliases.get(ticker, [])]))

    def minutes(self, symbol: str, day: date) -> pd.DataFrame:
        path = self.cache_dir / symbol / f"{day.isoformat()}.parquet"
        if path.exists():
            return pd.read_parquet(path)
        self.stats["fetched"] += 1
        df = self.fetch(symbol, day)[MINUTE_COLUMNS]
        path.parent.mkdir(parents=True, exist_ok=True)
        df.to_parquet(path, index=False)
        return df

    def _matches(self, minutes: pd.DataFrame, question: EntryDayQuestion) -> bool:
        high, low = float(minutes["high"].max()), float(minutes["low"].min())
        return (
            abs(high / question.day_high - 1) <= self.tolerance
            and abs(low / question.day_low - 1) <= self.tolerance
        )

    def __call__(self, question: EntryDayQuestion) -> Verdict | None:
        found_any = False
        for symbol in self.symbols(question.ticker):
            minutes = self.minutes(symbol, question.day)
            if minutes.empty:
                continue
            found_any = True
            if self._matches(minutes, question):
                verdict = walk_minutes(minutes, question.trigger, question.stop)
                self.stats[verdict or "undecided"] += 1
                return verdict
        self.stats["minute_bars_disagree_with_daily" if found_any else "no_minute_bars"] += 1
        return None
