"""The engine on a panel: the universe gate, what a strategy is shown, and look-ahead."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import date, timedelta

import numpy as np
import pytest

from rizq.backtest.engine import run_panel_backtest
from rizq.backtest.protocol import MarketView
from rizq.backtest.schemas import BacktestConfig, EnterLong, Intent, PositionView
from rizq.backtest.signals.donchian_breakout import DonchianBreakout
from rizq.data.panel import Panel

START = date(2024, 1, 1)
CFG = BacktestConfig(initial_capital=100_000.0, slippage_bps=0.0, position_pct=0.10)


def flat_panel(sessions: int, prices: list[float]) -> Panel:
    c = np.tile(np.array(prices, dtype=float), (sessions, 1))
    return Panel(
        dates=tuple(START + timedelta(days=i) for i in range(sessions)),
        symbols=tuple(f"S{j}" for j in range(len(prices))),
        open=c,
        high=c + 1,
        low=c - 1,
        close=c.copy(),
        volume=np.full(c.shape, 1000.0),
        raw_close=c.copy(),
    )


class BuyEverythingOnce:
    name = "buy_everything_once"

    def __init__(self) -> None:
        self.views: list[MarketView] = []

    def on_close(
        self, market: MarketView, positions: Mapping[str, PositionView]
    ) -> Sequence[Intent]:
        self.views.append(market)
        if len(self.views) > 1:
            return []
        return [EnterLong(ticker=s, reasons=["test"]) for s in market.symbols]


def test_entries_outside_the_universe_are_refused_and_counted() -> None:
    panel = flat_panel(3, [10.0, 20.0])
    universe = np.array([[True, False]] * 3)
    strategy = BuyEverythingOnce()
    result = run_panel_backtest(strategy, panel, list(panel.dates), CFG, universe=universe)
    assert [t.ticker for t in result.trades] == ["S0"]
    assert result.diagnostics == {"entries_skipped_not_in_universe": 1}
    assert strategy.views[0].eligible is not None
    assert strategy.views[0].eligible.tolist() == [True, False]


def test_without_a_universe_every_symbol_can_be_entered() -> None:
    panel = flat_panel(3, [10.0, 20.0])
    result = run_panel_backtest(BuyEverythingOnce(), panel, list(panel.dates), CFG)
    assert sorted(t.ticker for t in result.trades) == ["S0", "S1"]


def test_the_view_stops_at_today_and_cannot_be_written() -> None:
    panel = flat_panel(4, [10.0])
    strategy = BuyEverythingOnce()
    run_panel_backtest(strategy, panel, list(panel.dates), CFG)
    assert [v.close.shape[0] for v in strategy.views] == [1, 2, 3, 4]
    assert [v.asof for v in strategy.views] == list(panel.dates)
    with pytest.raises(ValueError):
        strategy.views[0].close[0, 0] = 99.0


def test_sessions_must_be_in_the_panel() -> None:
    with pytest.raises(ValueError, match="not in the panel"):
        run_panel_backtest(BuyEverythingOnce(), flat_panel(2, [10.0]), [date(2030, 1, 1)], CFG)


def random_walk_panel(sessions: int, symbols: int, seed: int) -> Panel:
    rng = np.random.default_rng(seed)
    close = 50 * np.exp(np.cumsum(rng.normal(0.0005, 0.02, size=(sessions, symbols)), axis=0))
    open_ = close * (1 + rng.normal(0, 0.005, size=close.shape))
    high = np.maximum(open_, close) * (1 + rng.uniform(0, 0.01, size=close.shape))
    low = np.minimum(open_, close) * (1 - rng.uniform(0, 0.01, size=close.shape))
    gaps = rng.random(close.shape) < 0.01
    arrays = [np.where(gaps, np.nan, a) for a in (open_, high, low, close)]
    return Panel(
        dates=tuple(START + timedelta(days=i) for i in range(sessions)),
        symbols=tuple(f"S{j:02d}" for j in range(symbols)),
        open=arrays[0],
        high=arrays[1],
        low=arrays[2],
        close=arrays[3],
        volume=np.where(gaps, np.nan, 1e6),
        raw_close=arrays[3].copy(),
    )


def test_donchian_orders_are_the_same_whether_or_not_the_future_exists() -> None:
    """Cutting the panel off at a session must not change what the strategy orders
    that session. If it did, the strategy would be reading rows after today."""
    panel = random_walk_panel(260, 30, seed=3)
    strategy = DonchianBreakout(near_atr=1.0, max_orders=5)
    checked = 0
    for t in (120, 180, 240, 259):
        with_future = strategy.on_close(MarketView.at(panel, t), {})
        without = strategy.on_close(MarketView.at(panel.truncate(panel.dates[t]), t), {})
        assert [i.model_dump() for i in with_future] == [i.model_dump() for i in without]
        checked += len(with_future)
    assert checked > 0


def test_donchian_ranks_by_strength_and_respects_the_universe() -> None:
    panel = random_walk_panel(260, 30, seed=3)
    t = 240
    everything = DonchianBreakout().on_close(MarketView.at(panel, t), {})
    assert len(everything) > 5
    eligible = np.zeros(30, dtype=bool)
    eligible[:10] = True
    some = DonchianBreakout().on_close(MarketView.at(panel, t, eligible), {})
    assert {i.ticker for i in some} == {i.ticker for i in everything if i.ticker < "S10"}

    top = DonchianBreakout(max_orders=3).on_close(MarketView.at(panel, t), {})
    close = panel.close
    strength = {
        s: close[t, j] / close[t - 126, j]
        for j, s in enumerate(panel.symbols)
        if np.isfinite(close[t - 126, j])
    }
    ranked = sorted(
        (i.ticker for i in everything if i.ticker in strength), key=lambda s: -strength[s]
    )
    assert [i.ticker for i in top] == ranked[:3]


class EnterOn:
    name = "enter_on"

    def __init__(self, when: dict[date, list[str]]) -> None:
        self.when = when

    def on_close(
        self, market: MarketView, positions: Mapping[str, PositionView]
    ) -> Sequence[Intent]:
        return [EnterLong(ticker=s, reasons=["test"]) for s in self.when.get(market.asof, [])]


def test_the_universe_row_that_counts_is_the_day_the_order_is_placed() -> None:
    panel = flat_panel(4, [10.0, 20.0])
    d = panel.dates
    # S0 is in the universe on the first session only, S1 on the second only.
    universe = np.array([[True, False], [False, True], [False, False], [False, False]])
    both_days = {d[0]: ["S0", "S1"], d[1]: ["S0", "S1"]}
    result = run_panel_backtest(EnterOn(both_days), panel, list(d), CFG, universe=universe)
    assert [(t.ticker, t.entry_date) for t in result.trades] == [("S0", d[1]), ("S1", d[2])]
    # S1 refused on day 0; S0 is already held on day 1, so only one refusal is counted.
    assert result.diagnostics == {"entries_skipped_not_in_universe": 1}


def test_orders_are_sized_at_the_days_real_price_not_the_adjusted_one() -> None:
    """Two stocks at a real $7. One later reverse-splits 1-for-10,000, so its adjusted
    price is $70,000 and a single adjusted share costs more than the whole position.

    Each gets 10% of $100,000 = $10,000 -> floor(10,000 / 7) = 1,428 real shares,
    costing $9,996. The reverse-split name holds that as 0.1428 adjusted shares.
    """
    sessions = 3
    raw = np.full((sessions, 2), 7.0)
    adj = raw * np.array([1.0, 10_000.0])
    panel = Panel(
        dates=tuple(START + timedelta(days=i) for i in range(sessions)),
        symbols=("PLAIN", "REVSPLIT"),
        open=adj,
        high=adj,
        low=adj,
        close=adj,
        volume=np.full(adj.shape, 1000.0),
        raw_close=raw,
    )
    result = run_panel_backtest(BuyEverythingOnce(), panel, list(panel.dates), CFG)
    by_ticker = {t.ticker: t for t in result.trades}
    assert by_ticker["PLAIN"].qty == 1428
    assert by_ticker["REVSPLIT"].qty == pytest.approx(0.1428)
    for t in by_ticker.values():
        assert t.qty * t.entry_price == pytest.approx(9996.0)
    assert result.diagnostics == {}
