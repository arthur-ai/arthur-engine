"""UPDATE_MODEL_TASK_RULES applies rules idempotently by rule name.

The GenAI Engine is a fake that keeps a task's rules in memory, filling config
defaults the way the engine does, so a second run sees what the first one added.
"""

import logging
import time
import uuid
from typing import Any
from unittest.mock import MagicMock

import genai_client.exceptions
import pytest
from arthur_common.models.common_schemas import (
    ExampleConfig,
    ExamplesConfig,
    KeywordsConfig,
    PIIConfig,
    RegexConfig,
    ToxicityConfig,
)
from arthur_common.models.enums import RuleScope, RuleType
from arthur_common.models.request_schemas import NewRuleRequest
from arthur_common.models.response_schemas import RuleResponse, TaskResponse
from arthur_common.models.task_job_specs import UpdateModelTaskRulesJobSpec

from job_executors import task_management_job_executors
from job_executors.task_management_job_executors import (
    RuleConflictException,
    UpdateTaskJobExecutor,
    _TaskRuleAdder,
)

TASK_ID = "task-1"


class FakeEngine:
    def __init__(self, rules: list[RuleResponse] | None = None) -> None:
        self.rules: list[RuleResponse] = list(rules or [])
        self.added: list[str] = []
        self.toggles: list[tuple[str, bool]] = []
        self.fail_on: str | None = None
        # names of rules whose rollback step the engine fails
        self.fail_to_remove: set[str] = set()
        self.fail_to_switch_off: set[str] = set()
        # names of rules the engine switches on but whose reply is lost
        self.lose_switch_on_reply: set[str] = set()

    def read_task(self, task_id: str) -> TaskResponse:
        now = int(time.time() * 1000)
        return TaskResponse(
            id=task_id,
            name="agent",
            created_at=now,
            updated_at=now,
            rules=list(self.rules),
        )

    def add_rule_to_task(self, task_id: str, new_rule: NewRuleRequest) -> RuleResponse:
        if new_rule.name == self.fail_on:
            raise RuntimeError("engine down")
        rule = _rule_response(new_rule)
        self.rules.append(rule)
        self.added.append(new_rule.name)
        return rule

    def delete_task_rule(self, task_id: str, rule_id: str) -> None:
        if not any(rule.id == rule_id for rule in self.rules):
            raise genai_client.exceptions.NotFoundException(status=404)
        if self._name(rule_id) in self.fail_to_remove:
            raise RuntimeError("delete failed")
        self.rules = [rule for rule in self.rules if rule.id != rule_id]

    def enable_task_rule(self, task_id: str, rule_id: str) -> TaskResponse:
        task = self._set_enabled(task_id, rule_id, True)
        if self._name(rule_id) in self.lose_switch_on_reply:
            raise RuntimeError("reply lost")
        return task

    def disable_task_rule(self, task_id: str, rule_id: str) -> TaskResponse:
        if self._name(rule_id) in self.fail_to_switch_off:
            raise RuntimeError("disable failed")
        return self._set_enabled(task_id, rule_id, False)

    def _name(self, rule_id: str) -> str:
        return next(rule.name for rule in self.rules if rule.id == rule_id)

    def _set_enabled(self, task_id: str, rule_id: str, enabled: bool) -> TaskResponse:
        # PATCH /api/v2/tasks/{task_id}/rules/{rule_id}: the task's link to the rule
        self.toggles.append((rule_id, enabled))
        self.rules = [
            rule.model_copy(update={"enabled": enabled}) if rule.id == rule_id else rule
            for rule in self.rules
        ]
        return self.read_task(task_id)


def _comma_round_trip(values: list[str] | None) -> list[str]:
    return ",".join(values).split(",") if values else []


def _rule_response(
    rule: NewRuleRequest,
    scope: RuleScope = RuleScope.TASK,
) -> RuleResponse:
    config: Any = rule.config
    # the engine fills config defaults on the rules it returns
    if rule.type == RuleType.TOXICITY and config is None:
        config = ToxicityConfig()
    if rule.type == RuleType.PII_DATA:
        # stored as one comma-joined row each, and split back on commas
        config = PIIConfig(
            disabled_pii_entities=_comma_round_trip(
                config.disabled_pii_entities if config else None,
            ),
            allow_list=_comma_round_trip(config.allow_list if config else None),
        )
    if rule.type == RuleType.MODEL_SENSITIVE_DATA:
        # an unset hint is not stored, and read back as ""
        config = ExamplesConfig(examples=config.examples, hint=config.hint or "")
    now = int(time.time() * 1000)
    return RuleResponse(
        id=str(uuid.uuid4()),
        name=rule.name,
        type=RuleType(rule.type),
        apply_to_prompt=rule.apply_to_prompt,
        apply_to_response=rule.apply_to_response,
        enabled=True,
        scope=scope,
        created_at=now,
        updated_at=now,
        config=config,
    )


def _keywords(name: str, *keywords: str) -> NewRuleRequest:
    return NewRuleRequest(
        name=name,
        type=RuleType.KEYWORD,
        apply_to_prompt=True,
        apply_to_response=False,
        config=KeywordsConfig(keywords=list(keywords)),
    )


