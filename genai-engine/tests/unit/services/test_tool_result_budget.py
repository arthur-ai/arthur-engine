import json
from unittest.mock import patch

import litellm
import pytest

from services.chatbot.tool_result_budget import (
    MAX_TOOL_RESULT_CHARS,
    NARROW_HINT,
    ToolResultBudget,
    bound_tool_result,
    max_tool_result_chars,
)


def _traces_body(traces: int, spans: int, content_chars: int) -> str:
    """A GET /traces?include_spans=true body shaped like the one that overflowed."""
    return json.dumps(
        {
            "count": 1547,
            "traces": [
                {
                    "trace_id": f"trace-{t}",
                    "input_content": "q" * content_chars,
                    "spans": [
                        {
                            "span_id": f"span-{t}-{s}",
                            "span_name": "llm_call",
                            "output_content": "a" * content_chars,
                        }
                        for s in range(spans)
                    ],
                }
                for t in range(traces)
            ],
        },
    )


def _preview(content: str) -> str:
    """The preview part of a truncated result: after the status line and the note."""
    return content.split("\n", 2)[2]


@pytest.mark.unit_tests
def test_result_that_fits_is_unchanged():
    assert bound_tool_result(200, '{"items": []}') == 'HTTP 200\n{"items": []}'


@pytest.mark.unit_tests
def test_oversized_json_becomes_a_bounded_valid_preview():
    body = _traces_body(traces=50, spans=15, content_chars=8_000)
    assert len(body) > 6_000_000

    content = bound_tool_result(200, body)

    assert len(content) <= MAX_TOOL_RESULT_CHARS
    assert content.startswith("HTTP 200\n[Response truncated: the body is ")
    assert NARROW_HINT in content
    preview = json.loads(_preview(content))
    # Top-level fields survive, and the list says how many items were left out
    assert preview["count"] == 1547
    shown = [t for t in preview["traces"] if isinstance(t, dict)]
    assert 0 < len(shown) < 50
    assert preview["traces"][-1] == f"… {50 - len(shown)} more items not shown"
    # A trace's spans are cut to a few, and long values to a head and tail
    first = shown[0]
    assert first["trace_id"] == "trace-0"
    assert first["spans"][-1] == "… 10 more not shown"
    assert "chars cut]" in first["input_content"]
    assert len(first["input_content"]) <= 300


@pytest.mark.unit_tests
def test_oversized_text_keeps_head_and_tail():
    body = "start-" + "x" * 200_000 + "-end"

    content = bound_tool_result(500, body)

    assert len(content) <= MAX_TOOL_RESULT_CHARS
    assert content.startswith("HTTP 500\n")
    preview = _preview(content)
    assert preview.startswith("start-")
    assert preview.endswith("-end")
    assert "chars cut]" in preview


@pytest.mark.unit_tests
def test_cap_follows_a_small_model_window():
    # Unknown or large windows keep the default cap
    assert max_tool_result_chars(None) == MAX_TOOL_RESULT_CHARS
    assert max_tool_result_chars(1_000_000) == MAX_TOOL_RESULT_CHARS
    # gpt-4's 8,192-token window: a quarter of it, at 2.4 characters per token
    assert max_tool_result_chars(8_192) == 4_915

    body = _traces_body(traces=50, spans=15, content_chars=8_000)
    content = bound_tool_result(200, body, ToolResultBudget.for_model("gpt-4", 8_192))

    assert len(content) <= 4_915
    assert NARROW_HINT in content


@pytest.mark.unit_tests
def test_result_is_also_capped_in_the_models_tokens():
    # Emoji take about three gpt-4 tokens each, so the character cap alone lets
    # 14,722 tokens through to a model whose whole window is 8,192
    body = "🦄" * 4_906
    budget = ToolResultBudget.for_model("gpt-4", 8_192)
    assert budget.max_tokens == 2_048
    chars_only = bound_tool_result(200, body, ToolResultBudget(max_chars=4_915))
    assert litellm.token_counter(model="gpt-4", text=chars_only) > 8_192

    content = bound_tool_result(200, body, budget)

    assert litellm.token_counter(model="gpt-4", text=content) <= 2_048
    assert content.startswith("HTTP 200\n[Response truncated")
    assert NARROW_HINT in content


@pytest.mark.unit_tests
def test_token_cap_holds_when_tokens_cant_be_counted():
    # Without a token count the UTF-8 size bounds the result: no token is under a byte
    body = "🦄" * 4_906
    budget = ToolResultBudget.for_model("gpt-4", 8_192)
    with patch(
        "services.chatbot.tool_result_budget.litellm.token_counter",
        side_effect=ValueError("no tokenizer"),
    ):
        content = bound_tool_result(200, body, budget)

    assert len(content.encode("utf-8")) <= 2_048
    assert litellm.token_counter(model="gpt-4", text=content) <= 2_048


@pytest.mark.unit_tests
def test_token_cap_holds_when_shrinking_never_fits():
    # A count that never fits exhausts the tries; the last result is still bounded
    body = "🦄" * 4_906
    budget = ToolResultBudget.for_model("gpt-4", 8_192)
    with patch(
        "services.chatbot.tool_result_budget.litellm.token_counter",
        return_value=1_000_000,
    ) as mock_counter:
        content = bound_tool_result(200, body, budget)

    # five tries, then the final count
    assert mock_counter.call_count == 6
    assert len(content.encode("utf-8")) <= 2_048
    assert NARROW_HINT in content


@pytest.mark.unit_tests
def test_token_cap_covers_the_note_on_a_tiny_window():
    # A 1,024-token window leaves 256 tokens, fewer than the truncation note's bytes
    budget = ToolResultBudget.for_model("gpt-4", 1_024)
    with patch(
        "services.chatbot.tool_result_budget.litellm.token_counter",
        side_effect=ValueError("no tokenizer"),
    ):
        content = bound_tool_result(200, "🦄" * 4_906, budget)

    assert len(content.encode("utf-8")) <= 256
    assert content.startswith("HTTP 200\n")
