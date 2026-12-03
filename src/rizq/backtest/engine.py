"""The daily backtest engine.

One session, in order:
  1. exits: sells queued for the open, then protective stops against the day's bar
  2. entries: resting orders from earlier closes fill against the day's bar
  3. after the close: positions are marked, the strategy sees data through today's
     close plus its open positions, and returns intents that trade next session

Daily-bar rules:
  - a stop the open gaps through fills at the open, not at the stop price
  - a buy-stop the open gaps over fills at the open. With `max_price` it is a
    stop-limit: past the cap it fills only if price trades back below the cap
  - a limit or cap fill needs price to trade *through* the level (low < level), and
    never fills above it; every other fill pays `slippage_bps`
  - entry-day stops. If the low is at or below the new position's stop and the low
    must have come after the fill (bought at the open, on a limit, or at the cap),
    it is stopped out that day. For a buy-stop triggered intraday the daily bar does
    not order the low and the trigger: if the close is at or below the stop it is
    stopped out (the close is after the trigger); otherwise the case is ambiguous.
    An `entry_day_resolver`, when given, is asked first and settles it from minute
    bars. If there is none or it cannot tell, the trade is flagged and counted, and
    `cfg.ambiguous_entry_day_stop` decides ("stop_out", the pessimistic default, or
    "carry")
  - an entry whose fill would be at or below its own stop is not taken (assumes the
    order would be pulled before the open); counted in diagnostics
  - a print exactly at a trigger or a stop counts as reaching it (`_reached`)
  - not modelled, all of it flattering: a stop on a carried position fills at the stop
    price whenever the day traded through it, so an intraday gap through the stop (a
    halt, news) costs nothing extra; a buy-stop triggered intraday fills at the
    trigger even if the minute it triggered in ran well past it; and on the entry day
    `highest_high` is the whole day's high, some of which may predate the fill
  - stops only ever move up
  - a held ticker with no bar for `missing_sessions_to_close` sessions in a row is
    closed at its last close with no further haircut, and flagged. That is generous
    for a bankruptcy and about right for a cash acquisition
  - orders are sized when placed and fill in the order the strategy returned them,
    so when cash runs short the strategy's ordering decides who gets it

  - orders are sized in whole shares *as they were that day*. Prices are adjusted
    with splits that had not happened yet, so the reference price is converted back
    to the day's real price before rounding down, and the position is then carried in
    adjusted share units (which need not be whole). Sizing on adjusted prices would
    shut out every stock that later reverse-split, since one "share" of it costs
    thousands of dollars in today's units
  - with a universe, an entry in a symbol outside it at that close is refused and
    counted. Holdings are never force-sold for leaving the universe

Prices are the panel's: split-adjusted, so share counts and price levels are in
today's share units throughout. The engine reads sessions x symbols arrays and does
per-session work only for open positions, resting orders and returned intents, so its
cost does not grow with the number of symbols; the strategy's does.
"""

from __future__ import annotations

import math
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date

import numpy as np
import pandas as pd
import structlog
from numpy.typing import NDArray

from rizq.backtest.entry_day import EntryDayQuestion, EntryDayResolver
from rizq.backtest.protocol import MarketView, PerTickerStrategy, SignalFunction, Strategy
from rizq.backtest.schemas import (
    BacktestConfig,
    BacktestResult,
    EnterLong,
    EquityPoint,
    ExitLong,
    PositionView,
    SetStop,
    Trade,
)
from rizq.data.panel import Panel

log = structlog.get_logger(__name__)

BarsLoader = Callable[[str], pd.DataFrame]
"""Returns all bars for `ticker` over the backtest window, sorted ascending by session_date.

The DataFrame must have columns: ticker, session_date, open, high, low, close, volume.
session_date is expected to be pandas datetime64[ns]. Prices are adjusted for splits.
"""

ENTRY_DAY_FLAG = "entry-day low at or below stop (intraday order unknown)"
RESOLVED_FLAG = "entry-day stop settled from minute bars"
DELISTED_FLAG = "closed at last close after bars stopped"


