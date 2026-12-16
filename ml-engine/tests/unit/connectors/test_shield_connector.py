import json
import logging
import math
import uuid
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional
from unittest.mock import Mock, patch
from urllib import parse
from uuid import uuid4

import pytest
import urllib3
from arthur_client.api_bindings import (
    AvailableDataset,
    ConnectorFieldDataType,
    ConnectorSpec,
    ConnectorType,
    DataResultFilter,
    DataResultFilterOp,
    DatasetKind,
    DatasetLocator,
    DatasetLocatorField,
)
from arthur_common.models.connectors import ConnectorPaginationOptions
from arthur_common.models.enums import ModelProblemType, TraceViewLevel
from arthur_common.models.request_schemas import NewRuleRequest
from pydantic import ValidationError

from config.config import Config
from connectors.shield_connector import (
    EngineInternalConnector,
    ShieldBaseConnector,
    ShieldConnector,
)
from tools.agentic_filters import SHIELD_SORT_DESC, SHIELD_SORT_FILTER

logger = logging.getLogger("job_logger")

MOCK_SHIELD_HOST = "http://localhost:45678"
MOCK_SHIELD_API_KEY = "1234567890"


class Urllib3Mock:
    def __init__(self):
        self._responses: Dict[tuple[str, str], List[Dict[str, Any]]] = {}
        self._called_urls: List[tuple[str, str]] = []

    def _parse_url(self, url: str) -> tuple[str, Dict[str, List[str]]]:
        """Parse a URL into its base path and query parameters."""
        parsed = parse.urlparse(url)
        query_params = parse.parse_qs(parsed.query)
        base_url = f"{parsed.scheme}://{parsed.netloc}{parsed.path}"
        return base_url, query_params

    def _urls_match(self, url1: str, url2: str) -> bool:
        """Compare two URLs, ignoring query parameter order."""
        base1, params1 = self._parse_url(url1)
        base2, params2 = self._parse_url(url2)

        # Compare base URLs
        if base1 != base2:
            return False

        # Compare query parameters
        if set(params1.keys()) != set(params2.keys()):
            return False

        for key in params1:
            # Sort lists to handle order-independent comparison
            if sorted(params1[key]) != sorted(params2[key]):
                return False

        return True

    def add_response(
        self,
        url: str,
        text: str,
        method: str = "GET",
        status: int = 200,
    ) -> None:
        """Add a mock response for a given URL.

        Args:
            url: The URL to mock
            text: The response text
            method: The HTTP method (default: GET)
            status: The HTTP status code (default: 200)
        """
        key = (url, method.upper())
        if key not in self._responses:
            self._responses[key] = []
        self._responses[key].append({"text": text, "status": status})

    def get_response(self, url: str, method: str) -> Optional[Dict[str, Any]]:
        """Get the mock response for a given URL and method.
        Returns responses in FIFO order."""
        self._called_urls.append((url, method.upper()))

        # Find matching response by comparing URLs and methods
        for (mock_url, mock_method), responses in self._responses.items():
            if self._urls_match(mock_url, url) and mock_method == method.upper():
                if not responses:
                    return None
                return responses.pop(0)

        return None

    def assert_all_responses_called(self) -> None:
        """Assert that all registered responses were called."""
        uncalled = []
        for (mock_url, mock_method), responses in self._responses.items():
            if responses:  # Only check if there are responses left
                uncalled.append(
                    f"{mock_method} {mock_url} ({len(responses)} responses remaining)",
                )

        if uncalled:
            raise AssertionError(f"Uncalled mock responses for: {uncalled}")

    def reset(self) -> None:
        """Reset the mock state."""
        self._responses.clear()
        self._called_urls.clear()


@pytest.fixture
def urllib3_mock(monkeypatch):
    mock = Urllib3Mock()

    def mock_request(self, method, url, **kwargs):
        response = mock.get_response(url, method)
        if response is None:
            raise urllib3.exceptions.HTTPError(
                f"No mock response found for {method} {url}",
            )

        # Create a mock response object that mimics urllib3's HTTPResponse
        class MockResponse:
            def __init__(self, data):
                self._content = data["text"].encode()
                self.status = data["status"]
                self.reason = "OK" if data["status"] == 200 else "Error"
                self.headers = {"content-type": "application/json"}
                self.data = self._content

            def read(self):
                return self._content

            @property
            def raw_data(self):
                return self._content.decode()

        return MockResponse(response)

    # Patch the PoolManager's request method
    monkeypatch.setattr(urllib3.PoolManager, "request", mock_request)
    return mock


def mock_shield_connector_spec(host: str) -> dict[str, Any]:
    return {
        "created_at": datetime.now(timezone.utc),
        "updated_at": datetime.now(timezone.utc),
        "id": str(uuid4()),
        "connector_type": ConnectorType.SHIELD.value,
        "name": "Mock Shield Connector Spec",
        "temporary": False,
        "fields": [
            {
                "key": "endpoint",
                "value": host,
                "is_sensitive": False,
                "d_type": ConnectorFieldDataType.STRING.value,
            },
            {
                "key": "api_key",
                "value": MOCK_SHIELD_API_KEY,
                "is_sensitive": True,
                "d_type": ConnectorFieldDataType.STRING.value,
            },
        ],
        "last_updated_by_user": None,
        "connector_check_result": None,
        "project_id": str(uuid4()),
        "data_plane_id": str(uuid4()),
    }


def mock_engine_internal_connector_spec() -> dict[str, Any]:
    Config.settings.GENAI_ENGINE_INTERNAL_API_KEY = MOCK_SHIELD_API_KEY
    Config.settings.GENAI_ENGINE_INTERNAL_HOST = MOCK_SHIELD_HOST
    Config.settings.GENAI_ENGINE_INTERNAL_INGRESS_HOST = MOCK_SHIELD_HOST
    return {
        "created_at": datetime.now(timezone.utc),
        "updated_at": datetime.now(timezone.utc),
        "id": str(uuid4()),
        "connector_type": ConnectorType.ENGINE_INTERNAL.value,
        "name": "Mock Engine Internal Connector Spec",
        "temporary": False,
        "fields": [],
        "last_updated_by_user": None,
        "connector_check_result": None,
        "project_id": str(uuid4()),
        "data_plane_id": str(uuid4()),
    }


MOCK_SHIELD_TASK_ID = str(uuid4())

