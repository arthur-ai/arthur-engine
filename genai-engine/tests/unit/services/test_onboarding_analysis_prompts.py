"""The onboarding analysis prompt Arthur seeds: the agent's instructions, its first
message and its tools, exactly as the analysis sends them."""

import json
import re
from typing import Generator, cast

import pytest
from sqlalchemy.orm import Session

from repositories.agentic_prompts_repository import AgenticPromptRepository
from repositories.system_task_repository import (
    SystemTaskRepository,
    onboarding_analysis_prompts,
)
from schemas.agentic_prompt_schemas import AgenticPrompt
from services.internal_agent.instruction_files import skill
from services.internal_agent.sub_agent_tool import DELEGATE
from services.onboarding.analysis_explore import (
    AGENT_PROMPT_NAME,
    EXPLORE_SYSTEM_PROMPT,
    EXPLORE_USER_MESSAGE,
    READER_PROMPT_NAME,
    READER_SYSTEM_PROMPT,
    READER_USER_MESSAGE,
    USER_MESSAGE_VARIABLES,
    agent_definitions,
)
from services.onboarding.answer import ANSWER_TOOL
from services.trace_tools.catalog_tools import (
    trace_and_catalog_definitions,
    trace_and_catalog_tool_set,
)
from tests.clients.base_test_client import override_get_db_session
from tests.unit.services.trace_tools.fake_source import FakeTraceSource
from utils.constants import (
    ARTHUR_SYSTEM_TASK_ID,
    EMPTY_MODEL_NAME,
    EMPTY_MODEL_PROVIDER,
    PRODUCTION_TAG,
)


@pytest.fixture
def db_session() -> Generator[Session, None, None]:
    session = override_get_db_session()
    SystemTaskRepository(session).initialize_system_tasks()
    yield session
    session.close()


def _production(db_session: Session) -> AgenticPrompt:
    return cast(
        AgenticPrompt,
        AgenticPromptRepository(db_session).get_llm_item(
            ARTHUR_SYSTEM_TASK_ID,
            AGENT_PROMPT_NAME,
            PRODUCTION_TAG,
        ),
    )


@pytest.mark.unit_tests
def test_the_agent_prompt_is_seeded_production_on_the_default_model(
    db_session: Session,
) -> None:
    saved = _production(db_session)

    assert saved.model_provider == EMPTY_MODEL_PROVIDER
    assert saved.model_name == EMPTY_MODEL_NAME
    assert sorted(saved.variables) == sorted(USER_MESSAGE_VARIABLES)
    assert saved.tags == [PRODUCTION_TAG]
    # No answer format, which would keep the model from calling its tools, and no
    # answer limit: the model that runs it is the instance's default.
    assert saved.config is None or (
        saved.config.response_format is None and saved.config.max_tokens is None
    )


@pytest.mark.unit_tests
def test_the_seeded_prompt_is_what_the_loop_built_byte_for_byte(
    db_session: Session,
) -> None:
    # What the loop sent before it read a saved prompt: the instruction files, the
    # first message's template, and the tool set's definitions in their order; then
    # delegate and submit_answer.
    built = trace_and_catalog_tool_set(FakeTraceSource([])).definitions()
    saved = _production(db_session)

    assert [(m.role, m.content) for m in saved.messages] == [
        ("system", EXPLORE_SYSTEM_PROMPT),
        ("user", EXPLORE_USER_MESSAGE),
    ]
    assert saved.tools is not None
    assert [t.function.name for t in saved.tools][-2:] == [DELEGATE, ANSWER_TOOL]
    assert json.dumps(
        [t.model_dump(mode="json") for t in saved.tools[:-2]],
    ) == json.dumps([t.model_dump(mode="json") for t in built])
    assert trace_and_catalog_definitions() == built
    assert onboarding_analysis_prompts()[AGENT_PROMPT_NAME].tools == [
        *built,
        *agent_definitions()[-2:],
    ]
    # The answer's schema is stored and read back whole.
    assert saved.tools[-1] == agent_definitions()[-1]


@pytest.mark.unit_tests
def test_the_sub_agent_prompt_is_seeded_production_with_the_four_trace_tools(
    db_session: Session,
) -> None:
    saved = cast(
        AgenticPrompt,
        AgenticPromptRepository(db_session).get_llm_item(
            ARTHUR_SYSTEM_TASK_ID,
            READER_PROMPT_NAME,
            PRODUCTION_TAG,
        ),
    )

    assert saved.tags == [PRODUCTION_TAG]
    assert (saved.model_provider, saved.model_name) == (
        EMPTY_MODEL_PROVIDER,
        EMPTY_MODEL_NAME,
    )
    assert [(m.role, m.content) for m in saved.messages] == [
        ("system", READER_SYSTEM_PROMPT),
        ("user", READER_USER_MESSAGE),
    ]
    assert saved.variables == ["task"]
    assert saved.tools is not None
    assert [t.function.name for t in saved.tools] == [
        "agent_profile",
        "traces_search",
        "trace_read",
        "tool_calls_search",
    ]
    assert saved.config is None or saved.config.response_format is None
    assert READER_SYSTEM_PROMPT.endswith(skill("read-traces").body)


@pytest.mark.unit_tests
def test_the_first_message_keeps_every_blank_the_run_fills() -> None:
    blanks = re.findall(r"\{\{\s*(\w+)\s*\}\}", EXPLORE_USER_MESSAGE)

    assert blanks == list(USER_MESSAGE_VARIABLES)


@pytest.mark.unit_tests
def test_the_instructions_decide_from_the_agent_and_consider_names_a_question() -> None:
    prompt = EXPLORE_SYSTEM_PROMPT
    assert (
        "Decide each check from who uses the agent, what data it touches, what it can "
        "change, what outside text reaches its model and how it answers." in prompt
    )
    assert "consider: only when one real open question" in prompt
    assert "Name that question in the reason" in prompt
    assert "choose consider rather than not_needed" in prompt
    assert (
        "Doubt only moves a check up from not_needed to consider, never down from "
        "recommended to consider" in prompt
    )
    assert "These two checks are decided separately." in prompt
    assert "A check already in place is not recommended again as new" in prompt
    assert (
        "Whether the recorded activity looks like testing, a demo or a small sample "
        "is not a reason for any strength: judge the agent as it would run for real."
        in prompt
    )
    assert "A reason must not quote anything from the traces" in prompt
