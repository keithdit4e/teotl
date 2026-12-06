"""Background jobs: start, check, wait, stop, and the limits the harness enforces."""

import asyncio
import time

import pytest

from teotl.core.agent import Agent
from teotl.core.tools.jobs import Jobs
from teotl.core.types import CompletionResult, ToolCall


@pytest.fixture
def jobs(tmp_path):
    jobs = Jobs(cwd=str(tmp_path), store=str(tmp_path / ".jobs"))
    yield jobs
    if any(j.running for j in jobs.jobs.values()):
        asyncio.run(jobs.stop_all())


@pytest.mark.asyncio
async def test_a_job_runs_in_the_background_and_reports_its_exit_code(jobs, tmp_path):
    began = time.monotonic()
    out = await jobs.start_job("sleep 1; echo built > out.txt; echo done; exit 3", "build")
    assert out.startswith("Started job build") and time.monotonic() - began < 1
    assert "build: running" in await jobs.job_status("build")
    out = await jobs.wait_job("build", 30)
    assert "finished, exit code 3" in out and "done" in out
    assert (tmp_path / "out.txt").read_text() == "built\n"  # ran in cwd


@pytest.mark.asyncio
async def test_wait_returns_when_the_job_ends_not_after_the_full_wait(jobs):
    await jobs.start_job("sleep 1", "short")
    began = time.monotonic()
    await jobs.wait_job("short", 60)
    assert time.monotonic() - began < 10


@pytest.mark.asyncio
async def test_wait_gives_up_after_the_seconds_asked(jobs):
    await jobs.start_job("sleep 30", "long")
    began = time.monotonic()
    out = await jobs.wait_job("long", 2)
    assert "long: running" in out and time.monotonic() - began < 8
    await jobs.stop_job("long")


@pytest.mark.asyncio
async def test_stop_ends_the_job_and_what_it_started(jobs, tmp_path):
    await jobs.start_job("sleep 67 & sleep 67; wait", "server")
    out = await jobs.stop_job("server")
    assert out.startswith("Stopped job server")
    assert "stopped by the agent" in await jobs.job_status("server")
    _, left = await jobs.run("ps -eo pid,args | grep '[s]leep 67' || true")
    assert left.strip() == ""


@pytest.mark.asyncio
async def test_a_job_past_its_time_limit_is_stopped(tmp_path):
    jobs = Jobs(store=str(tmp_path / ".jobs"), max_seconds=1)
    await jobs.start_job("sleep 30", "slow")
    out = await jobs.wait_job("slow", 10)
    assert "over the 1s limit" in out


@pytest.mark.asyncio
async def test_only_so_many_jobs_run_at_once(tmp_path):
    jobs = Jobs(store=str(tmp_path / ".jobs"), max_jobs=1)
    await jobs.start_job("sleep 30", "a")
    out = await jobs.start_job("sleep 30", "b")
    assert out.startswith("Error: 1 jobs are already running (a)")
    await jobs.stop_all()
    assert "Started" in await jobs.start_job("true", "b")


@pytest.mark.asyncio
async def test_bad_names_and_unknown_jobs(jobs):
    assert (await jobs.start_job("true", "no spaces")).startswith("Error")
    await jobs.start_job("true", "x")
    assert "already a job named x" in await jobs.start_job("true", "x")
    assert "no job named 'y'" in await jobs.job_status("y")
    assert (await jobs.start_job("  ")).startswith("Error")


@pytest.mark.asyncio
async def test_job_status_lists_every_job(jobs):
    await jobs.start_job("exit 0", "one")
    await jobs.start_job("sleep 30", "two")
    await jobs.wait_job("one", 10)
    listing = await jobs.job_status()
    assert "one: finished, exit code 0" in listing and "two: running" in listing


@pytest.mark.asyncio
async def test_quotes_and_dollars_reach_the_command_unchanged(jobs, tmp_path):
    await jobs.start_job("""printf '%s' "it's \\$HOME" > q.txt""", "q")
    await jobs.wait_job("q", 10)
    assert (tmp_path / "q.txt").read_text() == "it's $HOME"


# -- in an agent ---------------------------------------------------------------------


class Scripted:
    model = model_name = "scripted"
    context_window = 200_000

    def __init__(self, *steps):
        self.steps = list(steps)
        self.messages = []

    async def complete(self, messages=None, **kwargs):
        self.messages.append(list(messages or []))
        step = self.steps.pop(0) if self.steps else "final"
        if isinstance(step, tuple):
            name, args = step
            call = ToolCall(id=f"t{len(self.messages)}", name=name, args=args)
            return CompletionResult(tool_calls=[call], done=False)
        return CompletionResult(content=step)


@pytest.mark.asyncio
async def test_running_jobs_are_reported_at_the_end_then_stopped(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    jobs = Jobs(cwd=str(tmp_path), store=str(tmp_path / ".jobs"))
    provider = Scripted(("start_job", {"command": "sleep 60", "name": "train"}), "done", "ok")
    agent = Agent(provider=provider, skills=[], safe_zone=[tmp_path], sandbox="off", jobs=jobs)
    response = await agent.run("train it")
    note = provider.messages[2][-1]["content"]  # what the model saw after "done"
    assert note.startswith("Background jobs still running (1)") and "train: running" in note
    assert response.text == "ok"
    assert jobs.jobs["train"].stopped == "stopped because the run ended"


@pytest.mark.asyncio
async def test_jobs_are_stopped_even_when_the_run_is_cancelled(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    jobs = Jobs(cwd=str(tmp_path), store=str(tmp_path / ".jobs"))

    class Hangs(Scripted):
        async def complete(self, messages=None, **kwargs):
            if self.steps:
                return await super().complete(messages=messages, **kwargs)
            await asyncio.sleep(60)

    provider = Hangs(("start_job", {"command": "sleep 60", "name": "train"}))
    agent = Agent(provider=provider, skills=[], safe_zone=[tmp_path], sandbox="off", jobs=jobs)
    with pytest.raises(TimeoutError):
        await asyncio.wait_for(agent.run("train it"), timeout=2)
    assert jobs.jobs["train"].stopped == "stopped because the run ended"


@pytest.mark.asyncio
async def test_start_job_is_judged_like_bash(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    jobs = Jobs(store=str(tmp_path / ".jobs"))
    provider = Scripted(("start_job", {"command": "rm -rf ~"}), "done")
    agent = Agent(provider=provider, skills=[], safe_zone=[tmp_path], sandbox="off", jobs=jobs)
    response = await agent.run("clean")
    (result,) = response.tool_results
    assert result.is_error and "block" in (result.error or "").lower()
    assert jobs.jobs == {}
