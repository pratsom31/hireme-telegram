import pytest


@pytest.fixture(autouse=True)
def _isolate_sources(monkeypatch):
    """Settings from one test must not leak into the next."""
    from bots.hireme import sources as _sources
    monkeypatch.setattr(_sources, "override", None)
    monkeypatch.setattr(_sources, "throttle_store", None)
    monkeypatch.setenv("HIREME_TRIAGE_MODEL", "off")      # two-stage scoring is tested on purpose, not by accident


@pytest.fixture(autouse=True)
def _no_real_secrets(monkeypatch):
    """Tests never read a real .env or Telegram settings."""
    from core import config as _cfg
    monkeypatch.setattr(_cfg, "load_dotenv", lambda *a, **k: None)
    for name in ("HIREME_BOT_TOKEN", "TELEGRAM_BOT_TOKEN", "HIREME_CHAT_ID", "TELEGRAM_CHAT_ID", "GITHUB_ACTIONS"):
        monkeypatch.delenv(name, raising=False)
