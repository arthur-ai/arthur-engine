"""Seeding Arthur's own prompts into the Arthur system task.

A prompt with no `production` version gets Arthur's text, tagged `production`. Once a
version is `production`, seeding leaves the prompt alone, whatever that version's number.
"""

from typing import Generator, cast
from uuid import uuid4

import pytest
from arthur_common.models.llm_model_providers import (
    MessageRole,
    ModelProvider,
    OpenAIMessage,
)
from sqlalchemy.orm import Session

from repositories.agentic_prompts_repository import AgenticPromptRepository
from repositories.system_task_repository import (
    RETIRED_ONBOARDING_PROMPTS,
    SystemTaskRepository,
    onboarding_analysis_prompts,
)
from schemas.agentic_prompt_schemas import AgenticPrompt
from schemas.request_schemas import CreateAgenticPromptRequest
from tests.clients.base_test_client import override_get_db_session
from utils.constants import ARTHUR_SYSTEM_TASK_ID, PRODUCTION_TAG


@pytest.fixture
def db_session() -> Generator[Session, None, None]:
    session = override_get_db_session()
    SystemTaskRepository(session).initialize_system_tasks()
    yield session
    session.close()


@pytest.fixture
def prompt_name(db_session: Session) -> Generator[str, None, None]:
    """A prompt name of the test's own in the system task, deleted afterwards."""
    name = f"test_seed_{uuid4().hex}"
    yield name
    try:
        AgenticPromptRepository(db_session).delete_llm_item(ARTHUR_SYSTEM_TASK_ID, name)
    except ValueError:
        pass


def _version(session: Session, name: str, version: str = "latest") -> AgenticPrompt:
    return cast(
        AgenticPrompt,
        AgenticPromptRepository(session).get_llm_item(
            ARTHUR_SYSTEM_TASK_ID,
            name,
            version,
        ),
    )


def _save_by_hand(session: Session, name: str, text: str) -> None:
    """A version saved through the API, as a user's edit is: no tag."""
    AgenticPromptRepository(session).save_llm_item(
        task_id=ARTHUR_SYSTEM_TASK_ID,
        item_name=name,
        item=_prompt(text),
    )


def _tag_production(session: Session, name: str, version: str) -> None:
    AgenticPromptRepository(session).add_tag_to_llm_item_version(
        task_id=ARTHUR_SYSTEM_TASK_ID,
        item_name=name,
        item_version=version,
        tag=PRODUCTION_TAG,
    )


def _prompt(text: str) -> CreateAgenticPromptRequest:
    return CreateAgenticPromptRequest(
        model_name="claude-opus-5-5",
        model_provider=ModelProvider.ANTHROPIC,
        messages=[
            OpenAIMessage(role=MessageRole.SYSTEM, content=text),
            OpenAIMessage(role=MessageRole.USER, content="{{ traces }}"),
        ],
        tools=[],
    )


@pytest.mark.unit_tests
def test_a_fresh_engine_saves_each_prompt_and_tags_it_production(
    db_session: Session,
) -> None:
    for name, prompt in onboarding_analysis_prompts().items():
        production = _version(db_session, name, PRODUCTION_TAG)

        assert production.messages == prompt.messages
        assert production.tags == [PRODUCTION_TAG]


@pytest.mark.unit_tests
def test_the_onboarding_prompts_seeded_are_the_agents_and_its_helpers() -> None:
    assert sorted(onboarding_analysis_prompts()) == [
        "onboarding_agent",
        "onboarding_trace_reader",
    ]


@pytest.mark.unit_tests
def test_an_edited_production_agent_prompt_is_left_alone(db_session: Session) -> None:
    repo = SystemTaskRepository(db_session)
    _save_by_hand(db_session, "onboarding_agent", "the user's instructions")
    edited = _version(db_session, "onboarding_agent")
    _tag_production(db_session, "onboarding_agent", str(edited.version))
    try:
        repo.initialize_system_tasks()

        production = _version(db_session, "onboarding_agent", PRODUCTION_TAG)
        assert production.version == edited.version
        assert production.messages[0].content == "the user's instructions"
        assert _version(db_session, "onboarding_agent").version == edited.version
    finally:
        AgenticPromptRepository(db_session).delete_llm_item(
            ARTHUR_SYSTEM_TASK_ID,
            "onboarding_agent",
        )
        repo.initialize_system_tasks()


