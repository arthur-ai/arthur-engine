import json
import logging
from dataclasses import dataclass, field
from typing import Any, Callable, Collection, Literal, Tuple, TypeVar

import arthur_client
import genai_client.exceptions
from arthur_client.api_bindings import (
    ConnectorType,
    ContinuousEvalResponse,
    CreateModelLinkTaskJobSpec,
    Dataset,
    DatasetKind,
    DatasetLocator,
    DatasetLocatorField,
    DatasetsV1Api,
    Eval,
    Model,
    ModelsV1Api,
    PostDataset,
    PostModel,
    PostTaskValidationAPIKey,
    PutTaskConnectionInfo,
    PutTaskStateCacheRequest,
    RegenerateTaskValidationKeyJobSpec,
    TasksV1Api,
    TraceTransformResponse,
)
from arthur_common.models.common_schemas import PIIConfig
from arthur_common.models.connectors import SHIELD_DATASET_TASK_ID_FIELD
from arthur_common.models.enums import RuleScope
from arthur_common.models.request_schemas import NewMetricRequest, NewRuleRequest
from arthur_common.models.response_schemas import (
    MetricResponse,
    RuleResponse,
    TaskResponse,
)
from arthur_common.models.schema_definitions import AGENTIC_TRACE_SCHEMA, SHIELD_SCHEMA
from arthur_common.models.task_job_specs import (
    CreateModelTaskJobSpec,
    DeleteModelTaskJobSpec,
    FetchModelTaskJobSpec,
    TraceSource,
    UpdateModelTaskRulesJobSpec,
)

from connectors.connector import Connector
from connectors.shield_connector import ShieldBaseConnector
from tools.api_client_type_converters import ScopeClientTypeConverter
from tools.connector_constructor import ConnectorConstructor
from tools.converters import common_to_client_put_dataset_schema

# The page size the task's state is read in; every page is read.
STATE_PAGE_SIZE = 100

_Item = TypeVar("_Item")

# Whether a requested rule found switched off on the task is turned back on (and counted
# as re-enabled), or left off (and the job fails naming it). Re-enabling overrides
# whoever switched it off.
REENABLE_DISABLED_RULES = True


class RuleConflictException(Exception):
    """Requested rules the task does not have, on, as requested: those with a different
    definition, and those switched off and left off. The other rules went on."""

    def __init__(
        self,
        task_id: str,
        rule_names: list[str],
        left_disabled_names: list[str] | None = None,
        left_disabled_as: dict[str, str] | None = None,
    ) -> None:
        self.rule_names = rule_names
        self.left_disabled_names = left_disabled_names or []
        # the task rule found for a requested name, when it has another name
        found_as = left_disabled_as or {}
        reasons = []
        if rule_names:
            reasons.append(
                f"Task {task_id} already has rules named {', '.join(rule_names)} "
                f"with a different definition; they were left as they are",
            )
        if self.left_disabled_names:
            named = [
                f"{name} {found_as[name]}" if name in found_as else name
                for name in self.left_disabled_names
            ]
            reasons.append(
                f"Task {task_id} has rules named {', '.join(named)} switched off; "
                f"they were left off",
            )
        super().__init__(". ".join(reasons))


@dataclass
class RuleApplyOutcome:
    """What happened to each requested rule, by name."""

    added: list[str] = field(default_factory=list)
    existing: list[str] = field(default_factory=list)
    reenabled: list[str] = field(default_factory=list)
    left_disabled: list[str] = field(default_factory=list)
    # requested name -> the switched off task rule of another name standing in for it
    left_disabled_as: dict[str, str] = field(default_factory=dict)
    conflicts: list[str] = field(default_factory=list)

    def summary(self) -> str:
        return (
            f"{len(self.added)} added, {len(self.existing)} already there, "
            f"{len(self.reenabled)} re-enabled, "
            f"{len(self.left_disabled)} left disabled, "
            f"{len(self.conflicts)} conflicts"
        )

    @property
    def applied(self) -> bool:
        """Every requested rule is on the task and switched on."""
        return not (self.conflicts or self.left_disabled)

    def raise_if_not_applied(self, task_id: str) -> None:
        if not self.applied:
            raise RuleConflictException(
                task_id,
                self.conflicts,
                self.left_disabled,
                self.left_disabled_as,
            )


class InvalidConnectorException(Exception):
    pass


