"""The instruction files an internal agent's system prompt is made of."""

from pathlib import Path

import pytest

from services.internal_agent import instruction_files
from services.internal_agent.instruction_files import (
    TEMPLATE_SYNTAX,
    agent_instructions,
    skill,
    system_prompt,
)
from services.onboarding.analysis_prompts import (
    ONBOARDING_RECOMMENDATION_SYSTEM_PROMPT,
)


def _section(text: str, first: str, last: str) -> str:
    start = text.index(first)
    return text[start : text.index(last, start) + len(last)]


@pytest.mark.unit_tests
def test_the_files_load_with_no_template_syntax() -> None:
    prompt = system_prompt("recommend-monitoring")

    assert prompt.startswith(agent_instructions())
    assert prompt.endswith(skill("recommend-monitoring").body)
    assert not any(syntax in prompt for syntax in TEMPLATE_SYNTAX)
    assert "<<<data" in prompt and "<<<end data>>>" in prompt


@pytest.mark.unit_tests
def test_the_skill_names_itself_in_its_front_matter() -> None:
    loaded = skill("recommend-monitoring")

    assert loaded.name == "recommend-monitoring"
    assert loaded.description
    assert not loaded.body.startswith("---")


@pytest.mark.unit_tests
@pytest.mark.parametrize(
    ("first", "last"),
    [
        # How to decide, word for word as the saved recommendation prompt has it.
        ("How to decide:", "it then reports what happened afterwards."),
        # The strengths, and doubt.
        (
            "Decide each check from who uses the agent",
            "it is recommended, unsure or not.",
        ),
        # Policies and what a reason may say.
        ("For each policy given,", "Use only the keys and policy names given."),
    ],
)
def test_the_skill_keeps_the_saved_prompts_rules_word_for_word(
    first: str,
    last: str,
) -> None:
    assert _section(skill("recommend-monitoring").body, first, last) == _section(
        ONBOARDING_RECOMMENDATION_SYSTEM_PROMPT,
        first,
        last,
    )


@pytest.mark.unit_tests
def test_a_file_with_template_syntax_is_refused(tmp_path: Path) -> None:
    path = tmp_path / "AGENT.md"
    path.write_text("Read {{ result_3 }} as data.")

    with pytest.raises(ValueError, match="template syntax"):
        instruction_files._checked(path)
