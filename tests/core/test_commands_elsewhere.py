"""When the agent's commands run somewhere else (a runner, a Docker sandbox): bash, the
tools, snapshots and skills work there, and MCP tools say they act on the host."""

import json
import os
import stat

import pytest

from teotl.core.agent import Agent
from teotl.core.tools.bash import BashTool
from teotl.core.tools.os_sandbox import DockerSandbox, SandboxSpec
from teotl.core.types import CompletionResult, ToolCall
from teotl.primitives.integrations.mcp_bridge import HOST_NOTE, MCPTool
from teotl.primitives.skills import registry as skill_registry
from teotl.primitives.skills.registry import SkillRegistry
from teotl.primitives.snapshots import run_here


@pytest.fixture
def skill(tmp_path, monkeypatch):
    """A skill with a script, found through TEOTL_SKILLS_PATH."""
    root = tmp_path / "skills"
    folder = root / "greeter"
    (folder / "scripts").mkdir(parents=True)
    (folder / "SKILL.md").write_text(
        "---\nname: greeter\ndescription: Says hello\n---\nRun scripts/hello.sh\n"
    )
    script = folder / "scripts" / "hello.sh"
    script.write_text("#!/bin/sh\necho hello from the skill\n")
    script.chmod(script.stat().st_mode | stat.S_IXUSR)
    (folder / "__pycache__").mkdir()
    (folder / "__pycache__" / "x.pyc").write_bytes(b"skip me")
    monkeypatch.setenv("TEOTL_SKILLS_PATH", str(root))
    monkeypatch.setenv("TEOTL_HOME", str(tmp_path / ".teotl"))
    return folder


class Elsewhere:
    """A runner: runs commands on this machine, as if somewhere else, and records them."""

    def __init__(self):
        self.ran = []

    async def __call__(self, command):
        self.ran.append(command)
        return await run_here(command)


# -- skills --------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_loaded_skill_is_copied_to_where_commands_run(skill, tmp_path):
    env = tmp_path / "env"
    registry = SkillRegistry(["greeter"], run=Elsewhere(), store=str(env))
    text = await registry.activate("greeter")
    copy = env / "greeter"
    assert text.startswith(f"Skill directory: {copy}\n") and "Run scripts/hello.sh" in text
    assert str(skill) not in text
    _, out = await run_here(f"{copy}/scripts/hello.sh")  # still executable
    assert out == "hello from the skill\n"
    assert not (copy / "__pycache__").exists()
    assert sorted(p.name for p in env.iterdir()) == ["greeter"]  # the archive was removed

    assert (await registry.activate("greeter")).startswith(f"Skill directory: {copy}\n")
    await registry.remove_copies()
    assert not env.exists()
    await registry.activate("greeter")  # loaded again: copied again
    assert (copy / "SKILL.md").exists()


@pytest.mark.asyncio
async def test_a_skill_that_cant_be_copied_says_so(skill, tmp_path, monkeypatch):
    monkeypatch.setattr(skill_registry, "MAX_COPY_BYTES", 10)
    registry = SkillRegistry(["greeter"], run=Elsewhere(), store=str(tmp_path / "env"))
    text = await registry.activate("greeter")
    assert "not available where your commands run" in text and "copy limit" in text
    assert "Run scripts/hello.sh" in text  # the instructions are still there

    async def no_tar(command):
        return (127, "tar: not found") if "tar -xzf" in command else (0, "")

    monkeypatch.setattr(skill_registry, "MAX_COPY_BYTES", 5_000_000)
    registry = SkillRegistry(["greeter"], run=no_tar, store=str(tmp_path / "env2"))
    text = await registry.activate("greeter")
    assert "copying it failed: tar: not found" in text


@pytest.mark.asyncio
async def test_on_this_machine_skills_are_unchanged(skill):
    text = await SkillRegistry(["greeter"]).activate("greeter")
    assert text.startswith(f"Skill directory: {skill}\n")


@pytest.mark.asyncio
async def test_a_staged_copy_for_a_docker_sandbox(skill, tmp_path):
    host = tmp_path / "staged"
    registry = SkillRegistry(["greeter"], stage=lambda: (host, "/teotl-skills"))
    text = await registry.activate("greeter")
    assert text.startswith("Skill directory: /teotl-skills/greeter\n")
    assert (host / "greeter" / "scripts" / "hello.sh").exists()


# -- the agent with a runner ---------------------------------------------------------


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
async def test_bash_and_skills_run_through_the_runner(skill, tmp_path):
    work = tmp_path / "work"
    work.mkdir()
    runner = Elsewhere()
    provider = Scripted(
        ("load_skill", {"name": "greeter"}),
        ("bash", {"command": "pwd"}),
        "done",
    )
    agent = Agent(
        provider=provider,
        skills=["greeter"],
        runner=runner,
        workdir=str(work),
        unattended="approve",
    )
    assert agent.sandbox == "off"
    response = await agent.run("say hello")
    loaded, pwd = response.tool_results
    assert "Skill directory: /tmp/teotl-skills-" in loaded.output
    assert str(work.resolve()).split("/")[-1] in pwd.output
    assert any(c.startswith("if command -v timeout") and "pwd" in c for c in runner.ran)
    await agent.skills.remove_copies()


