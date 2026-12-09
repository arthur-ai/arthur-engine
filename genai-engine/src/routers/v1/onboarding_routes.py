from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import StreamingResponse
from sqlalchemy.orm import Session

from dependencies import get_db_session, get_validated_task
from routers.route_handler import GenaiEngineRoute
from routers.v2 import multi_validator
from schemas.enums import PermissionLevelsEnum
from schemas.internal_schemas import Task, User
from schemas.onboarding_schemas import (
    ExternalOnboardingAnalysisRequest,
    OnboardingAnalysisRequest,
)
from services.onboarding.analysis_service import OnboardingAnalysisService
from utils.users import enforce_org_scope, permission_checker

onboarding_routes = APIRouter(
    prefix="/api/v1",
    route_class=GenaiEngineRoute,
)

# A proxy that buffers the stream would hold the progress lines and heartbeats back
# until it ends, and the job would go quiet.
STREAM_HEADERS = {"Cache-Control": "no-cache", "X-Accel-Buffering": "no"}


@onboarding_routes.post(
    "/tasks/{task_id}/onboarding/analysis",
    summary="Stream an onboarding analysis of the task's traces",
    description="Reads the task's recent traces and runs the onboarding analysis "
    "prompts of the Arthur system task on the default model, recording the run as one "
    "trace in the system task. Streams server-sent events: `progress` lines and "
    "`heartbeat` lines while it runs, then one `result` (an onboarding analysis "
    "result) or one `error` naming only the exception's type.",
    responses={
        200: {
            "description": "A stream of server-sent events.",
            "content": {
                "text/event-stream": {
                    "schema": {
                        "type": "string",
                        "example": (
                            "event: progress\n"
                            'data: {"line": "Working out what your agent does.", '
                            '"level": "info"}\n\n'
                            "event: heartbeat\n"
                            'data: {"line": "Working out what your agent does. '
                            '(still working, 0:08)"}\n\n'
                            "event: result\n"
                            'data: {"outcome": "completed", "report": {}}\n\n'
                        ),
                    },
                },
            },
        },
    },
    tags=["Onboarding"],
)
@permission_checker(permissions=PermissionLevelsEnum.TASK_WRITE.value)
@enforce_org_scope()
async def stream_onboarding_analysis(
    body: OnboardingAnalysisRequest,
    db_session: Session = Depends(get_db_session),
    current_user: User | None = Depends(multi_validator.validate_api_multi_auth),
    task: Task = Depends(get_validated_task),
) -> StreamingResponse:
    if not current_user:
        raise HTTPException(status_code=401, detail="Unauthorized")
    return StreamingResponse(
        OnboardingAnalysisService(db_session, task).stream(body),
        media_type="text/event-stream",
        headers=STREAM_HEADERS,
    )


@onboarding_routes.post(
    "/onboarding/analysis/external",
    summary="Stream an onboarding analysis of traces sent with the request",
    description="Runs the onboarding analysis on traces from external service providers (e.g GCP, AWS, etc.)",
    responses={
        200: {
            "description": "A stream of server-sent events.",
            "content": {"text/event-stream": {"schema": {"type": "string"}}},
        },
    },
    tags=["Onboarding"],
)
@permission_checker(permissions=PermissionLevelsEnum.TASK_WRITE.value)
async def stream_external_onboarding_analysis(
    body: ExternalOnboardingAnalysisRequest,
    db_session: Session = Depends(get_db_session),
    current_user: User | None = Depends(multi_validator.validate_api_multi_auth),
) -> StreamingResponse:
    if not current_user:
        raise HTTPException(status_code=401, detail="Unauthorized")
    return StreamingResponse(
        OnboardingAnalysisService(db_session, None, body.traces).stream(body),
        media_type="text/event-stream",
        headers=STREAM_HEADERS,
    )
