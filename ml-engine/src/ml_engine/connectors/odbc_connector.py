from datetime import datetime
from logging import Logger
from typing import Any, Callable, Dict, List, Tuple, Union

import pandas as pd
from arthur_client.api_bindings import (
    AvailableDataset,
    ConnectorCheckOutcome,
    ConnectorCheckResult,
    ConnectorSpec,
    DataResultFilter,
    Dataset,
    DatasetLocator,
    DatasetLocatorField,
    PutAvailableDataset,
    PutAvailableDatasets,
)
from arthur_common.models.connectors import (
    ODBC_CONNECTOR_DATABASE_FIELD,
    ODBC_CONNECTOR_DIALECT_FIELD,
    ODBC_CONNECTOR_DRIVER_FIELD,
    ODBC_CONNECTOR_HOST_FIELD,
    ODBC_CONNECTOR_PASSWORD_FIELD,
    ODBC_CONNECTOR_PORT_FIELD,
    ODBC_CONNECTOR_TABLE_NAME_FIELD,
    ODBC_CONNECTOR_USERNAME_FIELD,
    ConnectorPaginationOptions,
)
from dateutil import parser
from pydantic import SecretStr
from sqlalchemy import (
    URL,
    Column,
    Enum,
    MetaData,
    String,
    Table,
    Text,
    Unicode,
    and_,
    cast,
    create_engine,
    desc,
    inspect,
    select,
    text,
)
from sqlalchemy.engine import Engine
from sqlalchemy.sql import Select
from sqlalchemy.sql.elements import ColumnElement

from connectors.connector import Connector
from tools.schema_interpreters import primary_timestamp_col_name

# The image ships ODBC Driver 18 only (Microsoft publishes Driver 17 for amd64 alone),
# so a connector configured for Driver 17 runs on 18 with 17's encryption defaults.
# Driver 18 defaults to Encrypt=yes and validates the server certificate; Driver 17
# encrypted only when the server forced it, and then without validating. Encrypt=no
# alone does not reproduce that: Driver 18 still validates when the server forces
# encryption, so a self-signed server that works on 17 would fail.
ODBC_DRIVER_18 = "ODBC Driver 18 for SQL Server"
DRIVER_17_ENCRYPTION_DEFAULTS = ("Encrypt=no", "TrustServerCertificate=yes")

# Oracle rejects a CAST to VARCHAR2 without a length.
TEXT_CAST_TYPE = String().with_variant(String(4000), "oracle")

LIKE_ESCAPE_CHAR = "/"


def _contains_target(col: Column[Any], dialect_name: str) -> ColumnElement[Any]:
    """Casts only what LIKE and LOWER can't take as is. Casting a plain text column
    would be lossy: SQL Server turns NVARCHAR characters outside the code page into
    "?" when cast to VARCHAR."""
    # Enum subclasses String, but Postgres has no LIKE for native enums.
    if isinstance(col.type, Enum) or not isinstance(col.type, String):
        return cast(col, TEXT_CAST_TYPE)
    # SQL Server's LOWER rejects TEXT, NTEXT and XML.
    if dialect_name == "mssql" and isinstance(col.type, Text):
        return cast(col, Unicode())
    return col


def _escape_sql_server_like(text: str) -> str:
    """SQL Server LIKE also reads "[" as a wildcard, which SQLAlchemy's autoescape
    leaves alone. Other dialects keep autoescape: Oracle rejects an escape character
    before anything but "%", "_" or itself."""
    for special in (LIKE_ESCAPE_CHAR, "%", "_", "["):
        text = text.replace(special, LIKE_ESCAPE_CHAR + special)
    return text


