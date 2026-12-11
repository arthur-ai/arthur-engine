from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from arthur_client.api_bindings import DatasetKind
from arthur_common.models.connectors import SHIELD_DATASET_TASK_ID_FIELD

from ml_engine.job_executors.task_management_job_executors import (
    _TaskDatasetAndModelCreator,
)


def test_task_datasets_are_created_with_their_kind():
    datasets_client = MagicMock()
    datasets_client.post_connector_dataset.side_effect = [
        SimpleNamespace(id="traces-id", name="my task - traces", project_id="p"),
        SimpleNamespace(
            id="guardrails-id", name="my task - guardrails", project_id="p"
        ),
    ]
    conn = MagicMock()
    conn.connector_config.id = "connector-id"
    creator = _TaskDatasetAndModelCreator(
        task=SimpleNamespace(id="task-id", name="my task"),
        onboarding_identifier=None,
        conn=conn,
        datasets_client=datasets_client,
        models_client=MagicMock(),
        tasks_client=MagicMock(),
        logger=MagicMock(),
    )

    with patch.object(creator, "_create_task_validation_key"):
        creator.create()

    posted = [
        call.kwargs["post_dataset"]
        for call in datasets_client.post_connector_dataset.call_args_list
    ]
    assert [(d.name, d.kind) for d in posted] == [
        ("my task - traces", DatasetKind.TRACES),
        ("my task - guardrails", DatasetKind.GUARDRAILS),
    ]
    # Scope derives the deprecated model_problem_type from kind.
    assert all(d.model_problem_type is None for d in posted)
    assert all(
        d.dataset_locator.fields[0].key == SHIELD_DATASET_TASK_ID_FIELD
        and d.dataset_locator.fields[0].value == "task-id"
        for d in posted
    )
