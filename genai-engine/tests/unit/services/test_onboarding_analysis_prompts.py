"""The onboarding analysis prompts: understand the agent from an outline of its traces,
look again only when not sure, then recommend a strength and a plain sentence for each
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
    ONBOARDING_UNDERSTAND_MORE_PROMPT_NAME,
    ONBOARDING_UNDERSTAND_MORE_SYSTEM_PROMPT,
    ONBOARDING_UNDERSTAND_PROMPT_NAME,
    ONBOARDING_UNDERSTAND_SYSTEM_PROMPT,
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
        ONBOARDING_UNDERSTAND_PROMPT_NAME: ["activity", "declared", "tools", "traces"],
        ONBOARDING_UNDERSTAND_MORE_PROMPT_NAME: [
            "first_answer",
            "first_shown",
            "more_traces",
        ],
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


THREE_STEP_PROMPTS = {
    ONBOARDING_UNDERSTAND_PROMPT_NAME: ONBOARDING_UNDERSTAND_SYSTEM_PROMPT,
    ONBOARDING_UNDERSTAND_MORE_PROMPT_NAME: ONBOARDING_UNDERSTAND_MORE_SYSTEM_PROMPT,
    ONBOARDING_RECOMMENDATION_PROMPT_NAME: ONBOARDING_RECOMMENDATION_SYSTEM_PROMPT,
}


@pytest.mark.unit_tests
def test_understand_and_its_follow_up_answer_in_plain_sentences_and_say_if_sure() -> (
    None
):
    sentences = ["what_it_does", "who_uses_it", "data_it_touches", "what_it_can_change"]
    for name in (
        ONBOARDING_UNDERSTAND_PROMPT_NAME,
        ONBOARDING_UNDERSTAND_MORE_PROMPT_NAME,
    ):
        schema = _schema(name)

        assert schema.strict
        assert schema.schema.required == [
            "in_short",
            *sentences,
            "outside_content",
            "how_it_answers",
            "sure",
            "not_sure_about",
            "answers_rely_on",
        ]
        for decided in ("outside_content", "how_it_answers"):
            assert schema.schema.properties[decided].type == "string"
            assert schema.schema.properties[decided].enum is None
        assert "none seen when only fields, numbers or ids" in str(
            schema.schema.properties["outside_content"].description,
        )
        assert schema.schema.additionalProperties is False
        for sentence in sentences:
            # Free text: no fixed list of what an agent can be.
            assert schema.schema.properties[sentence].type == "string"
            assert schema.schema.properties[sentence].enum is None
        # The line the wizard shows first: one short sentence.
        assert schema.schema.properties["in_short"].type == "string"
        assert "at most about 25 words" in str(
            schema.schema.properties["in_short"].description,
        )
        assert schema.schema.properties["sure"].type == "boolean"
        # One type a field: empty text stands for nothing to say.
        assert schema.schema.properties["not_sure_about"].type == "string"
        assert "empty when nothing" in str(
            schema.schema.properties["not_sure_about"].description,
        )
        # The tools or retrieval steps the answers rest on, by name; none is empty.
        relied_on = schema.schema.properties["answers_rely_on"]
        assert relied_on.type == "array"
        assert relied_on.items == {"type": "string"}
    assert _schema(ONBOARDING_UNDERSTAND_PROMPT_NAME) == _schema(
        ONBOARDING_UNDERSTAND_MORE_PROMPT_NAME,
    )
    for system in (
        ONBOARDING_UNDERSTAND_SYSTEM_PROMPT,
        ONBOARDING_UNDERSTAND_MORE_SYSTEM_PROMPT,
    ):
        assert "- in_short: one plain sentence of at most about 25 words" in system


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
def test_sure_means_more_traces_would_not_change_the_answer() -> None:
    for prompt in (
        ONBOARDING_UNDERSTAND_SYSTEM_PROMPT,
        ONBOARDING_UNDERSTAND_MORE_SYSTEM_PROMPT,
    ):
        assert (
            "- sure: false only when seeing more of this agent's traces could settle "
            "something you had to guess" in prompt
        )
        # What traces cannot show is said, without being unsure about it.
        assert "Those do not make you unsure" in prompt
        assert "anything traces cannot show" in prompt


@pytest.mark.unit_tests
def test_understand_asks_in_plain_words_what_the_answers_rely_on() -> None:
    for prompt in (
        ONBOARDING_UNDERSTAND_SYSTEM_PROMPT,
        ONBOARDING_UNDERSTAND_MORE_SYSTEM_PROMPT,
    ):
        assert "- answers_rely_on: the names of the tools or retrieval steps" in prompt
        assert "return text its answers restate or summarise" in prompt
        # Record look-ups whose values are passed on are not retrieved text.
        assert "Tools that look up records whose values are passed on" in prompt
        assert "Leave it empty when its answers restate no retrieved text" in prompt
        assert (
            "- outside_content: whether free text written by people outside the "
            "organization is actually seen reaching the model" in prompt
        )
        # Fields, numbers or ids from the organization's own systems are not outside
        # text, and nothing seen is said plainly rather than as a possibility.
        assert (
            "A tool that returns only fields, numbers or ids from the organization's "
            "own systems does not bring outside text." in prompt
        )
        assert "say plainly that none was seen, not that some could reach it" in prompt
        assert "- how_it_answers: whether its answers restate or summarise" in prompt


@pytest.mark.unit_tests
def test_the_three_step_recommendation_gives_a_strength_and_a_sentence_per_item() -> (
    None
):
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
def test_the_three_step_prompts_use_plain_words() -> None:
    for name, system in THREE_STEP_PROMPTS.items():
        # No ids to cite, no fixed lists of choices, no tracing jargon.
        assert not re.search(r"\bF\d+\b", system), name
        for word in ("cannot_tell", "enum", "span", "(F"):
            assert word not in system, (name, word)
        user = str(onboarding_analysis_prompts()[name].messages[1].content)
        assert "{{" in user


@pytest.mark.unit_tests
def test_the_follow_up_gets_a_recap_and_new_traces_not_the_first_input_again() -> None:
    prompt = ONBOARDING_UNDERSTAND_MORE_SYSTEM_PROMPT
    assert "A short recap of what you were shown the first time" in prompt
    assert "picked because they show tools, errors, paths through the agents" in prompt
    message = onboarding_analysis_prompts()[ONBOARDING_UNDERSTAND_MORE_PROMPT_NAME]
    assert "first_input" not in str(message.messages)
    assert "{{ first_shown }}" in str(message.messages)
