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


@pytest.mark.unit_tests
@pytest.mark.parametrize(
    "head",
    [
        "name: another-skill\ndescription: Reads traces.",
        "name: front-matter-check\ndescription: >",
        "name: front-matter-check\ndescrption: Reads traces.",
        "description: Reads traces.",
        "name: front-matter-check\ndescription:",
    ],
)
def test_a_skill_whose_front_matter_does_not_name_and_describe_it_is_refused(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    head: str,
) -> None:
    (tmp_path / "front-matter-check").mkdir()
    (tmp_path / "front-matter-check" / "SKILL.md").write_text(
        f"---\n{head}\n---\nThe job.",
    )
    monkeypatch.setattr(instruction_files, "SKILLS_DIR", tmp_path)
    instruction_files.skill.cache_clear()

    with pytest.raises(ValueError, match="front matter"):
        instruction_files.skill("front-matter-check")
    instruction_files.skill.cache_clear()
