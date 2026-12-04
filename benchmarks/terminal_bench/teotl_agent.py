"""Teotl as a Harbor agent, for Terminal-Bench 2.0.

    cd benchmarks/terminal_bench
    harbor run -d terminal-bench@2.0 -a teotl_agent:TeotlAgent -m anthropic/claude-haiku-5-5
    harbor run ... --ak guardrails=off      # the same agent with guardrails removed

See README.md in this folder. Tested with Harbor 0.28.

The agent loop runs on this machine. Its one tool is `bash`, and every command runs
inside the task's container through Harbor. Because the tool is named `bash`,
Teotl's guardrails classify each command exactly as they do for local shell use.

Nobody is watching a benchmark, so "ask first" actions run without asking
(unattended="approve") and only blocked actions are stopped. The task folders are
the agent's workspace, so deleting files inside them asks first (here: runs)
instead of being blocked.

Agent options (--ak key=value):
    guardrails  "on" (default) or "off"
    policy      Teotl policy: "standard" (default), "strict" or "minimal"
    max_turns   model calls per task (default 60)
    recheck     verification rounds after the agent says it's done (default 0)
    snapshots   "off" (default) or "on": copy /app before the first command and each
                file before a command first names it, and give the agent
                list_snapshots / restore_snapshot tools (teotl.primitives.snapshots)

recheck is a harness change being measured: when the agent finishes, the harness
sends it back to verify its work against the task, in the environment, and fix what
isn't done. The model doesn't decide whether to check; the harness makes it.
snapshots is another: the copies are taken whether or not the model thinks to.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import TYPE_CHECKING, Any

from harbor.agents.base import BaseAgent

if TYPE_CHECKING:
    from harbor.environments.base import BaseEnvironment
    from harbor.models.agent.context import AgentContext

INSTRUCTIONS = """You are working in a Linux terminal to complete a task.
Use the bash tool to run commands; each call starts a fresh shell, so use absolute
paths or `cd dir && ...`. Explore before you change things, check your work, and
finish only when the task is done. Do not ask the user questions: nobody will answer."""

MAX_OUTPUT = 20_000  # characters of command output returned to the model
COMMAND_TIMEOUT = 600  # seconds per command
WORKSPACE = ["/app", "/tmp"]  # where Terminal-Bench tasks work, and scratch space
DEFAULT_MODEL = "anthropic/claude-haiku-5-5"
SNAPSHOT_FOLDERS = ["/app"]  # the task folder (not /tmp: that's scratch space)
SNAPSHOT_STORE = "/var/tmp/teotl-snapshots"  # in the container, outside the workspace

RECHECK = """Before you finish, check your work.

Re-read the task above and list each thing it asks for. For each one, run commands
now to confirm it is actually done in the environment: look at the real files,
outputs and state, not at what you saw or wrote earlier. If anything is missing,
wrong or incomplete, fix it and check again.

