"""Transform execution utilities for dataset transforms.

This module provides functionality to execute transforms against trace spans. It is
the only implementation: the UI preview calls the extraction endpoint and reads the
span ids it returns rather than matching spans itself.
"""

import json
from datetime import datetime
from typing import Any, List, Optional, Protocol, Sequence

from arthur_common.models.common_schemas import VariableTemplateValue
from arthur_common.models.response_schemas import (
    NestedSpanWithMetricsResponse,
    TraceResponse,
)

from schemas.response_schemas import (
    TransformExtractionResponseList,
    TransformVariableSpans,
)
from schemas.transform_schemas import (
    TraceTransformDefinition,
    TraceTransformVariableDefinition,
    TransformSpanSelector,
)
from utils.span_tree import tree_order
from utils.trace import get_nested_value, get_nested_value_wildcard


def stringify_value(value: Any) -> str:
    """Convert value to string: primitives as-is, objects/arrays via JSON.stringify.

    Args:
        value: The value to convert to string

    Returns:
        String representation of the value
    """
    if value is None:
        return ""
    if isinstance(value, (str, int, float, bool)):
        return str(value)

    try:
        return json.dumps(value)
    except Exception:
        return str(value)


def _flatten_spans(
    span: NestedSpanWithMetricsResponse,
) -> List[NestedSpanWithMetricsResponse]:
    """Flatten nested span structure into a flat list.

    Args:
        span: The root span with potential children

    Returns:
        Flat list of all spans in the tree
    """
    result = [span]
    if span.children:
        for child in span.children:
            result.extend(_flatten_spans(child))
    return result


class TransformableSpan(Protocol):
    """A span a transform can read: API responses and DB rows both fit."""

    @property
    def span_id(self) -> str: ...

    @property
    def parent_span_id(self) -> Optional[str]: ...

    @property
    def start_time(self) -> datetime: ...

    @property
    def span_name(self) -> Optional[str]: ...

    @property
    def span_kind(self) -> Optional[str]: ...

    @property
    def raw_data(self) -> Any: ...


def _read_span(span: TransformableSpan, attribute_path: str) -> Any:
    if "*" in attribute_path:
        return get_nested_value_wildcard(span.raw_data, attribute_path)
    return get_nested_value(span.raw_data, attribute_path)


def _read_all_spans(
    spans: Sequence[TransformableSpan],
    attribute_path: str,
) -> tuple[Optional[str], list[str]]:
    """Every matching span's value in the given (tree) order, each headed by its
    span id so a judge can say which call it means, and the ids that had a value.
    The value is None when no span has the attribute."""
    blocks = []
    read_ids = []
    for span in spans:
        value = _read_span(span, attribute_path)
        if value is not None:
            blocks.append(f"[span {span.span_id}]\n{stringify_value(value)}")
            read_ids.append(span.span_id)
    return ("\n\n".join(blocks) if blocks else None), read_ids


def span_matches_variable(
    span: TransformableSpan,
    var_def: TraceTransformVariableDefinition,
) -> bool:
    """A span matches on span_name, span_kind or both, whichever the variable sets."""
    if var_def.span_name is not None and span.span_name != var_def.span_name:
        return False
    if var_def.span_kind is not None and span.span_kind != var_def.span_kind:
        return False
    return True


def flatten_trace_spans(trace: TraceResponse) -> List[NestedSpanWithMetricsResponse]:
    flat_spans: List[NestedSpanWithMetricsResponse] = []
    for span in trace.root_spans:
        flat_spans.extend(_flatten_spans(span))
    return flat_spans


def execute_transform(
    trace: TraceResponse,
    transform_definition: TraceTransformDefinition,
) -> TransformExtractionResponseList:
    """Execute transform on a trace, returns raw extracted values.

    Base extraction function that returns raw variable names and values without
    formatting them into specific structures. See execute_transform_on_spans.

    Args:
        trace: TraceResponse object containing root_spans
        transform_definition: TraceTransformDefinition object containing variables to extract

    Returns:
        TransformExtractionResponseList containing list of variable names and values
    """
    return execute_transform_on_spans(flatten_trace_spans(trace), transform_definition)


def execute_transform_on_spans(
    spans: Sequence[TransformableSpan],
    transform_definition: TraceTransformDefinition,
    current_span_id: Optional[str] = None,
) -> TransformExtractionResponseList:
    """Execute a transform over a trace's spans given as a flat list.

    Spans are put in tree order first (utils.span_tree), the one order every
    span_selector uses: 'first' and 'last' are its two ends, 'all' reads every
    match in it. The response names the spans each value was read from, so the UI
    preview shows the same spans the worker judges. current_span_id is the span a
    span-scope eval is judging, which 'current' variables read.
    """
    ordered_spans = tree_order(spans)

    variables = []
    missing_spans: list[str] = []
    missing_variables = []
    variable_spans = []

    # Iterate through variable definitions
    for var_def in transform_definition.variables:
        variable_name = var_def.variable_name
        attribute_path = var_def.attribute_path
        fallback = var_def.fallback

        matching_spans = [
            span
            for span in ordered_spans
            if span_matches_variable(span, var_def)
            and (
                var_def.span_selector != TransformSpanSelector.CURRENT
                or span.span_id == current_span_id
            )
        ]

        is_missing = False
        read_ids: list[str] = []
        value: Any
        if not matching_spans:
            # No matching span found, use fallback
            if fallback is None:
                described = (
                    "the judged span"
                    if var_def.span_selector == TransformSpanSelector.CURRENT
                    and current_span_id is None
                    else var_def.describe_spans()
                )
                if described not in missing_spans:
                    missing_spans.append(described)
                value = ""
            else:
                value = fallback
        else:
            selector = var_def.span_selector
            if selector == TransformSpanSelector.ALL:
                value, read_ids = _read_all_spans(matching_spans, attribute_path)
            else:
                span = (
                    matching_spans[-1]
                    if selector == TransformSpanSelector.LAST
                    else matching_spans[0]
                )
                value = _read_span(span, attribute_path)
                if value is not None:
                    read_ids = [span.span_id]

            # Use value if found, otherwise use fallback
            if value is None:
                value = fallback if fallback is not None else ""
                if fallback is None:
                    is_missing = True

        if is_missing:
            missing_variables.append(variable_name)

        variables.append(
            VariableTemplateValue(
                name=variable_name,
                value=stringify_value(value),
            ),
        )
        variable_spans.append(
            TransformVariableSpans(variable_name=variable_name, span_ids=read_ids),
        )

    return TransformExtractionResponseList(
        variables=variables,
        missing_variables=missing_variables,
        missing_spans=missing_spans,
        variable_spans=variable_spans,
    )