MOCK_SHIELD_AVAILABLE_DATASET = {
    "id": str(uuid4()),
    "dataset_locator": DatasetLocator(
        fields=[
            DatasetLocatorField(
                key="task_id",
                value=MOCK_SHIELD_TASK_ID,
            ),
        ],
    ),
    "connector_id": mock_shield_connector_spec(MOCK_SHIELD_HOST)["id"],
    "created_at": datetime.now(timezone.utc),
    "updated_at": datetime.now(timezone.utc),
    "project_id": mock_shield_connector_spec(MOCK_SHIELD_HOST)["project_id"],
    "data_plane_id": mock_shield_connector_spec(MOCK_SHIELD_HOST)["data_plane_id"],
}


def inference_generator(id: str):
    return {
        "id": str(uuid.uuid4()),
        "inference_id": id,
        "result": "Pass",
        "created_at": int(datetime.now(timezone.utc).timestamp()),
        "updated_at": int(datetime.now(timezone.utc).timestamp()),
        "inference_prompt": {
            "id": str(uuid.uuid4()),
            "inference_id": id,
            "result": "Pass",
            "message": "This is the inference prompt",
            "prompt_rule_results": [],
            "created_at": int(datetime.now(timezone.utc).timestamp()),
            "updated_at": int(datetime.now(timezone.utc).timestamp()),
        },
        "inference_response": {
            "message": "This is the inference response",
            "context": "This is the inference context",
            "id": str(uuid.uuid4()),
            "inference_id": id,
            "result": "Pass",
            "response_rule_results": [],
            "created_at": int(datetime.now(timezone.utc).timestamp()),
            "updated_at": int(datetime.now(timezone.utc).timestamp()),
        },
        "inference_feedback": [],
    }


def response_generator(total_infs: int, page: int, page_size: int):
    inferences_left_to_show = total_infs - (page * page_size)
    return {
        "count": total_infs,
        "inferences": [
            inference_generator(str(page * page_size + i))
            for i in range(min(inferences_left_to_show, page_size))
        ],
    }


def mock_shield_data(
    urllib3_mock: Urllib3Mock,
    total_count_inf: int,
    start_time: datetime,
    end_time: datetime,
    page: int | None = None,
    page_size: int = 10,
    limit: int | None = None,
    **params,
):
    """
    This function will mock out the expected shield calls for a given amount of inferences between a start and
    end timestamp.
    If `page` is set, it will only mock the call to that single page.
    """
    if limit is not None:
        # set the exp num pages based on limit
        expect_num_pages = math.ceil(limit / page_size)
    else:
        # If the total number of inferences is a multiple of the page size, we need to mock an extra page that the connector will use to determine when to break the read loop
        expect_num_pages = 1 if total_count_inf % page_size == 0 else 0
        # set the exp num pages based on how many it will take to fetch all
        expect_num_pages += math.ceil(total_count_inf / page_size)

    pages_to_mock = [page] if page is not None else list(range(expect_num_pages))
    base_url = f"{MOCK_SHIELD_HOST}/api/v2/inferences/query?"

    for page_to_mock in pages_to_mock:
        query_params = {
            "include_count": "false",
            "start_time": start_time.strftime("%Y-%m-%dT%H:%M:%S.%f%z"),
            "end_time": end_time.strftime("%Y-%m-%dT%H:%M:%S.%f%z"),
            "page": page_to_mock,
            "page_size": page_size,
            **params,
        }

        urllib3_mock.add_response(
            url=f"{base_url}{parse.urlencode(query_params, doseq=True)}",
            text=json.dumps(
                response_generator(total_count_inf, page_to_mock, page_size),
            ),
            method="GET",
            status=200,
        )


@pytest.mark.parametrize(
    "connector_params,connector_pagination_params,expected_params,expected_total_rows",
    [
        # default case, should read all 5400 inferences for the task in descending order
        (
            {},
            None,
            {
                "page_size": 1500,
                "task_ids": MOCK_SHIELD_TASK_ID,
                SHIELD_SORT_FILTER: SHIELD_SORT_DESC,
            },
            5400,
        ),
        # only set a limit
        (
            {},
            ConnectorPaginationOptions(page_size=75),
            {
                "page_size": 75,
                "limit": 75,
                "task_ids": MOCK_SHIELD_TASK_ID,
                SHIELD_SORT_FILTER: SHIELD_SORT_DESC,
            },
            75,
        ),
        # requesting a specific page, should only fetch default page size as defined by the pagination contract
        (
            {},
            ConnectorPaginationOptions(page=1),
            {
                "page_size": 25,
                "page": 0,
                "task_ids": MOCK_SHIELD_TASK_ID,
                SHIELD_SORT_FILTER: SHIELD_SORT_DESC,
            },
            25,
        ),
        # requesting a specific page & page size, should only fetch page size argument number of inferences
        (
            {},
            ConnectorPaginationOptions(page=2, page_size=50),
            {
                "page": 1,
                "page_size": 50,
                "task_ids": MOCK_SHIELD_TASK_ID,
                SHIELD_SORT_FILTER: SHIELD_SORT_DESC,
            },
            50,
        ),
        # other filters, the mock does not change the response
        # based on the filters, but asserts they make the URL params
        (
            {
                "conversation_id": "some ID",
                "inference_id": "some ID",
                "user_id": "some ID",
                "rule_types": ["KeywordRule", "ModelHallucinationRuleV2"],
                "rule_statuses": ["Pass", "Fail"],
                "prompt_statuses": ["Pass", "Fail"],
                "response_statuses": ["Pass", "Fail"],
                SHIELD_SORT_FILTER: "asc",
            },
            None,
            {
                "conversation_id": "some ID",
                "inference_id": "some ID",
                "user_id": "some ID",
                "rule_types": ["KeywordRule", "ModelHallucinationRuleV2"],
                "rule_statuses": ["Pass", "Fail"],
                "prompt_statuses": ["Pass", "Fail"],
                "response_statuses": ["Pass", "Fail"],
                SHIELD_SORT_FILTER: "asc",
                "page_size": 1500,
                "task_ids": MOCK_SHIELD_TASK_ID,
            },
            5400,
        ),
    ],
)
def test_shield_read_data(
    urllib3_mock: Urllib3Mock,
    connector_params,
    connector_pagination_params,
    expected_params,
    expected_total_rows,
) -> None:
    end_timestamp = datetime.now(timezone.utc)
    start_timestamp = end_timestamp - timedelta(days=30)
    avail_dataset = AvailableDataset.model_validate(MOCK_SHIELD_AVAILABLE_DATASET)
    spec = ConnectorSpec.model_validate(mock_shield_connector_spec(MOCK_SHIELD_HOST))
    conn = ShieldConnector(spec, logger)

    # mock expected responses
    mock_shield_data(
        urllib3_mock,
        5400,
        start_timestamp,
        end_timestamp,
        **expected_params,
    )

    filters = [
        DataResultFilter(field_name=k, op="equals", value=v)
        for k, v in connector_params.items()
    ]
    result = conn.read_with_total_count(
        avail_dataset,
        start_time=start_timestamp,
        end_time=end_timestamp,
        filters=filters,
        pagination_options=connector_pagination_params,
    )
    assert len(result.rows) == expected_total_rows
    # inference queries don't ask the engine for a count
    assert result.total_count is None
    urllib3_mock.assert_all_responses_called()


