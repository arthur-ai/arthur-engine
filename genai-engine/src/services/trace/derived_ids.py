"""Trace and span ids derived from an id the engine already has.

The same text id always gives the same trace id, and the same (id, part) pair always
gives the same span id, so spans recorded at different times for one id land in one
trace without storing the trace id anywhere.
"""

import hashlib

TRACE_ID_LEN_BYTES = 16
SPAN_ID_LEN_BYTES = 8


def derive_trace_id(text_id: str) -> bytes:
    """A 16-byte trace id: the first 16 bytes of the sha256 of the id."""
    return hashlib.sha256(text_id.encode()).digest()[:TRACE_ID_LEN_BYTES]


def derive_span_id(text_id: str, part: str) -> bytes:
    """An 8-byte span id for one named part of the id's trace: the first 8 bytes of
    the sha256 of "part:id"."""
    return hashlib.sha256(f"{part}:{text_id}".encode()).digest()[:SPAN_ID_LEN_BYTES]
