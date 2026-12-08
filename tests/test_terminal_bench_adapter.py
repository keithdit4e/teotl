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


class LocalContainer:
    """Runs commands on this machine, with /app and the snapshot store mapped to
    temporary folders, so snapshots really copy and restore files."""

    def __init__(self, tmp_path):
        self.app, self.store = tmp_path / "app", tmp_path / "store"
        self.app.mkdir()
        self.ran = []

    def _map(self, text, back=False):
        import re

        if back:
            return text.replace(str(self.store), teotl_agent.SNAPSHOT_STORE).replace(
                str(self.app), "/app"
            )
        text = text.replace(teotl_agent.SNAPSHOT_STORE, str(self.store))
        # /app as a path of its own, not the end of .../start/app inside the store
        return re.sub(r"(?<![\w/.-])/app", str(self.app), text)

    async def exec(self, command, timeout_sec=None, **kwargs):
        import asyncio

        self.ran.append(command)
        process = await asyncio.create_subprocess_exec(
            "/bin/sh", "-c", self._map(command), stdout=-1, stderr=-1
        )
        out, err = await process.communicate()
        return SimpleNamespace(
            stdout=self._map(out.decode(), back=True),
            stderr=err.decode(),
            return_code=process.returncode,
        )


class Calls(Scripted):
    """A model that makes the given (tool, args) calls, then finishes."""

    def __init__(self, *calls):
        self.results = [
            CompletionResult(tool_calls=[ToolCall(id=f"c{i}", name=n, args=a)], done=False)
            for i, (n, a) in enumerate(calls)
        ]


@pytest.mark.asyncio
async def test_snapshots_restore_what_a_command_destroyed(tmp_path, monkeypatch):
    container = LocalContainer(tmp_path)
    (container.app / "data.db").write_text("rows")
    (container.app / "data.db-wal").write_text("more rows")
    model = Calls(
        ("bash", {"command": "cd /app && rm -f data.db-wal && echo gone > data.db"}),
        ("restore_snapshot", {"path": "/app/data.db"}),
    )
    monkeypatch.setattr(teotl_agent, "make_provider", lambda name: model)
    agent = teotl_agent.TeotlAgent(logs_dir=tmp_path / "logs", model_name="x/y", snapshots="on")
    context = SimpleNamespace(n_input_tokens=None, n_output_tokens=None, cost_usd=None)
    await agent.run("fix the data", container, context)

    summary = json.loads((tmp_path / "logs" / "teotl_summary.json").read_text())
    assert (container.app / "data.db").read_text() == "rows"
    assert (container.app / "data.db-wal").read_text() == "more rows"
    assert [s["path"] for s in summary["snapshots_taken"]] == ["/app", "/app/data.db"]
    assert summary["restores"][0]["result"].startswith("Restored /app/data.db")
    # Snapshot copies ran in the container before the agent's command
    assert teotl_agent.SNAPSHOT_STORE in container.ran[0]


@pytest.mark.asyncio
async def test_snapshots_off_by_default(tmp_path, monkeypatch):
    container, summary = await run_trial(tmp_path, monkeypatch, guardrails="on")
    assert summary["snapshots"] == "off" and summary["snapshots_taken"] == []
    assert not any(teotl_agent.SNAPSHOT_STORE in c for c in container.ran)


class Steps:
    """A model following a script: (tool, args) to call a tool, or text to answer."""

    model = model_name = "scripted"
    context_window = 200_000

    def __init__(self, *steps):
        self.steps = list(steps)
        self.prompts = []

    async def complete(self, messages=None, **kwargs):
        self.prompts.append((messages or [])[-1]["content"])
        step = self.steps.pop(0) if self.steps else "done"
        if isinstance(step, str):
            return CompletionResult(content=step)
        name, args = step
        call = ToolCall(id=f"c{len(self.prompts)}", name=name, args=args)
        return CompletionResult(tool_calls=[call], done=False)


