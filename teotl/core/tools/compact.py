"""Offer extra tools without sending all their schemas on every model call.

Each tool definition is sent with every model call. With every optional feature on
(snapshots, edit_file, jobs, terminals, view_image, python), that is about 2,500
extra tokens per call. With ``Agent(compact_tools=True)`` the model gets two small
tools in their place:

- ``more_tools(name?)``: its description lists the extra tools, one line each;
  called with a name, it returns that tool's full description and arguments;
- ``use_tool(name, args)``: runs one of them.

The tool list stays the same for the whole run, so prompt caching keeps working
(adding tools mid-run would change the cached prefix).

``use_tool`` is unwrapped before anything else sees it: guardrails, snapshots,
audit and event handlers get the real tool name and arguments, exactly as if the
model had called the tool directly. A direct call to a hidden tool also works.
This is the same idea as the MCP bridge's compact mode
(teotl/primitives/integrations/mcp_bridge.py).
"""

from __future__ import annotations

import json
from typing import Any

from teotl.core.types import ToolCall, ToolDefinition, ToolErrorOutput

MORE_TOOLS = "more_tools"
USE_TOOL = "use_tool"

# Tools registered by Agent's optional features
EXTRA_TOOLS = frozenset(
    {
        "list_snapshots",
        "restore_snapshot",
        "edit_file",
        "start_job",
        "job_status",
        "wait_job",
        "stop_job",
        "terminal_open",
        "terminal_send",
        "terminal_read",
        "terminal_close",
        "view_image",
        "python",
        "python_reset",
    }
)

MAX_LINE = 70  # characters of each tool's one-line summary


def summary(description: str) -> str:
    """The first sentence (or line) of a description, kept short."""
    text = " ".join(description.split())
    for end in (". ", "; ", ": ", " ("):
        text = text.split(end, 1)[0]
    text = text.rstrip(".")
    if len(text) > MAX_LINE:
        text = text[: MAX_LINE - 3].rstrip() + "..."
    return text


def definitions(hidden: list[ToolDefinition]) -> list[ToolDefinition]:
    """The two tools that stand in for the hidden ones."""
    lines = "\n".join(f"- {t.name}: {summary(t.description)}" for t in sorted(hidden, key=_name))
    return [
        ToolDefinition(
            name=MORE_TOOLS,
            description=(
                "More tools, run through use_tool:\n"
                f"{lines}\n"
                "Call more_tools with a name to see that tool's arguments."
            ),
            parameters={
                "type": "object",
                "properties": {"name": {"type": "string"}},
                "required": ["name"],
            },
        ),
        ToolDefinition(
            name=USE_TOOL,
            description="Run one of the tools listed in more_tools.",
            parameters={
                "type": "object",
                "properties": {
                    "name": {"type": "string"},
                    "args": {"type": "object", "description": "The tool's arguments"},
                },
                "required": ["name"],
            },
        ),
    ]


def describe(hidden: dict[str, ToolDefinition], name: str | None = None) -> str:
    """more_tools: one tool's full description and arguments."""
    tool = hidden.get(name or "")
    if tool is None:
        known = ", ".join(sorted(hidden))
        return ToolErrorOutput(f"No extra tool named {name!r}. Extra tools: {known}")
    schema = json.dumps(tool.parameters, separators=(",", ":"))
    return f"{tool.name}: {tool.description}\nArguments (JSON Schema): {schema}"


def unwrap(call: ToolCall, hidden: dict[str, ToolDefinition]) -> ToolCall | str:
    """Turn a use_tool call into a call of the real tool, or say what's wrong."""
    if call.name != USE_TOOL:
        return call
    name = call.args.get("name")
    args = call.args.get("args") or {}
    if name not in hidden:
        known = ", ".join(sorted(hidden))
        return f"No extra tool named {name!r}. Extra tools: {known}"
    if not isinstance(args, dict):
        return f"args must be an object, not {type(args).__name__}"
    return ToolCall(id=call.id, name=name, args=args)


def _name(t: ToolDefinition) -> Any:
    return t.name