@pytest.mark.unit_tests
def test_start_up_deletes_the_retired_onboarding_prompts(db_session: Session) -> None:
    assert RETIRED_ONBOARDING_PROMPTS == (
        "onboarding_recommendation",
        "onboarding_understand",
        "onboarding_understand_more",
    )
    for name in RETIRED_ONBOARDING_PROMPTS:
        _save_by_hand(db_session, name, "an older prompt")
        _tag_production(db_session, name, "1")

    SystemTaskRepository(db_session).initialize_system_tasks()

    for name in RETIRED_ONBOARDING_PROMPTS:
        with pytest.raises(ValueError):
            _version(db_session, name)
    # With none left to delete, start-up still runs.
    SystemTaskRepository(db_session).initialize_system_tasks()


@pytest.mark.unit_tests
def test_start_up_makes_the_task_then_the_chatbots_prompts_then_onboardings(
    db_session: Session,
) -> None:
    repo = SystemTaskRepository(db_session)
    steps: list[str] = []
    for step in (
        "_ensure_system_task",
        "_create_chatbot_prompts",
        "_seed_onboarding_prompts",
    ):
        setattr(repo, step, lambda step=step: steps.append(step))

    repo.initialize_system_tasks()

    assert steps == [
        "_ensure_system_task",
        "_create_chatbot_prompts",
        "_seed_onboarding_prompts",
    ]


@pytest.mark.unit_tests
def test_seeding_again_adds_no_version(db_session: Session) -> None:
    before = {
        name: _version(db_session, name).version
        for name in onboarding_analysis_prompts()
    }

    SystemTaskRepository(db_session).initialize_system_tasks()
    SystemTaskRepository(db_session).initialize_system_tasks()

    for name, version in before.items():
        assert _version(db_session, name).version == version


@pytest.mark.unit_tests
def test_a_prompt_with_no_versions_is_saved_and_tagged_production(
    db_session: Session,
    prompt_name: str,
) -> None:
    SystemTaskRepository(db_session)._seed_prompt(prompt_name, _prompt("arthur text"))

    production = _version(db_session, prompt_name, PRODUCTION_TAG)
    assert production.version == 1
    assert production.messages[0].content == "arthur text"
    assert production.tags == [PRODUCTION_TAG]


@pytest.mark.unit_tests
@pytest.mark.parametrize("production_version", ["1", "2", "3"])
def test_an_existing_production_version_is_left_alone_whatever_its_number(
    db_session: Session,
    prompt_name: str,
    production_version: str,
) -> None:
    for text in ("first text", "second text", "third text"):
        _save_by_hand(db_session, prompt_name, text)
    _tag_production(db_session, prompt_name, production_version)

    SystemTaskRepository(db_session)._seed_prompt(prompt_name, _prompt("arthur text"))

    production = _version(db_session, prompt_name, PRODUCTION_TAG)
    assert production.version == int(production_version)
    assert production.tags == [PRODUCTION_TAG]
    assert _version(db_session, prompt_name).version == 3  # no version added


@pytest.mark.unit_tests
def test_versions_saved_after_production_are_untouched(
    db_session: Session,
    prompt_name: str,
) -> None:
    repo = SystemTaskRepository(db_session)
    repo._seed_prompt(prompt_name, _prompt("arthur text"))  # v1, production
    _save_by_hand(db_session, prompt_name, "the user's text")  # v2
    _save_by_hand(db_session, prompt_name, "the user's newer text")  # v3

    repo._seed_prompt(prompt_name, _prompt("newer arthur text"))

    assert _version(db_session, prompt_name, PRODUCTION_TAG).version == 1
    assert _version(db_session, prompt_name).version == 3  # no version added
    for version, text in (("2", "the user's text"), ("3", "the user's newer text")):
        later = _version(db_session, prompt_name, version)
        assert later.messages[0].content == text
        assert later.tags == []


@pytest.mark.unit_tests
def test_a_prompt_saved_by_hand_without_production_gets_arthurs_version(
    db_session: Session,
    prompt_name: str,
) -> None:
    # As on an engine where the prompt was saved through the API before seeding.
    _save_by_hand(db_session, prompt_name, "saved by hand")

    SystemTaskRepository(db_session)._seed_prompt(prompt_name, _prompt("arthur text"))

    production = _version(db_session, prompt_name, PRODUCTION_TAG)
    assert production.version == 2
    assert production.messages[0].content == "arthur text"
    assert production.tags == [PRODUCTION_TAG]
    first = _version(db_session, prompt_name, "1")
    assert first.messages[0].content == "saved by hand"
    assert first.tags == []