@pytest.mark.parametrize(
    "host,should_err,expected_url",
    [
        ("://localhost:45678", True, None),  # missing scheme
        ("http://:45678", True, None),  # missing host
        ("http://localhost", False, "http://localhost"),  # missing port - valid
        ("http://localhost:45678", False, "http://localhost:45678"),  # valid url
    ],
)
def test_validate_host(host, should_err, expected_url) -> None:
    spec = ConnectorSpec.model_validate(mock_shield_connector_spec(host))
    if should_err:
        with pytest.raises(ValueError) as exc:
            ShieldConnector(spec, logger)
            assert "Endpoint does not include" in exc.value
    else:
        conn = ShieldConnector(spec, logger)
        assert str(conn._genai_client.configuration.host) == expected_url


@pytest.mark.parametrize(
    "conn",
    [
        ShieldConnector(
            ConnectorSpec.model_validate(mock_shield_connector_spec(MOCK_SHIELD_HOST)),
            logger,
        ),
        EngineInternalConnector(
            ConnectorSpec.model_validate(mock_engine_internal_connector_spec()),
            logger,
        ),
    ],
)
def test_shield_task_and_rule_management(
    conn: ShieldBaseConnector,
    urllib3_mock: Urllib3Mock,
) -> None:
    """Test the task and rule management functionality of the Shield connector."""
    # Mock task creation response
    task_id = str(uuid4())
    task_name = "Test Task"
    urllib3_mock.add_response(
        url=f"{MOCK_SHIELD_HOST}/api/v2/tasks",
        text=json.dumps(
            {
                "id": task_id,
                "name": task_name,
                "created_at": int(datetime.now(timezone.utc).timestamp()),
                "updated_at": int(datetime.now(timezone.utc).timestamp()),
                "rules": [],
                "is_agentic": True,
            },
        ),
        method="POST",
        status=200,
    )

    # Create task
    task = conn.create_task(task_name)
    assert task.id == task_id
    assert task.name == task_name

    # Mock task validation key creation response
    task_validation_key_id = str(uuid4())
    urllib3_mock.add_response(
        url=f"{MOCK_SHIELD_HOST}/auth/api_keys/",
        text=json.dumps(
            {
                "id": task_validation_key_id,
                "key": "ABCDEFG",
                "description": "Task Validation Key",
                "is_active": True,
                "created_at": int(datetime.now(timezone.utc).timestamp()),
                "deactivated_at": None,
                "message": None,
            },
        ),
        method="POST",
        status=200,
    )

    api_key_resp = conn.create_task_validation_key(task.id)
    assert api_key_resp.id == task_validation_key_id

    # Mock task validation key deletion response
    urllib3_mock.add_response(
        url=f"{MOCK_SHIELD_HOST}/auth/api_keys/deactivate/{task_validation_key_id}",
        text=json.dumps(
            {
                "id": task_validation_key_id,
                "key": "ABCDEFG",
                "description": "Task Validation Key",
                "is_active": True,
                "created_at": int(datetime.now(timezone.utc).timestamp()),
                "deactivated_at": int(datetime.now(timezone.utc).timestamp()),
                "message": None,
            },
        ),
        method="DELETE",
        status=204,
    )

    conn.delete_task_validation_key(task_validation_key_id)

    # Mock rule creation responses
    mocked_rules = [
        {
            "id": str(uuid4()),
            "name": "Rule 1",
            "enabled": True,
            "created_at": int(datetime.now(timezone.utc).timestamp()),
            "updated_at": int(datetime.now(timezone.utc).timestamp()),
            "type": "KeywordRule",
            "scope": "task",
            "apply_to_prompt": True,
            "apply_to_response": True,
            "config": {
                "keywords": ["keyword1", "keyword2"],
            },
        },
        {
            "id": str(uuid4()),
            "name": "Rule 2",
            "enabled": True,
            "created_at": int(datetime.now(timezone.utc).timestamp()),
            "updated_at": int(datetime.now(timezone.utc).timestamp()),
            "type": "RegexRule",
            "scope": "task",
            "apply_to_prompt": True,
            "apply_to_response": True,
            "config": {
                "regex_patterns": [".*"],
            },
        },
        {
            "id": str(uuid4()),
            "name": "Rule 3",
            "enabled": True,
            "created_at": int(datetime.now(timezone.utc).timestamp()),
            "updated_at": int(datetime.now(timezone.utc).timestamp()),
            "type": "ToxicityRule",
            "scope": "task",
            "apply_to_prompt": True,
            "apply_to_response": True,
            "config": {
                "threshold": 0.5,
            },
        },
    ]

    mocked_task = {
        "id": str(uuid4()),
        "name": task_name,
        "created_at": int(datetime.now(timezone.utc).timestamp()),
        "updated_at": int(datetime.now(timezone.utc).timestamp()),
        "rules": mocked_rules,
        "is_agentic": True,
    }

    # mock requests to create the rules
    for rule in mocked_rules:
        urllib3_mock.add_response(
            url=f"{MOCK_SHIELD_HOST}/api/v2/tasks/{task_id}/rules",
            text=json.dumps(rule),
            method="POST",
            status=200,
        )

    # Add rules to task
    rules = []
    for rule in mocked_rules:
        # shield's API models use "before" validations which modify the source object, copy
        # before passing into model_validate
        new_rule = NewRuleRequest.model_validate(deepcopy(rule))
        rule_resp = conn.add_rule_to_task(task_id, new_rule)
        rules.append(rule_resp)
        assert rule_resp.name == rule["name"]
        assert rule_resp.enabled is True

    # Mock rule enable/disable responses
    disabled_rule_json = mocked_rules[0]
    disabled_rule_json["enabled"] = False
    urllib3_mock.add_response(
        url=f"{MOCK_SHIELD_HOST}/api/v2/tasks/{task_id}/rules/{rules[0].id}",
        text=json.dumps(mocked_task),
        method="PATCH",
        status=200,
    )

    # Disable first rule
    conn.disable_task_rule(task_id, mocked_rules[0]["id"])

    # re-enable first rule, mock the request
    urllib3_mock.add_response(
        url=f"{MOCK_SHIELD_HOST}/api/v2/tasks/{task_id}/rules/{mocked_rules[0]['id']}",
        text=json.dumps(mocked_task),
        method="PATCH",
        status=200,
    )

    conn.enable_task_rule(task_id, mocked_rules[0]["id"])

    # Mock rule deletion response
    urllib3_mock.add_response(
        url=f"{MOCK_SHIELD_HOST}/api/v2/tasks/{task_id}/rules/{mocked_rules[2]['id']}",
        text="",
        method="DELETE",
        status=204,
    )

    # Delete third rule
    conn.delete_task_rule(task_id, mocked_rules[2]["id"])

    # Mock task deletion response
    urllib3_mock.add_response(
        url=f"{MOCK_SHIELD_HOST}/api/v2/tasks/{task_id}",
        text="",
        method="DELETE",
        status=204,
    )

    # Delete task
    conn.delete_task(task_id)

    # Verify all mocked responses were called
    urllib3_mock.assert_all_responses_called()


