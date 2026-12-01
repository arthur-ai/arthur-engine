"""Labels for what an agent's traces name, from the `onboarding_tool_families` prompt.

The prompt gets the tool names (connector ids stripped), the span kinds that record each,
their declared descriptions (none that `leaks` flags), the guardrail span names and the
model names, and answers with enums only: each tool's family and whether it touches
people's data, changes things or reaches outside; each guardrail span's check; each
model's price tier. Code checks every answer against the names it sent and the fixed
enums; a name the model left out, or labelled with a value not in the enums, stays
unlabelled (family `other`, every question `cannot_tell`).

A reply comes in one of two shapes, and both are read: an object per tool (`name`,
`family` and the three questions), or the compact one, a string per tool, `name=` and
four letters, slash-separated or not (family, people's data, changes things, reaches
outside; COMPACT_FAMILIES and COMPACT_ANSWERS), with `name=check` per guardrail span and
`name=tier` per model. The compact reply is about a third of the tokens, and output
tokens are most of the call's time. The tools are split into batches that run in
parallel (`label_batches`); a tool whose answer fails the check is asked once more.

Labels are cached by the sorted set of names sent (tools, guardrail spans, models): in
this process, and in a small JSON file (ONBOARDING_LABEL_CACHE, default
/tmp/arthur_onboarding_labels.json; empty turns the file off) that the engine's job
processes share, for a week. The file holds names and enum labels only.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import threading
import time
from dataclasses import asdict
from typing import Any, Iterable, Mapping, Optional

from job_executors.onboarding_evidence import (
    ANSWERS,
    FAMILIES,
    Labels,
    ToolLabel,
    leaks,
)

TOOL_LABELS_PROMPT = "onboarding_tool_families"
LABEL_CACHE_ENV = "ONBOARDING_LABEL_CACHE"
DEFAULT_LABEL_CACHE = "/tmp/arthur_onboarding_labels.json"
CACHE_TTL_SECONDS = 7 * 24 * 3600
MAX_CACHE_ENTRIES = 500
# Tools per call: the answer is about 60 tokens a tool in the object shape, about 10 in
# the compact one.
MAX_TOOLS_PER_CALL = 150
# The tools are split into this many batches run in parallel, each at least
# MIN_TOOLS_PER_CALL tools, so a small agent still makes one call. The analysis runs at
# most MAX_PARALLEL_CALLS calls at once; the profile call takes the slot left over.
LABEL_PARALLEL_CALLS = 4
MIN_TOOLS_PER_CALL = 20
DESCRIPTION_CHARS = 300
GUARDRAIL_CHECKS = (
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
)
MODEL_TIERS = ("top", "standard", "light", "cannot_tell")
COMPACT_FAMILIES = {
    "w": "web",
    "a": "mcp_app",
    "m": "mcp_runtime",
    "s": "shell_or_infra",
    "f": "files",
    "r": "retrieval",
    "o": "other",
}
COMPACT_ANSWERS = {"y": "yes", "n": "no", "?": "cannot_tell"}

logger = logging.getLogger(__name__)
_MEMORY: dict[str, tuple[float, dict[str, Any]]] = {}
_LOCK = threading.Lock()


def cache_key(
    tools: Iterable[str], guardrails: Iterable[str], models: Iterable[str]
) -> str:
    body = json.dumps([sorted(tools), sorted(guardrails), sorted(models)])
    return hashlib.sha256(body.encode()).hexdigest()


def _to_json(labels: Labels) -> dict[str, Any]:
    return {
        "tools": {k: asdict(v) for k, v in labels.tools.items()},
        "guardrails": labels.guardrails,
        "models": labels.models,
    }


def _from_json(body: dict[str, Any]) -> Labels:
    return Labels(
        tools={k: ToolLabel(**v) for k, v in body["tools"].items()},
        guardrails=dict(body["guardrails"]),
        models=dict(body["models"]),
    )


class LabelCache:
    """Labels by cache key, in this process and in a JSON file shared across jobs."""

    def __init__(self, path: Optional[str] = None) -> None:
        self.path = (
            path
            if path is not None
            else os.environ.get(LABEL_CACHE_ENV, DEFAULT_LABEL_CACHE)
        )

    def _file(self) -> dict[str, list[Any]]:
        if not self.path:
            return {}
        try:
            with open(self.path) as f:
                body = json.load(f)
            return body if isinstance(body, dict) else {}
        except (OSError, ValueError):
            return {}

    def get(self, key: str) -> Optional[Labels]:
        now = time.time()
        with _LOCK:
            hit = _MEMORY.get(key) or tuple(self._file().get(key) or ()) or None
        if not hit or now - hit[0] > CACHE_TTL_SECONDS:
            return None
        try:
            return _from_json(hit[1])
        except (KeyError, TypeError):
            return None

    def covering(
        self, tools: Iterable[str], guardrails: Iterable[str], models: Iterable[str]
    ) -> Optional[Labels]:
        """The labels of these names from one fresh entry that labels them all, for
        labels wanted before the full set of names is known; None when no entry does."""
        tools, guardrails, models = set(tools), set(guardrails), set(models)
        now = time.time()
        with _LOCK:
            entries = list(_MEMORY.values()) + [
                tuple(e) for e in self._file().values() if isinstance(e, list)
            ]
        for stamp, body in entries:
            if now - stamp > CACHE_TTL_SECONDS:
                continue
            try:
                labels = _from_json(body)
            except (KeyError, TypeError):
                continue
            if (
                tools <= set(labels.tools)
                and guardrails <= set(labels.guardrails)
                and models <= set(labels.models)
            ):
                return Labels(
                    {t: labels.tools[t] for t in tools},
                    {g: labels.guardrails[g] for g in guardrails},
                    {m: labels.models[m] for m in models},
                )
        return None

    def put(self, key: str, labels: Labels) -> None:
        entry = (time.time(), _to_json(labels))
        with _LOCK:
            _MEMORY[key] = entry
            if not self.path:
                return
            body = self._file()
            body[key] = list(entry)
            # Keep the newest entries only.
            body = dict(
                sorted(body.items(), key=lambda kv: -kv[1][0])[:MAX_CACHE_ENTRIES]
            )
            tmp = f"{self.path}.{os.getpid()}.tmp"
            try:
                with open(tmp, "w") as f:
                    json.dump(body, f)
                os.replace(tmp, self.path)
            except OSError as e:
                logger.warning(f"Could not write the label cache ({type(e).__name__})")


def label_batches(names: list[str]) -> list[list[str]]:
    """The tools, sorted, in near-equal batches: up to LABEL_PARALLEL_CALLS of them, one
    per MIN_TOOLS_PER_CALL tools so a small agent makes one call, and more only past
    MAX_TOOLS_PER_CALL a batch. One empty batch when there are no tools, so the
    guardrail spans and models are still labelled."""
    names = sorted(names)
    if not names:
        return [[]]
    size = min(
        MAX_TOOLS_PER_CALL,
        max(MIN_TOOLS_PER_CALL, -(-len(names) // LABEL_PARALLEL_CALLS)),
    )
    count = -(-len(names) // size)
    # Spread evenly: 132 tools in batches of 33, not 35, 35, 35 and 27.
    step = -(-len(names) // count)
    return [names[i : i + step] for i in range(0, len(names), step)]


def labeller_input(
    tools: Mapping[str, Iterable[str]],
    descriptions: Mapping[str, str],
    guardrails: Iterable[str],
    models: Iterable[str],
    leaks_first: bool = True,
) -> str:
    """The `names` variable: one line per tool, guardrail span and model; with
    `leaks_first`, a description `leaks` flags left out, as without the PII check
    (`PiiGuard.leaks_where_built`)."""
    lines = ["TOOLS"]
    for name in sorted(tools):
        kinds = ", ".join(sorted(tools[name]))
        desc = descriptions.get(name, "")[:DESCRIPTION_CHARS]
        if leaks_first and leaks(desc):
            desc = ""
        lines.append(f"- {name} [{kinds}]" + (f": {desc}" if desc else ""))
    if len(lines) == 1:
        lines.append("(none)")
    lines.append("\nGUARDRAIL AND EVALUATOR NAMES")
    lines += [f"- {g}" for g in sorted(guardrails)] or ["(none)"]
    lines.append("\nMODELS")
    lines += [f"- {m}" for m in sorted(models)] or ["(none)"]
    return "\n".join(lines)


def parse_labels(
    content: str,
    tools: Iterable[str],
    guardrails: Iterable[str],
    models: Iterable[str],
) -> Optional[tuple[Labels, list[tuple[str, str]]]]:
    """The labels, checked against the names sent, and what failed; None when the reply
    is not a set of labels at all."""
    try:
        body = json.loads(content)
    except (TypeError, ValueError):
        return None
    if not isinstance(body, dict) or not isinstance(body.get("tools"), list):
        return None
    tools, guardrails, models = set(tools), set(guardrails), set(models)
    labels = Labels()
    failures: list[tuple[str, str]] = []
    for raw in body.get("tools") or []:
        item: Any = _compact_tool(raw) if isinstance(raw, str) else raw
        name = item.get("name") if isinstance(item, dict) else None
        if name not in tools:
            failures.append((str(name)[:60], "unknown_tool"))
            continue
        family = item.get("family")
        label = ToolLabel(
            # A family the model could not tell is `other`, as `?` is in the compact
            # reply; its answers still count. Any other family not in FAMILIES fails.
            family="other" if family == "cannot_tell" else family,
            touches_people_data=item.get("touches_people_data"),
            changes_things=item.get("changes_things"),
            reaches_outside=item.get("reaches_outside"),
            # A labeller version that does not ask leaves it cannot_tell.
            outside_content=item.get("outside_content", "cannot_tell"),
        )
        if label.family not in FAMILIES or not all(
            getattr(label, q) in ANSWERS
            for q in (
                "touches_people_data",
                "changes_things",
                "reaches_outside",
                "outside_content",
            )
        ):
            failures.append((name, "unknown_label"))
            continue
        labels.tools[name] = label
    for raw in body.get("guardrails") or []:
        item = _compact_pair(raw, "checks") if isinstance(raw, str) else raw
        name = item.get("name") if isinstance(item, dict) else None
        if name in guardrails and item.get("checks") in GUARDRAIL_CHECKS:
            labels.guardrails[name] = item["checks"]
        else:
            failures.append((str(name)[:60], "bad_guardrail_label"))
    for raw in body.get("models") or []:
        item = _compact_pair(raw, "tier") if isinstance(raw, str) else raw
        name = item.get("name") if isinstance(item, dict) else None
        if name in models and item.get("tier") in MODEL_TIERS:
            labels.models[name] = item["tier"]
        else:
            failures.append((str(name)[:60], "bad_model_label"))
    failures += [(t, "missing_tool") for t in sorted(tools - set(labels.tools))]
    return labels, failures


def _compact_tool(item: str) -> dict[str, Any]:
    """`name=f/p/c/o` (or `name=fpco`) as the object shape; a letter not in the codes
    reads as no value, which fails the label check like any other."""
    name, _, code = item.strip().rpartition("=")
    code = code.strip().lower().replace("/", "").replace(" ", "")
    if len(code) != 4:
        return {"name": name.strip() or item.strip()}
    return {
        "name": name.strip(),
        # A family the model could not tell (`?`) is `other`, the agent's own
        # functions, as for any tool it did not label; its answers still count.
        "family": "other" if code[0] == "?" else COMPACT_FAMILIES.get(code[0]),
        "touches_people_data": COMPACT_ANSWERS.get(code[1]),
        "changes_things": COMPACT_ANSWERS.get(code[2]),
        "reaches_outside": COMPACT_ANSWERS.get(code[3]),
    }


def _compact_pair(item: str, field: str) -> dict[str, str]:
    """`name=value` as the object shape, the value under `field`."""
    name, _, value = item.strip().rpartition("=")
    return {"name": name.strip(), field: value.strip()}
