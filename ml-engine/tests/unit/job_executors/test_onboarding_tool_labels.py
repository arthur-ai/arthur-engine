"""The tool labeller's answers are checked against the names sent and the fixed enums,
and cached by the names they label."""

import json
import time

from job_executors import onboarding_tool_labels
from job_executors.onboarding_evidence import Labels, ToolLabel
from job_executors.onboarding_tool_labels import (
    MAX_TOOLS_PER_CALL,
    LabelCache,
    cache_key,
    label_batches,
    labeller_input,
    parse_labels,
)


def _reply(**body):
    return json.dumps({"tools": [], "guardrails": [], "models": [], **body})


def test_a_reply_that_is_not_labels_is_none() -> None:
    assert parse_labels("I can't", ["a"], [], []) is None
    assert parse_labels(json.dumps({"tools": "x"}), ["a"], [], []) is None


def test_only_names_sent_and_values_in_the_enums_are_kept() -> None:
    reply = _reply(
        tools=[
            {
                "name": "a",
                "family": "web",
                "touches_people_data": "no",
                "changes_things": "no",
                "reaches_outside": "yes",
            },
            {
                "name": "b",
                "family": "spaceship",
                "touches_people_data": "no",
                "changes_things": "no",
                "reaches_outside": "no",
            },
            {
                "name": "zz",
                "family": "web",
                "touches_people_data": "no",
                "changes_things": "no",
                "reaches_outside": "no",
            },
        ],
        guardrails=[{"name": "g", "checks": "pii"}, {"name": "g2", "checks": "vibes"}],
        models=[{"name": "m", "tier": "top"}],
    )

    labels, failures = parse_labels(reply, ["a", "b", "c"], ["g", "g2"], ["m"])

    assert labels.tools == {"a": ToolLabel("web", "no", "no", "yes")}
    assert labels.guardrails == {"g": "pii"}
    assert labels.models == {"m": "top"}
    assert sorted(failures) == [
        ("b", "missing_tool"),
        ("b", "unknown_label"),
        ("c", "missing_tool"),
        ("g2", "bad_guardrail_label"),
        ("zz", "unknown_tool"),
    ]
    # Unlabelled tools read as `other`, with every question unanswered.
    assert labels.tool("c") == ToolLabel(
        "other", "cannot_tell", "cannot_tell", "cannot_tell"
    )


def test_the_input_lists_kinds_and_descriptions_but_no_content() -> None:
    text = labeller_input(
        {"get_order": {"TOOL"}}, {"get_order": "Looks up an order."}, ["g"], ["m"]
    )

    assert text == (
        "TOOLS\n- get_order [TOOL]: Looks up an order.\n\nGUARDRAIL AND EVALUATOR NAMES\n- g\n\nMODELS\n- m"
    )


def test_the_cache_is_shared_through_its_file_and_expires(tmp_path) -> None:
    path = str(tmp_path / "labels.json")
    key = cache_key(["b", "a"], [], ["m"])
    assert key == cache_key(["a", "b"], [], ["m"])
    LabelCache(path).put(
        key, Labels(tools={"a": ToolLabel("web")}, models={"m": "light"})
    )
    onboarding_tool_labels._MEMORY.clear()

    assert LabelCache(path).get(key) == Labels(
        tools={"a": ToolLabel("web")}, models={"m": "light"}
    )

    onboarding_tool_labels._MEMORY.clear()
    body = json.loads(open(path).read())
    body[key][0] = time.time() - onboarding_tool_labels.CACHE_TTL_SECONDS - 1
    open(path, "w").write(json.dumps(body))
    assert LabelCache(path).get(key) is None


def test_the_compact_reply_reads_like_the_object_one() -> None:
    reply = _reply(
        tools=["Bash=snyn", "mcp_app:slack_send=a/y/y/y", "WebFetch=w/n/?/y"],
        guardrails=["g=pii"],
        models=["claude-opus=top"],
    )

    labels, failures = parse_labels(
        reply,
        ["Bash", "mcp_app:slack_send", "WebFetch"],
        ["g"],
        ["claude-opus"],
    )

    assert labels.tools == {
        "Bash": ToolLabel("shell_or_infra", "no", "yes", "no"),
        "mcp_app:slack_send": ToolLabel("mcp_app", "yes", "yes", "yes"),
        "WebFetch": ToolLabel("web", "no", "cannot_tell", "yes"),
    }
    assert labels.guardrails == {"g": "pii"}
    assert labels.models == {"claude-opus": "top"}
    assert failures == []


