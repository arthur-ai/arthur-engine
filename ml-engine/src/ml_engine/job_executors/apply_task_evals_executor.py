"""APPLY_TASK_EVALS: puts the evals, transforms and continuous evals Create chose on an
application's GenAI Engine task, in that order, resolving each transform name to the id
the engine gave it.

Every item is keyed by name. The engine would save a second eval version or transform
under the same name, so the task is read first: an item with the same name and
definition is done, and one with a different definition is a conflict for that item
(and the continuous evals that depend on it) only. The rest still go in; the job fails
at the end naming each item that did not, so the Create checklist offers Retry.

A continuous eval's sample rate is not part of its definition: a different rate is
updated in place. Nor is being turned off, but a disabled one scores nothing, so it is
turned back on (REENABLE_DISABLED_EVALS) or the job fails naming it. One the engine
turned off because its pinned eval version was deleted is never turned back on.

Two differences are upgrades, made in place, not conflicts: a transform variable moved
from the first span to the last, and an LLM judge whose instructions the spec names as
earlier, which gets a new version on the model it had, with the continuous evals pinned
to the earlier instructions moved to it. A continuous eval pinned to a version of its
transform reads that version, which an upgrade of the transform leaves as it was: one
pinned to a version that differs from the spec's is a conflict.
"""

import logging
from dataclasses import dataclass, field
from typing import Any, Literal
from urllib.parse import quote

from pydantic import BaseModel, ConfigDict, Field, model_validator

from connectors.shield_connector import ShieldBaseConnector
from job_executors.task_management_job_executors import TaskManagementJobExecutor

LLM_AS_A_JUDGE = "llm_as_a_judge"
PAGE_SIZE = 100
# Whether a requested continuous eval found turned off on the task is turned back on (and
# counted as updated), or left off (and the job fails naming it). Re-enabling overrides
# whoever turned it off.
REENABLE_DISABLED_EVALS = True


class _Spec(BaseModel):
    # The Platform may add fields before this engine knows them.
    model_config = ConfigDict(extra="ignore")


class TaskEvalSpec(_Spec):
    name: str
    kind: str
    catalog_eval: str | None = None
    instructions: str | None = None
    # Instructions an earlier catalog saved for this judge: an eval on the task with
    # one of them is upgraded to `instructions` as a new version, not a conflict.
    earlier_instructions: list[str] = Field(default_factory=list)
    model_provider: str | None = None
    model_name: str | None = None
    config: dict[str, Any] | None = None


class TaskTransformVariableSpec(_Spec):
    variable_name: str
    # The span to read, by exact name; None reads by span_kind alone.
    span_name: str | None = None
    attribute_path: str
    fallback: str | None = None
    # Which span to read when a trace holds several that match: the last for an
    # answer (an agent's reply after its calls to the same model picked tools), or all
    # of them joined (every tool call an answer may repeat). The GenAI Engine's
    # transform variable takes it as span_selector.
    span_selector: Literal["first", "last", "all"] = "first"
    # The span kind to read (TOOL): with no span_name, every span of that kind.
    span_kind: str | None = None

    @model_validator(mode="after")
    def _names_a_span(self) -> "TaskTransformVariableSpec":
        if not self.span_name and not self.span_kind:
            raise ValueError(
                f"Variable {self.variable_name} needs a span_name, a span_kind or both.",
            )
        return self

    def body(self) -> dict[str, Any]:
        """The variable as the GenAI Engine takes it. span_selector is sent only when
        it is not the default, so every other definition stays as it was."""
        out = self.model_dump(exclude_none=True)
        if out.get("span_selector") == "first":
            out.pop("span_selector")
        return out


class TaskTransformSpec(_Spec):
    name: str
    variables: list[TaskTransformVariableSpec]


class TaskContinuousEvalVariableMapping(_Spec):
    transform_variable: str
    eval_variable: str


class TaskContinuousEvalSpec(_Spec):
    name: str
    eval_type: Literal["llm_eval", "ml_eval"]
    llm_eval_name: str
    transform: str
    transform_variable_mapping: list[TaskContinuousEvalVariableMapping]
    # The share of new traces it scores; None scores every trace.
    sample_rate: float | None = Field(default=None, gt=0, le=1)


class ApplyTaskEvalsJobSpec(_Spec):
    """The Platform's spec, parsed from the job's raw JSON: no published arthur-client
    has the model yet."""

    job_type: Literal["apply_task_evals"] = "apply_task_evals"
    scope_model_id: str
    task_id: str | None = None
    evals: list[TaskEvalSpec] = Field(default_factory=list)
    transforms: list[TaskTransformSpec] = Field(default_factory=list)
    continuous_evals: list[TaskContinuousEvalSpec] = Field(default_factory=list)


