"""APPLY_TASK_EVALS against an in-memory GenAI Engine: evals, then transforms, then the
continuous evals that join them, keyed by name per task.

The spec is the one the Platform's onboarding catalog builds for support_refunds with
PII as a continuous eval and the goal accuracy judge: the first LLM span is `plan`, the
last is `respond`.
"""

import copy
import logging
import uuid
from typing import Any
from unittest.mock import MagicMock, patch
from urllib.parse import unquote

import pytest
import requests

from job_executors import apply_task_evals_executor, task_management_job_executors
from job_executors.apply_task_evals_executor import (
    ApplyTaskEvalsIncomplete,
    ApplyTaskEvalsJobExecutor,
    ApplyTaskEvalsJobSpec,
    TaskEvalsApplier,
    TaskTransformVariableSpec,
)

TASK = "task-1"
JUDGE = "Given the user's request ... {{question}} ... {{answer}}"

SPEC: dict[str, Any] = {
    "job_type": "apply_task_evals",
    "scope_model_id": "model-1",
    "evals": [
        {
            "name": "pii",
            "kind": "pii",
            "catalog_eval": "pii_leakage",
            "config": {"disabled_pii_entities": ["URL"]},
        },
        {
            "name": "goal_accuracy",
            "kind": "llm_as_a_judge",
            "catalog_eval": "goal_accuracy",
            "instructions": JUDGE,
        },
    ],
    "transforms": [
        {
            "name": "first_llm_input",
            "variables": [
                {
                    "variable_name": "input",
                    "span_name": "plan",
                    "attribute_path": "attributes.input.value",
                },
            ],
        },
        {
            "name": "last_llm_output",
            "variables": [
                {
                    "variable_name": "output",
                    "span_name": "respond",
                    "attribute_path": "attributes.output.value",
                },
            ],
        },
        {
            "name": "question_and_answer",
            "variables": [
                {
                    "variable_name": "question",
                    "span_name": "plan",
                    "attribute_path": "attributes.input.value",
                },
                {
                    "variable_name": "answer",
                    "span_name": "respond",
                    "attribute_path": "attributes.output.value",
                },
            ],
        },
    ],
    "continuous_evals": [
        {
            "name": "pii_input",
            "eval_type": "ml_eval",
            "llm_eval_name": "pii",
            "transform": "first_llm_input",
            "transform_variable_mapping": [
                {"transform_variable": "input", "eval_variable": "input"},
            ],
        },
        {
            "name": "pii_output",
            "eval_type": "ml_eval",
            "llm_eval_name": "pii",
            "transform": "last_llm_output",
            "transform_variable_mapping": [
                {"transform_variable": "output", "eval_variable": "input"},
            ],
        },
        {
            "name": "goal_accuracy",
            "eval_type": "llm_eval",
            "llm_eval_name": "goal_accuracy",
            "transform": "question_and_answer",
            "transform_variable_mapping": [
                {"transform_variable": "question", "eval_variable": "question"},
                {"transform_variable": "answer", "eval_variable": "answer"},
            ],
        },
    ],
}


def _page(items: list[Any], params: dict[str, Any] | None) -> list[Any]:
    size = (params or {}).get("page_size", len(items))
    start = (params or {}).get("page", 0) * size
    return items[start : start + size]


def _name(path: str, at: int) -> str:
    """An eval's name from its path segment, decoded as the engine does: once before it
    routes the path, and once after. A segment that holds a raw `/` splits the path."""
    return unquote(unquote(path.split("/")[at]))


class FakeEngine:
    """The GenAI Engine routes the job calls, over one task's state."""

    def __init__(self, default_model: tuple[str, str] | None = ("openai", "gpt-4o")):
        # The latest live version of each eval, by name.
        self.evals: dict[str, dict[str, Any]] = {}
        # Every saved version of each judge, by name and version.
        self.history: dict[tuple[str, int], dict[str, Any]] = {}
        # Each eval's newest version number, live or deleted, and its deleted ones.
        self.versions: dict[str, int] = {}
        self.deleted_versions: dict[str, list[int]] = {}
        self.transforms: list[dict[str, Any]] = []
        # Each transform version a continuous eval is pinned to, by version id.
        self.transform_versions: dict[str, dict[str, Any]] = {}
        self.continuous_evals: list[dict[str, Any]] = []
        self.default_model = default_model
        self.posts: list[str] = []
        self.patches: list[tuple[str, Any]] = []

    def genai_json(
        self,
        method: str,
        path: str,
        body: Any = None,
        params: dict[str, Any] | None = None,
    ) -> Any:
        base = f"/api/v1/tasks/{TASK}"
        if method == "GET":
            if path == "/api/v1/default_model_provider":
                provider, model = self.default_model or (None, None)
                return {"provider": provider, "model_name": model}
            if path == f"{base}/llm_evals":
                names = list(self.evals) + [
                    n for n in self.deleted_versions if n not in self.evals
                ]
                return {
                    "llm_metadata": _page(
                        [
                            {
                                "name": n,
                                "versions": self.versions.get(n, 1),
                                "deleted_versions": self.deleted_versions.get(n, []),
                            }
                            for n in names
                        ],
                        params,
                    ),
                }
            if path.startswith(f"{base}/llm_evals/") and path.split("/")[-1].isdigit():
                return self.history[(_name(path, 6), int(path.split("/")[-1]))]
            if path.startswith(f"{base}/llm_evals/") and path.endswith(
                "/versions/latest"
            ):
                name = _name(path, 6)
                if name not in self.evals:
                    # Every version deleted: there is no latest one.
                    response = requests.Response()
                    response.status_code = 404
                    raise requests.HTTPError(response=response)
                return self.evals[name]
            if path == f"{base}/traces/transforms":
                return {"transforms": _page(self.transforms, params)}
            if path == f"{base}/continuous_evals":
                return {"evals": _page(self.continuous_evals, params)}
            if path.startswith("/api/v1/traces/transforms/") and "/versions/" in path:
                version = self.transform_versions[path.split("/")[-1]]
                assert version["transform_id"] == path.split("/")[-3]
                return version
        if method == "POST":
            self.posts.append(path)
            if path.startswith(f"{base}/llm_evals/"):
                name = _name(path, -1)
                self.versions[name] = self.versions.get(name, 0) + 1
                self.evals[name] = {
                    "name": name,
                    "eval_kind": "llm_as_a_judge",
                    "version": self.versions[name],
                    **body,
                }
                self.history[(name, self.versions[name])] = self.evals[name]
                return self.evals[name]
            if path.startswith(f"/api/v2/tasks/{TASK}/ml_evals/"):
                name = _name(path, -1)
                self.versions[name] = self.versions.get(name, 0) + 1
                # The engine echoes every config field, unset ones as null.
                config = {"pii_confidence_threshold": None, **body["config"]}
                self.evals[name] = {
                    "name": name,
                    "eval_kind": body["eval_type"],
                    "config": config,
                }
                return self.evals[name]
            if path == f"{base}/traces/transforms":
                transform = {"id": str(uuid.uuid4()), **body}
                self.transforms.append(transform)
                return transform
            if path == f"{base}/continuous_evals":
                # The transform must exist: the engine refuses an unknown id.
                assert any(t["id"] == body["transform_id"] for t in self.transforms)
                assert body["llm_eval_name"] in self.evals
                # Pinned to the eval's latest version.
                ce = {
                    "id": str(uuid.uuid4()),
                    "llm_eval_version": self.versions.get(body["llm_eval_name"], 1),
                    **body,
                }
                self.continuous_evals.append(ce)
                return ce
        if method == "PATCH" and path.startswith("/api/v1/traces/transforms/"):
            # A new definition is a new version of the same transform.
            self.patches.append((path, body))
            transform = next(
                t for t in self.transforms if t["id"] == path.split("/")[-1]
            )
            transform["definition"] = body["definition"]
            return transform
        if method == "PATCH" and path.startswith("/api/v1/continuous_evals/"):
            self.patches.append((path, body))
            ce = next(
                c for c in self.continuous_evals if c["id"] == path.split("/")[-1]
            )
            if (
                "llm_eval_name" in body or "llm_eval_version" in body
            ) and "transform_variable_mapping" not in body:
                # The engine's request model refuses an eval without the mapping.
                response = requests.Response()
                response.status_code = 422
                raise requests.HTTPError(response=response)
            if "llm_eval_version" in body:
                name, version = body["llm_eval_name"], body["llm_eval_version"]
                if version in self.deleted_versions.get(name, []):
                    # The engine checks the version it is sent as it writes.
                    response = requests.Response()
                    response.status_code = 400
                    raise requests.HTTPError(response=response)
                if version != ce["llm_eval_version"]:
                    # It takes a new version only with the mapping, and checks it.
                    assert "transform_variable_mapping" in body
                    assert (name, version) in self.history
            ce.update(body)
            return ce
        raise AssertionError(f"unexpected {method} {path}")

    def pin_transform_version(self, continuous_eval: str) -> None:
        """Pins a continuous eval to a snapshot of its transform as it is now, as the
        engine's continuous eval update does with a transform_version_id."""
        ce = next(c for c in self.continuous_evals if c["name"] == continuous_eval)
        transform = next(t for t in self.transforms if t["id"] == ce["transform_id"])
        version_id = str(uuid.uuid4())
        self.transform_versions[version_id] = {
            "id": version_id,
            "transform_id": transform["id"],
            "definition": copy.deepcopy(transform["definition"]),
        }
        ce["transform_version_id"] = version_id

    def delete_latest_version(self, name: str) -> None:
        """The engine's version delete: the version is marked deleted, and every
        enabled continuous eval pinned to it is turned off, still pinned to it."""
        version = self.versions.get(name, 1)
        self.deleted_versions.setdefault(name, []).append(version)
        # This fake keeps no older live version to fall back to.
        del self.evals[name]
        for ce in self.continuous_evals:
            if ce["llm_eval_name"] == name and ce["llm_eval_version"] == version:
                ce["enabled"] = False


