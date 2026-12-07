"""Terminal sessions: programs that stay open between calls, for the agent to type into.

`bash` runs a command and returns, so the agent can't drive a VM console, an SSH
session, a database shell, a REPL or an installer that asks questions. These tools
keep a terminal open instead:

- `terminal_open`: start a session (a shell, or a given program)
- `terminal_send`: type a line (Enter by default) or keys such as `C-c`, `Up`, `Tab`,
  then return what the program printed
- `terminal_read`: the current screen, optionally waiting until some text appears
- `terminal_close`: end the session and everything it started

Harness rules (deterministic):

- What the agent opens or types is judged by the guardrails like a `bash` command,
  even when it runs on another machine (inside a VM, over SSH). Each audit entry
  names the session.
- A line can't be typed in pieces to get past that: Enter is refused while text sent
  without Enter is waiting; send the whole line in one call.
- Passwords are not typed by default. `terminal_send` refuses to type at a password
  prompt. With `allow_passwords=True` a separate `terminal_password` tool types a
  password read from a file or an environment variable, so the secret never appears
  in the tool call, the audit log or the conversation. It asks first unless the
  agent's rules allow it.
- Limits on sessions open at once and how long each may stay open; open sessions are
  listed when the agent says it's done, and every session is closed when the run ends.

Backed by tmux when the environment has it (a real screen), otherwise by a small
Python pty helper or util-linux `script` (the output as a stream). Runs on this
machine, or wherever the agent's commands run when given a runner, like background
jobs.

    agent = Agent(provider, terminals=True)
"""

from __future__ import annotations

import asyncio
import re
import shlex
import time
import uuid
from dataclasses import dataclass, field
from typing import Any

from teotl.core.tools.jobs import Runner, kill_tree

MAX_WAIT = 300  # seconds one call may wait
OUTPUT_LINES = 60
MAX_OUTPUT_CHARS = 8_000
SETTLE = 1.0  # output unchanged this long counts as "the program is waiting"
QUIET = 3.0  # with no new output at all, stop waiting after this long
WIDTH, HEIGHT = 200, 50
_NAME = re.compile(r"^[A-Za-z0-9_-]{1,40}$")
DEFAULT_SHELL = "if command -v bash >/dev/null 2>&1; then exec bash; else exec sh; fi"

# The last line of output asks for a secret
PASSWORD_PROMPT = re.compile(
    r"(password|passphrase|pass phrase|passcode|\bpin\b)[^\n]{0,40}[:?]\s*$", re.IGNORECASE
)

# Key names the agent may send: tmux name, bytes for the pty helper
_KEYS: dict[str, tuple[str, bytes]] = {
    "enter": ("Enter", b"\r"),
    "tab": ("Tab", b"\t"),
    "escape": ("Escape", b"\x1b"),
    "backspace": ("BSpace", b"\x7f"),
    "space": ("Space", b" "),
    "up": ("Up", b"\x1b[A"),
    "down": ("Down", b"\x1b[B"),
    "right": ("Right", b"\x1b[C"),
    "left": ("Left", b"\x1b[D"),
    "home": ("Home", b"\x1b[H"),
    "end": ("End", b"\x1b[F"),
    "pageup": ("PPage", b"\x1b[5~"),
    "pagedown": ("NPage", b"\x1b[6~"),
}
_CTRL = re.compile(r"^(?:c|ctrl)-([a-z\[\]\\])$", re.IGNORECASE)
_CLEARS_LINE = {"C-c", "C-u"}  # keys that throw away a partly typed line
_SIGNAL_KEYS = {"C-c", "C-z", "C-\\"}

