"""Terminal sessions: typing into programs that stay open, and the rules the harness enforces."""

import asyncio
import json
import shutil
import subprocess
import time

import pytest

from teotl.core.agent import Agent
from teotl.core.tools.terminals import PASSWORD_PROMPT, Terminals, clean
from teotl.core.types import CompletionResult, ToolCall


def _backends() -> list[str]:
    found = []
    if shutil.which("tmux"):
        found.append("tmux")
    if shutil.which("python3"):
        found.append("pty")
    if shutil.which("script"):
        version = subprocess.run(["script", "--version"], capture_output=True, text=True)
        if "util-linux" in version.stdout + version.stderr:
            found.append("script")
    return found


BACKENDS = _backends()


@pytest.fixture(params=BACKENDS)
def terms(request, tmp_path):
    terms = Terminals(cwd=str(tmp_path), store=str(tmp_path / ".terms"), backend=request.param)
    yield terms
    asyncio.run(terms.close_all())


@pytest.mark.asyncio
async def test_a_session_keeps_its_state_between_calls(terms, tmp_path):
    out = await terms.terminal_open("", "sh")
    assert out.startswith("Opened terminal session sh")
    await terms.terminal_send("sh", "x=41")
    out = await terms.terminal_send("sh", "echo $((x+1)); pwd")
    assert "42" in out and str(tmp_path.resolve()).split("/")[-1] in out


@pytest.mark.asyncio
async def test_wait_for_looks_past_the_echoed_line(terms):
    await terms.terminal_open("", "sh")
    began = time.monotonic()
    out = await terms.terminal_send("sh", "sleep 2; echo REA''DY", wait_for="READY", timeout=20)
    assert "READY" in out.split("\n", 1)[-1] and time.monotonic() - began >= 2


@pytest.mark.asyncio
async def test_control_c_interrupts_and_read_waits(terms):
    await terms.terminal_open("", "sh")
    await terms.terminal_send("sh", "sleep 30", timeout=1)
    await terms.terminal_send("sh", "echo after", keys=["C-c"])
    out = await terms.terminal_read("sh", wait_for="after", timeout=10)
    assert "after" in out and "didn't appear" not in out


@pytest.mark.asyncio
async def test_a_line_cant_be_finished_from_pieces(terms):
    await terms.terminal_open("", "sh")
    await terms.terminal_send("sh", "echo hal", enter=False)
    out = await terms.terminal_send("sh", "f")
    assert out.startswith("Error: a partly typed line is waiting")
    assert (await terms.terminal_send("sh", keys=["Enter"])).startswith("Error")
    out = await terms.terminal_send("sh", "echo whole", keys=["C-u"])
    assert "whole" in out and not out.startswith("Error")


@pytest.mark.asyncio
async def test_no_typing_at_a_password_prompt_by_default(terms):
    await terms.terminal_open("", "sh")
    await terms.terminal_send("sh", "printf 'Password: '; read pw; echo got-$pw")
    out = await terms.terminal_send("sh", "hunter2")
    assert out.startswith("Error: session sh is asking for a password")
    assert "turned off" in out


@pytest.mark.asyncio
async def test_exit_code_and_closed_sessions(terms):
    await terms.terminal_open("", "sh")
    out = await terms.terminal_send("sh", "exit 3")
    assert "ended, exit code 3" in out
    assert "isn't open" in await terms.terminal_send("sh", "echo hi")
    assert "no session named 'nope'" in await terms.terminal_read("nope")


@pytest.mark.asyncio
async def test_close_ends_everything_started_in_the_session(terms):
    await terms.terminal_open("", "sh")
    await terms.terminal_send("sh", "sleep 61 & sleep 62", timeout=1)
    assert (await terms.terminal_close("sh")).startswith("Closed session sh")
    _, left = await terms.run("ps -eo args | grep '[s]leep 6[12]' || true")
    assert left.strip() == ""