def _rules() -> list[NewRuleRequest]:
    return [
        _keywords("Blocked words", "alpha", "beta"),
        NewRuleRequest(
            name="SSN",
            type=RuleType.REGEX,
            apply_to_prompt=True,
            apply_to_response=True,
            config=RegexConfig(regex_patterns=[r"\d{3}-\d{2}-\d{4}"]),
        ),
        NewRuleRequest(
            name="Toxicity",
            type=RuleType.TOXICITY,
            apply_to_prompt=True,
            apply_to_response=True,
        ),
        NewRuleRequest(
            name="PII",
            type=RuleType.PII_DATA,
            apply_to_prompt=True,
            apply_to_response=True,
            config=PIIConfig(),
        ),
    ]


def _adder(engine: FakeEngine) -> _TaskRuleAdder:
    return _TaskRuleAdder(connector=engine, logger=logging.getLogger("test"))  # type: ignore[arg-type]


def _names(engine: FakeEngine) -> list[str]:
    return sorted(rule.name for rule in engine.rules)


def test_running_the_same_rules_twice_leaves_one_copy_of_each() -> None:
    engine = FakeEngine()

    assert _adder(engine).add_rules_to_task(TASK_ID, _rules()).conflicts == []
    assert _adder(engine).add_rules_to_task(TASK_ID, _rules()).conflicts == []

    assert _names(engine) == ["Blocked words", "PII", "SSN", "Toxicity"]
    assert len(engine.added) == 4


def test_list_order_returned_by_the_engine_does_not_count_as_a_change() -> None:
    engine = FakeEngine([_rule_response(_keywords("Blocked words", "beta", "alpha"))])

    conflicts = (
        _adder(engine)
        .add_rules_to_task(
            TASK_ID,
            [_keywords("Blocked words", "alpha", "beta")],
        )
        .conflicts
    )

    assert conflicts == []
    assert engine.added == []


def test_a_changed_definition_conflicts_only_for_its_own_rule() -> None:
    engine = FakeEngine([_rule_response(_keywords("Blocked words", "alpha"))])
    rules = [_keywords("Blocked words", "gamma"), *_rules()[1:]]

    conflicts = _adder(engine).add_rules_to_task(TASK_ID, rules).conflicts

    assert conflicts == ["Blocked words"]
    assert engine.added == ["SSN", "Toxicity", "PII"]
    existing = next(rule for rule in engine.rules if rule.name == "Blocked words")
    assert existing.config == KeywordsConfig(keywords=["alpha"])


@pytest.mark.parametrize(
    "changed",
    [
        {"apply_to_response": True},
        {"type": RuleType.REGEX, "config": RegexConfig(regex_patterns=["alpha"])},
    ],
)
def test_type_and_scope_of_application_are_part_of_the_definition(
    changed: dict[str, Any],
) -> None:
    engine = FakeEngine([_rule_response(_keywords("Blocked words", "alpha"))])
    rule = _keywords("Blocked words", "alpha").model_copy(update=changed)

    assert _adder(engine).add_rules_to_task(TASK_ID, [rule]).conflicts == [
        "Blocked words",
    ]
    assert engine.added == []


def test_rules_the_request_does_not_name_are_kept() -> None:
    kept = _rule_response(_keywords("Kept", "x"))
    engine = FakeEngine([kept])

    _adder(engine).add_rules_to_task(TASK_ID, _rules())

    assert kept in engine.rules
    assert len(engine.rules) == 5


def test_a_default_rule_of_the_same_name_does_not_stand_in_for_a_task_rule() -> None:
    default = _rule_response(
        _keywords("Blocked words", "alpha"),
        scope=RuleScope.DEFAULT,
    )
    engine = FakeEngine([default])

    _adder(engine).add_rules_to_task(TASK_ID, [_keywords("Blocked words", "alpha")])

    assert engine.added == ["Blocked words"]


def test_an_engine_failure_still_rolls_back_only_the_rules_this_run_added() -> None:
    engine = FakeEngine([_rule_response(_keywords("Blocked words", "alpha", "beta"))])
    engine.fail_on = "Toxicity"

    with pytest.raises(RuntimeError):
        _adder(engine).add_rules_to_task(TASK_ID, _rules())

    assert _names(engine) == ["Blocked words"]


def _executor(engine: FakeEngine) -> tuple[UpdateTaskJobExecutor, MagicMock]:
    executor = UpdateTaskJobExecutor(
        models_client=MagicMock(),
        datasets_client=MagicMock(),
        tasks_client=MagicMock(),
        connector_constructor=MagicMock(),
        logger=logging.getLogger("test"),
    )
    model = MagicMock(id="model-1")
    executor.retrieve_task_management_resources_from_model_id = MagicMock(  # type: ignore[method-assign]
        return_value=(model, MagicMock(), engine, TASK_ID),
    )
    upload = MagicMock()
    executor.upload_final_task_state = upload  # type: ignore[method-assign]
    return executor, upload


def test_update_job_run_twice_creates_no_duplicates() -> None:
    engine = FakeEngine()
    executor, upload = _executor(engine)
    spec = UpdateModelTaskRulesJobSpec(
        scope_model_id=uuid.uuid4(),
        rules_to_add=_rules(),
    )

    executor.execute(spec)
    executor.execute(spec)

    assert _names(engine) == ["Blocked words", "PII", "SSN", "Toxicity"]
    assert upload.call_count == 2


