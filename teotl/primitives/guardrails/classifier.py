"""Action classification for tool calls."""

from __future__ import annotations

from teotl.core.types import (
    SHELL_TOOLS,
    Action,
    ActionType,
    RiskLevel,
    ToolCall,
    shell_command,
)


def classify(tool_call: ToolCall, tool_risk: dict[str, RiskLevel] | None = None) -> Action:
    """
    Classify a tool call into an Action with type and risk level.

    This is the entry point for the guardrails system. Every tool call
    goes through classification before policy evaluation. `tool_risk` holds
    risk levels declared for custom tools; undeclared tools are low risk.
    """
    if tool_call.name in SHELL_TOOLS:
        action = classify_bash(shell_command(tool_call.name, tool_call.args))
        if tool_call.name.startswith("terminal_"):
            # Which session the line went to (it may run on another machine)
            action.details["tool"] = tool_call.name
            action.details["session"] = str(tool_call.args.get("name", ""))
        elif tool_call.name == "python":
            action.details["tool"] = "python"  # run in the Python session, not a new process
        return action
    elif tool_call.name in ("write_file", "create_file", "str_replace", "edit_file"):
        return Action(
            type=ActionType.WRITE,
            target=tool_call.args.get("path", ""),
            risk=RiskLevel.MEDIUM,
            details={"tool": tool_call.name},
        )
    elif tool_call.name == "mcp_discover":
        return Action(
            type=ActionType.READ,
            target=f"mcp:{tool_call.args.get('server', '')}",
            risk=RiskLevel.LOW,
            details={"tool": tool_call.name},
        )
    elif tool_call.name == "mcp_execute":
        # Judge the MCP tool actually being called, not the generic wrapper.
        # Unknown tools (not discovered, or from an unconnected server) ask first.
        target = f"{tool_call.args.get('server', '')}.{tool_call.args.get('tool', '')}"
        return Action(
            type=ActionType.EXECUTE,
            target=target,
            risk=(tool_risk or {}).get(target, RiskLevel.HIGH),
            details={"tool": target, "args": tool_call.args.get("args") or {}, "mcp": True},
        )
    elif tool_call.name in ("read_file", "view", "view_image"):
        return Action(
            type=ActionType.READ,
            target=tool_call.args.get("path", ""),
            risk=RiskLevel.LOW,
            details={"tool": tool_call.name},
        )
    else:
        return Action(
            type=ActionType.EXECUTE,
            target=tool_call.name,
            risk=(tool_risk or {}).get(tool_call.name, RiskLevel.LOW),
            details={"tool": tool_call.name, "args": tool_call.args},
        )


def classify_bash(command: str) -> Action:
    """
    Structural analysis of a bash command.

    Every command the text would run is judged (see shell_parser): chained, on
    later lines, nested, or handed to another shell.
    """
    from teotl.primitives.guardrails.bash_analyzer import BashAnalyzer

    analysis = BashAnalyzer.analyze(command)
    return Action(
        type=analysis.action_type,
        target=analysis.primary_target,
        risk=analysis.risk_level,
        details={
            "command": command,
            "primary_command": analysis.primary_command,
            "has_pipe": analysis.has_pipe,
            "has_redirect": analysis.has_redirect,
            "has_subshell": analysis.has_subshell,
            "accesses_network": analysis.accesses_network,
            "accesses_sensitive": analysis.accesses_sensitive,
            "sensitive_paths": analysis.sensitive_paths,
        },
    )
