"""The Python session: state kept between calls, and the rules the harness enforces."""

import asyncio
import shlex
import shutil
import time

import pytest

from teotl.core.agent import Agent
from teotl.core.tools.python_session import MAX_OUTPUT_CHARS, PythonSession
from teotl.core.types import ActionType, CompletionResult, RiskLevel, ToolCall, shell_command
from teotl.primitives.guardrails.classifier import classify

pytestmark = pytest.mark.skipif(not shutil.which("python3"), reason="needs python3")


@pytest.fixture
def py(tmp_path):
    (tmp_path / "work").mkdir()
    session = PythonSession(cwd=str(tmp_path / "work"), store=str(tmp_path / "store"))
    yield session
    asyncio.run(session.close_all())


@pytest.mark.asyncio
async def test_variables_and_functions_persist_between_calls(py, tmp_path):
    out = await py.python_run("x = 41\ndef double(n):\n    return 2 * n\nprint('defined')")
    assert out == "(Started a new Python session.)\ndefined"
    assert await py.python_run("double(x + 1)") == "Out: 84"
    assert await py.python_run("import os\nos.getcwd()") == f"Out: {str(tmp_path / 'work')!r}"
    assert await py.python_run("y = 1") == "(no output)"


@pytest.mark.asyncio
async def test_an_exception_keeps_the_session(py):
    await py.python_run("x = 1")
    out = await py.python_run("1/0")
    assert "ZeroDivisionError: division by zero" in out and "variables are kept" in out
    assert "helper.py" not in out
    out = await py.python_run("def f(:")
    assert "SyntaxError" in out and "ast.py" not in out
    assert await py.python_run("x") == "Out: 1"
    assert "isn't available" in await py.python_run("input()")
    assert "exit(2)" in await py.python_run("exit(2)")
    assert await py.python_run("x") == "Out: 1"


@pytest.mark.asyncio
async def test_a_call_past_its_time_limit_is_interrupted_and_variables_kept(py):
    await py.python_run("x = 1")
    began = time.monotonic()
    out = await py.python_run("import time\nprint('started')\ntime.sleep(30)", timeout=2)
    assert time.monotonic() - began < 10
    assert out.startswith("started\n(Stopped after 2s") and "variables are kept" in out
    assert await py.python_run("x") == "Out: 1"
    assert py.summary()["timeouts"] == 1


@pytest.mark.asyncio
async def test_code_that_wont_stop_ends_the_session(py):
    await py.python_run("x = 1")
    out = await py.python_run(
        "import signal, time\nsignal.signal(signal.SIGINT, signal.SIG_IGN)\ntime.sleep(60)",
        timeout=1,
    )
    assert "didn't stop when interrupted" in out and "variables are gone" in out
    out = await py.python_run("'x' in dir()")
    assert out == "(Started a new Python session.)\nOut: False"
    out = await py.python_run("import os\nos._exit(3)")
    assert "The Python process ended" in out
    assert py.summary()["sessions_lost"] == 2


@pytest.mark.asyncio
async def test_output_is_capped_and_programs_it_starts_are_captured(py):
    out = await py.python_run(f"print('a' * {MAX_OUTPUT_CHARS * 2})")
    assert len(out) < MAX_OUTPUT_CHARS + 200 and "characters cut" in out
    out = await py.python_run("import subprocess\n_ = subprocess.run(['echo', 'from child'])")
    assert "from child" in out


@pytest.mark.asyncio
async def test_large_code_and_reset(py, tmp_path):
    lines = "\n".join(f"v{i} = {i}" for i in range(20_000))  # over one command's chunk
    await py.python_run(lines)
    assert await py.python_run("v19999") == "Out: 19999"
    assert "Ended the Python session" in await py.python_reset()
    assert not (tmp_path / "store").exists()
    assert (await py.python_run("'v1' in dir()")).endswith("Out: False")


@pytest.mark.asyncio
async def test_no_python_says_so(tmp_path):
    async def bare(command):
        return 0, ""

    out = await PythonSession(run=bare, store=str(tmp_path / "s")).python_run("1")
    assert out.startswith("Error: there's no python3 or python") and "may need approval" in out


@pytest.mark.asyncio
async def test_the_session_ends_with_everything_it_started(py):
    await py.python_run("import subprocess\np = subprocess.Popen(['sleep', '63'])")
    pid = py.session.pid
    await py.close_all()
    _, left = await py.run(f"ps -eo pid,args | grep -E '^ *{pid} |[s]leep 63' || true")
    assert left.strip() == ""


def test_code_is_judged_as_python3_c():
    code = "import os\nos.remove('a b')"
    call = ToolCall(id="1", name="python", args={"code": code})
    assert shell_command("python", call.args) == "python3 -c " + shlex.quote(code)
    action = classify(call)
    assert action.type == ActionType.EXECUTE and action.risk == RiskLevel.HIGH
    assert action.details["tool"] == "python"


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
async def test_in_an_agent_the_code_asks_first_like_inline_python(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("TEOTL_HOME", str(tmp_path / ".teotl"))
    session = PythonSession(store=str(tmp_path / "store"))
    provider = Scripted(("python", {"code": "print(6 * 7)"}), "done")
    agent = Agent(
        provider=provider, skills=[], sandbox="off", python_session=session, unattended="refuse"
    )
    names = {t.name for t in agent._tools}
    assert {"python", "python_reset"} <= names
    response = await agent.run("compute")
    (result,) = response.tool_results
    assert result.is_error and "confirmation" in (result.error or "")
    assert session.session is None  # nothing ran


@pytest.mark.asyncio
async def test_in_an_agent_allowed_code_runs_and_the_session_closes_at_the_end(
    tmp_path, monkeypatch
):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("TEOTL_HOME", str(tmp_path / ".teotl"))
    session = PythonSession(cwd=str(tmp_path), store=str(tmp_path / "store"))
    provider = Scripted(
        ("python", {"code": "total = sum(range(10))"}),
        ("python", {"code": "total * 2"}),
        "done",
    )
    agent = Agent(
        provider=provider,
        skills=[],
        sandbox="off",
        python_session=session,
        unattended="approve",
    )
    response = await agent.run("compute")
    assert [r.output for r in response.tool_results][-1] == "Out: 90"
    assert session.session is None and not (tmp_path / "store").exists()