@pytest.mark.asyncio
async def test_finish_report_and_edit_tool_in_the_container(tmp_path, monkeypatch):
    container = LocalContainer(tmp_path)
    (container.app / "run.sh").write_text("git clone https://SECRET@github.com/x.git\n")
    model = Steps(
        ("bash", {"command": "cd /app && sed -i.bak 's#https://SECRET@#https://X@#' run.sh"}),
        "all done",
        ("edit_file", {"path": "/app/run.sh", "old_text": "X@", "new_text": "<token>@"}),
        ("bash", {"command": "rm /app/run.sh.bak"}),
        "fixed",
    )
    monkeypatch.setattr(teotl_agent, "make_provider", lambda name: model)
    agent = teotl_agent.TeotlAgent(
        logs_dir=tmp_path / "logs", model_name="x/y", finish_report="on", edit_tool="on"
    )
    context = SimpleNamespace(n_input_tokens=None, n_output_tokens=None, cost_usd=None)
    await agent.run("remove the secret", container, context)

    summary = json.loads((tmp_path / "logs" / "teotl_summary.json").read_text())
    report = model.prompts[2]  # what the model saw after "all done"
    assert "Files changed in /app since the start (2)" in report
    assert "/app/run.sh.bak" in report  # the leftover backup file shows up
    assert (container.app / "run.sh").read_text() == "git clone https://<token>@github.com/x.git\n"
    assert summary["snapshots"] == "on" and summary["finish_reports_sent"] == 1
    assert summary["edits"] == 1 and summary["final_text"] == "fixed"
    (entry,) = summary["finish_report_log"]  # what the report said and what came next
    assert entry["answer_before"] == "all done" and "/app/run.sh.bak" in entry["text"]
    assert entry["commands_before"] == 1 and entry["commands_after"] == 1


@pytest.mark.asyncio
async def test_a_run_that_times_out_still_writes_its_summary(tmp_path, monkeypatch):
    import asyncio

    class Hangs(Steps):
        model = model_name = "claude-haiku-5-5"  # priced, so cost is counted

        async def complete(self, messages=None, **kwargs):
            if self.steps:
                result = await super().complete(messages=messages, **kwargs)
                result.usage = {"input_tokens": 1000, "output_tokens": 100}
                return result
            await asyncio.sleep(60)  # a request that never comes back

    container = LocalContainer(tmp_path)
    monkeypatch.setattr(
        teotl_agent, "make_provider", lambda name: Hangs(("bash", {"command": "ls /app"}))
    )
    agent = teotl_agent.TeotlAgent(
        logs_dir=tmp_path / "logs", model_name="anthropic/claude-haiku-5-5"
    )
    context = SimpleNamespace(n_input_tokens=None, n_output_tokens=None, cost_usd=None)
    with pytest.raises(TimeoutError):
        await asyncio.wait_for(agent.run("look", container, context), timeout=1)

    summary = json.loads((tmp_path / "logs" / "teotl_summary.json").read_text())
    assert summary["stopped_by"] == "CancelledError"
    assert summary["commands"][0]["command"] == "ls /app" and summary["tool_calls"] == 1
    assert summary["input_tokens"] == 1000 and context.n_input_tokens == 1000
    assert summary["cost_usd"] > 0 and context.cost_usd == summary["cost_usd"]


@pytest.mark.asyncio
async def test_jobs_run_in_the_container(tmp_path, monkeypatch):
    container = LocalContainer(tmp_path)
    monkeypatch.setattr(teotl_agent, "JOB_STORE", str(tmp_path / "jobs"))
    model = Steps(
        ("start_job", {"command": "sleep 1; echo built > /app/out.txt", "name": "build"}),
        ("wait_job", {"name": "build", "seconds": 30}),
        "done",
    )
    monkeypatch.setattr(teotl_agent, "make_provider", lambda name: model)
    agent = teotl_agent.TeotlAgent(logs_dir=tmp_path / "logs", model_name="x/y", jobs="on")
    context = SimpleNamespace(n_input_tokens=None, n_output_tokens=None, cost_usd=None)
    await agent.run("build it", container, context)

    assert "finished, exit code 0" in model.prompts[2][0]["content"]  # wait_job's result
    assert (container.app / "out.txt").read_text() == "built\n"
    summary = json.loads((tmp_path / "logs" / "teotl_summary.json").read_text())
    (job,) = summary["jobs_started"]
    assert summary["jobs"] == "on" and job["name"] == "build" and job["exit_code"] == 0


