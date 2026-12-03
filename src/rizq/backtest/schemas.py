from __future__ import annotations

from datetime import date
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from rizq.config import Settings


class Signal(BaseModel):
    """Output of a per-ticker `SignalFunction`. See `Intent` for the richer contract."""

    ticker: str
    asof: date
    action: Literal["enter_long", "exit_long"]
    reasons: list[str]
    flags: list[str] = Field(default_factory=list)


class EnterLong(BaseModel):
    """Ask the engine to open a long position in the next session(s).

    `market_on_open` fills at the next session's open. `stop` is a buy-stop: it fills
    when price trades at or above `trigger_price` (at the open if the open gaps over it,
    unless the open is above `max_price`, in which case it does not fill that day).
    `limit` fills when price trades at or below `trigger_price`.

    `stop_price` is the initial protective stop. All price levels are in the same
    (split-adjusted) units as the bars the strategy was given.
    """

    kind: Literal["enter_long"] = "enter_long"
    ticker: str
    order_type: Literal["market_on_open", "stop", "limit"] = "market_on_open"
    trigger_price: float | None = None
    max_price: float | None = None
    good_for_sessions: int = Field(default=1, ge=1)
    stop_price: float | None = None
    reasons: list[str]
    flags: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def _check(self) -> EnterLong:
        if self.order_type != "market_on_open" and self.trigger_price is None:
            raise ValueError(f"{self.order_type} entries need trigger_price")
        if self.max_price is not None and self.order_type != "stop":
            raise ValueError("max_price only applies to stop entries")
        if (
            self.max_price is not None
            and self.trigger_price is not None
            and self.max_price < self.trigger_price
        ):
            raise ValueError("max_price is below trigger_price")
        return self


class ExitLong(BaseModel):
    """Sell the whole position at the next session's open."""

    kind: Literal["exit_long"] = "exit_long"
    ticker: str
    reasons: list[str]
    flags: list[str] = Field(default_factory=list)


class SetStop(BaseModel):
    """Raise an open position's protective stop, effective next session.

    The engine never lowers a stop: a `stop_price` below the current one is ignored
    and counted in `BacktestResult.diagnostics`.
    """

    kind: Literal["set_stop"] = "set_stop"
    ticker: str
    stop_price: float
    reasons: list[str] = Field(default_factory=list)


Intent = EnterLong | ExitLong | SetStop


class PositionView(BaseModel):
    """What a strategy is told about an open position at the close."""

    model_config = ConfigDict(frozen=True)

    ticker: str
    qty: float
    entry_date: date
    entry_price: float
    initial_stop: float | None
    stop: float | None
    highest_high: float
    highest_close: float
    last_close: float
    bars_held: int


class Trade(BaseModel):
    """One round trip, or a position still open at the end of the run.

    An open trade has `status="open"`, no `exit_date`, and `exit_price`/`pnl`/`pnl_pct`
    marked at the last close. Closed-trade statistics exclude open trades.

    `qty` is in the bars' split-adjusted share units. It is a whole number of shares
    as they were on the entry day, so after a later split it need not be whole.
    """

    trade_id: str
    ticker: str
    status: Literal["closed", "open"] = "closed"
    entry_date: date
    exit_date: date | None = None
    entry_price: float
    exit_price: float | None = None
    qty: float
    pnl: float | None = None
    pnl_pct: float | None = None
    bars_held: int | None = None
    initial_stop: float | None = None
    r_multiple: float | None = None
    exit_reason: str | None = None
    reasons: list[str] = Field(default_factory=list)
    flags: list[str] = Field(default_factory=list)


class BacktestConfig(BaseModel):
    """`position_pct` is the most equity one position may take.

    With `risk_per_trade_pct` set, an entry that carries a stop is sized so that
    (reference price - stop) x shares is that fraction of equity, still capped by
    `position_pct`. Entries without a stop are sized at `position_pct`.

    `ambiguous_entry_day_stop` settles the one case a daily bar cannot: a buy-stop
    triggered intraday on a day whose low is at or below the new stop but whose close
    is above it. "stop_out" assumes the low came after the entry; "carry" assumes it
    came before. Either way the trade is flagged and counted.
    """

    initial_capital: float
    slippage_bps: float
    position_pct: float
    risk_per_trade_pct: float | None = None
    missing_sessions_to_close: int = 5
    ambiguous_entry_day_stop: Literal["stop_out", "carry"] = "stop_out"

    @classmethod
    def from_settings(cls, settings: Settings) -> BacktestConfig:
        return cls(
            initial_capital=settings.backtest_initial_capital,
            slippage_bps=settings.backtest_slippage_bps,
            position_pct=settings.backtest_position_pct,
            risk_per_trade_pct=settings.backtest_risk_per_trade_pct,
        )


class EquityPoint(BaseModel):
    date: date
    equity: float
    invested: bool = False


class BacktestResult(BaseModel):
    signal_name: str
    start: date
    end: date
    tickers: list[str]
    config: BacktestConfig
    equity_curve: list[EquityPoint]
    trades: list[Trade]
    metrics: dict[str, float]
    diagnostics: dict[str, int] = Field(default_factory=dict)
