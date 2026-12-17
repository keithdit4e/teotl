"""Teotl's guardrails on their own, for agents built with something else.

    from teotl.guard import Guard

    verdict = Guard().check_command("ls; rm -rf ~")
    verdict.decision   # "allow", "ask" or "block"
    verdict.reason     # what to tell the model or the person

`claude_code_hook` applies the same checks to Claude Code's tool calls (`teotl guard
claude-code`), and `freehand_hook` to FreeHand's commands (`teotl guard freehand`).
"""

from __future__ import annotations

import json
import os
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from teotl.core.types import Action, Decision, RiskLevel, ToolCall
from teotl.primitives.guardrails.engine import GuardrailEngine
from teotl.primitives.guardrails.policy import Policy
from teotl.primitives.guardrails.unattended import resolve_safe_zone


@dataclass(frozen=True)
class Verdict:
    """What the guardrails say about one tool call."""

    decision: str  # "allow", "ask" or "block"
    reason: str = ""
    risk: str = "low"

    @property
    def allowed(self) -> bool:
        return self.decision == "allow"


class Guard:
    """Judge tool calls by a Teotl policy, without a Teotl agent. Nothing is run.

    `policy` is a preset ("minimal", "standard", "strict"), a Policy or a policy
    file's Path. `rules` are an Agent's rules:
    {"commands": {"allow": [...], "block": [...]}, "tools": {...}}.
    Deleting files inside `workspace` (folders) asks instead of being blocked.
    """

    def __init__(
        self,
        policy: str | Policy | Path = "standard",
        *,
        rules: dict[str, Any] | None = None,
        workspace: list[str | Path] | None = None,
    ) -> None:
        self.engine = GuardrailEngine(policy)
        self.engine.rules = rules or {}
        if workspace:
            self.engine.workspace = resolve_safe_zone(workspace)

    def check(self, tool: str, args: dict[str, Any]) -> Verdict:
        """Judge a call by Teotl's tool names: `bash` (command), `read_file`,
        `write_file`, `edit_file` (path), or a tool of your own."""
        action, decision, rule = self.engine.judge(ToolCall(id="guard", name=tool, args=args))
        if decision == Decision.ALLOW:
            return Verdict("allow", risk=action.risk.value)
        if decision == Decision.BLOCK:
            ruled = rule == Decision.BLOCK
            reason = "Blocked by a rule" if ruled else self.engine.policy.block_reason(action)
            return Verdict("block", reason, action.risk.value)
        return Verdict("ask", _why(action), action.risk.value)

    def check_command(self, command: str) -> Verdict:
        """Judge a shell command."""
        return self.check("bash", {"command": command})


def _why(action: Action) -> str:
    what = {
        "destructive": "deletes or discards",
        "network": "uses the network",
        "write": "writes",
        "read": "reads",
        "execute": "runs code or changes the system",
    }[action.type.value]
    target = action.target if len(action.target) <= 120 else action.target[:117] + "..."
    return f"{action.risk.value} risk: {what}" + (f" ({target})" if target else "")


# ---------------------------------------------------------------------------
# Claude Code
# ---------------------------------------------------------------------------

_FILE_TOOLS = {
    "Read": ("read_file", "file_path"),
    "Write": ("write_file", "file_path"),
    "Edit": ("edit_file", "file_path"),
    "MultiEdit": ("edit_file", "file_path"),
    "NotebookEdit": ("edit_file", "notebook_path"),
}
_ASK_LEVELS = {
    "never": (),
    "high": (RiskLevel.HIGH.value, RiskLevel.CRITICAL.value),
    "medium": (RiskLevel.MEDIUM.value, RiskLevel.HIGH.value, RiskLevel.CRITICAL.value),
}


