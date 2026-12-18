import pytest
from arthur_common.models.llm_model_providers import ModelProvider

from utils.judge_mode import JudgeMode, judge_mode


@pytest.mark.unit_tests
@pytest.mark.parametrize(
    "provider,model_name,expected",
    [
        (ModelProvider.SCALEDOWN, "decisions", JudgeMode.SCALEDOWN_DECISIONS),
        (ModelProvider.SCALEDOWN, "scaledown/decisions", JudgeMode.SCALEDOWN_DECISIONS),
        (ModelProvider.SCALEDOWN, "classify", None),
        (ModelProvider.SCALEDOWN, "extract", None),
        (ModelProvider.SCALEDOWN, "summarize", None),
        (ModelProvider.SCALEDOWN, "compress", None),
        (ModelProvider.OPENAI, "gpt-4o", JudgeMode.STRUCTURED_OUTPUT),
        (ModelProvider.ANTHROPIC, "claude-sonnet-4-5", JudgeMode.STRUCTURED_OUTPUT),
        (ModelProvider.OPENAI, "gpt-3.5-turbo-instruct", None),
    ],
)
def test_judge_mode(
    provider: ModelProvider,
    model_name: str,
    expected: JudgeMode | None,
) -> None:
    assert judge_mode(provider, model_name) == expected