class TaskManagementJobExecutor:
    def __init__(
        self,
        models_client: ModelsV1Api,
        datasets_client: DatasetsV1Api,
        tasks_client: TasksV1Api,
        connector_constructor: ConnectorConstructor,
        logger: logging.Logger,
    ) -> None:
        self.models_client = models_client
        self.datasets_client = datasets_client
        self.tasks_client = tasks_client
        self.connector_constructor: ConnectorConstructor = connector_constructor
        self.logger: logging.Logger = logger

    def get_shield_connector_from_connector_id(
        self,
        connector_id: str,
    ) -> ShieldBaseConnector:
        conn: Connector = self.connector_constructor.get_connector_from_spec(
            connector_id,
        )

        if not isinstance(conn, ShieldBaseConnector):
            raise InvalidConnectorException(
                "Invalid connector, task management only works with Shield connectors.",
            )

        return conn

    def _lookup_models_task_datasets(self, model: Model) -> list[Dataset]:
        """
        Given a model, extracts its shield/task datasets. Post-consolidation a
        model carries two datasets (trace/evals + guardrails) bound to the same
        task; legacy un-migrated models carry one.
        """
        shield_dataset_refs = [
            dsr
            for dsr in model.datasets
            if dsr.dataset_connector_type == ConnectorType.SHIELD
            or dsr.dataset_connector_type == ConnectorType.ENGINE_INTERNAL
        ]

        if not shield_dataset_refs:
            raise ValueError(
                "Invalid model configuration. Cannot perform task management on models without a Shield dataset.",
            )

        return [
            self.datasets_client.get_dataset(dataset_id=dsr.dataset_id)
            for dsr in shield_dataset_refs
        ]

    @staticmethod
    def _extract_task_id_from_dataset(dataset: Dataset) -> str:
        """
        Given a dataset, extracts the task id from that dataset. Raises an error
        if the dataset does not contain a task id locator.
        """
        if not dataset.dataset_locator:
            raise ValueError(
                "Invalid dataset configuration. Cannot perform task management on models using joined datasets.",
            )

        task_id_fields = [
            f
            for f in dataset.dataset_locator.fields
            if f.key == SHIELD_DATASET_TASK_ID_FIELD
        ]
        if len(task_id_fields) != 1:
            raise ValueError(
                "Invalid dataset configuration. Cannot perform task management on Shield datasets without a task ID locator or with more than one task ID locator.",
            )
        return str(task_id_fields[0].value)

    def retrieve_task_management_resources_from_model_id(
        self,
        model_id: str,
    ) -> Tuple[Model, list[Dataset], ShieldBaseConnector, str]:
        """
        Given a scope model ID, will look up and return the Task's Datasets, ShieldConnector, and UUID of the task
        """
        # 1. fetch the model
        model = self.models_client.get_model(model_id=model_id)

        # 2. fetch the model's task datasets (two post-consolidation, one legacy)
        task_datasets = self._lookup_models_task_datasets(model=model)

        # 3. get the task ID from the dataset locators — all datasets on the
        # model must reference the same task
        task_ids = {
            self._extract_task_id_from_dataset(dataset=d) for d in task_datasets
        }
        if len(task_ids) != 1:
            raise ValueError(
                "Invalid model configuration. Cannot perform task management on models whose datasets reference different tasks.",
            )
        task_id = task_ids.pop()
        self.logger.info(f"Task found for model: {task_id}")

        # 4. get the connector for the datasets/task
        primary_dataset = task_datasets[0]
        if not primary_dataset.connector:
            raise ValueError(
                "Invalid dataset configuration. Cannot perform task management on models using joined datasets.",
            )

        conn = self.get_shield_connector_from_connector_id(
            primary_dataset.connector.id,
        )

        return model, task_datasets, conn, task_id

    @staticmethod
    def _all_pages(read: Callable[[int], list[_Item]]) -> list[_Item]:
        """Every item of a paged list: pages are read until one comes back short. A
        page that fails raises, so the list is whole or there is none."""
        items: list[_Item] = []
        page = 0
        while True:
            batch = read(page)
            items.extend(batch)
            if len(batch) < STATE_PAGE_SIZE:
                return items
            page += 1

    def _get_task_transforms(
        self,
        connector: ShieldBaseConnector,
        task_id: str,
    ) -> list[TraceTransformResponse]:
        """
        Retrieves every transform of a task. A failed fetch raises.

        Args:
            connector: Shield connector to use for querying
            task_id: Task ID to query

        Returns:
            List of TraceTransformResponse objects
        """
        self.logger.info(f"Fetching transforms for task {task_id}")
        transforms = self._all_pages(
            lambda page: connector.read_transforms(
                task_id=task_id,
                page=page,
                page_size=STATE_PAGE_SIZE,
            ),
        )
        self.logger.info(f"Retrieved {len(transforms)} transforms")
        return transforms

    def _get_task_continuous_evals(
        self,
        connector: ShieldBaseConnector,
        task_id: str,
    ) -> list[ContinuousEvalResponse]:
        """
        Retrieves every continuous eval of a task. A failed fetch raises.

        Args:
            connector: Shield connector to use for querying
            task_id: Task ID to query

        Returns:
            List of ContinuousEvalResponse objects
        """
        self.logger.info(f"Fetching continuous evals for task {task_id}")
        continuous_evals = self._all_pages(
            lambda page: connector.read_continuous_evals(
                task_id=task_id,
                page=page,
                page_size=STATE_PAGE_SIZE,
            ),
        )
        self.logger.info(f"Retrieved {len(continuous_evals)} continuous evals")
        return continuous_evals

    def _get_task_llm_evals(
        self,
        connector: ShieldBaseConnector,
        task_id: str,
    ) -> list[Eval]:
        """
        Retrieves the latest version of every LLM eval of a task. A failed fetch, of
        the list or of one eval's version, raises.

        Args:
            connector: Shield connector to use for querying
            task_id: Task ID to query

        Returns:
            List of latest LLM eval versions
        """
        self.logger.info(f"Fetching LLM evals for task {task_id}")
        llm_metadata = self._all_pages(
            lambda page: connector.read_llm_evals(
                task_id=task_id,
                page=page,
                page_size=STATE_PAGE_SIZE,
            ).llm_metadata,
        )
        self.logger.info(f"Retrieved {len(llm_metadata)} LLM eval definitions")

        llm_evals_with_versions: list[Eval] = []
        for eval_metadata in llm_metadata:
            self.logger.info(f"Fetching latest version for eval: {eval_metadata.name}")
            llm_evals_with_versions.append(
                connector.read_llm_eval_latest_version(
                    task_id=task_id,
                    eval_name=eval_metadata.name,
                ),
            )
        self.logger.info(
            f"Retrieved latest versions for {len(llm_evals_with_versions)} LLM evals",
        )
        return llm_evals_with_versions

    def upload_final_task_state(
        self,
        model_id: str,
        task: TaskResponse,
        connector: ShieldBaseConnector,
        strict: bool = False,
    ) -> bool:
        """
        Uploads the final task state to the platform API, including eval state.

        The upload replaces the Platform's copy of the task's transforms, continuous
        evals and evals, so it is made only with all three read in full: a part that
        could not be read is not a part the task does not have. When one cannot be
        read nothing is uploaded and the Platform keeps the copy it has, which the
        next upload replaces.

        Args:
            model_id: Model ID to upload state for
            task: Task response to upload
            connector: Shield connector to fetch eval state
            strict: Raise when a part of the eval state cannot be read, rather than
                log it: for a job whose result is this upload

        Returns:
            Whether the state was uploaded
        """
        try:
            transforms = self._get_task_transforms(connector, task.id)
            continuous_evals = self._get_task_continuous_evals(connector, task.id)
            llm_evals = self._get_task_llm_evals(connector, task.id)
        except Exception as e:
            if strict:
                raise
            self.logger.warning(
                f"Task state not uploaded: the evals and transforms of task {task.id} "
                f"could not be read in full, so the Platform keeps its last copy "
                f"until the task is next fetched. Error: {e}",
            )
            return False

        # convert shield task response type to scope task response type since each is from a separate API client
        self.tasks_client.put_task_state_cache(
            model_id=model_id,
            put_task_state_cache_request=PutTaskStateCacheRequest(
                task=ScopeClientTypeConverter.task_response_api_to_scope_client(
                    task,
                ),
                transforms=transforms,
                continuous_evals=continuous_evals,
                evals=llm_evals,
            ),
        )
        self.logger.info(
            f"Uploaded final task state to the platform API with "
            f"{len(transforms)} transforms, {len(continuous_evals)} continuous evals, "
            f"and {len(llm_evals)} LLM evals",
        )
        return True


