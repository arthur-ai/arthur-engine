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
    {"id": 6, "prompt": ""},
    {"id": 7, "prompt": float("nan")},
]

NUMERIC_ROWS = [
    {"id": 1, "prompt": 0},
    {"id": 2, "prompt": 10},
    {"id": 3, "prompt": 7},
]

CASES = [
    (ROWS, DataResultFilterOp.CONTAINS, "FOO", [1, 2]),
    (ROWS, DataResultFilterOp.NOT_CONTAINS, "foo", [3, 4, 6]),
    (ROWS, DataResultFilterOp.CONTAINS, "%", [4]),
    (ROWS, DataResultFilterOp.CONTAINS, ".*", []),
    (ROWS, DataResultFilterOp.EQUALS, "foo", []),
    (NUMERIC_ROWS, DataResultFilterOp.CONTAINS, "0", [1, 2]),
    (NUMERIC_ROWS, DataResultFilterOp.NOT_CONTAINS, "0", [3]),
]


def _filters(op: DataResultFilterOp, value: str) -> list[DataResultFilter]:
    return [DataResultFilter(field_name="prompt", op=op, value=value)]


@pytest.mark.parametrize("rows,op,value,expected_ids", CASES)
def test_contains_on_records(rows, op, value, expected_ids):
    result = apply_filters_to_retrieved_inferences(rows, _filters(op, value))

    assert [row["id"] for row in result] == expected_ids


@pytest.mark.parametrize("rows,op,value,expected_ids", CASES)
def test_contains_on_dataframe(rows, op, value, expected_ids):
    result = apply_filters_to_retrieved_inferences(
        pd.DataFrame(rows),
        _filters(op, value),
    )

    assert list(result["id"]) == expected_ids