def apply(engine: FakeEngine, spec: dict[str, Any] = SPEC) -> Any:
    return TaskEvalsApplier(engine, logging.getLogger("test")).apply(  # type: ignore[arg-type]
        TASK,
        ApplyTaskEvalsJobSpec.model_validate(spec),
    )


def test_a_fresh_task_gets_evals_then_transforms_then_continuous_evals() -> None:
    engine = FakeEngine()

    outcome = apply(engine)

    assert outcome.conflicts == [] and outcome.errors == []
    kinds = [
        next(
            k
            for k in ("ml_evals", "llm_evals", "transforms", "continuous_evals")
            if k in p
        )
        for p in engine.posts
    ]
    # Evals first, then transforms, then continuous evals.
    assert kinds == [
        "ml_evals",
        "llm_evals",
        "transforms",
        "transforms",
        "transforms",
        "continuous_evals",
        "continuous_evals",
        "continuous_evals",
    ]
    # The judge runs on the engine's default model; the PII deny-list is passed on.
    assert engine.evals["goal_accuracy"]["model_name"] == "gpt-4o"
    assert engine.evals["pii"]["config"]["disabled_pii_entities"] == ["URL"]
    # Each continuous eval points at the transform id the engine gave its name.
    ids = {t["name"]: t["id"] for t in engine.transforms}
    by_name = {ce["name"]: ce for ce in engine.continuous_evals}
    assert by_name["pii_output"]["transform_id"] == ids["last_llm_output"]
    assert by_name["pii_output"]["eval_type"] == "ml_eval"
    assert by_name["goal_accuracy"]["transform_id"] == ids["question_and_answer"]


def test_a_repeat_makes_no_duplicates() -> None:
    engine = FakeEngine()
    apply(engine)
    posted = len(engine.posts)

    outcome = apply(engine)

    assert len(engine.posts) == posted
    assert outcome.created == []
    assert len(outcome.existing) == 8
    assert len(engine.transforms) == 3 and len(engine.continuous_evals) == 3


def test_a_repeat_finds_a_transform_on_the_second_page() -> None:
    engine = FakeEngine()
    apply(engine)
    others = [
        {"id": str(uuid.uuid4()), "name": f"other_{n}", "definition": {}}
        for n in range(101)
    ]
    engine.transforms[:0] = others
    posted = len(engine.posts)

    outcome = apply(engine)

    assert len(engine.posts) == posted
    assert outcome.conflicts == [] and outcome.errors == []


def test_a_continuous_eval_may_use_an_eval_made_by_hand() -> None:
    engine = FakeEngine()
    apply(engine)
    engine.continuous_evals.clear()
    spec = {**SPEC, "evals": [e for e in SPEC["evals"] if e["name"] != "pii"]}

    outcome = apply(engine, spec)

    assert outcome.errors == []
    assert {ce["name"] for ce in engine.continuous_evals} == {
        "pii_input",
        "pii_output",
        "goal_accuracy",
    }


def test_a_different_definition_is_a_conflict_for_that_item_only() -> None:
    engine = FakeEngine()
    engine.transforms.append(
        {
            "id": "theirs",
            "name": "last_llm_output",
            "definition": {
                "variables": [
                    {
                        "variable_name": "output",
                        "span_name": "chatbot",
                        "attribute_path": "attributes.output.value",
                    },
                ],
            },
        },
    )

    outcome = apply(engine)

    assert outcome.conflicts == [
        "transform last_llm_output: already on the task with a different definition",
    ]
    # The continuous eval on it cannot go in; everything else does.
    assert outcome.errors == [
        "continuous eval pii_output: its transform last_llm_output is not on the task",
    ]
    assert {ce["name"] for ce in engine.continuous_evals} == {
        "pii_input",
        "goal_accuracy",
    }
    # The other transform of that name is left alone.
    assert [t["id"] for t in engine.transforms if t["name"] == "last_llm_output"] == [
        "theirs",
    ]


def test_an_eval_with_other_instructions_is_a_conflict() -> None:
    engine = FakeEngine()
    engine.evals["goal_accuracy"] = {
        "name": "goal_accuracy",
        "eval_kind": "llm_as_a_judge",
        "instructions": "something else",
    }

    outcome = apply(engine)

    assert outcome.conflicts == [
        "eval goal_accuracy: already on the task with a different definition",
    ]
    assert outcome.errors == [
        "continuous eval goal_accuracy: its eval goal_accuracy is not on the task",
    ]
    assert "/api/v1/tasks/task-1/llm_evals/goal_accuracy" not in engine.posts


def test_a_judge_on_another_default_model_is_still_the_same_eval() -> None:
    engine = FakeEngine()
    apply(engine)
    engine.default_model = ("anthropic", "claude-sonnet")

    outcome = apply(engine)

    assert outcome.conflicts == [] and outcome.created == []


def test_without_a_default_model_only_the_judge_fails() -> None:
    engine = FakeEngine(default_model=None)

    outcome = apply(engine)

    assert outcome.errors == [
        "eval goal_accuracy: the GenAI Engine has no default model to judge with",
        "continuous eval goal_accuracy: its eval goal_accuracy is not on the task",
    ]
    assert {ce["name"] for ce in engine.continuous_evals} == {"pii_input", "pii_output"}


def test_an_engine_error_is_reported_by_type_and_status() -> None:
    engine = FakeEngine()
    real = engine.genai_json

    def refusing(method: str, path: str, body: Any = None, params: Any = None) -> Any:
        if method == "POST" and "ml_evals" in path:
            response = requests.Response()
            response.status_code = 400
            raise requests.HTTPError("bad config: secret text", response=response)
        return real(method, path, body, params)

    engine.genai_json = refusing  # type: ignore[method-assign]

    outcome = apply(engine)

    assert outcome.errors[0] == "eval pii: HTTPError 400"
    assert "secret" not in " ".join(outcome.errors)


def test_the_spec_ignores_fields_this_engine_does_not_know() -> None:
    spec = ApplyTaskEvalsJobSpec.model_validate({**SPEC, "added_later": 1})
    assert len(spec.continuous_evals) == 3


@pytest.fixture
def executor() -> tuple[ApplyTaskEvalsJobExecutor, FakeEngine, MagicMock]:
    engine = FakeEngine()
    tasks_client = MagicMock()
    job = ApplyTaskEvalsJobExecutor(
        MagicMock(),
        MagicMock(),
        tasks_client,
        MagicMock(),
        logging.getLogger("test"),
    )
    job.retrieve_task_management_resources_from_model_id = MagicMock(  # type: ignore[method-assign]
        return_value=(MagicMock(id="model-1"), [], engine, TASK),
    )
    job.upload_final_task_state = MagicMock()  # type: ignore[method-assign]
    engine.read_task = MagicMock()  # type: ignore[attr-defined]
    return job, engine, job.upload_final_task_state  # type: ignore[return-value]


def test_the_job_uploads_the_task_state_and_succeeds(
    executor: tuple[ApplyTaskEvalsJobExecutor, FakeEngine, MagicMock],
) -> None:
    job, engine, upload = executor

    job.execute(SPEC)

    assert len(engine.continuous_evals) == 3
    upload.assert_called_once()


def _unreadable_state(job: ApplyTaskEvalsJobExecutor, engine: FakeEngine) -> MagicMock:
    """The job's own task state upload, on a task whose state cannot be read."""
    del job.upload_final_task_state  # the fixture's stand-in
    engine.read_transforms = MagicMock(  # type: ignore[attr-defined]
        side_effect=RuntimeError("engine unavailable"),
    )
    return job.tasks_client  # type: ignore[return-value]


def test_evals_that_went_in_succeed_when_the_task_state_cannot_be_read(
    executor: tuple[ApplyTaskEvalsJobExecutor, FakeEngine, MagicMock],
) -> None:
    job, engine, _ = executor
    tasks_client = _unreadable_state(job, engine)

    job.execute(SPEC)

    assert len(engine.continuous_evals) == 3
    tasks_client.put_task_state_cache.assert_not_called()


def test_items_not_applied_are_still_reported_when_the_task_state_cannot_be_read(
    executor: tuple[ApplyTaskEvalsJobExecutor, FakeEngine, MagicMock],
) -> None:
    job, engine, _ = executor
    tasks_client = _unreadable_state(job, engine)
    engine.evals["pii"] = {"name": "pii", "eval_kind": "toxicity", "config": {}}

    with pytest.raises(ApplyTaskEvalsIncomplete, match="3 items not applied"):
        job.execute(SPEC)

    tasks_client.put_task_state_cache.assert_not_called()


def test_the_job_fails_after_applying_the_rest_when_an_item_conflicts(
    executor: tuple[ApplyTaskEvalsJobExecutor, FakeEngine, MagicMock],
) -> None:
    job, engine, upload = executor
    engine.evals["pii"] = {"name": "pii", "eval_kind": "toxicity", "config": {}}

    with pytest.raises(ApplyTaskEvalsIncomplete, match="3 items not applied"):
        job.execute(SPEC)

    # The judge still went in, and the Platform's copy of the task shows it.
    assert {ce["name"] for ce in engine.continuous_evals} == {"goal_accuracy"}
    upload.assert_called_once()


def test_the_job_uploads_what_went_in_when_a_later_read_fails(
    executor: tuple[ApplyTaskEvalsJobExecutor, FakeEngine, MagicMock],
) -> None:
    job, engine, upload = executor

    with patch.object(
        TaskEvalsApplier,
        "_apply_continuous_evals",
        side_effect=ConnectionError("engine unavailable"),
    ):
        with pytest.raises(ConnectionError, match="engine unavailable"):
            job.execute(SPEC)

    # The evals and transforms went in before the failure.
    assert engine.posts
    upload.assert_called_once()


