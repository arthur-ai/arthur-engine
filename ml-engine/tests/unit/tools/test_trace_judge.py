import logging
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any
from unittest.mock import Mock, patch

import pandas as pd
import pytest
import requests
from arthur_client.api_bindings import (
    AvailableDataset,
    ConnectorCheckResult,
    ConnectorSpec,
    ConnectorType,
    DataResultFilter,
    Dataset,
    DatasetConnector,
    DatasetKind,
    DatasetLocator,
    DatasetLocatorField,
    DatasetSchema,
    PutAvailableDatasets,
)
from arthur_common.aggregations.functions.agentic_aggregations import (
    AgenticAnnotationCountAggregation,
)
from arthur_common.models.connectors import (
    GOOGLE_CLOUD_TRACE_AGENT_NAME_FIELD,
    SHIELD_DATASET_TASK_ID_FIELD,
    ConnectorPaginationOptions,
)
from arthur_common.models.enums import ModelProblemType
from arthur_common.models.metrics import DatasetReference
from arthur_common.models.schema_definitions import AGENTIC_TRACE_SCHEMA
from arthur_common.tools.functions import uuid_to_base26
from arthur_common.tools.trace_builder import ProviderSpan, TraceBuilder
from google.cloud import trace_v1

from connectors.connector import Connector
from connectors.google_cloud_trace_connector import GoogleCloudTraceConnector
from connectors.shield_connector import EngineInternalConnector, ShieldBaseConnector
from dataset_loader import DatasetLoader
from tools.trace_judge import TraceJudge

logger = logging.getLogger("job_logger")

START = datetime(2026, 12, 1, 12, tzinfo=timezone.utc)
END = START + timedelta(hours=1)
TASK_ID = "task-1"
ENGINE_CONNECTOR_ID = "engine-connector"
TRACES_CONNECTOR_ID = "traces-connector"


class OtherProviderConnector(Connector):
    """A second trace provider: it connects and returns trace rows, nothing more."""

    provider_project_field = "other_provider_project"

    def __init__(self, connector_config: ConnectorSpec, logger: logging.Logger):
        self.trace_builder = TraceBuilder()

    def read(
        self,
        dataset: Dataset | AvailableDataset,
        start_time: datetime,
        end_time: datetime,
        filters: list[DataResultFilter] | None = None,
        pagination_options: ConnectorPaginationOptions | None = None,
    ) -> list[dict[str, Any]] | pd.DataFrame:
        return self.trace_builder.build_trace_rows(
            [
                ProviderSpan(
                    trace_id=trace_id,
                    span_id="0000000000000001",
                    parent_span_id=None,
                    name="invoke_agent returns_desk",
                    start_time=START,
                    end_time=START + timedelta(seconds=2),
                    status_code="Unset",
                    attributes={
                        "gen_ai.operation.name": "invoke_agent",
                        "gen_ai.agent.name": "returns_desk",
                    },
                )
                for trace_id in ("trace-a", "trace-b", "trace-c")
            ],
        )

    def test_connection(self) -> ConnectorCheckResult:
        raise NotImplementedError

    def list_datasets(self) -> PutAvailableDatasets:
        raise NotImplementedError

    def extract_image(self, image_uri: str) -> str:
        return image_uri


def make_dataset(
    connector_id: str,
    locator_key: str,
    locator_value: str,
    kind: DatasetKind,
) -> Dataset:
    return Dataset(
        created_at=START,
        updated_at=START,
        id=str(uuid.uuid4()),
        name="returns desk",
        dataset_locator=DatasetLocator(
            fields=[DatasetLocatorField(key=locator_key, value=locator_value)],
        ),
        dataset_schema=DatasetSchema.from_json(
            AGENTIC_TRACE_SCHEMA().model_dump_json(),
        ),
        data_plane_id=str(uuid.uuid4()),
        connector=DatasetConnector(
            id=connector_id,
            name=connector_id,
            connector_type=ConnectorType.SHIELD,
        ),
        project_id=str(uuid.uuid4()),
        kind=kind,
        model_problem_type=(
            ModelProblemType.AGENTIC_TRACE
            if kind == DatasetKind.TRACES
            else ModelProblemType.ARTHUR_SHIELD
        ),
    )


def fake_engine(
    method: str,
    path: str,
    body: dict[str, Any],
    timeout: tuple[float, float],
) -> dict[str, Any]:
    """The judge_traces route: one passed verdict per trace."""
    assert path == f"/api/v1/tasks/{TASK_ID}/continuous_evals/judge_traces"
    now = datetime.now(timezone.utc).isoformat()
    return {
        "traces": [
            {
                "trace_id": trace["trace_id"],
                "annotations": [
                    {
                        "id": str(uuid.uuid4()),
                        "annotation_type": "continuous_eval",
                        "trace_id": trace["trace_id"],
                        "continuous_eval_id": str(uuid.uuid4()),
                        "continuous_eval_name": "answer quality",
                        "eval_type": "llm_eval",
                        "eval_name": "answer_quality",
                        "eval_version": 1,
                        "annotation_score": 1,
                        "annotation_description": "Good.",
                        "run_status": "passed",
                        "cost": 0.002,
                        "created_at": now,
                        "updated_at": now,
                    },
                ],
            }
            for trace in body["traces"]
        ],
        "continuous_eval_count": 1,
        "judged_count": len(body["traces"]),
        "reused_count": 0,
        "left_count": 0,
        "failed_count": 0,
    }


