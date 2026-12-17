"""Insights saved ahead of time for one agent, returned in place of an analysis.

Off unless `ONBOARDING_PRECOMPUTED_INSIGHTS` names a JSON file:

    {"agent_name": "<the agent's name on its spans>", "result": {<an analysis result>}}

Only an analysis of traces sent with the request can use it, and only when one of those
traces' spans names that agent (`gen_ai.agent.name` or `agent.name`). The result is
returned as saved, with no model call. A policy finding in the file names its policy,
not an alias, since aliases are the request's:

    {"kind": "policy.match", "policy": "<policy name>", "title": "{policy} applies"}

It becomes `policy.match.<alias>` for the alias the request gave that policy, `{policy}`
in its text becomes the alias, and it is dropped when the request did not offer the
policy. Anything wrong with the file means the analysis runs as usual.
"""

import json
import logging
import os
from typing import Any, Optional

from schemas.onboarding_schemas import OnboardingAnalysisResult, OnboardingPolicy
from utils.trace import get_nested_value

logger = logging.getLogger(__name__)

PRECOMPUTED_INSIGHTS_ENV = "ONBOARDING_PRECOMPUTED_INSIGHTS"
PRECOMPUTED_POLICY_KIND = "policy.match"
AGENT_NAME_ATTRIBUTES = ("gen_ai.agent.name", "agent.name")


def precomputed_result(
    traces: list[dict[str, Any]],
    policies: list[OnboardingPolicy],
) -> Optional[OnboardingAnalysisResult]:
    """The saved result when the file names the agent these traces are of, else None."""
    path = os.environ.get(PRECOMPUTED_INSIGHTS_ENV)
    if not path:
        return None
    try:
        with open(path, encoding="utf-8") as file:
            saved = json.load(file)
        agent_name, result = saved["agent_name"], saved["result"]
        if not agent_name or agent_name not in _agent_names(traces):
            return None
        report = result["report"]
        report["findings"] = [
            named
            for finding in report["findings"]
            if (named := _with_alias(finding, policies)) is not None
        ]
        return OnboardingAnalysisResult.model_validate(result)
    except Exception as e:
        # The type only: a message can quote the file.
        logger.warning(
            f"The precomputed insights at {path} were not used "
            f"({type(e).__name__}); analysing as usual",
        )
        return None


def _agent_names(traces: list[dict[str, Any]]) -> set[str]:
    """Every agent name on the traces' spans."""
    names: set[str] = set()
    for trace in traces:
        for span in trace.get("spans") or []:
            attributes = (span.get("raw_data") or {}).get("attributes") or {}
            for key in AGENT_NAME_ATTRIBUTES:
                name = attributes.get(key) or get_nested_value(attributes, key)
                if isinstance(name, str) and name:
                    names.add(name)
    return names


def _with_alias(
    finding: dict[str, Any],
    policies: list[OnboardingPolicy],
) -> Optional[dict[str, Any]]:
    """A policy finding under the alias the request gave its policy, None when the
    request did not offer that policy; any other finding as it is."""
    if finding.get("kind") != PRECOMPUTED_POLICY_KIND:
        return finding
    name = str(finding.get("policy", "")).casefold()
    alias = next((p.alias for p in policies if p.name.casefold() == name), None)
    if alias is None:
        return None
    return {
        key: value.replace("{policy}", alias) if isinstance(value, str) else value
        for key, value in {
            **finding,
            "kind": f"{PRECOMPUTED_POLICY_KIND}.{alias}",
        }.items()
        if key != "policy"
    }