@dataclass
class _Position:
    trade_id: str
    ticker: str
    col: int
    qty: float
    entry_date: date
    entry_price: float
    initial_stop: float | None
    stop: float | None
    highest_high: float
    highest_close: float
    last_close: float
    reasons: list[str]
    flags: list[str] = field(default_factory=list)
    bars_held: int = 0
    missing: int = 0
    pending_exit: ExitLong | None = None

    def view(self) -> PositionView:
        return PositionView(
            ticker=self.ticker,
            qty=self.qty,
            entry_date=self.entry_date,
            entry_price=self.entry_price,
            initial_stop=self.initial_stop,
            stop=self.stop,
            highest_high=self.highest_high,
            highest_close=self.highest_close,
            last_close=self.last_close,
            bars_held=self.bars_held,
        )


@dataclass
class _Order:
    trade_id: str
    intent: EnterLong
    qty: float
    sessions_left: int


@dataclass(frozen=True)
class _EntryFill:
    price: float  # before slippage
    cap: float | None  # a limit the fill may not exceed, slippage included
    low_after_fill: bool  # True when the day's low must have printed after the fill


def _reached(price: float, level: float) -> bool:
    """`price >= level`, with a hair of slack. Levels are built by arithmetic (a high plus
    a cent, a close minus two ATRs, a real price times a split factor), so a print at
    exactly the level can sit 1e-15 short of it in floating point and must still count."""
    return price >= level * (1 - 1e-9)


def _entry_fill(o: _Order, open_: float, high: float, low: float) -> _EntryFill | None:
    """How the order fills against today's bar, or None if it does not."""
    it = o.intent
    if it.order_type == "market_on_open":
        return _EntryFill(open_, None, True)
    trigger = it.trigger_price
    assert trigger is not None
    if it.order_type == "stop":
        cap = it.max_price
        if _reached(open_, trigger):
            if cap is None or open_ <= cap:
                return _EntryFill(open_, cap, True)
            # Gapped past the cap: the stop-limit rests at the cap and fills only if
            # price trades back down through it, after which any lower print follows.
            return _EntryFill(cap, cap, True) if low < cap else None
        # Triggered intraday. The low may have come before or after the trigger.
        return _EntryFill(trigger, cap, False) if _reached(high, trigger) else None
    if open_ <= trigger:
        return _EntryFill(open_, trigger, True)
    return _EntryFill(trigger, trigger, True) if low < trigger else None


def run_backtest(
    signal: SignalFunction | Strategy,
    tickers: list[str],
    sessions: list[date],
    bars_loader: BarsLoader,
    cfg: BacktestConfig,
    signal_name: str | None = None,
    raw_bars_loader: BarsLoader | None = None,
    entry_day_resolver: EntryDayResolver | None = None,
) -> BacktestResult:
    """Run `signal` over per-ticker frames from `bars_loader`. For a handful of tickers;
    `run_panel_backtest` is the same engine on a prebuilt panel.

    `raw_bars_loader` returns the same bars unadjusted. With it, orders are sized at the
    day's real price and an entry-day resolver can be asked in real prices; without it
    the engine has only adjusted prices and treats them as real.
    """
    if not sessions:
        raise ValueError("sessions list is empty")
    panel = Panel.from_bars(
        {t: bars_loader(t) for t in tickers},
        raw=None if raw_bars_loader is None else {t: raw_bars_loader(t) for t in tickers},
        extra_dates=sessions,
    )
    return run_panel_backtest(
        signal,
        panel,
        sessions,
        cfg,
        signal_name=signal_name,
        entry_day_resolver=entry_day_resolver,
    )