def make_model(
    traces_connector: Connector,
    engine: Mock,
) -> tuple[Dataset, Dataset, Mock]:
    """A model's traces and guardrails datasets, and a connector constructor that
    returns their connectors."""
    traces_dataset = make_dataset(
        TRACES_CONNECTOR_ID,
        GOOGLE_CLOUD_TRACE_AGENT_NAME_FIELD,
        "returns_desk",
        DatasetKind.TRACES,
    )
    guardrails_dataset = make_dataset(
        ENGINE_CONNECTOR_ID,
        SHIELD_DATASET_TASK_ID_FIELD,
        TASK_ID,
        DatasetKind.GUARDRAILS,
    )
    connectors = {TRACES_CONNECTOR_ID: traces_connector, ENGINE_CONNECTOR_ID: engine}
    connector_constructor = Mock()
    connector_constructor.get_connector_from_spec.side_effect = connectors.__getitem__
    return traces_dataset, guardrails_dataset, connector_constructor


def load_traces(
    traces_connector: Connector,
    engine: Mock,
) -> tuple[Any, Dataset]:
    """Loads the model's traces dataset the way the metrics job does."""
    traces_dataset, guardrails_dataset, connector_constructor = make_model(
        traces_connector,
        engine,
    )
    datasets_client = Mock()
    datasets_client.get_dataset.return_value = traces_dataset

    loader = DatasetLoader(
        connector_constructor,
        datasets_client,
        logger,
        trace_judge=TraceJudge(
            connector_constructor,
            [traces_dataset, guardrails_dataset],
            logger,
        ),
    )
    conn, failed = loader.load_datasets([traces_dataset.id], START, END)
    assert failed == set()
    return conn, traces_dataset


def annotation_count(conn: Any, dataset: Dataset) -> float:
    metrics = AgenticAnnotationCountAggregation().aggregate(
        conn,
        DatasetReference(
            dataset_name=dataset.name,
            dataset_table_name=uuid_to_base26(dataset.id),
            dataset_id=uuid.UUID(dataset.id),
        ),
    )
    return sum(
        point.value
        for metric in metrics
        for series in metric.numeric_series
        for point in series.values
    )


def make_engine(**kwargs: Any) -> Mock:
    engine = Mock(spec=ShieldBaseConnector)
    engine.genai_json.configure_mock(**kwargs)
    return engine


def test_google_cloud_trace_rows_get_annotations_the_aggregation_counts():
    with (
        patch(
            "connectors.google_cloud_trace_connector.trace_v1.TraceServiceClient",
        ) as client_class,
        patch(
            "connectors.connector_credentials.load_credentials_from_dict",
            return_value=(Mock(), "my-project"),
        ),
        patch("connectors.gcp_trace_content.with_scopes_if_required"),
    ):
        client_class.return_value.list_traces.return_value = iter(
            [
                trace_v1.Trace(
                    trace_id=trace_id,
                    spans=[
                        trace_v1.TraceSpan(
                            span_id=1001,
                            name="invoke_agent returns_desk",
                            start_time=START,
                            end_time=START + timedelta(seconds=3),
                            labels={"gen_ai.agent.name": "returns_desk"},
                        ),
                    ],
                )
                for trace_id in ("trace-1", "trace-2")
            ],
        )
        connector_config = Mock()
        connector_config.fields = [
            Mock(key="project_id", value="my-project"),
            Mock(key="credentials", value='{"type": "service_account"}'),
        ]
        google = GoogleCloudTraceConnector(connector_config, logger)
        engine = make_engine(side_effect=fake_engine)

        conn, dataset = load_traces(google, engine)

    assert engine.genai_json.call_count == 1
    assert annotation_count(conn, dataset) == 2


def test_any_trace_provider_gets_the_same_annotations_with_no_extra_code():
    engine = make_engine(side_effect=fake_engine)

    conn, dataset = load_traces(OtherProviderConnector(Mock(), logger), engine)

    assert engine.genai_json.call_count == 1
    assert annotation_count(conn, dataset) == 3


def test_traces_stored_in_the_engine_make_no_call():
    engine_internal = Mock(spec=EngineInternalConnector)
    engine_internal.provider_project_field = (
        EngineInternalConnector.provider_project_field
    )
    engine_internal.read_with_total_count.return_value = Mock(
        rows=OtherProviderConnector(Mock(), logger).read(Mock(), START, END),
        total_count=3,
    )
    engine = make_engine(side_effect=fake_engine)

    conn, dataset = load_traces(engine_internal, engine)

    engine.genai_json.assert_not_called()
    assert annotation_count(conn, dataset) == 0