def test_update_job_adds_the_others_then_fails_naming_the_conflict() -> None:
    engine = FakeEngine([_rule_response(_keywords("Blocked words", "alpha"))])
    executor, upload = _executor(engine)
    spec = UpdateModelTaskRulesJobSpec(
        scope_model_id=uuid.uuid4(),
        rules_to_add=[_keywords("Blocked words", "gamma"), *_rules()[1:]],
    )

    with pytest.raises(RuleConflictException, match="Blocked words") as raised:
        executor.execute(spec)

    assert raised.value.rule_names == ["Blocked words"]
    assert engine.added == ["SSN", "Toxicity", "PII"]
    # the task state the platform holds still reflects the rules that were added
    upload.assert_called_once()
    uploaded = {rule.name: rule for rule in upload.call_args.kwargs["task"].rules}
    assert sorted(uploaded) == ["Blocked words", "PII", "SSN", "Toxicity"]
    assert uploaded["Blocked words"].config == KeywordsConfig(keywords=["alpha"])


def _switched_off(rule: NewRuleRequest) -> RuleResponse:
    """A task rule someone switched off on the task after it was added."""
    return _rule_response(rule).model_copy(update={"enabled": False})


def _logs(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [record.getMessage() for record in caplog.records]


def _summary_lines(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [
        line for line in _logs(caplog) if line.startswith("Applied the task's rules: ")
    ]


def test_a_switched_off_rule_is_switched_back_on(
    caplog: pytest.LogCaptureFixture,
) -> None:
    off = _switched_off(_keywords("Blocked words", "alpha", "beta"))
    engine = FakeEngine([off])
    caplog.set_level(logging.INFO)

    outcome = _adder(engine).add_rules_to_task(TASK_ID, _rules())

    assert outcome.reenabled == ["Blocked words"]
    assert outcome.existing == [] and outcome.left_disabled == []
    assert outcome.added == ["SSN", "Toxicity", "PII"]
    # switched on in place, through the task's rule link, with no second copy
    assert engine.toggles == [(off.id, True)]
    assert [rule.enabled for rule in engine.rules if rule.name == "Blocked words"] == [
        True,
    ]
    assert "Rule Blocked words is already on the task, skipping" not in _logs(caplog)


def test_a_switched_off_rule_is_left_off_when_re_enabling_is_off(
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(task_management_job_executors, "REENABLE_DISABLED_RULES", False)
    off = _switched_off(_keywords("Blocked words", "alpha", "beta"))
    engine = FakeEngine([off])
    caplog.set_level(logging.INFO)

    outcome = _adder(engine).add_rules_to_task(TASK_ID, _rules())

    assert outcome.left_disabled == ["Blocked words"]
    assert outcome.existing == [] and outcome.reenabled == []
    assert outcome.added == ["SSN", "Toxicity", "PII"]
    assert engine.toggles == []
    assert off in engine.rules
    assert "Rule Blocked words is already on the task, skipping" not in _logs(caplog)
    (left,) = [r for r in caplog.records if "switched off" in r.getMessage()]
    assert left.levelno == logging.ERROR


@pytest.mark.parametrize("reenable", [True, False])
def test_an_enabled_rule_is_already_there_in_either_mode(
    monkeypatch: pytest.MonkeyPatch,
    reenable: bool,
) -> None:
    monkeypatch.setattr(
        task_management_job_executors,
        "REENABLE_DISABLED_RULES",
        reenable,
    )
    engine = FakeEngine([_rule_response(_keywords("Blocked words", "alpha", "beta"))])

    outcome = _adder(engine).add_rules_to_task(
        TASK_ID,
        [_keywords("Blocked words", "alpha", "beta")],
    )

    assert outcome.existing == ["Blocked words"]
    assert outcome.reenabled == [] and outcome.left_disabled == []
    assert engine.toggles == [] and engine.added == []


def test_a_switched_off_rule_with_another_definition_is_a_conflict() -> None:
    off = _switched_off(_keywords("Blocked words", "alpha"))
    engine = FakeEngine([off])

    outcome = _adder(engine).add_rules_to_task(
        TASK_ID,
        [_keywords("Blocked words", "gamma")],
    )

    assert outcome.conflicts == ["Blocked words"] and outcome.reenabled == []
    # a conflict is reported, not fixed: it stays off
    assert engine.toggles == [] and off in engine.rules


def test_an_engine_failure_switches_back_off_the_rules_this_run_switched_on() -> None:
    off = _switched_off(_keywords("Blocked words", "alpha", "beta"))
    engine = FakeEngine([off])
    engine.fail_on = "Toxicity"

    with pytest.raises(RuntimeError):
        _adder(engine).add_rules_to_task(TASK_ID, _rules())

    # the task is left how it was found: SSN removed, Blocked words off again
    assert _names(engine) == ["Blocked words"]
    assert engine.toggles == [(off.id, True), (off.id, False)]
    assert engine.rules[0].enabled is False


def test_a_switch_on_whose_reply_is_lost_is_switched_back_off() -> None:
    off = _switched_off(_keywords("Blocked words", "alpha", "beta"))
    engine = FakeEngine([off])
    engine.lose_switch_on_reply = {"Blocked words"}

    with pytest.raises(RuntimeError, match="reply lost"):
        _adder(engine).add_rules_to_task(TASK_ID, _rules())

    # the engine did switch it on, so the failed run switches it back off
    assert engine.toggles == [(off.id, True), (off.id, False)]
    assert engine.rules[0].enabled is False


def _failure_summary(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [
        line
        for line in _logs(caplog)
        if line.startswith("Failed to apply the task's rules: ")
    ]


def test_a_rule_that_cannot_be_removed_does_not_stop_the_rest_of_the_rollback(
    caplog: pytest.LogCaptureFixture,
) -> None:
    off = _switched_off(_keywords("Blocked words", "alpha", "beta"))
    engine = FakeEngine([off])
    engine.fail_on = "PII"
    engine.fail_to_remove = {"SSN"}
    caplog.set_level(logging.INFO)

    # the add's error, not the rollback's
    with pytest.raises(RuntimeError, match="engine down"):
        _adder(engine).add_rules_to_task(TASK_ID, _rules())

    # SSN is left behind; Toxicity is still removed and Blocked words switched off
    assert _names(engine) == ["Blocked words", "SSN"]
    assert engine.toggles == [(off.id, True), (off.id, False)]
    assert _failure_summary(caplog) == [
        "Failed to apply the task's rules: 2 added, 0 already there, 1 re-enabled, "
        "0 left disabled, 0 conflicts; rolled back: 1 removed, 1 switched back off; "
        "could not restore SSN",
    ]


def test_a_rule_that_cannot_be_switched_back_off_does_not_stop_the_others(
    caplog: pytest.LogCaptureFixture,
) -> None:
    blocked = _switched_off(_keywords("Blocked words", "alpha", "beta"))
    ssn = _switched_off(_rules()[1])
    engine = FakeEngine([blocked, ssn])
    engine.fail_on = "Toxicity"
    engine.fail_to_switch_off = {"Blocked words"}
    caplog.set_level(logging.INFO)

    with pytest.raises(RuntimeError, match="engine down"):
        _adder(engine).add_rules_to_task(TASK_ID, _rules())

    assert engine.toggles == [(blocked.id, True), (ssn.id, True), (ssn.id, False)]
    assert _failure_summary(caplog) == [
        "Failed to apply the task's rules: 0 added, 0 already there, 2 re-enabled, "
        "0 left disabled, 0 conflicts; rolled back: 0 removed, 1 switched back off; "
        "could not restore Blocked words",
    ]


@pytest.mark.parametrize("rollback_on_failure", [True, False])
def test_a_failed_run_logs_one_summary_of_what_it_did_and_undid(
    caplog: pytest.LogCaptureFixture,
    rollback_on_failure: bool,
) -> None:
    engine = FakeEngine([_switched_off(_keywords("Blocked words", "alpha", "beta"))])
    engine.fail_on = "PII"
    caplog.set_level(logging.INFO)

    with pytest.raises(RuntimeError, match="engine down"):
        _adder(engine).add_rules_to_task(
            TASK_ID,
            _rules(),
            rollback_on_failure=rollback_on_failure,
        )

    did = (
        "Failed to apply the task's rules: 2 added, 0 already there, 1 re-enabled, "
        "0 left disabled, 0 conflicts; "
    )
    assert _failure_summary(caplog) == [
        (
            did + "rolled back: 2 removed, 1 switched back off"
            if rollback_on_failure
            else did + "not rolled back"
        ),
    ]
    (summary,) = [
        r for r in caplog.records if r.getMessage().startswith("Failed to apply")
    ]
    assert summary.levelno == logging.ERROR
    assert _summary_lines(caplog) == []


@pytest.mark.parametrize("reenable", [True, False])
def test_update_job_reports_a_switched_off_rule_in_its_summary(
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
    reenable: bool,
) -> None:
    monkeypatch.setattr(
        task_management_job_executors,
        "REENABLE_DISABLED_RULES",
        reenable,
    )
    engine = FakeEngine(
        [
            _switched_off(_keywords("Blocked words", "alpha", "beta")),
            _rule_response(_rules()[1]),
        ],
    )
    executor, upload = _executor(engine)
    spec = UpdateModelTaskRulesJobSpec(
        scope_model_id=uuid.uuid4(),
        rules_to_add=_rules(),
    )
    caplog.set_level(logging.INFO)

    if reenable:
        executor.execute(spec)
    else:
        # never a plain success while a requested rule is off
        with pytest.raises(RuleConflictException, match="switched off") as raised:
            executor.execute(spec)
        assert raised.value.left_disabled_names == ["Blocked words"]
        assert raised.value.rule_names == []

    assert _summary_lines(caplog) == [
        (
            "Applied the task's rules: 2 added, 1 already there, 1 re-enabled, "
            "0 left disabled, 0 conflicts"
            if reenable
            else "Applied the task's rules: 2 added, 1 already there, 0 re-enabled, "
            "1 left disabled, 0 conflicts"
        ),
    ]
    # once, at info, after the per-rule lines
    summary = next(
        r for r in caplog.records if r.getMessage().startswith("Applied the task's")
    )
    assert summary.levelno == logging.INFO
    after = caplog.records[caplog.records.index(summary) + 1 :]
    assert not any(r.getMessage().startswith(("Rule ", "Adding rule")) for r in after)
    assert [rule.enabled for rule in engine.rules if rule.name == "Blocked words"] == [
        reenable,
    ]
    upload.assert_called_once()


# A rule of the same type stands in for a requested rule of another name: the
# platform's policy alerts and compliance check read guardrail results by rule type,
# and a second rule of the type would run the same check twice on every call.


def _injection(name: str, **changed: Any) -> NewRuleRequest:
    return NewRuleRequest(
        name=name,
        type=RuleType.PROMPT_INJECTION,
        apply_to_prompt=True,
        apply_to_response=False,
    ).model_copy(update=changed)


def _pii(name: str, **changed: Any) -> NewRuleRequest:
    return NewRuleRequest(
        name=name,
        type=RuleType.PII_DATA,
        apply_to_prompt=True,
        apply_to_response=True,
    ).model_copy(update=changed)


def _toxicity(name: str, **changed: Any) -> NewRuleRequest:
    return NewRuleRequest(
        name=name,
        type=RuleType.TOXICITY,
        apply_to_prompt=True,
        apply_to_response=True,
    ).model_copy(update=changed)


def test_a_rule_of_the_same_type_under_another_name_is_already_there(
    caplog: pytest.LogCaptureFixture,
) -> None:
    own = _rule_response(_pii("PII check"))
    engine = FakeEngine([own])
    caplog.set_level(logging.INFO)

    outcome = _adder(engine).add_rules_to_task(TASK_ID, [_pii("PII leakage")])

    assert outcome.existing == ["PII leakage"]
    assert outcome.added == [] and outcome.conflicts == []
    assert engine.added == [] and engine.toggles == []
    assert _names(engine) == ["PII check"]
    # the line names the rule that stands in, so the user can find it
    assert (
        f"Rule PII leakage is already on the task as PII check (PIIDataRule, rule "
        f"id {own.id}), skipping"
    ) in _logs(caplog)


def test_a_toxicity_rule_of_the_requested_threshold_stands_in() -> None:
    # language_school's own toxicity rule; the request's default threshold is 0.5
    engine = FakeEngine(
        [
            _rule_response(
                _toxicity(
                    "Abusive or toxic language",
                    config=ToxicityConfig(threshold=0.5),
                ),
            ),
        ],
    )

    outcome = _adder(engine).add_rules_to_task(TASK_ID, [_toxicity("Toxicity")])

    assert outcome.existing == ["Toxicity"] and engine.added == []


def test_a_toxicity_rule_of_another_threshold_does_not_stand_in() -> None:
    # it flags different calls, so it is another check, not the same one twice
    engine = FakeEngine(
        [_rule_response(_toxicity("Strict", config=ToxicityConfig(threshold=0.2)))],
    )

    outcome = _adder(engine).add_rules_to_task(TASK_ID, [_toxicity("Toxicity")])

    assert outcome.added == ["Toxicity"] and outcome.existing == []


def test_the_same_name_and_definition_is_still_already_there() -> None:
    engine = FakeEngine([_rule_response(_pii("PII leakage"))])

    outcome = _adder(engine).add_rules_to_task(TASK_ID, [_pii("PII leakage")])

    assert outcome.existing == ["PII leakage"] and engine.added == []


def test_a_rule_of_another_type_is_added() -> None:
    engine = FakeEngine([_rule_response(_pii("PII check"))])

    outcome = _adder(engine).add_rules_to_task(
        TASK_ID,
        [_injection("Prompt injection")],
    )

    assert outcome.added == ["Prompt injection"] and outcome.existing == []
    assert _names(engine) == ["PII check", "Prompt injection"]


def test_a_rule_of_the_same_type_checking_less_of_the_call_is_not_enough() -> None:
    # it checks prompts only; the request also checks responses
    engine = FakeEngine(
        [_rule_response(_pii("PII in prompts", apply_to_response=False))],
    )

    outcome = _adder(engine).add_rules_to_task(TASK_ID, [_pii("PII leakage")])

    assert outcome.added == ["PII leakage"] and outcome.existing == []


def test_a_rule_of_the_same_type_checking_more_of_the_call_is_enough() -> None:
    engine = FakeEngine(
        [_rule_response(_injection("Injection everywhere", apply_to_response=True))],
    )

    outcome = _adder(engine).add_rules_to_task(
        TASK_ID,
        [_injection("Prompt injection")],
    )

    assert outcome.existing == ["Prompt injection"] and engine.added == []


def test_a_rule_of_the_same_type_with_another_config_is_added() -> None:
    # two keyword rules with different words are two checks, not one twice
    engine = FakeEngine([_rule_response(_keywords("Blocked words", "alpha"))])

    outcome = _adder(engine).add_rules_to_task(
        TASK_ID,
        [_keywords("Banned words", "gamma")],
    )

    assert outcome.added == ["Banned words"] and outcome.conflicts == []


@pytest.mark.parametrize(
    "narrower",
    [
        PIIConfig(disabled_pii_entities=["EMAIL_ADDRESS"]),
        PIIConfig(allow_list=["Acme"]),
    ],
)
def test_a_pii_rule_that_lets_more_through_does_not_stand_in(
    narrower: PIIConfig,
) -> None:
    # a request with neither list checks every entity and allows nothing
    engine = FakeEngine([_rule_response(_pii("PII check", config=narrower))])

    outcome = _adder(engine).add_rules_to_task(TASK_ID, [_pii("PII leakage")])

    assert outcome.added == ["PII leakage"] and outcome.existing == []


def test_a_same_named_pii_rule_that_lets_more_through_is_a_conflict() -> None:
    engine = FakeEngine(
        [
            _rule_response(
                _pii(
                    "PII leakage",
                    config=PIIConfig(disabled_pii_entities=["EMAIL_ADDRESS"]),
                ),
            ),
        ],
    )

    outcome = _adder(engine).add_rules_to_task(TASK_ID, [_pii("PII leakage")])

    assert outcome.conflicts == ["PII leakage"] and engine.added == []


def test_a_default_rule_of_the_same_type_does_not_stand_in() -> None:
    engine = FakeEngine(
        [_rule_response(_pii("Org PII"), scope=RuleScope.DEFAULT)],
    )

    outcome = _adder(engine).add_rules_to_task(TASK_ID, [_pii("PII leakage")])

    assert outcome.added == ["PII leakage"]


def test_a_same_named_rule_with_another_definition_is_still_a_conflict() -> None:
    # a rule of the type under another name does not hide the conflict
    engine = FakeEngine(
        [
            _rule_response(_pii("PII leakage", apply_to_response=False)),
            _rule_response(_pii("PII check")),
        ],
    )

    outcome = _adder(engine).add_rules_to_task(TASK_ID, [_pii("PII leakage")])

    assert outcome.conflicts == ["PII leakage"]
    assert outcome.existing == [] and engine.added == []


def test_a_switched_off_rule_of_the_same_type_is_switched_back_on(
    caplog: pytest.LogCaptureFixture,
) -> None:
    off = _switched_off(_toxicity("Abusive or toxic language"))
    engine = FakeEngine([off])
    caplog.set_level(logging.INFO)

    outcome = _adder(engine).add_rules_to_task(TASK_ID, [_toxicity("Toxicity")])

    assert outcome.reenabled == ["Toxicity"]
    assert outcome.added == [] and outcome.existing == []
    assert engine.toggles == [(off.id, True)] and engine.added == []
    assert _names(engine) == ["Abusive or toxic language"]
    assert any(
        "Abusive or toxic language" in line and "re-enabling it" in line
        for line in _logs(caplog)
    )


def test_a_switched_off_rule_of_the_same_type_is_left_off_when_re_enabling_is_off(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(task_management_job_executors, "REENABLE_DISABLED_RULES", False)
    off = _switched_off(_toxicity("Abusive or toxic language"))
    engine = FakeEngine([off])

    outcome = _adder(engine).add_rules_to_task(TASK_ID, [_toxicity("Toxicity")])

    assert outcome.left_disabled == ["Toxicity"]
    assert engine.toggles == [] and engine.added == []
    # the error names the rule the user can find on the task
    with pytest.raises(RuleConflictException) as raised:
        outcome.raise_if_not_applied(TASK_ID)
    assert raised.value.left_disabled_names == ["Toxicity"]
    assert (
        f"Toxicity as Abusive or toxic language ({off.type.value}, rule id {off.id})"
        in str(raised.value)
    )


def test_an_enabled_rule_of_the_type_is_preferred_to_switching_one_on() -> None:
    off = _switched_off(_pii("Old PII"))
    engine = FakeEngine([off, _rule_response(_pii("PII check"))])

    outcome = _adder(engine).add_rules_to_task(TASK_ID, [_pii("PII leakage")])

    assert outcome.existing == ["PII leakage"]
    assert engine.toggles == [] and engine.added == []


def test_an_engine_failure_switches_back_off_a_same_type_rule_this_run_switched_on() -> (
    None
):
    off = _switched_off(_toxicity("Abusive or toxic language"))
    engine = FakeEngine([off])
    engine.fail_on = "Prompt injection"

    with pytest.raises(RuntimeError):
        _adder(engine).add_rules_to_task(
            TASK_ID,
            [_toxicity("Toxicity"), _injection("Prompt injection")],
        )

    assert engine.toggles == [(off.id, True), (off.id, False)]
    assert _names(engine) == ["Abusive or toxic language"]


def test_update_job_counts_a_same_type_rule_as_already_there(
    caplog: pytest.LogCaptureFixture,
) -> None:
    # the agent's own PII rule, and a policy needing PII and prompt injection
    engine = FakeEngine([_rule_response(_pii("PII check"))])
    executor, upload = _executor(engine)
    spec = UpdateModelTaskRulesJobSpec(
        scope_model_id=uuid.uuid4(),
        rules_to_add=[_injection("Prompt injection"), _pii("PII leakage")],
    )
    caplog.set_level(logging.INFO)

    executor.execute(spec)

    assert _summary_lines(caplog) == [
        "Applied the task's rules: 1 added, 1 already there, 0 re-enabled, "
        "0 left disabled, 0 conflicts",
    ]
    assert _names(engine) == ["PII check", "Prompt injection"]
    # a second run finds both and adds nothing
    executor.execute(spec)
    assert engine.added == ["Prompt injection"]
    upload.assert_called()


# The job's own enable, disable and archive steps run after the rules are added, so
# matching treats the task as those steps will leave it.


def test_update_job_replaces_an_archived_rule_with_a_new_one_of_its_name() -> None:
    # the Platform sends an edit as the old rule's id to archive and the new rule
    old = _rule_response(_keywords("Blocked words", "alpha"))
    engine = FakeEngine([old])
    executor, _ = _executor(engine)
    spec = UpdateModelTaskRulesJobSpec(
        scope_model_id=uuid.uuid4(),
        rules_to_archive=[uuid.UUID(old.id)],
        rules_to_add=[_keywords("Blocked words", "gamma")],
    )

    executor.execute(spec)

    (rule,) = engine.rules
    assert rule.name == "Blocked words"
    assert rule.config == KeywordsConfig(keywords=["gamma"])
    # a rerun finds the new rule, and the old one already gone
    executor.execute(spec)
    assert engine.added == ["Blocked words"]


def test_update_job_does_not_let_an_archived_rule_stand_in() -> None:
    old = _rule_response(_pii("PII check"))
    engine = FakeEngine([old])
    executor, _ = _executor(engine)
    spec = UpdateModelTaskRulesJobSpec(
        scope_model_id=uuid.uuid4(),
        rules_to_archive=[uuid.UUID(old.id)],
        rules_to_add=[_pii("PII leakage")],
    )

    executor.execute(spec)

    assert _names(engine) == ["PII leakage"]


def test_update_job_keeps_the_old_rule_when_its_replacement_conflicts() -> None:
    # an edit that renames "Blocked words" to a name another rule already has
    old = _rule_response(_keywords("Blocked words", "alpha"))
    taken = _rule_response(_keywords("Banned words", "beta"))
    engine = FakeEngine([old, taken])
    executor, upload = _executor(engine)
    spec = UpdateModelTaskRulesJobSpec(
        scope_model_id=uuid.uuid4(),
        rules_to_archive=[uuid.UUID(old.id)],
        rules_to_add=[_keywords("Banned words", "gamma"), _rules()[1]],
    )

    with pytest.raises(RuleConflictException, match="Banned words"):
        executor.execute(spec)

    # nothing is archived, and the rule that did not conflict is still added
    assert _names(engine) == ["Banned words", "Blocked words", "SSN"]
    assert engine.added == ["SSN"]
    uploaded = sorted(rule.name for rule in upload.call_args.kwargs["task"].rules)
    assert uploaded == ["Banned words", "Blocked words", "SSN"]


def test_a_batch_that_keeps_its_archived_rule_adds_no_equivalent_copy() -> None:
    # the archive of "PII check" is skipped, as "Blocked words" conflicts: its
    # equivalent under the new name is already there, not a second copy
    old = _rule_response(_pii("PII check"))
    taken = _rule_response(_keywords("Blocked words", "alpha"))
    engine = FakeEngine([old, taken])
    executor, _ = _executor(engine)
    spec = UpdateModelTaskRulesJobSpec(
        scope_model_id=uuid.uuid4(),
        rules_to_archive=[uuid.UUID(old.id)],
        rules_to_add=[_pii("PII leakage"), _keywords("Blocked words", "gamma")],
    )

    with pytest.raises(RuleConflictException, match="Blocked words"):
        executor.execute(spec)

    assert [r.name for r in engine.rules if r.type == RuleType.PII_DATA] == [
        "PII check",
    ]
    assert engine.added == []


def test_a_batch_that_keeps_its_archived_rules_adds_no_copy_of_one_of_them(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # "Banned words" is left switched off, so neither archive is made: "PII check"
    # stays, and its equivalent under the new name is not added beside it
    monkeypatch.setattr(task_management_job_executors, "REENABLE_DISABLED_RULES", False)
    old_pii = _rule_response(_pii("PII check"))
    old_words = _rule_response(_keywords("Blocked words", "alpha"))
    off = _switched_off(_keywords("Legacy words", "alpha"))
    engine = FakeEngine([old_pii, old_words, off])
    executor, _ = _executor(engine)
    spec = UpdateModelTaskRulesJobSpec(
        scope_model_id=uuid.uuid4(),
        rules_to_archive=[uuid.UUID(old_pii.id), uuid.UUID(old_words.id)],
        rules_to_add=[_pii("PII leakage"), _keywords("Banned words", "alpha")],
    )

    with pytest.raises(RuleConflictException, match="Banned words"):
        executor.execute(spec)

    assert engine.added == []
    assert [r.name for r in engine.rules if r.type == RuleType.PII_DATA] == [
        "PII check",
    ]
    assert _names(engine) == ["Blocked words", "Legacy words", "PII check"]


def test_a_batch_that_keeps_its_archived_rule_conflicts_on_its_edit() -> None:
    # an edit under the same name cannot go in beside the rule it would replace
    old = _rule_response(_keywords("Banned words", "alpha"))
    taken = _rule_response(_keywords("Blocked words", "alpha"))
    engine = FakeEngine([old, taken])
    executor, _ = _executor(engine)
    spec = UpdateModelTaskRulesJobSpec(
        scope_model_id=uuid.uuid4(),
        rules_to_archive=[uuid.UUID(old.id)],
        rules_to_add=[
            _keywords("Banned words", "gamma"),
            _keywords("Blocked words", "gamma"),
            _rules()[1],
        ],
    )

    with pytest.raises(RuleConflictException) as raised:
        executor.execute(spec)

    assert raised.value.rule_names == ["Banned words", "Blocked words"]
    # the unrelated rule still goes in
    assert engine.added == ["SSN"]
    assert _names(engine) == ["Banned words", "Blocked words", "SSN"]


def test_a_rename_with_nothing_rejected_still_replaces_the_original() -> None:
    old = _rule_response(_pii("PII check"))
    engine = FakeEngine([old])
    executor, _ = _executor(engine)
    spec = UpdateModelTaskRulesJobSpec(
        scope_model_id=uuid.uuid4(),
        rules_to_archive=[uuid.UUID(old.id)],
        rules_to_add=[_pii("PII leakage"), _rules()[1]],
    )

    executor.execute(spec)

    assert _names(engine) == ["PII leakage", "SSN"]
    assert engine.added == ["PII leakage", "SSN"]


def test_update_job_keeps_the_old_rule_when_its_replacement_is_left_off(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(task_management_job_executors, "REENABLE_DISABLED_RULES", False)
    old = _rule_response(_keywords("Blocked words", "alpha"))
    off = _switched_off(_keywords("Banned words", "gamma"))
    engine = FakeEngine([old, off])
    executor, _ = _executor(engine)
    spec = UpdateModelTaskRulesJobSpec(
        scope_model_id=uuid.uuid4(),
        rules_to_archive=[uuid.UUID(old.id)],
        rules_to_add=[_keywords("Banned words", "gamma")],
    )

    with pytest.raises(RuleConflictException):
        executor.execute(spec)

    assert _names(engine) == ["Banned words", "Blocked words"]


def test_update_job_does_not_let_a_rule_it_switches_off_stand_in() -> None:
    old = _rule_response(_pii("PII check"))
    engine = FakeEngine([old])
    executor, _ = _executor(engine)
    spec = UpdateModelTaskRulesJobSpec(
        scope_model_id=uuid.uuid4(),
        rules_to_disable=[uuid.UUID(old.id)],
        rules_to_add=[_pii("PII leakage")],
    )

    executor.execute(spec)

    assert _names(engine) == ["PII check", "PII leakage"]
    assert {rule.name: rule.enabled for rule in engine.rules} == {
        "PII check": False,
        "PII leakage": True,
    }


def test_update_job_counts_a_rule_it_switches_on_as_on(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(task_management_job_executors, "REENABLE_DISABLED_RULES", False)
    off = _switched_off(_keywords("Blocked words", "alpha", "beta"))
    engine = FakeEngine([off])
    executor, _ = _executor(engine)
    spec = UpdateModelTaskRulesJobSpec(
        scope_model_id=uuid.uuid4(),
        rules_to_enable=[uuid.UUID(off.id)],
        rules_to_add=[_keywords("Blocked words", "alpha", "beta")],
    )

    executor.execute(spec)

    assert engine.added == []
    assert [rule.enabled for rule in engine.rules] == [True]


# Earlier runs could add a rule twice, so a name may be on the task more than once.


def test_an_enabled_rule_of_the_name_is_preferred_to_a_switched_off_one() -> None:
    engine = FakeEngine(
        [_rule_response(_pii("PII leakage")), _switched_off(_pii("PII leakage"))],
    )

    outcome = _adder(engine).add_rules_to_task(TASK_ID, [_pii("PII leakage")])

    assert outcome.existing == ["PII leakage"] and outcome.reenabled == []
    assert engine.toggles == [] and engine.added == []


def test_a_rule_of_the_name_with_the_definition_is_found_among_others() -> None:
    engine = FakeEngine(
        [
            _rule_response(_keywords("Blocked words", "alpha", "beta")),
            _rule_response(_keywords("Blocked words", "alpha")),
        ],
    )

    outcome = _adder(engine).add_rules_to_task(
        TASK_ID,
        [_keywords("Blocked words", "alpha", "beta")],
    )

    assert outcome.existing == ["Blocked words"] and outcome.conflicts == []
    assert engine.added == []


def _blood_type(hint: str | None = None) -> NewRuleRequest:
    return NewRuleRequest(
        name="Blood type",
        type=RuleType.MODEL_SENSITIVE_DATA,
        apply_to_prompt=True,
        apply_to_response=False,
        config=ExamplesConfig(
            examples=[ExampleConfig(example="I am O negative", result=True)],
            hint=hint,
        ),
    )


def test_an_unset_hint_is_not_the_same_as_a_hint() -> None:
    # the hint is part of the judge's prompt, so the check differs
    engine = FakeEngine(
        [_rule_response(_blood_type(hint="specific individual's blood type"))],
    )

    outcome = _adder(engine).add_rules_to_task(TASK_ID, [_blood_type()])

    assert outcome.conflicts == ["Blood type"] and outcome.existing == []


def test_an_unset_hint_matches_the_rule_it_added() -> None:
    engine = FakeEngine()

    _adder(engine).add_rules_to_task(TASK_ID, [_blood_type()])
    outcome = _adder(engine).add_rules_to_task(TASK_ID, [_blood_type()])

    assert outcome.existing == ["Blood type"] and outcome.conflicts == []
    assert engine.added == ["Blood type"]


def test_an_allow_list_entry_with_a_comma_matches_the_rule_it_added() -> None:
    rule = _pii("PII leakage", config=PIIConfig(allow_list=["Acme, Inc."]))
    engine = FakeEngine()

    _adder(engine).add_rules_to_task(TASK_ID, [rule])
    outcome = _adder(engine).add_rules_to_task(TASK_ID, [rule])

    assert outcome.existing == ["PII leakage"] and outcome.conflicts == []
    assert engine.added == ["PII leakage"]


def test_a_rule_switched_back_on_after_one_added_in_the_same_batch() -> None:
    off = _switched_off(_pii("PII"))
    engine = FakeEngine([off])

    outcome = _adder(engine).add_rules_to_task(
        TASK_ID,
        [_keywords("Blocked words", "alpha"), _pii("PII")],
    )

    assert outcome.added == ["Blocked words"] and outcome.reenabled == ["PII"]


def test_a_name_asked_twice_with_another_definition_is_a_conflict_once() -> None:
    engine = FakeEngine()

    outcome = _adder(engine).add_rules_to_task(
        TASK_ID,
        [_keywords("Blocked words", "alpha"), _keywords("Blocked words", "beta")],
    )

    assert outcome.added == ["Blocked words"]
    assert outcome.conflicts == ["Blocked words"]
