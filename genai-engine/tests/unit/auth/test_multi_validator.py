"""Tests for MultiMethodValidator.

The single test that distinguishes admin (cross-org) from tenant (single-org)
callers throughout the rest of multi-tenancy is request.state.org_scope. This
suite asserts it is set correctly for both kinds of API key:

  - API key with org_id = NULL (admin) → org_scope = None
  - API key with org_id = <uuid> (tenant) → org_scope = <uuid>

and that a token matching no API key is rejected.
"""

import asyncio
import uuid
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from arthur_common.models.common_schemas import AuthUserRole

from auth.multi_validator import MultiMethodValidator
from schemas.custom_exceptions import BadCredentialsException
from schemas.internal_schemas import User


def _make_request() -> SimpleNamespace:
    return SimpleNamespace(state=SimpleNamespace())


def _run(validator: MultiMethodValidator, request, *, api_key_user):
    """Drive validate_api_multi_auth with a mocked API key client.

    When api_key_user is None we model the production failure path: the
    APIKeyValidatorClient raises BadCredentialsException when no validator
    matches (see api_key_validator_client.py).
    """
    api_key_client = MagicMock()
    if api_key_user is None:
        api_key_client.validate.side_effect = BadCredentialsException()
    else:
        api_key_client.validate.return_value = api_key_user

    return asyncio.run(
        validator.validate_api_multi_auth(
            request=request,
            token="test-token",
            api_key_validator_client=api_key_client,
            db_session=MagicMock(),
            creds=None,
        ),
    )


@pytest.mark.unit_tests
def test_api_key_admin_sets_org_scope_none():
    """Admin API key (org_id=NULL) → request.state.org_scope is None."""
    user = User(
        id="admin-key-id",
        email="",
        roles=[AuthUserRole(name="ORG_ADMIN", description="", composite=True)],
        org_scope=None,
    )
    request = _make_request()
    validator = MultiMethodValidator(api_key_validator_creators=[])

    result = _run(validator, request, api_key_user=user)

    assert result is user
    assert request.state.user_id == "admin-key-id"
    assert request.state.org_scope is None


@pytest.mark.unit_tests
def test_api_key_tenant_sets_org_scope_to_org_id():
    """Tenant API key (org_id=X) → request.state.org_scope = X."""
    org_id = uuid.uuid4()
    user = User(
        id="tenant-key-id",
        email="",
        roles=[AuthUserRole(name="TENANT-USER", description="", composite=True)],
        org_scope=org_id,
    )
    request = _make_request()
    validator = MultiMethodValidator(api_key_validator_creators=[])

    result = _run(validator, request, api_key_user=user)

    assert result is user
    assert request.state.user_id == "tenant-key-id"
    assert request.state.org_scope == org_id


@pytest.mark.unit_tests
def test_token_matching_no_api_key_is_rejected():
    """A token no API key validator accepts → BadCredentialsException, no user on the request."""
    request = _make_request()
    validator = MultiMethodValidator(api_key_validator_creators=[])

    with pytest.raises(BadCredentialsException) as exc_info:
        _run(validator, request, api_key_user=None)

    # GenaiEngineRoute logs this 401 as one line instead of a stack trace
    assert exc_info.value.headers == {"full_stacktrace": "false"}
    assert not hasattr(request.state, "user_id")
    assert not hasattr(request.state, "org_scope")
