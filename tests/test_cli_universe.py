from __future__ import annotations

import argparse

import pytest

from rizq import cli


def test_a_universe_backtest_into_the_holdout_years_is_refused(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def no_data(*_: object) -> None:
        raise AssertionError("the universe must not be loaded for a refused run")

    monkeypatch.setattr(cli, "get_settings", lambda: argparse.Namespace(log_level="INFO"))
    monkeypatch.setattr(cli, "setup_logging", lambda _: None)
    monkeypatch.setattr(cli, "load_universe", no_data)
    args = argparse.Namespace(
        signal="donchian_breakout_broad",
        start="2019-01-01",
        end="2024-01-02",
        include_holdout=False,
        resolve_entry_day=False,
    )
    assert cli.cmd_backtest_universe(args) == 2
    assert "holdout" in capsys.readouterr().out