class ApplyTaskEvalsIncomplete(Exception):
    """Some items did not go on the task; the others did."""


@dataclass
class ApplyOutcome:
    created: list[str] = field(default_factory=list)
    existing: list[str] = field(default_factory=list)
    updated: list[str] = field(default_factory=list)
    # Of the updated, those turned back on; and those found off and left off.
    reenabled: list[str] = field(default_factory=list)
    left_disabled: list[str] = field(default_factory=list)
    # Found off and pinned to a deleted eval version: never turned back on.
    deleted_version: list[str] = field(default_factory=list)
    conflicts: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)

    def summary(self) -> str:
        return (
            f"{len(self.created)} created, {len(self.existing)} already there, "
            f"{len(self.updated)} updated, {len(self.reenabled)} re-enabled, "
            f"{len(self.left_disabled)} left disabled, "
            f"{len(self.conflicts)} conflicts, {len(self.errors)} errors, "
            f"{len(self.deleted_version)} on a deleted version"
        )

    def not_applied(self) -> list[str]:
        """Every item the task does not have, on, as the spec defines it."""
        return (
            self.conflicts
            + self.errors
            + [f"{label}: turned off on the task" for label in self.left_disabled]
            + self.deleted_version
        )


def _name_segment(name: str) -> str:
    """An eval's name as a path segment. The GenAI Engine decodes the path once before
    it routes it and the name again after, so a name holding a reserved character
    (`/`, `?`, `#`, `%`) is encoded twice to reach the route as itself."""
    return quote(quote(name, safe=""), safe="")


def _clean(value: Any) -> Any:
    """A config with its unset fields dropped, so {} and {"x": None} compare equal."""
    if isinstance(value, dict):
        return {k: _clean(v) for k, v in value.items() if v is not None}
    return value


def eval_matches(existing: dict[str, Any], spec: TaskEvalSpec) -> bool:
    """Whether the eval on the task is the one the spec asks for. An LLM judge is its
    instructions, and its model and settings only when the spec names them: with none
    named, the model is the engine's default at the time, which may have changed
    since, and a setting is whatever the judge was saved with."""
    if existing.get("eval_kind") != spec.kind:
        return False
    if spec.kind == LLM_AS_A_JUDGE:
        if existing.get("instructions") != spec.instructions:
            return False
        return on_named_settings(existing, spec)
    return bool(_clean(existing.get("config") or {}) == _clean(spec.config or {}))


def on_named_settings(existing: dict[str, Any], spec: TaskEvalSpec) -> bool:
    """Whether an LLM judge, or one version of it, is on the model and settings the
    spec names. What the spec does not name is not compared."""
    saved = _clean(existing.get("config") or {})
    if any(saved.get(k) != v for k, v in _clean(spec.config or {}).items()):
        return False
    if spec.model_name and existing.get("model_name") != spec.model_name:
        return False
    if spec.model_provider and existing.get("model_provider") != spec.model_provider:
        return False
    return True


def instructions_upgrade(existing: dict[str, Any], spec: TaskEvalSpec) -> bool:
    """Whether the LLM judge on the task differs from the spec only in having
    instructions the spec names as earlier: an upgrade to a new version, not a
    conflict."""
    return (
        spec.kind == LLM_AS_A_JUDGE
        and existing.get("instructions") in spec.earlier_instructions
        and eval_matches({**existing, "instructions": spec.instructions}, spec)
    )


def _variables_key(
    variables: list[Any],
) -> list[tuple[str, str, str, str | None, str, str]]:
    # A definition saved without span_selector reads the first span; the engine
    # answers with "first" for those. One saved without span_kind reads by name alone;
    # the engine answers with null for those, and with a null span_name for a variable
    # read by kind alone.
    # A fallback may be None beside a string: sorted with None first, never compared.
    return sorted(
        (
            (
                v["variable_name"],
                v.get("span_name") or "",
                v["attribute_path"],
                v.get("fallback"),
                v.get("span_selector") or "first",
                v.get("span_kind") or "",
            )
            for v in variables
        ),
        key=lambda k: (*k[:3], k[3] is not None, k[3] or "", *k[4:]),
    )


def transform_matches(existing: dict[str, Any], spec: TaskTransformSpec) -> bool:
    return _variables_key(
        (existing.get("definition") or {}).get("variables") or [],
    ) == _variables_key([v.model_dump() for v in spec.variables])


