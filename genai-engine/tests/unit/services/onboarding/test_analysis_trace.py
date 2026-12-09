"""An analysis is recorded as one trace in the Arthur system task, written once.

The analysis runs over the in-memory test database: its trace reads, default model and
task rules are the fake engine's, and its saved prompts run in-process on a fake
provider client, so each run is recorded as the LLM span a real one would be.
"""

import json
import logging
import re
import threading
import time
from types import MethodType
from typing import Any, Generator, Optional
from unittest.mock import MagicMock, patch
from uuid import uuid4

import litellm
import pytest
from arthur_common.models.llm_model_providers import ModelProvider
from fastapi import HTTPException
from sqlalchemy.orm import Session

from clients.llm.llm_client import LLMClient, LLMModelResponse
from db_models.telemetry_models import DatabaseSpan, DatabaseTraceMetadata
from repositories.agentic_prompts_repository import AgenticPromptRepository
from repositories.system_task_repository import SystemTaskRepository
from schemas.agentic_prompt_schemas import AgenticPrompt
from schemas.onboarding_schemas import OnboardingAnalysisRequest, OnboardingOutcome
from services.onboarding import analysis_service
from services.onboarding.analysis_prompts import (
    ONBOARDING_RECOMMENDATION_SYSTEM_PROMPT,
)
from services.onboarding.analysis_service import (
    ANALYSIS_NAME,
    CALLER_DISCONNECTED,
    AnalysisCancelled,
    ExternalTraceReader,
    InProcessEngine,
    OnboardingAnalysis,
    OnboardingAnalysisService,
    Progress,
    TaskTraceReader,
)
from services.onboarding.result import PLAN_LINE
from services.trace.internal_trace_service import InternalTraceService
from tests.clients.base_test_client import override_get_db_session
from tests.unit.services.onboarding.analysis_fixtures import (
    NOW,
    SURE,
    TASK_ID,
    ThreeStepEngine,
    _recommendation,
    _rows,
)
from utils.constants import ARTHUR_SYSTEM_TASK_ID

pytestmark = pytest.mark.unit_tests

GET_CLIENT = (
    "repositories.agentic_prompts_repository.ModelProviderRepository"
    ".get_model_provider_client"
)
READ_LINE_START = "Found "


@pytest.fixture
def db_session() -> Generator[Session, None, None]:
    session = override_get_db_session()
    SystemTaskRepository(session).initialize_system_tasks()
    yield session
    session.close()


def _on_default_model(_: AgenticPromptRepository, prompt: AgenticPrompt) -> Any:
    """The seeded prompts run on the default model; here, gpt-4o."""
    return prompt.model_copy(
        update={"model_name": "gpt-4o", "model_provider": ModelProvider.OPENAI},
    )


def _client(error: Optional[Exception] = None) -> LLMClient:
    """A provider client answering each onboarding prompt as the fake engine would."""
    client = LLMClient(provider=ModelProvider.OPENAI, api_key="key")

    def completion(**kwargs: Any) -> LLMModelResponse:
        if error is not None:
            raise error
        system = kwargs["messages"][0]["content"]
        content = (
            _recommendation()
            if system.startswith(ONBOARDING_RECOMMENDATION_SYSTEM_PROMPT[:60])
            else json.dumps(SURE)
        )
        response = litellm.ModelResponse(
            choices=[{"message": {"role": "assistant", "content": content}}],
            usage={"prompt_tokens": 100, "completion_tokens": 20, "total_tokens": 120},
        )
        return LLMModelResponse(response=response, cost="0.0125")

    client.completion = MagicMock(side_effect=completion)  # type: ignore[method-assign]
    return client


