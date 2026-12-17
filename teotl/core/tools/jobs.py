"""Background jobs: long-running commands the agent starts, checks and stops.

Agents watch builds and training runs by repeating `sleep 240; tail log`, one
blocking turn at a time, and a command that outlasts the command timeout can't run at
all. These tools run it in the background instead:

- `start_job`: run a command in the background; it is judged by the guardrails
  exactly like the same command run with `bash`
- `job_status`: running or finished (with exit code), how long, its last log lines
- `wait_job`: wait up to N seconds, returning as soon as the job ends
- `stop_job`: stop it and the processes it started

The harness enforces the limits: how many jobs run at once, how long each may run
(a job past its limit is stopped), jobs still running are listed when the agent says
it's done, and every job is stopped when the run ends.

With ``Agent(background_after=60)`` the harness applies a rule to every bash command:
it runs as a job, and if it's still running after 60 seconds, the agent gets back its
output so far and the job's name instead of waiting, so a slow build or a long
`sleep` doesn't hold up the run (see ``Jobs.hand_off``).

It runs commands on this machine by default, or wherever the agent's commands run when
given a runner (the same kind snapshots use), so it works inside a container too.

    agent = Agent(provider, jobs=True)
"""

from __future__ import annotations

import re
import shlex
import time
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

Runner = Callable[[str], Awaitable[tuple[int, str]]]

MAX_WAIT = 300  # seconds one wait_job call may wait
TAIL_LINES = 20
MAX_TAIL_LINES = 200
MAX_TAIL_CHARS = 8_000
_NAME = re.compile(r"^[A-Za-z0-9_-]{1,40}$")

START_DESCRIPTION = (
    "Run a long command (a build, a training run, a server, a download) in the "
    "background and return right away. Use this instead of bash for anything that may "
    "take more than a minute or two, then check it with job_status or wait_job (not "
    "`sleep`). Output goes to a log file whose path is returned."
)
STATUS_DESCRIPTION = (
    "Whether a background job is running or finished (with its exit code), how long it "
    "has run, and the last lines of its log. With no name, lists every job."
)
WAIT_DESCRIPTION = (
    f"Wait up to `seconds` (at most {MAX_WAIT}) for a background job to finish; returns "
    "as soon as it does, with its status and last log lines. Use this instead of sleep."
)
STOP_DESCRIPTION = "Stop a background job and the processes it started."


@dataclass
class Job:
    name: str
    command: str
    pid: int
    log: str
    started: float = field(default_factory=time.monotonic)
    exit_code: int | None = None
    stopped: str = ""  # why the harness or the agent stopped it
    ended: float | None = None
    handed_off: bool = False  # a bash command the harness moved to the background

    @property
    def running(self) -> bool:
        return self.exit_code is None and not self.stopped

    def seconds(self) -> int:
        return int((self.ended or time.monotonic()) - self.started)

    def end(self, exit_code: int | None = None, stopped: str = "") -> None:
        self.exit_code, self.stopped, self.ended = exit_code, stopped, time.monotonic()


