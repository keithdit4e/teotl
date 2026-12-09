"""A Python session that stays open for the run, so variables persist between calls.

Each `python3 -c` starts from nothing: it reloads the data and redefines the functions.
Fitting, sampling and analysis work gets slower and the code longer. The `python` tool
runs code in one Python process that lives for the whole run, like a notebook: what one
call defines, the next can use. It runs in the environment's own Python, so the task's
libraries are there.

Harness rules (deterministic):

- The code is judged by the guardrails, snapshots and safe-zone checks exactly as
  `python3 -c '<code>'` run with bash would be: high risk, so it asks first unless the
  agent's rules allow it.
- One call at a time, with a time limit (`timeout`, default 120 s, at most 600). A call
  past it is interrupted (KeyboardInterrupt) and the session keeps its variables; if the
  code doesn't stop, the session is ended and the next call starts a new one, and the
  result says so.
- Output is capped (the start and the end are kept).
- The session, with every process under it, is closed when the run ends.

It runs on this machine by default, or wherever the agent's commands run when given a
runner, like the other tools.

    agent = Agent(provider, python_session=True)
"""

from __future__ import annotations

import asyncio
import base64
import json
import re
import shlex
import time
import uuid
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from teotl.core.tools.jobs import kill_tree

if TYPE_CHECKING:
    from teotl.core.tools.jobs import Runner

DEFAULT_TIMEOUT = 120  # seconds per call
MAX_TIMEOUT = 600
MAX_OUTPUT_CHARS = 20_000  # kept: the first 5,000 and the last 15,000
MAX_CODE_CHARS = 1_000_000
_CHUNK = 60_000  # base64 characters written per command (command-line length limits)
INTERRUPT_GRACE = 5  # seconds the code gets to stop after the interrupt

DESCRIPTION = (
    "Run Python code in a session that stays open for the whole task, like a notebook: "
    "variables, imports, functions and loaded data persist between calls. Returns what "
    "the code printed (stdout and stderr) and the value of the last line if it's an "
    "expression. Use it for analysis, fitting, simulations and step-by-step exploration "
    "instead of re-running `python3 -c` scripts. An exception doesn't end the session. "
    f"Each call has a time limit (`timeout`, default {DEFAULT_TIMEOUT}s, at most "
    f"{MAX_TIMEOUT}s); a call past it is interrupted and the variables are kept. For "
    "longer work, run a script as a background job. Plots: save them to a file (the "
    "Agg backend is set) and view the file. `input()` isn't available."
)

RESET_DESCRIPTION = (
    "End the Python session and forget its variables; the next `python` call starts a "
    "fresh one. Use it when the session is in a bad state."
)