@pytest.mark.parametrize("backend", BACKENDS)
@pytest.mark.asyncio
async def test_passwords_come_from_a_source_and_are_masked(backend, tmp_path, monkeypatch):
    monkeypatch.setenv("TEOTL_TEST_PW", "hunter2")
    terms = Terminals(store=str(tmp_path / ".t"), allow_passwords=True, backend=backend)
    try:
        await terms.terminal_open("", "sh")
        assert "isn't showing a password prompt" in await terms.terminal_password(
            "sh", "env:TEOTL_TEST_PW"
        )
        await terms.terminal_send("sh", "printf 'Password: '; read pw; echo got-$pw")
        out = await terms.terminal_send("sh", "hunter2")
        assert "terminal_password" in out
        out = await terms.terminal_password("sh", "env:TEOTL_TEST_PW")
        assert "got-********" in out and "hunter2" not in out
        assert "hunter2" not in await terms.terminal_read("sh")
        assert terms.summary()[0]["passwords_typed"] == 1
        assert (await terms.terminal_password("sh", "nope")).startswith("Error: source must")
    finally:
        await terms.close_all()


@pytest.mark.asyncio
async def test_limits(tmp_path):
    terms = Terminals(store=str(tmp_path / ".t"), max_sessions=1, max_seconds=8)
    try:
        await terms.terminal_open("", "a")
        assert (await terms.terminal_open("", "b")).startswith("Error: 1 sessions are already open")
        await asyncio.sleep(8)
        assert "over the 8s limit" in await terms.terminal_read("a")
        assert (await terms.terminal_open("", "no spaces")).startswith("Error")
        assert (await terms.terminal_open("", "b")).startswith("Opened")
    finally:
        await terms.close_all()


@pytest.mark.asyncio
async def test_no_backend_says_what_to_install(tmp_path):
    async def bare(command):  # an environment with none of the three
        return (0, "") if "command -v" in command or "--version" in command else (1, "")

    out = await Terminals(run=bare, store=str(tmp_path / ".t")).terminal_open()
    assert out.startswith("Error: terminal sessions need tmux, python3")
    assert "tmux works best" in out and "may need approval" in out


def test_clean_text():
    raw = "\x1b]0;title\x07\x1b[1;32mgreen\x1b[0m\r\nabc\rX\r\nab\bc\x07\n"
    assert clean(raw) == "green\nXbc\nac\n"
    assert PASSWORD_PROMPT.search("[sudo] password for root: ")
    assert PASSWORD_PROMPT.search("Enter passphrase for key '/root/.ssh/id_rsa':")
    assert not PASSWORD_PROMPT.search("root@host:/app# echo password")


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


def _agent(tmp_path, provider, terms):
    return Agent(provider=provider, skills=[], safe_zone=[tmp_path], sandbox="off", terminals=terms)


@pytest.mark.asyncio
async def test_a_typed_line_is_judged_like_bash_and_audited_with_its_session(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("TEOTL_HOME", str(tmp_path / ".teotl"))
    terms = Terminals(store=str(tmp_path / ".t"))
    provider = Scripted(
        ("terminal_open", {"name": "vm"}),
        ("terminal_send", {"name": "vm", "text": "rm -rf ~"}),
        "done",
        "ok",
    )
    agent = _agent(tmp_path, provider, terms)
    response = await agent.run("clean up")
    opened, sent = response.tool_results
    assert not opened.is_error
    assert sent.is_error and "block" in (sent.error or "").lower()
    entries = [json.loads(line) for line in agent.guardrails.audit.path.read_text().splitlines()]
    blocked = [e for e in entries if e["decision"].startswith("blocked")]
    assert blocked and blocked[-1]["details"]["session"] == "vm"
    assert blocked[-1]["details"]["tool"] == "terminal_send"


@pytest.mark.asyncio
async def test_open_sessions_are_reported_at_the_end_then_closed(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    terms = Terminals(cwd=str(tmp_path), store=str(tmp_path / ".t"))
    provider = Scripted(("terminal_open", {"command": "sleep 60", "name": "srv"}), "done", "ok")
    response = await _agent(tmp_path, provider, terms).run("go")
    note = provider.messages[2][-1]["content"]
    assert note.startswith("Terminal sessions still open (1)") and "srv: open" in note
    assert response.text == "ok"
    assert terms.sessions["srv"].closed == "closed because the run ended"


def test_the_password_tool_is_only_there_when_allowed(tmp_path):
    names = {t.name for t in _agent(tmp_path, Scripted(), Terminals())._tools}
    assert "terminal_send" in names and "terminal_password" not in names
    terms = Terminals(allow_passwords=True)
    names = {t.name for t in _agent(tmp_path, Scripted(), terms)._tools}
    assert "terminal_password" in names
