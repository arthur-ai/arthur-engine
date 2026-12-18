import logging

from fastapi import Depends, Request
from fastapi.security import HTTPAuthorizationCredentials
from sqlalchemy.orm import Session

from auth.api_key_validator_client import APIKeyValidatorClient
from auth.ApiKeyValidator.APIKeyvalidatorCreator import APIKeyValidatorCreator
from auth.authorization_header_elements import get_bearer_token_from_header
from auth.utils import http_bearer_scheme
from dependencies import get_api_key_validator_client, get_db_session
from schemas.custom_exceptions import BadCredentialsException
from schemas.internal_schemas import User

logger = logging.getLogger(__name__)


class MultiMethodValidator:
    def __init__(self, api_key_validator_creators: list[APIKeyValidatorCreator]):
        self.api_key_validator_creators = api_key_validator_creators

    # Unused creds variable enables the authorization of requests on the docs site through some FastAPI magic, don't remove it
    async def validate_api_multi_auth(
        self,
        request: Request,
        token: str = Depends(get_bearer_token_from_header),
        api_key_validator_client: APIKeyValidatorClient = Depends(
            get_api_key_validator_client,
        ),
        db_session: Session = Depends(get_db_session),
        creds: HTTPAuthorizationCredentials = Depends(http_bearer_scheme),
    ) -> User | None:
        """Method responsible to check if user has a proper API key in the Authorization header.

        Args:
            token (str, optional): Token that will be validated. Defaults to Depends(get_bearer_token_from_header).
            api_key_validator_client (APIKeyValidatorClient, optional): Client that will validate API key. Defaults to Depends( get_api_key_validator_client, ).
            db_session (Session, optional): Session to Database. Defaults to Depends(get_db_session).
            creds (HTTPAuthorizationCredentials, optional): Unused creds variable enables the authorization of requests on the docs site through some FastAPI magic, don't remove it. Defaults to Depends(http_bearer_scheme).

        Raises:
            BadCredentialsException: Raises when the token is not a valid API key.

        Returns:
            User: Authorized user.
        """
        try:
            if user := api_key_validator_client.validate(
                self.api_key_validator_creators,
                token,
                db_session,
            ):
                request.state.user_id = user.id
                request.state.org_scope = user.org_scope
                return user
        except Exception as e:
            logger.warning(f"API Key validation failed: {str(e)}")
            raise BadCredentialsException()
        finally:
            db_session.close()

        return None