@dataclass
class _RuleStep:
    """One requested rule's step: added, already there, switched back on, left off,
    or a conflict, with the task rule standing in for it."""

    rule: NewRuleRequest
    action: Literal["add", "existing", "reenable", "left_disabled", "conflict"]
    existing_rule: RuleResponse | None = None
    by_type: bool = False
    same_name: list[RuleResponse] = field(default_factory=list)


class _TaskRuleAdder:
    """Adds rules to a task idempotently, keyed by rule name, then by rule type.

    A requested rule whose name and definition match a task rule already on the
    task is skipped, so the same job can run twice. A name may be on the task more
    than once, from runs that added it twice: any rule of the name with the
    definition will do, one switched on preferred. The name with only other
    definitions is a conflict for that rule only: the other rules are still added,
    and the conflicting names are returned in the outcome for the caller to report.

    With no task rule of its name, a task rule of the same type stands in for the
    requested one when it checks at least where the request would (prompt, response)
    with the config the request sets: the platform's policy alerts and compliance
    check read guardrail results by rule type, and a second rule of the type would run
    the same check twice on every validate call. One switched on is preferred.

    Being switched off on the task is not part of a rule's definition, but a switched
    off rule checks nothing, so finding it is not "already there". With
    REENABLE_DISABLED_RULES on, it is switched back on; with it off, it is left off
    and returned for the caller to report.
    """

    def __init__(self, connector: ShieldBaseConnector, logger: logging.Logger) -> None:
        self.connector = connector
        self.logger = logger

    def add_rules_to_task(
        self,
        task_id: str,
        rules_to_add: list[NewRuleRequest],
        rollback_on_failure: bool = True,
        rule_ids_switched_off_or_removed: Collection[str] = (),
        rule_ids_switched_on: Collection[str] = (),
        rule_ids_kept_if_not_applied: Collection[str] = (),
    ) -> RuleApplyOutcome:
        """`rule_ids_kept_if_not_applied`: of the rules switched off or removed, those
        the caller keeps when not every requested rule is applied (the archived ones).
        """
        task = self.connector.read_task(task_id=task_id)

        def task_rules(left_out: Collection[str]) -> list[RuleResponse]:
            # default rules are not the task's own, so a task rule may share their
            # name. Rules the caller switches off or removes after this are not
            # counted as there, and those it switches on count as on
            return [
                (
                    rule.model_copy(update={"enabled": True})
                    if rule.id in rule_ids_switched_on
                    else rule
                )
                for rule in task.rules
                if rule.scope == RuleScope.TASK and rule.id not in left_out
            ]

        plan = self._plan(rules_to_add, task_rules(rule_ids_switched_off_or_removed))
        if rule_ids_kept_if_not_applied and self._rejects(plan):
            # the caller will keep the rules it would have removed: matched with them
            # counted, a rule equivalent to one of them is already there rather than
            # a second copy, and an edit under its name is a conflict. Used only when
            # that matching still rejects a rule, so the rules are indeed kept
            kept_plan = self._plan(
                rules_to_add,
                task_rules(
                    set(rule_ids_switched_off_or_removed)
                    - set(rule_ids_kept_if_not_applied),
                ),
            )
            if self._rejects(kept_plan):
                plan = kept_plan
            else:
                # the rules are kept all the same, as the first matching rejects a
                # rule: what it rejects stays rejected, and the rest are matched
                # with the kept rules counted, so none is added beside its equal
                plan = [
                    step if step.action in ("conflict", "left_disabled") else kept
                    for step, kept in zip(plan, kept_plan)
                ]
        outcome = RuleApplyOutcome()
        created_rules = []
        reenabled_rules = []
        try:
            for step in plan:
                rule, existing_rule, by_type = (
                    step.rule,
                    step.existing_rule,
                    step.by_type,
                )
                if step.action == "conflict":
                    self.logger.error(
                        f"Rule {rule.name} is already on the task with a different "
                        f"definition (rule id "
                        f"{', '.join(str(r.id) for r in step.same_name)}), not adding it",
                    )
                    outcome.conflicts.append(rule.name)
                    continue
                if existing_rule is not None:
                    # names the rule standing in for it, or gives its id
                    where, rule_id = (
                        (
                            f" as {existing_rule.name} ({existing_rule.type.value}, "
                            f"rule id {existing_rule.id})",
                            "",
                        )
                        if by_type
                        else ("", f" (rule id {existing_rule.id})")
                    )
                    if step.action == "existing":
                        self.logger.info(
                            f"Rule {rule.name} is already on the task{where}, skipping",
                        )
                        outcome.existing.append(rule.name)
                    elif step.action == "left_disabled":
                        self.logger.error(
                            f"Rule {rule.name} is on the task{where} but switched "
                            f"off{rule_id}, leaving it off: it checks nothing until "
                            f"it is switched on",
                        )
                        outcome.left_disabled.append(rule.name)
                        if by_type:
                            outcome.left_disabled_as[rule.name] = where.strip()
                    else:
                        self.logger.warning(
                            f"Rule {rule.name} is on the task{where} but switched "
                            f"off{rule_id}, re-enabling it",
                        )
                        # recorded first: a switch-on whose reply is lost may
                        # still have happened, so a rollback switches it off too
                        reenabled_rules.append(existing_rule)
                        self.connector.enable_task_rule(
                            task_id=task_id,
                            rule_id=str(existing_rule.id),
                        )
                        outcome.reenabled.append(rule.name)
                        self.logger.info(f"Rule {rule.name} re-enabled")
                    continue
                self.logger.info(f"Adding rule: {rule.name}")
                rule_resp = self.connector.add_rule_to_task(
                    task_id=task_id,
                    new_rule=rule,
                )
                created_rules.append(rule_resp)
                outcome.added.append(rule.name)
                self.logger.info(f"Rule {rule.name} added")
        except Exception:
            undone = "not rolled back"
            if rollback_on_failure:
                # each step is tried on every rule: one the engine refuses does not
                # leave the rest as they are, and the add's error is the one raised
                not_removed = self._rollback_created_rules(task_id, created_rules)
                not_switched_off = self._rollback_reenabled_rules(
                    task_id,
                    reenabled_rules,
                )
                undone = (
                    f"rolled back: {len(created_rules) - len(not_removed)} removed, "
                    f"{len(reenabled_rules) - len(not_switched_off)} switched back off"
                )
                if not_removed or not_switched_off:
                    undone += (
                        "; could not restore "
                        f"{', '.join(not_removed + not_switched_off)}"
                    )
            self.logger.error(
                f"Failed to apply the task's rules: {outcome.summary()}; {undone}",
            )
            raise
        self.logger.info(f"Applied the task's rules: {outcome.summary()}")
        return outcome

    def _plan(
        self,
        rules_to_add: list[NewRuleRequest],
        task_rules: list[RuleResponse],
    ) -> list["_RuleStep"]:
        """What adding the rules would do, step by step, without writing: each is
        matched against the task as the steps before it leave it."""
        task_rules = list(task_rules)
        plan: list[_RuleStep] = []
        for rule in rules_to_add:
            same_name = [r for r in task_rules if r.name == rule.name]
            by_type = not same_name
            if by_type:
                existing_rule = self._rule_of_the_same_type(rule, task_rules)
            else:
                existing_rule = self._prefer_enabled(
                    [r for r in same_name if self._same_definition(rule, r)],
                )
            if existing_rule is None and not by_type:
                plan.append(_RuleStep(rule, "conflict", same_name=same_name))
            elif existing_rule is None:
                plan.append(_RuleStep(rule, "add"))
                # the rule as the engine would add it, for the rules after it
                task_rules.append(
                    RuleResponse.model_construct(
                        # its id is the engine's to give
                        id="not yet added",
                        name=rule.name,
                        type=rule.type,
                        apply_to_prompt=rule.apply_to_prompt,
                        apply_to_response=rule.apply_to_response,
                        enabled=True,
                        scope=RuleScope.TASK,
                        config=rule.config,
                    ),
                )
            elif existing_rule.enabled is not False:
                plan.append(_RuleStep(rule, "existing", existing_rule, by_type))
            elif not REENABLE_DISABLED_RULES:
                plan.append(_RuleStep(rule, "left_disabled", existing_rule, by_type))
            else:
                plan.append(_RuleStep(rule, "reenable", existing_rule, by_type))
                task_rules = [
                    (
                        r.model_copy(update={"enabled": True})
                        if r.id == existing_rule.id
                        else r
                    )
                    for r in task_rules
                ]
        return plan

    @staticmethod
    def _rejects(plan: list["_RuleStep"]) -> bool:
        """Whether a requested rule would not be applied: the caller then keeps the
        rules it would have removed."""
        return any(step.action in ("conflict", "left_disabled") for step in plan)

    @classmethod
    def _rule_of_the_same_type(
        cls,
        requested: NewRuleRequest,
        task_rules: list[RuleResponse],
    ) -> RuleResponse | None:
        """A task rule that checks what the requested rule would, under another name:
        its type, at least where the request applies it, with the config it sets."""
        standing_in = [
            rule
            for rule in task_rules
            if rule.type == requested.type
            and (rule.apply_to_prompt or not requested.apply_to_prompt)
            and (rule.apply_to_response or not requested.apply_to_response)
            and cls._same_config(requested, rule)
        ]
        return cls._prefer_enabled(standing_in)

    @staticmethod
    def _prefer_enabled(rules: list[RuleResponse]) -> RuleResponse | None:
        return next(
            (rule for rule in rules if rule.enabled is not False),
            next(iter(rules), None),
        )

    @classmethod
    def _same_definition(
        cls,
        requested: NewRuleRequest,
        existing: RuleResponse,
    ) -> bool:
        return (
            requested.type == existing.type
            and requested.apply_to_prompt == existing.apply_to_prompt
            and requested.apply_to_response == existing.apply_to_response
            and cls._same_config(requested, existing)
        )

    @classmethod
    def _same_config(cls, requested: NewRuleRequest, existing: RuleResponse) -> bool:
        # no config asks for the engine's defaults, which it fills in on the rule
        if requested.config is None:
            return True
        existing_config = (
            existing.config.model_dump(mode="json") if existing.config else {}
        )
        return all(
            cls._normalize(value) == cls._normalize(existing_config.get(key))
            for key, value in cls._config_as_stored(requested.config).items()
        )

    @staticmethod
    def _config_as_stored(config: Any) -> dict[str, Any]:
        """The requested config as the engine reads it back. An unset field is its
        default; the engine stores no empty value (an unset list asks for none: no
        PII entity switched off, nothing allowed; an unset hint reads back as "").
        It stores each PII list as one comma-joined value and splits it back on
        commas, so an entry with a comma comes back as two."""
        fields = type(config).model_fields
        stored = {
            key: (
                fields[key].get_default(call_default_factory=True)
                if value is None
                else value
            )
            for key, value in config.model_dump(mode="json").items()
        }
        if isinstance(config, PIIConfig):
            for key in ("disabled_pii_entities", "allow_list"):
                if stored[key]:
                    stored[key] = ",".join(stored[key]).split(",")
        return stored

    @classmethod
    def _normalize(cls, value: Any) -> Any:
        if value is None or value == [] or value == "":
            return None
        if isinstance(value, list):
            # the engine stores list items as separate rows with no order
            return sorted(
                (cls._normalize(item) for item in value),
                key=lambda item: json.dumps(item, sort_keys=True),
            )
        if isinstance(value, dict):
            return {key: cls._normalize(item) for key, item in value.items()}
        return value

    def _rollback_created_rules(
        self,
        task_id: str,
        created_rules: list[RuleResponse],
    ) -> list[str]:
        """Removes the rules this run added; returns the names it could not remove."""
        self.logger.warning(
            f"Error adding rules to task, rolling back {len(created_rules)} rules",
        )
        not_removed = []
        for rule in created_rules:
            self.logger.warning(f"Removing rule: {rule.name}")
            try:
                self.connector.delete_task_rule(task_id=task_id, rule_id=rule.id)
            except Exception as e:
                self.logger.error(
                    f"Could not remove rule {rule.name} (rule id {rule.id}): {e}",
                )
                not_removed.append(rule.name)
            else:
                self.logger.warning(f"Rule {rule.name} removed")
        return not_removed

    def _rollback_reenabled_rules(
        self,
        task_id: str,
        reenabled_rules: list[RuleResponse],
    ) -> list[str]:
        """Switches back off the rules this run switched on; returns the names it
        could not switch off."""
        not_switched_off = []
        for rule in reenabled_rules:
            self.logger.warning(f"Switching rule back off: {rule.name}")
            try:
                self.connector.disable_task_rule(task_id=task_id, rule_id=str(rule.id))
            except Exception as e:
                self.logger.error(
                    f"Could not switch rule {rule.name} back off (rule id "
                    f"{rule.id}): {e}",
                )
                not_switched_off.append(rule.name)
        return not_switched_off


