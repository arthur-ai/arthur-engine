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
