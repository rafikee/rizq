from __future__ import annotations

from collections.abc import Mapping, Sequence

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

    It exists to exercise buy-stop entries, risk-based sizing, initial and trailing
    stops, and gap fills through the golden test.
    """

    name = "donchian_breakout"

    entry_window = 55
    atr_window = 20
    stop_atr = 2.0
    trail_atr = 3.0
    max_gap_atr = 1.0

    def on_close(
        self, market: MarketView, positions: Mapping[str, PositionView]
    ) -> Sequence[Intent]:
        intents: list[Intent] = []
        for ticker in sorted(market.traded_today):
            bars = market.bars[ticker]
            if len(bars) < self.entry_window + 1:
                continue
            atr = _atr(bars, self.atr_window)
            if pd.isna(atr) or atr <= 0:
                continue

            held = positions.get(ticker)
            if held is not None:
                trail = held.highest_close - self.trail_atr * atr
                if held.stop is None or trail > held.stop:
                    intents.append(
                        SetStop(
                            ticker=ticker,
                            stop_price=trail,
                            reasons=[f"trail {self.trail_atr:g} ATR under highest close"],
                        )
                    )
                continue

            trigger = float(bars["high"].iloc[-self.entry_window :].max()) + 0.01
            intents.append(
                EnterLong(
                    ticker=ticker,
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
