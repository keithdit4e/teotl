"""CLI commands for Teotl agent framework."""

import sys

import click

from teotl import __version__
from teotl.cli.guard import guard
from teotl.cli.mcp import mcp
from teotl.cli.memory import memory
from teotl.cli.security import main as security_main
from teotl.cli.wizard import OnboardingWizard
from teotl.cli.wizard import main as wizard_main

__all__ = ["memory", "OnboardingWizard", "wizard_main", "security_main", "main"]


@click.group()
@click.version_option(version=__version__, prog_name="teotl")
def main():
    """Teotl - AI Agent Framework

    Build safe, memory-aware, context-efficient AI agents.
    """
    pass


@main.command()
@click.option("--agent", "-a", help="Agent ID to load workspace files from")
@click.option(
    "--skills", "-s", multiple=True, help="Skills to enable (comma-separated or multiple times)"
)
@click.option("--no-memory", is_flag=True, help="Disable memory system")
def chat(agent: str | None, skills: tuple[str, ...], no_memory: bool):
    """Start interactive chat mode.

    Examples:

      \b
      # Basic chat
      teotl chat

      \b
      # Chat with skills (comma-separated)
      teotl chat --skills filesystem,git,web

      \b
      # Chat with skills (repeated flags)
      teotl chat --skills filesystem --skills git

      \b
      # Chat with specific agent (loads workspace files)
      teotl chat --agent my-agent

      \b
      # Chat without memory
      teotl chat --no-memory
    """
    import asyncio

    from teotl.cli.chat import chat_command

    # Handle comma-separated skills
    skill_list = []
    if skills:
        for skill_arg in skills:
            # Split by comma in case user specified: --skills filesystem,git,web
            skill_list.extend([s.strip() for s in skill_arg.split(",") if s.strip()])

    try:
        asyncio.run(
            chat_command(
                agent_id=agent,
                skills=skill_list if skill_list else None,
                no_memory=no_memory,
            )
        )
    except KeyboardInterrupt:
        click.echo("\n👋 Chat ended")
        sys.exit(0)


@main.command()
def onboard():
    """Run interactive onboarding wizard.

    Sets up your first agent with:
    - API key configuration
    - Agent personality and preferences
    - Skills selection
    - Security policies
    """
    wizard_main()


@main.command()
def wizard():
    """Alias for 'onboard' command."""
    wizard_main()


@main.command(
    context_settings={"ignore_unknown_options": True, "help_option_names": []},
    add_help_option=False,
)
@click.argument("args", nargs=-1, type=click.UNPROCESSED)
def security(args: tuple[str, ...]):
    """View security audit logs, reports, and status (logs | report | status)."""
    security_main(list(args))


@main.command()
@click.option("--save-svg", type=click.Path(dir_okay=False), help="Also save the output as an SVG")
def demo(save_svg: str | None):
    """Watch the guardrails and heartbeat stop a misbehaving agent (offline, no API key)."""
    from teotl.demo import main as demo_main

    demo_main(save_svg=save_svg)


main.add_command(memory)
main.add_command(mcp)
main.add_command(guard)

from teotl.cli.sandbox import sandbox  # noqa: E402

main.add_command(sandbox)
