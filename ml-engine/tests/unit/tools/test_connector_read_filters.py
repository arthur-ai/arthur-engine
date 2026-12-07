import pandas as pd
import pytest
from arthur_client.api_bindings import DataResultFilter, DataResultFilterOp

from tools.connector_read_filters import apply_filters_to_retrieved_inferences

ROWS = [
    {"id": 1, "prompt": "Foo bar"},
    {"id": 2, "prompt": "xfoo"},
    {"id": 3, "prompt": "bar"},
    {"id": 4, "prompt": "100% sure"},
    {"id": 5, "prompt": None},
]

CASES = [
    (DataResultFilterOp.CONTAINS, "FOO", [1, 2]),
    (DataResultFilterOp.NOT_CONTAINS, "foo", [3, 4]),
    (DataResultFilterOp.CONTAINS, "%", [4]),
    (DataResultFilterOp.CONTAINS, ".*", []),
    (DataResultFilterOp.EQUALS, "foo", []),
]


def _filters(op: DataResultFilterOp, value: str) -> list[DataResultFilter]:
    return [DataResultFilter(field_name="prompt", op=op, value=value)]


@pytest.mark.parametrize("op,value,expected_ids", CASES)
def test_contains_on_records(op, value, expected_ids):
    result = apply_filters_to_retrieved_inferences(ROWS, _filters(op, value))

    assert [row["id"] for row in result] == expected_ids


@pytest.mark.parametrize("op,value,expected_ids", CASES)
def test_contains_on_dataframe(op, value, expected_ids):
    result = apply_filters_to_retrieved_inferences(
        pd.DataFrame(ROWS),
        _filters(op, value),
    )

    assert list(result["id"]) == expected_ids
