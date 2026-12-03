from __future__ import annotations

from pathlib import Path

import numpy as np
import pytest

from rizq.data.universe_import import (
    UniverseImportError,
    import_trade_researcher,
    load_universe,
    split_factor,
)

NAN = np.nan
DATES = ["2018-12-28", "2018-12-31", "2019-01-02", "2019-01-03"]


def write_source(root: Path, **override: np.ndarray) -> Path:
    """A trade-researcher data directory holding a two-symbol panel.

    AAA splits 2-for-1 on 2019-01-02. DEAD has its last bar on 2018-12-31."""
    close = np.array([[100.0, 7.0], [102.0, 7.5], [52.0, NAN], [53.0, NAN]], dtype=np.float32)
    arrays = {
        "dates": np.array(DATES),
        "symbols": np.array(["AAA", "DEAD"]),
        "is_etf": np.array([False, False]),
        "open": close.copy(),
        "high": close + 1,
        "low": close - 1,
        "close": close,
        "volume": np.where(np.isfinite(close), 1000.0, NAN).astype(np.float32),
        "split": np.array([[1, 1], [1, 1], [2, 1], [1, 1]], dtype=np.float32),
        "div": np.zeros((4, 2), dtype=np.float32),
    }
    arrays.update(override)
    (root / "built").mkdir(parents=True, exist_ok=True)
    np.savez_compressed(root / "built" / "panel_full.npz", **arrays)
    return root


def test_split_factor_rescales_only_the_days_before_the_ex_date() -> None:
    split = np.array([[1.0], [2.0], [1.0], [5.0], [1.0]])
    # before the 5-for-1: x 1/5. Before the 2-for-1 as well: x 1/10.
    np.testing.assert_allclose(split_factor(split)[:, 0], [0.1, 0.2, 0.2, 1.0, 1.0])


def test_import_adjusts_for_splits_and_keeps_the_raw_close(tmp_path: Path) -> None:
    manifest = import_trade_researcher(write_source(tmp_path / "src"), tmp_path / "curated")
    panel, loaded = load_universe(tmp_path / "curated")

    assert panel.symbols == ("AAA", "DEAD") and panel.kinds == ("stock", "stock")
    np.testing.assert_allclose(panel.close[:, 0], [50.0, 51.0, 52.0, 53.0])
    np.testing.assert_allclose(panel.high[:, 0], [50.5, 51.5, 53.0, 54.0])
    np.testing.assert_allclose(panel.volume[:, 0], [2000.0, 2000.0, 1000.0, 1000.0])
    assert panel.raw_close is not None
    np.testing.assert_allclose(panel.raw_close[:, 0], [100.0, 102.0, 52.0, 53.0])
    np.testing.assert_array_equal(np.isnan(panel.close[:, 1]), [False, False, True, True])

    assert loaded == manifest
    assert manifest["sessions"] == 4 and manifest["symbols"] == 2 and manifest["bars"] == 6
    assert manifest["splits_applied"] == 1
    assert manifest["histories_cut_at_year_end"] == {"2018": 1}
    assert manifest["coverage"] is None  # the synthetic source has no raw files to compare
    assert len(manifest["source_sha256"]) == 64


def test_reimport_replaces_the_snapshot(tmp_path: Path) -> None:
    src = write_source(tmp_path / "src")
    first = import_trade_researcher(src, tmp_path / "curated")
    write_source(src, symbols=np.array(["AAA", "GONE"]))
    second = import_trade_researcher(src, tmp_path / "curated")
    assert load_universe(tmp_path / "curated")[0].symbols == ("AAA", "GONE")
    assert first["source_sha256"] != second["source_sha256"]


def test_a_bar_with_high_below_low_fails_the_import(tmp_path: Path) -> None:
    bad_high = np.array([[90.0, 8.0], [103.0, 8.5], [53.0, NAN], [54.0, NAN]], dtype=np.float32)
    src = write_source(tmp_path / "src", high=bad_high)
    with pytest.raises(UniverseImportError, match="high below low"):
        import_trade_researcher(src, tmp_path / "curated")
    assert not (tmp_path / "curated" / "universe").exists()


def test_missing_source_and_missing_snapshot_say_so(tmp_path: Path) -> None:
    with pytest.raises(UniverseImportError, match="does not exist"):
        import_trade_researcher(tmp_path / "nowhere", tmp_path / "curated")
    with pytest.raises(UniverseImportError, match="rizq ingest universe"):
        load_universe(tmp_path / "curated")


def test_untraded_bars_are_not_bars(tmp_path: Path) -> None:
    """Alpaca pads a dead company with flat zero-volume bars to the end of the year.
    DEAD's last trade is 2018-12-31; the two 2019 bars are padding."""
    close = np.array([[100.0, 7.0], [102.0, 7.5], [52.0, 7.5], [53.0, 7.5]], dtype=np.float32)
    volume = np.array([[1000, 1000], [1000, 1000], [1000, 0], [1000, 0]], dtype=np.float32)
    src = write_source(
        tmp_path / "src",
        open=close.copy(),
        high=close + 1,
        low=close - 1,
        close=close,
        volume=volume,
    )
    manifest = import_trade_researcher(src, tmp_path / "curated")
    panel, _ = load_universe(tmp_path / "curated")
    assert manifest["zero_volume_bars_dropped"] == 2 and manifest["bars"] == 6
    assert panel.raw_close is not None
    for a in (panel.open, panel.high, panel.low, panel.close, panel.volume, panel.raw_close):
        np.testing.assert_array_equal(np.isnan(a[:, 1]), [False, False, True, True])
    assert manifest["histories_cut_at_year_end"] == {"2018": 1}


def test_a_reverse_split_scales_earlier_prices_up(tmp_path: Path) -> None:
    # 1-for-10 on the third session: new shares per old = 0.1
    close = np.array([[2.0, 7.0], [2.5, 7.5], [24.0, NAN], [23.0, NAN]], dtype=np.float32)
    split = np.array([[1, 1], [1, 1], [0.1, 1], [1, 1]], dtype=np.float32)
    src = write_source(
        tmp_path / "src",
        open=close.copy(),
        high=close + 1,
        low=close - 1,
        close=close,
        split=split,
    )
    import_trade_researcher(src, tmp_path / "curated")
    panel, _ = load_universe(tmp_path / "curated")
    np.testing.assert_allclose(panel.close[:, 0], [20.0, 25.0, 24.0, 23.0], rtol=1e-6)
    np.testing.assert_allclose(panel.volume[:, 0], [100.0, 100.0, 1000.0, 1000.0], rtol=1e-6)
    assert panel.raw_close is not None
    np.testing.assert_allclose(panel.raw_close[:, 0], [2.0, 2.5, 24.0, 23.0])
