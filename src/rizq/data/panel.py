"""The price panel: sessions x symbols arrays.

This is what the backtest engine and every strategy read. One row per session, one
column per symbol, NaN where the symbol has no bar that day (not listed yet, delisted,
halted, or a bar the importer threw out).

Prices and volume are split-adjusted with every split in the panel, so the last row is
in real prices and earlier rows are in today's share units. Ratios and returns are the
same on any day; a price *level* is not, which is why `raw_close` is carried separately
for anything that asks what the stock actually cost on the day (a price floor).
Dollar volume is the same either way: close x volume.

Dividends are not applied (spec §19).
"""

from __future__ import annotations

import json
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import date
from functools import cached_property
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
from numpy.typing import NDArray

Array = NDArray[np.float64]

PRICE_FIELDS = ("open", "high", "low", "close")
FIELDS = (*PRICE_FIELDS, "volume")
_STORED = (*FIELDS, "raw_close")
FRAME_COLUMNS = ["ticker", "session_date", *FIELDS]


@dataclass(frozen=True, eq=False)
class Panel:
    dates: tuple[date, ...]
    symbols: tuple[str, ...]
    open: Array
    high: Array
    low: Array
    close: Array
    volume: Array
    raw_close: Array | None = None
    kinds: tuple[str, ...] | None = None  # "stock" or "etf" per symbol, when known
    _frames: dict[str, pd.DataFrame] = field(default_factory=dict, init=False, repr=False)

    def __post_init__(self) -> None:
        shape = (len(self.dates), len(self.symbols))
        for name in _STORED:
            arr = getattr(self, name)
            if arr is not None and arr.shape != shape:
                raise ValueError(f"{name} has shape {arr.shape}, expected {shape}")
        if list(self.dates) != sorted(set(self.dates)):
            raise ValueError("dates must be sorted with no duplicates")
        if len(set(self.symbols)) != len(self.symbols):
            raise ValueError("symbols must be unique")
        if self.kinds is not None and len(self.kinds) != len(self.symbols):
            raise ValueError("kinds must have one entry per symbol")

    # ---- lookups ----------------------------------------------------------------

    @cached_property
    def column(self) -> dict[str, int]:
        return {s: j for j, s in enumerate(self.symbols)}

    @cached_property
    def row(self) -> dict[date, int]:
        return {d: i for i, d in enumerate(self.dates)}

    @cached_property
    def has_bar(self) -> NDArray[np.bool_]:
        return np.isfinite(self.close)

    @cached_property
    def bar_count(self) -> NDArray[np.int32]:
        """Bars each symbol has had up to and including each session."""
        return np.cumsum(self.has_bar, axis=0, dtype=np.int32)

    def sessions(self, start: date, end: date) -> list[date]:
        return [d for d in self.dates if start <= d <= end]

    def frame(self, symbol: str) -> pd.DataFrame:
        """All of one symbol's bars as the per-ticker DataFrame older code expects."""
        if symbol not in self._frames:
            j = self.column[symbol]
            rows = np.flatnonzero(self.has_bar[:, j])
            data: dict[str, Any] = {
                "ticker": [symbol] * len(rows),
                "session_date": pd.to_datetime([self.dates[i] for i in rows]),
            }
            for name in FIELDS:
                data[name] = np.asarray(getattr(self, name)[rows, j], dtype=float)
            self._frames[symbol] = pd.DataFrame(data, columns=FRAME_COLUMNS)
        return self._frames[symbol]

    def truncate(self, end: date) -> Panel:
        """The panel as it would be if history stopped at `end`. Split adjustment is not
        redone, so price levels stay in the full panel's units; that is what a look-ahead
        check wants (same numbers, less future)."""
        n = sum(1 for d in self.dates if d <= end)
        return Panel(
            dates=self.dates[:n],
            symbols=self.symbols,
            open=self.open[:n],
            high=self.high[:n],
            low=self.low[:n],
            close=self.close[:n],
            volume=self.volume[:n],
            raw_close=None if self.raw_close is None else self.raw_close[:n],
            kinds=self.kinds,
        )

    # ---- construction -----------------------------------------------------------

    @classmethod
    def from_bars(
        cls,
        adjusted: Mapping[str, pd.DataFrame],
        raw: Mapping[str, pd.DataFrame] | None = None,
        extra_dates: Iterable[date] = (),
    ) -> Panel:
        """Build a panel from per-ticker frames (columns as `get_bars` returns them).

        `raw`, when given, supplies `raw_close` from unadjusted frames of the same
        tickers. `extra_dates` adds sessions on which no ticker has a bar.
        """
        symbols = tuple(sorted(adjusted))
        per_symbol: dict[str, list[date]] = {}
        all_dates: set[date] = set(extra_dates)
        for s in symbols:
            ds = [pd.Timestamp(ts).date() for ts in adjusted[s]["session_date"]]
            if ds != sorted(set(ds)):
                raise ValueError("bars must be sorted by session_date with no duplicate sessions")
            per_symbol[s] = ds
            all_dates.update(ds)
        dates = tuple(sorted(all_dates))
        row = {d: i for i, d in enumerate(dates)}
        arrays = {name: np.full((len(dates), len(symbols)), np.nan) for name in FIELDS}
        raw_close = np.full((len(dates), len(symbols)), np.nan) if raw is not None else None
        for j, s in enumerate(symbols):
            idx = [row[d] for d in per_symbol[s]]
            for name in FIELDS:
                arrays[name][idx, j] = adjusted[s][name].to_numpy(float)
            if raw is not None and raw_close is not None:
                rdf = raw[s]
                ridx = [row[pd.Timestamp(ts).date()] for ts in rdf["session_date"]]
                raw_close[ridx, j] = rdf["close"].to_numpy(float)
        return cls(
            dates=dates,
            symbols=symbols,
            open=arrays["open"],
            high=arrays["high"],
            low=arrays["low"],
            close=arrays["close"],
            volume=arrays["volume"],
            raw_close=raw_close,
        )

    # ---- storage ----------------------------------------------------------------

    def save(self, path: Path) -> None:
        """One uncompressed .npy per field, so `load` can memory-map them."""
        if self.raw_close is None:
            raise ValueError("refusing to store a panel without raw_close")
        path.mkdir(parents=True, exist_ok=True)
        for name in _STORED:
            np.save(path / f"{name}.npy", np.ascontiguousarray(getattr(self, name), dtype=float))
        meta = {
            "dates": [d.isoformat() for d in self.dates],
            "symbols": list(self.symbols),
            "kinds": list(self.kinds) if self.kinds is not None else None,
        }
        (path / "index.json").write_text(json.dumps(meta))

    @classmethod
    def load(cls, path: Path) -> Panel:
        """Memory-mapped and read-only: opening is instant and only the pages a run
        touches are read."""
        meta = json.loads((path / "index.json").read_text())
        arrays = {name: np.load(path / f"{name}.npy", mmap_mode="r") for name in _STORED}
        return cls(
            dates=tuple(date.fromisoformat(d) for d in meta["dates"]),
            symbols=tuple(meta["symbols"]),
            open=arrays["open"],
            high=arrays["high"],
            low=arrays["low"],
            close=arrays["close"],
            volume=arrays["volume"],
            raw_close=arrays["raw_close"],
            kinds=tuple(meta["kinds"]) if meta["kinds"] is not None else None,
        )
