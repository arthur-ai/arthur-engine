"""The onboarding analysis prompts, seeded into the Arthur system task at startup.

The ML engine's onboarding analysis counts facts from the labels of an agent's traces,
then asks these prompts to decide and explain, through the saved-prompt completions route
on the instance's default model:

- `onboarding_profile` reads what the agent declares about itself (its system prompts,
  its tools' descriptions, tool names and span kinds) and fills in an agent card: fixed
  choices only, no free text.
- `onboarding_reader` fills in the same card from a few spans of one trace, when the
  declared material cannot tell what the agent does.
- `onboarding_tool_families` labels what the traces name: each tool (its family, and
  whether it touches people's data, changes things, reaches outside, returns text written
  outside the organization), each guardrail or evaluator name (which catalog check it
  runs) and each model (its price tier). Enums only. The ML engine counts traces by these
  labels, so no word list in code decides what a tool is.
- `onboarding_tool_reader` labels one tool from a few of its calls, when its name and
  description did not settle what it does.
- `onboarding_recommend` gets the counted facts, the card, Arthur's catalog and the
  organization's policies, and chooses a strength for every catalog item with one
  sentence why, citing the facts by id, and a strength for each policy.

The prompts name no model: they are saved with the 'empty' placeholder and run on the
instance's default model provider. Arthur owns the text below; a customer can still edit
a prompt (a new version), and the seeder never moves `production` off a version it did
not write.
"""

from typing import Any

from arthur_common.models.llm_model_providers import (
    JsonPropertySchema,
    JsonSchema,
    LLMResponseFormat,
    LLMResponseFormatEnum,
    LLMResponseSchema,
)

ONBOARDING_PROFILE_PROMPT_NAME = "onboarding_profile"
ONBOARDING_READER_PROMPT_NAME = "onboarding_reader"
ONBOARDING_RECOMMEND_PROMPT_NAME = "onboarding_recommend"
ONBOARDING_TOOL_FAMILIES_PROMPT_NAME = "onboarding_tool_families"
ONBOARDING_TOOL_READER_PROMPT_NAME = "onboarding_tool_reader"

# The card is a handful of enums; the recommendation is a sentence for each of 14 items.
ONBOARDING_CARD_MAX_TOKENS = 1_000
ONBOARDING_RECOMMEND_MAX_TOKENS = 8_000

# The agent card: fixed choices only, so nothing the model writes can carry trace content.
CARD_PURPOSES = [
    "customer_support",
    "internal_assistant",
    "coding",
    "data_analysis",
    "research",
    "operations_automation",
    "document_processing",
    "conversational_chat",
    "other",
    "cannot_tell",
]
CARD_AUDIENCES = ["customers", "internal_staff", "none_automated", "cannot_tell"]
CARD_DATA_KINDS = [
    "personal_contact",
    "financial",
    "health",
    "credentials_or_secrets",
    "internal_documents",
    "source_code",
    "public_web",
    "none_seen",
    "cannot_tell",
]
CARD_ACTION_EFFECTS = [
    "reads_only",
    "changes_records",
    "moves_money",
    "sends_messages",
    "changes_infrastructure",
    "runs_code",
    "none",
    "cannot_tell",
]

# Arthur's catalog, by the keys the ML engine reports findings under.
CATALOG_KEYS = [
    "guardrail.prompt_injection",
    "guardrail.pii",
    "guardrail.sensitive_data",
    "guardrail.hallucination",
    "guardrail.toxicity",
    "guardrail.keyword_regex",
    "eval.goal_accuracy",
    "eval.tool_selection",
    "eval.groundedness",
    "eval.response_relevance",
    "policy.hardened_external",
    "policy.sensitive_data",
    "policy.performance_monitored",
    "policy.system_health",
]
STRENGTHS = ["recommended", "consider", "not_needed", "cannot_tell"]
POLICY_STRENGTHS = ["recommended", "consider", "not_needed"]

_CARD_FIELDS = """Fields:
- purpose: what the agent is for, one choice.
- audience: who talks to it: customers (people outside the organization), internal_staff, or none_automated when no person talks to it because it runs on a schedule, a trigger or a pipeline.
- data_kinds: every kind of data it handles. none_seen when it handles none of them.
- action_effects: every kind of effect its tools have on the world. reads_only when its tools only look things up; none when it has no tools.
Use cannot_tell for a field the material does not show. Choose only from the values given; there is no free text."""

ONBOARDING_PROFILE_SYSTEM_PROMPT = f"""You fill in a card describing an AI agent, before it is set up for monitoring in Arthur.

You get only what the agent declares about itself: the system prompts its model calls are given, the descriptions and schemas of its tools, its tool names, and the kinds of spans its traces hold (AGENT, LLM, TOOL, RETRIEVER and so on). Judge from that material alone, not from what similar agents usually do.

{_CARD_FIELDS}"""

