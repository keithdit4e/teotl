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
    snapshots   "off" (default) or "on": copy /app before the first command and each
                file before a command first names it, and give the agent
                list_snapshots / restore_snapshot tools (teotl.primitives.snapshots)
    finish_report  "off" (default) or "on": when the agent says it's done, show it a
                diff of /app against the start copy and any credentials left, once
                (teotl.primitives.finish_report; turns snapshots on)
    edit_tool   "off" (default) or "on": an edit_file tool that replaces exact text
                (teotl.core.tools.edit)
    jobs        "off" (default) or "on": start_job / job_status / wait_job / stop_job
                for long commands, run in the background in the container
                (teotl.core.tools.jobs)
    background_after  seconds (default 0 = off): run every bash command as a job, and
                leave one still running after this long in the background, giving the
                agent its output so far and the job's name (Jobs.hand_off; turns jobs on)
    terminals   "off" (default) or "on": terminal_open / terminal_send / terminal_read /
                terminal_close, sessions that stay open in the container for
                interactive programs (teotl.core.tools.terminals). No password typing.
    view_image  "off" (default) or "on": view_image, so the model can look at an image
                file or a video frame in the container (teotl.core.tools.images)
    python_session  "off" (default) or "on": a python tool whose code runs in a Python
                session that stays open in the container, so variables persist between
                calls (teotl.core.tools.python_session)
    compact_tools  "off" (default) or "on": offer the tools above through more_tools /
                use_tool instead of sending every schema on every call
                (teotl.core.tools.compact)

These are harness changes, not prompt tips: the copies, the report and the edit
rules apply whether or not the model thinks to.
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
SNAPSHOT_STORE = "/var/tmp/teotl-snapshots"
JOB_STORE = "/var/tmp/teotl-jobs"  # job logs, also outside /app
TERMINAL_STORE = "/var/tmp/teotl-terminals"  # session logs, also outside /app
IMAGE_STORE = "/var/tmp/teotl-images"  # converted images and video frames
PYTHON_STORE = "/var/tmp/teotl-python"  # the Python session's code and output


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