def test_agentic_dataset_validation_error_handling(urllib3_mock: Urllib3Mock):
    """Test that agentic dataset validation errors are properly handled."""
    end_timestamp = datetime.now(timezone.utc)
    start_timestamp = end_timestamp - timedelta(days=1)

    agentic_dataset = AvailableDataset.model_validate(
        {
            **MOCK_SHIELD_AVAILABLE_DATASET,
            "model_problem_type": ModelProblemType.AGENTIC_TRACE.value,
            "kind": DatasetKind.TRACES.value,
        },
    )

    spec = ConnectorSpec.model_validate(mock_shield_connector_spec(MOCK_SHIELD_HOST))
    conn = ShieldConnector(spec, logger)

    # Invalid filters (relevance > 1.0)
    filters = [
        DataResultFilter(
            field_name="query_relevance",
            op=DataResultFilterOp.GREATER_THAN,
            value=1.5,  # Invalid: above maximum
        ),
    ]

    with pytest.raises(ValidationError) as exc_info:
        conn.read(
            agentic_dataset,
            start_time=start_timestamp,
            end_time=end_timestamp,
            filters=filters,
        )

    # Check that the ValidationError provides detailed field-level information
    # Note: Validation now happens at TracesApi level, so error message comes from pydantic
    error_str = str(exc_info.value)
    assert "query_relevance_gt" in error_str  # Exact field name should be mentioned
    assert "1.5" in error_str  # Actual failing value should be shown
    # The error message format comes from pydantic validation in TracesApi
    assert (
        "less than or equal to 1" in error_str.lower() or "must be" in error_str.lower()
    )  # Validation constraint


@pytest.mark.parametrize("status", ["ERROR", "ok", "Failed"])
def test_agentic_dataset_invalid_status_code_raises(
    urllib3_mock: Urllib3Mock,
    status: str,
):
    """Test that a status code the engine doesn't accept is rejected before the request."""
    end_timestamp = datetime.now(timezone.utc)
    start_timestamp = end_timestamp - timedelta(days=1)

    agentic_dataset = AvailableDataset.model_validate(
        {
            **MOCK_SHIELD_AVAILABLE_DATASET,
            "model_problem_type": ModelProblemType.AGENTIC_TRACE.value,
            "kind": DatasetKind.TRACES.value,
        },
    )

    spec = ConnectorSpec.model_validate(mock_shield_connector_spec(MOCK_SHIELD_HOST))
    conn = ShieldConnector(spec, logger)

    filters = [
        DataResultFilter(
            field_name="status_code",
            op=DataResultFilterOp.IN,
            value=[status],
        ),
    ]

    with pytest.raises(ValidationError) as exc_info:
        conn.read(
            agentic_dataset,
            start_time=start_timestamp,
            end_time=end_timestamp,
            filters=filters,
        )

    assert "status_code" in str(exc_info.value)


@pytest.mark.parametrize(
    "connector_params,expected_params",
    [
        # Test various agentic filter types get converted correctly
        (
            {
                "query_relevance": (DataResultFilterOp.GREATER_THAN, 0.6),
                "response_relevance": (DataResultFilterOp.LESS_THAN_OR_EQUAL, 0.8),
                "tool_name": (DataResultFilterOp.EQUALS, "calculator"),
            },
            {
                "query_relevance_gt": "0.6",
                "response_relevance_lte": "0.8",
                "tool_name": "calculator",
            },
        ),
        (
            {
                "trace_duration": (DataResultFilterOp.GREATER_THAN_OR_EQUAL, 1500),
                "span_types": (DataResultFilterOp.IN, ["LLM", "CHAIN"]),
            },
            {
                "trace_duration_gte": "1500",
                "span_types": ["LLM", "CHAIN"],
            },
        ),
        (
            {
                "total_token_count": (DataResultFilterOp.GREATER_THAN_OR_EQUAL, 100),
                "prompt_token_count": (DataResultFilterOp.LESS_THAN, "50"),
                "completion_token_count": (DataResultFilterOp.EQUALS, 200.0),
                "span_count": (DataResultFilterOp.LESS_THAN_OR_EQUAL, 5),
            },
            {
                "total_token_count_gte": "100",
                "prompt_token_count_lt": "50",
                "completion_token_count_eq": "200",
                "span_count_lte": "5",
            },
        ),
        (
            {
                "status_code": (DataResultFilterOp.IN, ["Error", "Unset"]),
            },
            {
                "status_code": ["Error", "Unset"],
            },
        ),
        (
            {
                "continuous_eval_run_status": (
                    DataResultFilterOp.IN,
                    ["passed", "failed"],
                ),
            },
            {"continuous_eval_run_status": ["passed", "failed"]},
        ),
        (
            {"continuous_eval_run_status": (DataResultFilterOp.EQUALS, "passed")},
            {"continuous_eval_run_status": ["passed"]},
        ),
    ],
)
def test_agentic_dataset_filter_parameter_mapping(
    urllib3_mock: Urllib3Mock,
    connector_params,
    expected_params,
):
    """Test that agentic filter parameters are correctly mapped in connector calls."""
    end_timestamp = datetime.now(timezone.utc)
    start_timestamp = end_timestamp - timedelta(days=1)

    agentic_dataset = AvailableDataset.model_validate(
        {
            **MOCK_SHIELD_AVAILABLE_DATASET,
            "model_problem_type": ModelProblemType.AGENTIC_TRACE.value,
            "kind": DatasetKind.TRACES.value,
        },
    )

    spec = ConnectorSpec.model_validate(mock_shield_connector_spec(MOCK_SHIELD_HOST))
    conn = ShieldConnector(spec, logger)

    # Build base parameters for the list traces metadata API
    base_params = {
        "task_ids": MOCK_SHIELD_TASK_ID,
        "include_spans": "true",
        "start_time": start_timestamp.strftime("%Y-%m-%dT%H:%M:%S.%f%z"),
        "end_time": end_timestamp.strftime("%Y-%m-%dT%H:%M:%S.%f%z"),
        "page": "0",
        "page_size": "1500",
        "sort": "desc",
        "include_experiment_traces": "true",
    }

    # Add expected parameters
    all_params = {**base_params, **expected_params}
    expected_url = f"{MOCK_SHIELD_HOST}/api/v1/traces?" + parse.urlencode(
        all_params,
        doseq=True,
    )

    urllib3_mock.add_response(
        url=expected_url,
        text=json.dumps({"count": 0, "traces": []}),
        method="GET",
        status=200,
    )

    # Convert connector_params to filters
    filters = [
        DataResultFilter(field_name=field, op=op, value=value)
        for field, (op, value) in connector_params.items()
    ]

    # This should successfully make the call with correct parameter conversion
    conn.read(
        agentic_dataset,
        start_time=start_timestamp,
        end_time=end_timestamp,
        filters=filters,
    )

    # Verify the correct URL was called
    urllib3_mock.assert_all_responses_called()


