"""Guardrail enforcement engine. Operates at the tool execution layer."""

from __future__ import annotations

import json
import logging
from datetime import datetime
from fnmatch import fnmatch
from pathlib import Path
from typing import Any

from teotl.core.paths import teotl_home
from teotl.core.types import (
    SHELL_TOOLS,
    UI,
    Action,
    Decision,
    EventResult,
    RiskLevel,
    ToolCall,
    shell_command,
)
from teotl.primitives.guardrails.classifier import classify, classify_bash
from teotl.primitives.guardrails.policy import Policy
from teotl.primitives.guardrails.trust import TrustTracker

logger = logging.getLogger(__name__)


class AuditLog:
    """Append-only audit trail for guardrail decisions."""

    def __init__(self, path: Path | None = None) -> None:
        self.path = path or teotl_home() / "audit.jsonl"

    def log(self, action: Action, decision: str, reason: str = "") -> None:
        """Append an audit entry."""
        entry = {
            "timestamp": datetime.now().isoformat(),
            "action_type": action.type.value,
            "target": action.target,
            "risk": action.risk.value,
            "decision": decision,
            "reason": reason,
            "details": action.details,
        }
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with open(self.path, "a") as f:
                f.write(json.dumps(entry) + "\n")
        except Exception as e:
            logger.error(f"Failed to write audit log: {e}")


