import pytest

from repositories.agentic_prompts_repository import (
    session_root_span_id,
    trace_id_from_session_id,
)
from services.trace.derived_ids import derive_span_id, derive_trace_id


@pytest.mark.unit_tests
def test_guardrail_ids_are_unchanged():
    # Pinned bytes: guardrail traces already stored keep their ids.
    assert derive_trace_id("inference-1").hex() == "6b6143b826a277092b953b58037e2bc9"
    assert derive_span_id("inference-1", "prompt").hex() == "e7254814b62ed12e"


@pytest.mark.unit_tests
def test_session_trace_id_depends_only_on_the_session_id():
    assert trace_id_from_session_id("session-a") == trace_id_from_session_id(
        "session-a",
    )
    assert trace_id_from_session_id("session-a") != trace_id_from_session_id(
        "session-b",
    )
    assert len(trace_id_from_session_id("session-a")) == 16


@pytest.mark.unit_tests
def test_session_root_span_id_is_the_root_part_of_the_session():
    assert session_root_span_id("session-a") == derive_span_id("session-a", "root")
    assert session_root_span_id("session-a") != session_root_span_id("session-b")
    assert len(session_root_span_id("session-a")) == 8