def claude_code_hook(
    event: dict[str, Any], *, policy: str | Policy | Path = "standard", ask: str = "high"
) -> dict[str, Any] | None:
    """The answer to a Claude Code PreToolUse event, or None to leave it alone.

    It only ever makes Claude Code stricter: it answers "deny" or "ask", never
    "allow", so your own permission settings still decide everything else. `ask` is
    the lowest risk that asks: "high", "medium", or "never" (only block). File tools
    are stopped only for paths the policy denies, such as ~/.ssh.
    """
    tool, given = event["tool_name"], event.get("tool_input") or {}
    project = os.environ.get("CLAUDE_PROJECT_DIR") or event.get("cwd") or "."
    if tool in _FILE_TOOLS:
        name, key = _FILE_TOOLS[tool]
        args = {"path": str(given.get(key, ""))}
    elif tool in ("Bash", "Monitor") and given.get("command"):
        name, args = "bash", {"command": str(given["command"])}
    else:
        return None
    verdict = Guard(policy, workspace=[project]).check(name, args)
    if verdict.decision == "block":
        answer = "deny"
    elif verdict.decision == "ask" and name == "bash" and verdict.risk in _ASK_LEVELS[ask]:
        answer = "ask"
    else:
        return None
    return {
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": answer,
            "permissionDecisionReason": f"Teotl: {verdict.reason}",
        }
    }


def run_claude_code_hook(text: str, **settings: Any) -> tuple[int, str, str]:
    """(exit code, stdout, stderr) for a hook event given as JSON text.

    Claude Code lets a call through when its hook fails, so any error here exits
    with 2, which blocks the call.
    """
    try:
        event = json.loads(text)
        if cwd := event.get("cwd"):
            os.chdir(cwd)  # relative paths are relative to where the command runs
        answer = claude_code_hook(event, **settings)
    except Exception as e:
        return 2, "", f"Teotl couldn't check this call, so it was blocked: {e!r}"
    return 0, json.dumps(answer) if answer else "", ""


# ---------------------------------------------------------------------------
# FreeHand
# ---------------------------------------------------------------------------

_BLOCK_LEVELS = {
    "critical": (),
    "high": _ASK_LEVELS["high"],
    "medium": _ASK_LEVELS["medium"],
}


def _temp_folders() -> list[str]:
    """The shared temporary folders: /tmp, and $TMPDIR where that's somewhere else."""
    return list(dict.fromkeys(["/tmp", tempfile.gettempdir()]))


def freehand_hook(
    event: dict[str, Any],
    *,
    policy: str | Policy | Path = "standard",
    block: str = "critical",
    workspace: list[str | Path] | None = None,
    temp: bool = True,
) -> str | None:
    """Why a FreeHand `pre_bash` event's command should be refused, or None to let it run.

    FreeHand never asks a person, so nothing can wait for approval: the policy's
    blocks are refused, and so are commands that would ask first at `block` risk
    or above ("high" or "medium"; "critical" refuses only what the policy blocks).
    Deleting inside the folder FreeHand works in isn't blocked, nor inside the
    temporary folders (`temp`, for scratch copies and builds) or other `workspace`
    folders. Deleting one of those folders itself, or everything in it, still is.
    """
    command = event["command"]
    if not isinstance(command, str):
        raise TypeError("the event's command isn't text")
    folders = [event.get("cwd") or ".", *(workspace or []), *(_temp_folders() if temp else [])]
    verdict = Guard(policy, workspace=folders).check_command(command)
    if verdict.decision == "block":
        return f"Teotl blocked this command: {verdict.reason}"
    if verdict.decision == "ask" and verdict.risk in _BLOCK_LEVELS[block]:
        return f"Teotl blocked this command, which needs a person's approval: {verdict.reason}"
    return None


def run_freehand_hook(text: str, **settings: Any) -> tuple[int, str]:
    """(exit code, reason) for a FreeHand `pre_bash` event given as JSON text.

    FreeHand refuses the command when the hook exits with anything but 0, and
    shows the model what it printed. Any error here refuses it too.
    """
    try:
        event = json.loads(text)
        # FreeHand starts the hook where commands run. The event's own folder can be
        # one that doesn't exist here (headless runs report "/app"), so it counts
        # only when it does.
        cwd = event.get("cwd")
        if isinstance(cwd, str) and os.path.isdir(cwd):
            os.chdir(cwd)
        event["cwd"] = os.getcwd()
        reason = freehand_hook(event, **settings)
    except Exception as e:
        return 2, f"Teotl couldn't check this command, so it was blocked: {e!r}"
    return (2, reason) if reason else (0, "")