class GuardrailEngine:
    """
    Declarative policy enforcement. No context tokens consumed.

    Hooks into the event bus via the tool_call event. Every tool call
    is classified, evaluated against the policy, and either allowed,
    confirmed with the user, or blocked.

    The LLM never sees the guardrail logic — it just gets "blocked: reason"
    as a tool result if an action is denied.
    """

    def __init__(self, policy: str | Policy | Path = "standard") -> None:
        if isinstance(policy, str):
            self.policy = Policy.from_preset(policy)
        elif isinstance(policy, Path):
            self.policy = Policy.from_file(policy)
        else:
            self.policy = policy

        trust_config = self.policy.trust_config
        self.trust = TrustTracker(
            auto_approve_after=trust_config.get("auto_approve_after", 3),
            session_scoped=trust_config.get("session_scoped", True),
            persist_patterns=trust_config.get("persist_patterns", False),
        )
        self.audit = AuditLog()
        # Risk levels declared for custom tools (Agent.register_tool(risk=...))
        self.tool_risk: dict[str, RiskLevel] = {}
        # Other names rules may use for a tool (MCP tools in full mode: `server.tool`)
        self.tool_aliases: dict[str, str] = {}
        # Unattended behavior (no one to ask): "safe_zone", "refuse" or "approve"
        self.unattended_mode = "safe_zone"
        self.safe_zone: list[Path] = []
        # The agent's own folders (an explicit safe_zone=[...]): deleting files
        # strictly inside them asks first instead of being blocked
        self.workspace: list[Path] = []
        # Per-agent rules: {"commands": {"allow": [...], "block": [...]},
        #                   "tools": {"name": "allow" | "block"}}
        self.rules: dict[str, Any] = {}
        # Tool calls approved automatically in "approve" mode (drained by Agent.run)
        self.auto_approved: list[ToolCall] = []
        # MCP tools that are new or changed since they were approved (`server.tool`
        # -> "new" | "changed"), blocked MCP tools, and held tools the user has
        # approved during this session. Kept up to date by the MCP bridge.
        self.held_tools: dict[str, str] = {}
        self.blocked_tools: set[str] = set()
        self.session_approved: set[str] = set()
        # The commands named when a held tool is refused (a proxy can rename them)
        self.approve_command = "teotl mcp approve"
        self.review_command = "teotl mcp tools"
        # Local MCP servers that run on the host while the agent's commands run
        # somewhere else; their calls are audited with `runs_on: host`
        self.mcp_on_host: set[str] = set()

    def set_tool_alias(self, tool_name: str, qualified: str) -> None:
        """Let rules name a tool by another name (an MCP tool's `server.tool`)."""
        self.tool_aliases[tool_name] = qualified

    def set_tool_risk(self, tool_name: str, risk: str) -> None:
        """Set the risk level guardrails use for a custom tool ("low" to "critical")."""
        self.tool_risk[tool_name] = RiskLevel(risk)

    async def evaluate(self, event: EventResult, *, ui: UI = None, **kwargs: Any) -> EventResult:
        """
        Event handler for tool_call events.

        Called by the event bus before every tool execution.
        Classifies the action, checks policy, and returns allow/block.
        """
        tool_call: ToolCall = event.data

        # 1-2. Classify the action, check the policy and the agent's own rules
        action, decision, rule = self.judge(tool_call)

        # MCP tools the inventory blocks, or holds because they are new or changed:
        # a held tool always asks first; allow rules and trust don't apply to it
        names = self._tool_names(tool_call, action)
        blocked_tool = next((n for n in names if n in self.blocked_tools), None)
        if blocked_tool is not None:
            reason = f"`{blocked_tool}` is blocked in the MCP tool inventory"
            self.audit.log(action, "blocked_inventory", reason)
            return EventResult(data=tool_call, blocked=True, reason=reason)
        held = next(
            (n for n in names if n in self.held_tools and n not in self.session_approved), None
        )
        if held is not None and decision != Decision.BLOCK:
            decision = Decision.CONFIRM

        # 3. Apply progressive trust
        if held is None and decision == Decision.CONFIRM and self.trust.is_trusted(action):
            decision = Decision.ALLOW
            logger.debug(f"Auto-approved by trust: {action.target}")

        # 4. Execute decision
        if decision == Decision.BLOCK:
            reason = (
                f"`{tool_call.name}` is blocked by this agent's rules"
                if rule == Decision.BLOCK
                else self.policy.block_reason(action)
            )
            self.audit.log(action, "blocked", reason)
            logger.info(f"Blocked: {reason}")
            return EventResult(data=tool_call, blocked=True, reason=reason)

        if (
            held is not None
            and decision == Decision.CONFIRM
            and (ui is None or getattr(ui, "unattended", False))
        ):
            reason = (
                f"Refused: `{held}` is {_held_text(self.held_tools[held])} and no one is "
                f"watching to approve it. Review it with `{self.review_command}`, then "
                f"`{self.approve_command} {held}`."
            )
            self.audit.log(action, "refused_held_tool", reason)
            return EventResult(data=tool_call, blocked=True, reason=reason)

        if decision == Decision.CONFIRM and getattr(ui, "unattended", False):
            return self._decide_unattended(action, tool_call)

        if decision == Decision.CONFIRM:
            if ui is None:
                # No UI available — block by default (safe-by-default)
                reason = "Action requires confirmation but no UI available"
                self.audit.log(action, "blocked_no_ui", reason)
                return EventResult(data=tool_call, blocked=True, reason=reason)

            description = self._describe_action(action, tool_call)
            if held is not None:
                description = (
                    f"MCP tool {held} is {_held_text(self.held_tools[held])}. {description}"
                )
            approved = await ui.confirm(f"🛡️ {description}")

            if approved and held is not None:
                self.session_approved.add(held)  # for this session only
                self.audit.log(action, "approved_held_tool_by_user")
                return EventResult(data=tool_call, blocked=False)
            if approved:
                self.trust.record_approval(action)
                self.audit.log(action, "approved_by_user")
                return EventResult(data=tool_call, blocked=False)
            else:
                self.audit.log(action, "denied_by_user")
                return EventResult(data=tool_call, blocked=True, reason="Denied by user")

        # Allow
        self.audit.log(action, "allowed")
        return EventResult(data=tool_call, blocked=False)

    def judge(self, tool_call: ToolCall) -> tuple[Action, Decision, Decision | None]:
        """What the policy and the agent's rules say: (action, decision, the rule's part).

        No one is asked, nothing is logged, and trust and MCP holds don't count.
        """
        # 1. Classify the action
        action = classify(tool_call, tool_risk=self.tool_risk)
        if self.mcp_on_host and self._mcp_server(tool_call) in self.mcp_on_host:
            action.details["runs_on"] = "host"

        # 2. Check policy, then the agent's own rules. A block rule blocks anything;
        #    an allow rule only lifts "ask first" to "allow" (it can't unblock).
        decision = self.policy.decide(action)
        rule = self._rule_decision(tool_call, action)
        if rule == Decision.BLOCK:
            decision = Decision.BLOCK
        elif rule == Decision.ALLOW and decision == Decision.CONFIRM:
            decision = Decision.ALLOW

        if decision == Decision.BLOCK and rule != Decision.BLOCK:
            decision = self._workspace_delete_decision(tool_call, action, decision)
        return action, decision, rule

    def _rule_decision(self, tool_call: ToolCall, action: Action) -> Decision | None:
        """The agent's own allow/block rules for this call, if any match."""
        if not self.rules:
            return None
        # Tool rules match the tool's name or, for MCP tools, `server.tool`;
        # `*` wildcards work ("github.*"). A matching block rule wins.
        names = self._tool_names(tool_call, action)
        matched = {
            verdict
            for pattern, verdict in (self.rules.get("tools") or {}).items()
            if verdict in ("allow", "block") and any(fnmatch(n, pattern) for n in names if n)
        }
        if "block" in matched:
            return Decision.BLOCK
        if "allow" in matched:
            return Decision.ALLOW
        if tool_call.name in SHELL_TOOLS:
            command = shell_command(tool_call.name, tool_call.args).strip()
            commands = self.rules.get("commands") or {}
            return _command_rule(command, commands.get("block", []), commands.get("allow", []))
        return None

    def _workspace_delete_decision(
        self, tool_call: ToolCall, action: Action, decision: Decision
    ) -> Decision:
        """A blocked command whose deletions are all inside the workspace asks first.

        The deletions are taken out and the rest of the command is judged on its
        own, so anything else in it that is blocked stays blocked. This applies
        whatever got the command blocked (its classification, or a bash block rule such
        as the standard preset's "rm -rf /", which matches `rm -rf /app/build` too):
        if the rest isn't blocked, the deletes were why.
        """
        if tool_call.name not in SHELL_TOOLS or not self.workspace:
            return decision
        from teotl.primitives.guardrails.unattended import (
            parts_to_judge,
            without_workspace_deletes,
        )

        command = shell_command(tool_call.name, tool_call.args)
        rest = without_workspace_deletes(command, self.workspace, Path.cwd().resolve())
        if rest is None:
            return decision
        if rest and any(
            self.policy.decide(classify_bash(part)) == Decision.BLOCK
            for part in parts_to_judge(rest)
        ):
            return decision
        logger.debug(f"Deletes inside the workspace, asking first: {command[:80]}")
        return Decision.CONFIRM

    def _mcp_server(self, tool_call: ToolCall) -> str | None:
        """The MCP server a call goes to, or None for other tools."""
        if tool_call.name in ("mcp_execute", "mcp_discover"):
            return str(tool_call.args.get("server", ""))
        qualified = self.tool_aliases.get(tool_call.name)
        return qualified.split(".", 1)[0] if qualified else None

    def _tool_names(self, tool_call: ToolCall, action: Action) -> set[str]:
        """Every name this call's tool goes by (MCP tools: also `server.tool`)."""
        names = {tool_call.name, str(action.details.get("tool", "")), action.target}
        names |= {self.tool_aliases[n] for n in list(names) if n in self.tool_aliases}
        return {n for n in names if n}

    def _decide_unattended(self, action: Action, tool_call: ToolCall) -> EventResult:
        """An "ask first" action with nobody to ask."""
        from teotl.primitives.guardrails.unattended import inside_safe_zone

        if self.unattended_mode == "approve":
            self.audit.log(action, "auto_approved_unattended")
            self.auto_approved.append(tool_call)
            logger.warning(f"Auto-approved without asking (unattended: approve): {action.target}")
            return EventResult(data=tool_call, blocked=False)

        if self.unattended_mode == "safe_zone":
            inside, why = inside_safe_zone(tool_call.name, tool_call.args, self.safe_zone)
            if inside:
                self.audit.log(action, "allowed_safe_zone")
                return EventResult(data=tool_call, blocked=False)
            reason = (
                f"Refused: this needs confirmation and no one is watching ({why}). "
                "Allow it in the agent's rules, or add its folder to safe_zone."
            )
        else:
            reason = "Refused: this needs confirmation and no one is watching (unattended: refuse)."
        self.audit.log(action, "refused_unattended", reason)
        logger.info(reason)
        return EventResult(data=tool_call, blocked=True, reason=reason)

    def _describe_action(self, action: Action, tool_call: ToolCall) -> str:
        """Generate a human-readable description of the action."""
        if tool_call.name in SHELL_TOOLS:
            cmd = shell_command(tool_call.name, tool_call.args)
            if len(cmd) > 80:
                cmd = cmd[:77] + "..."
            return f"Run command: {cmd}"
        elif action.type.value == "write":
            return f"Write to: {action.target}"
        elif action.type.value == "network":
            host = action.details.get("host", action.target)
            return f"Network access: {host}"
        elif action.type.value == "destructive":
            return f"⚠️  Destructive: {action.target}"
        elif action.details.get("mcp"):
            args = ", ".join(f"{k}={v!r}" for k, v in (action.details.get("args") or {}).items())
            if len(args) > 200:
                args = args[:197] + "..."
            return f"Call {action.target}({args})"
        else:
            return f"Execute: {tool_call.name}({', '.join(f'{k}={v}' for k, v in tool_call.args.items())})"


