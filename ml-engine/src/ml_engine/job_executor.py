import json
import logging
from typing import Any
from uuid import uuid4

from arthur_client.api_bindings import (
    AgentsV1Api,
    AlertCheckJobSpec,
    AlertRulesV1Api,
    AlertsV1Api,
    CompliancePolicyCheckJobSpec,
    ConnectorCheckJobSpec,
    ConnectorsV1Api,
    CreateModelLinkTaskJobSpec,
    CustomAggregationsV1Api,
    CustomAggregationTestsV1Api,
    DataPlanesV1Api,
    DataRetrievalV1Api,
    DatasetsV1Api,
    DiscoverAgentsJobSpec,
    DiscoveryRunsV1Api,
    DiscoverySourcesV1Api,
    FetchDiscoveredAgentsJobSpec,
    JobKind,
    JobRun,
    JobState,
    JobsV1Api,
    MetricsCalculationJobSpec,
    MetricsV1Api,
    ModelsV1Api,
    PoliciesV1Api,
    RegenerateTaskValidationKeyJobSpec,
    ScheduleJobsJobSpec,
    SchemaInspectionJobSpec,
    TasksV1Api,
    TestCustomAggregationJobSpec,
)
from arthur_common.models.task_job_specs import (
    CreateModelTaskJobSpec,
    DeleteModelTaskJobSpec,
    FetchModelTaskJobSpec,
    UpdateModelTaskRulesJobSpec,
)
from pydantic import StrictBytes

from arthur_client_support import (
    APPLY_TASK_EVALS_JOB_KIND,
    APPLY_TASK_EVALS_SUPPORTED,
    APPLY_TASK_EVALS_UNSUPPORTED_MESSAGE,
    ONBOARDING_ANALYSIS_JOB_KIND,
    ONBOARDING_ANALYSIS_SUPPORTED,
    ONBOARDING_ANALYSIS_UNSUPPORTED_MESSAGE,
    TEST_DISCOVERY_SOURCE_JOB_KIND,
    TEST_DISCOVERY_SOURCE_SUPPORTED,
    TEST_DISCOVERY_SOURCE_UNSUPPORTED_MESSAGE,
)
from config import Config
from dataset_loader import DatasetLoader
from job_executors.alert_check_executor import AlertCheckExecutor
from job_executors.apply_task_evals_executor import ApplyTaskEvalsJobExecutor
from job_executors.compliance_policy_check_executor import (
    CompliancePolicyCheckExecutor,
)
from job_executors.connector_test_executor import ConnectorTestExecutor
from job_executors.discover_agents_executor import DiscoverAgentsExecutor
from job_executors.discovery_record_sink import GenAIEngineRecordSink
from job_executors.discovery_run_reporter import PlatformRunReporter
from job_executors.fetch_data_executor import FetchDataExecutor
from job_executors.fetch_discovered_agents_executor import (
    FetchDiscoveredAgentsExecutor,
)
from job_executors.list_datasets_executor import ListDatasetsExecutor
from job_executors.metrics_calculation_executor import (
    CustomAggregationTestExecutor,
    MetricsCalculationExecutor,
)
from job_executors.onboarding_analysis_executor import (
    OnboardingAnalysisExecutor,
    OnboardingAnalysisFailed,
    PlatformOnboardingResultUploader,
)
from job_executors.onboarding_insights import HttpInsightEngineClient
from job_executors.schedule_jobs_executor import ScheduleJobsExecutor
from job_executors.schema_inference_executor import SchemaInferenceExecutor
from job_executors.task_management_job_executors import (
    CreateTaskJobExecutor,
    DeleteTaskJobExecutor,
    FetchTaskJobExecutor,
    LinkTaskJobExecutor,
    RegenerateTaskValidationKeyJobExecutor,
    TaskManagementJobExecutor,
    UpdateTaskJobExecutor,
)
from job_log_exporter import ExportContextedLogger, ScopeJobLogExporter
from tools.connector_constructor import ConnectorConstructor
from tools.platform_api_client import build_platform_api_client

# Only with a client that has D-12's models: the executor imports them at load, and
# without this guard a client that predates them would fail every job kind.
if TEST_DISCOVERY_SOURCE_SUPPORTED:
    from arthur_client.api_bindings import TestDiscoverySourceJobSpec

    from job_executors.discovery_source_test_executor import (
        DiscoverySourceTestExecutor,
    )

logging.basicConfig()

# Not the job's logger: what this logs stays in the engine's own log, not the Platform's.
engine_logger = logging.getLogger(__name__)


