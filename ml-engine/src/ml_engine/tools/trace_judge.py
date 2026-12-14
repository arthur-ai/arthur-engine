from datetime import datetime
from logging import Logger
from typing import Any

import pandas as pd
from arthur_client.api_bindings import AvailableDataset, Dataset
from arthur_common.models.connectors import SHIELD_DATASET_TASK_ID_FIELD
from arthur_common.models.response_schemas import (
    AgenticAnnotationResponse,
    SpanWithMetricsResponse,
)
from pydantic import BaseModel

from config.config import Config
from connectors.shield_connector import ShieldBaseConnector
from tools.connector_constructor import ConnectorConstructor

# Few traces per request: the engine judges them while the request waits
TRACE_JUDGE_BATCH_SIZE = 5
# connect, read: a request makes up to the engine's judge call limit, one LLM call each
TRACE_JUDGE_TIMEOUT_SECONDS = (5.0, 300.0)


class TraceRow(BaseModel):
    """The fields of an AGENTIC_TRACE_SCHEMA row the engine judges."""

    trace_id: str
    start_time: datetime
    spans: list[SpanWithMetricsResponse]


class JudgedTrace(BaseModel):
    trace_id: str
    annotations: list[AgenticAnnotationResponse]


class JudgeTracesResult(BaseModel):
    traces: list[JudgedTrace]
    continuous_eval_count: int
    judged_count: int
    reused_count: int
    left_count: int
    failed_count: int


class TraceJudge:
    """Runs a task's continuous evals on traces a trace provider's connector read,
    through the task's GenAI Engine, and sets the results as the rows' annotations so
    the agentic aggregations count them. The engine keeps the results, not the traces.

    Works for any connector that declares provider_project_field: the rows only need
    the AGENTIC_TRACE_SCHEMA shape every trace connector returns. Traces stored in the
    engine already carry their annotations and are left alone.

    A run makes at most TRACE_JUDGE_CALLS_PER_RUN judge calls. A trace left unjudged
    is judged by a later run only if that run's window still contains it, which needs
    the schedule's lookback to be longer than its interval; otherwise its window's
    eval metrics stay incomplete.
    """

    def __init__(
        self,
        connector_constructor: ConnectorConstructor,
        model_datasets: list[Dataset],
        logger: Logger,
    ):
        self.connector_constructor = connector_constructor
        self.model_datasets = model_datasets
        self.logger = logger
        self.calls_left = Config.trace_judge_calls_per_run()

    def annotate(
        self,
        dataset: Dataset | AvailableDataset,
        rows: list[dict[str, Any]] | pd.DataFrame,
    ) -> None:
        """Sets the rows' annotations in place. A failure is logged and leaves the
        rows not yet judged as they were read: the metrics still compute, without
        their eval results."""
        if isinstance(rows, list) and not rows:
            return
        connector_id = (
            dataset.connector.id
            if isinstance(dataset, Dataset) and dataset.connector
            else None
        )
        if (
            connector_id is None
            or self.connector_constructor.get_connector_from_spec(
                connector_id,
            ).provider_project_field
            is None
        ):
            return
        if not isinstance(rows, list):
            self.logger.warning(
                f"Dataset {dataset.id}'s trace provider returned a table, not a list "
                "of trace rows; its traces are not judged.",
            )
            return
        try:
            self._judge(dataset, rows)
        except Exception as e:
            self.logger.error(
                f"Could not run continuous evals on all traces of dataset {dataset.id}; "
                "the metrics of the traces not judged are computed without eval "
                "results.",
                exc_info=e,
            )

    def _task_engine(self) -> tuple[ShieldBaseConnector, str] | None:
        """The engine and task the model's guardrails dataset reads; the task's
        continuous evals are configured there."""
        for dataset in self.model_datasets:
            if not dataset.connector or not dataset.dataset_locator:
                continue
            task_ids = [
                field.value
                for field in dataset.dataset_locator.fields
                if field.key == SHIELD_DATASET_TASK_ID_FIELD
            ]
            connector = self.connector_constructor.get_connector_from_spec(
                dataset.connector.id,
            )
            if task_ids and isinstance(connector, ShieldBaseConnector):
                return connector, task_ids[0]
        return None

    def _judge(
        self,
        dataset: Dataset | AvailableDataset,
        rows: list[dict[str, Any]],
    ) -> None:
        task_engine = self._task_engine()
        if task_engine is None:
            self.logger.info(
                f"Dataset {dataset.id}'s model has no GenAI Engine task; its traces "
                "are not judged.",
            )
            return
        engine, task_id = task_engine

        judged = reused = left = failed = 0
        for start in range(0, len(rows), TRACE_JUDGE_BATCH_SIZE):
            batch = rows[start : start + TRACE_JUDGE_BATCH_SIZE]
            traces = [TraceRow.model_validate(row) for row in batch]
            # Spent before the request: if it fails, the engine may still have made
            # the calls. A response gives back what it did not use.
            allowance, self.calls_left = self.calls_left, 0
            result = JudgeTracesResult.model_validate(
                engine.genai_json(
                    "POST",
                    f"/api/v1/tasks/{task_id}/continuous_evals/judge_traces",
                    body={
                        "traces": [trace.model_dump(mode="json") for trace in traces],
                        "max_judge_calls": allowance,
                    },
                    timeout=TRACE_JUDGE_TIMEOUT_SECONDS,
                ),
            )
            self.calls_left = max(
                0,
                allowance - result.judged_count - result.failed_count,
            )
            if result.continuous_eval_count == 0:
                self.logger.info(
                    f"Task {task_id} has no enabled continuous evals; the traces of "
                    f"dataset {dataset.id} are not judged.",
                )
                return
            annotations = {
                judged_trace.trace_id: judged_trace.annotations
                for judged_trace in result.traces
            }
            for row, trace in zip(batch, traces):
                row["annotations"] = [
                    annotation.model_dump(mode="json")
                    for annotation in annotations.get(trace.trace_id, [])
                ]
            judged += result.judged_count
            reused += result.reused_count
            left += result.left_count
            failed += result.failed_count

        self.logger.info(
            f"Continuous evals on {len(rows)} traces of dataset {dataset.id}: "
            f"{judged} judged, {reused} reused, {failed} failed, {left} left.",
        )
        if left:
            self.logger.warning(
                f"{left} judge calls were left for dataset {dataset.id}: a judge call "
                "limit was reached, this run's (TRACE_JUDGE_CALLS_PER_RUN) or the "
                "engine's per request. Their traces are judged only if a later run's "
                "window still contains them; until then this window's eval metrics "
                "are incomplete.",
            )