def test_agentic_read_reports_engine_trace_count(urllib3_mock: Urllib3Mock) -> None:
    end_timestamp = datetime.now(timezone.utc)
    start_timestamp = end_timestamp - timedelta(days=1)
    agentic_dataset = AvailableDataset.model_validate(
        {
            **MOCK_SHIELD_AVAILABLE_DATASET,
            "model_problem_type": ModelProblemType.AGENTIC_TRACE.value,
            "kind": DatasetKind.TRACES.value,
        },
    )
    spec = ConnectorSpec.model_validate(mock_shield_connector_spec(MOCK_SHIELD_HOST))
    conn = ShieldConnector(spec, logger)

    page_size = 25
    traces = [
        {
            "trace_id": str(uuid4()),
            "task_id": MOCK_SHIELD_TASK_ID,
            "start_time": start_timestamp.isoformat(),
            "end_time": end_timestamp.isoformat(),
            "span_count": 1,
            "duration_ms": 10.0,
            "created_at": start_timestamp.isoformat(),
            "updated_at": end_timestamp.isoformat(),
        }
        for _ in range(page_size)
    ]
    params = {
        "task_ids": MOCK_SHIELD_TASK_ID,
        "include_spans": "true",
        "start_time": start_timestamp.strftime("%Y-%m-%dT%H:%M:%S.%f%z"),
        "end_time": end_timestamp.strftime("%Y-%m-%dT%H:%M:%S.%f%z"),
        "page": "1",
        "page_size": str(page_size),
        "sort": "desc",
        "include_experiment_traces": "true",
    }
    urllib3_mock.add_response(
        url=f"{MOCK_SHIELD_HOST}/api/v1/traces?" + parse.urlencode(params, doseq=True),
        text=json.dumps({"count": 137, "traces": traces}),
        method="GET",
        status=200,
    )

    result = conn.read_with_total_count(
        agentic_dataset,
        start_time=start_timestamp,
        end_time=end_timestamp,
        pagination_options=ConnectorPaginationOptions(page=2, page_size=page_size),
    )

    assert len(result.rows) == page_size
    assert result.total_count == 137
    urllib3_mock.assert_all_responses_called()


def test_shield_connector_respects_max_page_size(urllib3_mock: Urllib3Mock) -> None:
    """Connector must use GENAI_ENGINE_MAX_PAGE_SIZE from config when no pagination options given."""
    end_timestamp = datetime.now(timezone.utc)
    start_timestamp = end_timestamp - timedelta(days=7)
    avail_dataset = AvailableDataset.model_validate(MOCK_SHIELD_AVAILABLE_DATASET)
    spec = ConnectorSpec.model_validate(mock_shield_connector_spec(MOCK_SHIELD_HOST))
    conn = ShieldConnector(spec, logger)

    custom_page_size = 500
    total_inferences = 1000

    mock_shield_data(
        urllib3_mock,
        total_inferences,
        start_timestamp,
        end_timestamp,
        page_size=custom_page_size,
        task_ids=MOCK_SHIELD_TASK_ID,
        **{SHIELD_SORT_FILTER: SHIELD_SORT_DESC},
    )

    with patch.object(
        Config,
        "genai_engine_max_page_size",
        return_value=custom_page_size,
    ):
        rows = conn.read(
            avail_dataset,
            start_time=start_timestamp,
            end_time=end_timestamp,
        )

    assert len(rows) == total_inferences
    urllib3_mock.assert_all_responses_called()


def test_shield_read_raises_for_static_dataset():
    """Shield connector must raise ValueError when dataset.is_static is True."""
    spec = ConnectorSpec.model_validate(mock_shield_connector_spec(MOCK_SHIELD_HOST))
    conn = ShieldConnector(spec, logger)

    static_dataset = AvailableDataset.model_validate(
        {**MOCK_SHIELD_AVAILABLE_DATASET, "is_static": True},
    )
    start = datetime(2024, 1, 1, tzinfo=timezone.utc)
    end = datetime(2024, 1, 2, tzinfo=timezone.utc)

    with pytest.raises(
        ValueError,
        match="Static datasets are not supported by the Shield connector",
    ):
        conn.read(static_dataset, start_time=start, end_time=end)


def mock_health(build_version: str) -> Mock:
    body = json.dumps({"message": "ok", "build_version": build_version}).encode()
    return Mock(status=200, response=Mock(data=body))


def mock_task(name: str) -> Mock:
    task = Mock()
    task.id = str(uuid4())
    task.name = name
    return task


