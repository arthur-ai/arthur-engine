"""The task state a job uploads is a complete snapshot of the task, or it is not
uploaded: the upload replaces the saved transforms, continuous evals and evals, so a
part that could not be read would be saved as a part the task does not have."""

import logging
import uuid
from collections.abc import Callable, Iterator
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from arthur_common.models.task_job_specs import (
    FetchModelTaskJobSpec,
    UpdateModelTaskRulesJobSpec,
)

from job_executors import task_management_job_executors
from job_executors.task_management_job_executors import (
    CreateTaskJobExecutor,
    FetchTaskJobExecutor,
    LinkTaskJobExecutor,
    RuleConflictException,
    TaskManagementJobExecutor,
    UpdateTaskJobExecutor,
)
from tests.unit.job_executors.test_task_rules_idempotent import (
    FakeEngine,
    _keywords,
    _names,
    _rule_response,
)

TASK = "task-1"
PAGE = task_management_job_executors.STATE_PAGE_SIZE
PARTS = ["transforms", "continuous_evals", "evals"]
Break = Callable[[MagicMock], None]


@pytest.fixture(autouse=True)
def platform_request() -> Iterator[MagicMock]:
    """The request the Platform is sent, with the lists it was built from."""
    with (
        patch.object(task_management_job_executors, "PutTaskStateCacheRequest") as put,
        patch.object(task_management_job_executors, "ScopeClientTypeConverter"),
    ):
        yield put


def _engine(
    transforms: int = 0, continuous_evals: int = 0, evals: int = 0
) -> MagicMock:
    """A GenAI Engine connector for a task with this many of each part."""
    items = {
        "transforms": [f"transform {n}" for n in range(transforms)],
        "continuous_evals": [f"continuous eval {n}" for n in range(continuous_evals)],
        "evals": [MagicMock() for _ in range(evals)],
    }
    for n, metadata in enumerate(items["evals"]):
        metadata.name = f"eval {n}"

    def page_of(part: str) -> Callable[..., list[Any]]:
        def read(task_id: str, page: int, page_size: int) -> list[Any]:
            return items[part][page * page_size : (page + 1) * page_size]

        return read

    connector = MagicMock()
    connector.read_transforms.side_effect = page_of("transforms")
    connector.read_continuous_evals.side_effect = page_of("continuous_evals")
    connector.read_llm_evals.side_effect = lambda **kwargs: MagicMock(
        llm_metadata=page_of("evals")(**kwargs),
    )
    connector.read_llm_eval_latest_version.side_effect = (
        lambda task_id, eval_name: f"{eval_name} latest"
    )
    return connector


def _reader(connector: MagicMock, part: str) -> MagicMock:
    return {  # type: ignore[no-any-return]
        "transforms": connector.read_transforms,
        "continuous_evals": connector.read_continuous_evals,
        "evals": connector.read_llm_evals,
    }[part]


def _fail_from_page(connector: MagicMock, part: str, first_failing: int) -> None:
    reader = _reader(connector, part)
    read = reader.side_effect

    def failing(task_id: str, page: int, page_size: int) -> Any:
        if page >= first_failing:
            raise RuntimeError("engine unavailable")
        return read(task_id=task_id, page=page, page_size=page_size)

    reader.side_effect = failing


def _fail_one_eval_version(connector: MagicMock) -> None:
    def latest(task_id: str, eval_name: str) -> str:
        if eval_name == "eval 1":
            raise RuntimeError("engine unavailable")
        return f"{eval_name} latest"

    connector.read_llm_eval_latest_version.side_effect = latest


# Each way a part of the state can be unreadable, on a task that has all three parts.
INCOMPLETE_READS: list[Any] = [
    *[
        pytest.param(
            lambda connector, part=part: _fail_from_page(connector, part, 0),
            id=f"first page of {part}",
        )
        for part in PARTS
    ],
    *[
        pytest.param(
            lambda connector, part=part: _fail_from_page(connector, part, 1),
            id=f"second page of {part}",
        )
        for part in PARTS
    ],
    pytest.param(_fail_one_eval_version, id="latest version of one eval"),
]