@pytest.mark.asyncio
async def test_bash_through_a_runner_reports_a_timeout():
    async def timed_out(command):
        return 124, "partial\n"

    out = await BashTool(runner=timed_out, timeout=5).execute("sleep 60")
    assert out == "partial\n\nError: Command timed out after 5 seconds"
    out = await BashTool(runner=Elsewhere(), workdir="/").execute("pwd; exit 3")
    assert out == "Output:\n/\n\n\nExit code: 3"


def test_the_tools_and_snapshots_use_the_runner(tmp_path):
    runner = Elsewhere()
    agent = Agent(
        provider=Scripted(),
        skills=[],
        runner=runner,
        workdir="/app",
        safe_zone=["/app"],
        snapshots=True,
        edit_tool=True,
        jobs=True,
        terminals=True,
        view_image=True,
        python_session=True,
    )
    for tool in (agent.jobs, agent.terminals, agent.images, agent.python_session):
        assert tool.run is runner and tool.cwd == "/app"
    assert agent.snapshots.roots == ["/app"] and agent.snapshots.run is runner
    assert agent.snapshots.store.startswith("/var/tmp/teotl-snapshots/")
    with pytest.raises(ValueError, match="can't be used with a runner"):
        Agent(provider=Scripted(), skills=[], runner=runner, sandbox="docker")


# -- Docker sandbox ------------------------------------------------------------------


def test_one_shot_docker_sandbox_mounts_the_skills_read_only(skill, tmp_path):
    agent = Agent(provider=Scripted(), skills=["greeter"], sandbox="docker")
    host = tmp_path / ".teotl" / "sandbox-skills"
    assert agent.os_sandbox.read_only == [(host, "/teotl-skills")] and host.is_dir()
    spec = agent.os_sandbox.spec(tmp_path)
    args = DockerSandbox().arguments(spec, "x")
    assert f"{host}:/teotl-skills:ro" in args
    assert SandboxSpec(writable=[], cwd=tmp_path).read_only == []  # none by default


@pytest.mark.asyncio
async def test_a_docker_session_gets_the_skills_in_its_exchange_folder(skill, tmp_path):
    agent = Agent(
        provider=Scripted(), skills=["greeter"], sandbox="docker", sandbox_session="agent"
    )
    agent.os_sandbox._backend, agent.os_sandbox._resolved = DockerSandbox(), True
    text = await agent.skills.activate("greeter")
    assert text.startswith("Skill directory: /teotl-io/skills/greeter\n")
    io_host = agent.os_sandbox._session.io_host
    assert (io_host / "skills" / "greeter" / "scripts" / "hello.sh").exists()
    assert agent.os_sandbox.read_only == []  # no new mount: the session's settings are unchanged


# -- MCP -----------------------------------------------------------------------------


def _bridge(agent):
    bridge = agent.mcp
    tool = MCPTool(server="files", name="read", description="Read a file", schema={}, risk="low")
    bridge.tools = {"files": [tool]}
    bridge._sessions["files"] = object()  # connected, as far as discover is concerned
    bridge.refresh_seconds = 0  # don't re-read the list
    return bridge


@pytest.mark.asyncio
async def test_mcp_tools_say_they_act_on_the_host(tmp_path, monkeypatch):
    monkeypatch.setenv("TEOTL_HOME", str(tmp_path / ".teotl"))
    servers = {"files": {"command": "files-server"}, "web": {"url": "https://example.test/mcp"}}
    agent = Agent(
        provider=Scripted(), skills=[], runner=Elsewhere(), mcp_servers=servers, mcp_review="off"
    )
    bridge = _bridge(agent)
    assert bridge.host_note == HOST_NOTE and bridge.local_servers() == ["files"]
    discover = bridge.get_tools()[0]
    assert "Local servers (files): It runs on the host machine" in discover.description
    listed = await bridge.discover("files")
    assert "Note: It runs on the host machine" in listed and "- read: Read a file" in listed
    assert "Note:" not in bridge._where("web")

    bridge.mode = "full"
    (full,) = bridge.get_tools()
    assert full.description.startswith("[files, on the host] Read a file It runs on the host")

    # The audit entry records it
    from teotl.core.types import EventResult

    engine = agent.guardrails
    assert engine.mcp_on_host == {"files"}
    call = ToolCall(id="1", name="mcp_execute", args={"server": "files", "tool": "read"})
    await engine.evaluate(EventResult(data=call))
    entry = json.loads(engine.audit.path.read_text().splitlines()[-1])
    assert entry["details"]["runs_on"] == "host"


def test_without_a_runner_mcp_is_unchanged(tmp_path, monkeypatch):
    monkeypatch.setenv("TEOTL_HOME", str(tmp_path / ".teotl"))
    agent = Agent(provider=Scripted(), skills=[], mcp_servers={"files": {"command": "x"}})
    bridge = _bridge(agent)
    assert bridge.host_note is None and agent.guardrails.mcp_on_host == set()
    assert "host" not in bridge.get_tools()[0].description
    assert os.environ["TEOTL_HOME"].endswith(".teotl")
