from uuid import uuid4

from fastapi import APIRouter, Depends, HTTPException, Path, status
from sqlalchemy.orm import Session

from dependencies import get_db_session, get_validated_task
from repositories.onboarding_analysis_repository import OnboardingAnalysisRepository
from routers.route_handler import GenaiEngineRoute
from routers.v2 import multi_validator
from schemas.enums import PermissionLevelsEnum
from schemas.internal_schemas import Task, User
from schemas.onboarding_schemas import (
    ExternalOnboardingAnalysisRequest,
    OnboardingAnalysisRequest,
    OnboardingAnalysisRun,
)
from services.onboarding.analysis_executor import OnboardingAnalysisExecutor
from utils.users import enforce_org_scope, permission_checker

onboarding_routes = APIRouter(
    prefix="/api/v1",
    route_class=GenaiEngineRoute,
)


@onboarding_routes.post(
    "/tasks/{task_id}/onboarding/analyses",
    summary="Start an onboarding analysis of the task's traces",
    description="Stores a new onboarding analysis of the task and starts it in the "
    "background, then returns it at once, queued. The analysis is one tool-using agent "
    "that reads the task's recent traces and recommends checks, running the Arthur "
    "system task's onboarding_agent prompt, recording the run as one "
    "trace in the system task. Read it by its ID for its state, every progress line it "
    "has said and, once completed, its result.",
    response_model=OnboardingAnalysisRun,
    status_code=status.HTTP_200_OK,
    tags=["Onboarding"],
)
@permission_checker(permissions=PermissionLevelsEnum.TASK_WRITE.value)
@enforce_org_scope()
def start_onboarding_analysis(
    body: OnboardingAnalysisRequest,
    db_session: Session = Depends(get_db_session),
    current_user: User | None = Depends(multi_validator.validate_api_multi_auth),
    task: Task = Depends(get_validated_task),
) -> OnboardingAnalysisRun:
    if not current_user:
        raise HTTPException(status_code=401, detail="Unauthorized")
    analysis_id = str(uuid4())
    analysis = OnboardingAnalysisRepository(db_session).create_analysis(
        task_id=task.id,
        analysis_id=analysis_id,
    )
    # Kick off async execution of the analysis
    OnboardingAnalysisExecutor(task).execute_analysis_async(analysis_id, body)
    return analysis


@onboarding_routes.get(
    "/tasks/{task_id}/onboarding/analyses/{analysis_id}",
    summary="Get an onboarding analysis",
    description="Returns an onboarding analysis of the task: its state (queued, "
    "running, completed or failed), every progress line it has said in order, its result once "
    "completed, and only the type of the error when it failed.",
    response_model=OnboardingAnalysisRun,
    tags=["Onboarding"],
)
@permission_checker(permissions=PermissionLevelsEnum.TASK_READ.value)
@enforce_org_scope()
def get_onboarding_analysis(
    analysis_id: str = Path(
        ...,
        description="The ID of the analysis to retrieve",
        title="Analysis ID",
    ),
    db_session: Session = Depends(get_db_session),
    current_user: User | None = Depends(multi_validator.validate_api_multi_auth),
    task: Task = Depends(get_validated_task),
) -> OnboardingAnalysisRun:
    if not current_user:
        raise HTTPException(status_code=401, detail="Unauthorized")
    return OnboardingAnalysisRepository(db_session).get_analysis(
        task_id=task.id,
        analysis_id=analysis_id,
    )


@onboarding_routes.post(
    "/onboarding/analyses/external",
    summary="Start an onboarding analysis of traces sent with the request",
    description="For an agent whose traces are in another tool (e.g. Google Cloud "
    "Trace), with no task in this engine: stores a new onboarding analysis of the "
    "traces sent and starts it in the background, then returns it at once, queued. "
    "The analysis is the same tool-using agent as the task's, reading the traces sent "
    "instead of a task's; the task's rules and evals are none. Read it by its ID for "
    "its state, every progress line it has said and, once completed, its result.",
    response_model=OnboardingAnalysisRun,
    status_code=status.HTTP_200_OK,
    tags=["Onboarding"],
)
@permission_checker(permissions=PermissionLevelsEnum.EXTERNAL_ONBOARDING_ANALYSIS.value)
def start_external_onboarding_analysis(
    body: ExternalOnboardingAnalysisRequest,
    db_session: Session = Depends(get_db_session),
    current_user: User | None = Depends(multi_validator.validate_api_multi_auth),
) -> OnboardingAnalysisRun:
    if not current_user:
        raise HTTPException(status_code=401, detail="Unauthorized")
    analysis_id = str(uuid4())
    analysis = OnboardingAnalysisRepository(db_session).create_analysis(
        task_id=None,
        analysis_id=analysis_id,
    )
    request = OnboardingAnalysisRequest.model_validate(
        body.model_dump(exclude={"traces"}),
    )
    OnboardingAnalysisExecutor(None, body.traces).execute_analysis_async(
        analysis_id,
        request,
    )
    return analysis


@onboarding_routes.get(
    "/onboarding/analyses/external/{analysis_id}",
    summary="Get an onboarding analysis of traces sent with the request",
    description="Returns an onboarding analysis of traces sent with the request: its "
    "state (queued, running, completed or failed), every progress line it has said in "
    "order, its result once completed, and only the type of the error when it failed.",
    response_model=OnboardingAnalysisRun,
    tags=["Onboarding"],
)
@permission_checker(permissions=PermissionLevelsEnum.EXTERNAL_ONBOARDING_ANALYSIS.value)
def get_external_onboarding_analysis(
    analysis_id: str = Path(
        ...,
        description="The ID of the analysis to retrieve",
        title="Analysis ID",
    ),
    db_session: Session = Depends(get_db_session),
    current_user: User | None = Depends(multi_validator.validate_api_multi_auth),
) -> OnboardingAnalysisRun:
    if not current_user:
        raise HTTPException(status_code=401, detail="Unauthorized")
    return OnboardingAnalysisRepository(db_session).get_analysis(
        task_id=None,
        analysis_id=analysis_id,
    )