class _TaskTraceMetricAdder:
    def __init__(
        self,
        connector: ShieldBaseConnector,
        logger: logging.Logger,
    ) -> None:
        self.connector = connector
        self.logger = logger

    def add_tracing_metrics_to_task(
        self,
        task_id: str,
        metrics_to_add: list[NewMetricRequest],
        rollback_on_failure: bool = True,
    ) -> None:
        created_metrics = []
        try:
            for metric in metrics_to_add:
                self.logger.info(f"Adding metric: {metric.name}")
                metric_resp = self.connector.add_metric_to_task(
                    task_id=task_id,
                    new_metric=metric,
                )
                created_metrics.append(metric_resp)
                self.logger.info(f"Metric {metric.name} added")
        except Exception:
            if rollback_on_failure:
                self._rollback_created_metrics(task_id, created_metrics)
            raise

    def _rollback_created_metrics(
        self,
        task_id: str,
        created_metrics: list[MetricResponse],
    ) -> None:
        self.logger.warning(
            f"Error adding metrics to task, rolling back {len(created_metrics)} metrics",
        )
        for metric in created_metrics:
            self.logger.warning(f"Removing metric: {metric.name}")
            self.connector.delete_task_metric(task_id=task_id, metric_id=metric.id)
            self.logger.warning(f"Metric {metric.name} removed")
        self.logger.warning("Rollback complete")


