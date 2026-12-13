"""Declarative policy definition and loading."""

from __future__ import annotations

import json
import logging
from fnmatch import fnmatch
from functools import lru_cache
from pathlib import Path
from typing import Any

from teotl.core.types import Action, ActionType, Decision

logger = logging.getLogger(__name__)


def _command_forms(command: str) -> list[list[list[str]]] | None:
    """Every command the text would run, each as the word lists rules may match: as
    written (`sudo git -C x push`) and without its wrappers (`git push`).
    None if it can't be parsed."""
    from teotl.primitives.guardrails.shell_parser import ParseError, parse

    try:
        return [c.forms() for c in parse(command).commands if c.words]
    except ParseError:
        return None


@lru_cache(maxsize=256)
def _understood(pattern: str) -> bool:
    """`pattern` is one command the analyzer itself rates critical ("rm -rf /").

    It's looked for among the commands that would run, not in the text, so a commit
    message or a file that mentions it isn't blocked."""
    from teotl.core.types import RiskLevel
    from teotl.primitives.guardrails.bash_analyzer import BashAnalyzer

    forms = _command_forms(pattern)
    return (
        bool(forms)
        and len(forms) == 1
        and (BashAnalyzer.analyze(pattern).risk_level == RiskLevel.CRITICAL)
    )


def _contains_command(command: str, pattern: str) -> bool:
    """`pattern` appears in `command` as whole words, not as the start of a longer
    word: "rm -rf /" is in `sudo rm -rf / ;` but not in `rm -rf /tmp/x`."""
    import re

    edge = r"[\s;&|()]"
    return re.search(f"(?:^|{edge}){re.escape(pattern)}(?=$|{edge})", command) is not None


def _matches_entry(words: list[str], entry: str) -> bool:
    """A rule entry is a command name ("rm") or leading words ("git push")."""
    entry_words = entry.split()
    if entry_words == ["*"]:
        return True
    return words[: len(entry_words)] == entry_words


