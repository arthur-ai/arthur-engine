"""Run an LLM judge through ScaleDown's decisions API.

ScaleDown takes no system prompt and no response_format. The judge's verdict is
asked as a single decisions question built from the eval's output format, and
the answer is turned into pass/fail with that format's pass rule.
"""

from typing import Any, Dict, List

from arthur_common.models.common_schemas import VariableTemplateValue
from pydantic import TypeAdapter

from schemas.llm_eval_schemas import (
    BinaryOutputFormat,
    ChoiceOutputFormat,
    DecisionsAnswer,
    DecisionsChoiceAnswer,
    DecisionsNoulAnswer,
    DecisionsScoreAnswer,
    EvalOutputFormat,
    ScoreOutputFormat,
)

VERDICT_QUESTION = "verdict"
DEFAULT_PASS_THRESHOLD = 0.5

_ANSWERS = TypeAdapter(Dict[str, DecisionsAnswer])


def decisions_text(variables: List[VariableTemplateValue], instructions: str) -> str:
    """The text ScaleDown judges: the eval's variables, one per line. Falls back to
    the rendered instructions for an eval with no variables, since ScaleDown needs text.
    """
    if not variables:
        return instructions
    return "\n".join(f"{variable.name}: {variable.value}" for variable in variables)


def decisions_question(
    output_format: EvalOutputFormat,
    instructions: str,
) -> Dict[str, Any]:
    """The decisions question that asks for this output format's verdict."""
    if isinstance(output_format, ChoiceOutputFormat):
        return {
            "type": "choice",
            "instructions": instructions,
            "criteria": {
                option.name: option.description for option in output_format.options
            },
        }
    if isinstance(output_format, ScoreOutputFormat):
        return {
            "type": "score",
            "instructions": instructions,
            "criteria": list(output_format.levels),
        }
    return {"type": "noul", "instructions": instructions}


def score_decisions_answer(
    output_format: EvalOutputFormat,
    content: str,
) -> tuple[int, str]:
    """Parse ScaleDown's answers and apply the pass rule. Returns (score, reason)."""
    answers = _ANSWERS.validate_json(content)
    if VERDICT_QUESTION not in answers:
        raise ValueError(
            f"ScaleDown decisions response has no '{VERDICT_QUESTION}' answer.",
        )
    answer = answers[VERDICT_QUESTION]

    if isinstance(output_format, ChoiceOutputFormat):
        if not isinstance(answer, DecisionsChoiceAnswer):
            raise ValueError(
                f"Expected a choice answer from ScaleDown, got '{answer.type}'.",
            )
        options = {option.name: option for option in output_format.options}
        if answer.choice not in options:
            raise ValueError(
                f"ScaleDown chose '{answer.choice}', which is not one of the eval's options.",
            )
        others = ", ".join(
            f"{name} {probability:.2f}"
            for name, probability in sorted(
                answer.probabilities.items(),
                key=lambda item: -item[1],
            )
            if name != answer.choice
        )
        reason = f"Chose '{answer.choice}' ({answer.confidence:.2f})."
        if others:
            reason += f" Other options: {others}."
        return int(options[answer.choice].passes), reason

    if isinstance(output_format, ScoreOutputFormat):
        if not isinstance(answer, DecisionsScoreAnswer):
            raise ValueError(
                f"Expected a score answer from ScaleDown, got '{answer.type}'.",
            )
        top_level = max(answer.probabilities.items(), key=lambda item: item[1])[0]
        level_name = output_format.levels[int(top_level)]
        passed = answer.score >= output_format.pass_threshold
        reason = (
            f"Score {answer.score:.2f} of {len(output_format.levels) - 1} "
            f"(passes at {output_format.pass_threshold:.2f} or above). "
            f"Most likely level: '{level_name}' ({answer.confidence:.2f})."
        )
        return int(passed), reason

    if not isinstance(answer, DecisionsNoulAnswer):
        raise ValueError(
            f"Expected a yes/no answer from ScaleDown, got '{answer.type}'."
        )
    threshold = (
        output_format.pass_threshold
        if isinstance(output_format, BinaryOutputFormat)
        and output_format.pass_threshold is not None
        else DEFAULT_PASS_THRESHOLD
    )
    passed = answer.noul >= threshold
    reason = (
        f"Probability of yes: {answer.noul:.2f} (passes at {threshold:.2f} or above)."
    )
    return int(passed), reason