class _ValidationKeyManager:
    def __init__(
        self,
        conn: ShieldBaseConnector,
        tasks_client: TasksV1Api,
        logger: logging.Logger,
    ) -> None:
        self.conn = conn
        self.tasks_client = tasks_client
        self.logger = logger

    def _create_task_validation_key_in_shield(
        self,
        task_id: str,
    ) -> PostTaskValidationAPIKey:
        api_key_resp = self.conn.create_task_validation_key(task_id)
        if not api_key_resp.key or not api_key_resp.description:
            error_msg = (
                "Api key value or description returned from shield was null. "
                "Failed to create task validation key."
            )
            self.logger.warning(error_msg)
            raise ValueError(error_msg)
        return PostTaskValidationAPIKey(
            id=api_key_resp.id,
            name=api_key_resp.description,
            key=api_key_resp.key,
        )

    def _create_task_validation_key_in_control_plane(
        self,
        model: Model,
        post_key: PostTaskValidationAPIKey,
        task_id: str,
    ) -> None:
        self.tasks_client.put_task_connection_info(
            model_id=model.id,
            put_task_connection_info=PutTaskConnectionInfo(
                api_host=self.conn.shield_external_host,
                validation_key=post_key,
            ),
        )
        self.logger.info(
            f"Created validation key for task: {model.name} with id {task_id}",
        )

    def _create_task_validation_key(self, model: Model, task_id: str) -> None:
        post_api_key = self._create_task_validation_key_in_shield(task_id)
        self._create_task_validation_key_in_control_plane(model, post_api_key, task_id)

    def _delete_task_validation_key(self, model: Model) -> None:
        try:
            curr_conn_info = self.tasks_client.get_task_connection_info(model.id)
        except arthur_client.api_bindings.exceptions.NotFoundException:
            # don't need to delete validation key if it doesn't already exist
            pass
        else:
            self.conn.delete_task_validation_key(curr_conn_info.validation_key.id)
            self.tasks_client.delete_connection_info(model.id)
            self.logger.info(
                f"Deleted existing validation key for model: {model.name} with id {model.id}.",
            )

    def replace_task_validation_key(self, model: Model, task_id: str) -> None:
        # create new key in shield
        post_key = self._create_task_validation_key_in_shield(task_id)

        # delete existing key
        self._delete_task_validation_key(model)

        # create new key in control plane
        self._create_task_validation_key_in_control_plane(model, post_key, task_id)


