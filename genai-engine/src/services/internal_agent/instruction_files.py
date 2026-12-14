"""The instruction files an internal agent's system prompt is made of: `AGENT.md`, how
any agent works from an application's traces, and one skill (`skills/<name>/SKILL.md`),
the job it does.

A skill file starts with a front matter block naming it and saying what it is for.
The text is sent as a message template, so a file may hold no template syntax: one
that does is refused when it is loaded.
"""

from functools import cache
from pathlib import Path

from pydantic import BaseModel, Field, ValidationError

HERE = Path(__file__).parent
AGENT_FILE = HERE / "instructions" / "AGENT.md"
SKILLS_DIR = HERE / "skills"
FRONT_MATTER = "---"
TEMPLATE_SYNTAX = ("{{", "{%", "{#")


class SkillFrontMatter(BaseModel):
    name: str
    # Each field is read on its own line: a YAML block (`description: >`) is not.
    description: str = Field(pattern=r"^[^>|]")


class Skill(BaseModel):
    name: str
    description: str
    # The file after its front matter.
    body: str


def _checked(path: Path) -> str:
    text = path.read_text(encoding="utf-8").strip()
    found = [s for s in TEMPLATE_SYNTAX if s in text]
    if found:
        raise ValueError(f"{path.name} holds template syntax: {', '.join(found)}")
    return text


@cache
def agent_instructions() -> str:
    return _checked(AGENT_FILE)


@cache
def skill(name: str) -> Skill:
    text = _checked(SKILLS_DIR / name / "SKILL.md")
    head, sep, body = text.removeprefix(FRONT_MATTER).partition(f"\n{FRONT_MATTER}\n")
    if not text.startswith(FRONT_MATTER) or not sep:
        raise ValueError(f"The {name} skill has no front matter")
    fields = dict(
        (key.strip(), value.strip())
        for key, _, value in (line.partition(":") for line in head.splitlines())
        if key.strip()
    )
    refused = ValueError(
        f"The {name} skill's front matter needs name: {name} and a one-line "
        "description",
    )
    try:
        front = SkillFrontMatter.model_validate(fields)
    except ValidationError as e:
        raise refused from e
    if front.name != name:
        raise refused
    return Skill(name=name, description=front.description, body=body.strip())


def system_prompt(skill_name: str) -> str:
    """AGENT.md, then the skill's body."""
    return agent_instructions() + "\n\n" + skill(skill_name).body
