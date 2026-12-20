import json
import logging
from datetime import date, datetime, timezone
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock
from uuid import uuid4

import numpy as np
import pandas as pd
import pytest
from arthur_client.api_bindings import (
    AvailableDataset,
    DatasetKind,
    DatasetLocator,
    DatasetLocatorField,
    FetchDataJobSpec,
    PutRetrievedData,
    TraceViewLevel,
)
from arthur_client.api_bindings.exceptions import NotFoundException
from arthur_common.models.schema_definitions import agentic_schema_for_level

from connectors.connector import ConnectorReadResult
from job_executors.fetch_data_executor import FetchDataExecutor


@pytest.mark.parametrize(
    "data, expected_json",
    [
        (
            [
                {"Column1": 1, "Column2": np.inf, "Column3": 5},
                {"Column1": 2, "Column2": -np.inf, "Column3": np.nan},
                {"Column1": np.nan, "Column2": 3, "Column3": np.inf},
                {"Column1": 4, "Column2": 4, "Column3": -np.inf},
                {
                    "Column1": float("nan"),
                    "Column2": float("inf"),
                    "Column3": float("-inf"),
                },
            ],
            '[{"Column1": 1, "Column2": "Infinity", "Column3": 5}, {"Column1": 2, "Column2": "-Infinity", "Column3": "NaN"}, {"Column1": "NaN", "Column2": 3, "Column3": "Infinity"}, {"Column1": 4, "Column2": 4, "Column3": "-Infinity"}, {"Column1": "NaN", "Column2": "Infinity", "Column3": "-Infinity"}]',
        ),
        (
            [
                {
                    "date_col": date(2024, 1, 15),
                    "datetime_col": datetime(2024, 1, 15, 10, 30, 45),
                    "pd_timestamp_col": pd.Timestamp("2024-01-15 10:30:45"),
                },
            ],
            '[{"date_col": "2024-01-15", "datetime_col": "2024-01-15T10:30:45", "pd_timestamp_col": "2024-01-15T10:30:45"}]',
        ),
    ],
)
def test_fetch_data_serialization(
    data: list[dict[str, Any]] | pd.DataFrame,
    expected_json: str,
) -> None:
    actual_json = FetchDataExecutor._serialize_data(data)
    assert expected_json == actual_json


@pytest.mark.parametrize(
    "dataset_id, available_dataset_id, put_method",
    [
        ("dataset-id", None, "put_data_retrieval_data"),
        (None, "available-dataset-id", "put_available_data_retrieval_data"),
    ],
)
@pytest.mark.parametrize("total_count", [137, None])
def test_store_data_sends_total_count(
    dataset_id: str | None,
    available_dataset_id: str | None,
    put_method: str,
    total_count: int | None,
) -> None:
    data_retrieval_client = Mock()
    executor = FetchDataExecutor(
        models_client=Mock(),
        datasets_client=Mock(),
        data_retrieval_client=data_retrieval_client,
        connector_constructor=Mock(),
        logger=logging.getLogger(__name__),
    )

    executor._store_data(
        dataset_id,
        available_dataset_id,
        "operation-id",
        [{"a": 1}],
        total_count,
    )

    sent: PutRetrievedData = getattr(
        data_retrieval_client,
        put_method,
    ).call_args.kwargs["put_retrieved_data"]
    assert sent.content == '[{"a": 1}]'
    assert sent.total_count == total_count