OPEN_DESCRIPTION = (
    "Open a terminal session that stays open between calls: a shell by default, or a "
    "program (`python3`, `psql ...`, `ssh host`, `qemu-system-x86_64 -nographic ...`). "
    "Use it for anything interactive; use bash for ordinary commands."
)
SEND_DESCRIPTION = (
    "Type into a terminal session: `keys` such as C-c, C-d, C-u, Up, Down, Tab, "
    "Escape, Backspace, Enter (pressed first), then `text` followed by Enter (set "
    "enter=false to leave the line unfinished). Waits until the output settles, or "
    "until `wait_for` appears (up to `timeout` seconds), and returns what the program "
    "printed. Each line is checked like a bash command; send a whole line in one call."
)
READ_DESCRIPTION = (
    "The current screen of a terminal session (or its last output lines). With "
    "`wait_for`, first waits up to `timeout` seconds for that text to appear in the "
    "output since you last typed. Use this instead of sleep."
)
CLOSE_DESCRIPTION = "Close a terminal session and end the programs running in it."
PASSWORD_DESCRIPTION = (
    "Type a password at a password prompt in a terminal session, read from a file "
    "(`file:/path`, first line) or an environment variable (`env:NAME`). The password "
    "itself never appears in the conversation. Only works when the session is showing "
    "a password prompt."
)

# The pty helper: runs a program on a pseudo-terminal, appends what it prints to a
# log, and types whatever is written to a fifo. Used when tmux isn't available.
PTY_HELPER = r"""
import os, pty, select, struct, sys
fifo, log, argv = sys.argv[1], sys.argv[2], sys.argv[3:]
pid, fd = pty.fork()
if pid == 0:
    try:
        import fcntl, termios
        fcntl.ioctl(0, termios.TIOCSWINSZ, struct.pack("HHHH", __HEIGHT__, __WIDTH__, 0, 0))
    except Exception:
        pass
    import signal
    for sig in (signal.SIGINT, signal.SIGQUIT, signal.SIGTSTP):
        signal.signal(sig, signal.SIG_DFL)
    os.environ["TERM"] = "dumb"
    os.execvp(argv[0], argv)
inp = os.open(fifo, os.O_RDWR)
out = open(log, "ab", buffering=0)
while True:
    r = select.select([fd, inp], [], [])[0]
    if fd in r:
        try:
            data = os.read(fd, 65536)
        except OSError:
            data = b""
        if not data:
            break
        out.write(data)
    if inp in r:
        data = os.read(inp, 65536)
        while data:
            data = data[os.write(fd, data):]
os.waitpid(pid, 0)
""".replace("__HEIGHT__", str(HEIGHT)).replace("__WIDTH__", str(WIDTH))


@dataclass
class Session:
    name: str
    command: str
    backend: str  # "tmux", "pty" (the Python helper) or "script" (util-linux)
    base: str  # store path without extension
    pid: int = 0  # the pty helper's pid
    started: float = field(default_factory=time.monotonic)
    exit_code: int | None = None
    closed: str = ""  # why the harness or the agent closed it
    ended: float | None = None
    pending: str = ""  # text typed without Enter
    seen: int = 0  # log bytes the agent has been shown
    sent_at: int = 0  # log size when the agent last typed something
    last_typed: str = ""
    passwords: list[str] = field(default_factory=list)  # sources, never values

    @property
    def log(self) -> str:
        return self.base + ".log"

    @property
    def open(self) -> bool:
        return self.exit_code is None and not self.closed

    def seconds(self) -> int:
        return int((self.ended or time.monotonic()) - self.started)

    def end(self, exit_code: int | None = None, closed: str = "") -> None:
        self.exit_code, self.closed, self.ended = exit_code, closed, time.monotonic()


