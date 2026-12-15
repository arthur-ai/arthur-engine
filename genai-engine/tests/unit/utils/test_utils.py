import time

import pytest
from arthur_common.models.common_schemas import LLMTokenConsumption

from schemas.custom_exceptions import LLMTokensPerPeriodRateLimitException
from scorer import llm_client


@pytest.mark.parametrize(
    "exceeds",
    [True, False],
)
@pytest.mark.unit_tests
def test_rate_limiter(exceeds: bool):
    limit = 1000
    expiration = 0.1
    rate_limiter = llm_client.LLMTokensPerPeriodRateLimiter(
        rate_limit=limit,
        period_seconds=expiration,
    )
    for i in range(5):
        rate_limiter.add_request(
            LLMTokenConsumption(
                prompt_tokens=limit // 5 + 1 if exceeds else -1,
                completion_tokens=0,
            ),
        )
    if exceeds:
        try:
            rate_limiter.request_allowed()
        except Exception as e:
            assert type(e) == LLMTokensPerPeriodRateLimitException
        # After requests leave the window, it should be available again
        time.sleep(expiration)
        assert rate_limiter.request_allowed()
    else:
        assert rate_limiter.request_allowed()
