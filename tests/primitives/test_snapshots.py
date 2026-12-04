"""Snapshots: copies of workspace files taken before tool calls touch them."""

import sqlite3

import pytest

from teotl.core.agent import Agent
from teotl.core.types import CompletionResult, EventResult, ToolCall
from teotl.primitives.snapshots import Snapshots


def bash(command: str) -> ToolCall:
    return ToolCall(id="c", name="bash", args={"command": command})


async def before(snaps: Snapshots, call: ToolCall, blocked: bool = False) -> None:
    await snaps.before_tool_call(EventResult(data=call, blocked=blocked))


@pytest.fixture
def app(tmp_path):
    folder = tmp_path / "app"
    folder.mkdir()
    (folder / "notes.txt").write_text("original notes")
    return folder


@pytest.fixture
def snaps(app, tmp_path):
    return Snapshots([str(app)], str(tmp_path / "store"), cwd=str(app))


class TestPathsInCommands:
    def test_absolute_relative_and_bare_file_names(self, snaps, app):
        call = bash(f"sqlite3 {app}/main.db 'select 1' > ./out.txt && wc -l report.csv")
        assert snaps.paths_in(call) == [f"{app}/main.db", f"{app}/out.txt", f"{app}/report.csv"]

    def test_relative_paths_follow_a_leading_cd(self, snaps, app):
        (app / "sub").mkdir()
        assert snaps.paths_in(bash(f"cd {app}/sub && cat data.json")) == [
            f"{app}/sub",
            f"{app}/sub/data.json",
        ]

    def test_file_names_quoted_inside_code(self, snaps, app):
        call = bash(f"""cd {app} && python3 -c "import sqlite3; sqlite3.connect('main.db')" """)
        assert snaps.paths_in(call) == [f"{app}/main.db"]

    def test_a_glob_snapshots_its_folder(self, snaps, app):
        assert snaps.paths_in(bash(f"rm -rf {app}/build/*")) == [f"{app}/build"]

    def test_outside_paths_the_root_itself_and_escapes_are_ignored(self, snaps, app, tmp_path):
        command = f"ls {app} /etc/passwd ~/x {app}/../secret {tmp_path}/store/start/x"
        assert snaps.paths_in(bash(command)) == []

    def test_other_tools_paths_in_their_arguments(self, snaps, app):
        call = ToolCall(id="c", name="write_file", args={"path": f"{app}/a.py", "content": "x"})
        assert snaps.paths_in(call) == [f"{app}/a.py"]


class TestSetup:
    def test_store_inside_the_workspace_is_refused(self, app):
        with pytest.raises(ValueError, match="outside"):
            Snapshots([str(app)], str(app / ".snapshots"))

    def test_the_whole_disk_is_refused(self, tmp_path):
        with pytest.raises(ValueError):
            Snapshots(["/"], str(tmp_path / "store"))


