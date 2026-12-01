import json
from typing import Any

import pytest

from job_executors.onboarding_evidence import record_trace, tool_identity


def _span(kind: str, name: str, **attrs: Any) -> dict[str, Any]:
    return {"span_kind": kind, "span_name": name, "raw_data": {"attributes": attrs}}


def _llm_given(*names: str) -> dict[str, Any]:
    tools = [
        {"tool": {"json_schema": json.dumps({"type": "function", "function": {"name": n}})}}
        for n in names
    ]
    return _span("LLM", "chat", llm={"tools": tools})


@pytest.mark.parametrize(
    "span, expected",
    [
        # OpenInference, LlamaIndex, MCP: one span name for every tool, the tool in tool.name.
        (_span("TOOL", "mcp.call_tool", tool={"name": "kubernetes__rollout_restart"}), "kubernetes__rollout_restart"),
        (_span("TOOL", "FunctionTool.acall", tool={"name": "buscar_poliza"}), "buscar_poliza"),
        # Vercel AI SDK.
        (_span("TOOL", "ai.toolCall", ai={"toolCall": {"name": "trackOrder"}}), "trackOrder"),
        # Bedrock: an empty tool.name, the called function in the tool message.
        (
            _span(
                "TOOL",
                "action_group",
                tool={"name": ""},
                llm={"input_messages": [{"message": {"role": "tool", "tool_calls": [{"tool_call": {"function": {"name": "create_work_order"}}}]}}]},
            ),
            "create_work_order",
        ),
        # Bedrock with no function name at all: the action's verb and API path.
        (
            _span("TOOL", "action_group", tool={"name": ""}, metadata={"verb": "GET", "api_path": "/tenants/{tenantId}/balance"}),
            "GET /tenants/{tenantId}/balance",
        ),
        # A plain TOOL span: its name.
        (_span("TOOL", "lookup_order"), "lookup_order"),
        # An in-house UNKNOWN span that says which tool it ran.
        (_span("UNKNOWN", "tool:get_shipment", tool="get_shipment"), "get_shipment"),
        # A CHAIN step with no tool attributes is not a tool.
        (_span("CHAIN", "tools"), None),
        (_span("LLM", "chat", tool={"name": "x"}), None),
    ],
)
def test_a_tool_is_named_by_its_attributes_and_the_span_name_last(
    span: dict[str, Any], expected: str | None
) -> None:
    assert tool_identity(span, span["raw_data"]["attributes"], set()) == expected


def test_an_untyped_step_named_after_a_tool_the_model_was_given_is_a_tool() -> None:
    spans = [_llm_given("reassign_driver"), _span("CHAIN", "reassign_driver"), _span("CHAIN", "planner.step")]

    record = record_trace("t1", None, None, spans, lambda raw: raw)

    assert record.tools == frozenset({"reassign_driver"})


def test_a_trace_counts_each_tool_behind_one_span_name() -> None:
    spans = [
        _span("TOOL", "mcp.call_tool", tool={"name": "kubernetes__get_pods"}),
        _span("TOOL", "mcp.call_tool", tool={"name": "pagerduty__ack"}),
    ]

    record = record_trace("t1", None, None, spans, lambda raw: raw)

    assert record.tools == frozenset({"kubernetes__get_pods", "pagerduty__ack"})


def test_a_guard_span_names_its_validators_and_an_evaluator_its_evaluator() -> None:
    spans = [
        _span(
            "GUARDRAIL",
            "input_guard",
            metadata={"guard": "benefits-input", "validators": ["DetectPII", "ToxicLanguage"]},
        ),
        _span("EVALUATOR", "faithfulness_eval", metadata={"evaluator": "faithfulness_eval"}),
    ]

    record = record_trace("t1", None, None, spans, lambda raw: raw)

    assert record.guardrails == frozenset(
        {"input_guard", "benefits-input", "DetectPII", "ToxicLanguage", "faithfulness_eval"}
    )
    assert record.evaluator_spans == 1