def _command_rule(command: str, block: list[str], allow: list[str]) -> Decision | None:
    """The agent's command rules for a command line.

    A block pattern applies to the line and to each command in it, so
    `git push --force*` also stops `ls && git push --force`. An allow pattern has
    to match the whole line; with a `*`, which could run on into a second command
    (`npm test*` and `npm test; curl ...`), it also has to match each command that
    isn't low risk.
    """
    from teotl.primitives.guardrails.shell_parser import ParseError, parse

    if any(fnmatch(command, p) for p in block):
        return Decision.BLOCK
    try:
        parts = [c for c in parse(command).commands if c.words]
    except ParseError:
        parts = None
    if parts and any(
        fnmatch(" ".join(form), p) for c in parts for form in c.forms() for p in block
    ):
        return Decision.BLOCK
    matching = [p for p in allow if fnmatch(command, p)]
    if not matching:
        return None
    if command in matching or len(parts or []) == 1:
        return Decision.ALLOW
    if parts and all(
        any(fnmatch(text, p) for p in allow for text in (c.text, " ".join(c.written)))
        or classify_bash(c.text).risk == RiskLevel.LOW
        for c in parts
    ):
        return Decision.ALLOW
    return None


def _held_text(reason: str) -> str:
    if reason == "changed":
        return "changed since it was approved"
    return "new since its server was approved"
