from logging import Logger
from threading import Lock

from arthur_client.api_bindings import ConnectorSpec, ConnectorsV1Api, ConnectorType

from connectors.azure_blob_connector import AzureBlobConnector
from connectors.big_query_connector import BigQueryConnector
from connectors.cloudflare_agents_connector import CloudflareAgentsConnector
from connectors.connector import Connector
from connectors.databricks_connector import DatabricksConnector
from connectors.gcs_connector import GCSConnector
from connectors.google_cloud_trace_connector import GoogleCloudTraceConnector
from connectors.odbc_connector import ODBCConnector
from connectors.s3_connector import S3Connector
from connectors.shield_connector import EngineInternalConnector, ShieldConnector
from connectors.snowflake_connector import SnowflakeConnector


class ConnectorConstructor:
    def __init__(self, connectors_client: ConnectorsV1Api, scope_logger: Logger):
        self.connectors_client = connectors_client
        self.scope_logger = scope_logger
        # job-scoped: constructing a connector builds a new fsspec filesystem, which is expensive
        # enough to matter when resolving images one cell at a time
        self._connectors: dict[str, Connector] = {}
        self._connectors_lock = Lock()

    def get_connector_from_spec(self, connector_id: str) -> Connector:
        with self._connectors_lock:
            if connector_id not in self._connectors:
                self._connectors[connector_id] = self._construct_connector(
                    connector_id,
                )
            return self._connectors[connector_id]

    def _construct_connector(self, connector_id: str) -> Connector:
        connector_config = self.connectors_client.get_sensitive_connector(connector_id)
        match connector_config.connector_type:
            case ConnectorType.SHIELD:
                return ShieldConnector(connector_config, self.scope_logger)
            case ConnectorType.S3:
                return S3Connector(connector_config, self.scope_logger)
            case ConnectorType.GCS:
                return GCSConnector(connector_config, self.scope_logger)
            case ConnectorType.BIGQUERY:
                return BigQueryConnector(connector_config, self.scope_logger)
            case ConnectorType.ENGINE_INTERNAL:
                return EngineInternalConnector(connector_config, self.scope_logger)
            case ConnectorType.ODBC:
                return ODBCConnector(connector_config, self.scope_logger)
            case ConnectorType.SNOWFLAKE:
                return SnowflakeConnector(connector_config, self.scope_logger)
            case ConnectorType.DATABRICKS:
                return DatabricksConnector(connector_config, self.scope_logger)
            case ConnectorType.AZUREBLOB:
                return AzureBlobConnector(connector_config, self.scope_logger)
            case ConnectorType.GOOGLE_CLOUD_TRACE:
                return GoogleCloudTraceConnector(connector_config, self.scope_logger)
            case ConnectorType.CLOUDFLARE_AGENTS:
                return CloudflareAgentsConnector(connector_config, self.scope_logger)
            case _:
                raise NotImplementedError(
                    f"Connector not available for type {connector_config.connector_type}",
                )

    def get_connectors_for_type(
        self,
        project_id: str,
        connector_type: ConnectorType,
    ) -> list[ConnectorSpec]:
        records: list[ConnectorSpec] = self.connectors_client.get_connectors(
            project_id=project_id,
            connector_type=connector_type,
            page_size=1000,
        ).records
        return records