def _uploader() -> tuple[TaskManagementJobExecutor, MagicMock]:
    tasks_client = MagicMock()
    job = FetchTaskJobExecutor(
        models_client=MagicMock(),
        datasets_client=MagicMock(),
        tasks_client=tasks_client,
        connector_constructor=MagicMock(),
        logger=logging.getLogger("test"),
    )
    return job, tasks_client


def _full_task() -> MagicMock:
    return _engine(
        transforms=PAGE + 1,
        continuous_evals=PAGE + 1,
        evals=PAGE + 1,
    )


@pytest.mark.parametrize("break_read", INCOMPLETE_READS)
def test_an_incomplete_read_uploads_nothing(
    break_read: Break,
    caplog: pytest.LogCaptureFixture,
) -> None:
    job, tasks_client = _uploader()
    connector = _full_task()
    break_read(connector)

    with caplog.at_level(logging.WARNING):
        uploaded = job.upload_final_task_state("model-1", MagicMock(id=TASK), connector)

    assert uploaded is False
    tasks_client.put_task_state_cache.assert_not_called()
    assert "not uploaded" in caplog.text


@pytest.mark.parametrize("break_read", INCOMPLETE_READS)
def test_an_incomplete_read_raises_and_uploads_nothing_when_strict(
    break_read: Break,
) -> None:
    job, tasks_client = _uploader()
    connector = _full_task()
    break_read(connector)

    with pytest.raises(RuntimeError, match="engine unavailable"):
        job.upload_final_task_state(
            "model-1",
            MagicMock(id=TASK),
            connector,
            strict=True,
        )

    tasks_client.put_task_state_cache.assert_not_called()


@pytest.mark.parametrize("strict", [False, True])
def test_a_task_with_no_evals_or_transforms_uploads_empty_lists(
    strict: bool,
    platform_request: MagicMock,
) -> None:
    job, tasks_client = _uploader()

    uploaded = job.upload_final_task_state(
        "model-1",
        MagicMock(id=TASK),
        _engine(),
        strict=strict,
    )

    assert uploaded is True
    tasks_client.put_task_state_cache.assert_called_once()
    sent = platform_request.call_args.kwargs
    assert (sent["transforms"], sent["continuous_evals"], sent["evals"]) == ([], [], [])


def test_the_next_complete_read_uploads_every_part(
    platform_request: MagicMock,
) -> None:
    job, tasks_client = _uploader()
    broken = _full_task()
    _fail_from_page(broken, "continuous_evals", 1)

    job.upload_final_task_state("model-1", MagicMock(id=TASK), broken)
    tasks_client.put_task_state_cache.assert_not_called()

    job.upload_final_task_state("model-1", MagicMock(id=TASK), _full_task())

    tasks_client.put_task_state_cache.assert_called_once()
    sent = platform_request.call_args.kwargs
    assert len(sent["transforms"]) == PAGE + 1
    assert len(sent["continuous_evals"]) == PAGE + 1
    assert len(sent["evals"]) == PAGE + 1


def _job(executor_class: type[Any], connector: Any) -> tuple[Any, MagicMock]:
    tasks_client = MagicMock()
    job = executor_class(
        models_client=MagicMock(),
        datasets_client=MagicMock(),
        tasks_client=tasks_client,
        connector_constructor=MagicMock(),
        logger=logging.getLogger("test"),
    )
    job.retrieve_task_management_resources_from_model_id = MagicMock(
        return_value=(MagicMock(id="model-1"), MagicMock(), connector, TASK),
    )
    job.get_shield_connector_from_connector_id = MagicMock(return_value=connector)
    return job, tasks_client


@pytest.mark.parametrize("break_read", INCOMPLETE_READS)
def test_a_fetch_that_cannot_read_the_whole_task_fails_and_uploads_nothing(
    break_read: Break,
) -> None:
    connector = _full_task()
    break_read(connector)
    job, tasks_client = _job(FetchTaskJobExecutor, connector)

    with pytest.raises(RuntimeError, match="engine unavailable"):
        job.execute(FetchModelTaskJobSpec(scope_model_id=uuid.uuid4()))

    tasks_client.put_task_state_cache.assert_not_called()