class _TaskDatasetAndModelCreator(_ValidationKeyManager):
    def __init__(
        self,
        task: TaskResponse,
        onboarding_identifier: str | None,
        conn: ShieldBaseConnector,
        datasets_client: DatasetsV1Api,
        models_client: ModelsV1Api,
        tasks_client: TasksV1Api,
        logger: logging.Logger,
        trace_source: TraceSource | None = None,
        provider_project_field: str | None = None,
    ) -> None:
        self.conn = conn
        self.task = task
        self.onboarding_identifier = onboarding_identifier
        self.trace_source = trace_source
        self.provider_project_field = provider_project_field
        self.datasets_client = datasets_client
        self.models_client = models_client
        self.tasks_client = tasks_client
        self.logger = logger

        super().__init__(self.conn, self.tasks_client, self.logger)

    def create(self) -> Tuple[Model, list[Dataset]]:
        # Post-consolidation every task carries BOTH datasets:
        #
        #   task ──┬── "<name> - traces"      (TRACES: traces + evals)
        #          └── "<name> - guardrails"  (GUARDRAILS: inferences + rule results)
        #
        # Both bind to the same task via the task_id locator; one model links both.
        # When the agent's traces are in another tool, the traces dataset reads them
        # through the provider's connector instead, located by the provider's project.
        task_connector_and_locator = (
            self.conn.connector_config.id,
            DatasetLocator(
                fields=[
                    DatasetLocatorField(
                        key=SHIELD_DATASET_TASK_ID_FIELD,
                        value=self.task.id,
                    ),
                ],
            ),
        )
        traces_connector_and_locator = task_connector_and_locator
        if self.trace_source is not None:
            if not self.provider_project_field:
                raise ValueError(
                    f"Connector {self.trace_source.connector_id} is not a trace "
                    "provider's.",
                )
            traces_connector_and_locator = (
                str(self.trace_source.connector_id),
                DatasetLocator(
                    fields=[
                        DatasetLocatorField(
                            key=self.provider_project_field,
                            value=self.trace_source.provider_project,
                        ),
                        # The task too, so its traces are read alongside the provider's
                        DatasetLocatorField(
                            key=SHIELD_DATASET_TASK_ID_FIELD,
                            value=self.task.id,
                        ),
                    ],
                ),
            )
        dataset_specs = [
            (
                "traces",
                common_to_client_put_dataset_schema(AGENTIC_TRACE_SCHEMA()),
                DatasetKind.TRACES,
                traces_connector_and_locator,
            ),
            (
                "guardrails",
                common_to_client_put_dataset_schema(SHIELD_SCHEMA()),
                DatasetKind.GUARDRAILS,
                task_connector_and_locator,
            ),
        ]

        # enter rollback block so we can clean up datasets if any later creation fails
        datasets: list[Dataset] = []
        try:
            for (
                name_suffix,
                dataset_schema,
                kind,
                (connector_id, dataset_locator),
            ) in dataset_specs:
                dataset = self.datasets_client.post_connector_dataset(
                    connector_id=connector_id,
                    post_dataset=PostDataset(
                        name=f"{self.task.name} - {name_suffix}",
                        dataset_locator=dataset_locator,
                        dataset_schema=dataset_schema,
                        kind=kind,
                    ),
                )
                self.logger.info(
                    f"Created dataset for task: {dataset.name} with id {dataset.id}",
                )
                datasets.append(dataset)

            model = self._create_task_model(datasets=datasets)
            return model, datasets
        except Exception:
            # if any dataset or model creation fails, roll back created datasets
            self.logger.warning(
                "Failed to create model for task, rolling back created datasets",
            )
            for dataset in datasets:
                self.datasets_client.delete_dataset(dataset_id=dataset.id)
            self.logger.warning("Dataset rollback complete")
            raise

    def _create_task_model(
        self,
        datasets: list[Dataset],
    ) -> Model:
        model = self.models_client.post_model(
            project_id=datasets[0].project_id,
            post_model=PostModel(
                name=self.task.name,
                description=f"This model corresponds to task {self.task.name} in connector {self.conn.connector_config.name}",
                onboarding_identifier=self.onboarding_identifier,
                dataset_ids=[dataset.id for dataset in datasets],
            ),
        )
        self.logger.info(f"Created model for task: {model.name} with id {model.id}")
        try:
            self._create_task_validation_key(model, self.task.id)
        except Exception:
            # if task validation key creation fails, we need to rollback model creation
            self.logger.warning(
                f"Failed to create validation key for task, rolling back created model {model.name} with id {model.id}",
            )
            self.models_client.delete_model(model_id=model.id)
            self.logger.warning("Model rollback complete")
            raise
        return model


class TaskCreator:
    def __init__(
        self,
        conn: ShieldBaseConnector,
        job_spec: CreateModelTaskJobSpec,
        datasets_client: DatasetsV1Api,
        models_client: ModelsV1Api,
        tasks_client: TasksV1Api,
        logger: logging.Logger,
        provider_project_field: str | None = None,
    ) -> None:
        self.conn = conn
        self.job_spec = job_spec
        self.provider_project_field = provider_project_field
        self.datasets_client = datasets_client
        self.models_client = models_client
        self.tasks_client = tasks_client
        self.logger = logger

    def create(self) -> Tuple[Model, list[Dataset], TaskResponse]:
        # create the task in shield
        task_resp = self.conn.create_task(
            name=self.job_spec.task_name,
            agent_metadata=self.job_spec.agent_metadata,
        )
        self.logger.info(
            f"Created task: {self.job_spec.task_name} with id {task_resp.id}",
        )

        # enter rollback block to delete the task if anything fails after this
        try:
            return self._add_rules_and_create_model_for_task(task_id=task_resp.id)
        except Exception:
            # failed to finish creating the task or model, roll it back
            self.logger.warning(
                f"Failed to create model for task, rolling back created task {task_resp.name} with id {task_resp.id}",
            )
            self.conn.delete_task(task_resp.id)
            self.logger.warning("Task rollback complete")
            # re-raise to propagate
            raise

    def _add_rules_and_create_model_for_task(
        self,
        task_id: str,
    ) -> Tuple[Model, list[Dataset], TaskResponse]:
        # Post-consolidation a task carries guardrail rules AND trace metrics.
        # Skip rollback on both because if there's a failure the whole task
        # will be deleted by the caller.
        rule_adder = _TaskRuleAdder(connector=self.conn, logger=self.logger)
        rule_adder.add_rules_to_task(
            task_id=task_id,
            rules_to_add=self.job_spec.initial_rules,
            rollback_on_failure=False,
        ).raise_if_not_applied(task_id)

        trace_metric_adder = _TaskTraceMetricAdder(
            connector=self.conn,
            logger=self.logger,
        )
        trace_metric_adder.add_tracing_metrics_to_task(
            task_id=task_id,
            metrics_to_add=self.job_spec.initial_metrics,
            rollback_on_failure=False,
        )

        # get latest copy of task state to return after adding rules
        task = self.conn.read_task(task_id=task_id)

        # create the corresponding dataset and model in scope for the task
        # if these fail, let the exception propagate because we don't need to
        # delete rules individually for a task, the caller will delete the task
        dataset_model_creator = _TaskDatasetAndModelCreator(
            task=task,
            onboarding_identifier=self.job_spec.onboarding_identifier,
            conn=self.conn,
            datasets_client=self.datasets_client,
            models_client=self.models_client,
            tasks_client=self.tasks_client,
            logger=self.logger,
            trace_source=self.job_spec.trace_source,
            provider_project_field=self.provider_project_field,
        )
        model, datasets = dataset_model_creator.create()
        return model, datasets, task


