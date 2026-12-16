from datetime import datetime, timezone
from logging import Logger
from typing import Any, Set, Tuple

import duckdb
import pandas as pd
from arthur_client.api_bindings import (
    AvailableDataset,
    DataResultFilter,
    Dataset,
    DatasetsV1Api,
)
from arthur_common.models.connectors import ConnectorPaginationOptions
from arthur_common.models.datasets import DatasetJoinKind
from arthur_common.models.enums import TraceViewLevel
from arthur_common.models.schema_definitions import (
    STATIC_DATASET_TIMESTAMP_COL,
    DatasetSchema,
    agentic_schema_for_level,
)
from arthur_common.tools.duckdb_data_loader import DuckDBOperator
from arthur_common.tools.functions import uuid_to_base26
from duckdb import DuckDBPyConnection

from tools.connector_constructor import ConnectorConstructor
from tools.converters import client_to_common_dataset_schema
from tools.dataset_utils import get_dataset_or_available_dataset_from_id


class DatasetLoader:
    def __init__(
        self,
        connector_constructor: ConnectorConstructor,
        datasets_client: DatasetsV1Api,
        logger: Logger,
    ):
        self.conn = duckdb.connect()
        self.connector_constructor = connector_constructor
        self.datasets_client = datasets_client
        self.logger = logger
        # Keyed by physical dataset id; a joined dataset has no entry since its sides' totals don't add up to its own.
        self.total_counts: dict[str, int | None] = {}

    """
    Obtain a list of all physical datasets in the list. These might be at the root level, or nested within join specs, so do so recursively
    """

    def _get_physical_datasets(
        self,
        datasets: list[Dataset | AvailableDataset],
    ) -> list[Dataset | AvailableDataset]:
        physical_datasets: list[Dataset | AvailableDataset] = []

        for dataset in datasets:
            if dataset.join_spec:
                ds1 = self.datasets_client.get_dataset(
                    dataset.join_spec.left_joined_dataset.id,
                )
                ds2 = self.datasets_client.get_dataset(
                    dataset.join_spec.right_joined_dataset.id,
                )
                physical_datasets.extend(self._get_physical_datasets([ds1, ds2]))
            else:
                physical_datasets.append(dataset)
        return physical_datasets

    def load_physical_dataset(
        self,
        conn: DuckDBPyConnection,
        dataset: Dataset | AvailableDataset,
        start_time: datetime,
        end_time: datetime,
        filters: list[DataResultFilter] | None = None,
        pagination_options: ConnectorPaginationOptions | None = None,
        level: TraceViewLevel = TraceViewLevel.TRACE,
        level_schema: DatasetSchema | None = None,
    ) -> str:
        rows = self.read_physical_dataset(
            dataset,
            start_time,
            end_time,
            filters,
            pagination_options,
            level,
        )
        return self.load_rows(conn, dataset, rows, level_schema)

    def read_physical_dataset(
        self,
        dataset: Dataset | AvailableDataset,
        start_time: datetime,
        end_time: datetime,
        filters: list[DataResultFilter] | None = None,
        pagination_options: ConnectorPaginationOptions | None = None,
        level: TraceViewLevel = TraceViewLevel.TRACE,
    ) -> list[dict[str, Any]] | pd.DataFrame:
        """The rows the dataset's connector returns, without loading them: a caller can
        read the next page while it loads this one. Records the connector's total count.
        """
        if isinstance(dataset, Dataset):
            if not dataset.connector:
                raise ValueError(
                    f"Cannot load virtual dataset {dataset.id} using load_physical_dataset.",
                )
            else:
                connector_id = dataset.connector.id
        elif not dataset.connector_id:  # dataset is available dataset
            raise ValueError(
                f"Cannot load virtual dataset {dataset.id} using load_physical_dataset.",
            )
        else:
            connector_id = dataset.connector_id
        connector = self.connector_constructor.get_connector_from_spec(connector_id)
        read_result = connector.read_with_total_count(
            dataset,
            start_time,
            end_time,
            filters,
            pagination_options,
            **({} if level == TraceViewLevel.TRACE else {"level": level}),
        )
        self.total_counts[dataset.id] = read_result.total_count
        self.logger.info(
            f"Retrieved {len(read_result.rows)} inferences for dataset {dataset.id}",
        )
        return read_result.rows

    def load_rows(
        self,
        conn: DuckDBPyConnection,
        dataset: Dataset | AvailableDataset,
        data: list[dict[str, Any]] | pd.DataFrame,
        level_schema: DatasetSchema | None = None,
    ) -> str:
        """Rows read from the dataset's connector, in a DuckDB table named by the dataset."""
        schema = level_schema or (
            client_to_common_dataset_schema(dataset.dataset_schema)
            if dataset.dataset_schema
            else None
        )
        table_name = uuid_to_base26(dataset.id)

        # For static datasets, the synthetic timestamp column must be excluded from the
        # schema before loading because the source data doesn't contain it — DuckDB will
        # fail on column count mismatch (INSERT INTO table SELECT * FROM data).
        # We add and populate it after loading instead.
        static_ts_col = None
        if dataset.is_static and schema:
            static_ts_col = next(
                (
                    col
                    for col in schema.columns
                    if col.source_name == STATIC_DATASET_TIMESTAMP_COL
                ),
                None,
            )
            schema.columns = [
                col
                for col in schema.columns
                if col.source_name != STATIC_DATASET_TIMESTAMP_COL
            ]

        DuckDBOperator.load_data_to_duckdb(
            data,
            table_name=table_name,
            conn=conn,
            schema=schema,
        )

        if dataset.is_static:
            now_utc = datetime.now(timezone.utc).isoformat()
            # load_data_to_duckdb renames columns from source_name to column UUID.
            # We must use the column UUID here so apply_alias_mask can find it later.
            col_id = (
                str(static_ts_col.id) if static_ts_col else STATIC_DATASET_TIMESTAMP_COL
            )
            conn.execute(
                f'ALTER TABLE "{table_name}" ADD COLUMN "{col_id}" TIMESTAMP',
            )
            conn.execute(
                f'UPDATE "{table_name}" SET "{col_id}" = \'{now_utc}\'',
            )
            self.logger.info(
                f"Injected synthetic timestamp column {STATIC_DATASET_TIMESTAMP_COL} for static dataset {dataset.id}",
            )

        return table_name

    """
        Perform joins / virtual table creation after all physical tables have been created.
        Unavailable_datasets corresponds to set of all physical tables that could not be loaded.
    """

    def resolve_dataset(
        self,
        conn: DuckDBPyConnection,
        dataset: Dataset | AvailableDataset,
        unavailable_datasets: Set[str],
    ) -> None:
        if dataset.id in unavailable_datasets:
            raise ValueError(
                f"Could not resolve dataset with id {dataset.id} because it was not loaded.",
            )

        if dataset.join_spec:
            ds1 = self.datasets_client.get_dataset(
                dataset.join_spec.left_joined_dataset.id,
            )
            ds2 = self.datasets_client.get_dataset(
                dataset.join_spec.right_joined_dataset.id,
            )
            if ds1.id in unavailable_datasets:
                # technically these cases are handled by the base case, but this will raise a more clear error so
                # users aren't surprised by a dataset ID that isn't in their top-level datasets
                raise ValueError(
                    f"Could not resolve dataset with id {dataset.id} because its left joined dataset with "
                    f"id {ds1.id} could not be loaded.",
                )
            elif ds2.id in unavailable_datasets:
                raise ValueError(
                    f"Could not resolve dataset with id {dataset.id} because its right joined dataset "
                    f"with id {ds2.id} could not be loaded.",
                )
            self.resolve_dataset(conn, ds1, unavailable_datasets)
            self.resolve_dataset(conn, ds2, unavailable_datasets)

            DuckDBOperator.join_tables(
                conn,
                uuid_to_base26(dataset.id),
                uuid_to_base26(ds1.id),
                uuid_to_base26(ds2.id),
                dataset.join_spec.left_joined_dataset.column_id,
                dataset.join_spec.right_joined_dataset.column_id,
                (
                    dataset.join_spec.join_type
                    if dataset.join_spec.join_type
                    else DatasetJoinKind.INNER
                ),
            )

            return
        else:
            return

    """
    Load all physical datasets, then resolve all virtual datasets. Once all datasets are resolved, apply alias masks to convert to final column names.
    Returns DuckDB connection with datasets that loaded successfully, and set of dataset ids that could not be loaded.
    """

    def load_datasets(
        self,
        dataset_ids: list[str],
        start_time: datetime,
        end_time: datetime,
        filters: list[DataResultFilter] | None = None,
        pagination_options: ConnectorPaginationOptions | None = None,
        level: TraceViewLevel = TraceViewLevel.TRACE,
    ) -> Tuple[DuckDBPyConnection, Set[str]]:
        conn = duckdb.connect()
        level_schema = (
            agentic_schema_for_level(level) if level != TraceViewLevel.TRACE else None
        )
        datasets = [
            get_dataset_or_available_dataset_from_id(self.datasets_client, dataset_id)
            for dataset_id in dataset_ids
        ]
        if level_schema:
            # every dataset loads with the same generated level schema, so a join spec's
            # persisted column ids name no column of the loaded tables
            for dataset in datasets:
                if dataset.join_spec:
                    raise ValueError(
                        f"{level.value} level reads cannot load joined dataset {dataset.id}",
                    )
        physical_datasets = self._get_physical_datasets(datasets)
        unloaded_datasets = set()

        for dataset in physical_datasets:
            try:
                self.load_physical_dataset(
                    conn,
                    dataset,
                    start_time,
                    end_time,
                    filters,
                    pagination_options,
                    level=level,
                    level_schema=level_schema,
                )
            except Exception as e:
                unloaded_datasets.add(dataset.id)
                self.logger.error(
                    f"Error loading dataset with id {dataset.id}.",
                    exc_info=e,
                )

        # Once all datasets are loaded, resolve to solve for joins
        for dataset in datasets:
            try:
                self.resolve_dataset(conn, dataset, unloaded_datasets)
            except Exception as e:
                unloaded_datasets.add(dataset.id)
                self.logger.error(
                    f"Error resolving dataset with id {dataset.id}.",
                    exc_info=e,
                )
                continue
            if level_schema:
                DuckDBOperator.apply_alias_mask(
                    table_name=uuid_to_base26(dataset.id),
                    conn=conn,
                    schema=level_schema,
                )
            elif dataset.dataset_schema:
                schema = client_to_common_dataset_schema(dataset.dataset_schema)
                DuckDBOperator.apply_alias_mask(
                    table_name=uuid_to_base26(dataset.id),
                    conn=conn,
                    schema=schema,
                )
        return conn, unloaded_datasets