class Terminals:
    """The terminal session tools.

    Args:
        run: Runs a shell command where the agent's commands run; returns (exit code,
            output). Without one, sessions run on this machine.
        cwd: Folder sessions start in.
        store: Folder for session logs, outside the workspace.
        max_sessions: Sessions that may be open at once.
        max_seconds: How long one session may stay open before the harness closes it.
        allow_passwords: Add the `terminal_password` tool (off by default).
        backend: "auto" (the first available of tmux, the Python pty helper and
            util-linux `script`), or one of "tmux", "pty", "script".
    """

    def __init__(
        self,
        run: Runner | None = None,
        cwd: str | None = None,
        store: str | None = None,
        max_sessions: int = 4,
        max_seconds: int = 3600,
        allow_passwords: bool = False,
        backend: str = "auto",
    ) -> None:
        if run is None:
            from teotl.primitives.snapshots import run_here

            run = run_here
        if backend not in ("auto", "tmux", "pty", "script"):
            raise ValueError(f"backend must be auto, tmux, pty or script, not {backend!r}")
        self.run = run
        self.cwd = cwd
        self.store = store or f"/tmp/teotl-terminals-{uuid.uuid4().hex[:8]}"
        self.max_sessions = max_sessions
        self.max_seconds = max_seconds
        self.allow_passwords = allow_passwords
        self.backend = backend
        self.sessions: dict[str, Session] = {}
        self._secrets: set[str] = set()  # passwords typed, masked in all output (memory only)

    @property
    def _tmux(self) -> str:
        # A server of our own (own socket, no user config), so the user's tmux is untouched
        return f"tmux -f /dev/null -S {shlex.quote(self.store + '/tmux.sock')}"

    # -- tools --------------------------------------------------------------------------

    async def terminal_open(self, command: str = "", name: str = "") -> str:
        await self._refresh()
        name = name or f"term{len(self.sessions) + 1}"
        if not _NAME.match(name):
            return "Error: a session name may use letters, digits, - and _ (up to 40)."
        if name in self.sessions:
            return f"Error: there's already a session named {name}; pick another name."
        opened = [s for s in self.sessions.values() if s.open]
        if len(opened) >= self.max_sessions:
            names = ", ".join(s.name for s in opened)
            return (
                f"Error: {self.max_sessions} sessions are already open ({names}). Close one first."
            )
        backend = await self._pick_backend()
        if backend is None:
            return (
                "Error: terminal sessions need tmux, python3 or util-linux `script` where "
                "commands run, and none was found. tmux works best: it keeps a real "
                "screen, which full-screen programs need. Installing one (for example "
                "`apt-get install -y tmux` with bash) is checked by the guardrails like "
                "any other command, so it may need approval."
            )
        q = shlex.quote
        base = f"{self.store}/{name}"
        script = (
            (f"cd {q(self.cwd)} || exit 1\n" if self.cwd else "")
            + f"sh -c {q(command.strip() or DEFAULT_SHELL)}\n"
            + f"echo $? > {q(base + '.exit')}\n"
        )
        prepare = (
            f"mkdir -p {q(self.store)} && printf %s {q(script)} > {q(base + '.sh')} && "
            f": > {q(base + '.log')}"
        )
        session = Session(name=name, command=command.strip(), backend=backend, base=base)
        if backend == "tmux":
            launch = (
                f"{prepare} && {self._tmux} new-session -d -s {q(name)} -x {WIDTH} "
                f"-y {HEIGHT} {q('sh ' + q(base + '.sh'))} && "
                f"{self._tmux} pipe-pane -t {q('=' + name + ':')} "
                f"-o {q('cat >> ' + q(base + '.log'))}"
                " && echo __OPEN__"
            )
            code, out = await self.run(launch)
            if code != 0 or "__OPEN__" not in out:
                return f"Error: couldn't open the session: {out[-300:]}"
        else:
            # The program reads what the agent types from a fifo. Opened read-write,
            # it never sees end-of-file, and writing to it never blocks
            fifo, log, sh = base + ".in", base + ".log", "sh " + q(base + ".sh")
            if backend == "pty":
                helper = f"{self.store}/pty_helper.py"
                setup = f"printf %s {q(PTY_HELPER)} > {q(helper)} && "
                program = f"python3 {q(helper)} {q(fifo)} {q(log)} sh {q(base + '.sh')} < /dev/null"
            else:  # util-linux script
                setup = ""
                # Ctrl-C back on for the program (a background start ignores it), where
                # env can do that (coreutils 8.31+)
                reset = (
                    "$(env --default-signal=INT true 2>/dev/null && "
                    "echo --default-signal=INT,QUIT,TSTP)"
                )
                program = f"env {reset} TERM=dumb script -q -f -c {q(sh)} {q(log)} 0<> {q(fifo)}"
            # Job control on (set -m): a shell without it starts background commands
            # with Ctrl-C ignored, and the programs in the session would inherit that
            launch = (
                f"set -m; {prepare} && {setup}rm -f {q(fifo)} && mkfifo {q(fifo)} && "
                f"if command -v setsid >/dev/null 2>&1; then "
                f"setsid {program} > /dev/null 2>&1 & "
                f"else {program} > /dev/null 2>&1 & fi; "
                "echo __PID__$!"
            )
            code, out = await self.run(launch)
            match = re.search(r"__PID__(\d+)", out)
            if code != 0 or not match:
                return f"Error: couldn't open the session: {out[-300:]}"
            session.pid = int(match.group(1))
        self.sessions[name] = session
        output = await self._wait(session, 0, "", 5)
        return (
            f"Opened terminal session {name} ({backend}). It will be closed after "
            f"{_duration(self.max_seconds)} or when you finish.\n{output}"
        )

    async def terminal_send(
        self,
        name: str,
        text: str = "",
        keys: list[str] | None = None,
        enter: bool = True,
        wait_for: str = "",
        timeout: int = 10,
    ) -> str:
        session, error = await self._get_open(name)
        if error:
            return error
        keys = list(keys or [])
        if not text and not keys:
            return "Error: give text to type or keys to press."
        # Keys first (e.g. C-u to clear the line), then the text, then Enter
        steps: list[tuple[str, str]] = []
        for key in keys:
            normal = _key_name(key)
            if normal is None:
                return f"Error: unknown key {key!r}. Use {_KEY_HELP}."
            steps.append(("key", normal))
        if text:
            steps.append(("text", text))
            if enter:
                steps.append(("key", "Enter"))
        if text and await self._at_password_prompt(session):
            hint = (
                " Use terminal_password with the file or environment variable holding it."
                if self.allow_passwords
                else " Typing passwords is turned off for this agent; log in another way "
                "(a key, a token) or ask the user."
            )
            return f"Error: session {name} is asking for a password; text isn't typed there.{hint}"
        # The line Enter submits must be typed entirely in this call, so the guardrails
        # judged all of it (text typed earlier without Enter wasn't judged with it)
        pending, earlier = session.pending, bool(session.pending)
        for kind, value in steps:
            if kind == "text":
                pending += value
            elif value == "Enter" and earlier and pending:
                return (
                    f"Error: a partly typed line is waiting in {name} ({pending[:60]!r}). "
                    "Clear it first (keys ['C-u']), then send the whole line in one call "
                    "(text with enter=true)."
                )
            elif value == "Enter" or value in _CLEARS_LINE:
                pending, earlier = "", False
        start = await self._size(session)
        await self._send(session, steps)
        session.pending = pending
        session.sent_at, session.last_typed = start, text
        return await self._wait(session, start, wait_for, timeout, typed=text)

    async def terminal_read(
        self, name: str, wait_for: str = "", timeout: int = 10, lines: int = OUTPUT_LINES
    ) -> str:
        session = self.sessions.get(name)
        if session is None:
            return self._unknown(name)
        await self._refresh(session)
        if wait_for and session.open:
            # Anything since the agent last typed counts, shown already or not
            found = await self._wait_until(session, wait_for, timeout)
            if not found:
                note = f"({wait_for!r} didn't appear within {_limit(timeout)}s.)\n"
                return note + await self._screen(session, lines)
        return await self._screen(session, lines)

    async def terminal_close(self, name: str) -> str:
        session = self.sessions.get(name)
        if session is None:
            return self._unknown(name)
        await self._refresh(session)
        if not session.open:
            return f"Session {name} isn't open ({self._state(session)})."
        await self._close(session, "closed by the agent")
        return f"Closed session {name} after {session.seconds()}s."

    async def terminal_password(self, name: str, source: str) -> str:
        session, error = await self._get_open(name)
        if error:
            return error
        kind, _, where = source.partition(":")
        if kind == "file" and where:
            read = f"head -n 1 {shlex.quote(where)}"
        elif kind == "env" and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", where):
            read = f'printf %s "${{{where}}}"'
        else:
            return "Error: source must be file:/path or env:NAME."
        if not await self._at_password_prompt(session):
            return f"Error: session {name} isn't showing a password prompt."
        code, secret = await self.run(read)
        secret = secret.rstrip("\r\n")
        if code != 0 or not secret:
            return f"Error: couldn't read a password from {source}."
        start = await self._size(session)
        await self._send(session, [("text", secret), ("key", "Enter")])
        session.pending, session.sent_at, session.last_typed = "", start, ""
        session.passwords.append(source)
        self._secrets.add(secret)
        return await self._wait(session, start, "", 10)

    # -- harness rules ------------------------------------------------------------------

    async def close_all(self, reason: str = "the run ended") -> None:
        """Close every open session (at the end of a run)."""
        for session in self.sessions.values():
            if session.open:
                await self._close(session, f"closed because {reason}")
        if any(s.backend == "tmux" for s in self.sessions.values()):
            await self.run(f"{self._tmux} kill-server 2>/dev/null; true")

    async def finish_check(self, final_text: str) -> str | None:
        """Finish check: sessions still open when the agent says it's done."""
        await self._refresh()
        opened = [s for s in self.sessions.values() if s.open]
        if not opened:
            return None
        listed = "\n".join(f"  {self._line(s)}" for s in opened)
        return (
            f"Terminal sessions still open ({len(opened)}):\n{listed}\n\n"
            "They will be closed when you finish, ending whatever runs in them. If the "
            "task needs something to keep running afterwards, start it so it outlives "
            "the session; otherwise close them."
        )

    def summary(self) -> list[dict]:
        return [
            {
                "name": s.name,
                "command": s.command,
                "backend": s.backend,
                "seconds": s.seconds(),
                "exit_code": s.exit_code,
                "closed": s.closed,
                "passwords_typed": len(s.passwords),
            }
            for s in self.sessions.values()
        ]

    def attach(self, agent: Any) -> None:
        name = {"type": "string", "description": "The session's name"}
        wait = {
            "wait_for": {"type": "string", "description": "Text to wait for"},
            "timeout": {"type": "integer", "description": f"Seconds, at most {MAX_WAIT}"},
        }
        agent.register_tool(
            "terminal_open",
            OPEN_DESCRIPTION,
            self.terminal_open,
            {
                "type": "object",
                "properties": {
                    "command": {"type": "string", "description": "Program; empty for a shell"},
                    "name": {"type": "string", "description": "Optional short name"},
                },
            },
        )
        agent.register_tool(
            "terminal_send",
            SEND_DESCRIPTION,
            self.terminal_send,
            {
                "type": "object",
                "properties": {
                    "name": name,
                    "text": {"type": "string", "description": "Text to type"},
                    "keys": {"type": "array", "items": {"type": "string"}},
                    "enter": {"type": "boolean", "description": "Press Enter after text"},
                    **wait,
                },
                "required": ["name"],
            },
        )
        agent.register_tool(
            "terminal_read",
            READ_DESCRIPTION,
            self.terminal_read,
            {
                "type": "object",
                "properties": {
                    "name": name,
                    **wait,
                    "lines": {"type": "integer", "description": "Lines to show"},
                },
                "required": ["name"],
            },
            risk="low",
        )
        agent.register_tool(
            "terminal_close",
            CLOSE_DESCRIPTION,
            self.terminal_close,
            {"type": "object", "properties": {"name": name}, "required": ["name"]},
            risk="low",
        )
        if self.allow_passwords:
            agent.register_tool(
                "terminal_password",
                PASSWORD_DESCRIPTION,
                self.terminal_password,
                {
                    "type": "object",
                    "properties": {
                        "name": name,
                        "source": {"type": "string", "description": "file:/path or env:NAME"},
                    },
                    "required": ["name", "source"],
                },
                # Using a credential asks first unless the agent's rules allow it
                risk="high",
            )
        agent.add_finish_check(self.finish_check)
        agent.add_run_end_hook(self.close_all)

    # -- helpers ------------------------------------------------------------------------

    async def _pick_backend(self) -> str | None:
        checks = {
            "tmux": "command -v tmux",
            "pty": "command -v python3",
            "script": "script --version 2>&1 | grep -q util-linux",
        }
        wanted = list(checks) if self.backend == "auto" else [self.backend]
        _, out = await self.run(
            " ".join(f"{checks[w]} >/dev/null 2>&1 && echo __{w}__;" for w in wanted)
        )
        return next((w for w in wanted if f"__{w}__" in out), None)

    async def _get_open(self, name: str) -> tuple[Session, str]:
        session = self.sessions.get(name)
        if session is None:
            return session, self._unknown(name)  # type: ignore[return-value]
        await self._refresh(session)
        if not session.open:
            tail = await self._screen(session, 20)
            return session, f"Error: session {name} isn't open ({self._state(session)}).\n{tail}"
        return session, ""

    async def _send(self, session: Session, steps: list[tuple[str, str]]) -> None:
        # The terminal throws away input that's waiting when it delivers a signal
        # (C-c, C-z, C-\\), so anything typed after one is sent a moment later
        chunk: list[tuple[str, str]] = []
        for i, step in enumerate(steps):
            chunk.append(step)
            if step[1] in _SIGNAL_KEYS and i < len(steps) - 1:
                await self._write(session, chunk)
                await asyncio.sleep(0.5)
                chunk = []
        if chunk:
            await self._write(session, chunk)

    async def _write(self, session: Session, steps: list[tuple[str, str]]) -> None:
        q = shlex.quote
        if session.backend == "tmux":
            parts = []
            for kind, value in steps:
                if kind == "text":
                    parts.append(f"{self._tmux} send-keys -t {_pane(session)} -l -- {q(value)}")
                else:
                    parts.append(f"{self._tmux} send-keys -t {_pane(session)} {_tmux_key(value)}")
            await self.run(" && ".join(parts))
            return
        data = b"".join(
            value.encode() if kind == "text" else _pty_key(value) for kind, value in steps
        )
        # Octal escapes keep every byte intact through the shell; <> opens the fifo
        # without blocking even if the helper has gone
        octal = "".join(f"\\{b:03o}" for b in data)
        await self.run(f"printf '{octal}' 1<> {q(session.base + '.in')}")

    async def _size(self, session: Session) -> int:
        _, out = await self.run(f"wc -c < {shlex.quote(session.log)} 2>/dev/null || echo 0")
        try:
            return int(out.strip() or 0)
        except ValueError:
            return 0

    async def _new_output(self, session: Session, start: int) -> str:
        _, raw = await self.run(
            f"tail -c +{start + 1} {shlex.quote(session.log)} 2>/dev/null | head -c 400000"
        )
        return self._text(raw)

    def _text(self, raw: str) -> str:
        """Plain text of terminal output, without `script`'s header and with passwords masked."""
        text = "\n".join(
            line
            for line in clean(raw).split("\n")
            if not line.startswith(("Script started on ", "Script done on "))
        )
        for secret in self._secrets:
            text = text.replace(secret, "********")
        return text

    async def _wait_until(self, session: Session, text: str, timeout: int) -> bool:
        deadline = time.monotonic() + _limit(timeout)
        while True:
            output = await self._new_output(session, session.sent_at)
            if text in output.replace(session.last_typed, "", 1):
                return True
            await self._refresh(session)
            if not session.open or time.monotonic() >= deadline:
                return False
            await asyncio.sleep(0.5)

    async def _wait(
        self, session: Session, start: int, wait_for: str, timeout: int, typed: str = ""
    ) -> str:
        """Wait for `wait_for`, or until output stops changing; return the new output.

        The terminal echoes what was typed, so `wait_for` is looked for after the echo.
        """
        began = time.monotonic()
        deadline = began + _limit(timeout)
        found = False
        last, still_since = -1, time.monotonic()
        while time.monotonic() < deadline:
            await asyncio.sleep(0.3)
            size = await self._size(session)
            if wait_for:
                if wait_for in (await self._new_output(session, start)).replace(typed, "", 1):
                    found = True
                    break
            elif size != last:
                last, still_since = size, time.monotonic()
            elif time.monotonic() - still_since >= SETTLE and (
                size > start or time.monotonic() - began >= QUIET
            ):
                break
            await self._refresh(session)
            if not session.open:
                break
        output = _tail(await self._new_output(session, start), OUTPUT_LINES)
        session.seen = await self._size(session)
        notes = []
        if wait_for and not found:
            notes.append(f"({wait_for!r} didn't appear within {_limit(timeout)}s.)")
        if not session.open:
            notes.append(f"(Session {session.name} has ended: {self._state(session)}.)")
        if not output.strip():
            output = "(no output yet)"
        return "\n".join([output, *notes])

    async def _screen(self, session: Session, lines: int) -> str:
        lines = max(1, min(int(lines), 500))
        if session.backend == "tmux" and session.open:
            code, out = await self.run(
                f"{self._tmux} capture-pane -p -t {_pane(session)} -S -{lines}"
            )
            if code == 0:
                session.seen = await self._size(session)
                screen = _tail(self._text(out).rstrip(), lines)
                return f"{self._line(session)}\nScreen:\n{screen}"
        _, raw = await self.run(f"tail -c 200000 {shlex.quote(session.log)} 2>/dev/null")
        session.seen = await self._size(session)
        text = _tail(self._text(raw), lines)
        return f"{self._line(session)}\nLast output:\n{text or '(none)'}"

    async def _at_password_prompt(self, session: Session) -> bool:
        _, raw = await self.run(f"tail -c 2000 {shlex.quote(session.log)} 2>/dev/null")
        lines = [line for line in clean(raw).splitlines() if line.strip()]
        return bool(lines) and bool(PASSWORD_PROMPT.search(lines[-1]))

    async def _refresh(self, session: Session | None = None) -> None:
        """Read exit codes of ended sessions; close sessions past their time limit."""
        for s in [session] if session else list(self.sessions.values()):
            if not s.open:
                continue
            exit_file = shlex.quote(s.base + ".exit")
            if s.backend == "tmux":
                alive = f"{self._tmux} has-session -t {shlex.quote('=' + s.name)} 2>/dev/null"
            else:
                alive = f"kill -0 {s.pid} 2>/dev/null"
            _, out = await self.run(
                f"if [ -f {exit_file} ]; then echo __EXIT__$(cat {exit_file}); "
                f"elif {alive}; then echo __OPEN__; else echo __GONE__; fi"
            )
            if m := re.search(r"__EXIT__(-?\d+)", out):
                s.end(exit_code=int(m.group(1)))
            elif "__GONE__" in out:
                s.end(closed="ended without an exit code")
            elif s.seconds() > self.max_seconds:
                await self._close(s, f"closed by the harness: over the {self.max_seconds}s limit")

    async def _close(self, session: Session, reason: str) -> None:
        if session.backend == "tmux":
            _, out = await self.run(
                f"{self._tmux} list-panes -t {shlex.quote('=' + session.name)} -F '#{{pane_pid}}' "
                "2>/dev/null"
            )
            for pid in re.findall(r"\d+", out):
                await kill_tree(self.run, int(pid))
            await self.run(
                f"{self._tmux} kill-session -t {shlex.quote('=' + session.name)} 2>/dev/null; true"
            )
        else:
            await kill_tree(self.run, session.pid)
        session.end(closed=reason)

    def _line(self, session: Session) -> str:
        command = " ".join((session.command or "shell").split())
        short = command[:80] + ("..." if len(command) > 80 else "")
        return f"{session.name}: {self._state(session)}, {session.seconds()}s, `{short}`"

    @staticmethod
    def _state(session: Session) -> str:
        if session.exit_code is not None:
            return f"ended, exit code {session.exit_code}"
        return session.closed or "open"

    def _unknown(self, name: str) -> str:
        names = ", ".join(self.sessions) or "none yet"
        return f"Error: no session named {name!r} (sessions: {names})."