def mock_trace_overview(task_id: str, trace_count: int, last_active: datetime) -> Mock:
    task_overview = Mock(trace_count=trace_count, last_active=last_active)
    task_overview.task_id = task_id
    return Mock(overviews=[task_overview])


def mock_inference_overview(
    task_id: str,
    inference_count: int,
    last_inference_at: datetime | None,
) -> Mock:
    task_overview = Mock(
        inference_count=inference_count,
        last_inference_at=last_inference_at,
    )
    task_overview.task_id = task_id
    return Mock(overviews=[task_overview])


def mock_inferences(count: int, latest: datetime | None = None) -> Mock:
    inferences = [Mock(created_at=int(latest.timestamp() * 1000))] if latest else []
    return Mock(count=count, inferences=inferences)


def test_list_datasets_emits_both_datasets_per_task():
    """Post-consolidation every task exposes a trace/evals dataset
    AND a guardrails dataset, regardless of the deprecated is_agentic flag.
    Both carry the task's trace count, inference count and latest activity."""

    spec = ConnectorSpec.model_validate(mock_shield_connector_spec(MOCK_SHIELD_HOST))
    conn = ShieldConnector(spec, logger)

    task = mock_task("my task")
    latest_trace_end = datetime(2026, 10, 1, 12, 0)
    latest_inference_created = datetime(2026, 10, 2, 8, 30, tzinfo=timezone.utc)

    with (
        patch.object(conn, "_tasks_client") as tasks_client,
        patch.object(conn, "_stats_traces_client") as traces_client,
        patch.object(conn, "_stats_inferences_client") as inferences_client,
        patch.object(
            conn._stats_genai_client,
            "call_api",
            return_value=mock_health("2.1.1075"),
        ),
    ):
        tasks_client.search_tasks_api_v2_tasks_search_post.return_value = Mock(
            tasks=[task],
        )
        overview_call = traces_client.get_traces_overview_api_v1_traces_overview_post
        overview_call.return_value = mock_trace_overview(task.id, 7, latest_trace_end)
        inferences_call = (
            inferences_client.get_inferences_overview_api_v2_inferences_overview_post
        )
        inferences_call.return_value = mock_inference_overview(
            task.id,
            3,
            latest_inference_created,
        )
        result = conn.list_datasets()

    available = result.available_datasets
    assert len(available) == 2
    assert {(d.name, d.kind) for d in available} == {
        ("my task - traces", DatasetKind.TRACES),
        ("my task - guardrails", DatasetKind.GUARDRAILS),
    }
    for dataset in available:
        assert dataset.dataset_locator.fields[0].value == task.id

    for dataset in available:
        assert dataset.trace_count == 7
        assert dataset.inference_count == 3
        # the inference is newer than the trace
        assert dataset.last_activity_at == latest_inference_created

    # one overview request each covers the page's traces and inferences
    for stats_call in (overview_call, inferences_call):
        stats_call.assert_called_once()
        assert stats_call.call_args.args[0].task_ids == [task.id]
    inferences_client.query_inferences_api_v2_inferences_query_get.assert_not_called()
    # a stalled stats request must not hang the listing
    for stats_call in (overview_call, inferences_call):
        assert stats_call.call_args.kwargs["_request_timeout"] is not None


@pytest.mark.parametrize(
    "health",
    [
        mock_health("2.1.1074"),
        Mock(status=404, response=Mock(data=b"")),
        Mock(status=200, response=Mock(data=b"{}")),
    ],
    ids=["older engine", "no health endpoint", "no build version"],
)
def test_list_datasets_queries_inference_stats_per_task_without_overview(
    health: Mock,
):
    """Engines older than /inferences/overview, or whose version can't be read, get one
    inference query per task. The version is checked once per connector."""

    spec = ConnectorSpec.model_validate(mock_shield_connector_spec(MOCK_SHIELD_HOST))
    conn = ShieldConnector(spec, logger)

    tasks = [mock_task(f"task {i}") for i in range(2)]
    latest_inference_created = datetime(2026, 10, 2, 8, 30, tzinfo=timezone.utc)

    with (
        patch.object(conn, "_tasks_client") as tasks_client,
        patch.object(conn, "_stats_traces_client") as traces_client,
        patch.object(conn, "_stats_inferences_client") as inferences_client,
        patch.object(
            conn._stats_genai_client,
            "call_api",
            return_value=health,
        ) as health_call,
    ):
        tasks_client.search_tasks_api_v2_tasks_search_post.return_value = Mock(
            tasks=tasks,
        )
        traces_client.get_traces_overview_api_v1_traces_overview_post.return_value = (
            Mock(overviews=[])
        )
        per_task_call = inferences_client.query_inferences_api_v2_inferences_query_get
        per_task_call.return_value = mock_inferences(3, latest_inference_created)
        result = conn.list_datasets()
        conn.list_datasets()

    for dataset in result.available_datasets:
        assert dataset.inference_count == 3
        assert dataset.last_activity_at == latest_inference_created
    assert {
        tuple(call.kwargs["task_ids"]) for call in per_task_call.call_args_list
    } == {(task.id,) for task in tasks}
    for call in per_task_call.call_args_list:
        assert call.kwargs["page_size"] == 1
        assert call.kwargs["_request_timeout"] is not None
    inferences_client.get_inferences_overview_api_v2_inferences_overview_post.assert_not_called()
    health_call.assert_called_once()
    assert health_call.call_args.args[1] == f"{MOCK_SHIELD_HOST}/health"


def test_list_datasets_stats_client_does_not_retry():
    spec = ConnectorSpec.model_validate(mock_shield_connector_spec(MOCK_SHIELD_HOST))
    conn = ShieldConnector(spec, logger)

    assert conn._stats_genai_client.configuration.retries == 0
    assert conn._stats_traces_client.api_client is conn._stats_genai_client
    assert conn._stats_inferences_client.api_client is conn._stats_genai_client