class _Analysis:
    """One analysis of fixture traces through the service, writing its trace to the
    test database under a session id of its own."""

    def __init__(self, db_session: Session, rows: list[dict[str, Any]]) -> None:
        self.db_session = db_session
        self.session_id = f"onboarding_analysis:{uuid4()}"
        self.cancelled = threading.Event()
        self.logger = logging.Logger("test-onboarding-trace", level=logging.INFO)
        task = MagicMock(id=TASK_ID)
        self.analysis: OnboardingAnalysis = OnboardingAnalysisService(
            db_session,
            task,
        ).analysis(self.request(), self.logger, self.cancelled)
        self.analysis.now = lambda: NOW
        fake = ThreeStepEngine(rows)
        engine = self.analysis.engine
        engine.get = fake.get  # type: ignore[method-assign]
        engine.default_model = fake.default_model  # type: ignore[method-assign]
        engine.task_rules = lambda task_id: []  # type: ignore[method-assign]
        self.client = _client()

    # These tests are about the saved prompts, run one after another; the tool
    # loop's trace has a test of its own below.
    explore = False

    def request(self) -> OnboardingAnalysisRequest:
        return OnboardingAnalysisRequest(
            session_id=self.session_id,
            connector_id="connector-1",
            sample_size=500,
            min_traces=1,
            explore=self.explore,
        )

    def cancel_when(self, line_starts: str) -> None:
        """Stop listening once the analysis says a line starting so."""
        cancelled = self.cancelled

        class Cancel(logging.Handler):
            def emit(self, record: logging.LogRecord) -> None:
                if record.getMessage().startswith(line_starts):
                    cancelled.set()

        self.logger.addHandler(Cancel())

    def run(self) -> Any:
        with (
            patch(GET_CLIENT, return_value=self.client),
            patch.object(
                AgenticPromptRepository,
                "_with_resolved_model",
                _on_default_model,
            ),
        ):
            return self.analysis.run(self.request())

    def spans(self) -> list[DatabaseSpan]:
        [root] = (
            self.db_session.query(DatabaseSpan)
            .filter(DatabaseSpan.session_id == self.session_id)
            .filter(DatabaseSpan.parent_span_id.is_(None))
            .all()
        )
        return (
            self.db_session.query(DatabaseSpan)
            .filter(DatabaseSpan.trace_id == root.trace_id)
            .all()
        )


def _delete_trace(db_session: Session, session_id: str) -> None:
    trace_ids = {
        s.trace_id
        for s in db_session.query(DatabaseSpan).filter(
            DatabaseSpan.session_id == session_id,
        )
    }
    db_session.query(DatabaseSpan).filter(DatabaseSpan.trace_id.in_(trace_ids)).delete(
        synchronize_session=False,
    )
    db_session.query(DatabaseTraceMetadata).filter(
        DatabaseTraceMetadata.trace_id.in_(trace_ids),
    ).delete(synchronize_session=False)
    db_session.commit()


@pytest.fixture
def analysis(db_session: Session) -> Generator[_Analysis, None, None]:
    run = _Analysis(db_session, _rows())
    yield run
    _delete_trace(db_session, run.session_id)


def _root(spans: list[DatabaseSpan]) -> DatabaseSpan:
    [root] = [s for s in spans if s.parent_span_id is None]
    return root


def _attributes(span: DatabaseSpan) -> dict[str, Any]:
    attributes: dict[str, Any] = span.raw_data["attributes"]
    return attributes


def test_a_run_is_one_trace_with_an_agent_root_its_steps_and_its_prompt_runs(
    analysis: _Analysis,
) -> None:
    flushes = MagicMock(wraps=analysis.analysis.tracer.flush)  # type: ignore[union-attr]
    analysis.analysis.tracer.flush = flushes  # type: ignore[union-attr, method-assign]

    result = analysis.run()

    assert result.outcome == OnboardingOutcome.COMPLETED
    flushes.assert_called_once()
    spans = analysis.spans()
    root = _root(spans)
    assert (root.span_name, root.span_kind, root.status_code) == (
        ANALYSIS_NAME,
        "AGENT",
        "Ok",
    )
    assert root.task_id == ARTHUR_SYSTEM_TASK_ID
    # The session id is an attribute; the trace id is the tracer's own, random one.
    assert root.session_id == analysis.session_id
    steps = {s.span_name: s for s in spans if s.span_kind == "CHAIN"}
    assert set(steps) == {"read", "outline", "understand", "recommend"}
    assert {s.parent_span_id for s in steps.values()} == {root.span_id}
    llm = {s.span_name: s for s in spans if s.span_kind == "LLM"}
    assert set(llm) == {"onboarding_understand", "onboarding_recommendation"}
    # Each prompt run sits under the step that made it.
    assert llm["onboarding_understand"].parent_span_id == steps["understand"].span_id
    assert llm["onboarding_recommendation"].parent_span_id == (
        steps["recommend"].span_id
    )
    assert len(spans) == 1 + 4 + 2
    metadata = analysis.db_session.get(DatabaseTraceMetadata, root.trace_id)
    assert metadata is not None and metadata.span_count == len(spans)
    output = _attributes(root)["output"]["value"]
    assert output["llm_calls"] == 2
    assert output["cost_usd"] == pytest.approx(0.025)
    assert _attributes(root)["input"]["value"] == {
        "agent_task_id": TASK_ID,
        "connector_id": "connector-1",
        "sample_size": 500,
    }


