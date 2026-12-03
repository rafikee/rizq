from __future__ import annotations

from collections.abc import Mapping, Sequence

import numpy as np
import pandas as pd

from rizq.backtest.protocol import MarketView
from rizq.backtest.schemas import EnterLong, Intent, PositionView, SetStop


def _atr(bars: pd.DataFrame, window: int) -> float:
    prev_close = bars["close"].shift(1)
    true_range = pd.concat(
        [
            bars["high"] - bars["low"],
            (bars["high"] - prev_close).abs(),
            (bars["low"] - prev_close).abs(),
        ],
        axis=1,
    ).max(axis=1)
    return float(true_range.rolling(window).mean().iloc[-1])


class DonchianBreakout:
    """Reference strategy for the order-intent contract. An engine check, not a rule
    anyone should trade.

    Entry: a one-day buy-stop a cent above the highest high of the last `entry_window`
    sessions, capped at `max_gap_atr` ATRs above it so a big gap is not chased.
    Initial stop: `stop_atr` ATRs below the trigger.
    Exit: only the stop, which trails `trail_atr` ATRs under the highest close.

    Entries are computed on the whole market at once from the arrays, and need an
    unbroken run of `entry_window + 1` sessions (a halt or a missing bar sits a name
    out until the window is clean again). Trailing stops for the few names held are
    computed per ticker from its own bars, gaps or not.

    On a broad universe a buy-stop on every name every night is thousands of orders,
    nearly all of which cannot fill. `near_atr` keeps only names closing within that
    many ATRs of their trigger, and `max_orders` keeps the strongest by `rank_window`
    return, strongest first, since the order of intents is who gets the cash. Both
    are off by default, which is the configuration the golden test pins.

    It exists to exercise buy-stop entries, risk-based sizing, initial and trailing
    stops, and gap fills through the golden test.
    """

    entry_window = 55
    atr_window = 20
    stop_atr = 2.0
    trail_atr = 3.0
    max_gap_atr = 1.0
    rank_window = 126

    def __init__(
        self,
        name: str = "donchian_breakout",
        near_atr: float | None = None,
        max_orders: int | None = None,
    ) -> None:
        self.name = name
        self.near_atr = near_atr
        self.max_orders = max_orders

    def on_close(
        self, market: MarketView, positions: Mapping[str, PositionView]
    ) -> Sequence[Intent]:
        intents: list[Intent] = []
        for ticker, held in sorted(positions.items()):
            bars = market.bars[ticker]
            if ticker not in market.traded_today or len(bars) < self.entry_window + 1:
                continue
            atr = _atr(bars, self.atr_window)
            if pd.isna(atr) or atr <= 0:
                continue
            trail = held.highest_close - self.trail_atr * atr
            if held.stop is None or trail > held.stop:
                intents.append(
                    SetStop(
                        ticker=ticker,
                        stop_price=trail,
                        reasons=[f"trail {self.trail_atr:g} ATR under highest close"],
                    )
                )

        w, aw = self.entry_window, self.atr_window
        if market.close.shape[0] < w + 1:
            return intents
        high, low, close = (
            np.asarray(a[-(w + 1) :]) for a in (market.high, market.low, market.close)
        )
        ok = np.isfinite(close).all(axis=0)
        if market.eligible is not None:
            ok &= market.eligible
        cols = np.flatnonzero(ok)
        cols = cols[[market.symbols[j] not in positions for j in cols]]
        if cols.size == 0:
            return intents

        high, low, close = high[:, cols], low[:, cols], close[:, cols]
        prev = close[-(aw + 1) : -1]
        h, lo_ = high[-aw:], low[-aw:]
        true_range = np.maximum(h - lo_, np.maximum(np.abs(h - prev), np.abs(lo_ - prev)))
        atr_all = true_range.mean(axis=0)
        # one cent at the day's real price, not at the split-adjusted one
        tick = 0.01
        if market.raw_close is not None:
            tick = 0.01 * close[-1] / np.asarray(market.raw_close[-1])[cols]
        trigger_all = high[-w:].max(axis=0) + tick

        keep = atr_all > 0
        if self.near_atr is not None:
            keep &= trigger_all - close[-1] <= self.near_atr * atr_all
        order = sorted(np.flatnonzero(keep), key=lambda i: market.symbols[cols[i]])
        if self.max_orders is not None:
            rw = self.rank_window
            if market.close.shape[0] > rw:
                then = np.asarray(market.close[-(rw + 1)])[cols]
                strength = np.where(np.isfinite(then) & (then > 0), close[-1] / then, -np.inf)
            else:
                strength = np.full(cols.size, -np.inf)
            order = sorted(order, key=lambda i: -strength[i])[: self.max_orders]

        for i in order:
            trigger, atr = float(trigger_all[i]), float(atr_all[i])
            intents.append(
                EnterLong(
                    ticker=market.symbols[cols[i]],
                    order_type="stop",
                    trigger_price=trigger,
                    max_price=trigger + self.max_gap_atr * atr,
                    stop_price=trigger - self.stop_atr * atr,
                    reasons=[
                        f"buy-stop above {self.entry_window}-day high {trigger:.2f}",
                        f"initial stop {self.stop_atr:g} ATR ({atr:.2f}) below trigger",
                    ],
                )
            )
        return intents


donchian_breakout = DonchianBreakout()
donchian_breakout_broad = DonchianBreakout("donchian_breakout_broad", near_atr=1.0, max_orders=50)
