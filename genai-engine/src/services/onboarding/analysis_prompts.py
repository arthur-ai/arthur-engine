"""The onboarding analysis prompt, seeded into the Arthur system task at startup.

`onboarding_recommendation` chooses a strength and one plain sentence for each of
Arthur's checks and each of the organization's policies. The onboarding analysis
(`analysis_service`) is one tool-using agent: it does not run this prompt as written,
but takes its model and settings, with messages of its own.

The prompt names no model: it is saved with the 'empty' placeholder and runs on the
instance's default model provider. Arthur owns the text below; a customer can still edit
the prompt (a new version), and the seeder never moves `production` off a version it did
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

from catalog.checks import CATALOG_KEYS as CHECK_KEYS

# Arthur's catalog, by the keys the analysis reports findings under.
CATALOG_KEYS = list(CHECK_KEYS)

ONBOARDING_RECOMMENDATION_PROMPT_NAME = "onboarding_recommendation"

RECOMMENDATION_STRENGTHS = ["recommended", "consider", "not_needed"]

ONBOARDING_RECOMMENDATION_SYSTEM_PROMPT = """You are helping set up monitoring for an AI agent in Arthur. Someone has already worked out what the agent does. Your job is to say which of Arthur's checks this agent needs.

You get six things:
- What the agent does: who uses it, what data it touches, what it can change, whether text written outside the organization reaches its model, how it answers, and what retrieved text its answers rely on.
- Counts from its recent activity: traces, sessions, users, kinds of step, and how often each tool was called and failed.
- Whether a check can stop a message as the agent runs, or can only look at what happened afterwards.
- The checks already in place: guardrail and evaluator steps the agent already runs, guard or rail steps recorded as other kinds of step, what those steps say they check, content filters its model's provider records on its model calls, and rules already set on it in Arthur.
- The checks Arthur offers, each with a key.
- The organization's own policies, if it has any, each with a short name such as P1.

Decide each check from who uses the agent, what data it touches, what it can change, what outside text reaches its model and how it answers. For every check, choose a strength and give one plain sentence saying why:
- recommended: the agent does the thing this check is for.
- not_needed: the agent does not do the thing this check is for. This is a normal answer, not a failure: most agents need only some of the checks.
- consider: only when one real open question about this agent decides it and what the agent does leaves it open. Name that question in the reason. Do not use consider to stay on the safe side, or for a question what the agent does already answers.
When what the agent does says it is unsure about the very point a check turns on, choose consider rather than not_needed. Doubt only moves a check up from not_needed to consider, never down from recommended to consider: when what the agent does already shows the thing a check is for, it is recommended, unsure or not.

How to decide:
- A check for text that tries to take over the agent follows whether text written outside the organization reaches its model, through people's own messages or through what its tools return. When nothing written outside reaches the model, it is not needed.
- A check for harmful or abusive language follows who uses the agent: it concerns people outside the organization who write to the agent or read what it writes, including messages it sends them. Outside text that reaches the model only through tools does not make it needed. These two checks are decided separately.
- A check for personal or sensitive data is for agents that read or write information about people or other sensitive records.
- A check that answers are true to their sources follows how the agent answers: it is for answers that restate or summarise text the agent retrieved, named in the retrieved text its answers rely on, or retrieval steps seen. When how it answers says it restates or summarises retrieved text, or retrieval steps were seen, it is recommended, even when the recorded answers are short or few. When its answers pass on values from records it looked up, or come from the model alone, it is not needed.
- A check on tool choice or on reaching the goal is for agents that choose among tools and carry out work in several steps.
- A check that an answer answers what was asked is for agents that people ask questions of and that answer them.
- A check already in place is not recommended again as new: choose not_needed and say it is already in place. It counts as in place only when it checks the same thing as the catalog item, judged by what it says it checks, not by a word its name shares with the item.
- Go by what the agent does and who it affects, not by how often. Something seen in only a few traces still needs its check when the risk is real.
- Whether the recorded activity looks like testing, a demo or a small sample is not a reason for any strength: judge the agent as it would run for real.
- A check that cannot stop a message as the agent runs is still worth recommending when the agent needs it: it then reports what happened afterwards.

For each policy given, choose the same kind of strength for whether it fits this agent, with one plain sentence why. When no policies are given, return none.

Write each reason for someone who has not seen the traces. A reason must not quote anything from the traces: no names of people, email addresses, phone numbers, ids, web addresses, secrets, or text copied from a request or an answer. Tool names and counts are fine. Use only the keys and policy names given."""

ONBOARDING_RECOMMENDATION_USER_MESSAGE = (
    "WHAT THE AGENT DOES\n{{ understanding }}\n\n"
    "COUNTS\n{{ counts }}\n\n"
    "CAN A CHECK STOP A MESSAGE AS THE AGENT RUNS\n{{ can_block }}\n\n"
    "CHECKS ALREADY IN PLACE\n{{ already_in_place }}\n\n"
    "CHECKS ARTHUR OFFERS\n{{ catalog }}\n\n"
    "POLICIES\n{{ policies }}"
)


def onboarding_recommendation_response_format() -> LLMResponseFormat:
    """A strength and one plain sentence for every catalog item, and for each policy
    given. A policy's name is checked against the names the analysis gave, which
    change with every organization, so the schema leaves it a string."""

    def decision(named: dict[str, Any]) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                **named,
                "strength": {"type": "string", "enum": RECOMMENDATION_STRENGTHS},
                "reason": {
                    "type": "string",
                    "description": "One plain sentence, quoting nothing from the traces; for consider, the open question that decides it.",
                },
            },
            "required": [*named, "strength", "reason"],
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
                            description="One entry for every check offered.",
                            items=decision(
                                {"key": {"type": "string", "enum": CATALOG_KEYS}},
                            ),
                        ),
                        "policies": JsonPropertySchema(
                            type="array",
                            description="One entry for every policy given; empty when none are.",
                            items=decision(
                                {
                                    "alias": {
                                        "type": "string",
                                        "description": "A policy name given, e.g. P1.",
                                    },
                                },
                            ),
                        ),
                    },
                    required=["items", "policies"],
                    additionalProperties=False,
                ),
            },
        ),
    )