def test_a_compact_code_outside_the_letters_leaves_the_tool_unlabelled() -> None:
    reply = _reply(tools=["a=xnnn", "b=snn", "c=snnn", "zz=snnn"])

    labels, failures = parse_labels(reply, ["a", "b", "c"], [], [])

    assert labels.tools == {"c": ToolLabel("shell_or_infra", "no", "no", "no")}
    assert {
        ("a", "unknown_label"),
        ("b", "unknown_label"),
        ("zz", "unknown_tool"),
    } <= set(failures)


def test_tools_go_in_up_to_four_near_equal_batches() -> None:
    names = [f"t{i:03}" for i in range(132)]

    batches = label_batches(names)

    assert [len(b) for b in batches] == [33, 33, 33, 33]
    assert sorted(sum(batches, [])) == names
    assert label_batches(names[:30]) == [names[:15], names[15:30]]
    assert label_batches(names[:12]) == [names[:12]]
    assert label_batches([]) == [[]]
    many = [f"t{i:04}" for i in range(1000)]
    assert max(len(b) for b in label_batches(many)) <= MAX_TOOLS_PER_CALL


def test_a_description_that_leaks_is_not_sent_to_the_labeller() -> None:
    text = labeller_input(
        {"send": ["TOOL"], "find": ["TOOL"]},
        {"send": "Mails ops@example.com", "find": "Finds an order"},
        [],
        [],
    )

    assert "- send [TOOL]\n" in text
    assert "example.com" not in text
    assert "- find [TOOL]: Finds an order" in text


def test_a_compact_family_it_could_not_tell_is_other_and_keeps_its_answers() -> None:
    labels, failures = parse_labels(_reply(tools=["run=?/?/y/?"]), ["run"], [], [])

    assert labels.tools == {
        "run": ToolLabel("other", "cannot_tell", "yes", "cannot_tell")
    }
    assert failures == []


def test_an_object_family_it_could_not_tell_is_other_and_keeps_its_answers() -> None:
    from job_executors.onboarding_evidence import count_evidence, record_trace

    reply = _reply(
        tools=[
            {
                "name": "run",
                "family": "cannot_tell",
                "touches_people_data": "yes",
                "changes_things": "no",
                "reaches_outside": "cannot_tell",
            }
        ]
    )
    labels, failures = parse_labels(reply, ["run"], [], [])

    # The same as the compact reply's `?`: the family is `other`, the answers count.
    assert labels.tools == {"run": ToolLabel("other", "yes", "no", "cannot_tell")}
    assert failures == []
    span = {
        "span_kind": "TOOL",
        "span_name": "run",
        "raw_data": {"attributes": {"tool": {"name": "run"}}},
    }
    record = record_trace("t1", None, None, [span], lambda raw: raw)
    assert count_evidence([record], labels).family_traces == {"other": 1}


def test_checks_recorded_outside_guardrail_spans_are_offered_to_the_labeller() -> None:
    from typing import Any

    from job_executors.onboarding_evidence import check_candidates

    def span(kind: str, name: str, **attrs: Any) -> tuple[dict[str, Any], dict[str, Any]]:
        return {"span_kind": kind, "span_name": name}, attrs

    nemo = span("CHAIN", "self_check_facts")
    armor = span("", "model_armor.sanitize_user_prompt", model_armor={"filters": '["pi_and_jailbreak", "rai"]'})
    lakera = span("", "POST", url={"full": "https://api.lakera.ai/v2/guard"}, http={"request": {"method": "POST"}}, server={"address": "api.lakera.ai"})
    azure = span("LLM", "chat", metadata={"prompt_filter_results": [{"content_filter_results": {"jailbreak": {}, "hate": {}}}]})

    assert check_candidates(*nemo) == ["self_check_facts"]
    assert check_candidates(*armor) == [
        "model_armor.sanitize_user_prompt",
        "model_armor:pi_and_jailbreak",
        "model_armor:rai",
    ]
    assert check_candidates(*lakera) == ["POST api.lakera.ai"]
    assert check_candidates(*azure) == ["content_filter:jailbreak", "content_filter:hate"]