def test_a_prompt_run_is_recorded_with_what_was_sent_its_reply_tokens_and_cost(
    analysis: _Analysis,
) -> None:
    analysis.run()

    [span] = [s for s in analysis.spans() if s.span_name == "onboarding_understand"]
    assert span.status_code == "Ok"
    assert (span.prompt_token_count, span.completion_token_count) == (100, 20)
    assert span.total_token_count == 120
    attributes = _attributes(span)
    assert "gpt-4o" in json.dumps(attributes)
    assert attributes["llm"]["cost"]["total"] == pytest.approx(0.0125)
    assert attributes["metadata"]["prompt_name"] == "onboarding_understand"
    # What the provider was sent, every variable in full, and what came back.
    [call] = [
        c
        for c in analysis.client.completion.call_args_list  # type: ignore[attr-defined]
        if not c.kwargs["messages"][0]["content"].startswith(
            ONBOARDING_RECOMMENDATION_SYSTEM_PROMPT[:60],
        )
    ]
    assert attributes["input"]["value"] == {"messages": call.kwargs["messages"]}
    assert attributes["output"]["value"] == SURE


def test_a_failed_prompt_run_is_recorded_with_its_error_type_only(
    analysis: _Analysis,
) -> None:
    analysis.client = _client(HTTPException(status_code=413, detail="the user's text"))

    result = analysis.run()

    assert [s.kind for s in result.report.skipped] == ["analysis_could_not_run"]
    spans = analysis.spans()
    failed = [s for s in spans if s.span_kind == "LLM"]
    # The required call and its one retry.
    assert len(failed) == 2
    for span in failed:
        assert span.status_code == "Error"
        assert "HTTPException 413" in json.dumps(span.raw_data)
        assert "user's text" not in json.dumps(span.raw_data)
    [understand] = [s for s in spans if s.span_name == "understand"]
    assert understand.status_code == "Error"


def test_too_few_traces_makes_no_model_call(db_session: Session) -> None:
    run = _Analysis(db_session, [])
    try:
        result = run.run()
        spans = run.spans()
        steps = [s.span_name for s in spans if s.span_kind == "CHAIN"]
        root_status = _root(spans).status_code
    finally:
        _delete_trace(db_session, run.session_id)

    assert result.outcome == OnboardingOutcome.INSUFFICIENT_TRACES
    run.client.completion.assert_not_called()  # type: ignore[attr-defined]
    assert steps == ["read"]
    assert root_status == "Ok"


def test_a_failure_ends_the_root_with_its_type_and_still_writes_the_trace(
    analysis: _Analysis,
) -> None:
    analysis.analysis.engine.get = MagicMock(  # type: ignore[method-assign]
        side_effect=RuntimeError("customer text from a trace"),
    )

    with pytest.raises(RuntimeError):
        analysis.run()

    spans = analysis.spans()
    root = _root(spans)
    assert root.status_code == "Error"
    assert "RuntimeError" in json.dumps(root.raw_data)
    assert "customer text" not in json.dumps(root.raw_data)
    assert _attributes(root)["output"]["value"]["outcome"] == "failed"