class ODBCConnector(Connector):
    """
    A general ODBC connector that can work with various database systems.
    Supports different connection string formats and database-specific configurations.
    """

    def __init__(self, connector_config: ConnectorSpec, logger: Logger) -> None:
        self.logger = logger
        connector_fields = {f.key: f.value for f in connector_config.fields}

        self.host: str = connector_fields[ODBC_CONNECTOR_HOST_FIELD]
        self.port: str = connector_fields.get(ODBC_CONNECTOR_PORT_FIELD, "")
        self.database: str = connector_fields.get(ODBC_CONNECTOR_DATABASE_FIELD, "")
        self.username: str = connector_fields.get(ODBC_CONNECTOR_USERNAME_FIELD, "")
        self.password: SecretStr = SecretStr(
            connector_fields.get(ODBC_CONNECTOR_PASSWORD_FIELD, ""),
        )
        self.driver: str = connector_fields.get(ODBC_CONNECTOR_DRIVER_FIELD, "")
        self.dialect: str = connector_fields.get(ODBC_CONNECTOR_DIALECT_FIELD, "")

        # Build connection string based on available fields
        conn_str = self._build_connection_string()
        engine_url, connect_args = self._build_engine_url(conn_str)
        self.engine: Engine = create_engine(
            engine_url,
            echo=False,
            connect_args=connect_args,
            pool_timeout=60,
            pool_pre_ping=True,
        )
        self.metadata = MetaData()

    def _build_engine_url(
        self,
        conn_str: str,
    ) -> tuple[Union[str, URL], dict[str, Any]]:
        """
        Build the SQLAlchemy engine URL based on dialect and driver configuration.
        Returns the engine URL and any connect args that need to be passed to the engine.
        """
        dialect_lower = self.dialect.lower()

        # Dictionary mapping dialect patterns to their URL building functions
        # Aligned with schema allowed values
        dialect_handlers = {
            "generic odbc (pyodbc)": self._build_odbc_url,
            "postgresql native (psycopg)": self._build_postgresql_native_url,
            "mysql native (pymysql)": self._build_mysql_native_url,
            "oracle native (oracledb)": self._build_oracle_native_url,
        }

        # Find matching dialect handler
        for dialect_pattern, handler_func in dialect_handlers.items():
            if dialect_pattern in dialect_lower:
                if dialect_pattern == "generic odbc (pyodbc)":
                    return handler_func(conn_str)  # type: ignore[call-arg]
                return handler_func()

        # Default to generic ODBC (pyodbc) - fallback or explicitly chosen
        # This handles cases where no dialect is specified or an invalid dialect is provided
        return self._build_odbc_url(conn_str)

    def _build_odbc_url(
        self,
        conn_str: str | None = None,
    ) -> Tuple[Union[str, URL], Dict[str, Any]]:
        """Build ODBC URL using pyodbc."""
        # Build connection string if not provided
        if conn_str is None:
            conn_str = self._build_connection_string()

        if not self.driver:
            # Default to SQL Server if no driver specified
            return f"mssql+pyodbc:///?odbc_connect={conn_str}", {}

        driver_lower = self.driver.lower()

        # Map driver to SQLAlchemy dialect
        driver_mapping = {
            "sql server": "mssql",
            "mssql": "mssql",
            "mysql": "mysql",
            "postgresql": "postgresql",
            "postgres": "postgresql",
            "psql": "postgresql",
            "oracle": "oracle",
        }

        # Find matching dialect based on driver
        for driver_key, dialect in driver_mapping.items():
            if driver_key in driver_lower:
                return f"{dialect}+pyodbc:///?odbc_connect={conn_str}", {}

        # Default to generic ODBC
        return f"mssql+pyodbc:///?odbc_connect={conn_str}", {}

    def _build_postgresql_native_url(self) -> Tuple[Union[str, URL], Dict[str, Any]]:
        """Build PostgreSQL native URL using psycopg."""
        return self._build_native_url("postgresql+psycopg", "5432")

    def _build_mysql_native_url(self) -> Tuple[Union[str, URL], Dict[str, Any]]:
        """Build MySQL native URL using pymysql."""
        return self._build_native_url("mysql+pymysql", "3306")

    def _build_oracle_native_url(self) -> Tuple[Union[str, URL], Dict[str, Any]]:
        """Build Oracle native URL using oracledb."""
        return self._build_native_url("oracle+oracledb", "1521")

    def _build_native_url(
        self,
        dialect: str,
        default_port: str,
    ) -> Tuple[Union[str, URL], Dict[str, Any]]:
        """Build native database URL with common logic."""
        if not self.host:
            raise ValueError(f"Host is required for {dialect} native connection")

        port = self.port if self.port else default_port
        username = self.username if self.username else ""
        password = self.password.get_secret_value() if self.password else ""
        database = self.database if self.database else ""

        if username and password:
            return (
                f"{dialect}://{username}:{password}@{self.host}:{port}/{database}",
                {},
            )
        elif username:
            return f"{dialect}://{username}@{self.host}:{port}/{database}", {}
        else:
            return f"{dialect}://{self.host}:{port}/{database}", {}

    def _build_connection_string(self) -> str:
        """
        Build an ODBC connection string based on available configuration fields.
        Supports different database systems with their specific connection string formats.
        """
        parts = []

        if self.driver:
            driver_lower = self.driver.lower()
            if "17" in driver_lower:
                self.logger.info(
                    f"Connector asks for '{self.driver}'; connecting with "
                    f"{ODBC_DRIVER_18} and Driver 17's encryption defaults "
                    f"({';'.join(DRIVER_17_ENCRYPTION_DEFAULTS)})",
                )
                parts.append(f"DRIVER={{{ODBC_DRIVER_18}}}")
                parts.extend(DRIVER_17_ENCRYPTION_DEFAULTS)
            elif "18" in driver_lower:
                parts.append(f"DRIVER={{{ODBC_DRIVER_18}}}")
            else:
                parts.append(f"DRIVER={{{self.driver}}}")

        if self.host:
            if self.port:
                parts.append(f"SERVER={self.host},{self.port}")
            else:
                parts.append(f"SERVER={self.host}")

        if self.database:
            parts.append(f"DATABASE={self.database}")

        if self.username:
            parts.append(f"UID={self.username}")

        if self.password:
            parts.append(f"PWD={self.password.get_secret_value()}")

        parts.append("Connection Timeout=60")
        parts.append("Login Timeout=60")

        return ";".join(parts) + ";"

    def _get_default_schema(self) -> str | None:
        """Get the default schema based on the database dialect."""
        dialect_lower = self.dialect.lower()

        # Database-specific schema defaults - aligned with dialect handlers
        if "postgresql native" in dialect_lower:
            return "public"  # PostgreSQL default schema
        elif "mysql native" in dialect_lower:
            return None  # MySQL doesn't use schemas, uses database name directly
        elif "oracle native" in dialect_lower:
            return (
                self.username if self.username else None
            )  # Oracle uses username as default schema
        elif "generic odbc" in dialect_lower:
            # For generic ODBC, try to determine from driver or use None
            driver_lower = self.driver.lower()
            if "mssql" in driver_lower or "sql server" in driver_lower:
                return "dbo"  # SQL Server default schema
            elif "postgresql" in driver_lower or "postgres" in driver_lower:
                return "public"  # PostgreSQL default schema
            else:
                return None  # Generic ODBC - use None
        else:
            # Fallback for unknown dialects
            return None

    def _paginate_query(
        self,
        stmt: Select[Any],
        pagination_options: ConnectorPaginationOptions | None = None,
    ) -> Select[Any]:
        if not pagination_options:
            return stmt
        if pagination_options.page < 1:
            raise ValueError(
                "Arthur pagination is 1-indexed. Please provide a page number >= 1.",
            )

        offset = (pagination_options.page - 1) * pagination_options.page_size
        driver_lower = self.driver.lower()

        # Not using offset for MSSQL to avoid issues with pagination:
        if ("mssql" in driver_lower or "sql server" in driver_lower) and offset == 0:
            return stmt.limit(pagination_options.page_size)

        return stmt.offset(offset).limit(pagination_options.page_size)

    def _get_filter_condition(self, col: Column[Any], op: str, val: Any) -> Any | None:
        """Apply a single filter operation to a column."""
        # Handle type conversion for timestamp columns
        converted_val = self._convert_filter_value(col, val)

        op_handlers: dict[str, Callable[[], ColumnElement[bool]]] = {
            "equals": lambda: col == converted_val,
            "not_equals": lambda: col != converted_val,
            "less_than": lambda: col < converted_val,
            "less_than_or_equal": lambda: col <= converted_val,
            "greater_than": lambda: col > converted_val,
            "greater_than_or_equal": lambda: col >= converted_val,
            "in": lambda: col.in_(
                converted_val if isinstance(converted_val, list) else [converted_val],
            ),
            "not_in": lambda: col.notin_(
                converted_val if isinstance(converted_val, list) else [converted_val],
            ),
            "contains": lambda: self._contains_condition(
                col,
                val,
                self.engine.dialect.name,
            ),
            "not_contains": lambda: ~self._contains_condition(
                col,
                val,
                self.engine.dialect.name,
            ),
        }

        handler = op_handlers.get(op.lower())
        if handler is None:
            self.logger.warning(f"Unsupported filter operator: {op}")
            return None

        return handler()

    @staticmethod
    def _contains_condition(
        col: Column[Any],
        val: Any,
        dialect_name: str,
    ) -> ColumnElement[bool]:
        target = _contains_target(col, dialect_name)
        if dialect_name == "mssql":
            return target.icontains(
                _escape_sql_server_like(str(val)),
                escape=LIKE_ESCAPE_CHAR,
            )
        return target.icontains(str(val), autoescape=True)

    def _convert_filter_value(self, col: Column[Any], val: Any) -> Any:
        """Convert filter value to appropriate type based on column type."""
        if val is None:
            return val

        # Get column type information
        col_type = getattr(col.type, "__class__", None)
        if col_type is None:
            return val

        col_type_name = col_type.__name__.lower()

        # Handle timestamp/date types
        if any(
            timestamp_type in col_type_name
            for timestamp_type in ["timestamp", "datetime", "date"]
        ):
            if isinstance(val, str):
                try:
                    # Parse string timestamp to datetime
                    return parser.parse(val)
                except (ValueError, TypeError) as e:
                    self.logger.warning(
                        f"Could not parse timestamp string '{val}': {e}",
                    )
                    return val
            elif isinstance(val, list):
                # Handle list of values (for IN/NOT_IN operations)
                return [self._convert_filter_value(col, item) for item in val]

        return val

    def _apply_filters(
        self,
        table: Table,
        stmt: Select[Any],
        filters: List[DataResultFilter],
    ) -> Select[Any]:
        conditions = []
        skipped_filters = 0

        for f in filters:
            col = table.c.get(f.field_name)
            if col is None:
                self.logger.warning(
                    f"Filter field '{f.field_name}' not found in table '{table.name}'; skipping filter",
                )
                skipped_filters += 1
                continue

            condition = self._get_filter_condition(col, f.op, f.value)
            if condition is not None:
                conditions.append(condition)
            else:
                skipped_filters += 1

        if conditions:
            stmt = stmt.where(and_(*conditions))

        if skipped_filters > 0:
            self.logger.info(
                f"Applied {len(conditions)} filters, skipped {skipped_filters} filters on table '{table.name}'",
            )

        return stmt

    def _build_fetch_stmt(
        self,
        table: Table,
        timestamp_col: str,
        start_time: datetime,
        end_time: datetime,
        filters: List[DataResultFilter] | None = None,
        pagination_options: ConnectorPaginationOptions | None = None,
    ) -> Select[Any]:
        col = table.c[timestamp_col]
        stmt = (
            select(table)
            .where(and_(col >= start_time, col < end_time))
            .order_by(desc(col))
        )
        if filters:
            stmt = self._apply_filters(table, stmt, filters)
        stmt = self._paginate_query(stmt, pagination_options)
        return stmt

    def read(
        self,
        dataset: Dataset | AvailableDataset,
        start_time: datetime,
        end_time: datetime,
        filters: List[DataResultFilter] | None = None,
        pagination_options: ConnectorPaginationOptions | None = None,
    ) -> pd.DataFrame:
        if not dataset.dataset_locator:
            raise ValueError(f"Dataset {dataset.id} has no locator.")

        locator = {f.key: f.value for f in dataset.dataset_locator.fields}
        table_name = locator[ODBC_CONNECTOR_TABLE_NAME_FIELD]
        table = Table(table_name, self.metadata, autoload_with=self.engine)

        if dataset.is_static:
            self.logger.info(
                "Static dataset detected, skipping time range filtering.",
            )

        try:
            ts_col_name = primary_timestamp_col_name(dataset)
            if not dataset.is_static:
                stmt = self._build_fetch_stmt(
                    table,
                    ts_col_name,
                    start_time,
                    end_time,
                    filters,
                    pagination_options,
                )
            else:
                stmt = select(table)
                if filters:
                    stmt = self._apply_filters(table, stmt, filters)
                stmt = self._paginate_query(stmt, pagination_options)
        except ValueError:
            # No timestamp column found - use fallback logic with pagination
            self.logger.warning(
                "Primary timestamp column not found; using filters/pagination only.",
            )
            if not pagination_options:
                raise ValueError(
                    "Pagination options not provided and timestamp range not set. Cannot fetch all data "
                    "without providing a limit or time range.",
                )
            stmt = select(table)

            if filters:
                stmt = self._apply_filters(table, stmt, filters)

            driver_lower = self.driver.lower()
            # Add stable ordering for MSSQL
            if "mssql" in driver_lower or "sql server" in driver_lower:
                try:
                    already_ordered = bool(getattr(stmt, "_order_by_clauses", ()))
                except Exception:
                    already_ordered = False

                if not already_ordered:
                    insp = inspect(self.engine)
                    # Views typically don't have primary keys, so handle gracefully
                    try:
                        pk_constraint = insp.get_pk_constraint(
                            table.name,
                            schema=table.schema,
                        )
                        pk_cols = pk_constraint.get("constrained_columns") or []
                    except Exception:
                        # If get_pk_constraint fails (e.g., for views), use empty list
                        pk_cols = []

                    if pk_cols:
                        order_col = table.c[pk_cols[0]]
                    else:
                        order_col = next(
                            (c for c in table.c if not c.nullable),
                            list(table.c)[0],
                        )
                    stmt = stmt.order_by(order_col.asc())
            stmt = self._paginate_query(stmt, pagination_options)

        df = pd.read_sql(stmt, self.engine)
        return df

    def test_connection(self) -> ConnectorCheckResult:
        try:
            with self.engine.connect() as conn:
                conn.execute(text("SELECT 1"))
        except Exception as e:
            self.logger.error("Connection test failed.", exc_info=e)
            error_str = str(e)
            if "timeout" in error_str.lower():
                failure_reason = (
                    f"ODBC connection timeout: {e}. "
                    "This may indicate network connectivity issues, firewall blocking, "
                    "or the database server is not reachable. "
                )
            elif "login" in error_str.lower() and "failed" in error_str.lower():
                failure_reason = (
                    f"ODBC login failed: {e}. "
                    "Please verify username and password are correct."
                )
            else:
                failure_reason = f"ODBC connection failed: {e}"
            return ConnectorCheckResult(
                connection_check_outcome=ConnectorCheckOutcome.FAILED,
                failure_reason=failure_reason,
            )
        return ConnectorCheckResult(
            connection_check_outcome=ConnectorCheckOutcome.SUCCEEDED,
        )

    def list_datasets(
        self,
    ) -> PutAvailableDatasets:
        inspector = inspect(self.engine)
        schema = self._get_default_schema()
        tables = inspector.get_table_names(schema=schema)
        views = inspector.get_view_names(schema=schema)

        # Combine tables and views into a single list
        all_datasets = tables + views

        return PutAvailableDatasets(
            available_datasets=[
                PutAvailableDataset(
                    name=tbl,
                    dataset_locator=DatasetLocator(
                        fields=[
                            DatasetLocatorField(
                                key=ODBC_CONNECTOR_TABLE_NAME_FIELD,
                                value=tbl,
                            ),
                        ],
                    ),
                )
                for tbl in all_datasets
            ],
        )

    def extract_image(self, image_uri: str) -> str:
        return image_uri