def test_fetch_data_executor_span_level_stores_span_rows() -> None:
    dataset_id = str(uuid4())
    available_dataset = AvailableDataset.model_validate(
        {
            "id": dataset_id,
            "dataset_locator": DatasetLocator(
                fields=[DatasetLocatorField(key="task_id", value=str(uuid4()))],
            ),
            "connector_id": str(uuid4()),
            "created_at": datetime.now(timezone.utc),
            "updated_at": datetime.now(timezone.utc),
            "project_id": str(uuid4()),
            "data_plane_id": str(uuid4()),
            "kind": DatasetKind.TRACES.value,
        },
    )
    datasets_client = Mock()
    datasets_client.get_dataset.side_effect = NotFoundException(status=404)
    datasets_client.get_available_dataset.return_value = available_dataset
    span_row = {
        "id": str(uuid4()),
        "trace_id": "b09c8f0ff84afd7e0",
        "span_id": "a1b2c3",
        "span_kind": "LLM",
        "span_name": "claude/claude-opus-5-5",
        "start_time": "2026-12-07T15:46:48",
        "end_time": "2026-12-07T15:46:55.900000",
        "duration_ms": 7900.0,
        "task_id": str(uuid4()),
        "status_code": "Unset",
        "created_at": "2026-12-07T15:46:56",
        "updated_at": "2026-12-07T15:46:56",
        "total_token_count": 15,
    }
    connector = Mock()
    connector.read_with_total_count.return_value = ConnectorReadResult(
        rows=[span_row],
        total_count=42,
    )
    connector_constructor = Mock()
    connector_constructor.get_connector_from_spec.return_value = connector
    data_retrieval_client = Mock()
    executor = FetchDataExecutor(
        models_client=Mock(),
        datasets_client=datasets_client,
        data_retrieval_client=data_retrieval_client,
        connector_constructor=connector_constructor,
        logger=logging.getLogger(__name__),
    )

    executor.execute(
        FetchDataJobSpec(
            available_dataset_id=dataset_id,
            start_timestamp=datetime(2026, 12, 1, tzinfo=timezone.utc),
            end_timestamp=datetime(2026, 12, 8, tzinfo=timezone.utc),
            operation_id=str(uuid4()),
            data_filters=[],
            pagination_options={"page": 1, "page_size": 25},
            level=TraceViewLevel.SPAN,
        ),
    )

    assert connector.read_with_total_count.call_args.kwargs["level"] == "span"
    sent: PutRetrievedData = (
        data_retrieval_client.put_available_data_retrieval_data.call_args.kwargs[
            "put_retrieved_data"
        ]
    )
    assert sent.total_count == 42
    [row] = json.loads(sent.content)
    assert set(row) == {
        c.source_name for c in agentic_schema_for_level(TraceViewLevel.SPAN).columns
    }
    assert row["span_name"] == "claude/claude-opus-5-5"
    assert row["total_token_count"] == 15
    assert row["user_id"] is None


@pytest.mark.parametrize("client_has_level", [True, False])
def test_fetch_data_executor_without_level_reads_traces(
    client_has_level: bool,
) -> None:
    """Covers a spec with no level set and one from a client whose spec has no level field."""
    dataset_id = str(uuid4())
    available_dataset = AvailableDataset.model_validate(
        {
            "id": dataset_id,
            "dataset_locator": DatasetLocator(
                fields=[DatasetLocatorField(key="task_id", value=str(uuid4()))],
            ),
            "connector_id": str(uuid4()),
            "created_at": datetime.now(timezone.utc),
            "updated_at": datetime.now(timezone.utc),
            "project_id": str(uuid4()),
            "data_plane_id": str(uuid4()),
            "kind": DatasetKind.TRACES.value,
        },
    )
    datasets_client = Mock()
    datasets_client.get_dataset.side_effect = NotFoundException(status=404)
    datasets_client.get_available_dataset.return_value = available_dataset
    connector = Mock(provider_project_field=None)
    connector.read_with_total_count.return_value = ConnectorReadResult(
        rows=[{"trace_id": "t1"}],
        total_count=1,
    )
    connector_constructor = Mock()
    connector_constructor.get_connector_from_spec.return_value = connector
    data_retrieval_client = Mock()
    executor = FetchDataExecutor(
        models_client=Mock(),
        datasets_client=datasets_client,
        data_retrieval_client=data_retrieval_client,
        connector_constructor=connector_constructor,
        logger=logging.getLogger(__name__),
    )

    job_spec = FetchDataJobSpec(
        available_dataset_id=dataset_id,
        start_timestamp=datetime(2026, 12, 1, tzinfo=timezone.utc),
        end_timestamp=datetime(2026, 12, 8, tzinfo=timezone.utc),
        operation_id=str(uuid4()),
        data_filters=[],
        pagination_options={"page": 1, "page_size": 25},
    )
    if not client_has_level:
        job_spec = SimpleNamespace(
            **{
                name: getattr(job_spec, name)
                for name in FetchDataJobSpec.model_fields
                if name != "level"
            },
        )

    executor.execute(job_spec)

    assert "level" not in connector.read_with_total_count.call_args.kwargs
    sent: PutRetrievedData = (
        data_retrieval_client.put_available_data_retrieval_data.call_args.kwargs[
            "put_retrieved_data"
        ]
    )
    assert sent.total_count == 1
