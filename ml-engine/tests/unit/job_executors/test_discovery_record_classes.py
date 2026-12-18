"""What a discovery record can say was found, and every place that has to agree on it.

A class is a value of `RecordClass`. Adding one is: the value, a `NonAgentRecord`
subclass naming it, its outcome field in `PUBLISHED_FIELDS`, and `REPORTS` on each
connector that produces it. The sinks, Test Connection and the event type follow from
the class. These tests fail on whichever of those is missed, and on an ai-detection-spec
release whose catalog names a class this engine has no record for.
"""

from discovery import standalone_connectors
from discovery.catalog import CATALOG_CLASSES
from discovery.endpoint.records import INVENTORY_REPORTS
from job_executors.discovery_scan import (
    PUBLISHED_FIELDS,
    NonAgentRecord,
    RecordClass,
)
from standalone.sinks.common import event_type

# The sources that read machines' inventories, and so report whatever the catalog lists.
INVENTORY_VENDORS = {"jamf_pro", "gcp_compute_engine", "aws_ec2", "local"}


def _record_types() -> dict[RecordClass, type[NonAgentRecord]]:
    found: dict[RecordClass, type[NonAgentRecord]] = {}
    pending = list(NonAgentRecord.__subclasses__())
    while pending:
        cls = pending.pop()
        pending.extend(cls.__subclasses__())
        assert cls.RECORD_CLASS not in found, f"two record types for {cls.RECORD_CLASS}"
        found[cls.RECORD_CLASS] = cls
    return found


def test_every_class_the_catalog_names_is_a_record_class() -> None:
    """An ai-detection-spec release that adds a list fails here, at vendoring, rather
    than its findings being dropped by an engine with no record to carry them."""
    assert set(CATALOG_CLASSES) <= {c.value for c in RecordClass}


def test_an_inventory_source_reports_every_class_the_catalog_names() -> None:
    assert INVENTORY_REPORTS == {RecordClass(c) for c in CATALOG_CLASSES}
    for vendor in INVENTORY_VENDORS:
        assert standalone_connectors()[vendor].REPORTS == INVENTORY_REPORTS, vendor


def test_every_class_but_an_agent_has_one_record_type() -> None:
    """The agent's record is arthur-common's. Every other class is a `NonAgentRecord`,
    which is what keeps it off the Platform's tasks and out of a preview."""
    assert set(_record_types()) == set(RecordClass) - {RecordClass.AGENT}


def test_every_class_but_an_agent_has_an_outcome_count() -> None:
    """The agents' count is `records_published`, which predates the classes."""
    assert set(PUBLISHED_FIELDS) == set(RecordClass) - {RecordClass.AGENT}
    assert len(set(PUBLISHED_FIELDS.values())) == len(PUBLISHED_FIELDS)


def test_each_class_is_an_event_type_of_its_own() -> None:
    """What Deckard and every SIEM search by: the three names that predate the classes
    keep their spelling."""
    assert {c: event_type(c) for c in RecordClass} == {
        RecordClass.AGENT: "arthur.discovery.agent",
        RecordClass.AGENT_FRAMEWORK: "arthur.discovery.agent_framework",
        RecordClass.MCP_SERVER: "arthur.discovery.mcp_server",
    }


def test_every_connector_declares_what_it_reports() -> None:
    """Without it a destination cannot tell a source that found no MCP server from one
    that cannot see any."""
    for vendor, connector in standalone_connectors().items():
        reports = getattr(connector, "REPORTS", None)
        assert isinstance(reports, frozenset) and reports, vendor
        assert all(isinstance(c, RecordClass) for c in reports), vendor
