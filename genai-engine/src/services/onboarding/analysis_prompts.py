"""The onboarding analysis prompts, seeded into the Arthur system task at startup.

The ML engine's onboarding analysis runs them through the saved-prompt completions route
on the instance's default model, in three steps:

- `onboarding_understand` works out what the agent is and does from a short outline of a
  few of its traces, what it declares about itself, its activity and the tools seen,
  and says whether it is sure.
- `onboarding_understand_more` looks again with more traces, only when the first answer
  was not sure; its answer replaces the first.
- `onboarding_recommendation` chooses a strength and one plain sentence for each of
  Arthur's checks and each of the organization's policies.

The answers are plain sentences, with no fixed lists of what an agent can be. The prompts
name no model: they are saved with the 'empty' placeholder and run on the instance's
default model provider. Arthur owns the text below; a customer can still edit a prompt
(a new version), and the seeder never moves `production` off a version it did not write.
"""

from typing import Any

from arthur_common.models.llm_model_providers import (
    JsonPropertySchema,
    JsonSchema,
    LLMResponseFormat,
    LLMResponseFormatEnum,
    LLMResponseSchema,
)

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
]

ONBOARDING_UNDERSTAND_PROMPT_NAME = "onboarding_understand"
ONBOARDING_UNDERSTAND_MORE_PROMPT_NAME = "onboarding_understand_more"
ONBOARDING_RECOMMENDATION_PROMPT_NAME = "onboarding_recommendation"

RECOMMENDATION_STRENGTHS = ["recommended", "consider", "not_needed"]

_UNDERSTAND_ANSWER = """Answer in plain words, one or two sentences each, as you would explain it to someone who has never seen this agent:
- in_short: one plain sentence of at most about 25 words saying what the agent is and who uses it, for someone seeing it for the first time. No names of people, ids or secrets.
- what_it_does: what the agent is for and the kind of work it carries out.
- who_uses_it: who talks to it or starts it: the organization's customers or the public, its own staff, or nobody because it runs by itself on a schedule or a trigger.
- data_it_touches: what information it reads or handles, and whether any of it is about people (names, contact details, accounts, payments, health) or is otherwise sensitive.
- what_it_can_change: what its tools can change in the world (records, messages sent, money moved, files, systems), or that it only looks things up.
- outside_content: whether free text written by people outside the organization is actually seen reaching the model (their messages, web pages, emails, files or documents they wrote), and through what: the messages people send it, or which tools return such text. A tool that returns only fields, numbers or ids from the organization's own systems does not bring outside text. When none is seen, say plainly that none was seen, not that some could reach it.
- how_it_answers: whether its answers restate or summarise text it retrieved (documents, passages, articles, search results); or pass on values from records it looked up (a status, a balance, a date); or come from the model alone; or a mix of these, saying which.
- answers_rely_on: the names of the tools or retrieval steps that return text its answers restate or summarise (documents, passages, articles, web pages, search results), written exactly as they are named above. Tools that look up records whose values are passed on, and tools that only change things, do not belong here. Leave it empty when its answers restate no retrieved text.
- sure: false only when seeing more of this agent's traces could settle something you had to guess; true otherwise. Some things traces cannot show, such as how its users are checked, who or what starts a run, or whether its users are real customers or people testing it. Those do not make you unsure: more traces would not change your answer.
- not_sure_about: a few words on what you could not tell: what more traces could settle, and anything traces cannot show. Leave it empty when there is nothing.

Describe the agent, not one conversation. Do not copy names of people, email addresses, phone numbers, account or order numbers, or secrets from the traces into your answer. If the material is thin, say what it does show and set sure to false rather than guessing."""

ONBOARDING_UNDERSTAND_SYSTEM_PROMPT = f"""You are helping set up monitoring for an AI agent. First, work out what this agent is and what it does, from a sample of its recent activity.

You get four things:
- What the agent says about itself: the instructions its model is given, the descriptions of its tools, and the models it calls. Some agents record none of this.
- Activity: how many traces, sessions and users were seen, what kinds of step the traces hold, and how many traces failed or used no tool. A trace is one request handled by the agent from start to end.
- Tools seen: each tool the agent called, how often, how often it failed, and one example of what it was given and what it returned, cut short.
- Traces: a short outline of a few traces, picked so that together they show every tool, then traces that differ in other ways: a different error, different agents, where they start, how long they are, or another conversation. Each says why it was picked, and has what was asked, what was answered, why steps failed, and the steps in between. Long text is cut short, and images and files are shown as [image] or [binary].

{_UNDERSTAND_ANSWER}"""

