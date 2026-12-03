from __future__ import annotations

import pytest

from rizq.config import get_settings

PAPER_ENV = {
    "ALPACA_PAPER_API_KEY": "PKTESTKEY",
    "ALPACA_PAPER_SECRET_KEY": "secret",
    "ALPACA_PAPER_BASE_URL": "https://paper-api.alpaca.markets",
    "RIZQ_MODE": "paper",
}


@pytest.fixture
def env(monkeypatch: pytest.MonkeyPatch) -> pytest.MonkeyPatch:
    for key, value in PAPER_ENV.items():
        monkeypatch.setenv(key, value)
    get_settings.cache_clear()
    yield monkeypatch
    get_settings.cache_clear()


def test_paper_settings_load(env: pytest.MonkeyPatch) -> None:
    assert get_settings().rizq_mode == "paper"


def test_live_mode_is_refused(env: pytest.MonkeyPatch) -> None:
    env.setenv("RIZQ_MODE", "live")
    with pytest.raises(ValueError, match="must be 'paper'"):
        get_settings()


def test_live_base_url_is_refused(env: pytest.MonkeyPatch) -> None:
    env.setenv("ALPACA_PAPER_BASE_URL", "https://api.alpaca.markets")
    with pytest.raises(ValueError, match="paper endpoint"):
        get_settings()


def test_live_key_is_refused_without_echoing_it(env: pytest.MonkeyPatch) -> None:
    env.setenv("ALPACA_PAPER_API_KEY", "AKLIVEKEY123")
    with pytest.raises(ValueError, match="not a paper key") as exc:
        get_settings()
    assert "AKLIVEKEY123" not in str(exc.value)