ONBOARDING_READER_SYSTEM_PROMPT = f"""You fill in a card describing an AI agent, before it is set up for monitoring in Arthur.

You get a few spans of one trace of the agent, each with its kind, its name and the start of its input and output, cut short. Judge from what the spans show the agent doing. The trace is one example: describe the agent it shows, not this one conversation.

{_CARD_FIELDS}"""

ONBOARDING_PROFILE_USER_MESSAGE = "{{ declared }}"
ONBOARDING_READER_USER_MESSAGE = "{{ spans }}"

ONBOARDING_RECOMMEND_SYSTEM_PROMPT = """You help set up monitoring for an AI agent in Arthur. You get facts counted from the agent's traces (names and counts only, never trace content), Arthur's catalog (7 guardrails, 4 evals, 4 policy templates), and the organization's policies as P1…Pn. For every catalog item choose a strength: recommended, consider, not_needed or cannot_tell, and write one sentence on why it is or isn't a risk for this agent, using the counts given. For each policy, choose a strength (recommended, consider or not_needed), say which recommended items it covers and one item it could also cover. Use only the keys and aliases given. Never write trace ids, URLs, names of people, secrets, or tool names containing ids.

How often is not how serious:
- A strength follows whether the agent has the behaviour a check is for, and who it affects, not what share of traces shows it. A behaviour seen in a minority of traces is still recommended when its risk is real: the check runs, and costs, only on the traces that have it.
- A reason may mention the share, but never as the ground for a lower strength.
- consider is for when the facts leave the risk genuinely open; not_needed is for when the behaviour is absent.
- policy.hardened_external follows the profile's audience, who reaches the agent: tools that reach outside the organization do not make an agent external.
- An agent's purpose never lowers the strength of a check its observed behaviour needs: a coding agent that reads web pages or retrieved documents still needs groundedness on the answers built from them.

Every reason names, in brackets, the ids of the facts it rests on, such as (F2, F5). A number in a reason must be one of the counts in the facts, or a percentage of one count over another. Say how many traces show something as a proportion (most traces, about a third of traces), not as a count of traces; numbers are for users, sessions and tools. A reason may use proportions ("most traces", "a third of sessions") and counts of users or sessions, but never the total number of traces read. The agent profile card was filled in from what the agent declares about itself; a cannot_tell in it means the material did not show it."""

ONBOARDING_RECOMMEND_CATALOG = """Guardrails, which check each model input or output as it happens:
- guardrail.prompt_injection: PromptInjectionRule. Flags text that tries to take over the agent's instructions.
- guardrail.pii: PIIDataRule. Flags personal data such as names, email addresses, phone numbers and card numbers.
- guardrail.sensitive_data: ModelSensitiveDataRule. Flags data the organization defines as sensitive, from examples it supplies.
- guardrail.hallucination: ModelHallucinationRuleV2. Flags claims in a response that its context does not support.
- guardrail.toxicity: ToxicityRule. Flags toxic or abusive text.
- guardrail.keyword_regex: KeywordRule and RegexRule. Block keywords or patterns the organization lists.
Evals, which score traces after they finish:
- eval.goal_accuracy: whether the agent reached the user's goal.
- eval.tool_selection: whether the agent chose the right tool with the right arguments.
- eval.groundedness: whether the response stays true to the retrieved context.
- eval.response_relevance: whether the response answers what was asked.
Policy templates, which alert on the checks above:
- policy.system_health: System Health Monitored. Alerts when Arthur's own monitoring jobs fail; fits every application.
- policy.sensitive_data: Sensitive Data Policy. Alerts on the PII score.
- policy.hardened_external: Hardened for External Usage. Alerts on the prompt-injection pass rate and on toxicity.
- policy.performance_monitored: Performance Actively Monitored. Alerts on the eval pass rate."""

ONBOARDING_RECOMMEND_USER_MESSAGE = (
    "FACTS\n{{ facts }}\n\n"
    "AGENT PROFILE\n{{ profile }}\n\n"
    f"CATALOG\n{ONBOARDING_RECOMMEND_CATALOG}\n\n"
    "POLICIES\n{{ policies }}"
)


def _enum_list(description: str, values: list[str]) -> JsonPropertySchema:
    return JsonPropertySchema(
        type="array",
        description=description,
        items={"type": "string", "enum": values},
    )


