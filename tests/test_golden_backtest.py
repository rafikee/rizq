"""Golden backtests: fixed reference runs that must not drift across code changes.

They run against the local curated zone (gitignored), so they skip on a fresh clone
until `rizq ingest bars` has been run. They check that the *engine* still computes the
same fills and P&L. The numbers say nothing about whether either rule is worth trading:
the universe is eight hand-picked names.

`sma_50_200_cross` covers market-on-open entries and signal exits.
`donchian_breakout` covers buy-stop entries, risk-based sizing, initial and trailing
stops, and gap fills.

If a change is *meant* to move the numbers, regenerate with the commands below, read the
diff, and say why in the commit message. Don't loosen the tolerance.
"""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path
from typing import Any

import pytest

from rizq.backtest.engine import run_backtest
from rizq.backtest.schemas import BacktestConfig
from rizq.backtest.signals.donchian_breakout import donchian_breakout
from rizq.backtest.signals.sma_cross import sma_cross
from rizq.config import get_settings
from rizq.data.query import get_bars, get_sessions

TICKERS = ["ASTS", "MVST", "IREN", "MU", "AMD", "IOT", "HIMS", "TTD"]
START = date(2021, 1, 1)
END = date(2025, 12, 31)
DATA_START = date(2019, 1, 1)
TOLERANCE = 1e-6
REGEN = (
    "rizq backtest {name} --start 2021-01-01 --end 2025-12-31 --data-start 2019-01-01 "
    "--tickers ASTS,MVST,IREN,MU,AMD,IOT,HIMS,TTD{extra} --golden"
)

CASES: dict[str, tuple[Any, BacktestConfig, str]] = {
    "sma_50_200_cross": (
        sma_cross,
        BacktestConfig(initial_capital=100_000.0, slippage_bps=10.0, position_pct=0.10),
        "",
    ),
    "donchian_breakout": (
        donchian_breakout,
        BacktestConfig(
            initial_capital=100_000.0,
            slippage_bps=10.0,
            position_pct=0.10,
            risk_per_trade_pct=0.01,
        ),
        " --risk-pct 0.01",
    ),
}


def _curated_zone_populated() -> bool:
    settings = get_settings()
    return any((settings.curated_zone / "bars").glob("ticker=*/data.parquet"))


pytestmark = pytest.mark.skipif(
    not _curated_zone_populated(),
    reason="Curated zone empty; run `rizq ingest bars` before this test",
)


@pytest.fixture(scope="module", params=sorted(CASES))
def case(request: pytest.FixtureRequest) -> tuple[dict[str, Any], dict[str, Any]]:
    name = request.param
    strategy, cfg, extra = CASES[name]
    path = Path(f"tests/golden/{name}_2021_2025.json")
    assert path.exists(), (
        f"Missing {path}. Regenerate with `{REGEN.format(name=name, extra=extra)}`."
    )

    settings = get_settings()
    sessions = get_sessions(TICKERS, START, END, settings.curated_zone)
    result = run_backtest(
        signal=strategy,
        tickers=TICKERS,
        sessions=sessions,
        bars_loader=lambda t: get_bars(t, DATA_START, END, settings.curated_zone, adjusted=True),
        raw_bars_loader=lambda t: get_bars(t, DATA_START, END, settings.curated_zone),
        cfg=cfg,
    )
    return json.loads(path.read_text()), result.model_dump(mode="json")


def test_config_matches_golden(case: tuple[dict[str, Any], dict[str, Any]]) -> None:
    fixture, fresh = case
    assert fresh["config"] == fixture["config"]


def test_metrics_match_golden(case: tuple[dict[str, Any], dict[str, Any]]) -> None:
    fixture, fresh = case
    assert set(fresh["metrics"]) == set(fixture["metrics"])
    for key, expected in fixture["metrics"].items():
        actual = fresh["metrics"][key]
        assert actual == pytest.approx(expected, rel=TOLERANCE, abs=TOLERANCE), (
            f"metric drift on {key}: expected {expected}, got {actual}"
        )
    assert fresh["diagnostics"] == fixture["diagnostics"]


def test_trades_match_golden(case: tuple[dict[str, Any], dict[str, Any]]) -> None:
    fixture, fresh = case
    assert len(fresh["trades"]) == len(fixture["trades"])

    exact_keys = [
        "trade_id",
        "ticker",
        "status",
        "entry_date",
        "exit_date",
        "qty",
        "bars_held",
        "exit_reason",
        "flags",
    ]
    numeric_keys = ["entry_price", "exit_price", "pnl", "pnl_pct", "initial_stop", "r_multiple"]

    for i, (expected, actual) in enumerate(zip(fixture["trades"], fresh["trades"], strict=True)):
        for key in exact_keys:
            assert actual[key] == expected[key], (
                f"trade #{i} {key} drift: expected {expected[key]}, got {actual[key]}"
            )
        for key in numeric_keys:
            if expected[key] is None:
                assert actual[key] is None, f"trade #{i} {key}: expected None, got {actual[key]}"
                continue
            assert actual[key] == pytest.approx(expected[key], rel=TOLERANCE, abs=TOLERANCE), (
                f"trade #{i} {key} drift: expected {expected[key]}, got {actual[key]}"
            )


def test_equity_curve_matches_golden(case: tuple[dict[str, Any], dict[str, Any]]) -> None:
    fixture, fresh = case
    assert len(fresh["equity_curve"]) == len(fixture["equity_curve"])
    for expected, actual in zip(fixture["equity_curve"], fresh["equity_curve"], strict=True):
        assert actual["date"] == expected["date"]
        assert actual["equity"] == pytest.approx(expected["equity"], rel=TOLERANCE)
