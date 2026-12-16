import logging

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session
from starlette import status

from dependencies import get_db_session
from repositories.organizations_repository import OrganizationsRepository
from routers.route_handler import GenaiEngineRoute
from routers.v2 import multi_validator as v2_multi_validator
from schemas.internal_schemas import User
from schemas.response_schemas import MeResponse, OrganizationResponse
from utils.utils import constants, public_endpoint

logger = logging.getLogger()

user_identity_routes = APIRouter(
    prefix="/users",
    route_class=GenaiEngineRoute,
    tags=["User Management"],
)


@user_identity_routes.get(
    "/me",
    description=(
        "Returns the current caller's identity, roles, org_scope, and (when "
        "scoped) the organization record. Used by the UI on login to decide "
        "between admin and tenant render branches. Admin callers receive "
        "org_scope=null and org=null."
    ),
    response_model=MeResponse,
)
@public_endpoint
def get_me(
    current_user: User | None = Depends(v2_multi_validator.validate_api_multi_auth),
    db_session: Session = Depends(get_db_session),
) -> MeResponse:
    if not current_user:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=constants.ERROR_AUTHENTICATION_REQUIRED,
            headers={"full_stacktrace": "false"},
        )

    org: OrganizationResponse | None = None
    if current_user.org_scope is not None:
        db_org = OrganizationsRepository(db_session).get_organization_by_id(
            current_user.org_scope,
        )
        if db_org is not None:
            org = OrganizationResponse(id=db_org.id, name=db_org.name)

    return MeResponse(
        user_id=current_user.id,
        roles=[role.name for role in current_user.roles],
        org_scope=current_user.org_scope,
        org=org,
    )