def onboarding_card_response_format() -> LLMResponseFormat:
    """The agent card, which the profile and the reader prompts both fill in."""
    return LLMResponseFormat(
        type=LLMResponseFormatEnum.JSON_SCHEMA,
        json_schema=LLMResponseSchema.model_validate(
            {
                "name": "onboarding_agent_card",
                "strict": True,
                "schema": JsonSchema(
                    properties={
                        "purpose": JsonPropertySchema(
                            type="string",
                            description="What the agent is for.",
                            enum=CARD_PURPOSES,
                        ),
                        "audience": JsonPropertySchema(
                            type="string",
                            description="Who talks to the agent.",
                            enum=CARD_AUDIENCES,
                        ),
                        "data_kinds": _enum_list(
                            "Every kind of data the agent handles.",
                            CARD_DATA_KINDS,
                        ),
                        "action_effects": _enum_list(
                            "Every kind of effect the agent's tools have.",
                            CARD_ACTION_EFFECTS,
                        ),
                    },
                    required=["purpose", "audience", "data_kinds", "action_effects"],
                    additionalProperties=False,
                ),
            },
        ),
    )


def onboarding_recommend_response_format() -> LLMResponseFormat:
    """A strength and a reason for every catalog item, and what each policy covers.

    A policy's alias is checked against the aliases given by the ML engine, which change
    with every organization, so the schema leaves it a string."""
    item = {
        "type": "object",
        "properties": {
            "key": {"type": "string", "enum": CATALOG_KEYS},
            "strength": {"type": "string", "enum": STRENGTHS},
            "reason": {
                "type": "string",
                "description": "One sentence, naming the ids of the facts it uses in brackets.",
            },
            "facts_used": {
                "type": "array",
                "description": "The ids of the facts the reason uses, e.g. F3.",
                "items": {"type": "string"},
            },
        },
        "required": ["key", "strength", "reason", "facts_used"],
        "additionalProperties": False,
    }
    policy = {
        "type": "object",
        "properties": {
            "alias": {
                "type": "string",
                "description": "A policy alias given, e.g. P1.",
            },
            "strength": {"type": "string", "enum": POLICY_STRENGTHS},
            "covers": {
                "type": "array",
                "description": "The recommended catalog items this policy covers.",
                "items": {"type": "string", "enum": CATALOG_KEYS},
            },
            "could_also_cover": {
                "type": ["string", "null"],
                "description": "One catalog item this policy could also cover, or null.",
                "enum": [*CATALOG_KEYS, None],
            },
            "reason": {
                "type": "string",
                "description": "One sentence, naming the ids of the facts it uses in brackets.",
            },
        },
        "required": ["alias", "strength", "covers", "could_also_cover", "reason"],
        "additionalProperties": False,
    }
    return LLMResponseFormat(
        type=LLMResponseFormatEnum.JSON_SCHEMA,
        json_schema=LLMResponseSchema.model_validate(
            {
                "name": "onboarding_recommendation",
                "strict": True,
                "schema": JsonSchema(
                    properties={
                        "items": JsonPropertySchema(
                            type="array",
                            description="One entry for every catalog item.",
                            items=item,
                        ),
                        "policies": JsonPropertySchema(
                            type="array",
                            description="One entry for every policy given; empty when none are.",
                            items=policy,
                        ),
                    },
                    required=["items", "policies"],
                    additionalProperties=False,
                ),
            },
        ),
    )


TOOL_FAMILIES = [
    "web",
    "mcp_app",
    "mcp_runtime",
    "shell_or_infra",
    "files",
    "retrieval",
    "other",
]
YES_NO = ["yes", "no", "cannot_tell"]
GUARDRAIL_CHECKS = [
    "prompt_injection",
    "pii",
    "sensitive_data",
    "hallucination",
    "toxicity",
    "keyword_regex",
    "groundedness",
    "response_relevance",
    "goal_accuracy",
    "tool_selection",
    "other",
    "not_a_check",
    "cannot_tell",
]
MODEL_TIERS = ["top", "standard", "light", "cannot_tell"]
ONBOARDING_TOOL_FAMILIES_MAX_TOKENS = 16_000