def test_list_datasets_leaves_record_stats_empty_on_failure():
    """Tasks whose stats can't be fetched still list, with the stats that could be fetched,
    and the failures are logged as one warning rather than one per task."""

    spec = ConnectorSpec.model_validate(mock_shield_connector_spec(MOCK_SHIELD_HOST))
    conn = ShieldConnector(spec, logger)

    tasks = [mock_task(f"task {i}") for i in range(3)]

    with (
        patch.object(conn, "_tasks_client") as tasks_client,
        patch.object(conn, "_stats_traces_client") as traces_client,
        patch.object(conn, "_stats_inferences_client") as inferences_client,
        patch.object(
            conn._stats_genai_client,
            "call_api",
            return_value=mock_health("2.1.1075"),
        ),
        patch.object(conn, "logger") as conn_logger,
    ):
        tasks_client.search_tasks_api_v2_tasks_search_post.return_value = Mock(
            tasks=tasks,
        )
        traces_client.get_traces_overview_api_v1_traces_overview_post.side_effect = (
            RuntimeError("engine unavailable")
        )
        inferences_client.get_inferences_overview_api_v2_inferences_overview_post.side_effect = lambda request, **_: Mock(
            overviews=[
                Mock(task_id=task_id, inference_count=0, last_inference_at=None)
                for task_id in request.task_ids
            ],
        )
        result = conn.list_datasets()

    assert len(result.available_datasets) == 6
    for dataset in result.available_datasets:
        assert dataset.trace_count is None
        assert dataset.inference_count == 0
        assert dataset.last_activity_at is None
    conn_logger.warning.assert_called_once()


def test_list_datasets_skips_stats_once_budget_is_spent():
    """Stats are best-effort: past the budget the listing finishes without them."""

    spec = ConnectorSpec.model_validate(mock_shield_connector_spec(MOCK_SHIELD_HOST))
    conn = ShieldConnector(spec, logger)

    task = mock_task("my task")

    with (
        patch("connectors.shield_connector.TASK_STATS_BUDGET_SECONDS", 0),
        patch.object(conn, "_tasks_client") as tasks_client,
        patch.object(conn, "_stats_traces_client") as traces_client,
        patch.object(conn, "_stats_inferences_client") as inferences_client,
        patch.object(conn, "logger") as conn_logger,
    ):
        tasks_client.search_tasks_api_v2_tasks_search_post.return_value = Mock(
            tasks=[task],
        )
        result = conn.list_datasets()

    assert len(result.available_datasets) == 2
    for dataset in result.available_datasets:
        assert dataset.trace_count is None
        assert dataset.inference_count is None
        assert dataset.last_activity_at is None
    traces_client.get_traces_overview_api_v1_traces_overview_post.assert_not_called()
    inferences_client.get_inferences_overview_api_v2_inferences_overview_post.assert_not_called()
    inferences_client.query_inferences_api_v2_inferences_query_get.assert_not_called()
    conn_logger.warning.assert_called_once()


def _trace_level_dataset(kind: str = DatasetKind.TRACES.value) -> AvailableDataset:
    return AvailableDataset.model_validate(
        {**MOCK_SHIELD_AVAILABLE_DATASET, "kind": kind},
    )


def _level_window() -> tuple[datetime, datetime, dict[str, str]]:
    end_timestamp = datetime.now(timezone.utc)
    start_timestamp = end_timestamp - timedelta(days=1)
    window = {
        "task_ids": MOCK_SHIELD_TASK_ID,
        "start_time": start_timestamp.strftime("%Y-%m-%dT%H:%M:%S.%f%z"),
        "end_time": end_timestamp.strftime("%Y-%m-%dT%H:%M:%S.%f%z"),
        "sort": "desc",
    }
    return start_timestamp, end_timestamp, window


def _span_row(start: datetime, end: datetime) -> dict[str, Any]:
    return {
        "id": str(uuid4()),
        "trace_id": uuid4().hex,
        "span_id": uuid4().hex[:16],
        "span_kind": "LLM",
        "span_name": "claude/claude-opus-5-5",
        "start_time": start.isoformat(),
        "end_time": end.isoformat(),
        "duration_ms": 10.0,
        "task_id": MOCK_SHIELD_TASK_ID,
        "status_code": "Unset",
        "created_at": start.isoformat(),
        "updated_at": end.isoformat(),
    }


def _session_row(start: datetime, end: datetime) -> dict[str, Any]:
    return {
        "session_id": "sess-01",
        "task_id": MOCK_SHIELD_TASK_ID,
        "user_id": "user-a",
        "trace_ids": ["t1", "t2"],
        "trace_count": 2,
        "span_count": 4,
        "earliest_start_time": start.isoformat(),
        "latest_end_time": end.isoformat(),
        "duration_ms": 10.0,
    }


def _user_row(start: datetime, end: datetime) -> dict[str, Any]:
    return {
        "user_id": "user-a",
        "task_id": MOCK_SHIELD_TASK_ID,
        "session_ids": ["sess-01"],
        "session_count": 1,
        "trace_ids": ["t1"],
        "trace_count": 1,
        "span_count": 2,
        "earliest_start_time": start.isoformat(),
        "latest_end_time": end.isoformat(),
    }


@pytest.mark.parametrize(
    ("level", "path", "key", "row_factory", "filters", "filter_params"),
    [
        (
            TraceViewLevel.SPAN,
            "/api/v1/traces/spans",
            "spans",
            _span_row,
            [
                DataResultFilter(
                    field_name="span_types",
                    op=DataResultFilterOp.EQUALS,
                    value="LLM",
                ),
            ],
            {"span_types": "LLM", "include_experiment_traces": "true"},
        ),
        (
            TraceViewLevel.SESSION,
            "/api/v1/traces/sessions",
            "sessions",
            _session_row,
            [
                DataResultFilter(
                    field_name="user_ids",
                    op=DataResultFilterOp.IN,
                    value=["user-a"],
                ),
            ],
            {"user_ids": "user-a", "include_experiment_sessions": "true"},
        ),
        (
            TraceViewLevel.USER,
            "/api/v1/traces/users",
            "users",
            _user_row,
            [],
            {"include_experiment_traces": "true"},
        ),
    ],
)
def test_level_read_calls_level_endpoint(
    urllib3_mock: Urllib3Mock,
    level: TraceViewLevel,
    path: str,
    key: str,
    row_factory: Any,
    filters: list[DataResultFilter],
    filter_params: dict[str, str],
) -> None:
    start_timestamp, end_timestamp, window = _level_window()
    conn = ShieldConnector(
        ConnectorSpec.model_validate(mock_shield_connector_spec(MOCK_SHIELD_HOST)),
        logger,
    )
    rows = [row_factory(start_timestamp, end_timestamp) for _ in range(3)]
    params = {**window, "page": "0", "page_size": "25", **filter_params}
    urllib3_mock.add_response(
        url=f"{MOCK_SHIELD_HOST}{path}?" + parse.urlencode(params, doseq=True),
        text=json.dumps({"count": 42, key: rows}),
    )

    result = conn.read_with_total_count(
        _trace_level_dataset(),
        start_time=start_timestamp,
        end_time=end_timestamp,
        filters=filters,
        pagination_options=ConnectorPaginationOptions(page=1, page_size=25),
        level=level,
    )

    assert result.rows == rows
    assert result.total_count == 42
    urllib3_mock.assert_all_responses_called()