def test_bringing_in_outside_text_is_not_the_same_as_reaching_outside() -> None:
    from job_executors.onboarding_evidence import ToolLabel, brings_outside_content

    # An email tool that only sends reaches outside but brings nothing back.
    assert not brings_outside_content(ToolLabel("mcp_app", "yes", "yes", "yes", outside_content="no"))
    # The organization's own handbook on a cloud search service.
    assert not brings_outside_content(ToolLabel("retrieval", "no", "no", "yes", outside_content="no"))
    assert brings_outside_content(ToolLabel("other", "no", "no", "no", outside_content="yes"))
    # A labeller that does not ask: reaching outside, or a web or connected-app tool.
    assert brings_outside_content(ToolLabel("web"))
    assert not brings_outside_content(ToolLabel("other"))


def test_a_chain_span_that_records_a_model_call_is_one() -> None:
    from job_executors.onboarding_analysis_executor import SpanProfile, mark_model_calls, span_gaps
    from job_executors.onboarding_evidence import is_model_call

    chain = {"span_kind": "CHAIN", "span_name": "llm.call"}
    assert is_model_call(chain, {"llm": {"model_name": "gpt-4o-mini"}})
    assert is_model_call(chain, {"llm": {"token_count": {"prompt": 10}}})
    assert not is_model_call(chain, {"input": {"value": "x"}})
    # Shapes frameworks record a model call under on a CHAIN span: llm.model and
    # llm.usage; metadata model and usage.
    assert is_model_call(chain, {"llm": {"model": "claude-sonnet-4-5", "usage": {"input_tokens": 9}}})
    assert is_model_call(chain, {"metadata": {"model": "mistral-large-2411", "usage": {"prompt_tokens": 9}}})
    assert not is_model_call(chain, {"metadata": {"model": "x"}})
    assert not is_model_call(chain, {"llm": {"prompt_template": {"version": "v7"}}})
    # An embedding step records token counts but is not a model call the checks read.
    embedding = {"span_kind": "EMBEDDING", "span_name": "embed_query"}
    assert not is_model_call(embedding, {"llm": {"token_count": {"total": 7}}})

    spans = [SpanProfile(name="llm.call", kind="CHAIN", position=1.0, traces=10)]
    assert span_gaps(spans, calls_validate=False)["guardrail.pii"]
    mark_model_calls(spans, {"llm.call"})
    assert "guardrail.pii" not in span_gaps(spans, calls_validate=False)
    # An UNKNOWN span that records a tool step is what tool selection reads.
    steps = spans + [SpanProfile(name="tool:get_shipment", kind="UNKNOWN", position=2.0, traces=10)]
    mark_model_calls(steps, {"llm.call"})
    assert span_gaps(steps, calls_validate=False)["eval.tool_selection"]
    mark_model_calls(steps, {"llm.call"}, {"tool:get_shipment"})
    # The tool step is found, but the model's tool choice is not where the eval reads
    # it: the only model call is a CHAIN span.
    from job_executors.onboarding_analysis_executor import NO_READABLE_TOOL_CHOICE

    assert span_gaps(steps, calls_validate=False)["eval.tool_selection"] == NO_READABLE_TOOL_CHOICE


def test_a_retriever_is_not_a_tool_call() -> None:
    from job_executors.onboarding_analysis_executor import SpanProfile, mark_model_calls, span_gaps

    # A retrieval agent: the retriever span is in the collector's tool spans (a
    # retriever is a tool step for the labeller), but the model did not choose it.
    spans = [
        SpanProfile(name="pgvector_search", kind="RETRIEVER", position=2.0, traces=10),
        SpanProfile(name="ChatModel", kind="LLM", position=5.0, traces=10),
    ]
    mark_model_calls(spans, set(), {"pgvector_search"})
    assert not spans[0].tool_call
    assert "eval.tool_selection" in span_gaps(spans, calls_validate=False)
    # An untyped span that records a tool step still is one.
    step = [SpanProfile(name="tool_call lookup", kind="UNKNOWN", position=1.0, traces=10)]
    mark_model_calls(step, set(), {"tool_call lookup"})
    assert step[0].tool_call