class Policy:
    """
    Declarative guardrail policy. Loaded from JSON, preset name, or dict.

    Determines whether an action should be allowed, require confirmation,
    or be blocked entirely. Zero context cost — operates outside the prompt.
    """

    def __init__(self, config: dict[str, Any]) -> None:
        self.level: str = config.get("level", "standard")
        self.filesystem = config.get("filesystem", {})
        self.bash = config.get("bash", {})
        self.network = config.get("network", {})
        self.integrations = config.get("integrations", {})
        self.limits = config.get("limits", {})
        self.trust_config = config.get("trust", {})
        self._raw = config

    # -------------------------------------------------------------------
    # Factory methods
    # -------------------------------------------------------------------

    @classmethod
    def from_preset(cls, name: str) -> Policy:
        """Load a built-in preset: minimal, standard, or strict."""
        from teotl.primitives.guardrails.presets import PRESETS

        if name not in PRESETS:
            raise ValueError(f"Unknown preset: {name}. Available: {list(PRESETS.keys())}")
        return cls(PRESETS[name])

    @classmethod
    def from_file(cls, path: Path | str) -> Policy:
        """Load policy from a JSON or YAML file."""
        path = Path(path)
        if not path.exists():
            raise FileNotFoundError(f"Policy file not found: {path}")

        with open(path) as f:
            # Try YAML first if extension suggests it
            if path.suffix in (".yaml", ".yml"):
                try:
                    import yaml

                    return cls(yaml.safe_load(f))
                except ImportError:
                    raise ImportError("PyYAML not installed. Install with: pip install pyyaml")
            # Otherwise try JSON
            else:
                return cls(json.load(f))

    @classmethod
    def from_dict(cls, config: dict[str, Any]) -> Policy:
        """Create policy from a dictionary."""
        return cls(config)

    # -------------------------------------------------------------------
    # Decision logic
    # -------------------------------------------------------------------

    def decide(self, action: Action) -> Decision:
        """
        Evaluate an action against the policy.

        Returns:
            Decision.ALLOW - proceed without asking
            Decision.CONFIRM - ask user before proceeding
            Decision.BLOCK - refuse to execute
        """
        from teotl.core.types import RiskLevel

        # Critical actions (pipe-to-shell from the network, wiping / or ~, fork bombs)
        # are decided by risk alone: blocked under standard and strict. Specific
        # allow/confirm/network rules must not downgrade them, because unattended
        # runs auto-approve confirmations.
        if action.risk == RiskLevel.CRITICAL:
            return self._default_for_risk(action)

        # A shell command that names a denied path anywhere (`ls; cat ~/.ssh/id_rsa`)
        if any(self._denied(p) for p in action.details.get("sensitive_paths", [])):
            return Decision.BLOCK

        # Filesystem and bash rules. Bash rules apply to every shell command,
        # whatever its classification ("ls && git push" is classified as a read).
        fs_decision = None
        if action.type in (ActionType.READ, ActionType.WRITE) and action.target:
            fs_decision = self._check_filesystem(action)
        bash_decision = self._check_bash(action) if "command" in action.details else None

        if Decision.BLOCK in (fs_decision, bash_decision):
            return Decision.BLOCK
        # Allow lists match command names ("python", "find"); under standard and
        # strict they can't wave through high-risk commands (inline code, scripts,
        # find -delete), which then ask first like any other high-risk action
        if (
            bash_decision == Decision.ALLOW
            and action.risk == RiskLevel.HIGH
            and self.level in ("standard", "strict")
        ):
            bash_decision = None
        if bash_decision == Decision.CONFIRM:
            return Decision.CONFIRM
        if fs_decision is not None:
            return fs_decision
        if bash_decision is not None:
            return bash_decision

        # Check network rules
        if action.type == ActionType.NETWORK:
            net_decision = self._check_network(action)
            if net_decision is not None:
                return net_decision

        # Check integration-specific rules
        integration = action.details.get("integration")
        if integration:
            int_decision = self._check_integration(integration, action)
            if int_decision is not None:
                return int_decision

        # Default by risk level
        return self._default_for_risk(action)

    def block_reason(self, action: Action) -> str:
        """Human-readable reason for blocking an action."""
        if action.type == ActionType.DESTRUCTIVE:
            return f"Destructive action blocked by policy: {action.target}"
        if action.target:
            return f"Action on '{action.target}' blocked by {self.level} policy"
        return f"Action blocked by {self.level} policy"

    # -------------------------------------------------------------------
    # Rule checkers
    # -------------------------------------------------------------------

    def _denied(self, path: str) -> bool:
        """`path` is on the deny list, or is a folder the list covers (`~/.ssh`)."""
        target = str(Path(path).expanduser())
        for pattern in self.filesystem.get("deny", []):
            pattern = str(Path(pattern).expanduser())
            if fnmatch(target, pattern) or target == pattern.removesuffix("/**"):
                return True
        return False

    def _check_filesystem(self, action: Action) -> Decision | None:
        """Check filesystem allow/deny rules."""
        target = str(Path(action.target).expanduser())

        # Deny list takes priority
        if self._denied(action.target):
            return Decision.BLOCK

        # Allow list
        for pattern in self.filesystem.get("allow", []):
            pattern = str(Path(pattern).expanduser())
            if fnmatch(target, pattern):
                if action.type == ActionType.WRITE and self.filesystem.get(
                    "confirm_write_outside_scope"
                ):
                    return Decision.CONFIRM
                return Decision.ALLOW

        # Not in any list — confirm writes, allow reads
        if action.type == ActionType.WRITE:
            return Decision.CONFIRM
        return None  # Fall through to default

    def _check_bash(self, action: Action) -> Decision | None:
        """Check bash command rules against every part of a chained command.

        - block: "*" is a wildcard anywhere ("curl * | sh"); other patterns match
          as whole words in the command: "rm -rf /" matches `rm -rf /` and
          `cd x && rm -rf / ;` but not `rm -rf /tmp/build` (judged on its own)
        - confirm: any part of the command matches (an entry like "git push"
          matches commands starting with those words; "rm" matches the command name)
        - allow: every part of the command matches; checked before a catch-all
          "*" confirm, so strict's allow list (ls, cat, ...) still applies
        """
        command = action.details.get("command", "")

        for pattern in self.bash.get("block", []):
            if "*" in pattern:
                if fnmatch(command, pattern) or fnmatch(command, pattern + "*"):
                    return Decision.BLOCK
            elif _contains_command(command, pattern) and not _understood(pattern):
                return Decision.BLOCK

        commands = _command_forms(command)
        if commands is None:
            # Can't be read: look in the text, and no allow rule can vouch for it
            if any(_contains_command(command, p) for p in self.bash.get("block", [])):
                return Decision.BLOCK
            return Decision.CONFIRM if self.bash.get("confirm") else None
        if not commands:
            return None
        for pattern in self.bash.get("block", []):
            if "*" not in pattern and any(
                _matches_entry(form, pattern) for forms in commands for form in forms
            ):
                return Decision.BLOCK
        confirm = self.bash.get("confirm", [])
        specific_confirm = [e for e in confirm if e.strip() != "*"]
        if any(
            _matches_entry(form, e)
            for forms in commands
            for form in forms
            for e in specific_confirm
        ):
            return Decision.CONFIRM
        allowed = self.bash.get("allow", [])
        # An allowed command isn't allowed through `sudo`: every form has to match
        if allowed and all(
            any(_matches_entry(form, e) for e in allowed) for forms in commands for form in forms
        ):
            return Decision.ALLOW
        if len(specific_confirm) != len(confirm):  # catch-all "*" confirm
            return Decision.CONFIRM
        return None

    def _check_network(self, action: Action) -> Decision | None:
        """Check network access rules."""
        if not self.network.get("allow_outbound", True):
            host = action.details.get("host", "")
            if host in self.network.get("allowed_hosts", []):
                return Decision.ALLOW
            if self.network.get("confirm_new_hosts", True):
                return Decision.CONFIRM
            return Decision.BLOCK
        return None

    def _check_integration(self, integration: str, action: Action) -> Decision | None:
        """Check integration-specific rules."""
        rules = self.integrations.get(integration, {})
        operation = action.details.get("operation", "")

        if operation in rules:
            decision_str = rules[operation]
            return Decision(decision_str)

        return None

    def _default_for_risk(self, action: Action) -> Decision:
        """Default decision based on risk level and policy strictness."""
        from teotl.core.types import RiskLevel

        defaults = {
            "minimal": {
                RiskLevel.LOW: Decision.ALLOW,
                RiskLevel.MEDIUM: Decision.ALLOW,
                RiskLevel.HIGH: Decision.CONFIRM,
                RiskLevel.CRITICAL: Decision.CONFIRM,
            },
            "standard": {
                RiskLevel.LOW: Decision.ALLOW,
                RiskLevel.MEDIUM: Decision.CONFIRM,
                RiskLevel.HIGH: Decision.CONFIRM,
                RiskLevel.CRITICAL: Decision.BLOCK,
            },
            "strict": {
                RiskLevel.LOW: Decision.CONFIRM,
                RiskLevel.MEDIUM: Decision.CONFIRM,
                RiskLevel.HIGH: Decision.BLOCK,
                RiskLevel.CRITICAL: Decision.BLOCK,
            },
        }

        level_defaults = defaults.get(self.level, defaults["standard"])
        return level_defaults.get(action.risk, Decision.CONFIRM)
