"""Tools that read Arthur's catalog of checks (`catalog.checks`): the list, one line
per check, and one check at length. With the trace tools they make the set a model
investigates an application's traces with, to say which checks it needs."""

from typing import Sequence, cast

from arthur_common.models.llm_model_providers import LLMTool
from pydantic import BaseModel, Field

from catalog.checks import CATALOG, CHECKS, catalog_text
from clients.trace_providers import TraceSource
from services.internal_agent.internal_tools import (
    RESULT_CHARS,
    InternalTool,
    InternalToolFailed,
)
from services.trace_tools.trace_tools import TraceToolSet


class CatalogList(BaseModel):
    pass


class CatalogRead(BaseModel):
    key: str = Field(
        default="",
        description="The check's key, as catalog_list gives it, for example "
        "eval.groundedness.",
    )


def catalog_list(given: CatalogList) -> str:
    return catalog_text()


def catalog_read(given: CatalogRead) -> str:
    check = CHECKS.get(given.key.strip())
    if check is None:
        raise InternalToolFailed(
            f"No check has the key {given.key.strip() or '(empty)'}. The keys are: "
            + ", ".join(c.key for c in CATALOG)
            + ".",
        )
    lines = [
        f"{check.key} ({check.label}): {check.summary}",
        check.description,
    ]
    if check.needs_input:
        lines.append(
            "It is not yours to decide: the analysis reports it as needing the "
            "organization's input.",
        )
    return "\n".join(lines)


def catalog_tools() -> list[InternalTool]:
    return [
        InternalTool(
            name="catalog_list",
            description=(
                "The checks Arthur offers that you decide, one line each: its key and "
                "what it flags or scores. The same list is in the first message."
            ),
            arguments=CatalogList,
            run=catalog_list,
        ),
        InternalTool(
            name="catalog_read",
            description=(
                "One check at length: what it reads in a trace, where it runs, and "
                "what kind of application it matters for. Use it when a decision "
                "turns on what a check needs."
            ),
            arguments=CatalogRead,
            run=catalog_read,
        ),
    ]


def trace_and_catalog_tool_set(
    source: TraceSource,
    result_chars: int = RESULT_CHARS,
    more: Sequence[InternalTool] = (),
) -> TraceToolSet:
    """The trace tools on `source` and the catalog tools, then any `more`, as one
    set."""
    return TraceToolSet(source, result_chars, more=[*catalog_tools(), *more])


def trace_and_catalog_definitions() -> list[LLMTool]:
    """The set's definitions as a model request carries them, with no trace source:
    a definition never reads the source, so the set is made on none."""
    return trace_and_catalog_tool_set(cast(TraceSource, None)).definitions()