class ExistingTaskCreator(_ValidationKeyManager):
    def __init__(
        self,
        conn: ShieldBaseConnector,
        job_spec: CreateModelLinkTaskJobSpec,
        datasets_client: DatasetsV1Api,
        models_client: ModelsV1Api,
        tasks_client: TasksV1Api,
        logger: logging.Logger,
        provider_project_field: str | None = None,
    ) -> None:
        self.conn = conn
        self.job_spec = job_spec
        self.provider_project_field = provider_project_field
        self.datasets_client = datasets_client
        self.models_client = models_client
        self.tasks_client = tasks_client
        self.logger = logger

        super().__init__(self.conn, self.tasks_client, self.logger)

    def link(self) -> Tuple[Model, list[Dataset], TaskResponse]:
        # fetch the task from shield
        task_resp = self.conn.read_task(task_id=self.job_spec.task_id)
        self.logger.info(f"Found task: {task_resp.name} with id {task_resp.id}")

        dataset_model_creator = _TaskDatasetAndModelCreator(
            task=task_resp,
            onboarding_identifier=self.job_spec.onboarding_identifier,
            conn=self.conn,
            datasets_client=self.datasets_client,
            models_client=self.models_client,
            tasks_client=self.tasks_client,
            logger=self.logger,
            trace_source=self.job_spec.trace_source,
            provider_project_field=self.provider_project_field,
        )
        # don't use rollback here because if we fail we want the task to remain
        model, datasets = dataset_model_creator.create()
        return model, datasets, task_resp


class _TaskAndModelDeleter(_ValidationKeyManager):
    def __init__(
        self,
        conn: ShieldBaseConnector,
        datasets_client: DatasetsV1Api,
        models_client: ModelsV1Api,
        tasks_client: TasksV1Api,
        logger: logging.Logger,
    ) -> None:
        self.conn = conn
        self.datasets_client = datasets_client
        self.models_client = models_client
        self.tasks_client = tasks_client
        self.logger = logger

        super().__init__(self.conn, self.tasks_client, self.logger)

    def _delete_task_idempotent(self, task_id: str, model: Model) -> None:
        try:
            # deactivate task API key
            self.logger.info(f"Deleting existing validation key for task.")
            self._delete_task_validation_key(model)
            self.logger.info(f"Deleting task.")
            self.conn.delete_task(task_id=task_id)
        except genai_client.exceptions.NotFoundException:
            pass

    def _delete_dataset_idempotent(self, dataset_id: str) -> None:
        try:
            self.datasets_client.delete_dataset(dataset_id=dataset_id)
        except arthur_client.api_bindings.exceptions.NotFoundException:
            pass

    def _delete_model_idempotent(self, model_id: str) -> None:
        try:
            self.models_client.delete_model(model_id=model_id)
        except arthur_client.api_bindings.exceptions.NotFoundException:
            pass

    def delete_task_and_related_resources(
        self,
        task_id: str,
        model: Model,
        datasets: list[Dataset],
    ) -> None:
        self.logger.info(f"Deleting task: {task_id}")
        self._delete_task_idempotent(task_id=task_id, model=model)
        self.logger.info(f"Task {task_id} deleted")

        # delete model in scope
        self.logger.info(f"Deleting model: {model.id}")
        self._delete_model_idempotent(model_id=model.id)
        self.logger.info(f"Model {model.id} deleted")

        # delete all of the task's datasets in scope
        for dataset in datasets:
            self.logger.info(f"Deleting dataset: {dataset.id}")
            self._delete_dataset_idempotent(dataset_id=dataset.id)
            self.logger.info(f"Dataset {dataset.id} deleted")


class CreateTaskJobExecutor(TaskManagementJobExecutor):
    def execute(self, job_spec: CreateModelTaskJobSpec) -> None:
        conn: ShieldBaseConnector = self.get_shield_connector_from_connector_id(
            str(job_spec.connector_id),
        )
        provider_project_field = None
        if job_spec.trace_source is not None:
            provider_project_field = self.connector_constructor.get_connector_from_spec(
                str(job_spec.trace_source.connector_id),
            ).provider_project_field
        creator = TaskCreator(
            conn=conn,
            job_spec=job_spec,
            datasets_client=self.datasets_client,
            models_client=self.models_client,
            tasks_client=self.tasks_client,
            logger=self.logger,
            provider_project_field=provider_project_field,
        )
        model, _, task = creator.create()
        self.upload_final_task_state(
            model_id=model.id,
            task=task,
            connector=conn,
        )


class LinkTaskJobExecutor(TaskManagementJobExecutor):
    def execute(self, job_spec: CreateModelLinkTaskJobSpec) -> None:
        conn: ShieldBaseConnector = self.get_shield_connector_from_connector_id(
            str(job_spec.connector_id),
        )
        provider_project_field = None
        if job_spec.trace_source is not None:
            provider_project_field = self.connector_constructor.get_connector_from_spec(
                str(job_spec.trace_source.connector_id),
            ).provider_project_field
        creator = ExistingTaskCreator(
            conn=conn,
            job_spec=job_spec,
            datasets_client=self.datasets_client,
            models_client=self.models_client,
            tasks_client=self.tasks_client,
            logger=self.logger,
            provider_project_field=provider_project_field,
        )
        model, _, task = creator.link()
        self.upload_final_task_state(
            model_id=model.id,
            task=task,
            connector=conn,
        )