def run_panel_backtest(
    signal: SignalFunction | Strategy,
    panel: Panel,
    sessions: list[date],
    cfg: BacktestConfig,
    universe: NDArray[np.bool_] | None = None,
    signal_name: str | None = None,
    entry_day_resolver: EntryDayResolver | None = None,
) -> BacktestResult:
    """Run `signal` over `sessions`. Accepts a `Strategy` or a per-ticker `SignalFunction`.

    `universe` is a sessions x symbols mask aligned to `panel` (see `rizq.funnel.universe`).
    """
    if not sessions:
        raise ValueError("sessions list is empty")
    unknown = [d for d in sessions if d not in panel.row]
    if unknown:
        raise ValueError(f"{len(unknown)} session(s) are not in the panel, first {unknown[0]}")
    if universe is not None and universe.shape != panel.close.shape:
        raise ValueError("universe mask does not match the panel's shape")

    strategy: Strategy = signal if isinstance(signal, Strategy) else PerTickerStrategy(signal)
    name = signal_name or strategy.name
    column = panel.column
    has_bar_all = panel.has_bar
    slip = cfg.slippage_bps / 10_000.0

    cash = cfg.initial_capital
    positions: dict[str, _Position] = {}
    orders: list[_Order] = []
    trades: list[Trade] = []
    equity_curve: list[EquityPoint] = []
    diag: Counter[str] = Counter()

    def close_position(
        pos: _Position, when: date, price: float, reason: str, extra: ExitLong | None = None
    ) -> None:
        nonlocal cash
        del positions[pos.ticker]
        cash += price * pos.qty
        risk = pos.entry_price - pos.initial_stop if pos.initial_stop is not None else 0.0
        trades.append(
            Trade(
                trade_id=pos.trade_id,
                ticker=pos.ticker,
                entry_date=pos.entry_date,
                exit_date=when,
                entry_price=pos.entry_price,
                exit_price=price,
                qty=pos.qty,
                pnl=(price - pos.entry_price) * pos.qty,
                pnl_pct=(price / pos.entry_price) - 1.0,
                bars_held=pos.bars_held,
                initial_stop=pos.initial_stop,
                r_multiple=(price - pos.entry_price) / risk if risk > 0 else None,
                exit_reason=reason,
                reasons=pos.reasons + (extra.reasons if extra else []),
                flags=pos.flags + (extra.flags if extra else []),
            )
        )

    for current in sessions:
        t = panel.row[current]
        has_bar = has_bar_all[t]

        # 1. Exits on positions carried into today.
        for pos in list(positions.values()):
            if not has_bar[pos.col]:
                pos.missing += 1
                if pos.missing >= cfg.missing_sessions_to_close:
                    diag["positions_closed_delisted"] += 1
                    pos.flags.append(DELISTED_FLAG)
                    close_position(pos, current, pos.last_close, "delisted")
                continue
            pos.missing = 0
            pos.bars_held += 1
            open_, low = float(panel.open[t, pos.col]), float(panel.low[t, pos.col])
            if pos.pending_exit is not None:
                ex = pos.pending_exit
                reason = ex.reasons[0] if ex.reasons else "exit_long"
                close_position(pos, current, open_ * (1 - slip), reason, ex)
            elif pos.stop is not None and _reached(pos.stop, open_):
                close_position(pos, current, open_ * (1 - slip), "stop_gap")
            elif pos.stop is not None and _reached(pos.stop, low):
                close_position(pos, current, pos.stop * (1 - slip), "stop")

        # 2. Entries from orders placed at earlier closes.
        still_resting: list[_Order] = []
        for o in orders:
            it = o.intent
            j = column[it.ticker]
            if it.ticker in positions:
                continue
            if not has_bar[j]:
                if it.order_type == "market_on_open":
                    diag["orders_dropped_no_bar"] += 1
                    log.warning("order_dropped_no_bar", ticker=it.ticker, date=current.isoformat())
                    continue
                fill = None
            else:
                open_, high, low, close = (
                    float(a[t, j]) for a in (panel.open, panel.high, panel.low, panel.close)
                )
                fill = _entry_fill(o, open_, high, low)

            if fill is None:
                o.sessions_left -= 1
                if o.sessions_left > 0:
                    still_resting.append(o)
                else:
                    diag["orders_expired"] += 1
                continue

            price = fill.price * (1 + slip)
            if fill.cap is not None:
                price = min(price, fill.cap)
            if it.stop_price is not None and price <= it.stop_price:
                diag["entries_skipped_at_or_below_stop"] += 1
                continue
            cost = price * o.qty
            if cost > cash:
                diag["buys_skipped_insufficient_cash"] += 1
                log.debug("buy_skipped_insufficient_cash", ticker=it.ticker, cost=cost, cash=cash)
                continue
            cash -= cost
            pos = _Position(
                trade_id=o.trade_id,
                ticker=it.ticker,
                col=j,
                qty=o.qty,
                entry_date=current,
                entry_price=price,
                initial_stop=it.stop_price,
                stop=it.stop_price,
                highest_high=high,
                highest_close=close,
                last_close=close,
                reasons=list(it.reasons),
                flags=list(it.flags),
            )
            positions[it.ticker] = pos
            if pos.stop is not None and _reached(pos.stop, low):
                if fill.low_after_fill or _reached(pos.stop, close):
                    # The low (or the close) is known to come after the fill.
                    close_position(pos, current, pos.stop * (1 - slip), "stop")
                    continue
                verdict = None
                if entry_day_resolver is not None:
                    adj = _adjustment(panel, t, j)
                    verdict = entry_day_resolver(
                        EntryDayQuestion(
                            ticker=it.ticker,
                            day=current,
                            trigger=fill.price / adj,
                            stop=pos.stop / adj,
                            day_high=high / adj,
                            day_low=low / adj,
                        )
                    )
                if verdict is None:
                    diag["entry_day_low_at_or_below_stop"] += 1
                    pos.flags.append(ENTRY_DAY_FLAG)
                    if cfg.ambiguous_entry_day_stop == "stop_out":
                        close_position(pos, current, pos.stop * (1 - slip), "stop")
                else:
                    diag[f"entry_day_stop_resolved_{verdict}"] += 1
                    pos.flags.append(f"{RESOLVED_FLAG}: {verdict}")
                    if verdict == "stopped":
                        close_position(pos, current, pos.stop * (1 - slip), "stop")
        orders = still_resting

        # 3. After the close: mark, then let the strategy see today.
        for pos in positions.values():
            if has_bar[pos.col]:
                pos.last_close = float(panel.close[t, pos.col])
                pos.highest_close = max(pos.highest_close, pos.last_close)
                pos.highest_high = max(pos.highest_high, float(panel.high[t, pos.col]))
        equity = cash + sum(p.qty * p.last_close for p in positions.values())
        equity_curve.append(EquityPoint(date=current, equity=equity, invested=bool(positions)))

        eligible = None if universe is None else universe[t]
        market = MarketView.at(panel, t, eligible)
        intents = strategy.on_close(market, {k: p.view() for k, p in positions.items()})
        resting = {o.intent.ticker for o in orders}

        for intent in intents:
            if intent.ticker not in column:
                raise ValueError(f"{name} returned an intent for unknown ticker {intent.ticker!r}")
            held = positions.get(intent.ticker)
            if isinstance(intent, SetStop):
                if held is None:
                    continue
                if held.stop is not None and intent.stop_price < held.stop:
                    diag["stops_not_lowered"] += 1
                    continue
                held.stop = intent.stop_price
            elif isinstance(intent, ExitLong):
                if held is not None:
                    held.pending_exit = intent
            elif isinstance(intent, EnterLong):
                if held is not None or intent.ticker in resting:
                    continue
                j = column[intent.ticker]
                if not has_bar[j]:
                    diag["entries_skipped_no_bar_today"] += 1
                    continue
                if eligible is not None and not eligible[j]:
                    diag["entries_skipped_not_in_universe"] += 1
                    continue
                # Size on the worst price the order can fill at: the cap of a stop-limit,
                # else the trigger, else today's close for a market-on-open.
                ref = intent.max_price or intent.trigger_price or float(panel.close[t, j])
                qty = _size(equity, ref, intent.stop_price, cfg, _adjustment(panel, t, j))
                if qty is None:
                    diag["entries_skipped_bad_stop"] += 1
                    continue
                if qty <= 0:
                    diag["entries_skipped_qty_zero"] += 1
                    log.debug(
                        "enter_skipped_qty_zero", ticker=intent.ticker, equity=equity, ref=ref
                    )
                    continue
                orders.append(
                    _Order(
                        trade_id=f"{intent.ticker}-{current.isoformat()}",
                        intent=intent,
                        qty=qty,
                        sessions_left=intent.good_for_sessions,
                    )
                )
                resting.add(intent.ticker)

    # Whatever is still open is reported, marked at its last close, not sold.
    for pos in positions.values():
        risk = pos.entry_price - pos.initial_stop if pos.initial_stop is not None else 0.0
        trades.append(
            Trade(
                trade_id=pos.trade_id,
                ticker=pos.ticker,
                status="open",
                entry_date=pos.entry_date,
                entry_price=pos.entry_price,
                exit_price=pos.last_close,
                qty=pos.qty,
                pnl=(pos.last_close - pos.entry_price) * pos.qty,
                pnl_pct=(pos.last_close / pos.entry_price) - 1.0,
                bars_held=pos.bars_held,
                initial_stop=pos.initial_stop,
                r_multiple=(pos.last_close - pos.entry_price) / risk if risk > 0 else None,
                exit_reason=None,
                reasons=pos.reasons,
                flags=pos.flags,
            )
        )

    return BacktestResult(
        signal_name=name,
        start=sessions[0],
        end=sessions[-1],
        tickers=list(panel.symbols),
        config=cfg,
        equity_curve=equity_curve,
        trades=trades,
        metrics=_compute_metrics(equity_curve, trades, cfg.initial_capital),
        diagnostics=dict(sorted(diag.items())),
    )


