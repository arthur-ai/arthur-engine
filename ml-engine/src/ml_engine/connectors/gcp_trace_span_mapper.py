from arthur_common.tools.trace_builder import ProviderSpan
from google.cloud.trace_v1 import TraceSpan

# Labels Cloud Trace predefines for a span that failed
CLOUD_TRACE_ERROR_LABELS = ("/error/message", "/error/name")


def map_cloud_trace_span(trace_id: str, span: TraceSpan) -> ProviderSpan:
    """Maps a Cloud Trace v1 span to a provider span for the shared trace builder.

    Cloud Trace returns span attributes as string labels keyed by their attribute
    names; the trace builder converts and types them. Cloud Trace also adds labels of
    its own, keyed by paths (/http/route, g.co/agent), which are not span attributes;
    they are left out, after the error labels among them set the span's status.
    """
    labels = dict(span.labels)
    is_error = any(label in labels for label in CLOUD_TRACE_ERROR_LABELS)
    attributes = {key: value for key, value in labels.items() if "/" not in key}
    return ProviderSpan(
        trace_id=trace_id,
        span_id=format(span.span_id, "016x"),
        parent_span_id=(
            format(span.parent_span_id, "016x") if span.parent_span_id else None
        ),
        name=span.name or None,
        start_time=span.start_time,
        end_time=span.end_time,
        status_code="Error" if is_error else "Unset",
        attributes=attributes,
    )