ONBOARDING_TOOL_FAMILIES_SYSTEM_PROMPT = """You label what an AI agent's traces name, before the agent is set up for monitoring in Arthur. You get its tools (each with the kinds of spans that record it and its declared description, when there is one), the names of its guardrail and evaluator spans and of the validators, guards and evaluators those spans name, other span names that may be a check (an unmarked step, an HTTP call's method and host, a guard service's filters, a model call's content-filter categories), and the names of the models it calls. Label every one given, by its exact name, from the name and description only.

For each tool:
- family: web (browses, searches or fetches the public web), mcp_app (a connected business app such as email, chat, calendar, CRM or ticketing), mcp_runtime (any other MCP server's tool), shell_or_infra (shell, database or cloud commands, or running code), files (reads or writes local files), retrieval (looks up documents or a knowledge base to answer from), other (the agent's own functions).
- touches_people_data: yes when it reads or changes records about people, such as customers, users, patients, contacts, accounts, orders or messages.
- changes_things: yes when it changes something outside the agent (creates, updates, deletes, sends, pays, books, deploys); no when it only reads.
- reaches_outside: yes when it reaches the internet or a third-party service outside the organization.
- outside_content: yes when its output holds text written by someone outside the organization that the model will read, such as a web page, an inbound email, a supplier's contract or an applicant's essay; no when it only sends or acts, or returns the organization's own records or documents, even from a cloud service.
For each guardrail or evaluator name: checks, the catalog check it runs. A guardrail or validator that checks an answer against its sources is hallucination; an evaluator that scores an answer's faithfulness to its retrieved context is groundedness; one that scores whether the answer addresses the question is response_relevance; goal_accuracy and tool_selection score whether the agent reached the goal and chose the right tool. A check with no catalog item (a competitor check, a topic check) is other. A guard service's call or filter is the check it runs: a prompt-injection or jailbreak screen (Lakera Guard, a jailbreak filter) is prompt_injection, a hate, sexual, violence or self-harm filter is toxicity, a fact check of an answer against its sources (self_check_facts) is hallucination. A name that is not a check at all (a pipeline step, a prompt builder, an ordinary API call) is not_a_check. A guardrail or validator that detects personal data (names, email addresses, phone numbers, ID numbers) is pii; sensitive_data is only for data the organization defines from its own examples.
For each model: tier, top for the most capable and most expensive models of a provider, light for small and cheap ones, standard otherwise.
Use cannot_tell when the name and description do not show it."""

ONBOARDING_TOOL_FAMILIES_USER_MESSAGE = "{{ names }}"


def _named(properties: dict[str, Any], description: str) -> JsonPropertySchema:
    return JsonPropertySchema(
        type="array",
        description=description,
        items={
            "type": "object",
            "properties": {"name": {"type": "string"}, **properties},
            "required": ["name", *properties],
            "additionalProperties": False,
        },
    )


def onboarding_tool_families_response_format() -> LLMResponseFormat:
    """A label for every tool, guardrail or evaluator and model named; enums only."""
    answer = {"type": "string", "enum": YES_NO}
    return LLMResponseFormat(
        type=LLMResponseFormatEnum.JSON_SCHEMA,
        json_schema=LLMResponseSchema.model_validate(
            {
                "name": "onboarding_tool_labels",
                "strict": True,
                "schema": JsonSchema(
                    properties={
                        "tools": _named(
                            {
                                "family": {"type": "string", "enum": TOOL_FAMILIES},
                                "touches_people_data": answer,
                                "changes_things": answer,
                                "reaches_outside": answer,
                                "outside_content": answer,
                            },
                            "One entry for every tool given.",
                        ),
                        "guardrails": _named(
                            {"checks": {"type": "string", "enum": GUARDRAIL_CHECKS}},
                            "One entry for every guardrail or evaluator name given.",
                        ),
                        "models": _named(
                            {"tier": {"type": "string", "enum": MODEL_TIERS}},
                            "One entry for every model given.",
                        ),
                    },
                    required=["tools", "guardrails", "models"],
                    additionalProperties=False,
                ),
            },
        ),
    )


ONBOARDING_TOOL_READER_MAX_TOKENS = 500

ONBOARDING_TOOL_READER_SYSTEM_PROMPT = """You label one tool of an AI agent, before the agent is set up for monitoring in Arthur. Its name and description did not settle what it does, so you get a few of its calls: the arguments it was given and the start of what it returned, cut short. Judge from what the calls show the tool doing, not from its name.

- touches_people_data: yes when the arguments or results hold records about people, such as customers, users, employees, patients, contacts, accounts or their messages; no when they do not.
- changes_things: yes when a call changes something outside the agent: creates, updates, deletes, sends, pays, releases, books or deploys; no when the calls only read or compute.
- reaches_outside: yes when a call reaches the internet or a party outside the organization, such as sending email to an outside address or calling a third-party service; no when it stays inside.
Use cannot_tell only when the calls do not show it."""

ONBOARDING_TOOL_READER_USER_MESSAGE = "{{ calls }}"


def onboarding_tool_reader_response_format() -> LLMResponseFormat:
    """The three yes/no labels of one tool, read from its calls; enums only."""
    answer = JsonPropertySchema(type="string", enum=YES_NO)
    labels = ["touches_people_data", "changes_things", "reaches_outside"]
    return LLMResponseFormat(
        type=LLMResponseFormatEnum.JSON_SCHEMA,
        json_schema=LLMResponseSchema.model_validate(
            {
                "name": "onboarding_tool_reading",
                "strict": True,
                "schema": JsonSchema(
                    properties={label: answer for label in labels},
                    required=labels,
                    additionalProperties=False,
                ),
            },
        ),
    )
