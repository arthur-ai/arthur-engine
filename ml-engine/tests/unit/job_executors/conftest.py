import pytest


@pytest.fixture(autouse=True)
def _no_retry_backoff(monkeypatch: pytest.MonkeyPatch) -> None:
    """A required prompt call that fails is retried after a backoff; tests do not wait."""
    monkeypatch.setattr(
        "job_executors.onboarding_engine_client.FIRST_BACKOFF_SECONDS", 0.0
    )
