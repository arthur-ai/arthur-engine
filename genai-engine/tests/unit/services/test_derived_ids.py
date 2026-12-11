import pytest

from repositories.agentic_prompts_repository import (
    session_root_span_id,
    trace_id_from_session_id,
)
from services.trace import guardrail_span_emitter
from services.trace.derived_ids import derive_span_id, derive_trace_id


@pytest.mark.unit_tests
def test_ids_follow_the_guardrail_span_recipe():
    # The guardrail span emitter derives its ids the same way; the two stay in step.
    assert derive_trace_id("id-1") == guardrail_span_emitter._derive_trace_id("id-1")
    assert derive_span_id("id-1", "prompt") == guardrail_span_emitter._derive_span_id(
        "id-1",
        "prompt",
    )
    assert derive_trace_id("id-1").hex() == "eb66c623572f8a2a5167ce017dee0541"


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