# Runs in the environment's Python. Reads cell numbers from a fifo; runs each cell in
# one namespace, its output (and that of programs it starts) going to a file; writes
# the result. Python 3.6+, standard library only.
HELPER = r"""
import ast, json, os, signal, sys, traceback

signal.signal(signal.SIGINT, signal.default_int_handler)
store = sys.argv[1]
sys.path[0] = ""  # imports from the working folder, as in an interactive session
namespace = {"__name__": "__main__", "__builtins__": __builtins__}
sys.stdin = open(os.devnull)


def no_input(prompt=""):
    raise EOFError("input() isn't available in this session; put the values in the code")


__builtins__.input = no_input
null = os.open(os.devnull, os.O_WRONLY)
os.dup2(null, 1)
os.dup2(null, 2)
# Read-write: the fifo never reports end-of-file, and what's written to it is kept
cells = os.fdopen(os.open(os.path.join(store, "in"), os.O_RDWR), "r")
with open(os.path.join(store, "ready.tmp"), "w") as f:
    f.write(str(os.getpid()))
os.replace(os.path.join(store, "ready.tmp"), os.path.join(store, "ready"))


def run(n):
    base = os.path.join(store, "cell%s" % n)
    out = os.open(base + ".out", os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    os.dup2(out, 1)
    os.dup2(out, 2)
    os.close(out)
    status, value = "ok", None
    try:
        with open(base + ".py") as f:
            code = f.read()
        tree = ast.parse(code, base + ".py")
        last = None
        if tree.body and isinstance(tree.body[-1], ast.Expr):
            last = ast.Expression(tree.body.pop().value)
        exec(compile(tree, base + ".py", "exec"), namespace)
        if last is not None:
            result = eval(compile(last, base + ".py", "eval"), namespace)
            if result is not None:
                namespace["_"] = result
                value = repr(result)
                if len(value) > 10000:
                    value = value[:10000] + "... (%d characters)" % len(value)
    except KeyboardInterrupt:
        status = "interrupted"
    except SystemExit as e:
        status, value = "exit", repr(e.code)
    except BaseException:
        status = "error"
        kind, error, tb = sys.exc_info()
        if isinstance(error, SyntaxError):
            sys.stderr.write("".join(traceback.format_exception_only(kind, error)))
        else:
            traceback.print_exception(kind, error, tb.tb_next)  # without this helper's frame
    finally:
        try:
            sys.stdout.flush()
            sys.stderr.flush()
        except Exception:
            pass
        os.dup2(null, 1)
        os.dup2(null, 2)
        with open(base + ".tmp", "w") as f:
            json.dump({"status": status, "value": value}, f)
        os.replace(base + ".tmp", base + ".res")


while True:
    try:
        n = cells.readline().strip()
        if n.isdigit():
            run(n)
    except KeyboardInterrupt:
        pass  # an interrupt that came between cells
"""


@dataclass
class Session:
    pid: int
    started: float = field(default_factory=time.monotonic)
    cells: int = 0