class JobSpecRawParser:
    """
    the generated API clients don't properly parse the shield rule config union types
    so parsing it manually using the scope common job spec models
    """

    JOB_SPEC_KEY = "job_spec"

    def __init__(self, b: StrictBytes):
        self.raw_payload = b

    def _parse_job_spec_field(self) -> Any:
        job_dict = json.loads(self.raw_payload)
        if self.JOB_SPEC_KEY not in job_dict:
            raise ValueError("Job must have 'job_spec' field")
        return job_dict[self.JOB_SPEC_KEY]

    def to_create_model_task_spec(self) -> CreateModelTaskJobSpec:
        job_spec_dict = self._parse_job_spec_field()
        spec = CreateModelTaskJobSpec.model_validate(job_spec_dict)
        return spec

    def to_update_model_task_spec(self) -> UpdateModelTaskRulesJobSpec:
        return UpdateModelTaskRulesJobSpec.model_validate(self._parse_job_spec_field())

    def job_spec(self) -> Any:
        return self._parse_job_spec_field()

    def to_delete_model_task_spec(self) -> DeleteModelTaskJobSpec:
        return DeleteModelTaskJobSpec.model_validate(self._parse_job_spec_field())

    def to_fetch_model_task_spec(self) -> FetchModelTaskJobSpec:
        return FetchModelTaskJobSpec.model_validate(self._parse_job_spec_field())