def test_task_without_enabled_evals_makes_one_call():
    engine = make_engine(
        return_value={
            "traces": [],
            "continuous_eval_count": 0,
            "judged_count": 0,
            "reused_count": 0,
            "left_count": 0,
            "failed_count": 0,
        },
    )
    provider = OtherProviderConnector(Mock(), logger)

    with patch("tools.trace_judge.TRACE_JUDGE_BATCH_SIZE", 1):
        conn, dataset = load_traces(provider, engine)

    assert engine.genai_json.call_count == 1
    assert annotation_count(conn, dataset) == 0


def test_engine_error_leaves_the_rows_unjudged_and_the_load_succeeding():
    engine = make_engine(side_effect=requests.HTTPError("503 Server Error"))

    conn, dataset = load_traces(OtherProviderConnector(Mock(), logger), engine)

    assert engine.genai_json.call_count == 1
    assert annotation_count(conn, dataset) == 0


def test_run_budget_is_passed_down_and_spent():
    engine = make_engine(side_effect=fake_engine)

    with (
        patch("tools.trace_judge.TRACE_JUDGE_BATCH_SIZE", 2),
        patch("tools.trace_judge.Config.trace_judge_calls_per_run", return_value=5),
    ):
        load_traces(OtherProviderConnector(Mock(), logger), engine)

    budgets = [
        call.kwargs["body"]["max_judge_calls"]
        for call in engine.genai_json.call_args_list
    ]
    assert budgets == [5, 3]


def test_nothing_to_judge_looks_up_nothing():
    connector_constructor = Mock()
    judge = TraceJudge(connector_constructor, [], logger)

    judge.annotate(Mock(spec=Dataset), [])

    connector_constructor.get_connector_from_spec.assert_not_called()


def test_trace_provider_returning_a_table_is_logged_and_not_judged(
    caplog: pytest.LogCaptureFixture,
):
    connector_constructor = Mock()
    connector_constructor.get_connector_from_spec.return_value = (
        OtherProviderConnector(Mock(), logger)
    )
    judge = TraceJudge(connector_constructor, [], logger)

    with caplog.at_level(logging.WARNING, logger="job_logger"):
        judge.annotate(
            Mock(spec=Dataset, id="traces", connector=Mock(id="provider")),
            pd.DataFrame([{"trace_id": "a"}]),
        )

    assert "returned a table" in caplog.text


def test_failed_request_keeps_its_allowance_spent():
    """The engine may have made judge calls before the request failed, so the
    allowance sent with it stays spent for the rest of the run."""
    engine = make_engine(side_effect=requests.ReadTimeout("read timed out"))
    provider = OtherProviderConnector(Mock(), logger)
    traces_dataset, guardrails_dataset, connector_constructor = make_model(
        provider,
        engine,
    )
    rows = provider.read(traces_dataset, START, END)

    with patch("tools.trace_judge.Config.trace_judge_calls_per_run", return_value=5):
        judge = TraceJudge(
            connector_constructor,
            [traces_dataset, guardrails_dataset],
            logger,
        )
        judge.annotate(traces_dataset, rows)
        judge.annotate(traces_dataset, rows)

    budgets = [
        call.kwargs["body"]["max_judge_calls"]
        for call in engine.genai_json.call_args_list
    ]
    assert budgets == [5, 0]


def test_unused_allowance_is_given_back_when_no_eval_is_enabled():
    engine = make_engine(
        return_value={
            "traces": [],
            "continuous_eval_count": 0,
            "judged_count": 0,
            "reused_count": 0,
            "left_count": 0,
            "failed_count": 0,
        },
    )
    provider = OtherProviderConnector(Mock(), logger)
    traces_dataset, guardrails_dataset, connector_constructor = make_model(
        provider,
        engine,
    )

    with patch("tools.trace_judge.Config.trace_judge_calls_per_run", return_value=5):
        judge = TraceJudge(
            connector_constructor,
            [traces_dataset, guardrails_dataset],
            logger,
        )
        judge.annotate(traces_dataset, provider.read(traces_dataset, START, END))

    assert judge.calls_left == 5


def test_traces_left_unjudged_are_logged_as_a_warning(
    caplog: pytest.LogCaptureFixture,
):
    def engine_leaving_all(
        method: str,
        path: str,
        body: dict[str, Any],
        timeout: tuple[float, float],
    ) -> dict[str, Any]:
        return {
            "traces": [
                {"trace_id": trace["trace_id"], "annotations": []}
                for trace in body["traces"]
            ],
            "continuous_eval_count": 1,
            "judged_count": 0,
            "reused_count": 0,
            "left_count": len(body["traces"]),
            "failed_count": 0,
        }

    engine = make_engine(side_effect=engine_leaving_all)

    with caplog.at_level(logging.WARNING, logger="job_logger"):
        load_traces(OtherProviderConnector(Mock(), logger), engine)

    warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert any("3 judge calls were left" in message for message in warnings)