def test_tool_selection_needs_a_model_call_recorded_as_an_llm_span() -> None:
    from job_executors.onboarding_analysis_executor import (
        NO_READABLE_TOOL_CHOICE,
        SpanProfile,
        mark_model_calls,
        span_gaps,
    )

    # An agent whose model calls are CHAIN spans with the tool calls in their output,
    # where the tool selection eval does not look.
    spans = [
        SpanProfile(name="call_mistral", kind="CHAIN", position=1.0, traces=10),
        SpanProfile(name="lookup_aid", kind="TOOL", position=2.0, traces=10),
    ]
    mark_model_calls(spans, {"call_mistral"})
    gaps = span_gaps(spans, calls_validate=False)
    assert gaps["eval.tool_selection"] == NO_READABLE_TOOL_CHOICE
    # The other checks and evals read the CHAIN span's input and output.
    assert "eval.response_relevance" not in gaps and "guardrail.pii" not in gaps
    # One LLM span is enough.
    spans.append(SpanProfile(name="ChatOpenAI", kind="LLM", position=3.0, traces=10))
    assert "eval.tool_selection" not in span_gaps(spans, calls_validate=False)


def test_tool_selection_reads_a_chain_model_calls_output_value() -> None:
    from job_executors.onboarding_analysis_executor import (
        NO_READABLE_TOOL_CHOICE,
        SpanProfile,
        mark_model_calls,
        span_gaps,
    )
    from job_executors.onboarding_hybrid import Collector

    # An agent whose model calls are CHAIN spans: each has a metadata model and
    # usage, no llm.* attributes, and the provider's response (tool calls included) in
    # its output value.
    call = {
        "span_kind": "CHAIN",
        "span_name": "call_mistral",
        "raw_data": {
            "attributes": {
                "metadata": {"model": "mistral-large-2411", "usage": {"prompt_tokens": 9}},
                "input": {"value": "Where is my refund?"},
                "output": {"value": {"choices": [{"message": {"tool_calls": [{"function": {"name": "get_aid_status"}}]}}]}},
            }
        },
    }
    tool = {"span_kind": "TOOL", "span_name": "get_aid_status", "raw_data": {"attributes": {"tool": {"name": "get_aid_status"}}}}
    c = Collector(lambda x: x, keep_readers=False)
    c.add([(f"t{i}", None, None, [call, tool]) for i in range(10)])
    assert c.model_call_outputs == {"call_mistral"}

    spans = [
        SpanProfile(name="call_mistral", kind="CHAIN", position=1.0, traces=10),
        SpanProfile(name="get_aid_status", kind="TOOL", position=2.0, traces=10),
    ]
    mark_model_calls(spans, c.model_call_names)
    assert "eval.tool_selection" not in span_gaps(spans, False, c.model_call_outputs)
    # Without an output value on it, the model's tool choice cannot be read.
    assert span_gaps(spans, False)["eval.tool_selection"] == NO_READABLE_TOOL_CHOICE
    bare = {**call, "raw_data": {"attributes": {"metadata": call["raw_data"]["attributes"]["metadata"]}}}
    c2 = Collector(lambda x: x, keep_readers=False)
    c2.add([(f"t{i}", None, None, [bare, tool]) for i in range(10)])
    assert c2.model_call_outputs == set()


# -- inputs present before Create ------------------------------------------------

EVAL_PATHS = (
    "attributes.input.value",
    "attributes.output.value",
    "attributes.llm.output_messages",
    "attributes.retrieval.documents",
)


def test_the_collector_counts_each_path_on_the_first_span_of_a_name() -> None:
    from job_executors.onboarding_hybrid import Collector

    def chat(out: object) -> dict:
        attrs = {"input": {"value": "hi"}}
        if out is not None:
            attrs["output"] = {"value": out}
        return {"span_kind": "LLM", "span_name": "chat", "raw_data": {"attributes": attrs}}

    c = Collector(lambda x: x, keep_readers=False)
    c.eval_paths = EVAL_PATHS
    # Trace 2's first chat span has no output; its second one does not count.
    c.add([("t1", None, None, [chat("a")]), ("t2", None, None, [chat(None), chat("b")]), ("t3", None, None, [chat("")])])
    assert c.path_counts[("chat", "attributes.input.value")] == [3, 3]
    assert c.path_counts[("chat", "attributes.output.value")] == [3, 1]
    # Without paths in the spec, nothing is counted.
    c2 = Collector(lambda x: x, keep_readers=False)
    c2.add([("t1", None, None, [chat("a")])])
    assert c2.path_counts == {}


