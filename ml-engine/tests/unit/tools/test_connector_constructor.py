import logging
from unittest.mock import Mock, patch

import pytest
from arthur_client.api_bindings import ConnectorType

from tools.connector_constructor import ConnectorConstructor

LOGGER = logging.getLogger(__name__)


# The connector class the constructor builds for each connector type the client defines
CONNECTOR_CLASSES = {
    ConnectorType.SHIELD: "ShieldConnector",
    ConnectorType.S3: "S3Connector",
    ConnectorType.GCS: "GCSConnector",
    ConnectorType.BIGQUERY: "BigQueryConnector",
    ConnectorType.ENGINE_INTERNAL: "EngineInternalConnector",
    ConnectorType.ODBC: "ODBCConnector",
    ConnectorType.SNOWFLAKE: "SnowflakeConnector",
    ConnectorType.DATABRICKS: "DatabricksConnector",
    ConnectorType.AZUREBLOB: "AzureBlobConnector",
    ConnectorType.GOOGLE_CLOUD_TRACE: "GoogleCloudTraceConnector",
}


def make_connectors_client() -> Mock:
    connector_config = Mock()
    connector_config.connector_type = ConnectorType.SHIELD
    client = Mock()
    client.get_sensitive_connector.return_value = connector_config
    return client


def shield_connector_patch() -> object:
    # a distinct object per construction, so identity assertions are meaningful
    return patch(
        "tools.connector_constructor.ShieldConnector",
        side_effect=lambda *args, **kwargs: Mock(),
    )


def test_connector_cached_per_constructor() -> None:
    client = make_connectors_client()
    constructor = ConnectorConstructor(client, LOGGER)

    with shield_connector_patch():
        first = constructor.get_connector_from_spec("c1")
        second = constructor.get_connector_from_spec("c1")

    assert first is second
    client.get_sensitive_connector.assert_called_once_with("c1")


def test_connector_cache_not_shared_between_constructors() -> None:
    client = make_connectors_client()

    with shield_connector_patch():
        first = ConnectorConstructor(client, LOGGER).get_connector_from_spec("c1")
        second = ConnectorConstructor(client, LOGGER).get_connector_from_spec("c1")

    assert first is not second
    assert client.get_sensitive_connector.call_count == 2


def test_different_connector_ids_not_cached_together() -> None:
    client = make_connectors_client()
    constructor = ConnectorConstructor(client, LOGGER)

    with shield_connector_patch():
        first = constructor.get_connector_from_spec("c1")
        second = constructor.get_connector_from_spec("c2")

    assert first is not second
    assert client.get_sensitive_connector.call_count == 2


def test_every_client_connector_type_has_a_connector() -> None:
    # A type the client gains needs a connector here, and a case below it on the
    # constructor's match would never be reached
    assert set(ConnectorType) == set(CONNECTOR_CLASSES)


@pytest.mark.parametrize("connector_type", list(ConnectorType))
def test_constructs_the_connector_for_each_type(connector_type: ConnectorType) -> None:
    # Goes through the constructor's match, so a case naming a member the client
    # does not define fails here
    client = make_connectors_client()
    client.get_sensitive_connector.return_value.connector_type = connector_type
    class_name = CONNECTOR_CLASSES[connector_type]

    with patch(f"tools.connector_constructor.{class_name}") as connector_class:
        connector = ConnectorConstructor(client, LOGGER).get_connector_from_spec("c1")

    assert connector is connector_class.return_value
