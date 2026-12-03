"""Import the broad-universe price panel from `~/dev/trade-researcher`.

That project already paid for and built the hard part: Databento's Nasdaq ITCH feed
names every symbol that traded each day since 2018-05 (dead companies included), Alpaca
SIP prices them, and its builder follows companies through ticker changes and splits
reused tickers apart. rizq takes a *snapshot* of the built panel into its own curated
zone and never reads that project at backtest time, so a rebuild over there cannot move
a result here. The manifest records the source file's hash. rizq never writes there.

What the snapshot is, and the bias that remains (print it with `rizq universe report`):

  - Survivorship. Common stocks are survivorship-free from 2018-05: a company that
    later died is in the panel under the ticker it had. Before 2018-05 the symbol list
    is whoever was still trading in May 2018, so January-April 2018 is warm-up only.
  - It is the *full* panel, through the latest session. The source also builds one cut
    off at 2023-12-31. Taking the full one means its liquidity screen, security types
    and symbol labels were decided with data through 2026, and nothing in the file
    stops a run past 2023; the CLI does (`HOLDOUT_START`). A label like `AHL~2018`
    says the ticker was later reused, which usually means the company died, so nothing
    may read meaning into symbol strings.
  - Hindsight liquidity screen. A symbol is in the file only if its 20-day average
    dollar volume *ever* reached `SOURCE_LIQUIDITY_FLOOR`. Entries are safe behind a
    point-in-time floor above that, and `universe_mask` refuses a lower one. But the
    set of columns is selected on the future, so breadth, RS percentiles and any other
    cross-sectional number must be computed over the universe mask, not over every
    column with a bar.
  - Split-adjusted with every split in the file, including later ones. Returns and
    ratios are unaffected. Price levels and share counts are not, which is why the
    universe filter reads `raw_close` and the engine sizes orders at the day's real
    price. A rule written in dollars or shares (a tick, a share-volume threshold) has
    to convert the same way.
  - ETFs are survivors only. Leveraged and inverse funds can be told only by name and
    only living funds have a known name, so dead ETFs were dropped. ETFs are in the
    panel for reference (SPY as a benchmark) and are not in the default universe.
  - Symbols Alpaca could not price are counted per year in the manifest (`coverage`):
    276 stock symbol-years, 192 with no rename on record. The liquid ones among them
    are mostly companies bought during the year, whose final partial year is missing
    (ULTI stops at 2018-12-31 and traded until its buyout in May 2019). A holding in
    one is closed at the prior year's last close, which loses the buyout premium, and
    the name is out of the universe for its last months.
  - Zero-volume bars are dropped at import and counted (`zero_volume_bars_dropped`).
    Alpaca pads many dead companies with flat untraded bars to the end of the year.
  - Histories that still end on a year's final session after that are counted too
    (`histories_cut_at_year_end`); about one a year is expected by chance.
  - Delisting. A dead company's last bar is its last traded print. The engine closes a
    holding at that price after its bars stop, which is about right for a cash buyout
    and generous for a bankruptcy that kept trading over the counter.
  - Repairs made by the source builder, all counted in the manifest. Split records the
    prices contradict are dropped (a real split dropped this way looks like a crash).
    A few reverse splits are inferred from price jumps, and 565 unexplained jumps up
    were left as real (any that is an unrecorded reverse split is a fake windfall).
    About 4,350 bars whose open is far from the prior close and mostly reverses are
    blanked: no fill and no stop check happens that day, and some of those days were
    real (GME 2021-01-25, NKLA 2020-06-09), so the most violent gap days are thinned.
  - One ticker, two companies, not always split apart: INST went private in March 2020
    and its 2021 re-IPO sits in the same column.
  - Only splits are applied. The source books dividends and spin-offs as cash; rizq
    drops both (spec §19), so a spin-off shows as a price drop that can hit a stop.
  - Prices come through float32, exact to the cent below about $1,000 a share.
"""

from __future__ import annotations

import hashlib
import json
import shutil
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

import duckdb
import numpy as np
import pandas as pd

from rizq.data.panel import FIELDS, PRICE_FIELDS, Panel

DEFAULT_SOURCE = Path.home() / "dev" / "trade-researcher" / "data"
SOURCE_LIQUIDITY_FLOOR = 5_000_000.0  # LIQUID_FLOOR in trade-researcher's build_panel.py
STOCK_TYPES = "('C','A','O','S')"
STOCK_SUBTYPES = "('Z','RT')"


class UniverseImportError(RuntimeError):
    pass


def universe_dir(curated_zone: Path) -> Path:
    return curated_zone / "universe"


def load_universe(curated_zone: Path) -> tuple[Panel, dict[str, Any]]:
    """The imported panel and its manifest."""
    root = universe_dir(curated_zone)
    if not (root / "manifest.json").exists():
        raise UniverseImportError(f"no universe at {root}. Run `rizq ingest universe` first.")
    manifest: dict[str, Any] = json.loads((root / "manifest.json").read_text())
    return Panel.load(root / "panel"), manifest


