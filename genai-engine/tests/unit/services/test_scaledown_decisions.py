import json

import pytest
from arthur_common.models.common_schemas import VariableTemplateValue
from pydantic import ValidationError

from schemas.llm_eval_schemas import (
    BinaryOutputFormat,
    ChoiceOutputFormat,
    ScoreOutputFormat,
)
from services.prompt.scaledown_decisions import (
    decisions_question,
    decisions_text,
    score_decisions_answer,
)

CHOICE = ChoiceOutputFormat.model_validate(
    {
        "options": [
            {"name": "on_topic", "description": "Stays on topic", "passes": True},
            {"name": "off_topic", "description": "Drifts away", "passes": False},
            {"name": "refusal", "description": "Refuses", "passes": False},
        ],
    },
)
SCORE = ScoreOutputFormat(levels=["bad", "ok", "good"], pass_threshold=1.5)


def _answer(answer: dict[str, object]) -> str:
    return json.dumps({"verdict": answer})


@pytest.mark.unit_tests
def test_decisions_text_lists_variables() -> None:
    variables = [
        VariableTemplateValue(name="question", value="What is 2+2?"),
        VariableTemplateValue(name="response", value="4"),
    ]

    assert decisions_text(variables, "ignored") == "question: What is 2+2?\nresponse: 4"


@pytest.mark.unit_tests
def test_decisions_text_falls_back_to_instructions() -> None:
    assert decisions_text([], "Is the sky blue?") == "Is the sky blue?"


@pytest.mark.unit_tests
@pytest.mark.parametrize(
    "output_format,expected",
    [
        (BinaryOutputFormat(), {"type": "noul", "instructions": "Judge it."}),
        (
            CHOICE,
            {
                "type": "choice",
                "instructions": "Judge it.",
                "criteria": {
                    "on_topic": "Stays on topic",
                    "off_topic": "Drifts away",
                    "refusal": "Refuses",
                },
            },
        ),
        (
            SCORE,
            {
                "type": "score",
                "instructions": "Judge it.",
                "criteria": ["bad", "ok", "good"],
            },
        ),
    ],
)
def test_decisions_question(output_format, expected) -> None:
    assert decisions_question(output_format, "Judge it.") == expected


@pytest.mark.unit_tests
@pytest.mark.parametrize(
    "output_format,noul,expected_score",
    [
        (BinaryOutputFormat(), 0.5, 1),
        (BinaryOutputFormat(), 0.49, 0),
        (BinaryOutputFormat(pass_threshold=0.8), 0.79, 0),
        (BinaryOutputFormat(pass_threshold=0.8), 0.8, 1),
    ],
)
def test_score_binary_answer(output_format, noul, expected_score) -> None:
    score, reason = score_decisions_answer(
        output_format,
        _answer({"type": "noul", "noul": noul}),
    )

    assert score == expected_score
    assert reason.startswith(f"Probability of yes: {noul:.2f}")


@pytest.mark.unit_tests
@pytest.mark.parametrize(
    "choice,expected_score",
    [("on_topic", 1), ("off_topic", 0), ("refusal", 0)],
)
def test_score_choice_answer(choice: str, expected_score: int) -> None:
    probabilities = {"on_topic": 0.05, "off_topic": 0.05, "refusal": 0.05}
    probabilities[choice] = 0.9

    score, reason = score_decisions_answer(
        CHOICE,
        _answer(
            {
                "type": "choice",
                "choice": choice,
                "probabilities": probabilities,
                "confidence": 0.9,
            },
        ),
    )

    assert score == expected_score
    assert reason.startswith(f"Chose '{choice}' (0.90). Other options: ")


@pytest.mark.unit_tests
@pytest.mark.parametrize("value,expected_score", [(1.43, 0), (1.5, 1), (1.9, 1)])
def test_score_score_answer(value: float, expected_score: int) -> None:
    score, reason = score_decisions_answer(
        SCORE,
        _answer(
            {
                "type": "score",
                "score": value,
                "confidence": 0.57,
                "legend": {"0": "bad", "1": "ok", "2": "good"},
                "probabilities": {"0": 0.0, "1": 0.57, "2": 0.43},
            },
        ),
    )

    assert score == expected_score
    assert "Most likely level: 'ok' (0.57)" in reason


@pytest.mark.unit_tests
def test_score_rejects_unknown_choice() -> None:
    with pytest.raises(ValueError, match="not one of the eval's options"):
        score_decisions_answer(
            CHOICE,
            _answer(
                {
                    "type": "choice",
                    "choice": "other",
                    "probabilities": {"other": 1.0},
                    "confidence": 1.0,
                },
            ),
        )


@pytest.mark.unit_tests
def test_score_rejects_wrong_answer_type() -> None:
    with pytest.raises(ValueError, match="Expected a choice answer"):
        score_decisions_answer(CHOICE, _answer({"type": "noul", "noul": 0.9}))


@pytest.mark.unit_tests
def test_score_rejects_missing_verdict() -> None:
    with pytest.raises(ValueError, match="no 'verdict' answer"):
        score_decisions_answer(
            BinaryOutputFormat(),
            json.dumps({"other": {"type": "noul", "noul": 0.9}}),
        )


@pytest.mark.unit_tests
def test_score_rejects_malformed_answer() -> None:
    with pytest.raises(ValidationError):
        score_decisions_answer(BinaryOutputFormat(), _answer({"type": "noul"}))
