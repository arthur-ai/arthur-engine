"""The onboarding analysis prompt: recommend a strength and a plain sentence for each
of Arthur's checks and the organization's policies.
"""

import re
from typing import Generator, cast

import pytest
from arthur_common.models.llm_model_providers import LLMResponseFormat
from sqlalchemy.orm import Session

from repositories.agentic_prompts_repository import AgenticPromptRepository
from repositories.system_task_repository import (
    SystemTaskRepository,
    onboarding_analysis_prompts,
)
from schemas.agentic_prompt_schemas import AgenticPrompt
from services.onboarding.analysis_prompts import (
    CATALOG_KEYS,
    ONBOARDING_RECOMMENDATION_PROMPT_NAME,
    ONBOARDING_RECOMMENDATION_SYSTEM_PROMPT,
    RECOMMENDATION_STRENGTHS,
)
from tests.clients.base_test_client import override_get_db_session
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


def _schema(name: str):
    config = onboarding_analysis_prompts()[name].config
    assert config is not None
    assert isinstance(config.response_format, LLMResponseFormat)
    assert config.response_format.json_schema is not None
    return config.response_format.json_schema


@pytest.mark.unit_tests
def test_every_analysis_prompt_is_seeded_production_on_the_default_model(
    db_session: Session,
) -> None:
    variables = {
        ONBOARDING_RECOMMENDATION_PROMPT_NAME: [
            "already_in_place",
            "can_block",
            "catalog",
            "counts",
            "policies",
            "understanding",
        ],
    }
    assert sorted(onboarding_analysis_prompts()) == sorted(variables)
    for name in onboarding_analysis_prompts():
        saved = cast(
            AgenticPrompt,
            AgenticPromptRepository(db_session).get_llm_item(
                ARTHUR_SYSTEM_TASK_ID,
                name,
                PRODUCTION_TAG,
            ),
        )

        assert saved.model_provider == EMPTY_MODEL_PROVIDER
        assert saved.model_name == EMPTY_MODEL_NAME
        assert sorted(saved.variables) == variables[name]
        assert saved.tags == [PRODUCTION_TAG]
        assert saved.config is not None
        assert isinstance(saved.config.response_format, LLMResponseFormat)


@pytest.mark.unit_tests
def test_no_analysis_prompt_sets_an_answer_limit(db_session: Session) -> None:
    # The model that runs a prompt is the instance's default, unknown when the prompt is
    # written: a fixed limit cut off a model that reasons before it answers.
    for name, prompt in onboarding_analysis_prompts().items():
        assert prompt.config is not None
        assert prompt.config.max_tokens is None, name
        saved = cast(
            AgenticPrompt,
            AgenticPromptRepository(db_session).get_llm_item(
                ARTHUR_SYSTEM_TASK_ID,
                name,
                PRODUCTION_TAG,
            ),
        )
        assert saved.config is not None
        assert saved.config.max_tokens is None, name


@pytest.mark.unit_tests
def test_the_recommendation_decides_from_the_agent_and_consider_names_a_question() -> (
    None
):
    prompt = ONBOARDING_RECOMMENDATION_SYSTEM_PROMPT
    assert (
        "Decide each check from who uses the agent, what data it touches, what it can "
        "change, what outside text reaches its model and how it answers." in prompt
    )
    assert "consider: only when one real open question" in prompt
    assert "Name that question in the reason" in prompt
    assert "or for a question what the agent does already answers" in prompt
    assert "choose consider rather than not_needed" in prompt
    # Doubt raises not_needed to consider; it never lowers recommended.
    assert (
        "Doubt only moves a check up from not_needed to consider, never down from "
        "recommended to consider" in prompt
    )
    # Retrieval seen settles the checks on sources, whatever the recorded answers show.
    assert (
        "When how it answers says it restates or summarises retrieved text, or "
        "retrieval steps were seen, it is recommended, even when the recorded answers "
        "are short or few." in prompt
    )
    assert "This is a normal answer, not a failure" in prompt
    # Takeover text and abusive language are two rules, from two different facts.
    assert (
        "A check for text that tries to take over the agent follows whether text "
        "written outside the organization reaches its model" in prompt
    )
    assert (
        "A check for harmful or abusive language follows who uses the agent" in prompt
    )
    assert "These two checks are decided separately." in prompt
    # Abusive language concerns outsiders who write to it or read what it writes.
    assert (
        "it concerns people outside the organization who write to the agent or read "
        "what it writes, including messages it sends them" in prompt
    )
    # Grounding follows how it answers: not for record values passed on.
    assert (
        "A check that answers are true to their sources follows how the agent answers"
        in prompt
    )
    assert (
        "pass on values from records it looked up, or come from the model alone, it is not needed"
        in prompt
    )
    assert "A check already in place is not recommended again as new" in prompt
    assert "content filters its model's provider records on its model calls" in prompt
    assert "judged by what it says it checks, not by a word its name shares" in prompt
    # The kind of traffic recorded never decides a strength.
    assert (
        "Whether the recorded activity looks like testing, a demo or a small sample "
        "is not a reason for any strength: judge the agent as it would run for real."
        in prompt
    )
    # General rules only: no kinds of agent and no tool named.
    for named in ("customer support", "chatbot", "kubectl", "search_web"):
        assert named not in prompt.lower()
    item = _schema(ONBOARDING_RECOMMENDATION_PROMPT_NAME).schema.properties["items"]
    assert (
        "for consider, the open question"
        in item.items["properties"]["reason"]["description"]
    )


@pytest.mark.unit_tests
def test_the_recommendation_gives_a_strength_and_a_sentence_per_item() -> None:
    schema = _schema(ONBOARDING_RECOMMENDATION_PROMPT_NAME)

    assert schema.strict
    assert schema.schema.required == ["items", "policies"]
    item = schema.schema.properties["items"].items
    assert item["required"] == ["key", "strength", "reason"]
    assert item["properties"]["key"]["enum"] == CATALOG_KEYS
    assert (
        item["properties"]["strength"]["enum"]
        == RECOMMENDATION_STRENGTHS
        == ["recommended", "consider", "not_needed"]
    )
    assert item["additionalProperties"] is False
    policy = schema.schema.properties["policies"].items
    assert policy["required"] == ["alias", "strength", "reason"]
    assert policy["properties"]["strength"]["enum"] == RECOMMENDATION_STRENGTHS
    assert "A reason must not quote anything from the traces" in (
        ONBOARDING_RECOMMENDATION_SYSTEM_PROMPT
    )


@pytest.mark.unit_tests
def test_the_recommendation_prompt_uses_plain_words_and_no_numbered_facts() -> None:
    system = ONBOARDING_RECOMMENDATION_SYSTEM_PROMPT
    # No fact ids to cite, no card of fixed choices, no jargon for a step.
    assert not re.search(r"\bF\d+\b", system)
    for word in ("cannot_tell", "enum", "span", "(F"):
        assert word not in system, word
    prompt = onboarding_analysis_prompts()[ONBOARDING_RECOMMENDATION_PROMPT_NAME]
    assert "{{" in str(prompt.messages[1].content)
