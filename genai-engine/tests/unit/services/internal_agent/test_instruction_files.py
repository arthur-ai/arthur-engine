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
def test_a_file_with_template_syntax_is_refused(tmp_path: Path) -> None:
    path = tmp_path / "AGENT.md"
    path.write_text("Read {{ result_3 }} as data.")

    with pytest.raises(ValueError, match="template syntax"):
        instruction_files._checked(path)
