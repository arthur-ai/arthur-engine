import logging
from datetime import datetime, timezone
from unittest.mock import Mock
from uuid import uuid4

import duckdb
import pytest
from arthur_client.api_bindings import (
    ConnectorType,
    Dataset,
    DatasetColumn,
    DatasetConnector,
    DatasetKind,
    DatasetLocator,
    DatasetLocatorField,
    DatasetScalarType,
    DatasetSchema,
    Definition,
    MLTaskType,
)
from arthur_common.models.connectors import ConnectorPaginationOptions
from arthur_common.models.enums import ModelProblemType, TraceViewLevel
from arthur_common.models.schema_definitions import STATIC_DATASET_TIMESTAMP_COL
from arthur_common.tools.functions import uuid_to_base26

from connectors.connector import ConnectorReadResult
from dataset_loader import DatasetLoader

logger = logging.getLogger("test_dataset_loader")

# Fixed UUIDs so assertions are deterministic
_VALUE_COL_ID = "bb2c3d4e-5f60-7890-bcde-f01234567890"
_STATIC_TS_COL_ID = "aa1b2c3d-4e5f-6789-abcd-ef0123456789"


def _make_static_dataset_dict() -> dict:
    """Return a Dataset-compatible dict with is_static=True and a schema that includes
    the synthetic __arthur_calculated_at column."""
    return {
        "id": str(uuid4()),
        "created_at": datetime.now(timezone.utc),
        "updated_at": datetime.now(timezone.utc),
        "project_id": str(uuid4()),
        "connector": DatasetConnector(
            id=str(uuid4()),
            name="test-s3-connector",
            connector_type=ConnectorType.S3,
        ),
        "data_plane_id": str(uuid4()),
        "dataset_locator": DatasetLocator(fields=[]),
        "is_static": True,
        "model_problem_type": ModelProblemType.REGRESSION.value,
        "kind": DatasetKind.TABULAR.value,
        "ml_task_type": MLTaskType.REGRESSION.value,
        "dataset_schema": DatasetSchema(
            alias_mask={},
            columns=[
                DatasetColumn(
                    id=_VALUE_COL_ID,
                    source_name="value",
                    definition=Definition(
                        DatasetScalarType(
                            tag_hints=[],
                            nullable=False,
                            id=str(uuid4()),
                            dtype="float",
                        ),
                    ),
                ),
                DatasetColumn(
                    id=_STATIC_TS_COL_ID,
                    source_name=STATIC_DATASET_TIMESTAMP_COL,
                    definition=Definition(
                        DatasetScalarType(
                            tag_hints=[],
                            nullable=False,
                            id=str(uuid4()),
                            dtype="timestamp",
                        ),
                    ),
                ),
            ],
            column_names={
                "value": _VALUE_COL_ID,
                STATIC_DATASET_TIMESTAMP_COL: _STATIC_TS_COL_ID,
            },
        ),
    }


def _make_loader_with_mock_connector(
    data: list[dict],
    total_count: int | None = None,
) -> tuple[DatasetLoader, duckdb.DuckDBPyConnection]:
    mock_connector = Mock()
    mock_connector.read_with_total_count.return_value = ConnectorReadResult(
        rows=data,
        total_count=total_count,
    )
    mock_connector_constructor = Mock()
    mock_connector_constructor.get_connector_from_spec.return_value = mock_connector
    conn = duckdb.connect()
    loader = DatasetLoader(mock_connector_constructor, Mock(), logger)
    return loader, conn


def test_static_dataset_synthetic_column_added_with_uuid_name():
    """The __arthur_calculated_at column must be added to DuckDB under its schema UUID,
    not its source name, so that apply_alias_mask can locate it later."""
    loader, conn = _make_loader_with_mock_connector([{"value": 1.0}, {"value": 2.0}])
    dataset = Dataset.model_validate(_make_static_dataset_dict())
    table_name = uuid_to_base26(dataset.id)

    start = datetime(2024, 1, 1, tzinfo=timezone.utc)
    end = datetime(2024, 1, 2, tzinfo=timezone.utc)
    loader.load_physical_dataset(conn, dataset, start, end)

    column_names = [
        col[0] for col in conn.execute(f'DESCRIBE "{table_name}"').fetchall()
    ]

    # Column must exist under its UUID, not under the source name
    assert _STATIC_TS_COL_ID in column_names
    assert STATIC_DATASET_TIMESTAMP_COL not in column_names


def test_static_dataset_synthetic_column_populated():
    """Every row in a static dataset must have a non-null value for the synthetic timestamp column."""
    loader, conn = _make_loader_with_mock_connector(
        [{"value": 1.0}, {"value": 2.0}, {"value": 3.0}],
    )
    dataset = Dataset.model_validate(_make_static_dataset_dict())
    table_name = uuid_to_base26(dataset.id)

    start = datetime(2024, 1, 1, tzinfo=timezone.utc)
    end = datetime(2024, 1, 2, tzinfo=timezone.utc)
    loader.load_physical_dataset(conn, dataset, start, end)

    rows = conn.execute(f'SELECT "{_STATIC_TS_COL_ID}" FROM "{table_name}"').fetchall()
    assert len(rows) == 3
    assert all(row[0] is not None for row in rows)


