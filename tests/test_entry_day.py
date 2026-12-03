"""Settling entry-day stops from minute bars. Each case is laid out bar by bar."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import date, timedelta
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from rizq.backtest.engine import ENTRY_DAY_FLAG, RESOLVED_FLAG, run_panel_backtest
from rizq.backtest.entry_day import (
    MINUTE_COLUMNS,
    EntryDayQuestion,
    MinuteBarResolver,
    Verdict,
    walk_minutes,
)
from rizq.backtest.protocol import MarketView
from rizq.backtest.schemas import BacktestConfig, EnterLong, Intent, PositionView
from rizq.data.panel import Panel

OHLC = tuple[float, float, float, float]
TRIGGER, STOP = 105.0, 98.0


def minutes(rows: list[OHLC]) -> pd.DataFrame:
    start = pd.Timestamp("2024-01-02 09:30")
    return pd.DataFrame(
        {
            "timestamp": [start + pd.Timedelta(minutes=i) for i in range(len(rows))],
            "open": [r[0] for r in rows],
            "high": [r[1] for r in rows],
            "low": [r[2] for r in rows],
            "close": [r[3] for r in rows],
            "volume": [1000.0] * len(rows),
        },
        columns=MINUTE_COLUMNS,
    )


def test_low_before_the_trigger_means_the_trade_survives() -> None:
    # dips to 97 first, then rallies through 105 and never comes back to 98
    m = minutes(
        [(100, 100, 97, 99), (99, 104, 99, 104), (104, 106, 103, 105), (105, 107, 104, 106)]
    )
    assert walk_minutes(m, TRIGGER, STOP) == "survived"


def test_low_after_the_trigger_means_stopped() -> None:
    # triggers in the second minute, falls to 97 in the fourth
    m = minutes(
        [(100, 101, 100, 101), (101, 106, 101, 105), (105, 105, 100, 100), (100, 100, 97, 99)]
    )
    assert walk_minutes(m, TRIGGER, STOP) == "stopped"


def test_trigger_and_stop_in_the_same_minute() -> None:
    # opened above the trigger: filled at the first print, so the low came after
    assert walk_minutes(minutes([(106, 107, 97, 101)]), TRIGGER, STOP) == "stopped"
    # closed at or below the stop: the close is after the fill
    assert walk_minutes(minutes([(100, 106, 97, 98)]), TRIGGER, STOP) == "stopped"
    # opened below the trigger, traded both levels, closed in between: cannot tell
    assert walk_minutes(minutes([(100, 106, 97, 101)]), TRIGGER, STOP) is None
    # same minute undecided, but a later minute hits the stop anyway
    m = minutes([(100, 106, 97, 101), (101, 101, 98, 99)])
    assert walk_minutes(m, TRIGGER, STOP) == "stopped"


def test_minutes_that_never_reach_the_trigger_give_no_answer() -> None:
    assert walk_minutes(minutes([(100, 104.99, 97, 100)]), TRIGGER, STOP) is None


def test_minutes_that_never_reach_the_stop_give_no_answer() -> None:
    # The daily bar says the low was at or under the stop. If no minute shows it, the
    # minute bars are missing that print, and "survived" would be a guess.
    m = minutes([(100, 100, 99, 99), (99, 106, 99, 105)])
    assert walk_minutes(m, TRIGGER, STOP) is None


def test_a_print_exactly_at_the_trigger_or_the_stop_counts() -> None:
    # 30.89 + 0.01 is 30.900000000000002; the 10:29 bar's high is exactly 30.90.
    trigger = 30.89 + 0.01
    assert trigger > 30.90
    stop = 28.78
    m = minutes([(30.0, 30.90, 28.5, 30.5), (30.5, 31.0, 30.4, 30.9)])
    # Entry is the first minute, which also holds the low: undecided, not "survived".
    assert walk_minutes(m, trigger, stop) is None
    # A low exactly at the stop after the entry is a stop-out.
    m = minutes([(30.0, 30.2, 30.0, 30.1), (30.1, 30.95, 30.1, 30.9), (30.9, 30.9, 28.78, 29.0)])
    assert walk_minutes(m, trigger, 28.78 - 1e-13) == "stopped"


def question(**kw: float) -> EntryDayQuestion:
    base = {"trigger": TRIGGER, "stop": STOP, "day_high": 107.0, "day_low": 97.0}
    return EntryDayQuestion(ticker="AAA~2018", day=date(2024, 1, 2), **{**base, **kw})


def test_resolver_fetches_once_under_the_plain_ticker_and_caches(tmp_path: Path) -> None:
    calls: list[tuple[str, date]] = []
    bars = minutes([(100, 100, 97, 99), (99, 107, 99, 106)])

    def fetch(symbol: str, day: date) -> pd.DataFrame:
        calls.append((symbol, day))
        return bars

    resolver = MinuteBarResolver(tmp_path, fetch)
    assert resolver(question()) == "survived"
    assert MinuteBarResolver(tmp_path, fetch)(question()) == "survived"
    assert calls == [("AAA", date(2024, 1, 2))]
    assert resolver.stats == {"fetched": 1, "survived": 1}


def test_resolver_refuses_minute_bars_that_do_not_match_the_daily_bar(tmp_path: Path) -> None:
    bars = minutes([(100, 100, 97, 99), (99, 107, 99, 106)])
    resolver = MinuteBarResolver(tmp_path, lambda s, d: bars)
    # the daily bar says the high was 120: these minutes are some other security
    assert resolver(question(day_high=120.0)) is None
    assert resolver.stats["minute_bars_disagree_with_daily"] == 1


def test_resolver_refuses_a_mismatch_on_the_low_side_too(tmp_path: Path) -> None:
    bars = minutes([(100, 100, 97, 99), (99, 107, 99, 106)])
    resolver = MinuteBarResolver(tmp_path, lambda s, d: bars)
    assert resolver(question(day_low=96.5)) is None  # 97 vs 96.5 is 0.5% apart
    assert resolver.stats["minute_bars_disagree_with_daily"] == 1


def test_resolver_tries_the_tickers_the_company_used_to_have(tmp_path: Path) -> None:
    """The label is the latest ticker. On the day, the company traded as OLD; NEW
    belonged to nobody (empty) and AAA to a different company (bars that don't match)."""
    right = minutes([(100, 100, 97, 99), (99, 107, 99, 106)])
    other_company = minutes([(50, 55, 49, 52)])
    empty = pd.DataFrame(columns=MINUTE_COLUMNS)
    served = {"AAA": other_company, "NEW": empty, "OLD": right}
    asked: list[str] = []

    def fetch(symbol: str, day: date) -> pd.DataFrame:
        asked.append(symbol)
        return served[symbol]

    resolver = MinuteBarResolver(tmp_path, fetch, aliases={"AAA~2018": ["OLD", "NEW", "AAA"]})
    assert resolver(question()) == "survived"
    assert asked == ["AAA", "OLD"]
    assert resolver.stats == {"fetched": 2, "survived": 1}


def test_resolver_with_no_minute_bars_gives_no_answer(tmp_path: Path) -> None:
    empty = pd.DataFrame(columns=MINUTE_COLUMNS)
    resolver = MinuteBarResolver(tmp_path, lambda s, d: empty)
    assert resolver(question()) is None
    assert resolver(question()) is None  # the empty answer is cached too
    assert resolver.stats == {"fetched": 1, "no_minute_bars": 2}


# ---- the engine asks the right question and obeys the answer -----------------------

START = date(2024, 1, 1)


class BuyStopOnce:
    name = "buy_stop_once"

    def on_close(
        self, market: MarketView, positions: Mapping[str, PositionView]
    ) -> Sequence[Intent]:
        if market.close.shape[0] > 1:
            return []
        return [
            EnterLong(
                ticker="AAA", order_type="stop", trigger_price=10.5, stop_price=9.8, reasons=["t"]
            )
        ]


def ambiguous_panel() -> Panel:
    """Adjusted prices are a tenth of the real ones (a later 10-for-1 split).

    Day 1 in real prices: open 100, high 107, low 97, close 103. The buy-stop at 105
    triggers intraday, the low is under the 98 stop and the close is above it."""
    real = {
        "open": [100.0, 100.0, 103.0],
        "high": [101.0, 107.0, 104.0],
        "low": [99.0, 97.0, 102.0],
        "close": [100.0, 103.0, 103.0],
    }
    adj = {k: np.array(v)[:, None] / 10 for k, v in real.items()}
    return Panel(
        dates=tuple(START + timedelta(days=i) for i in range(3)),
        symbols=("AAA",),
        open=adj["open"],
        high=adj["high"],
        low=adj["low"],
        close=adj["close"],
        volume=np.full((3, 1), 1000.0),
        raw_close=np.array(real["close"])[:, None],
    )


def test_the_question_uses_the_trigger_not_the_price_paid_and_the_fill_days_factor() -> None:
    """Slippage and a cap must not move the trigger that is asked about, and a split
    with its ex-date on the fill day means that day is already in real prices.

    Day 0 is before a 10-for-1 split (adjusted = real / 10); day 1 is the ex-date.
    The order is placed in adjusted units: trigger 10.5, cap 10.6, stop 9.8.
    """
    asked: list[EntryDayQuestion] = []

    def resolver(q: EntryDayQuestion) -> Verdict | None:
        asked.append(q)
        return "survived"

    adj = {
        "open": [10.0, 10.0, 10.3],
        "high": [10.1, 10.7, 10.4],
        "low": [9.9, 9.7, 10.2],
        "close": [10.0, 10.3, 10.3],
    }
    panel = Panel(
        dates=tuple(START + timedelta(days=i) for i in range(3)),
        symbols=("AAA",),
        open=np.array(adj["open"])[:, None],
        high=np.array(adj["high"])[:, None],
        low=np.array(adj["low"])[:, None],
        close=np.array(adj["close"])[:, None],
        volume=np.full((3, 1), 1000.0),
        raw_close=np.array([100.0, 10.3, 10.3])[:, None],
    )

    class Capped(BuyStopOnce):
        def on_close(
            self, market: MarketView, positions: Mapping[str, PositionView]
        ) -> Sequence[Intent]:
            if market.close.shape[0] > 1:
                return []
            return [
                EnterLong(
                    ticker="AAA",
                    order_type="stop",
                    trigger_price=10.5,
                    max_price=10.6,
                    stop_price=9.8,
                    reasons=["t"],
                )
            ]

    cfg = BacktestConfig(initial_capital=100_000.0, slippage_bps=50.0, position_pct=0.10)
    result = run_panel_backtest(
        Capped(), panel, list(panel.dates), cfg, entry_day_resolver=resolver
    )
    (q,) = asked
    assert (q.trigger, q.stop, q.day_high, q.day_low) == pytest.approx((10.5, 9.8, 10.7, 9.7))
    assert result.trades[0].entry_price == pytest.approx(10.5 * 1.005)


@pytest.mark.parametrize(
    ("day1", "order"),
    [
        # opens above the trigger: the low is known to follow the fill
        ((10.6, 10.7, 9.7, 10.3), {"order_type": "stop", "trigger_price": 10.5}),
        # triggered intraday but closes under the stop: the close follows the fill
        ((10.0, 10.7, 9.7, 9.75), {"order_type": "stop", "trigger_price": 10.5}),
        # a limit fill: the low follows it
        ((10.0, 10.7, 9.7, 10.3), {"order_type": "limit", "trigger_price": 9.9}),
        # bought at the open
        ((10.0, 10.7, 9.7, 10.3), {"order_type": "market_on_open"}),
    ],
)
def test_the_resolver_is_not_asked_when_the_daily_bar_already_settles_it(
    day1: OHLC, order: dict[str, object]
) -> None:
    def resolver(q: EntryDayQuestion) -> Verdict | None:
        raise AssertionError("a certain stop-out must not be put to the resolver")

    rows = [(10.0, 10.1, 9.9, 10.0), day1, (10.3, 10.4, 10.2, 10.3)]
    arr = np.array(rows)
    panel = Panel(
        dates=tuple(START + timedelta(days=i) for i in range(3)),
        symbols=("AAA",),
        open=arr[:, [0]],
        high=arr[:, [1]],
        low=arr[:, [2]],
        close=arr[:, [3]],
        volume=np.full((3, 1), 1000.0),
        raw_close=arr[:, [3]].copy(),
    )

    class Once:
        name = "once"

        def on_close(
            self, market: MarketView, positions: Mapping[str, PositionView]
        ) -> Sequence[Intent]:
            if market.close.shape[0] > 1:
                return []
            return [EnterLong(ticker="AAA", stop_price=9.8, reasons=["t"], **order)]  # type: ignore[arg-type]

    cfg = BacktestConfig(initial_capital=100_000.0, slippage_bps=0.0, position_pct=0.10)
    result = run_panel_backtest(Once(), panel, list(panel.dates), cfg, entry_day_resolver=resolver)
    (trade,) = result.trades
    assert (trade.exit_reason, trade.exit_date) == ("stop", START + timedelta(days=1))


def test_carry_applies_only_when_the_resolver_cannot_tell() -> None:
    panel = ambiguous_panel()
    cfg = BacktestConfig(
        initial_capital=100_000.0,
        slippage_bps=0.0,
        position_pct=0.10,
        ambiguous_entry_day_stop="carry",
    )
    stopped = run_panel_backtest(
        BuyStopOnce(), panel, list(panel.dates), cfg, entry_day_resolver=lambda q: "stopped"
    )
    assert stopped.trades[0].exit_reason == "stop"
    unknown = run_panel_backtest(
        BuyStopOnce(), panel, list(panel.dates), cfg, entry_day_resolver=lambda q: None
    )
    assert unknown.trades[0].status == "open" and unknown.trades[0].flags == [ENTRY_DAY_FLAG]


def run_with(answer: Verdict | None) -> tuple[list[EntryDayQuestion], object]:
    asked: list[EntryDayQuestion] = []

    def resolver(q: EntryDayQuestion) -> Verdict | None:
        asked.append(q)
        return answer

    panel = ambiguous_panel()
    cfg = BacktestConfig(initial_capital=100_000.0, slippage_bps=0.0, position_pct=0.10)
    result = run_panel_backtest(
        BuyStopOnce(), panel, list(panel.dates), cfg, entry_day_resolver=resolver
    )
    return asked, result


def test_the_engine_asks_in_real_prices() -> None:
    asked, _ = run_with("survived")
    assert len(asked) == 1
    q = asked[0]
    assert (q.ticker, q.day) == ("AAA", START + timedelta(days=1))
    assert (q.trigger, q.stop, q.day_high, q.day_low) == pytest.approx((105.0, 98.0, 107.0, 97.0))


def test_a_survived_verdict_carries_the_trade() -> None:
    _, result = run_with("survived")
    (trade,) = result.trades  # type: ignore[attr-defined]
    assert trade.status == "open"
    assert trade.flags == [f"{RESOLVED_FLAG}: survived"]
    assert result.diagnostics == {"entry_day_stop_resolved_survived": 1}  # type: ignore[attr-defined]


def test_a_stopped_verdict_closes_it_at_the_stop_that_day() -> None:
    _, result = run_with("stopped")
    (trade,) = result.trades  # type: ignore[attr-defined]
    assert (trade.exit_reason, trade.exit_date) == ("stop", START + timedelta(days=1))
    assert trade.exit_price == pytest.approx(9.8)
    assert result.diagnostics == {"entry_day_stop_resolved_stopped": 1}  # type: ignore[attr-defined]


def test_no_verdict_falls_back_to_the_daily_bar_rule_and_is_counted() -> None:
    _, result = run_with(None)
    (trade,) = result.trades  # type: ignore[attr-defined]
    assert trade.exit_reason == "stop" and trade.flags == [ENTRY_DAY_FLAG]
    assert result.diagnostics == {"entry_day_low_at_or_below_stop": 1}  # type: ignore[attr-defined]