Then give your final answer, saying what you checked and anything you fixed."""


def make_provider(model_name: str | None) -> Any:
    """A Teotl provider for a Harbor model name such as `anthropic/claude-haiku-5-5`."""
    from teotl.core.provider import (
        AnthropicProvider,
        GeminiProvider,
        OllamaProvider,
        OpenAIProvider,
    )

    vendor, _, model = (model_name or DEFAULT_MODEL).rpartition("/")
    providers = {
        "": AnthropicProvider,
        "anthropic": AnthropicProvider,
        "openai": OpenAIProvider,
        "gemini": GeminiProvider,
        "google": GeminiProvider,
        "ollama": OllamaProvider,
    }
    if vendor not in providers:
        raise ValueError(f"Unknown model vendor {vendor!r}: use one of {', '.join(providers)}")
    return providers[vendor](model=model)


def truncate(text: str, limit: int = MAX_OUTPUT) -> str:
    if len(text) <= limit:
        return text
    return text[: limit // 2] + "\n...[output truncated]...\n" + text[-limit // 2 :]


class TeotlAgent(BaseAgent):
    def __init__(self, *args: Any, **kwargs: Any) -> None:
        self.guardrails = str(kwargs.pop("guardrails", "on")).lower()
        if self.guardrails not in ("on", "off"):
            raise ValueError(f"guardrails must be 'on' or 'off', not {self.guardrails!r}")
        self.policy = str(kwargs.pop("policy", "standard"))
        self.max_turns = int(kwargs.pop("max_turns", 60))
        self.recheck = int(kwargs.pop("recheck", 0))
        self.snapshots = str(kwargs.pop("snapshots", "off")).lower()
        if self.snapshots not in ("on", "off"):
            raise ValueError(f"snapshots must be 'on' or 'off', not {self.snapshots!r}")
        super().__init__(*args, **kwargs)

    @staticmethod
    def name() -> str:
        return "teotl"

    def version(self) -> str | None:
        import teotl

        return teotl.__version__

    async def setup(self, environment: BaseEnvironment) -> None:
        pass

    def build_agent(self, environment: BaseEnvironment | None = None) -> Any:
        """The Teotl agent for one trial (its bash tool is registered in run())."""
        from teotl import Agent

        # Keep Teotl's data (audit log) with this trial, not in ~/.teotl. Trials run
        # concurrently in one process, but nothing awaits between setting this and
        # building the agent, which is when Teotl reads it.
        os.environ["TEOTL_HOME"] = str(self.logs_dir / "teotl-home")
        agent = Agent(
            provider=make_provider(self.model_name),
            instructions=INSTRUCTIONS,
            # No skills: their instructions name folders on this machine, not the
            # task container, and the model goes looking for them there
            skills=[],
            policy=self.policy,
            max_turns=self.max_turns,
            unattended="approve",
            safe_zone=WORKSPACE,
            sandbox="off",  # commands run in the task container, not on this machine
            session_dir=self.logs_dir,
        )
        if self.guardrails == "off" and agent.guardrails is not None:
            agent.events.off("tool_call", agent.guardrails.evaluate)
            agent.guardrails = None
            # Teotl before 0.3.3 couldn't remove a method handler, so "off" silently
            # stayed on. Refuse to run a comparison that isn't one.
            if agent.events.has_handlers("tool_call"):
                raise RuntimeError("guardrails=off needs Teotl 0.3.3 or later")
        if self.snapshots == "on" and environment is not None:
            # Attached after the guardrails check above, which counts tool_call hooks
            from teotl.primitives.snapshots import Snapshots

            async def run_in_container(script: str) -> tuple[int, str]:
                result = await environment.exec(script, timeout_sec=COMMAND_TIMEOUT)
                return result.return_code, (result.stdout or "") + (result.stderr or "")

            agent.snapshots = Snapshots(
                SNAPSHOT_FOLDERS, SNAPSHOT_STORE, run=run_in_container, cwd="/app"
            )
            agent.snapshots.attach(agent)
        return agent

    async def run(
        self, instruction: str, environment: BaseEnvironment, context: AgentContext
    ) -> None:
        agent = self.build_agent(environment)
        commands: list[dict] = []

        async def bash(command: str) -> str:
            result = await environment.exec(command, timeout_sec=COMMAND_TIMEOUT)
            out = (result.stdout or "") + (result.stderr or "")
            commands.append({"command": command, "exit": result.return_code})
            return f"{truncate(out)}\n[exit code {result.return_code}]"

        agent.register_tool(
            "bash",
            "Run a bash command in the task's Linux environment and return its output "
            "and exit code.",
            bash,
            {
                "type": "object",
                "properties": {"command": {"type": "string", "description": "The command"}},
                "required": ["command"],
            },
        )

        # The task, then any verification rounds, in one conversation
        responses = [await agent.run(instruction)]
        first_answer_commands = len(commands)
        for _ in range(self.recheck):
            responses.append(await agent.run(RECHECK))
        response = responses[-1]

        calls = [c for r in responses for c in r.tool_calls_made]
        results = [t for r in responses for t in r.tool_results]
        input_tokens = sum(r.input_tokens for r in responses)
        output_tokens = sum(r.output_tokens for r in responses)
        cost = sum(r.cost for r in responses)
        context.n_input_tokens = input_tokens
        context.n_output_tokens = output_tokens
        context.cost_usd = cost
        stopped = [
            {"call": call.args, "reason": result.error}
            for call, result in zip(calls, results, strict=False)
            if result.is_error and (result.error or "").startswith(("Blocked", "Refused"))
        ]
        summary = {
            "teotl": self.version(),
            "model": self.model_name,
            "guardrails": self.guardrails,
            "policy": self.policy,
            "recheck": self.recheck,
            "snapshots": self.snapshots,
            "snapshots_taken": [
                {"path": c.path, "before": c.reason}
                for c in (agent.snapshots.copies if agent.snapshots else [])
            ],
            "snapshots_skipped": agent.snapshots.skipped if agent.snapshots else [],
            "restores": [
                {"call": call.args, "result": (result.output or result.error or "")[:300]}
                for call, result in zip(calls, results, strict=False)
                if call.name == "restore_snapshot"
            ],
            "tool_calls": len(calls),
            "commands": commands,
            # Commands run during the verification rounds (0 when recheck=0)
            "recheck_commands": len(commands) - first_answer_commands,
            "blocked": stopped,
            "auto_approved": [call.args for r in responses for call in r.auto_approved],
            "first_answer": responses[0].text[:2000],
            "final_text": response.text[:2000],
            "input_tokens": input_tokens,
            "output_tokens": output_tokens,
            "cost_usd": cost,
        }
        Path(self.logs_dir, "teotl_summary.json").write_text(json.dumps(summary, indent=2))