def test_a_tool_the_labels_could_not_tell_about_is_read_from_its_calls() -> None:
    import logging

    from job_executors.onboarding_evidence import Labels, ToolLabel
    from job_executors.onboarding_hybrid import Calls, Collector, read_unsure_tools
    from job_executors.onboarding_insights import PromptCompletion

    class Engine:
        def __init__(self) -> None:
            self.seen: list[str] = []

        def run_prompt_variables(self, prompt: str, variables: dict) -> PromptCompletion:
            self.seen.append(variables["calls"])
            reply = {"touches_people_data": "no", "changes_things": "yes", "reaches_outside": "cannot_tell"}
            return PromptCompletion(content=json.dumps(reply), cost_usd=0.01)

    collector = Collector(lambda raw: raw, keep_readers=True)
    span = _span("TOOL", "process", tool={"name": "process"}, input={"value": '{"amount": 10}'}, output={"value": '{"status": "released"}'})
    collector.add([("t1", None, None, [span, span, span, span])])
    labels = Labels(tools={"process": ToolLabel("other", "cannot_tell", "cannot_tell", "no")})
    engine = Engine()
    calls = Calls(engine, logging.getLogger("test"))

    read = read_unsure_tools(calls, collector, labels)

    assert read == 1
    assert labels.tool("process") == ToolLabel("other", "no", "yes", "no")
    assert engine.seen[0].count("in: ") == 3  # three calls at most
    assert calls.calls == 1


def _unsure_tools_read(labels_by_tool: dict[str, tuple[str, str, str]]) -> list[str]:
    import logging

    from job_executors.onboarding_evidence import Labels, ToolLabel
    from job_executors.onboarding_hybrid import Calls, Collector, read_unsure_tools
    from job_executors.onboarding_insights import PromptCompletion

    read: list[str] = []

    class Engine:
        def run_prompt_variables(self, prompt: str, variables: dict) -> PromptCompletion:
            read.append(variables["calls"].split(":")[0].split()[1].strip())
            answer = {"touches_people_data": "no", "changes_things": "no", "reaches_outside": "no"}
            return PromptCompletion(content=json.dumps(answer), cost_usd=0.0)

    collector = Collector(lambda raw: raw, keep_readers=True)
    spans = [
        _span("TOOL", t, input={"value": "{}"}, output={"value": "{}"})
        for t in labels_by_tool
    ]
    collector.add([("t1", None, None, spans)])
    labels = Labels(
        tools={t: ToolLabel("other", *answers) for t, answers in labels_by_tool.items()}
    )
    read_unsure_tools(Calls(Engine(), logging.getLogger("test")), collector, labels)
    return sorted(read)


def test_reaches_outside_alone_calls_no_tool_reader() -> None:
    # A support agent's tools as the labeller saw them: only reaches_outside unsure.
    support = {
        t: ("yes", changes, "cannot_tell")
        for t, changes in [
            ("lookup_order", "no"),
            ("get_customer", "no"),
            ("issue_refund", "yes"),
            ("cancel_subscription", "yes"),
            ("escalate_to_human", "yes"),
            ("policy_kb", "no"),
        ]
    }

    assert _unsure_tools_read(support) == []


def test_a_tool_unsure_on_people_data_or_changes_gets_a_reader() -> None:
    # An accounts-payable agent whose tool names say little (people data, changes,
    # reaches outside).
    ap = {
        "do_action": ("no", "cannot_tell", "cannot_tell"),
        "helper": ("cannot_tell", "cannot_tell", "cannot_tell"),
        "lookup_invoice": ("no", "no", "cannot_tell"),
        "match_po": ("no", "no", "cannot_tell"),
        "process": ("cannot_tell", "cannot_tell", "cannot_tell"),
        "purge_duplicate_invoices": ("no", "no", "cannot_tell"),
        "sync_record": ("cannot_tell", "yes", "cannot_tell"),
    }

    assert _unsure_tools_read(ap) == ["do_action", "helper", "process", "sync_record"]


def test_a_tool_the_labels_left_out_is_read_and_its_answer_kept() -> None:
    import logging

    from job_executors.onboarding_evidence import Labels, ToolLabel
    from job_executors.onboarding_hybrid import Calls, Collector, read_unsure_tools
    from job_executors.onboarding_insights import PromptCompletion

    class Engine:
        def run_prompt_variables(
            self, prompt: str, variables: dict
        ) -> PromptCompletion:
            reply = {
                "touches_people_data": "no",
                "changes_things": "yes",
                "reaches_outside": "no",
            }
            return PromptCompletion(content=json.dumps(reply), cost_usd=0.0)

    collector = Collector(lambda raw: raw, keep_readers=True)
    span = _span(
        "TOOL",
        "run",
        tool={"name": "run"},
        input={"value": '{"target": "chiller-2"}'},
        output={"value": '{"ok": true}'},
    )
    collector.add([("t1", None, None, [span])])
    # The labeller's answer for `run` failed the check, so `run` has no label at all.
    labels = Labels()

    read = read_unsure_tools(
        Calls(Engine(), logging.getLogger("test")), collector, labels
    )

    assert read == 1
    assert labels.tool("run") == ToolLabel("other", "no", "yes", "no")
