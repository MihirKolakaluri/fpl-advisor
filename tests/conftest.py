import pytest

from agents import run_weekly


@pytest.fixture(autouse=True)
def alerts(monkeypatch):
    """Collects (title, message) instead of showing real Mac notifications during tests."""
    sent = []
    monkeypatch.setattr(run_weekly, "notify", lambda title, message: sent.append((title, message)))
    return sent
