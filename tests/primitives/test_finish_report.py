"""The finish report: a diff against the start snapshot and credentials left over."""

import pytest

from teotl.core.agent import Agent
from teotl.core.types import CompletionResult, EventResult, ToolCall
from teotl.primitives.finish_report import FinishReport
from teotl.primitives.snapshots import Snapshots

# Built at runtime so this file doesn't itself look like it holds credentials
HF_TOKEN = "hf_" + "abcdefghijklmnopqrstuvwxyz0123456789AB"
AWS_KEY = "AKIA" + "ABCDEFGHIJKLMNOP"


@pytest.fixture
def app(tmp_path):
    folder = tmp_path / "app"
    folder.mkdir()
    (folder / "run.sh").write_text("git clone https://SECRET@github.com/x.git\n")
    (folder / "config.json").write_text(f'{{"token": "{HF_TOKEN}"}}\n')
    return folder


async def started(app, tmp_path) -> Snapshots:
    snaps = Snapshots([str(app)], str(tmp_path / "store"), cwd=str(app))
    await snaps.before_tool_call(EventResult(data=ToolCall(id="1", name="bash", args={})))
    return snaps


@pytest.mark.asyncio
async def test_the_diff_shows_an_extra_change(app, tmp_path):
    report = FinishReport(await started(app, tmp_path), credentials=False)
    # The secret replaced, and quotes added that nobody asked for
    (app / "run.sh").write_text("git clone 'https://<token>@github.com/x.git'\n")
    text = await report.check("done")
    assert f"Files changed in {app} since the start (1):\n  {app}/run.sh" in text
    assert "-git clone https://SECRET@github.com/x.git" in text
    assert "+git clone 'https://<token>@github.com/x.git'" in text
    assert str(tmp_path / "store") not in text  # paths shown as the workspace's


@pytest.mark.asyncio
async def test_credentials_left_are_listed_masked(app, tmp_path):
    report = FinishReport(await started(app, tmp_path))
    (app / "notes.txt").write_text(f"aws key {AWS_KEY}\n")
    text = await report.check("done")
    assert f"{app}/config.json:1: hf_abcde... (41 characters) (Hugging Face token)" in text
    assert f"{app}/notes.txt:1: AKIAABCD... (20 characters) (AWS access key)" in text
    assert HF_TOKEN not in text and AWS_KEY not in text


@pytest.mark.asyncio
async def test_nothing_to_report_sends_nothing(tmp_path):
    folder = tmp_path / "app"
    folder.mkdir()
    (folder / "a.txt").write_text("plain\n")
    report = FinishReport(await started(folder, tmp_path))
    assert await report.check("done") is None


@pytest.mark.asyncio
async def test_private_keys_and_git_internals_are_not_reported(app, tmp_path):
    (app / "config.json").unlink()
    report = FinishReport(await started(app, tmp_path))
    (app / "server.key").write_text(
        "-----BEGIN PRIVATE KEY-----\nMIIabc\n-----END PRIVATE KEY-----\n"
    )
    (app / ".git").mkdir()
    (app / ".git" / "config").write_text(f"token={HF_TOKEN}\n")
    text = await report.check("done")
    assert "server.key" in text  # a new file, in the diff
    assert "look like credentials" not in text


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
            return CompletionResult(tool_calls=[ToolCall(id="t", name=name, args=args)], done=False)
        return CompletionResult(content=step)


@pytest.mark.asyncio
async def test_the_agent_gets_the_report_once_and_can_fix_things(app, tmp_path, monkeypatch):
    monkeypatch.chdir(app)
    provider = Scripted(
        ("bash", {"command": f"printf 'git clone https://x@github.com/x.git\\n' > {app}/run.sh"}),
        "first answer",
        ("edit_file", {"path": f"{app}/config.json", "old_text": HF_TOKEN, "new_text": "<t>"}),
        "second answer",
    )
    agent = Agent(
        provider=provider,
        skills=[],
        safe_zone=[app],
        sandbox="off",
        snapshots=True,
        finish_report=True,
        edit_tool=True,
    )
    async with agent:
        response = await agent.run("clean up")
    assert response.text == "second answer"
    report = provider.messages[2][-1]["content"]  # what the model saw after "first answer"
    assert report.startswith("Before you finish, the harness checked the workspace")
    assert f"{app}/run.sh" in report and "Hugging Face token" in report
    assert (app / "config.json").read_text() == '{"token": "<t>"}\n'
    assert len(provider.messages) == 4  # no second report after "second answer"


def test_finish_report_needs_snapshots():
    with pytest.raises(ValueError, match="needs snapshots"):
        Agent(provider=Scripted(), skills=[], finish_report=True)


@pytest.mark.asyncio
async def test_a_broken_finish_check_doesnt_stop_the_agent():
    agent = Agent(provider=Scripted("answer"), skills=[])

    def broken(text):
        raise RuntimeError("boom")

    agent.add_finish_check(broken)
    response = await agent.run("go")
    assert response.text == "answer"