@pytest.mark.parametrize(
    ("line", "steps", "calls"),
    [
        # After the read: no model call at all.
        (READ_LINE_START, ["read"], 0),
        # After understanding: no recommendation.
        ("Matching", ["read", "outline", "understand"], 1),
    ],
)
def test_a_caller_that_stops_listening_stops_the_analysis_at_the_next_step(
    analysis: _Analysis,
    line: str,
    steps: list[str],
    calls: int,
) -> None:
    analysis.cancel_when(line)
    flushes = MagicMock(wraps=analysis.analysis.tracer.flush)  # type: ignore[union-attr]
    analysis.analysis.tracer.flush = flushes  # type: ignore[union-attr, method-assign]

    with pytest.raises(AnalysisCancelled):
        analysis.run()

    assert analysis.client.completion.call_count == calls  # type: ignore[attr-defined]
    flushes.assert_called_once()
    spans = analysis.spans()
    root = _root(spans)
    assert root.status_code == "Error"
    assert CALLER_DISCONNECTED in json.dumps(root.raw_data)
    assert sorted(s.span_name for s in spans if s.span_kind == "CHAIN") == sorted(
        steps,
    )


def test_the_reader_reads_only_the_task_it_was_started_for(
    db_session: Session,
) -> None:
    reader = TaskTraceReader(db_session, MagicMock(id=TASK_ID))
    params = {"page": 0, "page_size": 10}

    listed = reader.get("/api/v1/traces", {**params, "task_ids": TASK_ID})
    assert (listed["count"], listed["traces"]) == (0, [])
    with pytest.raises(PermissionError):
        reader.get("/api/v1/traces", {**params, "task_ids": str(uuid4())})
    with pytest.raises(ValueError):
        reader.get("/api/v1/traces", {**params, "task_ids": TASK_ID, "user_ids": "u"})
    # A trace of another task is not found in this one.
    with pytest.raises(LookupError):
        reader.get(f"/api/v1/traces/{uuid4().hex}", {})
    with pytest.raises(ValueError):
        reader.get("/api/v1/tasks", {})


def test_a_trace_reader_answers_with_the_trace_routes_json(
    db_session: Session,
) -> None:
    tracer = InternalTraceService(
        db_session,
        task_id=TASK_ID,
        service_name="test onboarding reader",
    )
    root = tracer.start_agent_span(name="support_agent", agent_name="support_agent")
    tracer.end_span(root)
    tracer.flush()
    trace_id = root.trace_id.hex()
    reader = TaskTraceReader(db_session, MagicMock(id=TASK_ID, org_id=None))
    try:
        listed = reader.get(
            "/api/v1/traces",
            {"task_ids": TASK_ID, "page": 0, "page_size": 10},
        )
        spans = reader.get(
            "/api/v1/traces/spans",
            {"task_ids": TASK_ID, "page": 0, "page_size": 10},
        )
        whole = reader.get(f"/api/v1/traces/{trace_id}", {})
    finally:
        db_session.query(DatabaseSpan).filter(
            DatabaseSpan.trace_id == trace_id,
        ).delete(synchronize_session=False)
        db_session.query(DatabaseTraceMetadata).filter(
            DatabaseTraceMetadata.trace_id == trace_id,
        ).delete(synchronize_session=False)
        db_session.commit()

    assert listed["count"] == 1
    assert listed["traces"][0]["trace_id"] == trace_id
    assert [s["span_name"] for s in spans["spans"]] == ["support_agent"]
    assert [s["span_name"] for s in whole["root_spans"]] == ["support_agent"]


def external_trace(
    trace_id: str,
    start: str,
    spans: list[dict[str, Any]],
) -> dict[str, Any]:
    """A trace as the ML engine's connectors return it: its spans flat."""
    return {
        "trace_id": trace_id,
        "session_id": "session-1",
        "start_time": start,
        "end_time": start,
        "span_count": len(spans),
        "spans": [
            {
                "id": span["span_id"],
                "trace_id": trace_id,
                "session_id": "session-1",
                "raw_data": {},
                "created_at": span["start_time"],
                "updated_at": span["end_time"],
                **span,
            }
            for span in spans
        ],
    }


