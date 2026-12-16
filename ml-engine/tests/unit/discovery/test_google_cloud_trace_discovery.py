import logging
from datetime import datetime, timedelta, timezone
from unittest.mock import Mock

import pytest
from google.api_core.exceptions import PermissionDenied

from connectors.google_cloud_trace_connector import TraceAgent
from discovery import source_connectors
from discovery.cloud.google_cloud_trace.connector import (
    ALLOW_ADC_ENV_VAR,
    GoogleCloudTraceDiscoveryConnector,
)
from job_executors.discovery_scan import DiscoveryConfigurationError

logger = logging.getLogger("job_logger")
NOW = datetime(2026, 12, 15, 12, tzinfo=timezone.utc)
SEEN = NOW - timedelta(hours=2)


def scan(connector: GoogleCloudTraceDiscoveryConnector, fields: dict) -> list:
    batches = connector.scan(Mock(), 24, {}, fields, logger)
    return [record for batch in batches for record in batch]


@pytest.fixture(autouse=True)
def allow_adc(monkeypatch):
    monkeypatch.setenv(ALLOW_ADC_ENV_VAR, "true")


def test_reports_each_agent_with_where_its_traces_are():
    trace_connector = Mock()
    trace_connector.list_agents.return_value = [
        TraceAgent(
            locator="shop-prod/us-central1/231307834548027392",
            name="contoso_support",
            last_seen=SEEN,
            service_names=["shop-prod/us-central1/231307834548027392"],
        ),
        TraceAgent(locator="order_helper", name="order_helper", last_seen=SEEN),
    ]
    factory = Mock(return_value=trace_connector)
    connector = GoogleCloudTraceDiscoveryConnector(factory, clock=lambda: NOW)

    engine, named = scan(connector, {"project_ids": "shop-prod"})

    factory.assert_called_once_with("shop-prod", None, logger)
    # At least a week of traces is read, whatever the scan's lookback
    trace_connector.list_agents.assert_called_once_with(NOW - timedelta(days=7), NOW)

    # An Agent Runtime agent shares its agent engine key with Vertex AI discovery
    assert engine.external_id == "shop-prod/us-central1/231307834548027392"
    assert engine.service_names == ["shop-prod/us-central1/231307834548027392"]
    address = engine.creation_source.address
    assert (address.instance, address.scope, address.resource_id) == (
        "shop-prod",
        "us-central1",
        "shop-prod/us-central1/231307834548027392",
    )

    assert named.external_id == "shop-prod/order_helper"
    assert named.service_names == []
    assert named.creation_source.address.resource_id == "order_helper"
    assert named.creation_source.vendor == "google_cloud_trace"
    # Each says where its traces can be read
    assert [
        (r.creation_source.trace_source.connector_type, r.creation_source.trace_source.locator)
        for r in (engine, named)
    ] == [
        ("google_cloud_trace", "shop-prod/us-central1/231307834548027392"),
        ("google_cloud_trace", "order_helper"),
    ]
    # Read with the source's key, in the agent's project
    trace_source = named.creation_source.trace_source
    assert trace_source.connector_fields == {"project_id": "shop-prod"}
    assert trace_source.secret_fields == {"credentials": "service_account_key"}


def test_skips_a_denied_project_unless_the_source_named_it():
    allowed, denied = Mock(), Mock()
    allowed.list_agents.return_value = [
        TraceAgent(locator="order_helper", name="order_helper", last_seen=SEEN)
    ]
    denied.list_agents.side_effect = PermissionDenied("no")
    connectors = {"shop-prod": allowed, "shop-dev": denied}
    connector = GoogleCloudTraceDiscoveryConnector(
        lambda project, credentials, log: connectors[project],
        clock=lambda: NOW,
        project_lister=Mock(return_value=["shop-dev", "shop-prod"]),
    )

    records = scan(connector, {"organization_id": "123456789012"})

    assert [r.external_id for r in records] == ["shop-prod/order_helper"]
    assert [d.scope for d in connector.denied_scopes()] == ["projects/shop-dev"]

    with pytest.raises(PermissionDenied):
        scan(
            GoogleCloudTraceDiscoveryConnector(
                lambda project, credentials, log: connectors[project],
                clock=lambda: NOW,
            ),
            {"project_ids": "shop-prod, shop-dev"},
        )


def test_reads_every_project_under_an_organization_less_the_excluded():
    trace_connector = Mock()
    trace_connector.list_agents.return_value = []
    factory = Mock(return_value=trace_connector)
    lister = Mock(return_value=["shop-prod", "shop-dev"])
    connector = GoogleCloudTraceDiscoveryConnector(
        factory, clock=lambda: NOW, project_lister=lister
    )

    scan(
        connector,
        {"organization_id": "123456789012", "exclude_project_ids": "shop-dev"},
    )

    lister.assert_called_once_with("organizations/123456789012", (), None)
    assert [c.args[0] for c in factory.call_args_list] == ["shop-prod"]


def test_needs_a_scope():
    connector = GoogleCloudTraceDiscoveryConnector(Mock(), clock=lambda: NOW)
    with pytest.raises(DiscoveryConfigurationError):
        scan(connector, {})


def test_is_registered():
    assert source_connectors()["google_cloud_trace"] is GoogleCloudTraceDiscoveryConnector
