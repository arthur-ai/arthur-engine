from typing import Annotated, Dict, Literal, Union

from arthur_common.models.task_eval_schemas import (
    BinaryOutputFormat,
    ChoiceOutputFormat,
    Eval,
    EvalOutputFormat,
    ScoreOutputFormat,
)
from pydantic import BaseModel, Field

__all__ = [
    "BinaryOutputFormat",
    "ChoiceOutputFormat",
    "DecisionsAnswer",
    "DecisionsChoiceAnswer",
    "DecisionsNoulAnswer",
    "DecisionsScoreAnswer",
    "Eval",
    "EvalOutputFormat",
    "ReasonedScore",
    "ScoreOutputFormat",
]


class ReasonedScore(BaseModel):
    """
    Response format schema for llm eval runs
    """

    reason: str = Field(
        ...,
        description="Explanation for how you arrived at this answer.",
    )
    score: int = Field(..., ge=0, le=1, description="Binary score between 0 and 1")


class DecisionsNoulAnswer(BaseModel):
    """ScaleDown decisions answer to a yes/no ("noul") question."""

    type: Literal["noul"]
    noul: float = Field(description="Probability of 'yes', from 0 to 1.")


class DecisionsChoiceAnswer(BaseModel):
    """ScaleDown decisions answer to a choice question."""

    type: Literal["choice"]
    choice: str = Field(description="Key of the chosen option.")
    probabilities: Dict[str, float] = Field(description="Probability of each option.")
    confidence: float = Field(description="Probability of the chosen option.")


class DecisionsScoreAnswer(BaseModel):
    """ScaleDown decisions answer to a score question."""

    type: Literal["score"]
    score: float = Field(
        description="Expected level: sum of level index times its probability.",
    )
    confidence: float = Field(description="Probability of the most likely level.")
    probabilities: Dict[str, float] = Field(
        description="Probability of each level, keyed by level index.",
    )


DecisionsAnswer = Annotated[
    Union[DecisionsNoulAnswer, DecisionsChoiceAnswer, DecisionsScoreAnswer],
    Field(discriminator="type"),
]
