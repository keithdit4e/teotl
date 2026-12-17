"""`teotl guard`: the guardrails on their own, for other agents."""

from __future__ import annotations

import sys
from pathlib import Path

import click

_POLICY = click.option(
    "--policy",
    default="standard",
    show_default=True,
    help="minimal, standard, strict, or a policy file",
)


def _policy(value: str) -> str | Path:
    return value if value in ("minimal", "standard", "strict") else Path(value)


@click.group()
def guard() -> None:
    """Check commands with Teotl's guardrails, without a Teotl agent."""


@guard.command("check")
@click.argument("command")
@_POLICY
def check_command(command: str, policy: str) -> None:
    """Say whether COMMAND would be allowed. It isn't run.

    Exits with 0 (allow), 1 (ask a person first) or 2 (block).
    """
    from teotl.guard import Guard

    verdict = Guard(_policy(policy)).check_command(command)
    click.echo(verdict.decision + (f": {verdict.reason}" if verdict.reason else ""))
    sys.exit({"allow": 0, "ask": 1, "block": 2}[verdict.decision])


@guard.command("claude-code")
@_POLICY
@click.option(
    "--ask",
    type=click.Choice(["high", "medium", "never"]),
    default="high",
    show_default=True,
    help="The lowest risk that asks you first (never: only block)",
)
def claude_code(policy: str, ask: str) -> None:
    """A PreToolUse hook for Claude Code: reads the event on stdin."""
    from teotl.guard import run_claude_code_hook

    code, out, err = run_claude_code_hook(sys.stdin.read(), policy=_policy(policy), ask=ask)
    if out:
        click.echo(out)
    if err:
        click.echo(err, err=True)
    sys.exit(code)


@guard.command("freehand")
@_POLICY
@click.option(
    "--block",
    type=click.Choice(["critical", "high", "medium"]),
    default="critical",
    show_default=True,
    help="The lowest risk to refuse (FreeHand can't ask you first)",
)
@click.option(
    "--workspace",
    multiple=True,
    help="Another folder where deleting isn't blocked (repeatable)",
)
@click.option(
    "--temp/--no-temp",
    default=True,
    show_default=True,
    help="Treat /tmp and $TMPDIR as scratch folders, where deleting isn't blocked",
)
def freehand(policy: str, block: str, workspace: tuple[str, ...], temp: bool) -> None:
    """A pre_bash hook for FreeHand: reads the event on stdin."""
    from teotl.guard import run_freehand_hook

    code, reason = run_freehand_hook(
        sys.stdin.read(), policy=_policy(policy), block=block, workspace=list(workspace), temp=temp
    )
    if reason:
        click.echo(reason, err=True)
    sys.exit(code)
