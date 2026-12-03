"""The universe filter. Every expected value is worked out by hand in the comments."""

from __future__ import annotations

from datetime import date, timedelta

import numpy as np
import pytest

from rizq.data.panel import Panel
from rizq.funnel.universe import UniverseRules, summarize, universe_mask

NAN = np.nan


def panel(
    close: list[list[float]],
    volume: list[list[float]],
    raw: list[list[float]] | None = None,
    kinds: tuple[str, ...] | None = None,
    start: date = date(2024, 1, 1),
) -> Panel:
    c = np.array(close, dtype=float)
    return Panel(
        dates=tuple(start + timedelta(days=i) for i in range(c.shape[0])),
        symbols=tuple(f"S{j}" for j in range(c.shape[1])),
        open=c,
        high=c,
        low=c,
        close=c,
        volume=np.array(volume, dtype=float),
        raw_close=np.array(raw if raw is not None else close, dtype=float),
        kinds=kinds,
    )


def rules(**kw: object) -> UniverseRules:
    base: dict[str, object] = {
        "min_price": 5.0,
        "min_dollar_volume": 1000.0,
        "adv_window": 3,
        "adv_min_bars": 2,
        "min_listing_sessions": 1,
    }
    return UniverseRules(**{**base, **kw})  # type: ignore[arg-type]


def test_liquidity_is_a_trailing_average_of_dollar_volume() -> None:
    # dollar volume by day: 500, 900, 1600, 2000, 400
    # 3-day average, at least 2 bars: -, 700, 1000, 1500, 1333.3
    p = panel([[10.0], [10.0], [10.0], [10.0], [10.0]], [[50], [90], [160], [200], [40]])
    assert universe_mask(p, rules())[:, 0].tolist() == [False, False, True, True, True]


def test_days_without_a_bar_are_skipped_not_counted_as_zero() -> None:
    # day 2 has no bar. Day 3 window = days 1..3 -> bars on 1 and 3: (900 + 2000) / 2 = 1450
    # day 2 itself is out: no bar that session.
    p = panel([[10.0], [10.0], [NAN], [10.0]], [[50], [90], [NAN], [200]])
    assert universe_mask(p, rules())[:, 0].tolist() == [False, False, False, True]


def test_price_floor_uses_the_price_on_the_day_not_the_adjusted_one() -> None:
    # A stock at $8 that later splits 2-for-1 has an adjusted close of $4 on those days.
    # It cost $8, so it passes a $5 floor; after the split it trades at $4.50 and fails.
    p = panel([[4.0], [4.0], [4.5]], [[1000], [1000], [1000]], raw=[[8.0], [8.0], [4.5]])
    assert universe_mask(p, rules())[:, 0].tolist() == [False, True, False]


def test_listing_age_counts_bars_so_far() -> None:
    p = panel([[10.0]] * 4, [[1000]] * 4)
    assert universe_mask(p, rules(min_listing_sessions=3))[:, 0].tolist() == [
        False,
        False,
        True,
        True,
    ]


def test_kinds_default_to_stocks_only() -> None:
    p = panel([[10.0, 10.0]] * 3, [[1000, 1000]] * 3, kinds=("stock", "etf"))
    assert universe_mask(p, rules())[-1].tolist() == [True, False]
    assert universe_mask(p, rules(kinds=frozenset({"stock", "etf"})))[-1].tolist() == [True, True]


def test_a_floor_below_the_panels_hindsight_screen_is_refused() -> None:
    p = panel([[10.0]] * 3, [[1000]] * 3)
    with pytest.raises(ValueError, match="survivorship"):
        universe_mask(p, rules(min_dollar_volume=1000.0), source_liquidity_floor=5000.0)
    universe_mask(p, rules(min_dollar_volume=5000.0), source_liquidity_floor=5000.0)


def test_mask_rows_do_not_depend_on_later_sessions() -> None:
    rng = np.random.default_rng(7)
    close = rng.uniform(3, 12, size=(40, 6))
    close[rng.random(close.shape) < 0.1] = NAN
    vol = np.where(np.isfinite(close), rng.uniform(50, 400, size=close.shape), NAN)
    full = panel(close.tolist(), vol.tolist())
    whole = universe_mask(full, rules())
    for n in (5, 17, 33):
        part = universe_mask(full.truncate(full.dates[n - 1]), rules())
        np.testing.assert_array_equal(part, whole[:n])


def test_summarize_counts_names_per_year() -> None:
    p = panel([[10.0, 10.0]] * 4, [[1000, 10]] * 4, start=date(2023, 12, 30))
    out = summarize(p, universe_mask(p, rules()))
    # S0 passes from its second bar on, S1 never has the dollar volume.
    assert out.to_dict("records") == [
        {
            "year": 2023,
            "sessions": 2,
            "avg_names": 0.5,
            "min_names": 0,
            "max_names": 1,
            "distinct_names": 1,
        },
        {
            "year": 2024,
            "sessions": 2,
            "avg_names": 1.0,
            "min_names": 1,
            "max_names": 1,
            "distinct_names": 1,
        },
    ]