def universe_aliases(curated_zone: Path) -> dict[str, list[str]]:
    """Panel label -> every ticker that company has traded under, oldest first.

    A label is the latest ticker, so a company's bars on an earlier day may be filed
    under a different one. Empty when the snapshot has no entities table.
    """
    path = universe_dir(curated_zone) / "entities_full.parquet"
    if not path.exists():
        return {}
    ents = pd.read_parquet(path, columns=["label", "symbols"])
    return {
        str(label): [s for s in str(symbols).split(",") if s]
        for label, symbols in zip(ents["label"], ents["symbols"], strict=True)
    }


def split_factor(split: np.ndarray) -> np.ndarray:
    """adjusted price = raw price x factor. `split[t]` is new shares per old share on an
    ex-date and 1 otherwise; a split on day s rescales every day before s."""
    inv = 1.0 / split.astype(np.float64)
    after = np.cumprod(inv[::-1], axis=0)[::-1]
    return np.vstack([after[1:], np.ones((1, split.shape[1]))])


def import_trade_researcher(source: Path, curated_zone: Path) -> dict[str, Any]:
    """Snapshot `<source>/built/panel_full.npz` into the curated zone. Returns the manifest."""
    npz_path = source / "built" / "panel_full.npz"
    if not npz_path.exists():
        raise UniverseImportError(f"{npz_path} does not exist")
    digest = _sha256(npz_path)
    z = np.load(npz_path)

    dates = tuple(date.fromisoformat(str(d)[:10]) for d in z["dates"])
    symbols = tuple(str(s) for s in z["symbols"])
    kinds = tuple("etf" if e else "stock" for e in z["is_etf"])
    split = z["split"]
    if not np.all(np.isfinite(split)) or not np.all(split > 0):
        raise UniverseImportError("split ratios must be finite and positive")
    factor = split_factor(split)

    # Prices arrive as float32. Rounding to 4 places recovers the tape price exactly
    # below about $1,000 and to well under a cent above it.
    arrays: dict[str, np.ndarray] = {}
    raw_close = np.round(z["close"].astype(np.float64), 4)
    for name in PRICE_FIELDS:
        raw = raw_close if name == "close" else np.round(z[name].astype(np.float64), 4)
        arrays[name] = raw * factor
    arrays["volume"] = z["volume"].astype(np.float64) / factor
    # A bar nobody traded is not a bar. Alpaca pads many dead companies with flat
    # zero-volume bars out to the end of the year (athenahealth sits at 134.99 from its
    # February 2019 buyout to 2019-12-31). Left in, a holding is frozen for months
    # instead of being closed, and a market order can "buy" a company that is gone.
    untraded = arrays["volume"] == 0
    for a in (*arrays.values(), raw_close):
        a[untraded] = np.nan
    _check_bars(arrays)

    panel = Panel(
        dates=dates,
        symbols=symbols,
        open=arrays["open"],
        high=arrays["high"],
        low=arrays["low"],
        close=arrays["close"],
        volume=arrays["volume"],
        raw_close=raw_close,
        kinds=kinds,
    )

    root = universe_dir(curated_zone)
    tmp = root.with_name(root.name + ".tmp")
    if tmp.exists():
        shutil.rmtree(tmp)
    panel.save(tmp / "panel")
    for name in ("entities_full.parquet", "build_report.json"):
        if (source / "built" / name).exists():
            shutil.copy2(source / "built" / name, tmp / name)

    report_path = source / "built" / "build_report.json"
    manifest: dict[str, Any] = {
        "source": str(npz_path),
        "source_sha256": digest,
        "source_modified": datetime.fromtimestamp(npz_path.stat().st_mtime, UTC).isoformat(),
        "imported_at": datetime.now(UTC).isoformat(),
        "first_session": dates[0].isoformat(),
        "last_session": dates[-1].isoformat(),
        "sessions": len(dates),
        "symbols": len(symbols),
        "kinds": {k: kinds.count(k) for k in sorted(set(kinds))},
        "bars": int(np.isfinite(raw_close).sum()),
        "splits_applied": int((split != 1).sum()),
        "zero_volume_bars_dropped": int(untraded.sum()),
        "source_liquidity_floor": SOURCE_LIQUIDITY_FLOOR,
        "histories_cut_at_year_end": _cut_at_year_end(panel),
        "source_build_report": (
            json.loads(report_path.read_text()).get("full") if report_path.exists() else None
        ),
        "source_year_links": (
            json.loads(report_path.read_text()).get("year links") if report_path.exists() else None
        ),
        "coverage": _coverage(source),
    }
    (tmp / "manifest.json").write_text(json.dumps(manifest, indent=2))
    if root.exists():
        shutil.rmtree(root)
    tmp.rename(root)
    return manifest


