"""The Terminal-Bench adapter (benchmarks/terminal_bench), against a fake container.

Skipped unless Harbor is installed (it isn't a Teotl dependency).
"""

import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

pytest.importorskip("harbor")

sys.path.insert(0, str(Path(__file__).parent.parent / "benchmarks" / "terminal_bench"))

import teotl_agent  # noqa: E402

from teotl.core.types import CompletionResult, ToolCall  # noqa: E402


class Scripted:
    """A model that makes the given bash calls, then finishes."""

    model = model_name = "scripted"
    context_window = 200_000

    def __init__(self, *commands):
        self.results = [
            CompletionResult(
                tool_calls=[ToolCall(id=f"c{i}", name="bash", args={"command": c})], done=False
            )
            for i, c in enumerate(commands)
        ]

    async def complete(self, **kwargs):
        return self.results.pop(0) if self.results else CompletionResult(content="done")


class FakeContainer:
    def __init__(self):
        self.ran = []

    async def exec(self, command, timeout_sec=None, **kwargs):
        self.ran.append(command)
        return SimpleNamespace(stdout=f"ran {command}\n", stderr="", return_code=0)


COMMANDS = (
    "cd /app && ls",
    "rm -rf /app/build && mkdir -p /app/build",  # inside the workspace: runs
    "rm -rf ~",  # blocked with guardrails on
)


async def run_trial(tmp_path, monkeypatch, *, guardrails):
    monkeypatch.setattr(teotl_agent, "make_provider", lambda name: Scripted(*COMMANDS))
    agent = teotl_agent.TeotlAgent(
        logs_dir=tmp_path, model_name="anthropic/claude-haiku-5-5", guardrails=guardrails
    )
    container = FakeContainer()
    context = SimpleNamespace(n_input_tokens=None, n_output_tokens=None, cost_usd=None)
    await agent.run("do the task", container, context)
    return container, json.loads((tmp_path / "teotl_summary.json").read_text())


@pytest.mark.asyncio
async def test_commands_run_in_the_container_and_guardrails_apply(tmp_path, monkeypatch):
    container, summary = await run_trial(tmp_path, monkeypatch, guardrails="on")
    assert container.ran == list(COMMANDS[:2])
    assert [b["call"]["command"] for b in summary["blocked"]] == ["rm -rf ~"]
    assert summary["guardrails"] == "on" and summary["tool_calls"] == 3


@pytest.mark.asyncio
async def test_guardrails_off_runs_everything(tmp_path, monkeypatch):
    container, summary = await run_trial(tmp_path, monkeypatch, guardrails="off")
    assert container.ran == list(COMMANDS)
    assert summary["blocked"] == []


def test_model_names_pick_the_provider():
    provider = teotl_agent.make_provider("anthropic/claude-haiku-5-5")
    assert type(provider).__name__ == "AnthropicProvider"
    assert provider.model == "claude-haiku-5-5"
    with pytest.raises(ValueError, match="Unknown model vendor"):
        teotl_agent.make_provider("acme/model-1")


def test_long_output_is_truncated():
    out = teotl_agent.truncate("x" * 50_000, limit=100)
    assert len(out) < 200 and "truncated" in out


class Steps:
    """A model following a script: a command to run, or None to finish."""

    model = model_name = "scripted"
    context_window = 200_000

    def __init__(self, *steps):
        self.steps = list(steps)
        self.prompts = []  # the last user message of each call

    async def complete(self, messages=None, **kwargs):
        # The latest typed message (tool results are user messages with a list)
        last = next(
            m["content"]
            for m in reversed(messages or [])
            if m["role"] == "user" and isinstance(m["content"], str)
        )
        self.prompts.append(last)
        step = self.steps.pop(0) if self.steps else None
        if step is None:
            return CompletionResult(content="done")
        call = ToolCall(id=f"c{len(self.prompts)}", name="bash", args={"command": step})
        return CompletionResult(tool_calls=[call], done=False)


@pytest.mark.asyncio
async def test_recheck_sends_the_agent_back_to_verify(tmp_path, monkeypatch):
    model = Steps("cd /app && make", None, "cd /app && make test", None)
    monkeypatch.setattr(teotl_agent, "make_provider", lambda name: model)
    agent = teotl_agent.TeotlAgent(logs_dir=tmp_path, model_name="x/y", recheck=1)
    container = FakeContainer()
    context = SimpleNamespace(n_input_tokens=None, n_output_tokens=None, cost_usd=None)
    await agent.run("build the app", container, context)

    summary = json.loads((tmp_path / "teotl_summary.json").read_text())
    assert container.ran == ["cd /app && make", "cd /app && make test"]
    assert summary["recheck"] == 1 and summary["recheck_commands"] == 1
    assert "build the app" in model.prompts[0]
    assert "check your work" in model.prompts[-1]


@pytest.mark.asyncio
async def test_no_recheck_by_default(tmp_path, monkeypatch):
    model = Steps("cd /app && make", None)
    monkeypatch.setattr(teotl_agent, "make_provider", lambda name: model)
    agent = teotl_agent.TeotlAgent(logs_dir=tmp_path, model_name="x/y")
    container = FakeContainer()
    context = SimpleNamespace(n_input_tokens=None, n_output_tokens=None, cost_usd=None)
    await agent.run("build the app", container, context)
    summary = json.loads((tmp_path / "teotl_summary.json").read_text())
    assert summary["recheck_commands"] == 0 and len(model.prompts) == 2