EXTERNAL_TRACES = [
    external_trace(
        "trace-new",
        "2026-12-08T12:00:00+00:00",
        [
            {
                "span_id": "agent",
                "parent_span_id": None,
                "span_kind": "AGENT",
                "span_name": "invoke_agent order_helper",
                "status_code": "Unset",
                "start_time": "2026-12-08T12:00:00+00:00",
                "end_time": "2026-12-08T12:00:03+00:00",
            },
            {
                "span_id": "tool",
                "parent_span_id": "agent",
                "span_kind": "TOOL",
                "span_name": "execute_tool get_order_status",
                "status_code": "Error",
                "start_time": "2026-12-08T12:00:01+00:00",
                "end_time": "2026-12-08T12:00:02+00:00",
                "raw_data": {"attributes": {"tool": {"name": "get_order_status"}}},
            },
        ],
    ),
    external_trace(
        "trace-old",
        "2026-10-01T12:00:00+00:00",
        [
            {
                "span_id": "old",
                "parent_span_id": None,
                "span_kind": "AGENT",
                "span_name": "invoke_agent order_helper",
                "status_code": "Unset",
                "start_time": "2026-10-01T12:00:00+00:00",
                "end_time": "2026-10-01T12:00:01+00:00",
            },
        ],
    ),
]


def test_an_external_reader_answers_the_trace_routes_from_the_traces_sent() -> None:
    reader = ExternalTraceReader(EXTERNAL_TRACES)
    window = {
        "task_ids": "",
        "page": 0,
        "page_size": 10,
        "start_time": "2026-12-01T00:00:00.000000Z",
        "end_time": "2026-12-09T00:00:00.000000Z",
    }

    listed = reader.get("/api/v1/traces", window)
    spans = reader.get("/api/v1/traces/spans", window)
    whole = reader.get("/api/v1/traces/trace-new", {})

    assert listed["count"] == 1
    assert [t["trace_id"] for t in listed["traces"]] == ["trace-new"]
    assert "spans" not in listed["traces"][0]
    # A trace matches a filter when one of its spans does
    assert (
        reader.get("/api/v1/traces", {**window, "status_code": "Error"})["count"] == 1
    )
    assert reader.get("/api/v1/traces", {**window, "span_types": "LLM"})["count"] == 0
    # Newest first, without raw data, with what the span list derives
    assert [s["span_id"] for s in spans["spans"]] == ["tool", "agent"]
    assert "raw_data" not in spans["spans"][0]
    assert spans["spans"][0]["tool_name"] == "get_order_status"
    assert spans["spans"][0]["duration_ms"] == 1000.0
    assert spans["spans"][0]["session_id"] == "session-1"
    [root] = whole["root_spans"]
    assert root["span_id"] == "agent"
    assert [child["span_id"] for child in root["children"]] == ["tool"]


def test_an_external_reader_refuses_what_the_analysis_does_not_read() -> None:
    reader = ExternalTraceReader(EXTERNAL_TRACES)

    with pytest.raises(ValueError):
        reader.get("/api/v1/traces", {"page": 0, "page_size": 10, "user_ids": "u"})
    with pytest.raises(LookupError):
        reader.get("/api/v1/traces/trace-missing", {})
    with pytest.raises(ValueError):
        reader.get("/api/v1/tasks", {})


def test_traces_sent_with_the_request_have_no_task_rules(db_session: Session) -> None:
    engine = InProcessEngine(
        db_session,
        None,
        MagicMock(),
        reader=ExternalTraceReader(EXTERNAL_TRACES),
    )

    assert engine.task_rules("") == []
    assert engine.get("/api/v1/traces/trace-old", {})["trace_id"] == "trace-old"


def _streamed_by(analysis: _Analysis) -> OnboardingAnalysisService:
    """A service whose stream runs `analysis`, told the stream's logger and signal."""

    def prepared(
        _: OnboardingAnalysisService,
        request: OnboardingAnalysisRequest,
        logger: logging.Logger,
        cancelled: threading.Event,
    ) -> OnboardingAnalysis:
        for handler in analysis.logger.handlers:
            logger.addHandler(handler)
        analysis.analysis.logger = logger
        analysis.analysis.cancelled = cancelled
        analysis.cancelled = cancelled
        return analysis.analysis

    service = OnboardingAnalysisService(analysis.db_session, MagicMock(id=TASK_ID))
    service.analysis = MethodType(prepared, service)  # type: ignore[method-assign]
    return service


def _events(chunks: list[str]) -> list[tuple[str, dict[str, Any]]]:
    events = []
    for chunk in chunks:
        kind, data = chunk.strip().split("\n")
        events.append((kind.removeprefix("event: "), json.loads(data[len("data: ") :])))
    return events