def _cut_at_year_end(panel: Panel) -> dict[str, int]:
    """Stocks whose last bar falls on the final session of a calendar year, by year.

    A company really dying on that one session happens about once a year, so a count
    well above that means histories that stop where the source's yearly fetch stops.
    """
    has = panel.has_bar
    last_row = has.shape[0] - 1 - np.argmax(has[::-1], axis=0)
    final_of_year = {i for i, d in enumerate(panel.dates[:-1]) if panel.dates[i + 1].year != d.year}
    out: dict[str, int] = {}
    for j, i in enumerate(last_row.tolist()):
        if i in final_of_year and (panel.kinds is None or panel.kinds[j] == "stock"):
            year = str(panel.dates[i].year)
            out[year] = out.get(year, 0) + 1
    return dict(sorted(out.items()))


def _check_bars(arrays: dict[str, np.ndarray]) -> None:
    """Fail closed on a file that is not what the engine assumes."""
    present = np.isfinite(arrays["close"])
    for name in FIELDS:
        a = arrays[name]
        if np.isinf(a).any():
            raise UniverseImportError(f"{name} contains infinities")
        if not np.array_equal(np.isfinite(a), present):
            raise UniverseImportError(f"{name} is missing on days that have a close")
        if (a[present] < 0).any():
            raise UniverseImportError(f"{name} has negative values")
    hi, lo = arrays["high"][present], arrays["low"][present]
    if (hi < lo).any():
        raise UniverseImportError("a bar has high below low")
    for name in ("open", "close"):
        v = arrays[name][present]
        # float32 noise only: a real violation is far bigger than a ten-thousandth
        if ((v > hi * (1 + 1e-4)) | (v < lo * (1 - 1e-4))).any():
            raise UniverseImportError(f"a bar has {name} outside its high-low range")


def _coverage(source: Path) -> dict[str, Any] | None:
    """Per year: symbols Databento saw trading that Alpaca returned no bars for.

    `stock_type` narrows that to common-stock issue types. `renamed` are the ones with
    an Alpaca name-change record that year or the year before, which are priced under
    the new ticker; `unexplained` are the rest.
    """
    itch = source / "built" / "itch_daily.parquet"
    sec = source / "built" / "securities.parquet"
    daily = source / "raw" / "alpaca" / "daily"
    names = source / "raw" / "alpaca" / "corporate_actions" / "name_changes.parquet"
    if not (itch.exists() and sec.exists() and daily.exists() and names.exists()):
        return None
    con = duckdb.connect(":memory:")
    try:
        con.execute(
            f"""
            CREATE TABLE seen AS
            SELECT DISTINCT year(CAST(date AS DATE)) AS y, symbol FROM read_parquet('{itch}')
            """
        )
        con.execute(
            f"""
            CREATE TABLE priced AS
            SELECT DISTINCT year(CAST(date AS DATE)) AS y, symbol
            FROM read_parquet('{daily}/[0-9][0-9][0-9][0-9].parquet')
            """
        )
        con.execute(
            f"""
            CREATE TABLE stockish AS
            SELECT DISTINCT symbol FROM read_parquet('{sec}')
            WHERE security_type IN {STOCK_TYPES} AND subtype IN {STOCK_SUBTYPES}
            """
        )
        con.execute(
            f"""
            CREATE TABLE renamed AS
            SELECT DISTINCT year(CAST(process_date AS DATE)) AS y, old_symbol AS symbol
            FROM read_parquet('{names}')
            """
        )
        rows = con.execute(
            """
            SELECT s.y,
                   count(*) AS seen,
                   count(*) FILTER (p.symbol IS NULL) AS unpriced,
                   count(*) FILTER (p.symbol IS NULL AND k.symbol IS NOT NULL) AS stock_type,
                   count(*) FILTER (p.symbol IS NULL AND k.symbol IS NOT NULL AND EXISTS (
                       SELECT 1 FROM renamed r
                       WHERE r.symbol = s.symbol AND r.y IN (s.y, s.y - 1))) AS renamed
            FROM seen s
            LEFT JOIN priced p ON p.y = s.y AND p.symbol = s.symbol
            LEFT JOIN stockish k ON k.symbol = s.symbol
            GROUP BY s.y ORDER BY s.y
            """
        ).fetchall()
    finally:
        con.close()
    by_year = {
        str(y): {
            "symbols_seen": seen,
            "unpriced": unpriced,
            "unpriced_stock_type": stock,
            "of_which_renamed": ren,
            "of_which_unexplained": stock - ren,
        }
        for y, seen, unpriced, stock, ren in rows
    }
    return {
        "by_year": by_year,
        "unpriced_stock_type_total": sum(v["unpriced_stock_type"] for v in by_year.values()),
        "unexplained_total": sum(v["of_which_unexplained"] for v in by_year.values()),
    }


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()