class TestSnapshotAndRestore:
    @pytest.mark.asyncio
    async def test_sqlite_wal_is_restored_after_opening_the_database(self, snaps, app):
        """The Terminal-Bench db-wal-recovery mistake: opening the database merges
        and removes its WAL, losing the rows only the WAL held."""
        db = app / "main.db"
        conn = sqlite3.connect(db)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA wal_autocheckpoint=0")
        conn.execute("CREATE TABLE t (x)")
        conn.execute("INSERT INTO t VALUES (1), (2)")
        conn.commit()
        wal = (app / "main.db-wal").read_bytes()
        assert wal  # the rows live in the WAL for now
        # The agent's command: snapshot first, then it runs and changes the files
        await before(snaps, bash(f"sqlite3 {db} 'select count(*) from t'"))
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        conn.close()
        (app / "main.db-wal").unlink(missing_ok=True)

        assert [c.path for c in snaps.copies] == [str(app), str(db)]
        assert snaps.copies[1].companions == ["-wal", "-shm"]
        message = await snaps.restore(str(db))
        assert message.startswith(f"Restored {db}")
        assert (app / "main.db-wal").read_bytes() == wal

    @pytest.mark.asyncio
    async def test_a_file_no_command_named_comes_back_from_the_start_copy(self, snaps, app):
        await before(snaps, bash("ls -la"))
        (app / "notes.txt").unlink()  # deleted by a script that never named it
        assert "Restored" in await snaps.restore("notes.txt")
        assert (app / "notes.txt").read_text() == "original notes"

    @pytest.mark.asyncio
    async def test_restoring_a_file_to_the_start_or_to_its_first_touch(self, snaps, app):
        await before(snaps, bash("echo first"))  # start copy: "original notes"
        (app / "notes.txt").write_text("edited")
        await before(snaps, bash("cat notes.txt"))  # first touch: "edited"
        (app / "notes.txt").write_text("broken")
        await snaps.restore("notes.txt")
        assert (app / "notes.txt").read_text() == "edited"
        await snaps.restore("notes.txt", from_start=True)
        assert (app / "notes.txt").read_text() == "original notes"

    @pytest.mark.asyncio
    async def test_restoring_the_whole_folder_removes_new_files(self, snaps, app):
        await before(snaps, bash("echo hi"))
        (app / "junk.txt").write_text("new")
        (app / "notes.txt").unlink()
        await snaps.restore(str(app), from_start=True)
        assert sorted(p.name for p in app.iterdir()) == ["notes.txt"]

    @pytest.mark.asyncio
    async def test_each_path_is_copied_once(self, snaps, app):
        await before(snaps, bash("cat notes.txt"))
        (app / "notes.txt").write_text("changed")
        await before(snaps, bash("cat notes.txt"))
        assert [c.path for c in snaps.copies] == [str(app), str(app / "notes.txt")]
        await snaps.restore("notes.txt")
        assert (app / "notes.txt").read_text() == "original notes"

    @pytest.mark.asyncio
    async def test_blocked_calls_and_the_snapshot_tools_take_no_copies(self, snaps, app):
        await before(snaps, bash("cat notes.txt"), blocked=True)
        await before(snaps, ToolCall(id="c", name="restore_snapshot", args={"path": "x.txt"}))
        assert snaps.copies == []

    @pytest.mark.asyncio
    async def test_files_over_the_size_cap_are_listed_as_not_copied(self, app, tmp_path):
        snaps = Snapshots([str(app)], str(tmp_path / "store"), max_start_mb=0, max_path_mb=0)
        await before(snaps, bash(f"cat {app}/notes.txt"))
        assert snaps.copies == []
        summary = snaps.summary()
        assert f"not copied: {app}: too big" in summary
        assert f"not copied: {app}/notes.txt: too big" in summary

    @pytest.mark.asyncio
    async def test_restore_refuses_paths_outside_the_workspace(self, snaps, app, tmp_path):
        await before(snaps, bash("echo hi"))
        for path in ("/etc/passwd", f"{app}/../store", "~/notes.txt"):
            assert (await snaps.restore(path)).startswith("Error:")
        assert (tmp_path / "store").exists()

    @pytest.mark.asyncio
    async def test_restoring_a_file_that_did_not_exist_then_changes_nothing(self, snaps, app):
        await before(snaps, bash("echo hi"))
        (app / "later.txt").write_text("made by the agent")
        assert "did not exist" in await snaps.restore("later.txt")
        assert (app / "later.txt").read_text() == "made by the agent"


class Scripted:
    model = model_name = "scripted"
    context_window = 200_000

    def __init__(self, *calls):
        self.results = [
            CompletionResult(tool_calls=[ToolCall(id=f"c{i}", name=n, args=a)], done=False)
            for i, (n, a) in enumerate(calls)
        ]
        self.systems = []

    async def complete(self, **kwargs):
        self.systems.append(kwargs.get("system", ""))
        return self.results.pop(0) if self.results else CompletionResult(content="done")


@pytest.mark.asyncio
async def test_an_agent_damages_a_file_and_restores_it(app, monkeypatch):
    monkeypatch.chdir(app)
    provider = Scripted(
        ("bash", {"command": f"printf broken > {app}/notes.txt"}),
        ("list_snapshots", {}),
        ("restore_snapshot", {"path": f"{app}/notes.txt"}),
    )
    agent = Agent(provider=provider, skills=[], safe_zone=[app], sandbox="off", snapshots=True)
    async with agent:
        response = await agent.run("go")
    write, listing, restore = response.tool_results
    assert not write.is_error
    assert f"{app}/notes.txt: as it was before `printf broken" in listing.output
    assert restore.output.startswith(f"Restored {app}/notes.txt")
    assert (app / "notes.txt").read_text() == "original notes"
    assert "## Snapshots" in provider.systems[0]


def test_snapshots_are_off_by_default():
    agent = Agent(provider=Scripted(), skills=[])
    assert agent.snapshots is None
    assert "restore_snapshot" not in agent._tool_handlers


@pytest.mark.asyncio
async def test_restore_refuses_a_path_through_a_symlink_out_of_the_workspace(snaps, app, tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "precious.txt").write_text("keep me")
    (app / "link").symlink_to(outside)
    await before(snaps, bash("echo hi"))  # the start copy keeps the link as a link
    message = await snaps.restore(f"{app}/link/precious.txt")
    assert message.startswith("Error:") and "outside the workspace" in message
    assert (outside / "precious.txt").read_text() == "keep me"


@pytest.mark.asyncio
async def test_odd_file_names_are_copied_and_restored(snaps, app):
    odd = app / "it's $HOME.txt"
    odd.write_text("odd")
    await before(snaps, bash("echo hi"))
    odd.unlink()
    assert (await snaps.restore(str(odd))).startswith("Restored")
    assert odd.read_text() == "odd"
