"""The onboarding agent's answer, the arguments of its call to submit_answer: the
schema it is shown, what the tool refuses and why, and how an answer it takes is
read."""

import json
from typing import Any

import pytest

from services.internal_agent.internal_tools import InternalToolSet
from services.onboarding.answer import (
    ANSWER_TAKEN,
    ANSWER_TOOL,
    SubmitAnswer,
    answer_tool,
    cited_text,
    decisions_of,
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


def _submit(answer: dict[str, Any], aliases: tuple[str, ...] = ("P1",)) -> Any:
    return InternalToolSet([answer_tool(aliases)]).call(
        ANSWER_TOOL,
        json.dumps(answer),
    )


def _objects(schema: Any) -> list[dict[str, Any]]:
    """Every object schema inside `schema`, `schema` included."""
    if isinstance(schema, list):
        return [o for s in schema for o in _objects(s)]
    if not isinstance(schema, dict):
        return []
    own = [schema] if schema.get("type") == "object" else []
    return own + [o for v in schema.values() for o in _objects(v)]


def test_the_schema_is_shaped_for_strict_tool_use() -> None:
    [definition] = InternalToolSet([answer_tool()]).definitions()
    parameters = definition.model_dump(exclude_none=True)["function"]["parameters"]

    objects = _objects(parameters)
    # The answer, an item and a policy: each allows no other property and lists
    # every property it has as required.
    assert len(objects) == 3
    for schema in objects:
        assert schema["additionalProperties"] is False
        assert schema["required"] == list(schema["properties"])
    item = parameters["properties"]["items"]["items"]["properties"]
    assert item["key"]["enum"] == list(MODEL_KEYS)
    assert item["strength"]["enum"] == ["recommended", "consider", "not_needed"]
    # A confidence may be left out: it is typed nullable.
    assert item["confidence"]["anyOf"] == [
        {"enum": ["high", "medium", "low"], "type": "string"},
        {"type": "null"},
    ]
    # Every field says what it holds; nothing pydantic adds for itself is sent.
    assert all(p.get("description") for p in parameters["properties"].values())
    assert "title" not in json.dumps(parameters)
    assert "$ref" not in json.dumps(parameters)


def test_a_whole_answer_is_taken() -> None:
    result = _submit(_answer())

    assert (result.is_error, result.content) == (False, ANSWER_TAKEN)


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
    result = _submit(_answer(**changes))

    assert result.is_error
    assert result.content.startswith("Not taken: ")
    assert said in result.content
    assert f"Call {ANSWER_TOOL} again with your whole answer" in result.content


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

    result = _submit(answer)

    assert result.is_error
    assert result.content.startswith(f"{ANSWER_TOOL} could not read its arguments")
    assert f"{field}:" in result.content


def test_a_run_given_no_policies_takes_an_answer_with_none() -> None:
    assert not _submit(_answer(policies=[]), aliases=()).is_error
    # An answer that leaves policies out entirely is read as deciding none.
    answer = _answer()
    answer.pop("policies")
    assert not _submit(answer, aliases=()).is_error


def test_an_answer_is_read_on_one_line_with_readable_names() -> None:
    given = SubmitAnswer.model_validate(
        _answer(
            what_it_does=" Helps  shop staff. ",
            in_short="",
            how_it_answers="It passes on stock levels.",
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
        "who_uses_it": SURE["who_uses_it"],
        "data_it_touches": SURE["data_it_touches"],
        "what_it_can_change": SURE["what_it_can_change"],
        # Left out of the answer: none said.
        "outside_content": None,
        "how_it_answers": "It passes on stock levels.",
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

    cited = cited_text(SubmitAnswer.model_validate(answer))

    assert "Read trace a." in cited and "Trace b." in cited
    assert "Trace c." not in cited
