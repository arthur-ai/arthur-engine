"""Token usage of the LangChain LLM calls made inside a block.

Stands in for langchain_community's get_openai_callback, of which the engine only
read the prompt and completion token counts. The handler is registered through
langchain_core's configure hook, so every LLM call made inside `track_token_usage()`
reports to it without being passed it.

langchain_core's own get_usage_metadata_callback is not used: it registers another
configure hook each time it is entered, and langchain_core never removes one, so in a
server the hooks pile up and every LLM call runs through all of them. It also drops
the usage of any response whose message does not name its model. The hook here is
registered once, at import.
"""

import threading
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any

from langchain_core.callbacks import BaseCallbackHandler
from langchain_core.messages import AIMessage
from langchain_core.outputs import ChatGeneration, LLMResult
from langchain_core.tracers.context import register_configure_hook
from pydantic import BaseModel


class TokenUsageCallbackHandler(BaseCallbackHandler):
    """Sums the prompt and completion tokens reported by each LLM call."""

    def __init__(self) -> None:
        super().__init__()
        self._lock = threading.Lock()
        self.prompt_tokens = 0
        self.completion_tokens = 0

    def on_llm_end(self, response: LLMResult, **kwargs: Any) -> None:
        prompt_tokens, completion_tokens = _token_counts(response)
        with self._lock:
            self.prompt_tokens += prompt_tokens
            self.completion_tokens += completion_tokens

    # LangChain copies handlers when it builds child run managers; every copy has to add
    # to the same totals.
    def __copy__(self) -> "TokenUsageCallbackHandler":
        return self

    def __deepcopy__(self, memo: Any) -> "TokenUsageCallbackHandler":
        return self


class LLMOutputTokenUsage(BaseModel):
    """The token_usage that models other than chat models put in llm_output."""

    prompt_tokens: int = 0
    completion_tokens: int = 0


def _token_counts(response: LLMResult) -> tuple[int, int]:
    """Chat models report usage on the message, other models in
    llm_output["token_usage"]."""
    generations = response.generations[0] if response.generations else []
    generation = generations[0] if generations else None
    if isinstance(generation, ChatGeneration) and isinstance(
        generation.message,
        AIMessage,
    ):
        usage = generation.message.usage_metadata
        if usage:
            return usage["input_tokens"], usage["output_tokens"]
    token_usage = LLMOutputTokenUsage.model_validate(
        (response.llm_output or {}).get("token_usage") or {},
    )
    return token_usage.prompt_tokens, token_usage.completion_tokens


_token_usage_handler: ContextVar[TokenUsageCallbackHandler | None] = ContextVar(
    "token_usage_handler",
    default=None,
)
register_configure_hook(_token_usage_handler, inheritable=True)


@contextmanager
def track_token_usage() -> Iterator[TokenUsageCallbackHandler]:
    """Count the tokens of every LLM call made inside the block, in any chain."""
    handler = TokenUsageCallbackHandler()
    token = _token_usage_handler.set(handler)
    try:
        yield handler
    finally:
        _token_usage_handler.reset(token)
