"""Tools a model calls in a loop, defined once and usable by any service that runs one.

A tool is a name, a description written for the model, the arguments it takes (a
pydantic model, which is also what validates a call) and the function that answers it.
`InternalToolSet` turns a set of them into what a model request carries (`definitions`)
and answers a model's calls (`call`).

What a tool gives back is text for the model to read. A call never raises: a call to
an unknown tool, arguments that do not fit, and a tool that fails are each answered
with what went wrong and what to do next, marked as an error, so the model can correct
itself within the loop.
"""

import json
import logging
import traceback
from dataclasses import dataclass
from typing import Any, Callable, Sequence

from arthur_common.models.llm_model_providers import (
    JsonPropertySchema,
    JsonSchema,
    LLMTool,
    ToolFunction,
)
from pydantic import BaseModel, ValidationError

logger = logging.getLogger(__name__)

# The most characters one result holds; a longer one is cut and says so.
RESULT_CHARS = 12_000
CUT_NOTE = (
    "\n(cut short: this result was longer than {limit} characters. Ask for fewer "
    "items, or a narrower filter, to see the rest.)"
)


def arguments_json(arguments: str | None) -> str:
    """A tool call's arguments as the model wrote them, written again as JSON; `{}`
    when they are not JSON."""
    try:
        return json.dumps(json.loads(arguments or "{}"))
    except ValueError:
        return "{}"


class InternalToolFailed(Exception):
    """Raised by a tool to tell the model what went wrong and what to do instead: its
    message is the result the model reads."""


@dataclass(frozen=True)
class InternalTool:
    """One tool. `name` is letters, digits and underscores, led by what it works on
    (`traces_search`), so tools of several services can sit in one request. `arguments`
    takes plain fields, or lists whose items may be models of plain fields."""

    name: str
    description: str
    arguments: type[BaseModel]
    # Text for the model, or a result that also says what the call spent
    # (`InternalToolResult`).
    run: Callable[[Any], "str | InternalToolResult"]
    # Only reads: safe to run beside other calls, and to run again.
    read_only: bool = True

    def input_schema(self) -> dict[str, Any]:
        """The arguments as a JSON schema object, as both a model request and the
        Model Context Protocol take it."""
        schema = self.arguments.model_json_schema()
        properties: dict[str, Any] = {}
        for name, spec in (schema.get("properties") or {}).items():
            prop: dict[str, Any] = {"type": spec.get("type", "string")}
            for key in ("description", "enum"):
                if key in spec:
                    prop[key] = spec[key]
            if "items" in spec:
                prop["items"] = _inlined(spec["items"], schema.get("$defs") or {})
            properties[name] = prop
        return {
            "type": "object",
            "properties": properties,
            "required": list(schema.get("required") or []),
            "additionalProperties": False,
        }


def _inlined(spec: Any, defs: dict[str, Any]) -> Any:
    """A JSON schema with each model it refers to written in place, and without the
    titles and defaults pydantic adds, which a model request does not need."""
    if isinstance(spec, list):
        return [_inlined(s, defs) for s in spec]
    if not isinstance(spec, dict):
        return spec
    ref = spec.get("$ref")
    if isinstance(ref, str):
        return _inlined(defs[ref.rsplit("/", 1)[-1]], defs)
    out: dict[str, Any] = {}
    for key, value in spec.items():
        if key in ("title", "default"):
            continue
        if key == "properties" and isinstance(value, dict):
            out[key] = {name: _inlined(prop, defs) for name, prop in value.items()}
        else:
            out[key] = _inlined(value, defs)
    return out


class InternalToolResult(BaseModel):
    content: str
    is_error: bool = False
    # What answering the call spent on model calls of its own, such as a sub-agent's run
    # (`sub_agent_tool`): the loop adds it to its run's, and its budget counts it.
    cost_usd: float = 0.0
    model_calls: int = 0
    tool_calls: int = 0


class InternalToolSet:
    """A fixed set of tools, in the order given: the same definitions on every request
    of a loop, so the provider's prompt cache holds them."""

    def __init__(
        self,
        tools: Sequence[InternalTool],
        result_chars: int = RESULT_CHARS,
    ) -> None:
        self.tools = {tool.name: tool for tool in tools}
        if len(self.tools) != len(tools):
            raise ValueError("Two tools share a name.")
        self.result_chars = result_chars

    def definitions(self) -> list[LLMTool]:
        """The tools as a model request carries them."""
        definitions = []
        for tool in self.tools.values():
            schema = tool.input_schema()
            definitions.append(
                LLMTool(
                    type="function",
                    function=ToolFunction(
                        name=tool.name,
                        description=tool.description,
                        parameters=JsonSchema(
                            type="object",
                            properties={
                                name: JsonPropertySchema(**prop)
                                for name, prop in schema["properties"].items()
                            },
                            required=schema["required"],
                            additionalProperties=False,
                        ),
                    ),
                ),
            )
        return definitions

    def call(self, name: str, arguments: str) -> InternalToolResult:
        """Answer one call; `arguments` is the JSON the model wrote."""
        tool = self.tools.get(name)
        if tool is None:
            return InternalToolResult(
                content=f"There is no tool named {name}. The tools are: "
                + ", ".join(self.tools)
                + ".",
                is_error=True,
            )
        try:
            given = tool.arguments.model_validate(json.loads(arguments or "{}"))
        except (ValueError, ValidationError) as e:
            problems = (
                "; ".join(
                    f"{'.'.join(str(p) for p in error['loc']) or 'arguments'}: "
                    f"{error['msg']}"
                    for error in e.errors()
                )
                if isinstance(e, ValidationError)
                else "the arguments are not a JSON object"
            )
            return InternalToolResult(
                content=f"{name} could not read its arguments ({problems}). "
                "Call it again with arguments that fit its description.",
                is_error=True,
            )
        try:
            ran = tool.run(given)
        except InternalToolFailed as e:
            return InternalToolResult(content=str(e), is_error=True)
        except Exception as e:
            # The type and where it was raised, not the message: a message can quote
            # the traces read.
            logger.error(
                f"Internal tool {name} failed ({type(e).__name__}):\n"
                + "".join(traceback.format_tb(e.__traceback__)),
            )
            return InternalToolResult(
                content=f"{name} failed ({type(e).__name__}). Go on without it.",
                is_error=True,
            )
        result = (
            ran
            if isinstance(ran, InternalToolResult)
            else InternalToolResult(content=ran)
        )
        content = result.content
        if len(content) > self.result_chars:
            note = CUT_NOTE.format(limit=self.result_chars)
            content = content[: self.result_chars - len(note)] + note
        return result.model_copy(update={"content": content})