class JobExecutor:
    def __init__(self) -> None:
        client = build_platform_api_client()
        self.alerts_client = AlertsV1Api(client)
        self.alert_rules_client = AlertRulesV1Api(client)
        self.data_retrieval_client = DataRetrievalV1Api(client)
        self.jobs_client = JobsV1Api(client)
        self.models_client = ModelsV1Api(client)
        self.connectors_client = ConnectorsV1Api(client)
        self.custom_aggregations_client = CustomAggregationsV1Api(client)
        self.metrics_client = MetricsV1Api(client)
        self.datasets_client = DatasetsV1Api(client)
        self.tasks_client = TasksV1Api(client)
        self.custom_aggregation_tests_client = CustomAggregationTestsV1Api(client)
        self.agents_client = AgentsV1Api(client)
        self.data_planes_client = DataPlanesV1Api(client)
        self.discovery_sources_client = DiscoverySourcesV1Api(client)
        self.discovery_runs_client = DiscoveryRunsV1Api(client)
        self.policies_client = PoliciesV1Api(client)

        self.logger: logging.Logger = logging.getLogger(str(uuid4()))
        self.logger.setLevel(logging.INFO)

        self.connector_constructor = ConnectorConstructor(
            self.connectors_client,
            self.logger,
        )

    def execute(self, job_run: JobRun) -> JobState:
        job_resp = self.jobs_client.get_job_with_http_info(job_run.job_id)
        job = job_resp.data
        scope_export_handler = ScopeJobLogExporter(
            job_id=job.id,
            job_run_id=job_run.id,
            jobs_client=self.jobs_client,
        )
        with ExportContextedLogger(self.logger, scope_export_handler):
            self.logger.info(f"Starting job {job.id} - {job.kind}")

            # Overwrite the connector constructor such that the new one has the job level logger with handler configured
            self.connector_constructor = ConnectorConstructor(
                self.connectors_client,
                self.logger,
            )
            try:
                match job.kind:
                    case JobKind.METRICS_CALCULATION:
                        if not isinstance(
                            job.job_spec.actual_instance,
                            MetricsCalculationJobSpec,
                        ):
                            raise ValueError(
                                f"Expected MetricsCalculationJobSpec type, got {type(job.job_spec.actual_instance)}.",
                            )
                        MetricsCalculationExecutor(
                            self.models_client,
                            self.datasets_client,
                            self.metrics_client,
                            self.jobs_client,
                            self.policies_client,
                            self.custom_aggregations_client,
                            self.custom_aggregation_tests_client,
                            self.connector_constructor,
                            self.logger,
                        ).execute(job, job.job_spec.actual_instance)
                    case JobKind.TEST_CUSTOM_AGGREGATION:
                        if not isinstance(
                            job.job_spec.actual_instance,
                            TestCustomAggregationJobSpec,
                        ):
                            raise ValueError(
                                f"Expected TestCustomAggregationJobSpec type, got {type(job.job_spec.actual_instance)}.",
                            )
                        CustomAggregationTestExecutor(
                            self.models_client,
                            self.datasets_client,
                            self.metrics_client,
                            self.jobs_client,
                            self.policies_client,
                            self.custom_aggregations_client,
                            self.custom_aggregation_tests_client,
                            self.connector_constructor,
                            self.logger,
                        ).execute(job, job.job_spec.actual_instance)
                    case JobKind.CONNECTOR_CHECK:
                        if not isinstance(
                            job.job_spec.actual_instance,
                            ConnectorCheckJobSpec,
                        ):
                            raise ValueError(
                                f"Expected ConnectorCheckJobSpec type, got {type(job.job_spec.actual_instance)}.",
                            )
                        ConnectorTestExecutor(
                            self.connectors_client,
                            self.connector_constructor,
                            self.logger,
                        ).execute(job.job_spec.actual_instance)
                    case JobKind.LIST_DATASETS:
                        ListDatasetsExecutor(
                            self.datasets_client,
                            self.connector_constructor,
                            self.logger,
                        ).execute(job.job_spec.actual_instance)
                    case JobKind.SCHEMA_INSPECTION:
                        if not isinstance(
                            job.job_spec.actual_instance,
                            SchemaInspectionJobSpec,
                        ):
                            raise ValueError(
                                f"Expected SchemaInspectionJobSpec type, got {type(job.job_spec.actual_instance)}.",
                            )
                        SchemaInferenceExecutor(
                            self.datasets_client,
                            self.connector_constructor,
                            self.logger,
                        ).execute(job.job_spec.actual_instance)
                    case JobKind.ALERT_CHECK:
                        if not isinstance(
                            job.job_spec.actual_instance,
                            AlertCheckJobSpec,
                        ):
                            raise ValueError(
                                f"Expected AlertCheckJobSpec type, got {type(job.job_spec.actual_instance)}.",
                            )
                        AlertCheckExecutor(
                            self.alerts_client,
                            self.alert_rules_client,
                            self.jobs_client,
                            self.metrics_client,
                            self.policies_client,
                            self.logger,
                        ).execute(job, job.job_spec.actual_instance)
                    case JobKind.SCHEDULE_JOBS:
                        if not isinstance(
                            job.job_spec.actual_instance,
                            ScheduleJobsJobSpec,
                        ):
                            raise ValueError(
                                f"Expected ScheduleJobsJobSpec type, got {type(job.job_spec.actual_instance)}.",
                            )
                        ScheduleJobsExecutor(
                            self.models_client,
                            self.jobs_client,
                            self.logger,
                        ).execute(job, job.job_spec.actual_instance)
                    case JobKind.FETCH_DATA:
                        if not Config.get_bool("FETCH_RAW_DATA_ENABLED", default=True):
                            self.logger.error(
                                "Raw data access is disabled for this engine. Please adjust your engine's "
                                "installation settings, or contact your administrator if you believe this is a misconfiguration.",
                            )
                            return JobState.FAILED
                        FetchDataExecutor(
                            self.models_client,
                            self.datasets_client,
                            self.data_retrieval_client,
                            self.connector_constructor,
                            self.logger,
                        ).execute(job.job_spec.actual_instance)
                    case JobKind.CREATE_MODEL_TASK:
                        CreateTaskJobExecutor(
                            self.models_client,
                            self.datasets_client,
                            self.tasks_client,
                            self.connector_constructor,
                            self.logger,
                        ).execute(
                            job_spec=JobSpecRawParser(
                                job_resp.raw_data,
                            ).to_create_model_task_spec(),
                        )
                    case JobKind.UPDATE_MODEL_TASK_RULES:
                        UpdateTaskJobExecutor(
                            self.models_client,
                            self.datasets_client,
                            self.tasks_client,
                            self.connector_constructor,
                            self.logger,
                        ).execute(
                            job_spec=JobSpecRawParser(
                                job_resp.raw_data,
                            ).to_update_model_task_spec(),
                        )
                    case JobKind.DELETE_MODEL_TASK:
                        DeleteTaskJobExecutor(
                            self.models_client,
                            self.datasets_client,
                            self.tasks_client,
                            self.connector_constructor,
                            self.logger,
                        ).execute(
                            job_spec=JobSpecRawParser(
                                job_resp.raw_data,
                            ).to_delete_model_task_spec(),
                        )
                    case JobKind.FETCH_MODEL_TASK:
                        FetchTaskJobExecutor(
                            self.models_client,
                            self.datasets_client,
                            self.tasks_client,
                            self.connector_constructor,
                            self.logger,
                        ).execute(
                            job_spec=JobSpecRawParser(
                                job_resp.raw_data,
                            ).to_fetch_model_task_spec(),
                        )
                    case JobKind.REGENERATE_TASK_VALIDATION_KEY:
                        if not isinstance(
                            job.job_spec.actual_instance,
                            RegenerateTaskValidationKeyJobSpec,
                        ):
                            raise ValueError(
                                f"Expected RegenerateTaskValidationKeyJobSpec type, got {type(job.job_spec.actual_instance)}.",
                            )
                        RegenerateTaskValidationKeyJobExecutor(
                            self.models_client,
                            self.datasets_client,
                            self.tasks_client,
                            self.connector_constructor,
                            self.logger,
                        ).execute(job.job_spec.actual_instance)
                    case JobKind.CREATE_MODEL_LINK_TASK:
                        if not isinstance(
                            job.job_spec.actual_instance,
                            CreateModelLinkTaskJobSpec,
                        ):
                            raise ValueError(
                                f"Expected CreateModelLinkTaskJobSpec type, got {type(job.job_spec.actual_instance)}.",
                            )
                        LinkTaskJobExecutor(
                            self.models_client,
                            self.datasets_client,
                            self.tasks_client,
                            self.connector_constructor,
                            self.logger,
                        ).execute(job.job_spec.actual_instance)
                    case JobKind.DISCOVER_AGENTS:
                        if not isinstance(
                            job.job_spec.actual_instance,
                            DiscoverAgentsJobSpec,
                        ):
                            raise ValueError(
                                f"Expected DiscoverAgentsJobSpec type, got {type(job.job_spec.actual_instance)}.",
                            )

                        genai_engine_url, genai_engine_api_key = (
                            self._genai_engine_config()
                        )

                        DiscoverAgentsExecutor(
                            self.agents_client,
                            self.logger,
                            genai_engine_url,
                            genai_engine_api_key,
                            self.discovery_sources_client,
                            # Built per job rather than shared: it holds one HTTP client
                            # for its life, and low-memory jobs run as threads in one
                            # interpreter.
                            record_sink=GenAIEngineRecordSink(
                                genai_engine_url=genai_engine_url,
                                genai_engine_api_key=genai_engine_api_key,
                                logger=self.logger,
                            ),
                            jobs_client=self.jobs_client,
                            # Keyed on this attempt: the run store keeps one outcome
                            # per attempt, so a retried job reports as a second run.
                            run_reporter=PlatformRunReporter(
                                self.discovery_runs_client,
                                job_id=str(job.id),
                                job_run_id=str(job_run.id),
                                logger=self.logger,
                            ),
                        ).execute(job, job.job_spec.actual_instance)
                    case JobKind.FETCH_DISCOVERED_AGENTS:
                        if not isinstance(
                            job.job_spec.actual_instance,
                            FetchDiscoveredAgentsJobSpec,
                        ):
                            raise ValueError(
                                f"Expected FetchDiscoveredAgentsJobSpec type, got {type(job.job_spec.actual_instance)}.",
                            )

                        genai_engine_url, genai_engine_api_key = (
                            self._genai_engine_config()
                        )

                        FetchDiscoveredAgentsExecutor(
                            self.agents_client,
                            self.logger,
                            genai_engine_url,
                            genai_engine_api_key,
                        ).execute(job.job_spec.actual_instance)
                    # Matched by value, not JobKind.TEST_DISCOVERY_SOURCE: a client
                    # that predates the kind has no such member to look up.
                    case kind if kind == TEST_DISCOVERY_SOURCE_JOB_KIND:
                        if not TEST_DISCOVERY_SOURCE_SUPPORTED:
                            raise NotImplementedError(
                                TEST_DISCOVERY_SOURCE_UNSUPPORTED_MESSAGE,
                            )
                        if not isinstance(
                            job.job_spec.actual_instance,
                            TestDiscoverySourceJobSpec,
                        ):
                            raise ValueError(
                                f"Expected TestDiscoverySourceJobSpec type, got {type(job.job_spec.actual_instance)}.",
                            )

                        # No record sink and no GenAI Engine: a test reports a
                        # preview to the Platform and publishes nothing.
                        DiscoverySourceTestExecutor(
                            self.discovery_sources_client,
                            self.logger,
                        ).execute(job, job_run.id, job.job_spec.actual_instance)
                    # Matched by value: no published client has the member yet.
                    case kind if kind == ONBOARDING_ANALYSIS_JOB_KIND:
                        if not ONBOARDING_ANALYSIS_SUPPORTED:
                            raise NotImplementedError(
                                ONBOARDING_ANALYSIS_UNSUPPORTED_MESSAGE,
                            )
                        try:
                            OnboardingAnalysisExecutor(
                                DatasetLoader(
                                    self.connector_constructor,
                                    self.datasets_client,
                                    self.logger,
                                ),
                                PlatformOnboardingResultUploader(
                                    self.jobs_client.api_client,
                                ),
                                self.logger,
                                insight_client=self._onboarding_insight_client(
                                    job.id,
                                ),
                            ).execute(
                                job.id,
                                job_run.id,
                                # Validated by the executor, so that a malformed spec
                                # still reaches the wizard as a failed result.
                                JobSpecRawParser(
                                    job_resp.raw_data,
                                ).job_spec(),
                            )
                        except Exception as e:
                            # The job's logger sends its errors and tracebacks to the
                            # Platform, and this message can quote the traces read.
                            engine_logger.error(
                                f"Onboarding analysis {job.id} failed",
                                exc_info=e,
                            )
                            raise OnboardingAnalysisFailed(type(e).__name__) from None
                    # Matched by value, so it works with a client that predates the kind.
                    case kind if kind == APPLY_TASK_EVALS_JOB_KIND:
                        if not APPLY_TASK_EVALS_SUPPORTED:
                            raise NotImplementedError(
                                APPLY_TASK_EVALS_UNSUPPORTED_MESSAGE,
                            )
                        ApplyTaskEvalsJobExecutor(
                            self.models_client,
                            self.datasets_client,
                            self.tasks_client,
                            self.connector_constructor,
                            self.logger,
                        ).execute(
                            # Parsed by the executor: the client's model may predate
                            # fields the Platform sends.
                            JobSpecRawParser(job_resp.raw_data).job_spec(),
                        )
                    case JobKind.COMPLIANCE_POLICY_CHECK:
                        if not isinstance(
                            job.job_spec.actual_instance,
                            CompliancePolicyCheckJobSpec,
                        ):
                            raise ValueError(
                                f"Expected CompliancePolicyCheckJobSpec type, got {type(job.job_spec.actual_instance)}.",
                            )

                        tasks_management_job_executor = TaskManagementJobExecutor(
                            self.models_client,
                            self.datasets_client,
                            self.tasks_client,
                            self.connector_constructor,
                            self.logger,
                        )

                        CompliancePolicyCheckExecutor(
                            self.policies_client,
                            self.alert_rules_client,
                            self.alerts_client,
                            self.metrics_client,
                            tasks_management_job_executor,
                            self.logger,
                        ).execute(job, job.job_spec.actual_instance)
                    case _:
                        raise NotImplementedError(f"Job type {job.kind} not supported.")
                self.logger.info(f"Job {job.id} - {job.kind} completed")
                return JobState.COMPLETED
            except Exception as e:
                self.logger.error(
                    f"Error executing job: {job.id} - {job.kind}",
                    exc_info=e,
                )
                return JobState.FAILED

    def _onboarding_insight_client(
        self,
        job_id: str,
    ) -> HttpInsightEngineClient | None:
        """The GenAI Engine that runs the onboarding insight prompts, or None, which
        skips the LLM insights rather than failing the analysis. Its calls for this job
        are recorded in the engine as one session, named after the job."""
        host = Config.settings.GENAI_ENGINE_INTERNAL_HOST
        api_key = Config.settings.GENAI_ENGINE_INTERNAL_API_KEY
        if not host or not api_key:
            self.logger.warning(
                "GenAI Engine configuration missing, so onboarding analysis runs no "
                "LLM insights.",
            )
            return None
        return HttpInsightEngineClient(
            host,
            api_key,
            session_id=f"onboarding_analysis:{job_id}",
        )

    def _genai_engine_config(self) -> tuple[str, str]:
        """The GenAI Engine a discovery job talks to, from this engine's environment."""
        genai_engine_url = Config.settings.GENAI_ENGINE_INTERNAL_HOST
        genai_engine_api_key = Config.settings.GENAI_ENGINE_INTERNAL_API_KEY

        if not genai_engine_url or not genai_engine_api_key:
            self.logger.error(
                "GenAI Engine configuration missing. "
                "GENAI_ENGINE_INTERNAL_HOST and GENAI_ENGINE_INTERNAL_API_KEY must be set.",
            )
            raise ValueError("GenAI Engine configuration missing")
        return genai_engine_url, genai_engine_api_key