# -- text -------------------------------------------------------------------------------

_OSC = re.compile(r"\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)")
_CSI = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")
_ESC = re.compile(r"\x1b[@-Z\\-_]|\x1b[()][A-Za-z0-9]")
_CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")


def clean(raw: str) -> str:
    """Terminal output as plain text: escape sequences removed, \\r and \\b applied."""
    text = _OSC.sub("", raw)
    text = _CSI.sub("", text)
    text = _ESC.sub("", text)
    lines = []
    for line in text.replace("\r\n", "\n").split("\n"):
        if "\r" in line:  # a carriage return rewrites the line from its start
            parts = [p for p in line.split("\r")]
            line = parts[0]
            for part in parts[1:]:
                line = part + line[len(part) :]
        while "\b" in line:
            i = line.index("\b")
            line = line[: max(0, i - 1)] + line[i + 1 :]
        lines.append(_CONTROL.sub("", line))
    return "\n".join(lines)


def _tail(text: str, lines: int) -> str:
    text = "\n".join(text.rstrip().splitlines()[-lines:])
    if len(text) > MAX_OUTPUT_CHARS:
        text = "..." + text[-MAX_OUTPUT_CHARS:]
    return text


def _key_name(key: str) -> str | None:
    if m := _CTRL.match(key.strip()):
        return f"C-{m.group(1).lower()}"
    k = key.strip().lower().replace("_", "").replace(" ", "")
    k = {"return": "enter", "esc": "escape", "bspace": "backspace", "pgup": "pageup"}.get(k, k)
    k = {"pgdn": "pagedown", "pgdown": "pagedown"}.get(k, k)
    if k in _KEYS:
        return "Enter" if k == "enter" else k
    return None


def _pane(session: Session) -> str:
    """tmux target for the session's pane; "=" asks for the exact name, not a prefix."""
    return shlex.quote(f"={session.name}:")


def _tmux_key(name: str) -> str:
    if name.startswith("C-"):
        return shlex.quote(name)
    return _KEYS["enter" if name == "Enter" else name][0]


def _pty_key(name: str) -> bytes:
    if name.startswith("C-"):
        return bytes([ord(name[2]) & 0x1F])
    return _KEYS["enter" if name == "Enter" else name][1]


_KEY_HELP = (
    "C-<letter>, Enter, Tab, Escape, Backspace, Space, Up, Down, Left, Right, Home, End, "
    "PageUp, PageDown"
)


def _limit(timeout: Any) -> int:
    try:
        return max(1, min(int(timeout), MAX_WAIT))
    except (TypeError, ValueError):
        return 10


def _duration(seconds: int) -> str:
    if seconds < 120:
        return f"{seconds} seconds"
    if seconds < 7200:
        return f"{seconds // 60} minutes"
    return f"{seconds // 3600} hours"