def test_a_failed_upload_after_a_failure_keeps_the_first_error(
    executor: tuple[ApplyTaskEvalsJobExecutor, FakeEngine, MagicMock],
) -> None:
    job, _, upload = executor
    upload.side_effect = RuntimeError("platform unavailable")

    with patch.object(
        TaskEvalsApplier,
        "_apply_continuous_evals",
        side_effect=ConnectionError("engine unavailable"),
    ):
        with pytest.raises(ConnectionError, match="engine unavailable"):
            job.execute(SPEC)


def _state_uploader() -> tuple[ApplyTaskEvalsJobExecutor, MagicMock, MagicMock]:
    tasks_client = MagicMock()
    job = ApplyTaskEvalsJobExecutor(
        MagicMock(),
        MagicMock(),
        tasks_client,
        MagicMock(),
        logging.getLogger("test"),
    )
    connector = MagicMock()
    connector.read_transforms.return_value = []
    connector.read_continuous_evals.return_value = []
    connector.read_llm_evals.return_value = MagicMock(llm_metadata=[])
    return job, connector, tasks_client


def test_the_task_state_upload_reads_every_page() -> None:
    job, connector, tasks_client = _state_uploader()
    transforms = [MagicMock(name=f"transform {n}") for n in range(101)]
    connector.read_transforms.side_effect = lambda task_id, page, page_size: transforms[
        page * page_size : (page + 1) * page_size
    ]

    with (
        patch.object(task_management_job_executors, "PutTaskStateCacheRequest") as put,
        patch.object(task_management_job_executors, "ScopeClientTypeConverter"),
    ):
        job.upload_final_task_state("model-1", MagicMock(id=TASK), connector)

    assert put.call_args.kwargs["transforms"] == transforms
    tasks_client.put_task_state_cache.assert_called_once()


def test_the_job_refuses_a_task_that_is_not_the_applications(
    executor: tuple[ApplyTaskEvalsJobExecutor, FakeEngine, MagicMock],
) -> None:
    job, engine, _ = executor
    with pytest.raises(ValueError, match="application's task"):
        job.execute({**SPEC, "task_id": "another-task"})
    assert engine.posts == []


def with_judge_rate(rate: float | None) -> dict[str, Any]:
    """SPEC with the goal accuracy judge scoring this share of traces."""
    continuous_evals = [
        {**ce, "sample_rate": rate} if ce["name"] == "goal_accuracy" else ce
        for ce in SPEC["continuous_evals"]
    ]
    return {**SPEC, "continuous_evals": continuous_evals}


def test_a_judge_is_created_with_its_sample_rate() -> None:
    engine = FakeEngine()

    apply(engine, with_judge_rate(0.067))

    rates = {ce["name"]: ce["sample_rate"] for ce in engine.continuous_evals}
    # ML evals carry none, so they score every trace.
    assert rates == {"pii_input": None, "pii_output": None, "goal_accuracy": 0.067}


def test_a_new_rate_updates_the_continuous_eval_rather_than_conflicting() -> None:
    engine = FakeEngine()
    apply(engine, with_judge_rate(0.067))
    (judge,) = [ce for ce in engine.continuous_evals if ce["name"] == "goal_accuracy"]

    outcome = apply(engine, with_judge_rate(0.25))

    assert outcome.conflicts == [] and outcome.errors == []
    assert outcome.updated == ["continuous eval goal_accuracy: sample rate 0.25"]
    assert engine.patches == [
        (f"/api/v1/continuous_evals/{judge['id']}", {"sample_rate": 0.25}),
    ]
    assert judge["sample_rate"] == 0.25 and len(engine.continuous_evals) == 3


def test_every_trace_is_the_same_rate_as_none() -> None:
    engine = FakeEngine()
    apply(engine, with_judge_rate(None))
    engine.continuous_evals[-1]["sample_rate"] = 1.0

    outcome = apply(engine, with_judge_rate(None))

    assert outcome.updated == [] and engine.patches == []


def test_dropping_the_rate_sets_it_back_to_every_trace() -> None:
    engine = FakeEngine()
    apply(engine, with_judge_rate(0.1))

    outcome = apply(engine, with_judge_rate(None))

    assert outcome.updated == ["continuous eval goal_accuracy: sample rate None"]
    assert engine.patches[0][1] == {"sample_rate": None}


def test_the_spec_refuses_a_rate_outside_zero_to_one() -> None:
    for rate in (0, 1.5):
        with pytest.raises(ValueError):
            ApplyTaskEvalsJobSpec.model_validate(with_judge_rate(rate))


def with_continuous_evals_turned_off() -> FakeEngine:
    """A task Create already set up, whose continuous evals someone then turned off."""
    engine = FakeEngine()
    apply(engine)
    for ce in engine.continuous_evals:
        ce["enabled"] = False
    engine.posts.clear()
    return engine


def summary_line(caplog: pytest.LogCaptureFixture) -> str:
    (line,) = [
        r.getMessage()
        for r in caplog.records
        if r.getMessage().startswith("Applied the task's evals: ")
    ]
    return line


def test_a_disabled_continuous_eval_is_turned_back_on() -> None:
    engine = with_continuous_evals_turned_off()

    outcome = apply(engine)

    assert outcome.conflicts == [] and outcome.errors == []
    assert outcome.created == [] and engine.posts == []
    assert outcome.reenabled == [
        "continuous eval pii_input",
        "continuous eval pii_output",
        "continuous eval goal_accuracy",
    ]
    assert outcome.updated == [f"{label}: re-enabled" for label in outcome.reenabled]
    assert outcome.left_disabled == []
    # Turned on in place, one PATCH each, with nothing else changed.
    assert engine.patches == [
        (
            f"/api/v1/continuous_evals/{ce['id']}",
            {
                "enabled": True,
                "llm_eval_name": ce["llm_eval_name"],
                "llm_eval_version": ce["llm_eval_version"],
                # The mapping it already has: the engine takes an eval only with one.
                "transform_variable_mapping": ce["transform_variable_mapping"],
            },
        )
        for ce in engine.continuous_evals
    ]
    assert all(ce["enabled"] for ce in engine.continuous_evals)
    assert len(engine.continuous_evals) == 3


def test_a_disabled_continuous_eval_whose_version_is_deleted_mid_run_stays_off() -> (
    None
):
    """The version is deleted after the job read the task: the engine refuses to turn
    the continuous eval on with it, so it stays off and the job names it."""
    engine = with_continuous_evals_turned_off()
    genai_json = engine.genai_json

    def deleted_before_the_write(
        method: str, path: str, body: Any = None, params: Any = None
    ) -> Any:
        if method == "PATCH" and path.startswith("/api/v1/continuous_evals/"):
            engine.deleted_versions.setdefault("goal_accuracy", [1])
        return genai_json(method, path, body, params)

    engine.genai_json = deleted_before_the_write  # type: ignore[method-assign]

    outcome = apply(engine)

    judge = next(ce for ce in engine.continuous_evals if ce["name"] == "goal_accuracy")
    assert judge["enabled"] is False
    assert outcome.errors == ["continuous eval goal_accuracy: HTTPError 400"]
    assert "continuous eval goal_accuracy" not in outcome.reenabled
    assert outcome.reenabled == [
        "continuous eval pii_input",
        "continuous eval pii_output",
    ]


def test_a_disabled_continuous_eval_with_a_new_rate_is_turned_on_at_it() -> None:
    engine = with_continuous_evals_turned_off()

    outcome = apply(engine, with_judge_rate(0.25))

    judge = engine.continuous_evals[-1]
    assert (
        f"/api/v1/continuous_evals/{judge['id']}",
        {
            "enabled": True,
            "sample_rate": 0.25,
            "llm_eval_name": "goal_accuracy",
            "llm_eval_version": 1,
            "transform_variable_mapping": judge["transform_variable_mapping"],
        },
    ) in engine.patches
    assert "continuous eval goal_accuracy: re-enabled, sample rate 0.25" in (
        outcome.updated
    )


def test_a_disabled_continuous_eval_that_differs_is_a_conflict() -> None:
    engine = with_continuous_evals_turned_off()
    (judge,) = [ce for ce in engine.continuous_evals if ce["name"] == "goal_accuracy"]
    judge["transform_variable_mapping"] = [
        {"transform_variable": "answer", "eval_variable": "question"},
        {"transform_variable": "question", "eval_variable": "answer"},
    ]

    outcome = apply(engine)

    assert outcome.conflicts == [
        "continuous eval goal_accuracy: already on the task with a different "
        "definition",
    ]
    # It stays off: a conflict is reported, not fixed.
    assert judge["enabled"] is False
    assert all(
        path != f"/api/v1/continuous_evals/{judge['id']}"
        for path, _ in (engine.patches)
    )


def test_a_disabled_continuous_eval_is_not_turned_on_without_its_eval() -> None:
    engine = with_continuous_evals_turned_off()
    engine.evals["goal_accuracy"]["instructions"] = "something else"

    outcome = apply(engine)

    assert outcome.errors == [
        "continuous eval goal_accuracy: its eval goal_accuracy is not on the task",
    ]
    assert "continuous eval goal_accuracy" not in outcome.reenabled
    assert engine.continuous_evals[-1]["enabled"] is False


def test_a_disabled_copy_beside_an_enabled_one_is_left_alone() -> None:
    engine = FakeEngine()
    apply(engine)
    engine.continuous_evals.append(
        {**engine.continuous_evals[0], "id": "off-copy", "enabled": False},
    )

    outcome = apply(engine)

    assert outcome.updated == [] and outcome.reenabled == []
    assert engine.patches == []
    assert len(outcome.existing) == 8