class PythonSession:
    """The `python` and `python_reset` tools.

    Args:
        run: Runs a shell command where the agent's commands run; returns (exit code,
            output). Without one, the session runs on this machine.
        cwd: Folder the session starts in.
        store: Folder for the session's files (code, output), outside the workspace.
        python: The interpreter; by default `python3`, else `python`.
    """

    def __init__(
        self,
        run: Runner | None = None,
        cwd: str | None = None,
        store: str | None = None,
        python: str | None = None,
    ) -> None:
        if run is None:
            from teotl.primitives.snapshots import run_here

            run = run_here
        self.run = run
        self.cwd = cwd
        self.store = store or f"/tmp/teotl-python-{uuid.uuid4().hex[:8]}"
        self.python = python
        self.session: Session | None = None
        self.calls: list[dict] = []  # one entry per call, for reports
        self._lock = asyncio.Lock()

    # -- tools --------------------------------------------------------------------------

    async def python_run(self, code: str, timeout: int | None = None) -> str:
        if not code.strip():
            return "Error: give some code to run."
        if len(code) > MAX_CODE_CHARS:
            return (
                f"Error: the code is {len(code):,} characters (at most {MAX_CODE_CHARS:,}). "
                "Write it to a file and import or exec it."
            )
        limit = _limit(timeout)
        async with self._lock:
            began = time.monotonic()
            note = ""
            if self.session is None:
                error = await self._start()
                if error:
                    return error
                note = "(Started a new Python session.)\n"
            session = self.session
            assert session is not None
            session.cells += 1
            n = session.cells
            status, value, output = await self._cell(session, n, code, limit)
            self.calls.append(
                {"cell": n, "status": status, "seconds": round(time.monotonic() - began, 1)}
            )
        return note + _format(status, value, output, limit)

    async def python_reset(self) -> str:
        async with self._lock:
            if self.session is None:
                return "There's no Python session open; the next call starts a new one."
            await self._close()
        return "Ended the Python session; its variables are gone. The next call starts a new one."

    # -- harness rules ------------------------------------------------------------------

    async def close_all(self, reason: str = "the run ended") -> None:
        """End the session (at the end of a run)."""
        if self.session is not None:
            await self._close()

    def summary(self) -> dict:
        statuses = [c["status"] for c in self.calls]
        return {
            "calls": len(self.calls),
            "errors": statuses.count("error"),
            "timeouts": statuses.count("timeout") + statuses.count("stuck"),
            "sessions_lost": statuses.count("stuck") + statuses.count("ended"),
            "seconds": round(sum(c["seconds"] for c in self.calls), 1),
        }

    def attach(self, agent: Any) -> None:
        agent.register_tool(
            "python",
            DESCRIPTION,
            self.python_run,
            {
                "type": "object",
                "properties": {
                    "code": {"type": "string", "description": "Python code to run"},
                    "timeout": {
                        "type": "integer",
                        "description": f"Seconds, default {DEFAULT_TIMEOUT}, at most {MAX_TIMEOUT}",
                    },
                },
                "required": ["code"],
            },
        )
        agent.register_tool(
            "python_reset",
            RESET_DESCRIPTION,
            self.python_reset,
            {"type": "object", "properties": {}},
            risk="low",
        )
        agent.add_run_end_hook(self.close_all)

    # -- helpers ------------------------------------------------------------------------

    async def _start(self) -> str | None:
        q = shlex.quote
        python = self.python
        if not python:
            _, out = await self.run(
                "command -v python3 >/dev/null 2>&1 && echo __PY__python3 || "
                "{ command -v python >/dev/null 2>&1 && echo __PY__python; }"
            )
            match = re.search(r"__PY__(\S+)", out)
            if not match:
                return (
                    "Error: there's no python3 or python where commands run. Installing "
                    "it is an ordinary command the guardrails check, so it may need "
                    "approval."
                )
            python = match.group(1)
        store = self.store
        helper, fifo = f"{store}/helper.py", f"{store}/in"
        program = (
            f"env MPLBACKEND=Agg PYTHONUNBUFFERED=1 {python} {q(helper)} {q(store)} < /dev/null"
        )
        # Job control on (set -m), so the session gets Ctrl-C (an interrupt) like a
        # foreground program; its own process group, so it can be ended with everything
        # it started
        code, out = await self.run(
            f"set -m; rm -rf {q(store)} && mkdir -p {q(store)} && "
            f"printf %s {q(HELPER)} > {q(helper)} && mkfifo {q(fifo)} && "
            + (f"cd {q(self.cwd)} && " if self.cwd else "")
            + f"if command -v setsid >/dev/null 2>&1; then "
            f"setsid {program} > {q(store + '/helper.log')} 2>&1 & "
            f"else {program} > {q(store + '/helper.log')} 2>&1 & fi; "
            "echo __PID__$!"
        )
        match = re.search(r"__PID__(\d+)", out)
        if code != 0 or not match:
            return f"Error: couldn't start Python: {out[-300:]}"
        launcher = int(match.group(1))
        # The helper writes its own pid (setsid may fork, so $! isn't always Python)
        ready = q(store + "/ready")
        _, out = await self.run(
            _wait_for(f"{store}/ready", None, 15) + f"; [ -f {ready} ] && "
            f"echo __READY__$(cat {ready}) || cat {q(store + '/helper.log')}"
        )
        match = re.search(r"__READY__(\d+)", out)
        if not match:
            await kill_tree(self.run, launcher)
            return f"Error: couldn't start the Python session: {out[-500:]}"
        self.session = Session(pid=int(match.group(1)))
        return None

    async def _cell(self, session: Session, n: int, code: str, limit: int) -> tuple:
        q = shlex.quote
        base = f"{self.store}/cell{n}"
        data = base64.b64encode(code.encode()).decode()
        for i in range(0, max(len(data), 1), _CHUNK):
            mode = ">" if i == 0 else ">>"
            await self.run(f"printf %s {q(data[i : i + _CHUNK])} {mode} {q(base + '.b64')}")
        code_, out = await self.run(
            f"base64 -d < {q(base + '.b64')} > {q(base + '.py')} && rm -f {q(base + '.b64')} "
            f"&& printf '{n}\\n' 1<> {q(self.store + '/in')} && echo __SENT__"
        )
        if "__SENT__" not in out:
            return "failed", None, f"couldn't hand the code to the session: {out[-300:]}"

        result = await self._result(session, base, limit)
        if result is None and await self._alive(session):
            await self.run(f"kill -INT {session.pid} 2>/dev/null; true")
            result = await self._result(session, base, INTERRUPT_GRACE)
            if result is not None and result["status"] == "interrupted":
                result["status"] = "timeout"
        output = await self._output(base)
        if result is None:
            alive = await self._alive(session)
            await self._close()
            if alive:
                return "stuck", None, output
            return "ended", None, output
        return result["status"], result.get("value"), output

    async def _result(self, session: Session, base: str, seconds: float) -> dict | None:
        """Wait for a cell's result, up to `seconds` (or until the session ends)."""
        end = time.monotonic() + seconds
        res = base + ".res"
        while True:
            left = end - time.monotonic()
            step = max(1, min(30, int(left + 0.999)))  # one wait per command, at most 30 s
            _, out = await self.run(
                _wait_for(res, session.pid, step)
                + f"; cat {shlex.quote(res)} 2>/dev/null; echo; echo __END__"
            )
            text = out.split("__END__")[0].strip()
            if text:
                try:
                    return json.loads(text.splitlines()[-1])
                except ValueError:
                    pass
            if time.monotonic() >= end or not await self._alive(session):
                return None

    async def _alive(self, session: Session) -> bool:
        _, out = await self.run(f"kill -0 {session.pid} 2>/dev/null && echo __ALIVE__")
        return "__ALIVE__" in out

    async def _output(self, base: str) -> str:
        out = shlex.quote(base + ".out")
        head, tail = 5_000, MAX_OUTPUT_CHARS - 5_000
        _, text = await self.run(
            f"[ -f {out} ] || exit 0; size=$(wc -c < {out}); "
            f"if [ $size -le {MAX_OUTPUT_CHARS} ]; then cat {out}; else head -c {head} {out}; "
            f"printf '\\n... (%s characters cut) ...\\n' $((size - {MAX_OUTPUT_CHARS})); "
            f"tail -c {tail} {out}; fi"
        )
        return text

    async def _close(self) -> None:
        if self.session is not None:
            await kill_tree(self.run, self.session.pid)
        self.session = None
        await self.run(f"rm -rf {shlex.quote(self.store)}")