def selector_upgrades(
    existing: dict[str, Any], spec: TaskTransformSpec
) -> list[str] | None:
    """The variables a transform on the task would move from the first span to the last
    to become the spec's, or None when there are none or it differs in anything else.
    A transform saved before the selector reads the first span; a spec asking for the
    last of the same span is an upgrade, not another transform. Last to first is not
    one."""
    stored = (existing.get("definition") or {}).get("variables") or []
    if len(stored) != len(spec.variables):
        return None
    if len({v["variable_name"] for v in stored}) != len(stored):
        return None
    # A name asked for twice would read one stored variable twice and drop another.
    if len({v.variable_name for v in spec.variables}) != len(spec.variables):
        return None
    by_name = {v["variable_name"]: v for v in stored}
    upgraded: list[str] = []
    for wanted in spec.variables:
        found = by_name.get(wanted.variable_name)
        if found is None:
            return None
        key = _variables_key([found])[0]
        want = _variables_key([wanted.model_dump()])[0]
        if key[:4] != want[:4] or key[5] != want[5]:
            return None
        if key[4] == wanted.span_selector:
            continue
        if key[4] == "first" and wanted.span_selector == "last":
            upgraded.append(wanted.variable_name)
            continue
        return None
    return upgraded or None


def _mapping_key(mapping: list[Any]) -> list[tuple[str, str]]:
    return sorted((m["transform_variable"], m["eval_variable"]) for m in mapping)


def continuous_eval_matches(
    existing: dict[str, Any],
    spec: TaskContinuousEvalSpec,
    transform_id: str,
) -> bool:
    """Whether the continuous eval on the task is the one the spec defines. Its sample
    rate is left out: a different rate is an update, not a conflict. An engine that
    does not say its eval type is taken at its word on the rest."""
    return (
        existing.get("eval_type") in (None, spec.eval_type)
        and existing.get("llm_eval_name") == spec.llm_eval_name
        and str(existing.get("transform_id")) == transform_id
        and _mapping_key(existing.get("transform_variable_mapping") or [])
        == _mapping_key([m.model_dump() for m in spec.transform_variable_mapping])
    )


