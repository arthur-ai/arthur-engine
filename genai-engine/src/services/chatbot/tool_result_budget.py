"""Keeps one tool result from filling the model's context window.

The chatbot sends each API response back to the model as a tool message. A list call
with spans can return megabytes of JSON, more than the model can read at once, and the
next model call then fails. A result over the budget is replaced by a preview that keeps
its shape (a few items, long values cut) plus a hint to narrow the request. Claude Code
and Codex cap tool output the same way, at 25,000 and 10,000 tokens.
"""

import json
import logging
from dataclasses import dataclass
from typing import Any, Optional

import litellm

logger = logging.getLogger(__name__)

# Trace JSON tokenizes at roughly 2.4 characters per token.
_CHARS_PER_TOKEN = 2.4
# About 20,000 tokens of trace JSON.
MAX_TOOL_RESULT_CHARS = 50_000
# On a model with a smaller input window, one result takes at most this share of it,
# leaving room for the prompt and the rest of the turn.
TOOL_RESULT_WINDOW_SHARE = 0.25

# Shrinking to fit a token count stops after this many tries.
_TOKEN_FIT_ATTEMPTS = 5

# In a preview, long values (span input and output) keep this many characters...
_PREVIEW_VALUE_CHARS = 300
# ...and lists inside the response's items (a trace's spans) keep this many entries.
_PREVIEW_NESTED_ITEMS = 5

NARROW_HINT = (
    "Narrow the request rather than asking for more of this one: use a smaller "
    "page_size (10 or less), leave include_spans off, filter by time range or name, "
    "or fetch a single item by its ID (for example GET /api/v1/traces/{trace_id})."
)


def max_tool_result_chars(input_window: Optional[int]) -> int:
    """The cap for a model with this input window in tokens; MAX_TOOL_RESULT_CHARS
    when the window is unknown or large."""
    if not input_window:
        return MAX_TOOL_RESULT_CHARS
    share = int(input_window * TOOL_RESULT_WINDOW_SHARE * _CHARS_PER_TOKEN)
    return min(MAX_TOOL_RESULT_CHARS, share)


@dataclass(frozen=True)
class ToolResultBudget:
    """How much of one API response the model reads."""

    max_chars: int = MAX_TOOL_RESULT_CHARS
    # Set when the model's input window is known. The result is then also counted in
    # that model's tokens: text other than English JSON (emoji, CJK) can take several
    # tokens per character, so the character cap alone doesn't bound it.
    max_tokens: Optional[int] = None
    model_name: Optional[str] = None

    @classmethod
    def for_model(
        cls,
        model_name: str,
        input_window: Optional[int],
    ) -> "ToolResultBudget":
        if not input_window:
            return cls()
        return cls(
            max_chars=max_tool_result_chars(input_window),
            max_tokens=int(input_window * TOOL_RESULT_WINDOW_SHARE),
            model_name=model_name,
        )


DEFAULT_TOOL_RESULT_BUDGET = ToolResultBudget()


def bound_tool_result(
    status_code: int,
    body: str,
    budget: ToolResultBudget = DEFAULT_TOOL_RESULT_BUDGET,
) -> str:
    """The tool message for an API response: in full when it fits, else a preview."""
    content = _bound_chars(status_code, body, budget.max_chars)
    if budget.max_tokens is None or budget.model_name is None:
        return content
    for _ in range(_TOKEN_FIT_ATTEMPTS):
        tokens = _count_tokens(budget.model_name, content)
        if tokens <= budget.max_tokens:
            return content
        # Shrink in proportion, with a margin: a smaller preview's mix of text differs
        max_chars = int(len(content) * budget.max_tokens / tokens * 0.9)
        content = _bound_chars(status_code, body, max_chars)
    if _count_tokens(budget.model_name, content) <= budget.max_tokens:
        return content
    # Still over: bound the UTF-8 size instead. At most 4 bytes per character keeps
    # the result within max_tokens bytes, and so within max_tokens tokens.
    max_chars = budget.max_tokens // 4
    content = _bound_chars(status_code, body, max_chars)
    # A window too small for even the status line and note gets what of them fits
    return content[:max_chars]


def _count_tokens(model_name: str, text: str) -> int:
    try:
        return int(litellm.token_counter(model=model_name, text=text))
    except Exception as e:
        logger.warning("Could not count tokens for %s: %s", model_name, e)
        # A byte-level BPE token covers at least one byte, so the UTF-8 size is
        # never below the token count
        return len(text.encode("utf-8"))


def _bound_chars(status_code: int, body: str, max_chars: int) -> str:
    status_line = f"HTTP {status_code}\n"
    if len(status_line) + len(body) <= max_chars:
        return status_line + body
    note = (
        f"[Response truncated: the body is {len(body):,} characters, more than the "
        f"{max_chars:,} that fit. Below is a preview. {NARROW_HINT}]\n"
    )
    budget = max(max_chars - len(status_line) - len(note), 0)
    return status_line + note + _preview(body, budget)


def _preview(body: str, budget: int) -> str:
    try:
        data = json.loads(body)
    except ValueError:
        return _cut(body, budget)
    shrunk = _shrink(data)
    text = _dump(shrunk)
    if len(text) <= budget:
        return text
    return _fit_main_list(shrunk, budget) or _cut(text, budget)


def _shrink(value: Any, depth: int = 0) -> Any:
    if isinstance(value, str):
        return _cut(value, _PREVIEW_VALUE_CHARS)
    if isinstance(value, dict):
        return {key: _shrink(item, depth + 1) for key, item in value.items()}
    if isinstance(value, list):
        # The response's own list (depth 0 or 1) is fitted to the budget later;
        # lists inside its items are cut here.
        if depth > 1 and len(value) > _PREVIEW_NESTED_ITEMS:
            kept = [_shrink(item, depth + 1) for item in value[:_PREVIEW_NESTED_ITEMS]]
            return kept + [f"… {len(value) - _PREVIEW_NESTED_ITEMS} more not shown"]
        return [_shrink(item, depth + 1) for item in value]
    return value


def _fit_main_list(data: Any, budget: int) -> str | None:
    """Keep as many leading items of the response's largest list as the budget allows."""
    if isinstance(data, list):
        key, items = None, data
    elif isinstance(data, dict):
        lists = [(k, v) for k, v in data.items() if isinstance(v, list)]
        if not lists:
            return None
        key, items = max(lists, key=lambda kv: len(_dump(kv[1])))
    else:
        return None

    def render(count: int) -> str:
        kept = items[:count]
        if count < len(items):
            kept = kept + [f"… {len(items) - count} more items not shown"]
        return _dump(kept if key is None else {**data, key: kept})

    best = None
    low, high = 0, len(items)
    while low <= high:
        middle = (low + high) // 2
        text = render(middle)
        if len(text) <= budget:
            best, low = text, middle + 1
        else:
            high = middle - 1
    return best


def _cut(text: str, cap: int) -> str:
    """Keep the head and tail of text within cap characters, marking what was cut."""
    if len(text) <= cap:
        return text
    marker_chars = len(f" …[{len(text):,} chars cut]… ")
    keep = max(cap - marker_chars, 0)
    head = keep * 2 // 3
    tail = keep - head
    removed = len(text) - head - tail
    return f"{text[:head]} …[{removed:,} chars cut]… {text[len(text) - tail:]}"


def _dump(value: Any) -> str:
    return json.dumps(value, separators=(",", ":"), ensure_ascii=False, default=str)