class UpdateTaskJobExecutor(TaskManagementJobExecutor):
    def execute(self, job_spec: UpdateModelTaskRulesJobSpec) -> None:
        (
            model,
            dataset,
            connector,
            task_id,
        ) = self.retrieve_task_management_resources_from_model_id(
            model_id=str(job_spec.scope_model_id),
        )

        # add rules - rules already on the task by name, or by type under another
        # name, are skipped, so a rerun of this job is safe and a guardrail is not
        # added twice; if any fail to add, rollback ones that were already
        # created so we leave the task how we found it. A name conflict is not a
        # failure to add: the other rules stay, and the job fails at the end. So is a
        # rule found switched off and left off. They are matched against the task as
        # the steps below leave it: the Platform sends an edit as the old rule to
        # archive and the new one to add
        rules_outcome = RuleApplyOutcome()
        if job_spec.rules_to_add:
            rule_adder = _TaskRuleAdder(connector=connector, logger=self.logger)
            rules_outcome = rule_adder.add_rules_to_task(
                task_id=task_id,
                rules_to_add=job_spec.rules_to_add,
                rollback_on_failure=True,
                rule_ids_switched_off_or_removed={
                    str(rule_id)
                    for rule_id in job_spec.rules_to_disable + job_spec.rules_to_archive
                },
                rule_ids_switched_on={
                    str(rule_id) for rule_id in job_spec.rules_to_enable
                },
                # archived only when every requested rule is applied (below)
                rule_ids_kept_if_not_applied={
                    str(rule_id) for rule_id in job_spec.rules_to_archive
                }
                - {str(rule_id) for rule_id in job_spec.rules_to_disable},
            )

        # the below steps should never fail unless the Shield API is down
        # in which case rolling back isn't possible

        # enable rules - this never seems to fail, even if the rule does not exist for the task
        if job_spec.rules_to_enable:
            for rule_id in job_spec.rules_to_enable:
                self.logger.info(f"Enabling rule: {rule_id}")
                connector.enable_task_rule(task_id=task_id, rule_id=str(rule_id))
                self.logger.info(f"Rule {rule_id} enabled")

        # disable rules - this never seems to fail, even if the rule does not exist for the task
        if job_spec.rules_to_disable:
            for rule_id in job_spec.rules_to_disable:
                self.logger.info(f"Disabling rule: {rule_id}")
                connector.disable_task_rule(task_id=task_id, rule_id=str(rule_id))
                self.logger.info(f"Rule {rule_id} disabled")

        # archive rules - skipped when a requested rule was not applied: an edit is
        # the old rule to archive and the new one to add, so the old rule stays until
        # its replacement is on the task
        if job_spec.rules_to_archive and not rules_outcome.applied:
            self.logger.warning(
                f"Not archiving {len(job_spec.rules_to_archive)} rule(s): "
                "not every requested rule was applied",
            )
        elif job_spec.rules_to_archive:
            for rule_id in job_spec.rules_to_archive:
                self.logger.info(f"Deleting rule: {rule_id}")
                self._delete_task_rule_idempotent(
                    connector=connector,
                    task_id=task_id,
                    rule_id=str(rule_id),
                )
                self.logger.info(f"Rule {rule_id} deleted")

        # upload latest task definition. The rules are on the task by now: a task
        # that cannot be read back leaves the Platform's copy as it was, and is not
        # the outcome of the rule change
        self.logger.info(f"Fetching final task definition: {task_id}")
        try:
            shield_task_state = connector.read_task(task_id=task_id)
        except Exception as e:
            self.logger.warning(
                f"Task state not uploaded: task {task_id} could not be read after "
                f"its rules were changed, so the Platform keeps its last copy until "
                f"the task is next fetched. Error: {e}",
            )
        else:
            self.upload_final_task_state(
                model_id=model.id,
                task=shield_task_state,
                connector=connector,
            )

        rules_outcome.raise_if_not_applied(task_id)

    @staticmethod
    def _delete_task_rule_idempotent(
        connector: ShieldBaseConnector,
        task_id: str,
        rule_id: str,
    ) -> None:
        try:
            connector.delete_task_rule(task_id=task_id, rule_id=rule_id)
        except (
            genai_client.exceptions.NotFoundException,
            genai_client.exceptions.BadRequestException,
        ):
            pass


class DeleteTaskJobExecutor(TaskManagementJobExecutor):
    def execute(self, job_spec: DeleteModelTaskJobSpec) -> None:
        (
            model,
            datasets,
            connector,
            task_id,
        ) = self.retrieve_task_management_resources_from_model_id(
            model_id=str(job_spec.scope_model_id),
        )

        deleter = _TaskAndModelDeleter(
            connector,
            self.datasets_client,
            self.models_client,
            self.tasks_client,
            self.logger,
        )
        deleter.delete_task_and_related_resources(task_id, model, datasets)


class FetchTaskJobExecutor(TaskManagementJobExecutor):
    def execute(self, job_spec: FetchModelTaskJobSpec) -> None:
        (
            model,
            _,
            connector,
            task_id,
        ) = self.retrieve_task_management_resources_from_model_id(
            model_id=str(job_spec.scope_model_id),
        )
        self.logger.info(f"Fetching task: {task_id}")
        shield_task_state = connector.read_task(task_id=task_id)
        # The fetch is the job: one that cannot read the whole task fails, and the
        # Platform keeps the copy it has.
        self.upload_final_task_state(
            model_id=model.id,
            task=shield_task_state,
            connector=connector,
            strict=True,
        )


class RegenerateTaskValidationKeyJobExecutor(TaskManagementJobExecutor):
    def execute(self, job_spec: RegenerateTaskValidationKeyJobSpec) -> None:
        (
            model,
            _,
            connector,
            task_id,
        ) = self.retrieve_task_management_resources_from_model_id(
            model_id=str(job_spec.scope_model_id),
        )
        manager = _ValidationKeyManager(
            conn=connector,
            tasks_client=self.tasks_client,
            logger=self.logger,
        )
        self.logger.info(f"Regenerating validation key for task: {task_id}")
        manager.replace_task_validation_key(model, task_id)