class TaskEvalsApplier:
    """Applies one spec to one task through the GenAI Engine's routes."""

    def __init__(self, connector: ShieldBaseConnector, logger: logging.Logger) -> None:
        self.connector = connector
        self.logger = logger
        # Each LLM judge now on the task as the spec defines it: its version, and the
        # instructions it replaces.
        self._judge_versions: dict[str, int] = {}
        self._earlier: dict[str, list[str]] = {}
        # The version of each eval the spec defines that this run found or saved as
        # the spec defines it: a continuous eval it creates is pinned to that one, not
        # to whatever is latest when the engine reads it.
        self._checked_versions: dict[str, int] = {}
        # Judges whose spec names a model or settings, by name.
        self._named_settings: dict[str, TaskEvalSpec] = {}
        # Every transform on the task equal to the spec's, by name: a continuous eval
        # on any of them is on the spec's transform.
        self._equal_transforms: dict[str, list[str]] = {}
        # Each transform the spec defines, by name: a continuous eval pinned to a
        # version of it reads that version, not the transform's latest definition.
        self._transform_specs: dict[str, TaskTransformSpec] = {}

    # -- reading the task ----------------------------------------------------------

    def _paged(self, path: str, key: str) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = []
        page = 0
        while True:
            body = self.connector.genai_json(
                "GET",
                path,
                params={"page": page, "page_size": PAGE_SIZE},
            )
            batch = (body or {}).get(key) or []
            items.extend(batch)
            if len(batch) < PAGE_SIZE:
                return items
            page += 1

    def _eval_metadata(self, task_id: str) -> list[dict[str, Any]]:
        return self._paged(f"/api/v1/tasks/{task_id}/llm_evals", "llm_metadata")

    def live_evals(self, task_id: str) -> set[str]:
        # One whose every version is deleted has no latest version to read: the engine
        # answers 404, and the eval is not on the task.
        return {
            m["name"]
            for m in self._eval_metadata(task_id)
            if len(m.get("deleted_versions") or []) < m.get("versions", 1)
        }

    def latest_eval(self, task_id: str, name: str) -> dict[str, Any]:
        latest: dict[str, Any] = self.connector.genai_json(
            "GET",
            f"/api/v1/tasks/{task_id}/llm_evals/{_name_segment(name)}/versions/latest",
        )
        return latest

    def existing_transforms(self, task_id: str) -> dict[str, list[dict[str, Any]]]:
        by_name: dict[str, list[dict[str, Any]]] = {}
        for t in self._paged(
            f"/api/v1/tasks/{task_id}/traces/transforms", "transforms"
        ):
            by_name.setdefault(t["name"], []).append(t)
        return by_name

    def deleted_eval_versions(self, task_id: str) -> dict[str, set[int]]:
        """The deleted version numbers of each eval on the task, by name."""
        return {
            m["name"]: set(m.get("deleted_versions") or [])
            for m in self._eval_metadata(task_id)
        }

    def existing_continuous_evals(
        self, task_id: str
    ) -> dict[str, list[dict[str, Any]]]:
        by_name: dict[str, list[dict[str, Any]]] = {}
        for ce in self._paged(f"/api/v1/tasks/{task_id}/continuous_evals", "evals"):
            by_name.setdefault(ce["name"], []).append(ce)
        return by_name

    def eval_version(self, task_id: str, name: str, version: int) -> dict[str, Any]:
        body: dict[str, Any] | None = self.connector.genai_json(
            "GET",
            f"/api/v1/tasks/{task_id}/llm_evals/{_name_segment(name)}/versions/{version}",
        )
        return body or {}

    def eval_version_instructions(
        self, task_id: str, name: str, version: int
    ) -> str | None:
        return self.eval_version(task_id, name, version).get("instructions")

    def transform_version(self, transform_id: str, version_id: str) -> dict[str, Any]:
        version: dict[str, Any] = self.connector.genai_json(
            "GET",
            f"/api/v1/traces/transforms/{transform_id}/versions/{version_id}",
        )
        return version

    def default_model(self) -> tuple[str, str] | None:
        body = self.connector.genai_json("GET", "/api/v1/default_model_provider") or {}
        if not body.get("provider") or not body.get("model_name"):
            return None
        return body["provider"], body["model_name"]

    # -- applying ------------------------------------------------------------------

    def apply(self, task_id: str, spec: ApplyTaskEvalsJobSpec) -> ApplyOutcome:
        outcome = ApplyOutcome()
        evals = _named_once(spec.evals, "eval", outcome)
        transforms = _named_once(spec.transforms, "transform", outcome)
        continuous_evals = _named_once(
            spec.continuous_evals, "continuous eval", outcome
        )
        # An eval named twice differently is neither: one of its name made by hand
        # does not stand in for it.
        ready_evals = self._apply_evals(task_id, evals, outcome) - (
            {e.name for e in spec.evals} - {e.name for e in evals}
        )
        transform_ids = self._apply_transforms(task_id, transforms, outcome)
        self._apply_continuous_evals(
            task_id,
            continuous_evals,
            ready_evals,
            transform_ids,
            outcome,
            unready_evals=frozenset({e.name for e in spec.evals} - ready_evals),
        )
        return outcome

    def _apply_evals(
        self,
        task_id: str,
        evals: list[TaskEvalSpec],
        outcome: ApplyOutcome,
    ) -> set[str]:
        """The evals now on the task as the spec defines them, by name, and the evals on
        the task that the spec does not define (made by hand)."""
        live = self.live_evals(task_id)
        ready: set[str] = set()
        default_model: tuple[str, str] | None = None
        for spec in evals:
            label = f"eval {spec.name}"
            found = None
            if spec.name in live:
                # Read here, so a failed read fails this eval alone, and is not taken
                # for an eval that is not there.
                try:
                    found = self.latest_eval(task_id, spec.name)
                except Exception as e:
                    outcome.errors.append(f"{label}: {_reason(e)}")
                    continue
            if found is not None:
                if eval_matches(found, spec):
                    outcome.existing.append(label)
                    ready.add(spec.name)
                    self._checked(spec, found)
                    self._ready_judge(spec, found)
                elif instructions_upgrade(found, spec):
                    # A new version of the same eval, on the model and settings it
                    # judged with.
                    try:
                        saved = self.connector.genai_json(
                            "POST",
                            f"/api/v1/tasks/{task_id}/llm_evals/{_name_segment(spec.name)}",
                            {
                                "model_provider": found.get("model_provider"),
                                "model_name": found.get("model_name"),
                                "instructions": spec.instructions,
                                **(
                                    {"config": found["config"]}
                                    if found.get("config")
                                    else {}
                                ),
                            },
                        )
                    except Exception as e:
                        outcome.errors.append(f"{label}: {_reason(e)}")
                        continue
                    outcome.updated.append(
                        f"{label}: new instructions saved as version "
                        f"{(saved or {}).get('version')}",
                    )
                    ready.add(spec.name)
                    self._checked(spec, saved)
                    self._ready_judge(spec, saved)
                else:
                    outcome.conflicts.append(
                        f"{label}: already on the task with a different definition",
                    )
                continue
            try:
                if spec.kind == LLM_AS_A_JUDGE:
                    provider, model = spec.model_provider, spec.model_name
                    if not (provider and model):
                        default_model = default_model or self.default_model()
                        if default_model is None:
                            outcome.errors.append(
                                f"{label}: the GenAI Engine has no default model "
                                "to judge with",
                            )
                            continue
                        # The spec's half of a model is kept: the default fills the
                        # other half only when it agrees with it.
                        if (provider and provider != default_model[0]) or (
                            model and model != default_model[1]
                        ):
                            outcome.errors.append(
                                f"{label}: it names only a model "
                                f"{'provider' if provider else 'name'}, and the "
                                "GenAI Engine's default model is another",
                            )
                            continue
                        provider, model = default_model
                    saved = self.connector.genai_json(
                        "POST",
                        f"/api/v1/tasks/{task_id}/llm_evals/{_name_segment(spec.name)}",
                        {
                            "model_provider": provider,
                            "model_name": model,
                            "instructions": spec.instructions,
                            **({"config": spec.config} if spec.config else {}),
                        },
                    )
                else:
                    saved = self.connector.genai_json(
                        "POST",
                        f"/api/v2/tasks/{task_id}/ml_evals/{_name_segment(spec.name)}",
                        {"eval_type": spec.kind, "config": spec.config or {}},
                    )
            except Exception as e:
                outcome.errors.append(f"{label}: {_reason(e)}")
                continue
            outcome.created.append(label)
            ready.add(spec.name)
            self._checked(spec, saved)
        return ready | (live - {spec.name for spec in evals})

    def _checked(self, spec: TaskEvalSpec, saved: dict[str, Any] | None) -> None:
        version = (saved or {}).get("version")
        if version:
            self._checked_versions[spec.name] = int(version)
            if spec.kind == LLM_AS_A_JUDGE and (
                spec.config or spec.model_name or spec.model_provider
            ):
                self._named_settings[spec.name] = spec

    def _pinned_off_named_settings(self, task_id: str, ce: dict[str, Any]) -> bool:
        """Whether a continuous eval is pinned to a version of its judge, other than
        the one this run checked, that is not on the settings the spec names: it
        judges with that version, whatever the latest one says."""
        name = ce.get("llm_eval_name") or ""
        spec = self._named_settings.get(name)
        pinned = ce.get("llm_eval_version")
        if spec is None or pinned is None:
            return False
        if int(pinned) == self._checked_versions.get(name):
            return False
        return not on_named_settings(
            self.eval_version(task_id, name, int(pinned)),
            spec,
        )

    def _ready_judge(self, spec: TaskEvalSpec, saved: dict[str, Any] | None) -> None:
        version = (saved or {}).get("version")
        if spec.kind == LLM_AS_A_JUDGE and spec.earlier_instructions and version:
            self._judge_versions[spec.name] = int(version)
            self._earlier[spec.name] = spec.earlier_instructions

    def _on_earlier_instructions(self, task_id: str, ce: dict[str, Any]) -> int | None:
        """The version to move a continuous eval to, when it is pinned to an older
        version of its judge with instructions the spec names as earlier; else None."""
        name = ce.get("llm_eval_name") or ""
        current = self._judge_versions.get(name)
        pinned = ce.get("llm_eval_version")
        if current is None or pinned is None or int(pinned) == current:
            return None
        instructions = self.eval_version_instructions(task_id, name, int(pinned))
        return current if instructions in self._earlier[name] else None

    def _on_another_transform_version(
        self,
        ce: dict[str, Any],
        spec: TaskContinuousEvalSpec,
    ) -> bool:
        """Whether a continuous eval is pinned to a version of its transform that
        differs from the spec's: it reads that version, so an upgrade of the transform
        does not reach it. One that is not pinned follows the latest definition."""
        version_id = ce.get("transform_version_id")
        transform = self._transform_specs.get(spec.transform)
        if not version_id or transform is None:
            return False
        version = self.transform_version(str(ce["transform_id"]), str(version_id))
        return not transform_matches(version, transform)

    def _apply_transforms(
        self,
        task_id: str,
        transforms: list[TaskTransformSpec],
        outcome: ApplyOutcome,
    ) -> dict[str, str]:
        """The transform id for each name now on the task as the spec defines it."""
        existing = self.existing_transforms(task_id)
        ids: dict[str, str] = {}
        for spec in transforms:
            label = f"transform {spec.name}"
            names = [v.variable_name for v in spec.variables]
            repeated = sorted({n for n in names if names.count(n) > 1})
            if repeated:
                outcome.errors.append(
                    f"{label}: names variable {', '.join(repeated)} more than once",
                )
                continue
            self._transform_specs[spec.name] = spec
            same_name = existing.get(spec.name, [])
            equal = [str(t["id"]) for t in same_name if transform_matches(t, spec)]
            # Every transform of the name that reads the first span is upgraded, not
            # only the first listed: a continuous eval may be on any of them.
            upgrades = [
                (t, upgraded)
                for t in same_name
                if (upgraded := selector_upgrades(t, spec)) is not None
            ]
            failed = False
            for found, upgraded in upgrades:
                # A new version of the same transform: the continuous evals on it that
                # are not pinned to a version read the last span from the next trace
                # on. One pinned to the earlier version is a conflict (below).
                try:
                    self.connector.genai_json(
                        "PATCH",
                        f"/api/v1/traces/transforms/{found['id']}",
                        {
                            "definition": {
                                "variables": [v.body() for v in spec.variables],
                            },
                        },
                    )
                except Exception as e:
                    outcome.errors.append(f"{label}: {_reason(e)}")
                    failed = True
                    continue
                outcome.updated.append(
                    f"{label}: {', '.join(upgraded)} moved from the first span to "
                    "the last",
                )
                equal.append(str(found["id"]))
            if equal:
                if not upgrades:
                    outcome.existing.append(label)
                ids[spec.name] = equal[0]
                self._equal_transforms[spec.name] = equal
                continue
            if failed:
                continue
            if same_name:
                outcome.conflicts.append(
                    f"{label}: already on the task with a different definition",
                )
                continue
            try:
                created = self.connector.genai_json(
                    "POST",
                    f"/api/v1/tasks/{task_id}/traces/transforms",
                    {
                        "name": spec.name,
                        "description": "Added by onboarding Create.",
                        "definition": {
                            "variables": [v.body() for v in spec.variables],
                        },
                    },
                )
            except Exception as e:
                outcome.errors.append(f"{label}: {_reason(e)}")
                continue
            outcome.created.append(label)
            ids[spec.name] = str(created["id"])
        return ids

    def _apply_continuous_evals(
        self,
        task_id: str,
        continuous_evals: list[TaskContinuousEvalSpec],
        ready_evals: set[str],
        transform_ids: dict[str, str],
        outcome: ApplyOutcome,
        unready_evals: frozenset[str] = frozenset(),
    ) -> None:
        """`unready_evals`: the evals the spec asks for that are not on the task as it
        defines them (a conflict, an error); a continuous eval on one is not applied,
        enabled or not."""
        existing = self.existing_continuous_evals(task_id)
        deleted_versions = self.deleted_eval_versions(task_id)

        def on_deleted_version(ce: dict[str, Any]) -> bool:
            return ce.get("llm_eval_version") in deleted_versions.get(
                ce.get("llm_eval_name") or "",
                set(),
            )

        for spec in continuous_evals:
            label = f"continuous eval {spec.name}"
            transform_id = transform_ids.get(spec.transform)
            if transform_id is None:
                outcome.errors.append(
                    f"{label}: its transform {spec.transform} is not on the task",
                )
                continue
            same_name = existing.get(spec.name, [])
            equal_ids = self._equal_transforms.get(spec.transform) or [transform_id]
            # A match on a live version first, then an enabled one: a disabled copy
            # beside it is left as it is. One pinned to a deleted version is off, or
            # turned off since the list was read, whatever the list said.
            candidates = [
                ce
                for ce in sorted(
                    same_name,
                    key=lambda ce: (on_deleted_version(ce), is_disabled(ce)),
                )
                if any(continuous_eval_matches(ce, spec, i) for i in equal_ids)
            ]
            # A copy pinned to a version of its transform reads that version: the
            # first that reads the spec's definition is the match.
            try:
                match = next(
                    (
                        ce
                        for ce in candidates
                        if not self._on_another_transform_version(ce, spec)
                    ),
                    None,
                )
            except Exception as e:
                outcome.errors.append(f"{label}: {_reason(e)}")
                continue
            if match is None and candidates:
                outcome.conflicts.append(
                    f"{label}: pinned to a version of transform {spec.transform} "
                    "with a different definition",
                )
                continue
            if match is not None:
                disabled = is_disabled(match)
                if on_deleted_version(match):
                    outcome.deleted_version.append(
                        f"{label} points at deleted version "
                        f"{match['llm_eval_version']} of eval {match['llm_eval_name']}",
                    )
                    continue
                if disabled and not REENABLE_DISABLED_EVALS:
                    outcome.left_disabled.append(label)
                    continue
                if spec.llm_eval_name in unready_evals or (
                    disabled and spec.llm_eval_name not in ready_evals
                ):
                    outcome.errors.append(
                        f"{label}: its eval {spec.llm_eval_name} is not on the task",
                    )
                    continue
                changes: dict[str, Any] = {}
                if disabled:
                    changes["enabled"] = True
                if not same_sample_rate(match, spec):
                    changes["sample_rate"] = spec.sample_rate
                try:
                    version = self._on_earlier_instructions(task_id, match)
                except Exception as e:
                    outcome.errors.append(f"{label}: {_reason(e)}")
                    continue
                pinned = match.get("llm_eval_version")
                if version is None:
                    try:
                        off_settings = self._pinned_off_named_settings(task_id, match)
                    except Exception as e:
                        outcome.errors.append(f"{label}: {_reason(e)}")
                        continue
                    if off_settings:
                        outcome.conflicts.append(
                            f"{label}: pinned to version {pinned} of eval "
                            f"{spec.llm_eval_name}, which is not on the settings "
                            "the spec names",
                        )
                        continue
                if version is not None:
                    # The engine takes a new version only with the mapping it checks.
                    changes["llm_eval_name"] = spec.llm_eval_name
                    changes["llm_eval_version"] = version
                    changes["transform_variable_mapping"] = [
                        m.model_dump() for m in spec.transform_variable_mapping
                    ]
                elif disabled and pinned is not None:
                    # Turned on with the version it is pinned to, which the engine
                    # checks before it writes: one deleted since the task was read is
                    # refused, and the continuous eval stays off. A delete that lands
                    # between that check and the write is not caught here.
                    changes["llm_eval_name"] = spec.llm_eval_name
                    changes["llm_eval_version"] = int(pinned)
                    # The engine takes an eval only with a mapping: the one it has.
                    changes["transform_variable_mapping"] = match[
                        "transform_variable_mapping"
                    ]
                if not changes:
                    outcome.existing.append(label)
                    continue
                try:
                    self.connector.genai_json(
                        "PATCH",
                        f"/api/v1/continuous_evals/{match['id']}",
                        changes,
                    )
                except Exception as e:
                    outcome.errors.append(f"{label}: {_reason(e)}")
                    continue
                what = ["re-enabled"] if disabled else []
                if "sample_rate" in changes:
                    what.append(f"sample rate {spec.sample_rate}")
                if version is not None:
                    what.append(
                        f"moved from version {pinned} of eval "
                        f"{spec.llm_eval_name} to version {version}",
                    )
                if disabled:
                    outcome.reenabled.append(label)
                outcome.updated.append(f"{label}: {', '.join(what)}")
                continue
            if same_name:
                outcome.conflicts.append(
                    f"{label}: already on the task with a different definition",
                )
                continue
            # Checked after the task: an eval of the same name made by hand counts.
            if spec.llm_eval_name not in ready_evals:
                outcome.errors.append(
                    f"{label}: its eval {spec.llm_eval_name} is not on the task",
                )
                continue
            # An eval the spec does not define (made by hand) has no checked version:
            # the engine pins its latest.
            checked = self._checked_versions.get(spec.llm_eval_name)
            try:
                self.connector.genai_json(
                    "POST",
                    f"/api/v1/tasks/{task_id}/continuous_evals",
                    {
                        "name": spec.name,
                        "description": "Added by onboarding Create.",
                        "eval_type": spec.eval_type,
                        "llm_eval_name": spec.llm_eval_name,
                        **({"llm_eval_version": checked} if checked else {}),
                        "transform_id": transform_id,
                        "transform_variable_mapping": [
                            m.model_dump() for m in spec.transform_variable_mapping
                        ],
                        "sample_rate": spec.sample_rate,
                    },
                )
            except Exception as e:
                outcome.errors.append(f"{label}: {_reason(e)}")
                continue
            outcome.created.append(label)


