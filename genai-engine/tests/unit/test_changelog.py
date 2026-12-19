import sys
from pathlib import Path

import pytest

# changelog.py sits next to src/ rather than in it. Appended, not prepended, so the
# genai-engine root (which has an alembic/ dir) never shadows installed packages.
sys.path.append(str(Path(__file__).resolve().parents[2]))

from changelog import (  # noqa: E402
    OasdiffChange,
    build_changelog_entries,
    parse_oasdiff_changelog,
)

# Shape of `oasdiff changelog` output from oasdiff v1.11.7, the version CI installs.
# Warning blocks carry a 4th (advice) line; the header names the spec file by its local path.
SAMPLE_OASDIFF_OUTPUT = (
    "6 changes: 2 error, 2 warning, 2 info\n"
    "error\t[api-path-removed-without-deprecation] at staging.openapi.json\t\n"
    "\tin API GET /api/v2/configuration\n"
    "\t\tapi path removed without deprecation\n"
    "\n"
    "error\t[api-path-removed-without-deprecation] at staging.openapi.json\t\n"
    "\tin API POST /api/v2/configuration\n"
    "\t\tapi path removed without deprecation\n"
    "\n"
    "warning\t[response-property-enum-value-added] at /Users/someone/arthur-engine/genai-engine/new.openapi.json\t\n"
    "\tin API GET /api/v1/model_providers\n"
    "\t\tadded the new 'scaledown' enum value to the 'providers/items/provider' response property for the response status '200'\n"
    "\t\tAdding new enum values to response could be unexpected for clients, use x-extensible-enum instead.\n"
    "\n"
    "warning\t[response-property-enum-value-added] at /Users/someone/arthur-engine/genai-engine/new.openapi.json\t\n"
    "\tin API PUT /api/v1/chatbot/config\n"
    "\t\tadded the new 'scaledown' enum value to the 'model_provider' response property for the response status '200'\n"
    "\t\tAdding new enum values to response could be unexpected for clients, use x-extensible-enum instead.\n"
    "\n"
    "info\t[request-property-enum-value-added] at /Users/someone/arthur-engine/genai-engine/new.openapi.json\t\n"
    "\tin API PUT /api/v1/chatbot/config\n"
    "\t\tadded the new 'scaledown' enum value to the request property 'model_provider'\n"
    "\n"
    "info\t[api-schema-removed] \t\n"
    "\tin components/schemas\n"
    "\t\tremoved the schema 'BaseModel'\n"
    "\n"
)


@pytest.mark.unit_tests
def test_build_changelog_entries_handles_error_warning_and_info_blocks():
    assert build_changelog_entries(SAMPLE_OASDIFF_OUTPUT) == [
        "- **BREAKING CHANGE** for **URL**: /api/v2/configuration  api path removed without deprecation\n",
        "- **CHANGE** for **URL**: /api/v1/model_providers  added the new 'scaledown' enum value to the 'providers/items/provider' response property for the response status '200'\n",
        "- **CHANGE** for **URL**: /api/v1/chatbot/config  added the new 'scaledown' enum value to the 'model_provider' response property for the response status '200'\n",
        "- **CHANGE** for **URL**: /api/v1/chatbot/config  added the new 'scaledown' enum value to the request property 'model_provider'\n",
        "- **CHANGE** for Component/Schema:  removed the schema 'BaseModel'\n",
    ]


@pytest.mark.unit_tests
def test_build_changelog_entries_never_leaks_file_paths_or_advice():
    rendered = "".join(build_changelog_entries(SAMPLE_OASDIFF_OUTPUT))
    assert "/Users/" not in rendered
    assert "openapi.json" not in rendered
    assert "x-extensible-enum" not in rendered
    assert "[response-property-enum-value-added]" not in rendered


@pytest.mark.unit_tests
def test_parse_oasdiff_changelog_keeps_advice_separate():
    changes = parse_oasdiff_changelog(SAMPLE_OASDIFF_OUTPUT)
    assert len(changes) == 6
    assert changes[2] == OasdiffChange(
        level="warning",
        rule_id="response-property-enum-value-added",
        location="in API GET /api/v1/model_providers",
        message="added the new 'scaledown' enum value to the 'providers/items/provider' response property for the response status '200'",
        advice=(
            "Adding new enum values to response could be unexpected for clients, use x-extensible-enum instead.",
        ),
    )
    assert changes[4].advice == ()


@pytest.mark.unit_tests
@pytest.mark.parametrize("raw_output", ["", "\n", "\n\n"])
def test_build_changelog_entries_with_no_changes(raw_output: str):
    assert build_changelog_entries(raw_output) == []


@pytest.mark.unit_tests
def test_parse_oasdiff_changelog_rejects_unexpected_blocks():
    with pytest.raises(ValueError, match="Unexpected oasdiff changelog block"):
        parse_oasdiff_changelog(
            "1 changes: 0 error, 0 warning, 1 info\n"
            "\tin API GET /api/v1/foo\n"
            "\t\tsomething\n",
        )
