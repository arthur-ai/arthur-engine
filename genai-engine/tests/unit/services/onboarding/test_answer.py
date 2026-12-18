"""The onboarding agent's answer, the reply with no tool call it ends its run with: the
schema the request asks for, what is sent back and why, and how an answer is read."""

import json
from typing import Any

import pytest
from litellm.utils import type_to_response_format_param

from catalog.checks import catalog_text
from services.internal_agent.internal_agent_loop import NotAnAnswer
from services.onboarding.answer import (
    NOT_READ,
    NOT_TAKEN,
    AgentAnswer,
    cited_text,
    decisions_of,
    read_answer,
    understanding_of,
)
from services.onboarding.report import MODEL_KEYS
from tests.unit.services.onboarding.analysis_fixtures import SURE

pytestmark = pytest.mark.unit_tests


def _answer(**changes: Any) -> dict[str, Any]:
    """A whole answer for a run given the policy P1, with `changes`."""
    return {
        "evidence": "Read two traces.",
        **SURE,
        "items": [
            {"key": key, "strength": "not_needed", "reason": "No need."}
            for key in MODEL_KEYS
        ],
        "policies": [{"alias": "P1", "strength": "consider", "reason": "Maybe."}],
        **changes,
    }


def _wrong(content: str, aliases: tuple[str, ...] = ("P1",)) -> str:
    """What a reply of `content` is sent back with."""
    with pytest.raises(NotAnAnswer) as sent_back:
        read_answer(content, aliases)
    return str(sent_back.value)


def _objects(schema: Any) -> list[dict[str, Any]]:
    """Every object schema inside `schema`, `schema` included."""
    if isinstance(schema, list):
        return [o for s in schema for o in _objects(s)]
    if not isinstance(schema, dict):
        return []
    own = [schema] if schema.get("type") == "object" else []
    return own + [o for v in schema.values() for o in _objects(v)]


def test_the_schema_litellm_sends_is_shaped_for_strict_structured_output() -> None:
    sent = type_to_response_format_param(AgentAnswer)
    assert sent is not None
    assert sent["type"] == "json_schema" and sent["json_schema"]["strict"] is True
    schema = sent["json_schema"]["schema"]

    objects = _objects(schema)
    # The answer, an item and a policy: each allows no other property and lists
    # every property it has as required, and none has a default.
    assert len(objects) == 3
    for one in objects:
        assert one["additionalProperties"] is False
        assert one["required"] == list(one["properties"])
        assert not any("default" in p for p in one["properties"].values())
    item = schema["$defs"]["ItemAnswer"]["properties"]
    assert item["key"]["enum"] == list(MODEL_KEYS)
    assert item["strength"]["enum"] == ["recommended", "consider", "not_needed"]
    # A confidence may be left out: it is typed nullable.
    assert item["confidence"]["anyOf"] == [
        {"enum": ["high", "medium", "low"], "type": "string"},
        {"type": "null"},
    ]
    # Every field says what it holds, and nothing is used that strict mode refuses.
    assert all(p.get("description") for o in objects for p in o["properties"].values())
    text = json.dumps(schema)
    for refused in ("minLength", "maxLength", "minItems", "oneOf", "allOf", "pattern"):
        assert f'"{refused}"' not in text
    # A model refers to another only from the answer: there is no recursion.
    assert "$ref" not in json.dumps(schema["$defs"])


def test_a_whole_answer_is_taken() -> None:
    given = read_answer(json.dumps(_answer()), ("P1",))

    assert [i.key for i in given.items] == list(MODEL_KEYS)


@pytest.mark.parametrize(
    ("changes", "said"),
    [
        (
            {"items": _answer()["items"][1:]},
            f"items leaves out: {MODEL_KEYS[0]}",
        ),
        (
            {
                "items": [
                    *_answer()["items"],
                    {"key": "guardrail.made_up", "strength": "consider", "reason": "x"},
                ],
            },
            "items names what is not offered: guardrail.made_up",
        ),
        (
            {"items": [*_answer()["items"], _answer()["items"][0]]},
            f"items decides more than once: {MODEL_KEYS[0]}",
        ),
        (
            {
                "policies": [
                    {"alias": "P1", "strength": "consider", "reason": "Maybe."},
                    {"alias": "P9", "strength": "recommended", "reason": "No."},
                ],
            },
            "policies names what is not offered: P9 (offered: P1)",
        ),
        ({"policies": []}, "policies leaves out: P1"),
        ({"who_uses_it": " "}, "who_uses_it is empty"),
    ],
)
def test_an_answer_that_does_not_hold_together_says_what_is_wrong(
    changes: dict[str, Any],
    said: str,
) -> None:
    wrong = _wrong(json.dumps(_answer(**changes)))

    assert wrong.startswith(NOT_TAKEN.split("{")[0])
    assert said in wrong
    assert wrong.endswith("Reply with your whole answer again, corrected.")


