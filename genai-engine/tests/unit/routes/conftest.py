import random
import uuid
from concurrent.futures import Future
from contextlib import contextmanager
from typing import Callable, Generator
from unittest.mock import MagicMock, patch

import pytest
from arthur_common.models.response_schemas import TaskResponse

from db_models.onboarding_models import DatabaseOnboardingSubmission
from src.schemas.agentic_prompt_schemas import AgenticPrompt
from src.schemas.request_schemas import (
    CreateAgenticPromptRequest,
    LLMPromptRequestConfigSettings,
)
from tests.clients.base_test_client import (
    GenaiEngineTestClientBase,
    override_get_db_session,
)
from tests.clients.unit_test_client import get_genai_engine_test_client


@pytest.fixture
def tracked_onboarding_submissions() -> Generator[list[uuid.UUID], None, None]:
    submission_ids: list[uuid.UUID] = []
    yield submission_ids

    db_session = override_get_db_session()
    try:
        for submission_id in submission_ids:
            db_session.query(DatabaseOnboardingSubmission).filter(
                DatabaseOnboardingSubmission.id == submission_id,
            ).delete()
        db_session.commit()
    finally:
        db_session.close()


@pytest.fixture(scope="module", autouse=True)
def client() -> Generator[GenaiEngineTestClientBase, None, None]:
    yield get_genai_engine_test_client()


@pytest.fixture
def role_api_key_headers(
    client: GenaiEngineTestClientBase,
) -> Generator[Callable[[str], dict[str, str]], None, None]:
    """Authorization headers for a new API key holding one role; the keys are deactivated afterwards."""
    created_keys = []

    def _create(role: str) -> dict[str, str]:
        status_code, api_key = client.create_api_key(
            description=f"{role} test key",
            roles=[role],
        )
        assert status_code == 200
        created_keys.append(api_key)
        return {"Authorization": f"Bearer {api_key.key}"}

    yield _create

    for api_key in created_keys:
        client.deactivate_api_key(api_key)


@pytest.fixture
def create_agentic_task(
    client: GenaiEngineTestClientBase,
) -> Generator[TaskResponse, None, None]:
    status_code, task = client.create_task(
        name=f"agentic_task_{random.random()}",
        is_agentic=True,
    )
    assert status_code == 200
    yield task
    client.delete_task(task.id)


@pytest.fixture
def create_agentic_prompt(
    client: GenaiEngineTestClientBase,
    create_agentic_task: TaskResponse,
) -> Generator[AgenticPrompt, None, None]:
    prompt_name = "test_prompt"
    prompt_data = CreateAgenticPromptRequest(
        messages=[{"role": "user", "content": "Hello, world!"}],
        model_name="gpt-4",
        model_provider="openai",
        config=LLMPromptRequestConfigSettings(
            temperature=0.7,
            max_tokens=100,
        ),
    )
    _, agentic_prompt = client.create_agentic_prompt(
        task_id=create_agentic_task.id,
        prompt_name=prompt_name,
        prompt_data=prompt_data,
    )
    yield agentic_prompt


def setup_db_session_context_mock(mock_db_session_context: MagicMock) -> None:
    """
    Helper function to set up the db_session_context mock for background thread execution.

    This ensures all background threads use the same test database engine by replicating
    the behavior of db_session_context but using override_get_db_session.

    Args:
        mock_db_session_context: The mock object for services.experiment_executor.db_session_context
    """

    def mock_get_db_session_generator():
        """Generator that yields a test database session, matching get_db_session() behavior"""
        session = override_get_db_session()
        try:
            yield session
        finally:
            session.close()

    @contextmanager
    def mock_db_session_context_func():
        """Context manager that uses override_get_db_session for background threads"""
        # Replicate the exact behavior of db_session_context
        session_gen = mock_get_db_session_generator()
        session = next(session_gen)
        try:
            yield session
        finally:
            try:
                next(session_gen)  # This will raise StopIteration and close the session
            except StopIteration:
                pass

    # db_session_context is a context manager function, so when called it should return a context manager
    # Use side_effect to return a new context manager each time it's called
    mock_db_session_context.side_effect = lambda: mock_db_session_context_func()


class _InlineExecutor:
    """A ThreadPoolExecutor stand-in that runs each submitted call on the calling thread.

    The unit-test database is a single in-memory SQLite connection shared by every
    session (StaticPool with check_same_thread=False), so the experiment executors'
    worker threads and their progress-tracking loop would otherwise interleave
    transactions on that one connection. The resulting sqlite errors are swallowed by
    the executors' own except blocks, which leaves the experiment RUNNING with no
    progress and the test polling until it times out.
    """

    def __init__(self, max_workers: int | None = None, *args, **kwargs) -> None:
        pass

    def __enter__(self) -> "_InlineExecutor":
        return self

    def __exit__(self, *exc_info) -> None:
        pass

    def submit(self, fn, /, *args, **kwargs) -> Future:
        future: Future = Future()
        try:
            future.set_result(fn(*args, **kwargs))
        except BaseException as e:  # as_completed() re-raises it from future.result()
            future.set_exception(e)
        return future

    def shutdown(self, wait: bool = True, *, cancel_futures: bool = False) -> None:
        pass


@pytest.fixture(autouse=True)
def run_experiment_test_cases_inline() -> Generator[None, None, None]:
    """Keep experiment execution on one thread so it cannot race on the shared test DB connection."""
    with patch("services.experiment_executor.ThreadPoolExecutor", _InlineExecutor):
        yield
