"""Order intents, stops and position handling. Every expected number is hand-computed.

Slippage is 0 in most tests so fills are exactly the bar prices being reasoned about.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import date, timedelta

import pandas as pd
import pytest

from rizq.backtest.engine import DELISTED_FLAG, ENTRY_DAY_FLAG, run_backtest
from rizq.backtest.protocol import MarketView
from rizq.backtest.schemas import (
    BacktestConfig,
    EnterLong,
    ExitLong,
    Intent,
    PositionView,
    SetStop,
)

START = date(2024, 1, 1)
OHLC = tuple[float, float, float, float]


def day(i: int) -> date:
    return START + timedelta(days=i)


def bars(ticker: str, rows: list[OHLC], first: int = 0, skip: tuple[int, ...] = ()) -> pd.DataFrame:
    days = [d for d in range(first, first + len(rows) + len(skip)) if d not in skip][: len(rows)]
    return pd.DataFrame(
        {
            "ticker": [ticker] * len(rows),
            "session_date": pd.to_datetime([day(d) for d in days]),
            "open": [r[0] for r in rows],
            "high": [r[1] for r in rows],
            "low": [r[2] for r in rows],
            "close": [r[3] for r in rows],
            "volume": [1_000_000] * len(rows),
        }
    )


class Scripted:
    """Returns the intents scripted for each date, and records what it was shown."""

    name = "scripted"

    def __init__(self, script: dict[date, list[Intent]]):
        self.script = script
        self.seen_positions: dict[date, dict[str, PositionView]] = {}
        self.seen_tickers: dict[date, set[str]] = {}

    def on_close(
        self, market: MarketView, positions: Mapping[str, PositionView]
    ) -> Sequence[Intent]:
        self.seen_positions[market.asof] = dict(positions)
        self.seen_tickers[market.asof] = set(market.bars)
        for df in market.bars.values():
            assert df["session_date"].max().date() <= market.asof
        return self.script.get(market.asof, [])


def cfg(**kw: float) -> BacktestConfig:
    base = {"initial_capital": 100_000.0, "slippage_bps": 0.0, "position_pct": 0.10}
    return BacktestConfig(**{**base, **kw})  # type: ignore[arg-type]


def run(strategy: Scripted, data: dict[str, pd.DataFrame], n: int, **kw: float):  # type: ignore[no-untyped-def]
    return run_backtest(
        signal=strategy,
        tickers=list(data),
        sessions=[day(i) for i in range(n)],
        bars_loader=lambda t: data[t],
        cfg=cfg(**kw),
    )


FLAT: OHLC = (100.0, 101.0, 99.0, 100.0)


def test_buy_stop_fills_at_trigger_when_touched_intraday() -> None:
    data = {"A": bars("A", [FLAT, (100.0, 106.0, 99.5, 105.0), (105.0, 106.0, 104.0, 105.0)])}
    s = Scripted(
        {day(0): [EnterLong(ticker="A", order_type="stop", trigger_price=104.0, reasons=["pivot"])]}
    )
    result = run(s, data, 3)

    (trade,) = result.trades
    assert trade.status == "open"
    assert trade.entry_date == day(1)
    assert trade.entry_price == pytest.approx(104.0)
    # sized off the trigger: floor(10_000 / 104) = 96
    assert trade.qty == 96


def test_buy_stop_gap_over_trigger_fills_at_open() -> None:
    data = {"A": bars("A", [FLAT, (107.0, 108.0, 106.0, 107.5)])}
    s = Scripted(
        {day(0): [EnterLong(ticker="A", order_type="stop", trigger_price=104.0, reasons=["pivot"])]}
    )
    (trade,) = run(s, data, 2).trades
    assert trade.entry_price == pytest.approx(107.0)


def test_buy_stop_max_price_skips_gap_that_never_comes_back() -> None:
    data = {"A": bars("A", [FLAT, (107.0, 108.0, 106.0, 107.5)])}
    s = Scripted(
        {
            day(0): [
                EnterLong(
                    ticker="A",
                    order_type="stop",
                    trigger_price=104.0,
                    max_price=105.0,
                    reasons=["pivot"],
                )
            ]
        }
    )
    result = run(s, data, 2)
    assert result.trades == []
    assert result.diagnostics["orders_expired"] == 1


def test_buy_stop_max_price_fills_at_cap_when_gap_comes_back() -> None:
    data = {"A": bars("A", [FLAT, (107.0, 108.0, 104.5, 105.5)])}
    s = Scripted(
        {
            day(0): [
                EnterLong(
                    ticker="A",
                    order_type="stop",
                    trigger_price=104.0,
                    max_price=105.0,
                    reasons=["pivot"],
                )
            ]
        }
    )
    (trade,) = run(s, data, 2).trades
    assert trade.entry_price == pytest.approx(105.0)


def test_resting_order_lives_for_good_for_sessions_then_expires() -> None:
    # Trigger 104 is first touched on day 3. good_for=2 covers days 1-2 only.
    rows = [FLAT, FLAT, FLAT, (100.0, 105.0, 99.0, 104.5)]
    enter = EnterLong(
        ticker="A", order_type="stop", trigger_price=104.0, good_for_sessions=2, reasons=["p"]
    )
    assert run(Scripted({day(0): [enter]}), {"A": bars("A", rows)}, 4).trades == []

    enter3 = enter.model_copy(update={"good_for_sessions": 3})
    (trade,) = run(Scripted({day(0): [enter3]}), {"A": bars("A", rows)}, 4).trades
    assert trade.entry_date == day(3)


def test_limit_entry_fills_at_limit_or_better() -> None:
    enter = EnterLong(ticker="A", order_type="limit", trigger_price=98.0, reasons=["pullback"])
    touched = {"A": bars("A", [FLAT, (100.0, 101.0, 97.0, 99.0)])}
    (trade,) = run(Scripted({day(0): [enter]}), touched, 2).trades
    assert trade.entry_price == pytest.approx(98.0)

    gapped = {"A": bars("A", [FLAT, (96.0, 97.0, 95.0, 96.5)])}
    (trade,) = run(Scripted({day(0): [enter]}), gapped, 2).trades
    assert trade.entry_price == pytest.approx(96.0)


def test_stop_hit_intraday_fills_at_stop_price() -> None:
    data = {"A": bars("A", [FLAT, FLAT, (100.0, 100.5, 94.0, 96.0), FLAT])}
    s = Scripted({day(0): [EnterLong(ticker="A", stop_price=95.0, reasons=["x"])]})
    result = run(s, data, 4)

    (trade,) = result.trades
    assert trade.status == "closed"
    assert trade.exit_date == day(2)
    assert trade.exit_reason == "stop"
    assert trade.exit_price == pytest.approx(95.0)
    assert trade.qty == 100
    assert trade.pnl == pytest.approx(-500.0)
    assert trade.r_multiple == pytest.approx(-1.0)
    assert trade.bars_held == 1
    assert result.equity_curve[-1].equity == pytest.approx(99_500.0)


def test_stop_gapped_through_fills_at_open_not_at_stop() -> None:
    data = {"A": bars("A", [FLAT, FLAT, (90.0, 91.0, 89.0, 90.5)])}
    s = Scripted({day(0): [EnterLong(ticker="A", stop_price=95.0, reasons=["x"])]})
    (trade,) = run(s, data, 3).trades

    assert trade.exit_reason == "stop_gap"
    assert trade.exit_price == pytest.approx(90.0)
    assert trade.r_multiple == pytest.approx(-2.0)


def test_slippage_applies_to_stop_fills() -> None:
    data = {"A": bars("A", [FLAT, FLAT, (100.0, 100.5, 94.0, 96.0)])}
    s = Scripted({day(0): [EnterLong(ticker="A", stop_price=95.0, reasons=["x"])]})
    (trade,) = run(s, data, 3, slippage_bps=10.0).trades

    assert trade.entry_price == pytest.approx(100.10)
    assert trade.exit_price == pytest.approx(95.0 * 0.999)


def test_market_on_open_entry_can_stop_out_the_same_day() -> None:
    """Bought at the open, so a low under the stop came after the entry."""
    data = {"A": bars("A", [FLAT, (100.0, 101.0, 94.0, 99.0), FLAT])}
    s = Scripted({day(0): [EnterLong(ticker="A", stop_price=95.0, reasons=["x"])]})
    (trade,) = run(s, data, 3).trades

    assert trade.entry_date == day(1)
    assert trade.exit_date == day(1)
    assert trade.exit_price == pytest.approx(95.0)
    assert trade.bars_held == 0


def test_ambiguous_entry_day_stop_is_flagged_and_follows_config() -> None:
    """Buy-stop triggered intraday, low under the stop, close above it: a daily bar
    cannot say which came first. Default is the pessimistic reading."""
    data = {"A": bars("A", [FLAT, (100.0, 106.0, 97.0, 105.0), (105.0, 106.0, 104.0, 105.0)])}
    enter = EnterLong(
        ticker="A", order_type="stop", trigger_price=104.0, stop_price=98.0, reasons=["pivot"]
    )

    stopped = run(Scripted({day(0): [enter]}), data, 3)
    (trade,) = stopped.trades
    assert trade.status == "closed"
    assert (trade.entry_date, trade.exit_date) == (day(1), day(1))
    assert trade.exit_price == pytest.approx(98.0)
    assert trade.r_multiple == pytest.approx(-1.0)
    assert ENTRY_DAY_FLAG in trade.flags
    assert stopped.diagnostics["entry_day_low_at_or_below_stop"] == 1

    carried = run_backtest(
        signal=Scripted({day(0): [enter]}),
        tickers=["A"],
        sessions=[day(i) for i in range(3)],
        bars_loader=lambda t: data[t],
        cfg=cfg().model_copy(update={"ambiguous_entry_day_stop": "carry"}),
    )
    (trade,) = carried.trades
    assert trade.status == "open"
    assert ENTRY_DAY_FLAG in trade.flags
    assert carried.diagnostics["entry_day_low_at_or_below_stop"] == 1


def test_intraday_trigger_with_close_under_stop_is_a_certain_stop_out() -> None:
    """The close prints after the trigger, so this is not ambiguous even in carry mode."""
    data = {"A": bars("A", [FLAT, (100.0, 106.0, 94.0, 95.0), (99.0, 100.0, 98.5, 99.0)])}
    enter = EnterLong(
        ticker="A", order_type="stop", trigger_price=105.0, stop_price=97.0, reasons=["pivot"]
    )
    result = run_backtest(
        signal=Scripted({day(0): [enter]}),
        tickers=["A"],
        sessions=[day(i) for i in range(3)],
        bars_loader=lambda t: data[t],
        cfg=cfg().model_copy(update={"ambiguous_entry_day_stop": "carry"}),
    )
    (trade,) = result.trades
    assert trade.exit_date == day(1)
    assert trade.exit_price == pytest.approx(97.0)
    assert ENTRY_DAY_FLAG not in trade.flags
    assert "entry_day_low_at_or_below_stop" not in result.diagnostics


def test_limit_fill_then_low_under_stop_is_stopped_the_same_day() -> None:
    """Price has to trade down through the limit before it can print anything lower."""
    data = {"A": bars("A", [(102.0, 103.0, 101.0, 102.0), (102.0, 103.0, 95.0, 97.0), FLAT])}
    enter = EnterLong(
        ticker="A", order_type="limit", trigger_price=100.0, stop_price=96.0, reasons=["pb"]
    )
    (trade,) = run(Scripted({day(0): [enter]}), data, 3).trades
    assert trade.entry_price == pytest.approx(100.0)
    assert trade.exit_date == day(1)
    assert trade.exit_price == pytest.approx(96.0)
    assert trade.r_multiple == pytest.approx(-1.0)


def test_cap_fill_then_low_under_stop_is_stopped_the_same_day() -> None:
    data = {"A": bars("A", [FLAT, (107.0, 108.0, 97.0, 99.0)])}
    enter = EnterLong(
        ticker="A",
        order_type="stop",
        trigger_price=104.0,
        max_price=105.0,
        stop_price=98.0,
        reasons=["pivot"],
    )
    (trade,) = run(Scripted({day(0): [enter]}), data, 2).trades
    assert trade.entry_price == pytest.approx(105.0)
    assert trade.exit_date == day(1)
    assert trade.exit_price == pytest.approx(98.0)


def test_limit_needs_a_trade_through_and_never_fills_above_the_limit() -> None:
    enter = EnterLong(ticker="A", order_type="limit", trigger_price=98.0, reasons=["pb"])
    only_touched = {"A": bars("A", [FLAT, (100.0, 101.0, 98.0, 99.0)])}
    assert run(Scripted({day(0): [enter]}), only_touched, 2).trades == []

    # Opens under the limit: fills at the open plus slippage, but not above the limit.
    opened_under = {"A": bars("A", [FLAT, (97.95, 99.0, 97.0, 98.5)])}
    (trade,) = run(Scripted({day(0): [enter]}), opened_under, 2, slippage_bps=10.0).trades
    assert trade.entry_price == pytest.approx(98.0)  # 97.95 * 1.001 = 98.048, capped

    traded_through = {"A": bars("A", [FLAT, (100.0, 101.0, 97.0, 99.0)])}
    (trade,) = run(Scripted({day(0): [enter]}), traded_through, 2, slippage_bps=10.0).trades
    assert trade.entry_price == pytest.approx(98.0)


def test_stop_entry_with_cap_is_sized_on_the_cap() -> None:
    data = {"A": bars("A", [FLAT, (105.5, 106.5, 105.0, 106.0)])}
    enter = EnterLong(
        ticker="A",
        order_type="stop",
        trigger_price=104.0,
        max_price=106.0,
        stop_price=86.0,
        reasons=["pivot"],
    )
    # Worst fill is 106, so risk per share is budgeted as 20, not 18: 1000 / 20 = 50
    # shares (sizing on the trigger would give 55). At the 105.5 gap fill that is
    # 50 * 19.5 = $975 at risk, inside the $1,000 budget.
    (trade,) = run(Scripted({day(0): [enter]}), data, 2, risk_per_trade_pct=0.01).trades
    assert trade.qty == 50
    assert trade.entry_price == pytest.approx(105.5)


def test_resting_order_counts_down_across_a_day_with_no_bar() -> None:
    # A has no bar on day 1. good_for=2 covers days 1 and 2, so it fills on day 2.
    a = bars("A", [FLAT, (100.0, 105.0, 99.5, 104.5), FLAT], skip=(1,))
    data = {"A": a, "B": bars("B", [FLAT] * 4)}
    enter = EnterLong(
        ticker="A", order_type="stop", trigger_price=104.0, good_for_sessions=2, reasons=["p"]
    )
    (trade,) = run(Scripted({day(0): [enter]}), data, 4).trades
    assert trade.entry_date == day(2)

    one_day = enter.model_copy(update={"good_for_sessions": 1})
    assert run(Scripted({day(0): [one_day]}), data, 4).trades == []


def test_stop_gap_exit_with_slippage() -> None:
    data = {"A": bars("A", [FLAT, FLAT, FLAT, (90.0, 91.0, 89.0, 90.5)])}
    s = Scripted({day(0): [EnterLong(ticker="A", stop_price=95.0, reasons=["x"])]})
    (trade,) = run(s, data, 4, slippage_bps=10.0).trades

    assert trade.entry_price == pytest.approx(100.10)
    assert trade.exit_price == pytest.approx(89.91)
    assert trade.bars_held == 2
    # (89.91 - 100.10) / (100.10 - 95.00)
    assert trade.r_multiple == pytest.approx(-10.19 / 5.10)
    assert trade.qty == 100
    assert trade.pnl == pytest.approx(-1019.0)


def test_cash_goes_to_intents_in_the_order_the_strategy_returned_them() -> None:
    data = {"A": bars("A", [FLAT, FLAT]), "B": bars("B", [FLAT, FLAT])}
    s = Scripted(
        {
            day(0): [
                EnterLong(ticker="B", reasons=["first choice"]),
                EnterLong(ticker="A", reasons=["second choice"]),
            ]
        }
    )
    # $15k and 100% position size: each order is 150 shares = $15k, so only one fits.
    result = run(s, data, 2, initial_capital=15_000.0, position_pct=1.0)
    assert [t.ticker for t in result.trades] == ["B"]
    assert result.diagnostics["buys_skipped_insufficient_cash"] == 1


def test_equity_on_entry_day_is_cash_plus_shares_at_the_close() -> None:
    data = {"A": bars("A", [FLAT, (102.0, 108.0, 101.0, 107.0)])}
    s = Scripted({day(0): [EnterLong(ticker="A", reasons=["x"])]})
    result = run(s, data, 2)
    # 100 shares bought at 102: cash 89,800, marked at 107 = 10,700
    assert result.equity_curve[1].equity == pytest.approx(100_500.0)
    assert s.seen_positions[day(1)]["A"].highest_close == pytest.approx(107.0)


def test_entry_skipped_when_fill_is_at_or_below_its_own_stop() -> None:
    data = {"A": bars("A", [FLAT, (94.0, 96.0, 93.0, 95.0)])}
    s = Scripted({day(0): [EnterLong(ticker="A", stop_price=95.0, reasons=["x"])]})
    result = run(s, data, 2)

    assert result.trades == []
    assert result.diagnostics["entries_skipped_at_or_below_stop"] == 1


def test_stop_can_be_raised_but_never_lowered() -> None:
    rows = [
        FLAT,
        FLAT,
        (100.0, 111.0, 100.0, 110.0),
        (110.0, 111.0, 109.0, 110.0),
        (110.0, 110.0, 104.0, 106.0),
    ]
    s = Scripted(
        {
            day(0): [EnterLong(ticker="A", stop_price=95.0, reasons=["x"])],
            day(2): [SetStop(ticker="A", stop_price=105.0, reasons=["trail"])],
            day(3): [SetStop(ticker="A", stop_price=90.0, reasons=["loosen"])],
        }
    )
    result = run(s, {"A": bars("A", rows)}, 5)

    (trade,) = result.trades
    assert trade.exit_date == day(4)
    assert trade.exit_price == pytest.approx(105.0)
    assert trade.initial_stop == pytest.approx(95.0)
    assert trade.r_multiple == pytest.approx(1.0)
    assert result.diagnostics["stops_not_lowered"] == 1
    assert s.seen_positions[day(3)]["A"].stop == pytest.approx(105.0)


def test_risk_based_sizing_and_position_cap() -> None:
    data = {"A": bars("A", [FLAT, FLAT])}
    wide = Scripted({day(0): [EnterLong(ticker="A", stop_price=90.0, reasons=["x"])]})
    # 1% of 100k = $1,000 risk over $10/share = 100 shares = $10k, exactly the 10% cap
    assert run(wide, data, 2, risk_per_trade_pct=0.01).trades[0].qty == 100

    wider = Scripted({day(0): [EnterLong(ticker="A", stop_price=80.0, reasons=["x"])]})
    # $1,000 / $20 = 50 shares
    assert run(wider, data, 2, risk_per_trade_pct=0.01).trades[0].qty == 50

    tight = Scripted({day(0): [EnterLong(ticker="A", stop_price=99.0, reasons=["x"])]})
    # $1,000 / $1 = 1,000 shares, but the 10% cap holds it to 100
    assert run(tight, data, 2, risk_per_trade_pct=0.01).trades[0].qty == 100


def test_entry_with_stop_at_or_above_reference_price_is_rejected() -> None:
    data = {"A": bars("A", [FLAT, FLAT])}
    s = Scripted({day(0): [EnterLong(ticker="A", stop_price=100.0, reasons=["x"])]})
    result = run(s, data, 2)
    assert result.trades == []
    assert result.diagnostics["entries_skipped_bad_stop"] == 1


def test_open_position_is_reported_and_kept_out_of_closed_stats() -> None:
    data = {"A": bars("A", [FLAT, FLAT, (100.0, 121.0, 100.0, 120.0)])}
    s = Scripted({day(0): [EnterLong(ticker="A", stop_price=90.0, reasons=["x"])]})
    result = run(s, data, 3)

    (trade,) = result.trades
    assert trade.status == "open"
    assert trade.exit_date is None
    assert trade.exit_price == pytest.approx(120.0)
    assert trade.pnl == pytest.approx(2_000.0)
    assert trade.r_multiple == pytest.approx(2.0)
    assert result.metrics["num_trades"] == 0
    assert result.metrics["num_open_trades"] == 1
    assert result.metrics["open_pnl"] == pytest.approx(2_000.0)
    assert result.metrics["final_equity"] == pytest.approx(102_000.0)


def test_missing_bar_marks_at_last_close_not_entry_price() -> None:
    # A trades days 0-2, then nothing on day 3. B keeps the calendar going.
    data = {
        "A": bars("A", [FLAT, FLAT, (100.0, 111.0, 100.0, 110.0)]),
        "B": bars("B", [FLAT] * 4),
    }
    s = Scripted({day(0): [EnterLong(ticker="A", reasons=["x"])]})
    result = run(s, data, 4)

    assert result.equity_curve[2].equity == pytest.approx(101_000.0)
    assert result.equity_curve[3].equity == pytest.approx(101_000.0)


def test_delisted_holding_with_a_stop_is_closed_at_last_close_and_flagged() -> None:
    data = {
        "A": bars("A", [FLAT, FLAT, (100.0, 100.0, 96.0, 97.0)]),
        "B": bars("B", [FLAT] * 9),
    }
    s = Scripted({day(0): [EnterLong(ticker="A", stop_price=95.0, reasons=["x"])]})
    (trade,) = run(s, data, 9).trades
    assert trade.exit_reason == "delisted"
    assert trade.exit_price == pytest.approx(97.0)
    assert DELISTED_FLAG in trade.flags
    assert trade.r_multiple == pytest.approx(-0.6)


def test_delisted_holding_is_closed_at_last_close_after_n_missing_sessions() -> None:
    data = {
        "A": bars("A", [FLAT, FLAT, (100.0, 100.0, 60.0, 60.0)]),
        "B": bars("B", [FLAT] * 9),
    }
    s = Scripted({day(0): [EnterLong(ticker="A", reasons=["x"])]})
    result = run(s, data, 9)

    (trade,) = result.trades
    assert trade.status == "closed"
    assert trade.exit_reason == "delisted"
    assert trade.exit_date == day(7)  # 5th session in a row with no bar: days 3,4,5,6,7
    assert trade.exit_price == pytest.approx(60.0)
    assert result.diagnostics["positions_closed_delisted"] == 1
    assert result.equity_curve[-1].equity == pytest.approx(96_000.0)


def test_strategy_sees_whole_market_and_its_positions() -> None:
    data = {
        "A": bars("A", [FLAT, FLAT, (100.0, 106.0, 100.0, 105.0)]),
        "B": bars("B", [FLAT, FLAT], first=1),
    }
    s = Scripted({day(0): [EnterLong(ticker="A", stop_price=90.0, reasons=["x"])]})
    run(s, data, 3)

    assert s.seen_tickers[day(0)] == {"A"}
    assert s.seen_tickers[day(1)] == {"A", "B"}
    assert s.seen_positions[day(0)] == {}
    held = s.seen_positions[day(2)]["A"]
    assert held.entry_date == day(1)
    assert held.entry_price == pytest.approx(100.0)
    assert held.highest_high == pytest.approx(106.0)
    assert held.highest_close == pytest.approx(105.0)
    assert held.bars_held == 1


def test_exit_intent_sells_at_next_open_and_wins_over_stop_check() -> None:
    data = {"A": bars("A", [FLAT, FLAT, (93.0, 94.0, 92.0, 93.0)])}
    s = Scripted(
        {
            day(0): [EnterLong(ticker="A", stop_price=95.0, reasons=["x"])],
            day(1): [ExitLong(ticker="A", reasons=["rule exit"])],
        }
    )
    (trade,) = run(s, data, 3).trades
    assert trade.exit_reason == "rule exit"
    assert trade.exit_price == pytest.approx(93.0)


def test_enter_long_validation() -> None:
    with pytest.raises(ValueError, match="need trigger_price"):
        EnterLong(ticker="A", order_type="stop", reasons=["x"])
    with pytest.raises(ValueError, match="max_price is below"):
        EnterLong(ticker="A", order_type="stop", trigger_price=10, max_price=9, reasons=["x"])