def test_a_fetch_of_a_task_with_nothing_on_it_uploads_empty_lists(
    platform_request: MagicMock,
) -> None:
    job, tasks_client = _job(FetchTaskJobExecutor, _engine())

    job.execute(FetchModelTaskJobSpec(scope_model_id=uuid.uuid4()))

    tasks_client.put_task_state_cache.assert_called_once()
    assert platform_request.call_args.kwargs["transforms"] == []


def _unreadable_evals(engine: FakeEngine) -> FakeEngine:
    """The rules engine of the rule tests, whose eval state cannot be read."""
    state = _full_task()
    _fail_from_page(state, "transforms", 0)
    engine.read_transforms = state.read_transforms  # type: ignore[attr-defined]
    engine.read_continuous_evals = state.read_continuous_evals  # type: ignore[attr-defined]
    engine.read_llm_evals = state.read_llm_evals  # type: ignore[attr-defined]
    engine.read_llm_eval_latest_version = (  # type: ignore[attr-defined]
        state.read_llm_eval_latest_version
    )
    return engine


def test_a_rule_change_that_went_in_succeeds_when_the_state_cannot_be_read() -> None:
    engine = _unreadable_evals(FakeEngine())
    job, tasks_client = _job(UpdateTaskJobExecutor, engine)

    job.execute(
        UpdateModelTaskRulesJobSpec(
            scope_model_id=uuid.uuid4(),
            rules_to_add=[_keywords("Blocked words", "refund")],
        ),
    )

    assert _names(engine) == ["Blocked words"]
    tasks_client.put_task_state_cache.assert_not_called()


def test_a_rule_change_that_went_in_succeeds_when_the_task_cannot_be_read() -> None:
    engine = FakeEngine()
    job, tasks_client = _job(UpdateTaskJobExecutor, engine)
    read_task = engine.read_task
    reads = iter([read_task])

    def read_once(task_id: str) -> Any:
        # the rules are read once to plan the change; the read after it fails
        return next(reads, _raise)(task_id)

    engine.read_task = read_once  # type: ignore[method-assign]

    job.execute(
        UpdateModelTaskRulesJobSpec(
            scope_model_id=uuid.uuid4(),
            rules_to_add=[_keywords("Blocked words", "refund")],
        ),
    )

    assert _names(engine) == ["Blocked words"]
    tasks_client.put_task_state_cache.assert_not_called()


def _raise(task_id: str) -> Any:
    raise RuntimeError("engine unavailable")


def test_a_rule_conflict_is_still_reported_when_the_state_cannot_be_read() -> None:
    engine = _unreadable_evals(
        FakeEngine([_rule_response(_keywords("Blocked words", "refund"))]),
    )
    job, tasks_client = _job(UpdateTaskJobExecutor, engine)

    with pytest.raises(RuleConflictException, match="Blocked words"):
        job.execute(
            UpdateModelTaskRulesJobSpec(
                scope_model_id=uuid.uuid4(),
                rules_to_add=[_keywords("Blocked words", "chargeback")],
            ),
        )

    tasks_client.put_task_state_cache.assert_not_called()


@pytest.mark.parametrize(
    ("executor_class", "creator", "made"),
    [
        (CreateTaskJobExecutor, "TaskCreator", "create"),
        (LinkTaskJobExecutor, "ExistingTaskCreator", "link"),
    ],
)
def test_a_task_that_was_made_or_linked_succeeds_when_the_state_cannot_be_read(
    executor_class: type[Any],
    creator: str,
    made: str,
) -> None:
    connector = _full_task()
    _fail_from_page(connector, "transforms", 0)
    job, tasks_client = _job(executor_class, connector)

    with patch.object(task_management_job_executors, creator) as creator_class:
        getattr(creator_class.return_value, made).return_value = (
            MagicMock(id="model-1"),
            [],
            MagicMock(id=TASK),
        )
        job.execute(MagicMock(trace_source=None))

    getattr(creator_class.return_value, made).assert_called_once()
    tasks_client.put_task_state_cache.assert_not_called()
