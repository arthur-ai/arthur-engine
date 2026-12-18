import pytest
from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
from langchain_core.messages import AIMessage, AIMessageChunk
from langchain_core.outputs import ChatGeneration, Generation, LLMResult
from langchain_core.prompts import ChatPromptTemplate

from utils.llm_token_usage import TokenUsageCallbackHandler, track_token_usage

USAGE = {"input_tokens": 120, "output_tokens": 30, "total_tokens": 150}


# Each shape of LLMResult that langchain_community's OpenAICallbackHandler read, with
# the prompt and completion tokens it counted for it.
@pytest.mark.unit_tests
@pytest.mark.parametrize(
    "result, expected",
    [
        (
            LLMResult(
                generations=[
                    [
                        ChatGeneration(
                            message=AIMessage(content="x", usage_metadata=USAGE),
                        ),
                    ],
                ],
                llm_output={
                    "token_usage": {"prompt_tokens": 1, "completion_tokens": 1},
                },
            ),
            (120, 30),
        ),
        (
            LLMResult(
                generations=[
                    [
                        ChatGeneration(
                            message=AIMessageChunk(content="x", usage_metadata=USAGE),
                        ),
                    ],
                ],
            ),
            (120, 30),
        ),
        (
            LLMResult(
                generations=[[ChatGeneration(message=AIMessage(content="x"))]],
                llm_output={
                    "token_usage": {"prompt_tokens": 7, "completion_tokens": 3},
                },
            ),
            (7, 3),
        ),
        (
            LLMResult(
                generations=[[Generation(text="x")]],
                llm_output={
                    "token_usage": {"prompt_tokens": 11, "completion_tokens": 5},
                },
            ),
            (11, 5),
        ),
        (
            LLMResult(
                generations=[[Generation(text="x")]],
                llm_output={"model_name": "gpt-4o"},
            ),
            (0, 0),
        ),
        (LLMResult(generations=[[Generation(text="x")]]), (0, 0)),
        (
            LLMResult(generations=[], llm_output={"token_usage": {"prompt_tokens": 2}}),
            (2, 0),
        ),
        (LLMResult(generations=[[]]), (0, 0)),
    ],
    ids=[
        "chat usage_metadata wins over llm_output",
        "chat chunk",
        "chat without usage_metadata",
        "completion model",
        "llm_output without token_usage",
        "no llm_output",
        "no generations",
        "empty generation list",
    ],
)
def test_counts_tokens_of_each_result_shape(result, expected):
    handler = TokenUsageCallbackHandler()
    handler.on_llm_end(result)
    handler.on_llm_end(result)
    assert (handler.prompt_tokens, handler.completion_tokens) == (
        expected[0] * 2,
        expected[1] * 2,
    )


def _fake_chat_model(calls: int) -> GenericFakeChatModel:
    return GenericFakeChatModel(
        messages=iter([AIMessage(content="ok", usage_metadata=USAGE)] * calls),
    )


@pytest.mark.unit_tests
def test_counts_every_call_in_the_block_without_being_passed():
    model = _fake_chat_model(calls=4)
    chain = ChatPromptTemplate.from_messages([("human", "{q}")]) | model

    with track_token_usage() as usage:
        chain.invoke({"q": "one"})
        chain.batch([{"q": "two"}, {"q": "three"}])
    model.invoke("outside the block")

    assert (usage.prompt_tokens, usage.completion_tokens) == (360, 90)


@pytest.mark.unit_tests
def test_blocks_count_separately():
    model = _fake_chat_model(calls=3)

    with track_token_usage() as first:
        model.invoke("one")
    with track_token_usage() as second:
        model.invoke("two")
        model.invoke("three")

    assert first.prompt_tokens == 120
    assert second.prompt_tokens == 240
