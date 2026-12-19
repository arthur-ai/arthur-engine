"""BERT F1 scores of the relevance metrics, on a live deployment.

The relevance metrics' BERTScore came from the bert-score package until engine code
(utils/bert_score.py) replaced it. The expected scores below are what bert-score 0.3.13
gave for these spans on CPU, so this test checks the replacement where unit tests
cannot: on the deployment's own hardware, GPU included, and its own model files.

Needs a deployment with ENABLE_RELEVANCE_MODELS=true and skips on one without, which it
tells by the missing reranker score. A BERT score missing while the reranker's is there
fails: the metric turns any scoring error into a missing score. The metrics run with
use_llm_judge off, so no LLM is called.
"""

import os
import random
import time

import pytest
from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import (
    ExportTraceServiceRequest,
)
from opentelemetry.proto.common.v1.common_pb2 import AnyValue, KeyValue
from opentelemetry.proto.trace.v1.trace_pb2 import ResourceSpans, ScopeSpans, Span

from schemas.metric_schemas import MetricScoreDetails
from tests.clients.base_test_client import GenaiEngineTestClientBase

# Over 512 tokens, so the model input is truncated as in production.
LONG_SYSTEM_PROMPT = " ".join(
    f"Rule {i}: items in category {i % 7} can be returned within {10 + i % 5 * 5} days "
    "if they are unopened and the receipt is kept."
    for i in range(60)
)

# (system prompt, user query, response, expected query relevance, expected response
# relevance). The expected values are bert-score 0.3.13's, rounded as the engine stores
# them.
CASES = {
    "weather": (
        "You are a helpful weather assistant.",
        "What is the weather in Paris today?",
        "It is sunny in Paris today, around 22 degrees Celsius.",
        0.667,
        0.706,
    ),
    "multilingual": (
        "Eres un asistente de programación que responde en español.",
        "¿Cómo invierto una lista en Python?",
        "Usa lista[::-1] para obtener una copia invertida, o lista.reverse() para "
        "invertirla en su lugar.",
        0.690,
        0.630,
    ),
    "long_prompt": (
        LONG_SYSTEM_PROMPT,
        "Can I get a refund forty days after buying a laptop?",
        "No. Laptops can be refunded within 30 days of purchase; after that only "
        "repairs under warranty are offered.",
        0.470,
        0.518,
    ),
}

# GPU kernels (TF32 convolutions) can move a score by a few thousandths. Reading the
# wrong model layer moves these scores by 0.01 to 0.07.
TOLERANCE = 0.005


def _llm_span_trace(task_id: str, system_prompt: str, user_query: str, response: str):
    """An OTLP trace with one LLM span carrying the three messages; returns the request
    bytes and the span's ID."""
    span = Span(
        trace_id=os.urandom(16),
        span_id=os.urandom(8),
        name="relevance_bert_score",
        kind=Span.SPAN_KIND_INTERNAL,
        start_time_unix_nano=time.time_ns(),
        end_time_unix_nano=time.time_ns() + 1_000_000_000,
    )
    attributes = {
        "openinference.span.kind": "LLM",
        "llm.model_name": "gpt-4o",
        "llm.input_messages.0.message.role": "system",
        "llm.input_messages.0.message.content": system_prompt,
        "llm.input_messages.1.message.role": "user",
        "llm.input_messages.1.message.content": user_query,
        "llm.output_messages.0.message.role": "assistant",
        "llm.output_messages.0.message.content": response,
    }
    span.attributes.extend(
        KeyValue(key=key, value=AnyValue(string_value=value))
        for key, value in attributes.items()
    )
    resource_spans = ResourceSpans(scope_spans=[ScopeSpans(spans=[span])])
    resource_spans.resource.attributes.append(
        KeyValue(key="arthur.task", value=AnyValue(string_value=task_id)),
    )
    request = ExportTraceServiceRequest(resource_spans=[resource_spans])
    return request.SerializeToString(), span.span_id.hex()


@pytest.fixture(scope="module")
def relevance_task(client: GenaiEngineTestClientBase):
    status_code, task = client.create_task(str(random.random()), is_agentic=True)
    assert status_code == 200
    for metric_type in ("QueryRelevance", "ResponseRelevance"):
        status_code, _ = client.create_task_metric(
            task_id=task.id,
            metric_type=metric_type,
            metric_name=f"BERT score {metric_type}",
            config={"use_llm_judge": False},
        )
        assert status_code == 201
    yield task
    client.delete_task(task.id)


@pytest.mark.integration_tests
@pytest.mark.parametrize("case", CASES)
def test_bert_scores_match_bert_score_package(
    client: GenaiEngineTestClientBase,
    relevance_task,
    case: str,
):
    system_prompt, user_query, response, query_expected, response_expected = CASES[case]
    trace, span_id = _llm_span_trace(
        relevance_task.id,
        system_prompt,
        user_query,
        response,
    )
    status_code, _ = client.trace_api_receive_traces(trace)
    assert status_code == 200

    status_code, span = client.trace_api_compute_span_metrics(span_id)
    assert status_code == 200, span
    scores = {}
    for result in span.metric_results:
        details = MetricScoreDetails.model_validate_json(result.details)
        scores.update(
            {
                name: relevance
                for name, relevance in (
                    ("query_relevance", details.query_relevance),
                    ("response_relevance", details.response_relevance),
                )
                if relevance is not None
            },
        )
    assert set(scores) == {"query_relevance", "response_relevance"}, scores

    if any(r.reranker_relevance_score is None for r in scores.values()):
        pytest.skip("relevance models are disabled on this deployment")
    assert scores["query_relevance"].bert_f_score == pytest.approx(
        query_expected,
        abs=TOLERANCE,
    )
    assert scores["response_relevance"].bert_f_score == pytest.approx(
        response_expected,
        abs=TOLERANCE,
    )