def _named_once[ItemSpec: TaskEvalSpec | TaskTransformSpec | TaskContinuousEvalSpec](
    items: list[ItemSpec],
    kind: str,
    outcome: ApplyOutcome,
) -> list[ItemSpec]:
    """The items with each name once. Each collection is matched against the task as
    it was read before any write, so an item named twice would go in twice: a repeat
    with the same definition is dropped, and a name given different definitions is a
    conflict, left out with every item of that name."""
    by_name: dict[str, list[ItemSpec]] = {}
    for item in items:
        by_name.setdefault(item.name, []).append(item)
    once: list[ItemSpec] = []
    for name, named in by_name.items():
        if any(item != named[0] for item in named[1:]):
            outcome.conflicts.append(
                f"{kind} {name}: named more than once in the job with different "
                "definitions",
            )
            continue
        once.append(named[0])
    return once


def is_disabled(existing: dict[str, Any]) -> bool:
    """Whether the continuous eval on the task is turned off. A missing field is the
    engine's default, on."""
    return existing.get("enabled") is False


def same_sample_rate(existing: dict[str, Any], spec: TaskContinuousEvalSpec) -> bool:
    """Whether the continuous eval on the task scores the share of traces the spec
    asks for. No rate and a rate of 1 both score every trace."""

    def every_trace_is_none(rate: Any) -> float | None:
        return None if rate is None or float(rate) >= 1 else float(rate)

    return every_trace_is_none(existing.get("sample_rate")) == every_trace_is_none(
        spec.sample_rate,
    )


