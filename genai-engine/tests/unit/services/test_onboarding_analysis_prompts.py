"""The onboarding analysis prompts: an agent card of fixed choices, labels for what the
traces name, and a recommendation whose every reason cites the counted facts it rests on.

The card is enums only, so nothing the model writes there can carry trace content. The
recommendation's keys come from Arthur's catalog; the ML engine checks the rest.
"""

from typing import Generator, cast

import pytest
from arthur_common.models.llm_model_providers import LLMResponseFormat
from sqlalchemy.orm import Session

from repositories.agentic_prompts_repository import AgenticPromptRepository
from repositories.system_task_repository import (
    SystemTaskRepository,
    onboarding_analysis_prompts,
    seed_tag,
)
from schemas.agentic_prompt_schemas import AgenticPrompt
from services.onboarding.analysis_prompts import (
    CARD_ACTION_EFFECTS,
    CARD_AUDIENCES,
    CARD_DATA_KINDS,
    CARD_PURPOSES,
    CATALOG_KEYS,
    GUARDRAIL_CHECKS,
    ONBOARDING_PROFILE_PROMPT_NAME,
    ONBOARDING_READER_PROMPT_NAME,
    ONBOARDING_RECOMMEND_CATALOG,
    ONBOARDING_RECOMMEND_PROMPT_NAME,
    ONBOARDING_RECOMMEND_SYSTEM_PROMPT,
    ONBOARDING_TOOL_FAMILIES_PROMPT_NAME,
    ONBOARDING_TOOL_FAMILIES_SYSTEM_PROMPT,
    ONBOARDING_TOOL_READER_PROMPT_NAME,
    POLICY_STRENGTHS,
    STRENGTHS,
    TOOL_FAMILIES,
)
from tests.clients.base_test_client import override_get_db_session
from utils.constants import (
    ARTHUR_SYSTEM_TASK_ID,
    EMPTY_MODEL_NAME,
    EMPTY_MODEL_PROVIDER,
    PRODUCTION_TAG,
)

GUARDRAIL_TYPES = [
    "KeywordRule",
    "ModelHallucinationRuleV2",
    "ModelSensitiveDataRule",
    "PIIDataRule",
    "PromptInjectionRule",
    "RegexRule",
    "ToxicityRule",
]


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
        ONBOARDING_PROFILE_PROMPT_NAME: ["declared"],
        ONBOARDING_READER_PROMPT_NAME: ["spans"],
        ONBOARDING_RECOMMEND_PROMPT_NAME: ["facts", "policies", "profile"],
        ONBOARDING_TOOL_FAMILIES_PROMPT_NAME: ["names"],
        ONBOARDING_TOOL_READER_PROMPT_NAME: ["calls"],
    }
    assert sorted(onboarding_analysis_prompts()) == sorted(variables)
    for name, prompt in onboarding_analysis_prompts().items():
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
        assert seed_tag(prompt) in saved.tags
        assert saved.config is not None
        assert isinstance(saved.config.response_format, LLMResponseFormat)


@pytest.mark.unit_tests
def test_the_profile_and_the_reader_fill_in_the_same_card_of_enums_only() -> None:
    profile = _schema(ONBOARDING_PROFILE_PROMPT_NAME)
    reader = _schema(ONBOARDING_READER_PROMPT_NAME)

    assert profile == reader
    assert profile.strict
    properties = profile.schema.properties
    assert list(properties) == ["purpose", "audience", "data_kinds", "action_effects"]
    assert properties["purpose"].enum == CARD_PURPOSES
    assert properties["audience"].enum == CARD_AUDIENCES
    assert properties["data_kinds"].items == {"type": "string", "enum": CARD_DATA_KINDS}
    assert properties["action_effects"].items == {
        "type": "string",
        "enum": CARD_ACTION_EFFECTS,
    }
    for values in (CARD_PURPOSES, CARD_AUDIENCES, CARD_DATA_KINDS, CARD_ACTION_EFFECTS):
        assert "cannot_tell" in values
    # An agent no person talks to (a scheduled job, a pipeline) has an audience of its own.
    assert "none_automated" in CARD_AUDIENCES
    assert profile.schema.additionalProperties is False


@pytest.mark.unit_tests
def test_the_recommendation_chooses_from_the_catalog_and_cites_its_facts() -> None:
    schema = _schema(ONBOARDING_RECOMMEND_PROMPT_NAME)

    assert schema.strict
    assert schema.schema.required == ["items", "policies"]
    item = schema.schema.properties["items"].items
    assert item["required"] == ["key", "strength", "reason", "facts_used"]
    assert item["properties"]["key"]["enum"] == CATALOG_KEYS
    assert item["properties"]["strength"]["enum"] == STRENGTHS
    assert item["additionalProperties"] is False
    policy = schema.schema.properties["policies"].items
    assert policy["required"] == [
        "alias",
        "strength",
        "covers",
        "could_also_cover",
        "reason",
    ]
    assert (
        policy["properties"]["strength"]["enum"]
        == POLICY_STRENGTHS
        == [
            "recommended",
            "consider",
            "not_needed",
        ]
    )
    assert policy["properties"]["covers"]["items"]["enum"] == CATALOG_KEYS
    assert policy["properties"]["could_also_cover"]["enum"] == [*CATALOG_KEYS, None]
    assert policy["additionalProperties"] is False