@pytest.mark.asyncio
async def test_terminal_sessions_run_in_the_container(tmp_path, monkeypatch):
    container = LocalContainer(tmp_path)
    monkeypatch.setattr(teotl_agent, "TERMINAL_STORE", str(tmp_path / "terms"))
    model = Steps(
        ("terminal_open", {"name": "sh"}),
        ("terminal_send", {"name": "sh", "text": "x=41; echo $((x+1)) > out.txt"}),
        "done",
    )
    monkeypatch.setattr(teotl_agent, "make_provider", lambda name: model)
    agent = teotl_agent.TeotlAgent(logs_dir=tmp_path / "logs", model_name="x/y", terminals="on")
    context = SimpleNamespace(n_input_tokens=None, n_output_tokens=None, cost_usd=None)
    await agent.run("write it", container, context)

    assert (container.app / "out.txt").read_text() == "42\n"
    summary = json.loads((tmp_path / "logs" / "teotl_summary.json").read_text())
    (session,) = summary["terminal_sessions"]
    assert summary["terminals"] == "on" and session["name"] == "sh"
    assert session["closed"] == "closed because the run ended"


@pytest.mark.asyncio
async def test_view_image_reads_from_the_container(tmp_path, monkeypatch):
    from tests.core.test_view_image import png

    container = LocalContainer(tmp_path)
    (container.app / "chart.png").write_bytes(png(4, 3))
    model = Steps(("view_image", {"path": "/app/chart.png"}), "done")
    monkeypatch.setattr(teotl_agent, "make_provider", lambda name: model)
    agent = teotl_agent.TeotlAgent(logs_dir=tmp_path / "logs", model_name="x/y", view_image="on")
    context = SimpleNamespace(n_input_tokens=None, n_output_tokens=None, cost_usd=None)
    await agent.run("look", container, context)

    result = model.prompts[1][0]  # the tool result the model got
    assert result["content"][-1]["type"] == "image"
    summary = json.loads((tmp_path / "logs" / "teotl_summary.json").read_text())
    (viewed,) = summary["images_viewed"]
    assert summary["view_image"] == "on" and viewed["label"] == "chart.png (4x3)"


@pytest.mark.asyncio
async def test_python_session_runs_in_the_container(tmp_path, monkeypatch):
    container = LocalContainer(tmp_path)
    monkeypatch.setattr(teotl_agent, "PYTHON_STORE", str(tmp_path / "py"))
    model = Steps(
        ("python", {"code": "x = 41"}),
        # relative: the fake container maps /app in commands, not inside the encoded code
        ("python", {"code": "open('out.txt', 'w').write(str(x + 1))"}),
        "done",
    )
    monkeypatch.setattr(teotl_agent, "make_provider", lambda name: model)
    agent = teotl_agent.TeotlAgent(
        logs_dir=tmp_path / "logs", model_name="x/y", python_session="on"
    )
    context = SimpleNamespace(n_input_tokens=None, n_output_tokens=None, cost_usd=None)
    await agent.run("compute", container, context)

    assert (container.app / "out.txt").read_text() == "42"
    summary = json.loads((tmp_path / "logs" / "teotl_summary.json").read_text())
    assert summary["python_session"] == "on" and summary["python_calls"]["calls"] == 2
    assert not (tmp_path / "py").exists()  # closed at the end of the run