def _adjustment(panel: Panel, t: int, j: int) -> float:
    """Adjusted price per real price for symbol `j` on session `t`. 1.0 when the panel
    has no raw prices, which leaves sizing in adjusted units."""
    if panel.raw_close is None:
        return 1.0
    raw, adj = float(panel.raw_close[t, j]), float(panel.close[t, j])
    return adj / raw if raw > 0 and math.isfinite(raw) and math.isfinite(adj) else 1.0


def _size(
    equity: float, ref: float, stop: float | None, cfg: BacktestConfig, adjustment: float = 1.0
) -> float | None:
    """Shares to buy at reference price `ref`, in adjusted share units. None when the
    stop is not below `ref`.

    The count is rounded down to whole shares at the day's real price (`ref /
    adjustment`), then converted back.
    """
    if stop is not None and stop >= ref:
        return None
    qty = cfg.position_pct * equity / ref
    if cfg.risk_per_trade_pct is not None and stop is not None:
        qty = min(qty, cfg.risk_per_trade_pct * equity / (ref - stop))
    return math.floor(qty * adjustment) / adjustment


def _compute_metrics(
    equity_curve: list[EquityPoint],
    trades: list[Trade],
    initial_capital: float,
) -> dict[str, float]:
    if not equity_curve:
        return {}

    final_equity = equity_curve[-1].equity
    total_return = (final_equity - initial_capital) / initial_capital

    num_sessions = len(equity_curve)
    years = num_sessions / 252.0
    cagr = (final_equity / initial_capital) ** (1.0 / years) - 1.0 if years > 0 else 0.0

    equities = [p.equity for p in equity_curve]
    daily_returns = [
        (equities[i] / equities[i - 1]) - 1.0
        for i in range(1, len(equities))
        if equities[i - 1] > 0
    ]
    sharpe = _annualized_sharpe(daily_returns)

    invested_returns = [
        (equities[i] / equities[i - 1]) - 1.0
        for i in range(1, len(equities))
        if equities[i - 1] > 0 and equity_curve[i - 1].invested
    ]
    invested_sharpe = _annualized_sharpe(invested_returns)
    time_in_market = sum(1 for p in equity_curve if p.invested) / len(equity_curve)

    peak = equities[0]
    max_dd = 0.0
    for e in equities:
        if e > peak:
            peak = e
        dd = (e - peak) / peak if peak > 0 else 0.0
        if dd < max_dd:
            max_dd = dd

    closed = [t for t in trades if t.status == "closed"]
    still_open = [t for t in trades if t.status == "open"]
    r_multiples = [t.r_multiple for t in closed if t.r_multiple is not None]
    wins = [t for t in closed if (t.pnl or 0) > 0]
    losses = [t for t in closed if (t.pnl or 0) <= 0]
    hit_rate = len(wins) / len(closed) if closed else 0.0
    avg_win = sum(t.pnl or 0 for t in wins) / len(wins) if wins else 0.0
    avg_loss = sum(t.pnl or 0 for t in losses) / len(losses) if losses else 0.0
    expectancy = sum(t.pnl_pct or 0 for t in closed) / len(closed) if closed else 0.0

    return {
        "total_return": total_return,
        "cagr": cagr,
        "max_drawdown": max_dd,
        "sharpe": sharpe,
        "invested_sharpe": invested_sharpe,
        "time_in_market": time_in_market,
        "num_trades": float(len(closed)),
        "hit_rate": hit_rate,
        "avg_win": avg_win,
        "avg_loss": avg_loss,
        "expectancy_pct": expectancy,
        "expectancy_r": sum(r_multiples) / len(r_multiples) if r_multiples else 0.0,
        "num_open_trades": float(len(still_open)),
        "open_pnl": sum(t.pnl or 0 for t in still_open),
        "final_equity": final_equity,
    }


def _annualized_sharpe(daily_returns: list[float]) -> float:
    if not daily_returns:
        return 0.0
    mean_r = sum(daily_returns) / len(daily_returns)
    var_r = sum((r - mean_r) ** 2 for r in daily_returns) / len(daily_returns)
    std_r = math.sqrt(var_r)
    return (mean_r / std_r) * math.sqrt(252) if std_r > 0 else 0.0