@pytest.mark.parametrize(
    ("change", "field"),
    [
        (lambda a: a["items"][0].update(strength="cannot_tell"), "items.0.strength"),
        (lambda a: a["items"][1].update(confidence="certain"), "items.1.confidence"),
        (lambda a: a.update(sure="maybe"), "sure"),
        (lambda a: a.update(surprise="x"), "surprise"),
        (lambda a: a.pop("items"), "items"),
    ],
)
def test_an_answer_that_does_not_fit_the_schema_names_the_field(
    change: Any,
    field: str,
) -> None:
    answer = _answer()
    change(answer)

    wrong = _wrong(json.dumps(answer))

    assert wrong.startswith(NOT_READ.split("{")[0])
    assert f"{field}:" in wrong


@pytest.mark.parametrize(
    "content",
    ['{"evidence": "Read two', "", "I cannot help with that."],
)
def test_a_reply_that_is_not_json_says_so(content: str) -> None:
    wrong = _wrong(content)

    assert wrong.startswith(NOT_READ.split("{")[0])
    assert "Invalid JSON" in wrong


@pytest.mark.parametrize("opening", ["```json", "```", "```JSON "])
def test_an_answer_in_one_code_fence_is_read(opening: str) -> None:
    fenced = f"\n{opening}\n{json.dumps(_answer(), indent=2)}\n```\n"

    assert read_answer(fenced, ("P1",)) == read_answer(json.dumps(_answer()), ("P1",))


@pytest.mark.parametrize(
    "content",
    [
        # Words around the fence, or more than one fence, are not read past.
        f"Here it is:\n```json\n{json.dumps(_answer())}\n```",
        f"```json\n{json.dumps(_answer())}\n```\n```json\n{{}}\n```",
    ],
    ids=["words_around", "two_fences"],
)
def test_a_reply_that_is_more_than_one_fence_is_not_an_answer(content: str) -> None:
    assert _wrong(content).startswith(NOT_READ.split("{")[0])


def test_external_analysis_skips_evals() -> None:
    no_evals = tuple(key for key in MODEL_KEYS if not key.startswith("eval."))
    answer = AgentAnswer.model_validate(
        _answer(
            items=[i for i in _answer()["items"] if not i["key"].startswith("eval.")],
        ),
    )

    given = read_answer(answer.model_dump_json(), ("P1",), no_evals)

    assert [i.key for i in given.items] == list(no_evals)
    assert "eval." not in catalog_text(include_evals=False)
    assert "eval." in catalog_text()


def test_a_run_given_no_policies_takes_an_answer_with_none() -> None:
    assert read_answer(json.dumps(_answer(policies=[])), ())
    # An answer that leaves policies out entirely is read as deciding none.
    answer = _answer()
    answer.pop("policies")
    assert read_answer(json.dumps(answer), ()).policies == []


def test_an_answer_is_read_on_one_line_with_readable_names() -> None:
    given = AgentAnswer.model_validate(
        _answer(
            what_it_does=" Helps  shop staff. ",
            in_short="",
            answers_rely_on=[
                "mcp__5f0c2a8e-3b1d-4c7a-9e6f-2d8b1a4c7e90__wiki_read_page",
                "mcp__wiki_read_page",
                "5f0c2a8e-3b1d-4c7a-9e6f-2d8b1a4c7e90",
                "faq",
            ],
        ),
    )

    understanding = understanding_of(given)

    assert understanding == {
        "in_short": None,
        "what_it_does": "Helps shop staff.",
        "sure": True,
        "not_sure_about": None,
        "answers_rely_on": ["mcp__wiki_read_page", "faq"],
    }
    items, policies = decisions_of(given)
    assert [d.name for d in items] == list(MODEL_KEYS)
    assert [(d.name, d.strength, d.reason) for d in policies] == [
        ("P1", "consider", "Maybe."),
    ]


def test_the_evidence_and_the_reasons_are_what_may_cite_a_trace() -> None:
    answer = _answer(evidence="Read trace a.", not_sure_about="Trace c.")
    answer["items"][0]["reason"] = "Trace b."

    cited = cited_text(AgentAnswer.model_validate(answer))

    assert "Read trace a." in cited and "Trace b." in cited
    assert "Trace c." not in cited
