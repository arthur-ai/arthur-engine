import pytest

from job_executors import onboarding_tool_labels


@pytest.fixture(autouse=True)
def _no_shared_label_cache(monkeypatch: pytest.MonkeyPatch) -> None:
    """Tool labels are cached across jobs; tests start with none, and write no file."""
    monkeypatch.setenv(onboarding_tool_labels.LABEL_CACHE_ENV, "")
    onboarding_tool_labels._MEMORY.clear()
