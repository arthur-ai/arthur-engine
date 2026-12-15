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

NULLABLE_NUMERIC_ROWS = [
    {"id": 1, "prompt": 0},
    {"id": 2, "prompt": 5},
    {"id": 3, "prompt": None},
    {"id": 4, "prompt": float("nan")},
    {"id": 5},
]

NULLABLE_STRING_ROWS = [
    {"id": 1, "prompt": ""},
    {"id": 2, "prompt": "x"},
    {"id": 3, "prompt": "y"},
    {"id": 4, "prompt": None},
    {"id": 5, "prompt": float("nan")},
]

NULLABLE_BOOL_ROWS = [
    {"id": 1, "prompt": False},
    {"id": 2, "prompt": True},
    {"id": 3, "prompt": None},
]

CASES = [
    (ROWS, DataResultFilterOp.CONTAINS, "FOO", [1, 2]),
    (ROWS, DataResultFilterOp.NOT_CONTAINS, "foo", [3, 4, 6]),
    (ROWS, DataResultFilterOp.CONTAINS, "%", [4]),
    (ROWS, DataResultFilterOp.CONTAINS, ".*", []),
    (ROWS, DataResultFilterOp.EQUALS, "foo", []),
    (NUMERIC_ROWS, DataResultFilterOp.CONTAINS, "0", [1, 2]),
    (NUMERIC_ROWS, DataResultFilterOp.NOT_CONTAINS, "0", [3]),
    (NULLABLE_NUMERIC_ROWS, DataResultFilterOp.EQUALS, 0, [1]),
    (NULLABLE_NUMERIC_ROWS, DataResultFilterOp.LESS_THAN, 1, [1]),
    (NULLABLE_NUMERIC_ROWS, DataResultFilterOp.LESS_THAN_OR_EQUAL, 0, [1]),
    (NULLABLE_NUMERIC_ROWS, DataResultFilterOp.GREATER_THAN_OR_EQUAL, 0, [1, 2]),
    (NULLABLE_NUMERIC_ROWS, DataResultFilterOp.NOT_EQUALS, 5, [1]),
    (NULLABLE_NUMERIC_ROWS, DataResultFilterOp.IN, [0, 5], [1, 2]),
    (NULLABLE_NUMERIC_ROWS, DataResultFilterOp.NOT_IN, [5], [1]),
    (NULLABLE_STRING_ROWS, DataResultFilterOp.EQUALS, "", [1]),
    (NULLABLE_STRING_ROWS, DataResultFilterOp.NOT_EQUALS, "x", [1, 3]),
    (NULLABLE_BOOL_ROWS, DataResultFilterOp.EQUALS, False, [1]),
    (NULLABLE_BOOL_ROWS, DataResultFilterOp.NOT_EQUALS, True, [1]),
]


def _filters(op: DataResultFilterOp, value: object) -> list[DataResultFilter]:
    return [DataResultFilter(field_name="prompt", op=op, value=value)]


@pytest.mark.parametrize("rows,op,value,expected_ids", CASES)
def test_filters_on_records(rows, op, value, expected_ids):
    result = apply_filters_to_retrieved_inferences(rows, _filters(op, value))

    assert [row["id"] for row in result] == expected_ids


def test_multiple_filters_must_all_match():
    rows = [
        {"id": 1, "a": 0, "b": 1},
        {"id": 2, "a": 5, "b": 2},
        {"id": 3, "a": 5, "b": 0},
    ]
    filters = [
        DataResultFilter(field_name="a", op=DataResultFilterOp.GREATER_THAN, value=1),
        DataResultFilter(field_name="b", op=DataResultFilterOp.LESS_THAN, value=2),
    ]

    result = apply_filters_to_retrieved_inferences(rows, filters)

    assert [row["id"] for row in result] == [3]