@pytest.mark.asyncio
async def test_the_stream_says_each_line_beats_while_a_read_is_slow_then_the_result(
    analysis: _Analysis,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    serve = analysis.analysis.engine.get

    def slow(path: str, params: Any) -> Any:
        time.sleep(0.06)
        return serve(path, params)

    analysis.analysis.engine.get = slow  # type: ignore[method-assign]
    real_progress = Progress
    monkeypatch.setattr(
        analysis_service,
        "Progress",
        lambda logger: real_progress(logger, every=0.02),
    )
    service = _streamed_by(analysis)

    with (
        patch(GET_CLIENT, return_value=analysis.client),
        patch.object(
            AgenticPromptRepository,
            "_with_resolved_model",
            _on_default_model,
        ),
    ):
        events = _events([c async for c in service.stream(analysis.request())])

    kinds = [kind for kind, _ in events]
    assert kinds[0] == "progress" and events[0][1] == {
        "line": PLAN_LINE,
        "level": "info",
    }
    assert kinds[-1] == "result"
    assert events[-1][1]["outcome"] == "completed"
    assert "heartbeat" in kinds
    said = [data["line"] for kind, data in events if kind == "progress"]
    for kind, data in events:
        if kind == "heartbeat":
            line, _, mark = data["line"].rpartition(" (still working, ")
            assert line in said and re.fullmatch(r"\d+:\d\d\)", mark), data
    assert said[-1] == "Done."


@pytest.mark.asyncio
async def test_a_caller_that_goes_stops_the_streamed_analysis_before_any_model_call(
    analysis: _Analysis,
) -> None:
    serve = analysis.analysis.engine.get
    service = _streamed_by(analysis)

    def held(path: str, params: Any) -> Any:
        # The read waits until the caller has gone.
        assert analysis.cancelled.wait(5)
        return serve(path, params)

    analysis.analysis.engine.get = held  # type: ignore[method-assign]
    flushes = MagicMock(wraps=analysis.analysis.tracer.flush)  # type: ignore[union-attr]
    analysis.analysis.tracer.flush = flushes  # type: ignore[union-attr, method-assign]

    with patch(GET_CLIENT, return_value=analysis.client):
        stream = service.stream(analysis.request())
        [(kind, data)] = _events([await anext(stream)])
        # The caller goes: the stream is closed, and returns once the analysis has.
        await stream.aclose()

    assert (kind, data["line"]) == ("progress", PLAN_LINE)
    analysis.client.completion.assert_not_called()  # type: ignore[attr-defined]
    flushes.assert_called_once()
    root = _root(analysis.spans())
    assert root.status_code == "Error"
    assert CALLER_DISCONNECTED in json.dumps(root.raw_data)


class _AgentAnalysis(_Analysis):
    explore = True


def test_the_tool_loop_is_one_agent_turn_with_no_steps_between(
    db_session: Session,
) -> None:
    run = _AgentAnalysis(db_session, _rows())
    answer = json.dumps({**SURE, **json.loads(_recommendation())})

    def completion(**kwargs: Any) -> LLMModelResponse:
        response = litellm.ModelResponse(
            choices=[{"message": {"role": "assistant", "content": answer}}],
            usage={"prompt_tokens": 100, "completion_tokens": 20, "total_tokens": 120},
        )
        return LLMModelResponse(response=response, cost="0.0125")

    run.client.completion = MagicMock(side_effect=completion)  # type: ignore[method-assign]
    try:
        result = run.run()

        assert result.outcome == OnboardingOutcome.COMPLETED
        spans = run.spans()
        root = _root(spans)
        assert (root.span_name, root.span_kind) == (ANALYSIS_NAME, "AGENT")
        # Under the root: model calls (and tool calls, when the model makes any),
        # as a coding agent's turn is recorded. No CHAIN step sits between.
        others = [s for s in spans if s is not root]
        assert others and {s.span_kind for s in others} <= {"LLM", "TOOL"}
        assert all(s.parent_span_id == root.span_id for s in others)
        # What the steps before the model counted is on the root.
        output = _attributes(root)["output"]["value"]
        output = json.loads(output) if isinstance(output, str) else output
        assert output["read"]["traces"] > 0 and "outline" in output
    finally:
        _delete_trace(db_session, run.session_id)