def _wait_for(path: str, pid: int | None, seconds: int) -> str:
    """Shell: wait until `path` exists, the process has ended, or `seconds` pass."""
    p = shlex.quote(path)
    alive = f"kill -0 {pid} 2>/dev/null && " if pid else ""
    return (
        f"i=0; while [ ! -f {p} ] && {alive}[ $i -lt {seconds * 10} ]; "
        "do sleep 0.1; i=$((i+1)); done"
    )


def _limit(timeout: Any) -> int:
    try:
        seconds = int(timeout) if timeout is not None else DEFAULT_TIMEOUT
    except (TypeError, ValueError):
        seconds = DEFAULT_TIMEOUT
    return max(1, min(seconds, MAX_TIMEOUT))


def _format(status: str, value: str | None, output: str, limit: int) -> str:
    parts = [output.rstrip("\n")] if output.strip() else []
    if value is not None and status == "ok":
        parts.append(f"Out: {value}")
    notes = {
        "error": "(The code raised an exception. The session and its variables are kept.)",
        "interrupted": "(Interrupted. The session and its variables are kept.)",
        "timeout": (
            f"(Stopped after {limit}s, the time limit. The session and its variables are "
            f"kept. Give a larger `timeout` (at most {MAX_TIMEOUT}), or run longer work "
            "as a background job.)"
        ),
        "stuck": (
            f"(Still running after {limit}s, the time limit, and it didn't stop when "
            "interrupted, so the session was ended. Its variables are gone; the next call "
            "starts a new session.)"
        ),
        "ended": (
            "(The Python process ended while running this (it may have run out of "
            "memory, crashed, or called os._exit). Its variables are gone; the next call "
            "starts a new session.)"
        ),
        "exit": (
            f"(The code called exit({value}). The session is kept; use python_reset to start over.)"
        ),
    }
    if status in notes:
        parts.append(notes[status])
    elif status == "failed":
        parts.append(f"Error: {output}")
        parts = parts[-1:]
    return "\n".join(parts) if parts else "(no output)"