class Jobs:
    """The background job tools.

    Args:
        run: Runs a shell command where the agent's commands run; returns (exit code,
            output). Without one, jobs run on this machine.
        cwd: Folder jobs start in.
        store: Folder for job logs and scripts, outside the workspace.
        max_jobs: Jobs that may run at once.
        max_seconds: How long one job may run before the harness stops it.
    """

    def __init__(
        self,
        run: Runner | None = None,
        cwd: str | None = None,
        store: str | None = None,
        max_jobs: int = 4,
        max_seconds: int = 3600,
    ) -> None:
        if run is None:
            from teotl.primitives.snapshots import run_here

            run = run_here
        self.run = run
        self.cwd = cwd
        self.store = store or f"/tmp/teotl-jobs-{uuid.uuid4().hex[:8]}"
        self.max_jobs = max_jobs
        self.max_seconds = max_seconds
        self.jobs: dict[str, Job] = {}
        self.agent: Any = None
        self.handed_off = 0  # bash commands moved to the background
        self.foreground = 0  # bash commands that finished in time

    # -- tools --------------------------------------------------------------------------

    async def start_job(self, command: str, name: str = "") -> str:
        if not command.strip():
            return "Error: give a command to run."
        await self._refresh()
        name = name or f"job{len(self.jobs) + 1}"
        if not _NAME.match(name):
            return "Error: a job name may use letters, digits, - and _ (up to 40)."
        if name in self.jobs:
            return f"Error: there's already a job named {name}; pick another name."
        running = [j for j in self.jobs.values() if j.running]
        if len(running) >= self.max_jobs:
            names = ", ".join(j.name for j in running)
            return (
                f"Error: {self.max_jobs} jobs are already running ({names}). Wait for one "
                "or stop one first."
            )
        job = await self._launch(name, command)
        if isinstance(job, str):
            return job
        return (
            f"Started job {name} (log: {job.log}). Check it with job_status or wait_job; "
            f"it will be stopped after {_duration(self.max_seconds)}."
        )

    async def _launch(self, name: str, command: str) -> Job | str:
        """Start a job; the Job, or an error message."""
        base = f"{self.store}/{name}"
        script = (
            (f"cd {shlex.quote(self.cwd)} || exit 1\n" if self.cwd else "")
            + f"sh -c {shlex.quote(command)}\n"
            + f"echo $? > {shlex.quote(base + '.exit')}\n"
        )
        q = shlex.quote
        # A new session (setsid) where available, so stop_job can end the whole group;
        # every stream is redirected so the starting command returns at once
        launch = (
            f"mkdir -p {q(self.store)} && printf %s {q(script)} > {q(base + '.sh')} && "
            f"if command -v setsid >/dev/null 2>&1; then "
            f"setsid sh {q(base + '.sh')} > {q(base + '.log')} 2>&1 < /dev/null & "
            f"else sh {q(base + '.sh')} > {q(base + '.log')} 2>&1 < /dev/null & fi; "
            f"echo __PID__$!"
        )
        code, out = await self.run(launch)
        match = re.search(r"__PID__(\d+)", out)
        if code != 0 or not match:
            return f"Error: couldn't start the job: {out[-300:]}"
        job = Job(name=name, command=command, pid=int(match.group(1)), log=base + ".log")
        self.jobs[name] = job
        return job

    async def job_status(self, name: str = "", lines: int = TAIL_LINES) -> str:
        if not name:
            await self._refresh()
            if not self.jobs:
                return "No jobs started yet."
            return "\n".join(self._line(j) for j in self.jobs.values())
        job = self.jobs.get(name)
        if job is None:
            return self._unknown(name)
        await self._refresh(job)
        return await self._report(job, lines)

    async def wait_job(self, name: str, seconds: int = 60) -> str:
        job = self.jobs.get(name)
        if job is None:
            return self._unknown(name)
        await self._refresh(job)
        if job.running:
            limit_left = max(0, self.max_seconds - job.seconds())
            seconds = max(1, min(int(seconds), MAX_WAIT, limit_left + 1))
            await self._wait(job, seconds)
        return await self._report(job, TAIL_LINES)

    async def _wait(self, job: Job, seconds: int) -> None:
        """Wait up to `seconds` for a job to end (checking every second where it runs)."""
        exit_file = shlex.quote(job.log[: -len(".log")] + ".exit")
        # Checks five times a second, so a quick command isn't held up a whole second
        # (where `sleep` takes only whole seconds, it checks once a second)
        await self.run(
            f"i=0; while [ $i -lt {int(seconds) * 5} ] && [ ! -f {exit_file} ] && "
            f"kill -0 {job.pid} 2>/dev/null; do "
            "if sleep 0.2 2>/dev/null; then i=$((i+1)); else sleep 1; i=$((i+5)); fi; done"
        )
        await self._refresh(job)

    async def stop_job(self, name: str) -> str:
        job = self.jobs.get(name)
        if job is None:
            return self._unknown(name)
        await self._refresh(job)
        if not job.running:
            return f"Job {name} isn't running ({self._state(job)})."
        await self._kill(job, "stopped by the agent")
        return f"Stopped job {name} after {job.seconds()}s."

    # -- harness rules ------------------------------------------------------------------

    async def hand_off(self, command: str, after: int) -> tuple[int | None, str]:
        """Run a bash command; if it's still running after `after` seconds, leave it running.

        Returns (exit code, output) when it finished in time. Otherwise (None, a note
        naming the background job, with its output so far): the agent goes on with
        other work and checks the job with job_status or wait_job. When every job slot
        is taken, the command runs in the foreground as usual.
        """
        await self._refresh()
        if sum(j.running for j in self.jobs.values()) >= self.max_jobs:
            prefix = f"cd {shlex.quote(self.cwd)} && " if self.cwd else ""
            return await self.run(prefix + command)
        n = 1
        while f"cmd{n}" in self.jobs:
            n += 1
        name = f"cmd{n}"
        job = await self._launch(name, command)
        if isinstance(job, str):
            return 1, job
        await self._wait(job, after)
        if job.running:
            job.handed_off = True
            self.handed_off += 1
            tail = await self._report(job, TAIL_LINES)
            return None, self._handoff_note(job, after, tail)
        # Finished in time: the whole log is the command's output, and the job is
        # forgotten (it was never a background job as far as the agent knows)
        self.foreground += 1
        q = shlex.quote
        base = job.log[: -len(".log")]
        _, output = await self.run(
            f"cat {q(job.log)} 2>/dev/null; rm -f {q(base + '.log')} {q(base + '.sh')} "
            f"{q(base + '.exit')}"
        )
        del self.jobs[name]
        if job.exit_code is None:
            output += f"\n({job.stopped})"
        return (job.exit_code if job.exit_code is not None else 1), output

    def _handoff_note(self, job: Job, after: int, tail: str) -> str:
        compact = "wait_job" in getattr(self.agent, "compact_tools", ())

        def call(tool: str) -> str:
            if compact:
                return f'use_tool(name="{tool}", args={{"name": "{job.name}"}})'
            return f'{tool}(name="{job.name}")'

        return (
            f"Still running after {after} seconds, so the harness moved it to the "
            f"background as job {job.name}. Its output so far:\n{tail}\n\n"
            f"Do other work, or check it with {call('wait_job')} or {call('job_status')}; "
            f"stop it with {call('stop_job')}. Don't run it again or wait with sleep. It "
            f"will be stopped after {_duration(self.max_seconds)}."
        )

    async def stop_all(self, reason: str = "the run ended") -> None:
        """Stop every running job (at the end of a run)."""
        for job in self.jobs.values():
            if job.running:
                await self._kill(job, f"stopped because {reason}")

    async def finish_check(self, final_text: str) -> str | None:
        """Finish check: jobs still running when the agent says it's done."""
        await self._refresh()
        running = [j for j in self.jobs.values() if j.running]
        if not running:
            return None
        listed = "\n".join(f"  {self._line(j)}" for j in running)
        return (
            f"Background jobs still running ({len(running)}):\n{listed}\n\n"
            "They will be stopped when you finish. If the task needs their results, wait "
            "for them (wait_job) and check the output; otherwise stop them."
        )

    def summary(self) -> list[dict]:
        return [
            {
                "name": j.name,
                "command": j.command,
                "seconds": j.seconds(),
                "exit_code": j.exit_code,
                "stopped": j.stopped,
                "handed_off": j.handed_off,
            }
            for j in self.jobs.values()
        ]

    def attach(self, agent: Any) -> None:
        self.agent = agent
        agent.register_tool(
            "start_job",
            START_DESCRIPTION,
            self.start_job,
            {
                "type": "object",
                "properties": {
                    "command": {"type": "string", "description": "The shell command"},
                    "name": {"type": "string", "description": "Optional short name"},
                },
                "required": ["command"],
            },
        )
        name = {"type": "string", "description": "The job's name"}
        agent.register_tool(
            "job_status",
            STATUS_DESCRIPTION,
            self.job_status,
            {
                "type": "object",
                "properties": {
                    "name": name,
                    "lines": {"type": "integer", "description": "Log lines to show"},
                },
            },
            risk="low",
        )
        agent.register_tool(
            "wait_job",
            WAIT_DESCRIPTION,
            self.wait_job,
            {
                "type": "object",
                "properties": {"name": name, "seconds": {"type": "integer"}},
                "required": ["name"],
            },
            risk="low",
        )
        agent.register_tool(
            "stop_job",
            STOP_DESCRIPTION,
            self.stop_job,
            {"type": "object", "properties": {"name": name}, "required": ["name"]},
            risk="low",
        )
        agent.add_finish_check(self.finish_check)
        agent.add_run_end_hook(self.stop_all)

    # -- helpers ------------------------------------------------------------------------

    async def _refresh(self, job: Job | None = None) -> None:
        """Read exit codes of finished jobs; stop jobs past their time limit."""
        for j in [job] if job else list(self.jobs.values()):
            if not j.running:
                continue
            exit_file = shlex.quote(j.log[: -len(".log")] + ".exit")
            _, out = await self.run(
                f"if [ -f {exit_file} ]; then echo __EXIT__$(cat {exit_file}); "
                f"elif kill -0 {j.pid} 2>/dev/null; then echo __RUNNING__; "
                "else echo __GONE__; fi"
            )
            if m := re.search(r"__EXIT__(-?\d+)", out):
                j.end(exit_code=int(m.group(1)))
            elif "__GONE__" in out:
                j.end(stopped="ended without an exit code (killed?)")
            elif j.seconds() > self.max_seconds:
                await self._kill(j, f"stopped by the harness: over the {self.max_seconds}s limit")

    async def _kill(self, job: Job, reason: str) -> None:
        await kill_tree(self.run, job.pid)
        job.end(stopped=reason)

    async def _report(self, job: Job, lines: int) -> str:
        lines = max(1, min(int(lines), MAX_TAIL_LINES))
        _, tail = await self.run(f"tail -n {lines} {shlex.quote(job.log)} 2>/dev/null")
        if len(tail) > MAX_TAIL_CHARS:
            tail = "..." + tail[-MAX_TAIL_CHARS:]
        if not tail.strip():
            return f"{self._line(job)}\nIts log is empty so far ({job.log})."
        return f"{self._line(job)}\nLast {lines} log lines ({job.log}):\n{tail.rstrip()}"

    def _line(self, job: Job) -> str:
        command = " ".join(job.command.split())
        short = command[:80] + ("..." if len(command) > 80 else "")
        return f"{job.name}: {self._state(job)}, {job.seconds()}s, `{short}`"

    @staticmethod
    def _state(job: Job) -> str:
        if job.exit_code is not None:
            return f"finished, exit code {job.exit_code}"
        return job.stopped or "running"

    def _unknown(self, name: str) -> str:
        names = ", ".join(self.jobs) or "none yet"
        return f"Error: no job named {name!r} (jobs: {names})."


async def kill_tree(run: Runner, pid: int) -> None:
    """End a process, its process group if it leads one, and every process under it.

    The tree is collected before anything is killed, so no child is orphaned and missed.
    """
    await run(
        "tree() { echo $1; for c in $( (pgrep -P $1 || "
        "awk -v p=$1 '$4==p{print $1}' /proc/[0-9]*/stat) 2>/dev/null); "
        f"do tree $c; done; }}; pids=$(tree {pid}); "
        f"kill -TERM -{pid} 2>/dev/null; kill -TERM $pids 2>/dev/null; sleep 1; "
        f"kill -KILL -{pid} 2>/dev/null; kill -KILL $pids 2>/dev/null; true"
    )


def _duration(seconds: int) -> str:
    if seconds < 120:
        return f"{seconds} seconds"
    if seconds < 7200:
        return f"{seconds // 60} minutes"
    return f"{seconds // 3600} hours"
