"""The universe filter: which symbols may be traded on which day.

A pure function of the panel. Row t of the mask uses data through the close of session
t only, so it is what a strategy deciding after that close is allowed to know.

A symbol is in the universe on a session when all of these hold:
  - it has a bar that session
  - its kind is allowed (stocks by default; see the note on ETFs in `universe_import`)
  - its *raw* close is at or above the price floor. Raw, because the split-adjusted
    price of a stock that later split 10-for-1 is a tenth of what it cost on the day
  - its average dollar volume over the last `adv_window` sessions is at or above the
    liquidity floor, with at least `adv_min_bars` bars in that window
  - it has had at least `min_listing_sessions` bars so far
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date

import numpy as np
import pandas as pd
from numpy.typing import NDArray

from rizq.data.panel import Panel

HOLDOUT_START = date(2024, 1, 1)
"""Decided 2026-12-02 (spec §19). Rules are developed on sessions before this date. From
it on is the holdout, run once per finished rule; the CLI refuses it unless told."""


@dataclass(frozen=True)
class UniverseRules:
    """The defaults are the operator's choice (2026-12-02). The liquidity default sits a
    little above the source panel's $5M hindsight screen because the two averages are
    not computed the same way (bars vs sessions, before vs after bad bars are blanked),
    so a floor of exactly $5M would sit on the edge of what the file contains."""

    min_price: float = 5.0
    min_dollar_volume: float = 6_000_000.0
    adv_window: int = 20
    adv_min_bars: int = 15
    min_listing_sessions: int = 60
    kinds: frozenset[str] = frozenset({"stock"})


def average_dollar_volume(panel: Panel, window: int, min_bars: int) -> NDArray[np.float64]:
    """Mean of close x volume over the last `window` sessions, counting only sessions
    with a bar. NaN where fewer than `min_bars` of them have one."""
    dollars = pd.DataFrame(np.asarray(panel.close) * np.asarray(panel.volume))
    return dollars.rolling(window, min_periods=min_bars).mean().to_numpy(float)


def universe_mask(
    panel: Panel, rules: UniverseRules, source_liquidity_floor: float | None = None
) -> NDArray[np.bool_]:
    """sessions x symbols, True where the symbol is in the universe that session.

    `source_liquidity_floor` is the hindsight screen the panel was built with (a symbol
    is in the file only if its dollar volume *ever* reached it). A point-in-time floor
    at or above it is unaffected; one below it would quietly select on the future, so
    that is refused.
    """
    if panel.raw_close is None:
        raise ValueError("the universe filter needs raw prices; this panel has none")
    if source_liquidity_floor is not None and rules.min_dollar_volume < source_liquidity_floor:
        raise ValueError(
            f"min_dollar_volume {rules.min_dollar_volume:,.0f} is below the panel's own "
            f"floor {source_liquidity_floor:,.0f}: names under that floor are only in the "
            "panel if they later grew, so the result would be survivorship-biased."
        )
    mask = np.array(panel.has_bar, copy=True)
    if panel.kinds is not None:
        mask &= np.array([k in rules.kinds for k in panel.kinds])[None, :]
    elif rules.kinds != UniverseRules().kinds:
        raise ValueError("this panel does not know security kinds")
    with np.errstate(invalid="ignore"):
        mask &= np.asarray(panel.raw_close) >= rules.min_price
        adv = average_dollar_volume(panel, rules.adv_window, rules.adv_min_bars)
        mask &= adv >= rules.min_dollar_volume
    mask &= panel.bar_count >= rules.min_listing_sessions
    return mask


def summarize(panel: Panel, mask: NDArray[np.bool_]) -> pd.DataFrame:
    """Per calendar year: sessions, the average and range of names in the universe per
    session, and how many distinct names were ever in it."""
    years = np.array([d.year for d in panel.dates])
    per_day = mask.sum(axis=1)
    rows = []
    for y in sorted(set(years.tolist())):
        sel = years == y
        rows.append(
            {
                "year": y,
                "sessions": int(sel.sum()),
                "avg_names": float(per_day[sel].mean()),
                "min_names": int(per_day[sel].min()),
                "max_names": int(per_day[sel].max()),
                "distinct_names": int(mask[sel].any(axis=0).sum()),
            }
        )
    return pd.DataFrame(rows)
