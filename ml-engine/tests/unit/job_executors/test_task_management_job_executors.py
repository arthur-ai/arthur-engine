from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from arthur_client.api_bindings import DatasetKind
from arthur_common.models.connectors import SHIELD_DATASET_TASK_ID_FIELD
from arthur_common.models.task_job_specs import CreateModelLinkTaskJobSpec, TraceSource

from ml_engine.job_executors import task_management_job_executors
from ml_engine.job_executors.task_management_job_executors import (
    ExistingTaskCreator,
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


def test_linking_a_task_reads_its_traces_from_the_trace_source():
    trace_source = TraceSource(
        connector_id="00000000-0000-0000-0000-000000000001",
        provider_project="shop-prod/us-central1/123",
    )
    job_spec = CreateModelLinkTaskJobSpec(
        task_id="00000000-0000-0000-0000-000000000002",
        connector_id="00000000-0000-0000-0000-000000000003",
        trace_source=trace_source,
    )
    creator = ExistingTaskCreator(
        conn=MagicMock(),
        job_spec=job_spec,
        datasets_client=MagicMock(),
        models_client=MagicMock(),
        tasks_client=MagicMock(),
        logger=MagicMock(),
        provider_project_field="agent_name",
    )

    with patch.object(
        task_management_job_executors, "_TaskDatasetAndModelCreator"
    ) as dataset_creator:
        dataset_creator.return_value.create.return_value = (MagicMock(), [])
        creator.link()

    assert dataset_creator.call_args.kwargs["trace_source"] == trace_source
    assert dataset_creator.call_args.kwargs["provider_project_field"] == "agent_name"


def test_a_trace_provider_traces_dataset_also_names_its_task():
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
        trace_source=TraceSource(
            connector_id="00000000-0000-0000-0000-000000000001",
            provider_project="order_helper",
        ),
        provider_project_field="agent_name",
    )

    with patch.object(creator, "_create_task_validation_key"):
        creator.create()

    traces_call = datasets_client.post_connector_dataset.call_args_list[0]
    assert traces_call.kwargs["connector_id"] == "00000000-0000-0000-0000-000000000001"
    assert [
        (f.key, f.value)
        for f in traces_call.kwargs["post_dataset"].dataset_locator.fields
    ] == [("agent_name", "order_helper"), (SHIELD_DATASET_TASK_ID_FIELD, "task-id")]