def _on_off(value: Any, name: str) -> str:
    value = str(value).lower()
    if value not in ("on", "off"):
        raise ValueError(f"{name} must be 'on' or 'off', not {value!r}")
    return value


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
        self.snapshots = str(kwargs.pop("snapshots", "off")).lower()
        if self.snapshots not in ("on", "off"):
            raise ValueError(f"snapshots must be 'on' or 'off', not {self.snapshots!r}")
        self.finish_report = _on_off(kwargs.pop("finish_report", "off"), "finish_report")
        self.edit_tool = _on_off(kwargs.pop("edit_tool", "off"), "edit_tool")
        self.jobs = _on_off(kwargs.pop("jobs", "off"), "jobs")
        self.job_tools: Any = None
        self.background_after = int(kwargs.pop("background_after", 0))
        if self.background_after < 0:
            raise ValueError("background_after must be 0 (off) or a number of seconds")
        if self.background_after:
            self.jobs = "on"
        self.terminals = _on_off(kwargs.pop("terminals", "off"), "terminals")
        self.terminal_tools: Any = None
        self.view_image = _on_off(kwargs.pop("view_image", "off"), "view_image")
        self.image_tool: Any = None
        self.python_session = _on_off(kwargs.pop("python_session", "off"), "python_session")
        self.python_tool: Any = None
        self.compact_tools = _on_off(kwargs.pop("compact_tools", "off"), "compact_tools")
        if self.finish_report == "on":
            self.snapshots = "on"  # the diff is against the start snapshot
        self.report: Any = None
        self.report_log: list[dict] = []
        self._commands: list[dict] = []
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
            # No skills: help aimed at the tasks is against the benchmark's rules.
            # (With Agent(runner=...), a skill would be copied into the container.)
            skills=[],
            policy=self.policy,
            max_turns=self.max_turns,
            unattended="approve",
            safe_zone=WORKSPACE,
            sandbox="off",  # commands run in the task container, not on this machine
            session_dir=self.logs_dir,
            compact_tools=self.compact_tools == "on",
        )
        if self.guardrails == "off" and agent.guardrails is not None:
            agent.events.off("tool_call", agent.guardrails.evaluate)
            agent.guardrails = None
            # Teotl before 0.3.3 couldn't remove a method handler, so "off" silently
            # stayed on. Refuse to run a comparison that isn't one.
            if agent.events.has_handlers("tool_call"):
                raise RuntimeError("guardrails=off needs Teotl 0.3.3 or later")
        if environment is None:
            return agent

        async def run_in_container(script: str) -> tuple[int, str]:
            result = await environment.exec(script, timeout_sec=COMMAND_TIMEOUT)
            return result.return_code, (result.stdout or "") + (result.stderr or "")

        if self.snapshots == "on":
            # Attached after the guardrails check above, which counts tool_call hooks
            from teotl.primitives.snapshots import Snapshots

            agent.snapshots = Snapshots(
                SNAPSHOT_FOLDERS, SNAPSHOT_STORE, run=run_in_container, cwd="/app"
            )
            agent.snapshots.attach(agent)
        if self.finish_report == "on":
            from teotl.primitives.finish_report import FinishReport

            report = self.report = FinishReport(agent.snapshots)
            self.report_log = []

            async def check(final_text: str) -> str | None:
                # Logged so a run shows what the report said and what the agent did next
                note = await report.check(final_text)
                if note:
                    self.report_log.append(
                        {
                            "commands_before": len(self._commands),
                            "answer_before": final_text[:1000],
                            "text": note[:6000],
                        }
                    )
                return note

            agent.add_finish_check(check)
        if self.edit_tool == "on":
            from teotl.core.tools.edit import EditTool

            EditTool(run=run_in_container, cwd="/app").attach(agent)
        if self.jobs == "on":
            from teotl.core.tools.jobs import Jobs

            self.job_tools = Jobs(run=run_in_container, cwd="/app", store=JOB_STORE)
            agent.jobs = self.job_tools
            self.job_tools.attach(agent)
        if self.terminals == "on":
            from teotl.core.tools.terminals import Terminals

            self.terminal_tools = Terminals(run=run_in_container, cwd="/app", store=TERMINAL_STORE)
            agent.terminals = self.terminal_tools
            self.terminal_tools.attach(agent)
        if self.view_image == "on":
            from teotl.core.tools.images import ViewImage

            self.image_tool = ViewImage(run=run_in_container, cwd="/app", store=IMAGE_STORE)
            agent.images = self.image_tool
            self.image_tool.attach(agent)
        if self.python_session == "on":
            from teotl.core.tools.python_session import PythonSession

            self.python_tool = PythonSession(run=run_in_container, cwd="/app", store=PYTHON_STORE)
            agent.python_session = self.python_tool
            self.python_tool.attach(agent)
        return agent

    async def run(
        self, instruction: str, environment: BaseEnvironment, context: AgentContext
    ) -> None:
        commands: list[dict] = []
        self._commands = commands
        agent = self.build_agent(environment)

        async def bash(command: str) -> str:
            if self.background_after and self.job_tools is not None:
                code, out = await self.job_tools.hand_off(command, self.background_after)
                commands.append({"command": command, "exit": code})
                if code is None:  # still running: the note names the job
                    return truncate(out)
                return f"{truncate(out)}\n[exit code {code}]"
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

        # Count usage as it happens, so a run that times out still reports it
        usage = {
            "input": 0,
            "output": 0,
            "cost": 0.0,
            "calls": 0,
            "cache_read": 0,
            "cache_write": 0,
        }
        complete = agent.provider.complete

        async def counted(**kwargs: Any) -> Any:
            result = await complete(**kwargs)
            got = result.usage or {}
            fresh = got.get("input_tokens", 0) or 0
            read = got.get("cache_read_input_tokens", 0) or 0
            write = got.get("cache_creation_input_tokens", 0) or 0
            out = got.get("output_tokens", 0) or 0
            usage["calls"] += 1
            usage["input"] += fresh + read + write
            usage["cache_read"] += read
            usage["cache_write"] += write
            usage["output"] += out
            # Cache reads cost 0.1x the input price, cache writes 1.25x
            usage["cost"] += agent._call_cost(fresh + 0.1 * read + 1.25 * write, out)
            return result

        agent.provider.complete = counted
        response = None
        stopped_by = None
        try:
            response = await agent.run(instruction)
        except BaseException as e:  # Harbor cancels the run when the agent times out
            stopped_by = type(e).__name__
            raise
        finally:
            context.n_input_tokens = usage["input"]
            context.n_output_tokens = usage["output"]
            context.cost_usd = usage["cost"]
            self._write_summary(agent, response, commands, usage, stopped_by)

    def _write_summary(
        self,
        agent: Any,
        response: Any,
        commands: list[dict],
        usage: dict,
        stopped_by: str | None,
    ) -> None:
        calls = response.tool_calls_made if response else []
        results = response.tool_results if response else []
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
            "snapshots": self.snapshots,
            # Set when the run didn't finish (e.g. CancelledError on a timeout): tool
            # call details below are then missing, but commands and usage are complete
            "stopped_by": stopped_by,
            "finish_report": self.finish_report,
            "finish_reports_sent": self.report.sent if self.report else 0,
            "finish_report_log": [
                {**entry, "commands_after": len(commands) - entry["commands_before"]}
                for entry in self.report_log
            ],
            "edit_tool": self.edit_tool,
            "edits": sum(1 for call in calls if call.name == "edit_file"),
            "jobs": self.jobs,
            "jobs_started": self.job_tools.summary() if self.job_tools else [],
            "background_after": self.background_after,
            "commands_handed_off": self.job_tools.handed_off if self.job_tools else 0,
            "terminals": self.terminals,
            "terminal_sessions": self.terminal_tools.summary() if self.terminal_tools else [],
            "view_image": self.view_image,
            "images_viewed": self.image_tool.viewed if self.image_tool else [],
            "python_session": self.python_session,
            "compact_tools": self.compact_tools,
            "python_calls": self.python_tool.summary() if self.python_tool else {},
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
            "tool_calls": len(calls) if response else len(commands),
            "commands": commands,
            "blocked": stopped,
            "auto_approved": [call.args for call in response.auto_approved] if response else [],
            "final_text": response.text[:2000] if response else "",
            "model_calls": usage["calls"],
            "input_tokens": usage["input"],
            "cache_read_tokens": usage["cache_read"],
            "cache_write_tokens": usage["cache_write"],
            "output_tokens": usage["output"],
            "cost_usd": usage["cost"],
        }
        Path(self.logs_dir, "teotl_summary.json").write_text(json.dumps(summary, indent=2))