def test_static_dataset_does_not_fail_on_missing_source_column():
    """DuckDB must not fail with a column count mismatch when the source data doesn't contain
    __arthur_calculated_at — the column is stripped from the schema before loading and added after.
    """
    # Connector returns data without __arthur_calculated_at (realistic case)
    loader, conn = _make_loader_with_mock_connector([{"value": 42.0}])
    dataset = Dataset.model_validate(_make_static_dataset_dict())
    table_name = uuid_to_base26(dataset.id)

    start = datetime(2024, 1, 1, tzinfo=timezone.utc)
    end = datetime(2024, 1, 2, tzinfo=timezone.utc)

    # Would raise "table has N columns but M values were supplied" without the fix
    loader.load_physical_dataset(conn, dataset, start, end)

    count = conn.execute(f'SELECT count(*) FROM "{table_name}"').fetchone()[0]
    assert count == 1


def test_load_physical_dataset_records_connector_total_count():
    loader, conn = _make_loader_with_mock_connector([{"value": 1.0}], total_count=137)
    dataset = Dataset.model_validate(_make_static_dataset_dict())

    start = datetime(2024, 1, 1, tzinfo=timezone.utc)
    end = datetime(2024, 1, 2, tzinfo=timezone.utc)
    loader.load_physical_dataset(conn, dataset, start, end)

    assert loader.total_counts == {dataset.id: 137}


def test_level_load_rejects_joined_dataset_before_reading():
    loader, _ = _make_loader_with_mock_connector([])
    joined = Mock(id=str(uuid4()), join_spec=Mock())
    loader.datasets_client.get_dataset.return_value = joined

    with pytest.raises(ValueError, match="span level reads cannot load joined dataset"):
        loader.load_datasets(
            [joined.id],
            datetime(2024, 1, 1, tzinfo=timezone.utc),
            datetime(2024, 1, 2, tzinfo=timezone.utc),
            level=TraceViewLevel.SPAN,
        )

    loader.connector_constructor.get_connector_from_spec.assert_not_called()


def trace_provider_dataset() -> Dataset:
    """A traces dataset on a trace provider's connector that also names its task."""
    return Dataset.model_construct(
        id=str(uuid4()),
        created_at=datetime.now(timezone.utc),
        updated_at=datetime.now(timezone.utc),
        project_id="project-1",
        connector=DatasetConnector(
            id="provider-connector",
            name="cloud trace",
            connector_type=ConnectorType.GOOGLE_CLOUD_TRACE,
        ),
        data_plane_id="engine-1",
        dataset_locator=DatasetLocator(
            fields=[
                DatasetLocatorField(key="agent_name", value="order_helper"),
                DatasetLocatorField(key="task_id", value="task-1"),
            ],
        ),
        kind=DatasetKind.TRACES,
        dataset_schema=None,
        join_spec=None,
        is_static=False,
    )


def merged_loader(provider_rows: list[dict], engine_rows: list[dict]):
    provider = Mock(provider_project_field="agent_name")
    provider.read_with_total_count.return_value = ConnectorReadResult(
        rows=provider_rows, total_count=len(provider_rows)
    )
    engine = Mock(provider_project_field=None)
    engine.read_with_total_count.return_value = ConnectorReadResult(
        rows=engine_rows, total_count=len(engine_rows)
    )
    constructor = Mock()
    constructor.get_connector_from_spec.side_effect = lambda connector_id: {
        "provider-connector": provider,
        "engine-connector": engine,
    }[connector_id]
    constructor.get_connectors_for_type.return_value = [
        Mock(id="other-engine-connector", data_plane_id="engine-2"),
        Mock(id="engine-connector", data_plane_id="engine-1"),
    ]
    return DatasetLoader(constructor, Mock(), logger), engine


def test_a_trace_provider_dataset_also_reads_its_tasks_traces():
    loader, engine = merged_loader(
        provider_rows=[
            {
                "trace_id": "shared",
                "start_time": "2026-12-16T10:00:00",
                "source": "provider",
            },
            {"trace_id": "provider-only", "start_time": "2026-12-16T09:00:00"},
        ],
        engine_rows=[
            {
                "trace_id": "shared",
                "start_time": "2026-12-16T10:00:00",
                "source": "engine",
            },
            {"trace_id": "engine-only", "start_time": "2026-12-16T11:00:00"},
        ],
    )
    dataset = trace_provider_dataset()

    rows = loader.read_physical_dataset(
        dataset, datetime(2026, 12, 16), datetime(2026, 12, 17)
    )

    # The engine's trace wins where both have one
    assert sorted((r["trace_id"], r.get("source")) for r in rows) == [
        ("engine-only", None),
        ("provider-only", None),
        ("shared", "engine"),
    ]
    assert loader.total_counts[dataset.id] == 3
    engine_locator = engine.read_with_total_count.call_args.args[0].dataset_locator
    assert [(f.key, f.value) for f in engine_locator.fields] == [("task_id", "task-1")]


def test_a_page_is_cut_from_both_sources_newest_traces():
    loader, _ = merged_loader(
        provider_rows=[
            {"trace_id": "p1", "start_time": "2026-12-16T09:00:00"},
            {"trace_id": "p2", "start_time": "2026-12-16T07:00:00"},
        ],
        engine_rows=[
            {"trace_id": "e1", "start_time": "2026-12-16T10:00:00"},
            {"trace_id": "e2", "start_time": "2026-12-16T08:00:00"},
        ],
    )

    rows = loader.read_physical_dataset(
        trace_provider_dataset(),
        datetime(2026, 12, 16),
        datetime(2026, 12, 17),
        pagination_options=ConnectorPaginationOptions(page=2, page_size=2),
    )

    assert [r["trace_id"] for r in rows] == ["e2", "p2"]