@pytest.mark.unit_tests
def test_the_catalog_names_every_key_and_every_guardrail_type() -> None:
    for key in CATALOG_KEYS:
        assert f"- {key}:" in ONBOARDING_RECOMMEND_CATALOG
    for rule_type in GUARDRAIL_TYPES:
        assert rule_type in ONBOARDING_RECOMMEND_CATALOG


@pytest.mark.unit_tests
def test_the_recommendation_never_writes_identifying_text() -> None:
    assert (
        "Never write trace ids, URLs, names of people, secrets, or tool names "
        "containing ids." in ONBOARDING_RECOMMEND_SYSTEM_PROMPT
    )
    assert (
        "A number in a reason must be one of the counts in the facts, or a percentage "
        "of one count over another." in (ONBOARDING_RECOMMEND_SYSTEM_PROMPT)
    )


@pytest.mark.unit_tests
def test_the_recommendation_never_quotes_the_traces_read_and_takes_no_rule_hints() -> (
    None
):
    assert "never the total number of traces read" in ONBOARDING_RECOMMEND_SYSTEM_PROMPT
    assert "hint" not in ONBOARDING_RECOMMEND_SYSTEM_PROMPT.lower()
    user = onboarding_analysis_prompts()[ONBOARDING_RECOMMEND_PROMPT_NAME].messages[1]
    assert "rule_hints" not in str(user.content)


@pytest.mark.unit_tests
def test_tool_labels_are_enums_for_every_tool_guardrail_and_model() -> None:
    schema = _schema(ONBOARDING_TOOL_FAMILIES_PROMPT_NAME)

    assert schema.strict
    assert schema.schema.required == ["tools", "guardrails", "models"]
    tool = schema.schema.properties["tools"].items
    assert tool["required"] == [
        "name",
        "family",
        "touches_people_data",
        "changes_things",
        "reaches_outside",
        "outside_content",
    ]
    assert tool["properties"]["family"]["enum"] == TOOL_FAMILIES
    for question in (
        "touches_people_data",
        "changes_things",
        "reaches_outside",
        "outside_content",
    ):
        assert tool["properties"][question]["enum"] == ["yes", "no", "cannot_tell"]
    assert schema.schema.properties["guardrails"].items["required"] == [
        "name",
        "checks",
    ]
    assert schema.schema.properties["models"].items["required"] == ["name", "tier"]
    guardrail = schema.schema.properties["guardrails"].items
    assert guardrail["properties"]["checks"]["enum"] == GUARDRAIL_CHECKS


@pytest.mark.unit_tests
def test_a_guardrail_or_evaluator_maps_to_a_catalog_check_or_to_none() -> None:
    # Every guardrail and eval in the catalog, by the name after its prefix.
    catalog_checks = {
        key.split(".", 1)[1] for key in CATALOG_KEYS if not key.startswith("policy.")
    }
    assert catalog_checks <= set(GUARDRAIL_CHECKS)
    assert {"other", "not_a_check", "cannot_tell"} <= set(GUARDRAIL_CHECKS)


@pytest.mark.unit_tests
def test_the_tool_reader_answers_three_questions_with_enums_only() -> None:
    schema = _schema(ONBOARDING_TOOL_READER_PROMPT_NAME)

    assert schema.strict
    questions = ["touches_people_data", "changes_things", "reaches_outside"]
    assert schema.schema.required == questions
    assert list(schema.schema.properties) == questions
    for question in questions:
        assert schema.schema.properties[question].enum == ["yes", "no", "cannot_tell"]
    assert schema.schema.additionalProperties is False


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
def test_an_unknown_tool_family_has_an_answer_the_schema_accepts() -> None:
    # The prompt tells the model to use cannot_tell when the name and description do not
    # show something; a tool's family must then accept it, or strict output forces a guess.
    assert "Use cannot_tell when the name and description do not show it." in (
        ONBOARDING_TOOL_FAMILIES_SYSTEM_PROMPT
    )
    assert "cannot_tell" in TOOL_FAMILIES
    schema = _schema(ONBOARDING_TOOL_FAMILIES_PROMPT_NAME)
    tool = schema.schema.properties["tools"].items
    assert "cannot_tell" in tool["properties"]["family"]["enum"]


@pytest.mark.unit_tests
def test_the_catalog_holds_checks_only_and_policies_come_from_the_organization() -> (
    None
):
    # A policy template is not a policy anyone can attach: the organization's own
    # policies, given as P1…Pn, are the only policies the recommendation decides on.
    assert not [key for key in CATALOG_KEYS if key.startswith("policy.")]
    assert "policy." not in ONBOARDING_RECOMMEND_CATALOG
    assert "policy template" not in ONBOARDING_RECOMMEND_SYSTEM_PROMPT.lower()
    assert "the organization's policies as P1…Pn" in ONBOARDING_RECOMMEND_SYSTEM_PROMPT
