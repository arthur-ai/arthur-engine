from enum import Enum
from typing import Optional

from arthur_common.models.llm_model_providers import ModelProvider
from litellm import supports_response_schema

# ScaleDown models that can act as an LLM judge. The others (extract, summarize,
# compress) transform text rather than judge it. classify is covered by a choice
# question to decisions, which also reports usage.
SCALEDOWN_JUDGE_MODELS = frozenset({"decisions"})


class JudgeMode(str, Enum):
    """How an LLM judge produces its verdict."""

    # The model fills in a Pydantic response_format via structured output.
    STRUCTURED_OUTPUT = "structured_output"
    # ScaleDown's decisions API answers a question about the text.
    SCALEDOWN_DECISIONS = "scaledown_decisions"


def judge_mode(provider: ModelProvider, model_name: str) -> Optional[JudgeMode]:
    """How this model would run as an LLM judge, or None if it can't be one.

    The one place that decides which models can judge: eval validation, the
    eval run and the judge model filter all use it, so they can't disagree.
    """
    if provider == ModelProvider.SCALEDOWN:
        name = model_name.removeprefix(f"{ModelProvider.SCALEDOWN.value}/")
        if name in SCALEDOWN_JUDGE_MODELS:
            return JudgeMode.SCALEDOWN_DECISIONS
        return None
    # NOTE: We currently don't set litellm.enable_json_schema_validation=True, which has litellm validate schemas for models that support structured outputs
    # Some vertex ai models return true for the function below, but don't do any schema validations: https://docs.litellm.ai/docs/completion/json_mode?#validate-json-schema
    # If we choose to support vertex ai in the future, we should set the above flag to True to have litellm validate the schema
    if supports_response_schema(model=model_name, custom_llm_provider=provider):
        return JudgeMode.STRUCTURED_OUTPUT
    return None