def test_level_read_empty_page_reports_zero_count(urllib3_mock: Urllib3Mock) -> None:
    start_timestamp, end_timestamp, window = _level_window()
    conn = ShieldConnector(
        ConnectorSpec.model_validate(mock_shield_connector_spec(MOCK_SHIELD_HOST)),
        logger,
    )
    params = {
        **window,
        "page": "0",
        "page_size": "25",
        "include_experiment_traces": "true",
    }
    urllib3_mock.add_response(
        url=f"{MOCK_SHIELD_HOST}/api/v1/traces/spans?"
        + parse.urlencode(params, doseq=True),
        text=json.dumps({"count": 0, "spans": []}),
    )

    result = conn.read_with_total_count(
        _trace_level_dataset(),
        start_time=start_timestamp,
        end_time=end_timestamp,
        pagination_options=ConnectorPaginationOptions(page=1, page_size=25),
        level=TraceViewLevel.SPAN,
    )

    assert result.rows == []
    assert result.total_count == 0
    urllib3_mock.assert_all_responses_called()


def test_level_read_without_pagination_stops_on_short_page(
    urllib3_mock: Urllib3Mock,
) -> None:
    start_timestamp, end_timestamp, window = _level_window()
    conn = ShieldConnector(
        ConnectorSpec.model_validate(mock_shield_connector_spec(MOCK_SHIELD_HOST)),
        logger,
    )
    first = [_session_row(start_timestamp, end_timestamp) for _ in range(2)]
    second = [_session_row(start_timestamp, end_timestamp)]
    for page, rows in (("0", first), ("1", second)):
        params = {
            **window,
            "page": page,
            "page_size": "2",
            "include_experiment_sessions": "true",
        }
        urllib3_mock.add_response(
            url=f"{MOCK_SHIELD_HOST}/api/v1/traces/sessions?"
            + parse.urlencode(params, doseq=True),
            text=json.dumps({"count": 3, "sessions": rows}),
        )

    with patch.object(Config, "genai_engine_max_page_size", return_value=2):
        result = conn.read_with_total_count(
            _trace_level_dataset(),
            start_time=start_timestamp,
            end_time=end_timestamp,
            level=TraceViewLevel.SESSION,
        )

    assert result.rows == first + second
    assert result.total_count == 3
    urllib3_mock.assert_all_responses_called()


def test_level_read_without_pagination_continues_past_short_page(
    urllib3_mock: Urllib3Mock,
) -> None:
    """The engine drops unconvertible spans after paging, so a short or empty page is not the last."""
    start_timestamp, end_timestamp, window = _level_window()
    conn = ShieldConnector(
        ConnectorSpec.model_validate(mock_shield_connector_spec(MOCK_SHIELD_HOST)),
        logger,
    )
    first = [_span_row(start_timestamp, end_timestamp)]
    third = [_span_row(start_timestamp, end_timestamp)]
    # every span on page 1 was dropped
    for page, rows in (("0", first), ("1", []), ("2", third)):
        params = {
            **window,
            "page": page,
            "page_size": "2",
            "include_experiment_traces": "true",
        }
        urllib3_mock.add_response(
            url=f"{MOCK_SHIELD_HOST}/api/v1/traces/spans?"
            + parse.urlencode(params, doseq=True),
            text=json.dumps({"count": 5, "spans": rows}),
        )

    with patch.object(Config, "genai_engine_max_page_size", return_value=2):
        result = conn.read_with_total_count(
            _trace_level_dataset(),
            start_time=start_timestamp,
            end_time=end_timestamp,
            level=TraceViewLevel.SPAN,
        )

    assert result.rows == first + third
    assert result.total_count == 5
    urllib3_mock.assert_all_responses_called()


def test_level_read_rejects_unsupported_filter(urllib3_mock: Urllib3Mock) -> None:
    start_timestamp, end_timestamp, _ = _level_window()
    conn = ShieldConnector(
        ConnectorSpec.model_validate(mock_shield_connector_spec(MOCK_SHIELD_HOST)),
        logger,
    )

    with pytest.raises(ValueError, match="not supported for session level"):
        conn.read_with_total_count(
            _trace_level_dataset(),
            start_time=start_timestamp,
            end_time=end_timestamp,
            filters=[
                DataResultFilter(
                    field_name="span_types",
                    op=DataResultFilterOp.EQUALS,
                    value="LLM",
                ),
            ],
            level=TraceViewLevel.SESSION,
        )
    assert urllib3_mock._called_urls == []


def test_level_read_rejects_invalid_sort(urllib3_mock: Urllib3Mock) -> None:
    """The client validates sort against the engine's enum, as on the trace path."""
    start_timestamp, end_timestamp, _ = _level_window()
    conn = ShieldConnector(
        ConnectorSpec.model_validate(mock_shield_connector_spec(MOCK_SHIELD_HOST)),
        logger,
    )

    with pytest.raises(ValidationError, match="sort"):
        conn.read_with_total_count(
            _trace_level_dataset(),
            start_time=start_timestamp,
            end_time=end_timestamp,
            filters=[
                DataResultFilter(
                    field_name="sort",
                    op=DataResultFilterOp.EQUALS,
                    value="sideways",
                ),
            ],
            level=TraceViewLevel.USER,
        )
    assert urllib3_mock._called_urls == []


def test_level_read_on_guardrails_dataset_raises(urllib3_mock: Urllib3Mock) -> None:
    start_timestamp, end_timestamp, _ = _level_window()
    conn = ShieldConnector(
        ConnectorSpec.model_validate(mock_shield_connector_spec(MOCK_SHIELD_HOST)),
        logger,
    )

    with pytest.raises(ValueError, match="traces dataset"):
        conn.read_with_total_count(
            _trace_level_dataset(DatasetKind.GUARDRAILS.value),
            start_time=start_timestamp,
            end_time=end_timestamp,
            level=TraceViewLevel.USER,
        )
    assert urllib3_mock._called_urls == []
