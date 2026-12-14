import math
from typing import Any, Iterable

from arthur_client.api_bindings import DataResultFilter, DataResultFilterOp


def _contains(field_value: Any, value: Any) -> bool:
    return str(value).lower() in str(field_value).lower()


def _is_missing(value: Any) -> bool:
    # CSV files are read through pandas, so their empty cells arrive as NaN.
    return value is None or (isinstance(value, float) and math.isnan(value))


def _value_to_iterable(value: Any) -> Iterable[Any]:
    return value if isinstance(value, Iterable) else [value]


def _apply_dict_filter(data: dict[str, Any], data_filter: DataResultFilter) -> bool:
    """A missing value never matches, whatever the operator; 0, False and an empty
    string are matched like any other value, as the SQL connectors do."""
    value = data.get(data_filter.field_name, None)

    if _is_missing(value):
        return False

    match data_filter.op:
        case DataResultFilterOp.GREATER_THAN:
            return bool(value > data_filter.value)
        case DataResultFilterOp.LESS_THAN:
            return bool(value < data_filter.value)
        case DataResultFilterOp.EQUALS:
            return bool(value == data_filter.value)
        case DataResultFilterOp.NOT_EQUALS:
            return bool(value != data_filter.value)
        case DataResultFilterOp.GREATER_THAN_OR_EQUAL:
            return bool(value >= data_filter.value)
        case DataResultFilterOp.LESS_THAN_OR_EQUAL:
            return bool(value <= data_filter.value)
        case DataResultFilterOp.IN:
            iterable_value = _value_to_iterable(data_filter.value)
            return bool(value in iterable_value)
        case DataResultFilterOp.NOT_IN:
            iterable_value = _value_to_iterable(data_filter.value)
            return bool(value not in iterable_value)
        case DataResultFilterOp.CONTAINS:
            return _contains(value, data_filter.value)
        case DataResultFilterOp.NOT_CONTAINS:
            return not _contains(value, data_filter.value)

    return False


def apply_filters_to_retrieved_inferences(
    inferences: list[dict[str, Any]],
    filters: list[DataResultFilter] | None,
) -> list[dict[str, Any]]:
    """Apply dataset filters to retrieved inferences"""
    if not filters:
        return inferences

    return [
        item
        for item in inferences
        if all(_apply_dict_filter(item, data_filter) for data_filter in filters)
    ]