def _reason(e: Exception) -> str:
    """The error's type and, for an HTTP error, the status: an engine's error body can
    quote what was sent, which is fine, but not the trace content it was read from."""
    response = getattr(e, "response", None)
    status = getattr(response, "status_code", None)
    return f"{type(e).__name__} {status}" if status else type(e).__name__


class ApplyTaskEvalsJobExecutor(TaskManagementJobExecutor):
    def execute(self, job_spec: ApplyTaskEvalsJobSpec | dict[str, Any]) -> None:
        spec = (
            job_spec
            if isinstance(job_spec, ApplyTaskEvalsJobSpec)
            else ApplyTaskEvalsJobSpec.model_validate(job_spec)
        )
        (
            model,
            _datasets,
            connector,
            task_id,
        ) = self.retrieve_task_management_resources_from_model_id(
            model_id=spec.scope_model_id,
        )
        if spec.task_id and spec.task_id != task_id:
            raise ValueError(
                f"The job names task {spec.task_id}, but the application's task is "
                f"{task_id}.",
            )

        try:
            outcome = TaskEvalsApplier(connector, self.logger).apply(task_id, spec)
        except Exception:
            # What went in before the failure stays on the task: the Platform's copy
            # shows it, and the failure is the job's error, not the upload's.
            try:
                self.upload_final_task_state(
                    model_id=model.id,
                    task=connector.read_task(task_id=task_id),
                    connector=connector,
                )
            except Exception as e:
                self.logger.error(
                    f"Could not upload the task state after the failure: {_reason(e)}",
                )
            raise
        for line in outcome.created:
            self.logger.info(f"Created {line}")
        for line in outcome.existing:
            self.logger.info(f"Already on the task: {line}")
        for line in outcome.updated:
            self.logger.info(f"Updated {line}")
        for line in outcome.reenabled:
            self.logger.warning(f"Re-enabled {line}: it was turned off on the task")
        for line in outcome.left_disabled:
            self.logger.error(
                f"Left disabled: {line}: it is turned off on the task, so it scores "
                "nothing until it is turned on",
            )
        for line in outcome.deleted_version:
            self.logger.error(f"Left off: {line}")
        for line in outcome.conflicts + outcome.errors:
            self.logger.error(f"Not applied: {line}")
        self.logger.info(f"Applied the task's evals: {outcome.summary()}")

        # The Platform's copy of the task shows the new evals whether or not all went in.
        # A task that cannot be read back leaves that copy as it was: what was applied
        # is the job's result, and the next fetch uploads it.
        try:
            task = connector.read_task(task_id=task_id)
        except Exception as e:
            self.logger.warning(
                f"Task state not uploaded: task {task_id} could not be read after "
                f"its evals were applied, so the Platform keeps its last copy until "
                f"the task is next fetched. Error: {_reason(e)}",
            )
        else:
            self.upload_final_task_state(
                model_id=model.id,
                task=task,
                connector=connector,
            )
        not_applied = outcome.not_applied()
        if not_applied:
            raise ApplyTaskEvalsIncomplete(
                f"{len(not_applied)} items not applied: " + "; ".join(not_applied),
            )
