"""background_after: slow bash commands move to the background instead of blocking."""

import asyncio
import time

import pytest

from teotl.core.agent import Agent
from teotl.core.tools.jobs import Jobs
from tests.core.test_custom_tools_and_skills import ScriptedProvider, call


@pytest.fixture
def jobs(tmp_path):
    jobs = Jobs(cwd=str(tmp_path), store=str(tmp_path / ".jobs"))
    yield jobs
    if any(j.running for j in jobs.jobs.values()):
        asyncio.run(jobs.stop_all())


@pytest.mark.asyncio
async def test_a_quick_command_returns_its_output_and_leaves_no_job(jobs, tmp_path):
    code, out = await jobs.hand_off("echo hi; echo oops >&2; exit 3", after=10)
    assert code == 3
    assert "hi" in out and "oops" in out
    assert jobs.jobs == {}
    assert list((tmp_path / ".jobs").iterdir()) == []  # its files are removed
    assert jobs.foreground == 1 and jobs.handed_off == 0


@pytest.mark.asyncio
async def test_a_slow_command_is_left_running_as_a_job(jobs):
    began = time.monotonic()
    code, note = await jobs.hand_off("echo started; sleep 3; echo finished", after=1)
    assert time.monotonic() - began < 3
    assert code is None
    assert "background as job cmd1" in note
    assert "started" in note
    assert 'wait_job(name="cmd1")' in note
    assert jobs.jobs["cmd1"].handed_off

    out = await jobs.wait_job("cmd1", 30)
    assert "finished, exit code 0" in out and "finished" in out


@pytest.mark.asyncio
async def test_job_names_do_not_clash(jobs):
    await jobs.start_job("sleep 5", "cmd1")
    _, note = await jobs.hand_off("sleep 5", after=1)
    assert "job cmd2" in note


@pytest.mark.asyncio
async def test_with_every_slot_taken_the_command_runs_in_the_foreground(tmp_path):
    jobs = Jobs(cwd=str(tmp_path), store=str(tmp_path / ".jobs"), max_jobs=1)
    try:
        await jobs.start_job("sleep 5", "busy")
        code, out = await jobs.hand_off("sleep 1.5; echo waited", after=1)
        assert code == 0 and "waited" in out
    finally:
        await jobs.stop_all()


def test_needs_a_runner_or_no_os_sandbox():
    with pytest.raises(ValueError, match="OS sandbox"):
        Agent(provider=ScriptedProvider(), skills=[], sandbox="on", background_after=60)
    with pytest.raises(ValueError, match="at least 1"):
        Agent(provider=ScriptedProvider(), skills=[], sandbox="off", background_after=0)


def test_turns_jobs_on():
    agent = Agent(provider=ScriptedProvider(), skills=[], sandbox="off", background_after=60)
    assert agent.jobs is not None
    assert agent._bash_tool.handoff is not None
    assert "wait_job" in {t.name for t in agent._tools}


@pytest.mark.asyncio
async def test_in_a_run_the_model_gets_the_note_and_the_job_is_stopped_at_the_end(tmp_path):
    provider = ScriptedProvider(call("bash", command="echo begun; sleep 30"))
    agent = Agent(
        provider=provider,
        skills=[],
        sandbox="off",
        unattended="approve",
        safe_zone=[str(tmp_path)],
        background_after=1,
        jobs=Jobs(cwd=str(tmp_path), store=str(tmp_path / ".jobs")),
    )
    began = time.monotonic()
    await agent.run("start it")
    assert time.monotonic() - began < 20

    # The finish check (a job still running) adds a message after the tool result
    results = [
        b
        for m in provider.calls[-1]["messages"]
        if isinstance(m["content"], list)
        for b in m["content"]
        if b.get("type") == "tool_result"
    ]
    text = results[0]["content"]
    assert "background as job cmd1" in text and "begun" in text
    job = agent.jobs.jobs["cmd1"]
    assert not job.running and "the run ended" in job.stopped


@pytest.mark.asyncio
async def test_in_compact_mode_the_note_says_how_to_call_the_tools(tmp_path):
    agent = Agent(
        provider=ScriptedProvider(),
        skills=[],
        sandbox="off",
        background_after=1,
        compact_tools=True,
        jobs=Jobs(cwd=str(tmp_path), store=str(tmp_path / ".jobs")),
    )
    try:
        _, note = await agent.jobs.hand_off("sleep 5", after=1)
        assert 'use_tool(name="wait_job", args={"name": "cmd1"})' in note
    finally:
        await agent.jobs.stop_all()