ONBOARDING_UNDERSTAND_USER_MESSAGE = (
    "WHAT THE AGENT SAYS ABOUT ITSELF\n{{ declared }}\n\n"
    "ACTIVITY\n{{ activity }}\n\n"
    "TOOLS SEEN\n{{ tools }}\n\n"
    "TRACES\n{{ traces }}"
)

ONBOARDING_UNDERSTAND_MORE_SYSTEM_PROMPT = f"""You are helping set up monitoring for an AI agent. You already looked at a sample of this agent's recent activity and described it, but said you were not sure about part of it. Now you get more of its traces, so you can look again.

You get three things:
- A short recap of what you were shown the first time: how many traces were outlined, and the tools and agents seen, by name with how often.
- Your first answer, including what you were not sure about.
- More traces, picked because they show tools, errors, paths through the agents or entry points the first traces did not, outlined the same way: what was asked, what was answered, and the steps in between. Long text is cut short, and images and files are shown as [image] or [binary].

Give the whole answer again, corrected and completed with what the new traces show. Keep what was already right; change only what the new traces show differently.

{_UNDERSTAND_ANSWER}"""

ONBOARDING_UNDERSTAND_MORE_USER_MESSAGE = (
    "WHAT YOU WERE SHOWN THE FIRST TIME\n{{ first_shown }}\n\n"
    "YOUR FIRST ANSWER\n{{ first_answer }}\n\n"
    "MORE TRACES\n{{ more_traces }}"
)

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


def onboarding_understanding_response_format() -> LLMResponseFormat:
    """What the agent is, in plain sentences, and whether the model is sure: the answer
    of the Understand prompt and of its follow-up."""
    sentences = {
        "what_it_does": "What the agent is for, in one or two plain sentences.",
        "who_uses_it": "Who talks to it or starts it, in one or two plain sentences.",
        "data_it_touches": "What information it handles, in one or two plain sentences.",
        "what_it_can_change": "What its tools can change, in one or two plain sentences.",
    }
    return LLMResponseFormat(
        type=LLMResponseFormatEnum.JSON_SCHEMA,
        json_schema=LLMResponseSchema.model_validate(
            {
                "name": "onboarding_understanding",
                "strict": True,
                "schema": {
                    "type": "object",
                    "properties": {
                        "in_short": {
                            "type": "string",
                            "description": "What the agent is and who uses it, in one plain sentence of at most about 25 words, with no names, ids or secrets.",
                        },
                        **{
                            name: {"type": "string", "description": description}
                            for name, description in sentences.items()
                        },
                        "sure": {
                            "type": "boolean",
                            "description": "False only when more of the agent's traces could settle something guessed.",
                        },
                        # The saved schema's top-level fields take one type each, so
                        # "nothing" is the empty text; the ML engine reads it as none.
                        "not_sure_about": {
                            "type": "string",
                            "description": "What could not be told, in a few words, whether or not more traces could settle it; empty when nothing.",
                        },
                        "outside_content": {
                            "type": "string",
                            "description": "Whether free text written outside the organization is seen reaching the model, and through what, in one or two plain sentences; none seen when only fields, numbers or ids from the organization's own systems do.",
                        },
                        "how_it_answers": {
                            "type": "string",
                            "description": "Whether its answers restate retrieved text, pass on looked-up record values, or come from the model alone, in one or two plain sentences.",
                        },
                        "answers_rely_on": {
                            "type": "array",
                            "items": {"type": "string"},
                            "description": "The tools or retrieval steps that return text the answers restate or summarise; record look-ups are not; empty when none.",
                        },
                    },
                    "required": [
                        "in_short",
                        *sentences,
                        "outside_content",
                        "how_it_answers",
                        "sure",
                        "not_sure_about",
                        "answers_rely_on",
                    ],
                    "additionalProperties": False,
                },
            },
        ),
    )


def onboarding_recommendation_response_format() -> LLMResponseFormat:
    """A strength and one plain sentence for every catalog item, and for each policy
    given. A policy's name is checked by the ML engine against the names it gave, which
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
                "name": "onboarding_three_step_recommendation",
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
