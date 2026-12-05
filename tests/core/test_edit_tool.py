"""edit_file: replace exact text, here or through a runner (as in a container)."""

import pytest

from teotl.core.tools.edit import CHUNK, EditTool
from teotl.primitives.snapshots import run_here


@pytest.fixture(params=["here", "runner"])
def tool(request, tmp_path):
    return EditTool(run=run_here if request.param == "runner" else None, cwd=str(tmp_path))


@pytest.mark.asyncio
async def test_replaces_exactly_the_text_given(tool, tmp_path):
    f = tmp_path / "run.sh"
    f.write_text("git clone https://TOKEN@github.com/x.git\necho done\n")
    out = await tool.edit(str(f), "TOKEN", "<your-github-token>")
    assert out.startswith(f"Edited {f}: replaced 1")
    assert f.read_text() == "git clone https://<your-github-token>@github.com/x.git\necho done\n"
    assert "1  git clone https://<your-github-token>@" in out  # numbered snippet


@pytest.mark.asyncio
async def test_text_that_appears_twice_needs_more_context_or_replace_all(tool, tmp_path):
    f = tmp_path / "a.env"
    f.write_text("KEY=1\nKEY=1\n")
    out = await tool.edit(str(f), "KEY=1", "KEY=2")
    assert out.startswith("Error:") and "2 times" in out
    assert f.read_text() == "KEY=1\nKEY=1\n"
    out = await tool.edit(str(f), "KEY=1", "KEY=2", replace_all=True)
    assert "replaced 2" in out and f.read_text() == "KEY=2\nKEY=2\n"


@pytest.mark.asyncio
async def test_missing_text_changes_nothing(tool, tmp_path):
    f = tmp_path / "a.py"
    f.write_text("x = 1\n")
    out = await tool.edit(str(f), "x  = 1", "x = 2")
    assert out.startswith("Error: old_text was not found")
    assert f.read_text() == "x = 1\n"


@pytest.mark.asyncio
async def test_empty_old_text_creates_a_file_but_wont_overwrite_one(tool, tmp_path):
    new = tmp_path / "sub" / "new.txt"
    assert (await tool.edit(str(new), "", "hello\n")).startswith(f"Created {new}")
    assert new.read_text() == "hello\n"
    assert (await tool.edit(str(new), "", "bye\n")).startswith("Error:")
    assert new.read_text() == "hello\n"


@pytest.mark.asyncio
async def test_relative_paths_use_the_working_folder(tool, tmp_path):
    (tmp_path / "rel.txt").write_text("a\n")
    await tool.edit("rel.txt", "a", "b")
    assert (tmp_path / "rel.txt").read_text() == "b\n"


@pytest.mark.asyncio
async def test_keeps_the_files_mode(tool, tmp_path):
    f = tmp_path / "s.sh"
    f.write_text("echo a\n")
    f.chmod(0o755)
    await tool.edit(str(f), "a", "b")
    assert f.stat().st_mode & 0o777 == 0o755


@pytest.mark.asyncio
async def test_quotes_dollars_and_unicode_survive(tool, tmp_path):
    f = tmp_path / "q.txt"
    f.write_text("say 'hi' \"$HOME\" `x` café\n")
    await tool.edit(str(f), "café", "naïve $(rm -rf ~) 'ok'")
    assert f.read_text() == "say 'hi' \"$HOME\" `x` naïve $(rm -rf ~) 'ok'\n"


@pytest.mark.asyncio
async def test_a_file_bigger_than_one_command_is_written_in_chunks(tmp_path):
    tool = EditTool(run=run_here)
    f = tmp_path / "big.txt"
    body = "line of text\n" * (CHUNK // 6)  # base64 well over one chunk
    f.write_text("START\n" + body)
    await tool.edit(str(f), "START", "BEGIN")
    assert f.read_text() == "BEGIN\n" + body


@pytest.mark.asyncio
async def test_binary_and_missing_files_are_refused(tool, tmp_path):
    b = tmp_path / "x.bin"
    b.write_bytes(b"\xff\xfe\x00")
    assert "UTF-8" in await tool.edit(str(b), "a", "b")
    assert "does not exist" in await tool.edit(str(tmp_path / "nope"), "a", "b")


class _Scripted:
    model = model_name = "scripted"
    context_window = 200_000

    def __init__(self, *calls):
        from teotl.core.types import CompletionResult, ToolCall

        self.results = [
            CompletionResult(tool_calls=[ToolCall(id=f"c{i}", name=n, args=a)], done=False)
            for i, (n, a) in enumerate(calls)
        ]
        self.done = CompletionResult(content="done")

    async def complete(self, **kwargs):
        return self.results.pop(0) if self.results else self.done


@pytest.mark.asyncio
async def test_guardrails_judge_edits_by_path(tmp_path, monkeypatch):
    from teotl.core.agent import Agent

    zone, outside = tmp_path / "zone", tmp_path / "outside"
    zone.mkdir()
    outside.mkdir()
    (zone / "a.txt").write_text("a\n")
    (outside / "b.txt").write_text("b\n")
    monkeypatch.chdir(zone)
    provider = _Scripted(
        ("edit_file", {"path": str(zone / "a.txt"), "old_text": "a", "new_text": "A"}),
        ("edit_file", {"path": str(outside / "b.txt"), "old_text": "b", "new_text": "B"}),
    )
    agent = Agent(provider=provider, skills=[], safe_zone=[zone], sandbox="off", edit_tool=True)
    response = await agent.run("edit")  # unattended, safe_zone mode
    inside, refused = response.tool_results
    assert not inside.is_error and (zone / "a.txt").read_text() == "A\n"
    assert refused.is_error and (outside / "b.txt").read_text() == "b\n"