def _profiled(**counts: dict[str, tuple[int, int]]):
    from job_executors.onboarding_analysis_executor import SpanProfile, mark_model_calls, mark_paths

    spans = [
        SpanProfile(name="chat", kind="LLM", position=0.0, traces=40),
        SpanProfile(name="kb", kind="RETRIEVER", position=1.0, traces=40, reference=True),
    ]
    flat = {(name, path): [t, p] for name, paths in counts.items() for path, (p, t) in paths.items()}
    mark_model_calls(spans, {"chat"})
    mark_paths(spans, EVAL_PATHS, flat)
    return spans


def test_an_item_whose_input_too_few_traces_carry_is_unavailable_with_the_numbers() -> None:
    from job_executors.onboarding_analysis_executor import span_gaps

    spans = _profiled(
        chat={"attributes.input.value": (40, 40), "attributes.output.value": (30, 40)},
        kb={"attributes.retrieval.documents": (40, 40)},
    )
    gaps = span_gaps(spans, calls_validate=False)
    assert gaps["eval.response_relevance"] == (
        "Arthur can't find what this check reads: output.value is found on 30 of 40 "
        "recent traces with chat"
    )
    assert "eval.groundedness" in gaps and "eval.goal_accuracy" in gaps
    # The input half of PII still reads what it needs: offered, with a note.
    assert "guardrail.pii" not in gaps
    # An agent that calls validate gets the checks from validate, not from its spans.
    assert "guardrail.pii" not in span_gaps(spans, calls_validate=True)


def test_an_item_some_traces_lack_an_input_of_is_offered_and_says_how_many() -> None:
    from job_executors.onboarding_analysis_executor import input_check, span_gaps

    spans = _profiled(
        chat={"attributes.input.value": (40, 40), "attributes.output.value": (38, 40)},
        kb={"attributes.retrieval.documents": (40, 40)},
    )
    assert "eval.response_relevance" not in span_gaps(spans, calls_validate=False)
    assert input_check(spans)[1]["eval.response_relevance"] == (
        "2 of 40 recent traces lack output.value on chat; the eval records an error on those"
    )


def test_without_counts_nothing_changes() -> None:
    from job_executors.onboarding_analysis_executor import SpanProfile, input_check, mark_paths, span_gaps

    spans = [SpanProfile(name="chat", kind="LLM", position=0.0, traces=40, model_call=True)]
    mark_paths(spans, (), {})
    assert spans[0].paths is None
    assert input_check(spans) == ({}, {})
    assert "eval.response_relevance" not in span_gaps(spans, calls_validate=False)


def test_a_partial_note_is_added_to_the_shown_reason() -> None:
    from job_executors.onboarding_analysis_executor import _hybrid_findings
    from job_executors.onboarding_evidence import Evidence
    from job_executors.onboarding_hybrid import Card, Checked, ItemDecision

    checked = Checked(
        items={"eval.response_relevance": ItemDecision(key="eval.response_relevance", strength=2, reason="Customers ask it questions (F2).")},
        policies=[],
    )
    note = "2 of 40 recent traces lack output.value on chat; the eval records an error on those"
    f = {x.kind: x for x in _hybrid_findings(Evidence(traces=40), Card(), checked, False, {}, {"eval.response_relevance": note})}
    assert f["eval.response_relevance"].detail == f"Customers ask it questions. ({note})"


def test_a_report_without_counts_has_no_paths_key() -> None:
    from job_executors.onboarding_analysis_executor import SpanPath, SpanProfile

    bare = SpanProfile(name="chat", kind="LLM", position=0.0, traces=4)
    assert "paths" not in bare.model_dump(mode="json")
    counted = bare.model_copy(update={"paths": [SpanPath(path="attributes.input.value", present=3, total=4)]})
    assert counted.model_dump(mode="json")["paths"] == [{"path": "attributes.input.value", "present": 3, "total": 4}]