def test_the_job_reports_each_continuous_eval_it_turns_back_on(
    executor: tuple[ApplyTaskEvalsJobExecutor, FakeEngine, MagicMock],
    caplog: pytest.LogCaptureFixture,
) -> None:
    job, engine, upload = executor
    apply(engine)
    for ce in engine.continuous_evals:
        ce["enabled"] = False
    caplog.set_level(logging.INFO)

    job.execute(SPEC)

    assert all(ce["enabled"] for ce in engine.continuous_evals)
    assert summary_line(caplog) == (
        "Applied the task's evals: 0 created, 5 already there, 3 updated, "
        "3 re-enabled, 0 left disabled, 0 conflicts, 0 errors, 0 on a deleted version"
    )
    reenabled = [
        r.getMessage() for r in caplog.records if r.getMessage().startswith("Re-")
    ]
    assert reenabled == [
        f"Re-enabled continuous eval {name}: it was turned off on the task"
        for name in ("pii_input", "pii_output", "goal_accuracy")
    ]
    upload.assert_called_once()


def test_the_job_fails_naming_each_continuous_eval_it_leaves_off(
    executor: tuple[ApplyTaskEvalsJobExecutor, FakeEngine, MagicMock],
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(apply_task_evals_executor, "REENABLE_DISABLED_EVALS", False)
    job, engine, upload = executor
    apply(engine)
    for ce in engine.continuous_evals:
        ce["enabled"] = False
    caplog.set_level(logging.INFO)

    # Never a plain success while a requested eval is off.
    with pytest.raises(ApplyTaskEvalsIncomplete, match="3 items not applied") as e:
        job.execute(SPEC)

    assert "continuous eval goal_accuracy: turned off on the task" in str(e.value)
    assert engine.patches == []
    assert not any(ce["enabled"] for ce in engine.continuous_evals)
    assert summary_line(caplog) == (
        "Applied the task's evals: 0 created, 5 already there, 0 updated, "
        "0 re-enabled, 3 left disabled, 0 conflicts, 0 errors, 0 on a deleted version"
    )
    left = [r for r in caplog.records if r.getMessage().startswith("Left disabled")]
    assert [r.getMessage() for r in left] == [
        f"Left disabled: continuous eval {name}: it is turned off on the task, so "
        "it scores nothing until it is turned on"
        for name in ("pii_input", "pii_output", "goal_accuracy")
    ]
    assert all(r.levelno == logging.ERROR for r in left)
    # The Platform's copy of the task is still brought up to date.
    upload.assert_called_once()


@pytest.mark.parametrize("reenable", [True, False])
def test_an_enabled_continuous_eval_is_already_there_in_either_mode(
    executor: tuple[ApplyTaskEvalsJobExecutor, FakeEngine, MagicMock],
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
    reenable: bool,
) -> None:
    monkeypatch.setattr(apply_task_evals_executor, "REENABLE_DISABLED_EVALS", reenable)
    job, engine, _ = executor
    apply(engine)
    for ce in engine.continuous_evals:
        ce["enabled"] = True
    caplog.set_level(logging.INFO)

    job.execute(SPEC)

    assert engine.patches == []
    assert summary_line(caplog) == (
        "Applied the task's evals: 0 created, 8 already there, 0 updated, "
        "0 re-enabled, 0 left disabled, 0 conflicts, 0 errors, 0 on a deleted version"
    )


def judge_on_a_deleted_version(older_version_only: bool) -> FakeEngine:
    """A task Create set up, whose judge's continuous eval the engine turned off when
    the judge version it is pinned to, version 1, was deleted. Either an unchanged
    version 2 was saved first, so the judge is still on the task, or version 1 was the
    only one, so the judge is gone."""
    engine = FakeEngine()
    apply(engine)
    if older_version_only:
        engine.versions["goal_accuracy"] = 2
        engine.deleted_versions["goal_accuracy"] = [1]
        engine.continuous_evals[-1]["enabled"] = False
    else:
        engine.delete_latest_version("goal_accuracy")
    engine.posts.clear()
    return engine


@pytest.mark.parametrize("reenable", [True, False])
@pytest.mark.parametrize("older_version_only", [True, False])
def test_a_continuous_eval_on_a_deleted_version_is_never_turned_back_on(
    monkeypatch: pytest.MonkeyPatch,
    reenable: bool,
    older_version_only: bool,
) -> None:
    monkeypatch.setattr(apply_task_evals_executor, "REENABLE_DISABLED_EVALS", reenable)
    engine = judge_on_a_deleted_version(older_version_only)
    judge = engine.continuous_evals[-1]
    assert judge["enabled"] is False and judge["llm_eval_version"] == 1

    outcome = apply(engine)

    assert outcome.deleted_version == [
        "continuous eval goal_accuracy points at deleted version 1 of eval "
        "goal_accuracy",
    ]
    assert outcome.reenabled == [] and outcome.left_disabled == []
    assert outcome.conflicts == [] and outcome.errors == []
    # A judge whose only version was deleted is not on the task: it is saved again.
    assert outcome.created == ([] if older_version_only else ["eval goal_accuracy"])
    # Left off and pinned where it was, with no second copy beside it.
    assert engine.patches == []
    assert judge["enabled"] is False and judge["llm_eval_version"] == 1
    assert len(engine.continuous_evals) == 3
    assert outcome.not_applied() == outcome.deleted_version


@pytest.mark.parametrize("reenable", [True, False])
def test_the_job_fails_naming_a_continuous_eval_on_a_deleted_version(
    executor: tuple[ApplyTaskEvalsJobExecutor, FakeEngine, MagicMock],
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
    reenable: bool,
) -> None:
    monkeypatch.setattr(apply_task_evals_executor, "REENABLE_DISABLED_EVALS", reenable)
    job, engine, upload = executor
    apply(engine)
    # All three turned off by hand, then the judge's only version deleted.
    for ce in engine.continuous_evals:
        ce["enabled"] = False
    engine.delete_latest_version("goal_accuracy")
    caplog.set_level(logging.INFO)

    # Not a plain success in either mode: the judge scores nothing.
    with pytest.raises(
        ApplyTaskEvalsIncomplete,
        match="1 items not applied" if reenable else "3 items not applied",
    ) as e:
        job.execute(SPEC)

    assert (
        "continuous eval goal_accuracy points at deleted version 1 of eval "
        "goal_accuracy" in str(e.value)
    )
    judge = engine.continuous_evals[-1]
    assert judge["enabled"] is False
    assert [ce["enabled"] for ce in engine.continuous_evals[:2]] == [reenable] * 2
    assert summary_line(caplog) == (
        "Applied the task's evals: 1 created, 4 already there, 2 updated, "
        "2 re-enabled, 0 left disabled, 0 conflicts, 0 errors, 1 on a deleted version"
        if reenable
        else "Applied the task's evals: 1 created, 4 already there, 0 updated, "
        "0 re-enabled, 2 left disabled, 0 conflicts, 0 errors, 1 on a deleted version"
    )
    left_off = [r for r in caplog.records if r.getMessage().startswith("Left off")]
    assert [r.getMessage() for r in left_off] == [
        "Left off: continuous eval goal_accuracy points at deleted version 1 of eval "
        "goal_accuracy",
    ]
    assert left_off[0].levelno == logging.ERROR
    upload.assert_called_once()


def _with_last_answer(spec: dict[str, Any] = SPEC) -> dict[str, Any]:
    """SPEC with the Platform asking for the last span on the answer and output
    variables, as its catalog does; questions and inputs keep the first."""
    out = {**spec, "transforms": []}
    for transform in spec["transforms"]:
        variables = [
            (
                {**v, "span_selector": "last"}
                if v["variable_name"] in ("answer", "output")
                else dict(v)
            )
            for v in transform["variables"]
        ]
        out["transforms"].append({**transform, "variables": variables})
    return out


def _as_the_engine_echoes(engine: FakeEngine) -> None:
    """A GenAI Engine with the span selector answers every variable with its
    span_selector ("first" by default) and span_kind (null by default)."""
    for transform in engine.transforms:
        for v in transform["definition"]["variables"]:
            v.setdefault("span_selector", "first")
            v.setdefault("span_kind", None)


def test_an_answer_asks_for_the_last_span_and_a_default_sends_nothing() -> None:
    question = TaskTransformVariableSpec(
        variable_name="question",
        span_name="Messages",
        attribute_path="attributes.input.value",
    )
    answer = TaskTransformVariableSpec(
        variable_name="answer",
        span_name="Messages",
        attribute_path="attributes.output.value",
        span_selector="last",
    )
    # The default is not sent, so a definition without span_selector is sent as before.
    assert question.body() == {
        "variable_name": "question",
        "span_name": "Messages",
        "attribute_path": "attributes.input.value",
    }
    assert answer.body()["span_selector"] == "last"
    with pytest.raises(ValueError):
        TaskTransformVariableSpec(
            variable_name="answer",
            span_name="Messages",
            attribute_path="attributes.output.value",
            span_selector="middle",
        )


TOOL_CALLS_CONTEXT = {
    "variable_name": "context",
    "span_kind": "TOOL",
    "attribute_path": "attributes.*.value",
    "span_selector": "all",
}


def _with_tool_calls_context(spec: dict[str, Any] = SPEC) -> dict[str, Any]:
    """SPEC plus the transform groundedness reads on an agent whose answers repeat its
    look-up tools: every TOOL span's input and output, by kind, as one context."""
    transform = {
        "name": "context_and_answer_tool_calls",
        "variables": [
            {
                "variable_name": "question",
                "span_name": "plan",
                "attribute_path": "attributes.input.value",
            },
            TOOL_CALLS_CONTEXT,
            {
                "variable_name": "answer",
                "span_name": "respond",
                "attribute_path": "attributes.output.value",
                "span_selector": "last",
            },
        ],
    }
    return {**spec, "transforms": [*spec["transforms"], transform]}


def _tool_calls_transform(engine: FakeEngine) -> dict[str, Any]:
    [found] = [
        t for t in engine.transforms if t["name"] == "context_and_answer_tool_calls"
    ]
    return found


def test_a_variable_can_read_every_span_of_a_kind() -> None:
    context = TaskTransformVariableSpec.model_validate(TOOL_CALLS_CONTEXT)

    # The GenAI Engine takes span_kind with no span_name, and "all" joins every match.
    assert context.body() == TOOL_CALLS_CONTEXT
    with pytest.raises(ValueError):
        TaskTransformVariableSpec(
            variable_name="context",
            attribute_path="attributes.output.value",
        )


def test_create_sends_a_kind_only_variable_and_a_repeat_is_already_there() -> None:
    engine = FakeEngine()

    outcome = apply(engine, _with_tool_calls_context())

    assert outcome.conflicts == [] and outcome.errors == []
    sent = _tool_calls_transform(engine)
    by_name = {v["variable_name"]: v for v in sent["definition"]["variables"]}
    assert by_name["context"] == TOOL_CALLS_CONTEXT
    assert "span_kind" not in by_name["question"]
    # The engine answers with span_name null on the kind-only variable.
    _as_the_engine_echoes(engine)
    for v in sent["definition"]["variables"]:
        v.setdefault("span_name", None)
    posted = len(engine.posts)

    again = apply(engine, _with_tool_calls_context())

    assert again.conflicts == [] and again.created == []
    assert len(engine.posts) == posted


def test_a_stored_variable_of_another_kind_is_a_conflict() -> None:
    engine = FakeEngine()
    apply(engine, _with_tool_calls_context())
    _as_the_engine_echoes(engine)
    for v in _tool_calls_transform(engine)["definition"]["variables"]:
        if v["variable_name"] == "context":
            v["span_kind"] = "RETRIEVER"

    outcome = apply(engine, _with_tool_calls_context())

    assert "context_and_answer_tool_calls" in str(outcome.conflicts)


def test_create_sends_span_selector_last_in_the_transform_body() -> None:
    engine = FakeEngine()

    outcome = apply(engine, _with_last_answer())

    assert outcome.conflicts == [] and outcome.errors == []
    variables = {
        t["name"]: {v["variable_name"]: v for v in t["definition"]["variables"]}
        for t in engine.transforms
    }
    assert variables["question_and_answer"]["answer"]["span_selector"] == "last"
    assert variables["last_llm_output"]["output"]["span_selector"] == "last"
    assert "span_selector" not in variables["question_and_answer"]["question"]
    assert "span_selector" not in variables["first_llm_input"]["input"]


def test_a_repeat_with_the_same_selector_is_already_there() -> None:
    engine = FakeEngine()
    apply(engine, _with_last_answer())
    _as_the_engine_echoes(engine)
    posted = len(engine.posts)

    outcome = apply(engine, _with_last_answer())

    assert outcome.conflicts == [] and outcome.errors == []
    assert len(engine.posts) == posted
    assert outcome.created == []
    assert len(outcome.existing) == 8


def test_a_repeat_without_a_selector_matches_the_engines_default_first() -> None:
    engine = FakeEngine()
    apply(engine)
    _as_the_engine_echoes(engine)

    outcome = apply(engine)

    assert outcome.conflicts == [] and outcome.created == []


def _transform_patches(engine: FakeEngine) -> list[tuple[str, Any]]:
    return [(p, b) for p, b in engine.patches if p.startswith("/api/v1/traces/")]


def test_a_transform_saved_before_the_selector_is_upgraded_to_last() -> None:
    """A task Created before the selector holds question_and_answer and last_llm_output
    reading the first span, with no span_selector stored. Asking for the last updates
    them in place: a new version of the same transform, which the continuous evals on
    it follow, as none is pinned to a version."""
    engine = FakeEngine()
    apply(engine)
    ids = {t["name"]: t["id"] for t in engine.transforms}

    outcome = apply(engine, _with_last_answer())

    assert outcome.conflicts == [] and outcome.errors == []
    assert outcome.updated == [
        "transform last_llm_output: output moved from the first span to the last",
        "transform question_and_answer: answer moved from the first span to the last",
    ]
    assert outcome.created == []
    assert {t["name"]: t["id"] for t in engine.transforms} == ids
    patched = {
        path.split("/")[-1]: body["definition"]["variables"]
        for path, body in _transform_patches(engine)
    }
    assert set(patched) == {ids["last_llm_output"], ids["question_and_answer"]}
    answer = next(
        v for v in patched[ids["question_and_answer"]] if v["variable_name"] == "answer"
    )
    assert answer["span_selector"] == "last"
    # The full definition is sent: the question still reads the first span.
    assert {v["variable_name"] for v in patched[ids["question_and_answer"]]} == {
        "question",
        "answer",
    }
    # The continuous evals on them are already there, on the same transform, unpinned.
    assert "continuous eval goal_accuracy" in outcome.existing
    assert all("transform_version_id" not in ce for ce in engine.continuous_evals)
    # The summary the Platform parses keeps its format; the upgrades count as updated.
    assert outcome.summary().startswith("0 created, 6 already there, 2 updated,")


def test_a_transform_saved_with_an_explicit_first_is_upgraded_to_last() -> None:
    engine = FakeEngine()
    apply(engine)
    _as_the_engine_echoes(engine)

    outcome = apply(engine, _with_last_answer())

    assert outcome.conflicts == [] and outcome.errors == []
    assert len(outcome.updated) == 2 and len(_transform_patches(engine)) == 2


def test_a_repeat_after_the_upgrade_is_already_there() -> None:
    engine = FakeEngine()
    apply(engine)
    apply(engine, _with_last_answer())
    _as_the_engine_echoes(engine)
    patches = len(engine.patches)

    outcome = apply(engine, _with_last_answer())

    assert outcome.conflicts == [] and outcome.updated == []
    assert len(outcome.existing) == 8
    assert len(engine.patches) == patches


def test_last_to_first_is_not_applied_and_stays_a_conflict() -> None:
    engine = FakeEngine()
    apply(engine, _with_last_answer())
    _as_the_engine_echoes(engine)

    outcome = apply(engine)

    assert outcome.conflicts == [
        "transform last_llm_output: already on the task with a different definition",
        "transform question_and_answer: already on the task with a different "
        "definition",
    ]
    assert outcome.updated == [] and _transform_patches(engine) == []


def test_a_selector_change_with_another_difference_stays_a_conflict() -> None:
    engine = FakeEngine()
    apply(engine)
    spec = _with_last_answer()
    qa = next(t for t in spec["transforms"] if t["name"] == "question_and_answer")
    qa["variables"] = [
        (
            {**v, "attribute_path": "attributes.llm.output_messages"}
            if v["variable_name"] == "answer"
            else v
        )
        for v in qa["variables"]
    ]

    outcome = apply(engine, spec)

    assert outcome.conflicts == [
        "transform question_and_answer: already on the task with a different "
        "definition",
    ]
    assert outcome.updated == [
        "transform last_llm_output: output moved from the first span to the last",
    ]
    assert [p.split("/")[-1] for p, _ in _transform_patches(engine)] == [
        next(t["id"] for t in engine.transforms if t["name"] == "last_llm_output"),
    ]


# -- the question moves to the last span too ----------------------------------------


def _one_model_span(spec: dict[str, Any] = SPEC) -> dict[str, Any]:
    """SPEC for an agent whose calls to its model share one span name, `chat`: it
    picks a tool, then replies (finaid's call_mistral)."""
    out = {**spec, "transforms": []}
    for transform in spec["transforms"]:
        variables = [{**v, "span_name": "chat"} for v in transform["variables"]]
        out["transforms"].append({**transform, "variables": variables})
    return out


def _with_last_question(spec: dict[str, Any]) -> dict[str, Any]:
    """The spec with question_and_answer's question read from the last span, as the
    Platform's catalog asks when the question and the answer share a span name."""
    out = {**spec, "transforms": []}
    for transform in spec["transforms"]:
        variables = [
            (
                {**v, "span_selector": "last"}
                if transform["name"] == "question_and_answer"
                and v["variable_name"] == "question"
                else dict(v)
            )
            for v in transform["variables"]
        ]
        out["transforms"].append({**transform, "variables": variables})
    return out


def test_a_question_moves_to_the_last_span_on_an_already_upgraded_transform() -> None:
    """A task Created with the answer on the last span and the question on the first
    (question_and_answer as the engine echoes it, version 2). Asking for the question
    on the last span too is an upgrade of that one variable, not a conflict."""
    engine = FakeEngine()
    apply(engine, _with_last_answer(_one_model_span()))
    _as_the_engine_echoes(engine)
    ids = {t["name"]: t["id"] for t in engine.transforms}

    outcome = apply(engine, _with_last_question(_with_last_answer(_one_model_span())))

    assert outcome.conflicts == [] and outcome.errors == []
    assert outcome.updated == [
        "transform question_and_answer: question moved from the first span to the "
        "last",
    ]
    [(path, body)] = _transform_patches(engine)
    assert path.split("/")[-1] == ids["question_and_answer"]
    selectors = {
        v["variable_name"]: v.get("span_selector")
        for v in body["definition"]["variables"]
    }
    assert selectors == {"question": "last", "answer": "last"}
    # The input checks' transform keeps the first.
    first_input = next(t for t in engine.transforms if t["name"] == "first_llm_input")
    assert first_input["definition"]["variables"][0]["span_selector"] == "first"

    _as_the_engine_echoes(engine)
    again = apply(engine, _with_last_question(_with_last_answer(_one_model_span())))

    assert again.updated == [] and again.conflicts == []
    assert len(_transform_patches(engine)) == 1


def test_a_question_moves_with_the_answer_on_a_transform_saved_before_the_selector() -> (
    None
):
    engine = FakeEngine()
    apply(engine, _one_model_span())

    outcome = apply(engine, _with_last_question(_with_last_answer(_one_model_span())))

    assert outcome.conflicts == []
    assert (
        "transform question_and_answer: question, answer moved from the first span "
        "to the last" in outcome.updated
    )


# -- a judge's instructions from an earlier catalog -----------------------------------

NEW_JUDGE = (
    JUDGE + "\nJudge only whether the final answer achieves the last user message."
)


def _with_new_judge(
    spec: dict[str, Any] = SPEC, earlier: list[str] | None = None
) -> dict[str, Any]:
    """The spec with goal accuracy's new instructions, naming the old ones as
    earlier."""
    return {
        **spec,
        "evals": [
            (
                {
                    **e,
                    "instructions": NEW_JUDGE,
                    "earlier_instructions": [JUDGE] if earlier is None else earlier,
                }
                if e["name"] == "goal_accuracy"
                else e
            )
            for e in spec["evals"]
        ],
    }


def _ce_patches(engine: FakeEngine) -> list[tuple[str, Any]]:
    return [(p, b) for p, b in engine.patches if p.startswith("/api/v1/continuous_")]


def test_a_judge_with_earlier_instructions_gets_a_new_version_and_its_evals_follow() -> (
    None
):
    """A task Created with the old instructions: version 1 of goal accuracy, on the
    default model then, and its continuous eval pinned to version 1."""
    engine = FakeEngine(default_model=("anthropic", "claude-opus"))
    apply(engine)
    judge = engine.continuous_evals[-1]
    assert judge["llm_eval_version"] == 1
    # The default model changed since: the new version stays on the one it had.
    engine.default_model = ("openai", "gpt-4o")
    engine.posts.clear()

    outcome = apply(engine, _with_new_judge())

    assert outcome.conflicts == [] and outcome.errors == []
    assert outcome.updated == [
        "eval goal_accuracy: new instructions saved as version 2",
        "continuous eval goal_accuracy: moved from version 1 of eval goal_accuracy "
        "to version 2",
    ]
    assert engine.posts == ["/api/v1/tasks/task-1/llm_evals/goal_accuracy"]
    saved = engine.evals["goal_accuracy"]
    assert saved["version"] == 2 and saved["instructions"] == NEW_JUDGE
    assert (saved["model_provider"], saved["model_name"]) == (
        "anthropic",
        "claude-opus",
    )
    # Version 1 is left as it was; the continuous eval scores with version 2.
    assert engine.history[("goal_accuracy", 1)]["instructions"] == JUDGE
    [(path, body)] = _ce_patches(engine)
    assert path.endswith(judge["id"])
    assert body["llm_eval_version"] == 2
    assert judge["llm_eval_version"] == 2 and len(engine.continuous_evals) == 3
    assert outcome.summary().startswith("0 created, 6 already there, 2 updated,")


def test_the_instructions_upgrade_keeps_the_judges_settings() -> None:
    engine = FakeEngine()
    apply(engine)
    engine.evals["goal_accuracy"]["config"] = {"temperature": 0.2}

    apply(engine, _with_new_judge())

    saved = engine.evals["goal_accuracy"]
    assert saved["version"] == 2 and saved["config"] == {"temperature": 0.2}


def test_the_instructions_upgrade_of_a_judge_without_settings_sends_none() -> None:
    engine = FakeEngine()
    apply(engine)

    apply(engine, _with_new_judge())

    assert "config" not in engine.evals["goal_accuracy"]


def test_a_new_continuous_eval_is_pinned_to_the_version_the_run_checked() -> None:
    """Someone saves another version of the judge after the run checked it: the
    continuous eval the run creates still scores with the one it checked."""
    engine = FakeEngine()
    applier = TaskEvalsApplier(engine, logging.getLogger("test"))  # type: ignore[arg-type]
    spec = ApplyTaskEvalsJobSpec.model_validate(SPEC)
    apply_transforms = applier._apply_transforms

    def save_another_version(*args: Any, **kwargs: Any) -> dict[str, str]:
        engine.genai_json(
            "POST",
            f"/api/v1/tasks/{TASK}/llm_evals/goal_accuracy",
            {"model_provider": "openai", "model_name": "gpt-4o", "instructions": "x"},
        )
        return apply_transforms(*args, **kwargs)

    with patch.object(applier, "_apply_transforms", side_effect=save_another_version):
        outcome = applier.apply(TASK, spec)

    assert outcome.errors == [] and engine.versions["goal_accuracy"] == 2
    judge = next(ce for ce in engine.continuous_evals if ce["name"] == "goal_accuracy")
    assert judge["llm_eval_version"] == 1


def test_a_continuous_eval_on_an_eval_made_by_hand_takes_its_latest_version() -> None:
    engine = FakeEngine()
    apply(engine)
    engine.continuous_evals.clear()
    spec = {**SPEC, "evals": [e for e in SPEC["evals"] if e["name"] != "goal_accuracy"]}

    with patch.object(engine, "genai_json", wraps=engine.genai_json) as sent:
        apply(engine, spec)

    [body] = [
        c.args[2]
        for c in sent.call_args_list
        if c.args[:2] == ("POST", f"/api/v1/tasks/{TASK}/continuous_evals")
        and c.args[2]["name"] == "goal_accuracy"
    ]
    # no version checked for it, so the engine pins its latest
    assert "llm_eval_version" not in body


def test_a_repeat_after_the_instructions_upgrade_is_already_there() -> None:
    engine = FakeEngine()
    apply(engine)
    apply(engine, _with_new_judge())
    posted, patched = len(engine.posts), len(engine.patches)

    outcome = apply(engine, _with_new_judge())

    assert outcome.conflicts == [] and outcome.updated == []
    assert len(outcome.existing) == 8
    assert (len(engine.posts), len(engine.patches)) == (posted, patched)


def test_a_continuous_eval_left_on_the_earlier_version_is_moved_on_retry() -> None:
    """The new version was saved, but moving the continuous eval failed: the next run
    finds the judge already there and moves the continuous eval."""
    engine = FakeEngine()
    apply(engine)
    engine.genai_json(
        "POST",
        f"/api/v1/tasks/{TASK}/llm_evals/goal_accuracy",
        {"model_provider": "openai", "model_name": "gpt-4o", "instructions": NEW_JUDGE},
    )

    outcome = apply(engine, _with_new_judge())

    assert outcome.conflicts == []
    assert "eval goal_accuracy" in outcome.existing
    assert outcome.updated == [
        "continuous eval goal_accuracy: moved from version 1 of eval goal_accuracy "
        "to version 2",
    ]


def test_a_continuous_eval_pinned_to_another_older_version_is_left_alone() -> None:
    """A version the spec does not name as earlier, such as one written by hand, is
    not the catalog's to move."""
    engine = FakeEngine()
    apply(engine, _with_new_judge())
    engine.genai_json(
        "POST",
        f"/api/v1/tasks/{TASK}/llm_evals/goal_accuracy",
        {"model_provider": "openai", "model_name": "gpt-4o", "instructions": NEW_JUDGE},
    )
    # Version 1 holds instructions written by hand: neither the latest nor earlier.
    by_hand = "Judge the answer by a rubric written by hand."
    engine.history[("goal_accuracy", 1)]["instructions"] = by_hand
    assert by_hand not in (NEW_JUDGE, JUDGE)

    outcome = apply(engine, _with_new_judge())

    assert outcome.conflicts == [] and outcome.updated == []
    assert _ce_patches(engine) == []
    assert engine.continuous_evals[-1]["llm_eval_version"] == 1


def test_instructions_the_spec_does_not_name_as_earlier_stay_a_conflict() -> None:
    engine = FakeEngine()
    engine.genai_json(
        "POST",
        f"/api/v1/tasks/{TASK}/llm_evals/goal_accuracy",
        {"model_provider": "openai", "model_name": "gpt-4o", "instructions": "mine"},
    )
    engine.posts.clear()

    outcome = apply(engine, _with_new_judge())

    assert outcome.conflicts == [
        "eval goal_accuracy: already on the task with a different definition",
    ]
    assert "/api/v1/tasks/task-1/llm_evals/goal_accuracy" not in engine.posts
    assert engine.versions["goal_accuracy"] == 1


def test_a_spec_naming_no_earlier_instructions_keeps_the_old_behaviour() -> None:
    engine = FakeEngine()
    apply(engine)

    outcome = apply(engine, _with_new_judge(earlier=[]))

    assert outcome.conflicts == [
        "eval goal_accuracy: already on the task with a different definition",
    ]


def test_finaid_on_the_next_create_upgrades_both_without_a_conflict() -> None:
    """finaid as it stands: goal accuracy version 1 with the old instructions, and
    question_and_answer with the answer last and the question first, and no
    continuous evals. The next Create upgrades both in place and creates the
    continuous evals on the new version."""
    engine = FakeEngine()
    apply(engine, _with_last_answer(_one_model_span()))
    _as_the_engine_echoes(engine)
    engine.continuous_evals.clear()

    outcome = apply(
        engine,
        _with_new_judge(_with_last_question(_with_last_answer(_one_model_span()))),
    )

    assert outcome.conflicts == [] and outcome.errors == []
    assert outcome.updated == [
        "eval goal_accuracy: new instructions saved as version 2",
        "transform question_and_answer: question moved from the first span to the "
        "last",
    ]
    judge = next(ce for ce in engine.continuous_evals if ce["name"] == "goal_accuracy")
    assert judge["llm_eval_version"] == 2


def test_a_variable_can_read_every_span_of_one_tool() -> None:
    """A ticked look-up tool: every span of that name and kind TOOL, joined."""
    one_tool = {
        "variable_name": "context",
        "span_name": "get_snow_report",
        "span_kind": "TOOL",
        "attribute_path": "attributes.*.value",
        "span_selector": "all",
    }

    assert TaskTransformVariableSpec.model_validate(one_tool).body() == one_tool


# --- one item's trouble stays that item's ---------------------------------------------


def _failing_latest(engine: FakeEngine, name: str) -> None:
    """The engine answers 500 when the latest version of eval `name` is read."""
    real = engine.genai_json

    def failing(method: str, path: str, body: Any = None, params: Any = None) -> Any:
        if method == "GET" and path.endswith(f"/llm_evals/{name}/versions/latest"):
            response = requests.Response()
            response.status_code = 500
            raise requests.HTTPError(response=response)
        return real(method, path, body, params)

    engine.genai_json = failing  # type: ignore[method-assign]


def test_an_eval_the_spec_does_not_ask_for_that_cannot_be_read_is_left_alone() -> None:
    engine = FakeEngine()
    engine.evals["their_eval"] = {"name": "their_eval", "eval_kind": "toxicity"}
    _failing_latest(engine, "their_eval")

    outcome = apply(engine)

    assert outcome.conflicts == [] and outcome.errors == []
    assert len(outcome.created) == 8


def test_an_eval_that_cannot_be_read_fails_with_its_continuous_eval_only() -> None:
    engine = FakeEngine()
    apply(engine)
    engine.continuous_evals = [
        ce for ce in engine.continuous_evals if ce["name"] != "goal_accuracy"
    ]
    _failing_latest(engine, "goal_accuracy")
    posted = len(engine.posts)

    outcome = apply(engine)

    assert outcome.errors == [
        "eval goal_accuracy: HTTPError 500",
        "continuous eval goal_accuracy: its eval goal_accuracy is not on the task",
    ]
    # A failed read is not taken for an eval that is not there: nothing is created.
    assert len(engine.posts) == posted
    assert "eval pii" in outcome.existing


@pytest.mark.parametrize(
    ("named", "default", "expected"),
    [
        # The spec's provider and the default's: the default's model with it.
        ({"model_provider": "openai"}, ("openai", "gpt-4o"), ("openai", "gpt-4o")),
        ({"model_name": "gpt-4o"}, ("openai", "gpt-4o"), ("openai", "gpt-4o")),
        # Another provider than the default's: the spec's is never replaced.
        ({"model_provider": "anthropic"}, ("openai", "gpt-4o"), None),
        ({"model_name": "claude-sonnet"}, ("openai", "gpt-4o"), None),
    ],
)
def test_a_judge_naming_half_a_model_takes_the_default_only_when_it_agrees(
    named: dict[str, str], default: tuple[str, str], expected: tuple[str, str] | None
) -> None:
    engine = FakeEngine(default_model=default)
    spec = {
        **SPEC,
        "evals": [
            {**e, **named} if e["name"] == "goal_accuracy" else e for e in SPEC["evals"]
        ],
    }

    outcome = apply(engine, spec)

    if expected is None:
        assert "goal_accuracy" not in engine.evals
        assert outcome.errors[0].startswith("eval goal_accuracy: ")
        assert outcome.errors[1] == (
            "continuous eval goal_accuracy: its eval goal_accuracy is not on the task"
        )
    else:
        judge = engine.evals["goal_accuracy"]
        assert (judge["model_provider"], judge["model_name"]) == expected
        assert outcome.errors == []
        # The next run finds it the same eval.
        assert apply(engine, spec).conflicts == []


@pytest.mark.parametrize("rate", [None, 0.25])
def test_an_enabled_continuous_eval_is_not_applied_while_its_eval_conflicts(
    rate: float | None,
) -> None:
    engine = FakeEngine()
    apply(engine)
    engine.evals["goal_accuracy"]["instructions"] = "something else"
    spec = {
        **SPEC,
        "continuous_evals": [
            {**ce, "sample_rate": rate} if ce["name"] == "goal_accuracy" else ce
            for ce in SPEC["continuous_evals"]
        ],
    }

    outcome = apply(engine, spec)

    assert outcome.errors == [
        "continuous eval goal_accuracy: its eval goal_accuracy is not on the task",
    ]
    assert "continuous eval goal_accuracy" not in outcome.existing
    assert engine.patches == []


def test_a_continuous_eval_on_either_of_two_equal_transforms_is_already_there() -> None:
    engine = FakeEngine()
    apply(engine)
    # A second transform with the same name and definition, listed first.
    original = next(t for t in engine.transforms if t["name"] == "question_and_answer")
    engine.transforms.insert(0, {**original, "id": "equal-copy"})

    outcome = apply(engine)

    assert outcome.conflicts == [] and outcome.errors == []
    assert "continuous eval goal_accuracy" in outcome.existing


def test_every_same_name_transform_on_the_first_span_is_upgraded() -> None:
    engine = FakeEngine()
    apply(engine)
    # A second transform with the same name and definition, listed first; the
    # continuous evals are on the other one.
    original = next(t for t in engine.transforms if t["name"] == "question_and_answer")
    engine.transforms.insert(0, {**original, "id": "first-copy"})

    outcome = apply(engine, _with_last_answer())

    assert outcome.conflicts == [] and outcome.errors == []
    patched = {path.split("/")[-1] for path, _ in _transform_patches(engine)}
    assert {"first-copy", original["id"]} <= patched
    assert "continuous eval goal_accuracy" in outcome.existing
    _as_the_engine_echoes(engine)

    retried = apply(engine, _with_last_answer())

    assert retried.conflicts == [] and retried.errors == []
    assert "continuous eval goal_accuracy" in retried.existing


def test_a_spec_repeating_a_variable_name_is_not_an_upgrade() -> None:
    engine = FakeEngine()
    apply(engine)
    answer = {
        "variable_name": "answer",
        "span_name": "respond",
        "attribute_path": "attributes.output.value",
        "span_selector": "last",
    }
    spec = {
        **SPEC,
        "transforms": [
            (
                {"name": "question_and_answer", "variables": [answer, answer]}
                if t["name"] == "question_and_answer"
                else t
            )
            for t in SPEC["transforms"]
        ],
    }

    outcome = apply(engine, spec)

    assert _transform_patches(engine) == []
    assert (
        "transform question_and_answer: names variable answer more than once"
        in outcome.errors
    )


def test_a_continuous_eval_of_another_eval_type_is_a_conflict() -> None:
    engine = FakeEngine()
    apply(engine)
    pii_input = next(ce for ce in engine.continuous_evals if ce["name"] == "pii_input")
    pii_input["eval_type"] = "llm_eval"

    outcome = apply(engine)

    assert outcome.conflicts == [
        "continuous eval pii_input: already on the task with a different definition",
    ]


def test_a_continuous_eval_pinned_to_the_first_span_version_is_a_conflict() -> None:
    """The transform moves to the last span, but a continuous eval pinned to its
    first-span version still reads that version: not already there."""
    engine = FakeEngine()
    apply(engine)
    engine.pin_transform_version("goal_accuracy")

    outcome = apply(engine, _with_last_answer())

    assert (
        "transform question_and_answer: answer moved from the first span to the last"
        in outcome.updated
    )
    assert outcome.conflicts == [
        "continuous eval goal_accuracy: pinned to a version of transform "
        "question_and_answer with a different definition",
    ]
    assert "continuous eval goal_accuracy" not in outcome.existing
    assert _ce_patches(engine) == []


def test_a_continuous_eval_pinned_to_the_specs_version_is_already_there() -> None:
    engine = FakeEngine()
    apply(engine, _with_last_answer())
    engine.pin_transform_version("goal_accuracy")

    outcome = apply(engine, _with_last_answer())

    assert outcome.conflicts == [] and outcome.errors == []
    assert "continuous eval goal_accuracy" in outcome.existing


def test_a_pinned_transform_version_that_cannot_be_read_fails_that_eval_only() -> None:
    engine = FakeEngine()
    apply(engine)
    engine.pin_transform_version("goal_accuracy")
    engine.transform_versions.clear()

    outcome = apply(engine)

    assert outcome.conflicts == []
    assert outcome.errors == ["continuous eval goal_accuracy: KeyError"]
    assert "continuous eval pii_input" in outcome.existing


def test_an_eval_whose_name_holds_a_slash_is_addressed_as_one_segment() -> None:
    name = "review/quality 100%"
    spec = {
        **SPEC,
        "evals": [
            {**e, "name": name} if e["name"] == "goal_accuracy" else e
            for e in SPEC["evals"]
        ],
        "continuous_evals": [
            {**ce, "llm_eval_name": name} if ce["name"] == "goal_accuracy" else ce
            for ce in SPEC["continuous_evals"]
        ],
    }
    engine = FakeEngine()

    created = apply(engine, spec)
    again = apply(engine, spec)

    assert created.errors == [] and created.conflicts == []
    assert f"/api/v1/tasks/{TASK}/llm_evals/review%252Fquality%2520100%2525" in (
        engine.posts
    )
    assert name in engine.evals
    # The repeat reads the judge back by the same path: already there.
    assert again.errors == [] and again.conflicts == [] and again.created == []
    assert f"eval {name}" in again.existing


def _with_repeats(**repeats: dict[str, Any]) -> dict[str, Any]:
    """The spec with one more item appended to each named collection."""
    spec = copy.deepcopy(SPEC)
    for collection, item in repeats.items():
        spec[collection].append(copy.deepcopy(item))
    return spec


def test_an_item_named_twice_with_the_same_definition_goes_in_once() -> None:
    engine = FakeEngine()
    spec = _with_repeats(
        evals=SPEC["evals"][0],
        transforms=SPEC["transforms"][0],
        continuous_evals=SPEC["continuous_evals"][0],
    )

    outcome = apply(engine, spec)

    assert outcome.conflicts == [] and outcome.errors == []
    assert engine.versions["pii"] == 1
    assert [t["name"] for t in engine.transforms].count("first_llm_input") == 1
    assert [ce["name"] for ce in engine.continuous_evals].count("pii_input") == 1


def test_an_item_named_twice_with_different_definitions_is_a_conflict() -> None:
    engine = FakeEngine()
    other_input = copy.deepcopy(SPEC["transforms"][0])
    other_input["variables"][0]["span_name"] = "respond"
    other_pii = {**SPEC["evals"][0], "config": {}}
    spec = _with_repeats(evals=other_pii, transforms=other_input)

    outcome = apply(engine, spec)

    assert outcome.conflicts == [
        "eval pii: named more than once in the job with different definitions",
        "transform first_llm_input: named more than once in the job with different "
        "definitions",
    ]
    assert "pii" not in engine.evals
    assert "first_llm_input" not in {t["name"] for t in engine.transforms}
    # What depends on them does not go in; the rest does.
    assert {ce["name"] for ce in engine.continuous_evals} == {"goal_accuracy"}


def test_an_eval_named_twice_differently_does_not_fall_back_to_one_made_by_hand() -> (
    None
):
    engine = FakeEngine()
    apply(engine)
    engine.continuous_evals.clear()
    spec = _with_repeats(evals={**SPEC["evals"][0], "config": {}})

    outcome = apply(engine, spec)

    assert {ce["name"] for ce in engine.continuous_evals} == {"goal_accuracy"}
    assert len(outcome.errors) == 2


def _with_judge_config(
    config: dict[str, Any], spec: dict[str, Any] = SPEC
) -> dict[str, Any]:
    return {
        **spec,
        "evals": [
            {**e, "config": config} if e["name"] == "goal_accuracy" else e
            for e in spec["evals"]
        ],
    }


def test_a_judge_is_created_with_the_settings_the_spec_names() -> None:
    engine = FakeEngine()

    apply(engine, _with_judge_config({"temperature": 0.2}))

    assert engine.evals["goal_accuracy"]["config"] == {"temperature": 0.2}


def test_a_judge_on_other_settings_than_the_spec_names_is_a_conflict() -> None:
    engine = FakeEngine()
    apply(engine)

    outcome = apply(engine, _with_judge_config({"temperature": 0.2}))

    assert outcome.conflicts == [
        "eval goal_accuracy: already on the task with a different definition",
    ]


def test_a_judge_with_the_settings_the_spec_names_is_already_there() -> None:
    engine = FakeEngine()
    apply(engine, _with_judge_config({"temperature": 0.2}))
    # The engine echoes the settings it was not sent as null.
    engine.evals["goal_accuracy"]["config"]["max_tokens"] = None

    outcome = apply(engine, _with_judge_config({"temperature": 0.2}))

    assert outcome.conflicts == [] and outcome.created == []


def _judge_moved_to(engine: FakeEngine, config: dict[str, Any]) -> None:
    """A new version of the judge on other settings; its continuous eval stays
    pinned to the version before."""
    latest = engine.evals["goal_accuracy"]
    engine.genai_json(
        "POST",
        f"/api/v1/tasks/{TASK}/llm_evals/goal_accuracy",
        {
            "model_provider": latest["model_provider"],
            "model_name": latest["model_name"],
            "instructions": latest["instructions"],
            "config": config,
        },
    )
    engine.posts.clear()


def test_a_continuous_eval_pinned_to_a_version_on_other_settings_is_a_conflict() -> (
    None
):
    """The latest version has the settings the spec names; the continuous eval judges
    with the version it is pinned to, which does not."""
    engine = FakeEngine()
    apply(engine, _with_judge_config({"temperature": 0.8}))
    _judge_moved_to(engine, {"temperature": 0.2})

    outcome = apply(engine, _with_judge_config({"temperature": 0.2}))

    assert outcome.conflicts == [
        "continuous eval goal_accuracy: pinned to version 1 of eval goal_accuracy, "
        "which is not on the settings the spec names",
    ]
    assert "continuous eval goal_accuracy" not in outcome.existing
    assert _ce_patches(engine) == []


def test_a_continuous_eval_pinned_to_a_version_on_the_named_settings_is_there() -> None:
    engine = FakeEngine()
    apply(engine, _with_judge_config({"temperature": 0.2}))
    _judge_moved_to(engine, {"temperature": 0.2, "max_tokens": 50})

    outcome = apply(engine, _with_judge_config({"temperature": 0.2}))

    assert outcome.conflicts == [] and outcome.errors == []
    assert "continuous eval goal_accuracy" in outcome.existing
    assert _ce_patches(engine) == []


def test_the_instructions_upgrade_is_not_made_on_other_settings() -> None:
    engine = FakeEngine()
    apply(engine)

    outcome = apply(engine, _with_judge_config({"temperature": 0.2}, _with_new_judge()))

    assert engine.evals["goal_accuracy"]["version"] == 1
    assert outcome.conflicts == [
        "eval goal_accuracy: already on the task with a different definition",
    ]


def _fail_after_the_first_page(items: list[Any]) -> Any:
    def read(task_id: str, page: int, page_size: int) -> list[Any]:
        if page > 0:
            raise RuntimeError("engine unavailable")
        return items[:page_size]

    return read


def test_a_later_page_that_fails_uploads_nothing_when_strict() -> None:
    job, connector, tasks_client = _state_uploader()
    transforms = [MagicMock(name=f"transform {n}") for n in range(101)]
    connector.read_transforms.side_effect = _fail_after_the_first_page(transforms)

    with (
        patch.object(task_management_job_executors, "PutTaskStateCacheRequest"),
        patch.object(task_management_job_executors, "ScopeClientTypeConverter"),
        pytest.raises(RuntimeError, match="engine unavailable"),
    ):
        job.upload_final_task_state(
            "model-1", MagicMock(id=TASK), connector, strict=True
        )

    tasks_client.put_task_state_cache.assert_not_called()


def _judge_on_version_two_with_one_deleted(engine: FakeEngine) -> dict[str, Any]:
    """Goal accuracy saved again as version 2 and version 1 deleted after the job read
    the continuous evals: the one pinned to version 1 is still listed as on."""
    engine.versions["goal_accuracy"] = 2
    engine.evals["goal_accuracy"] = {**engine.evals["goal_accuracy"], "version": 2}
    engine.history[("goal_accuracy", 2)] = engine.evals["goal_accuracy"]
    engine.deleted_versions["goal_accuracy"] = [1]
    return next(ce for ce in engine.continuous_evals if ce["name"] == "goal_accuracy")


def test_an_enabled_continuous_eval_on_a_deleted_version_is_not_already_there() -> None:
    engine = FakeEngine()
    apply(engine)
    _judge_on_version_two_with_one_deleted(engine)

    outcome = apply(engine)

    assert "continuous eval goal_accuracy" not in outcome.existing
    assert outcome.deleted_version == [
        "continuous eval goal_accuracy points at deleted version 1 of eval "
        "goal_accuracy",
    ]


def test_a_copy_on_a_live_version_is_used_beside_one_on_a_deleted_version() -> None:
    engine = FakeEngine()
    apply(engine)
    judge = _judge_on_version_two_with_one_deleted(engine)
    live_copy = {
        **judge,
        "id": str(uuid.uuid4()),
        "llm_eval_version": 2,
        "enabled": False,
    }
    engine.continuous_evals.append(live_copy)

    outcome = apply(engine)

    assert outcome.deleted_version == []
    assert outcome.reenabled == ["continuous eval goal_accuracy"]
    assert live_copy["enabled"] is True


def test_a_copy_pinned_to_the_specs_transform_version_is_used_beside_another() -> None:
    engine = FakeEngine()
    apply(engine)
    engine.pin_transform_version("goal_accuracy")
    apply(engine, _with_last_answer())
    # A second copy, pinned to the transform as it is now: the last span.
    first_span_copy = next(
        ce for ce in engine.continuous_evals if ce["name"] == "goal_accuracy"
    )
    engine.continuous_evals.append(
        {**first_span_copy, "id": str(uuid.uuid4())},
    )
    engine.pin_transform_version("goal_accuracy")
    # pin_transform_version pins the first copy of the name: swap the pins, so the
    # copy listed first reads the first span.
    first, second = [
        ce for ce in engine.continuous_evals if ce["name"] == "goal_accuracy"
    ]
    first["transform_version_id"], second["transform_version_id"] = (
        second["transform_version_id"],
        first["transform_version_id"],
    )

    outcome = apply(engine, _with_last_answer())

    assert outcome.conflicts == [] and outcome.errors == []
    assert "continuous eval goal_accuracy" in outcome.existing


def test_a_transform_naming_a_variable_twice_fails_that_transform_only() -> None:
    engine = FakeEngine()
    spec = copy.deepcopy(SPEC)
    question_and_answer = spec["transforms"][2]
    question_and_answer["variables"].append(
        {**question_and_answer["variables"][1], "fallback": "missing"},
    )

    outcome = apply(engine, spec)

    assert outcome.errors == [
        "transform question_and_answer: names variable answer more than once",
        "continuous eval goal_accuracy: its transform question_and_answer is not on "
        "the task",
    ]
    assert {ce["name"] for ce in engine.continuous_evals} == {"pii_input", "pii_output"}


def test_a_stored_transform_naming_a_variable_twice_is_a_conflict_only() -> None:
    engine = FakeEngine()
    output = SPEC["transforms"][1]["variables"][0]
    engine.transforms.append(
        {
            "id": "theirs",
            "name": "last_llm_output",
            "definition": {"variables": [output, {**output, "fallback": "missing"}]},
        },
    )

    outcome = apply(engine)

    assert outcome.conflicts == [
        "transform last_llm_output: already on the task with a different definition",
    ]
    assert {ce["name"] for ce in engine.continuous_evals} == {
        "pii_input",
        "goal_accuracy",
    }
