"""Snapshots: copy workspace files before the agent's commands touch them.

An agent can damage data with a command that looks harmless: opening a SQLite
database folds its WAL file into the database, a script rewrites a file in place,
a cleanup deletes the wrong folder. Guardrails judge what a command looks like;
snapshots make sure there is a copy to go back to whatever it turns out to do.

    agent = Agent(provider, snapshots=True)          # snapshot the safe zone folders
    agent = Agent(provider, snapshots=["./data"])    # or these folders

What gets copied, before the command runs:
- each workspace folder, before the agent's first tool call (skipped above a size cap)
- each workspace file or folder a tool call names, the first time one does, together
  with the files that belong to it (`x.db` with `x.db-wal`, `x.db-shm`,
  `x.db-journal`). Reads count: opening a file can change it.

The agent gets two tools, `list_snapshots` and `restore_snapshot`, and a line in its
instructions saying the copies exist. Restoring only ever writes inside the
workspace folders.

Copies are made with shell commands (`cp -a`), run by `run`: on this machine by
default, or wherever the agent's commands run (a container, a remote host) when
you pass your own runner.
"""

from __future__ import annotations

import asyncio
import logging
import posixpath
import re
import shlex
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import PurePosixPath
from typing import Any

from teotl.core.types import SHELL_TOOLS, shell_command

logger = logging.getLogger(__name__)

Runner = Callable[[str], Awaitable[tuple[int, str]]]

# Files that belong with a file: SQLite's write-ahead log, shared memory and journal
COMPANIONS = ("-wal", "-shm", "-journal")
TOOL_NAMES = ("list_snapshots", "restore_snapshot")

# Paths in a command: /abs/path, ./rel, ../rel, ~/rel. Stops at shell syntax.
_PATH = re.compile(r"""(?:^|(?<=[\s='"(:,]))((?:/|\./|\.\./|~/)[^\s'"`;|&<>(){}$,]*)""")
# A bare word with an extension (`main.db`, `data/out.csv`): resolved against the cwd
_FILE_WORD = re.compile(r"^[\w][\w.+-]*(?:/[\w.+-]+)*\.[A-Za-z0-9]{1,8}$")
# A file name in quotes inside code: python3 -c "sqlite3.connect('main.db')"
_QUOTED_FILE = re.compile(r"""['"]([\w][\w.+-]*(?:/[\w.+-]+)*\.[A-Za-z0-9]{1,8})['"]""")
_CD = re.compile(r"""(?:^|&&|;|\n)\s*cd\s+(['"]?)(/[^\s'";&|]*)\1""")
_GLOB = re.compile(r"[*?\[]")
MAX_PATHS_PER_CALL = 20


# Tools that only read the files they name
_READ_ONLY_TOOLS = frozenset({"view_image"})


async def run_here(command: str) -> tuple[int, str]:
    """Run a shell command on this machine."""
    process = await asyncio.create_subprocess_exec(
        "/bin/sh",
        "-c",
        command,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
    )
    out, _ = await process.communicate()
    return process.returncode or 0, out.decode(errors="replace")


@dataclass
class Copy:
    """One snapshot: `path` as it was before `reason`."""

    path: str
    copy: str
    reason: str
    kind: str  # "start" (workspace folder before the first call) or "touch"
    companions: list[str] = field(default_factory=list)  # e.g. ["-wal"]


def _q(path: str) -> str:
    return shlex.quote(path)


def _norm(path: str) -> str:
    """Collapse `..` and `.`, so `/app/../etc` can't pass for a path inside /app."""
    return posixpath.normpath(path) if path.startswith("/") else path


def _inside(path: str, root: str) -> bool:
    return path == root or path.startswith(root.rstrip("/") + "/")


class Snapshots:
    """Copies of workspace files taken before tool calls touch them.

    Args:
        roots: The workspace folders (absolute paths where the commands run).
        store: Where copies go. Must be outside every root, so the agent's own
            cleanup can't delete them.
        run: Runs a shell command where the agent's commands run; returns
            (exit code, output). Defaults to this machine.
        cwd: Folder that relative paths in commands are resolved against.
        max_start_mb: Workspace folders bigger than this aren't copied up front
            (files are still copied when a command names them).
        max_path_mb: A named file or folder bigger than this isn't copied.
        audit: Optional callable(event, path, detail) for an audit trail.
    """

    def __init__(
        self,
        roots: list[str],
        store: str,
        *,
        run: Runner | None = None,
        cwd: str | None = None,
        max_start_mb: int = 1000,
        max_path_mb: int = 200,
        audit: Callable[[str, str, str], None] | None = None,
    ) -> None:
        self.roots = [_norm(str(r)).rstrip("/") or "/" for r in roots]
        if not self.roots:
            raise ValueError("snapshots need at least one workspace folder")
        for root in self.roots:
            if not root.startswith("/"):
                raise ValueError(f"snapshot folder must be an absolute path: {root}")
            if root == "/":
                raise ValueError("snapshots can't cover / (use specific folders)")
        self.store = _norm(str(store)).rstrip("/")
        if any(_inside(self.store, r) or _inside(r, self.store) for r in self.roots):
            raise ValueError(f"snapshot store {self.store} must be outside {self.roots}")
        self.run = run or run_here
        self.cwd = cwd or self.roots[0]
        self.max_start_kb = max_start_mb * 1024
        self.max_path_kb = max_path_mb * 1024
        self.audit = audit
        self.copies: list[Copy] = []
        self.skipped: list[str] = []  # "path: reason", for list_snapshots
        self._started = False
        self._seen: set[str] = set()  # paths already copied (or found too big)
        self._lock = asyncio.Lock()

    # -- taking snapshots -------------------------------------------------------------

    async def before_tool_call(self, event: Any, **_: Any) -> Any:
        """tool_call hook: copy what this call may touch, then let it run."""
        if event.blocked:
            return event
        call = event.data
        if call.name in TOOL_NAMES:
            return event
        try:
            async with self._lock:
                if not self._started:
                    self._started = True
                    await self._snapshot_roots()
                if call.name not in _READ_ONLY_TOOLS:  # nothing to restore after a read
                    await self._snapshot_paths(self.paths_in(call), call)
        except Exception as e:  # a failed copy must not stop the agent
            logger.warning(f"Snapshot failed: {e}")
            self.skipped.append(f"(snapshot error: {e})")
        return event

    async def _snapshot_roots(self) -> None:
        script = []
        for root in self.roots:
            dest = self.store + "/start" + root
            script.append(
                f"if [ -e {_q(root)} ]; then s=$(du -sk {_q(root)} | cut -f1); "
                f'if [ "$s" -le {self.max_start_kb} ]; then '
                f"mkdir -p {_q(str(PurePosixPath(dest).parent))} && "
                f"cp -a {_q(root)} {_q(dest)} && echo + {_q(root)}; "
                f'else echo ! {_q(root)} "$s"; fi; fi'
            )
        out = await self._run(script)
        for line in out:
            if line.startswith("+ "):
                path = line[2:]
                self._add(Copy(path, self.store + "/start" + path, "the start of the run", "start"))
            elif line.startswith("! "):
                path, _, kb = line[2:].rpartition(" ")
                self.skipped.append(f"{path}: too big to copy at the start ({_mb(kb)})")

    async def _snapshot_paths(self, paths: list[str], call: Any) -> None:
        todo = [p for p in paths if p not in self._seen]
        if not todo:
            return
        script = []
        for path in todo:
            for suffix in ("", *COMPANIONS):
                src = path + suffix
                dest = self.store + "/touch" + src
                # Companions are copied only alongside a file that was copied
                guard = f"[ -e {_q(src)} ] && [ ! -e {_q(dest)} ]"
                if suffix:
                    guard = f"[ -f {_q(path)} ] && " + guard
                script.append(
                    f"if {guard}; then s=$(du -sk {_q(src)} | cut -f1); "
                    f'if [ "$s" -le {self.max_path_kb} ]; then '
                    f"mkdir -p {_q(str(PurePosixPath(dest).parent))} && "
                    f"cp -a {_q(src)} {_q(dest)} && echo + {_q(src)}; "
                    f'else echo ! {_q(src)} "$s"; fi; fi'
                )
        out = await self._run(script)
        copied = {line[2:] for line in out if line.startswith("+ ")}
        reason = describe(call)
        for path in todo:
            if path in copied:
                self._seen.add(path)
                companions = [s for s in COMPANIONS if path + s in copied]
                self._add(Copy(path, self.store + "/touch" + path, reason, "touch", companions))
        for line in out:
            if line.startswith("! "):
                path, _, kb = line[2:].rpartition(" ")
                self._seen.add(path)
                self.skipped.append(f"{path}: too big to copy ({_mb(kb)})")

    def _add(self, copy: Copy) -> None:
        self.copies.append(copy)
        if self.audit:
            self.audit("snapshot", copy.path, copy.reason)

    async def _run(self, script: list[str]) -> list[str]:
        code, out = await self.run("\n".join(script))
        if code != 0:
            logger.warning(f"Snapshot command exited {code}: {out[-500:]}")
        return [line.strip() for line in out.splitlines() if line.strip()]

    # -- which paths a call touches -----------------------------------------------------

    def paths_in(self, call: Any) -> list[str]:
        """Workspace paths a tool call names (absolute, inside a root, not a root)."""
        if call.name in SHELL_TOOLS:
            texts = [shell_command(call.name, call.args)]
        else:
            texts = list(_strings(call.args))
        found: list[str] = []
        for text in texts:
            cwd = self.cwd
            cd = _CD.search(text)
            if cd:
                cwd = cd.group(2)
            for raw in _candidates(text):
                path = self._resolve(raw, cwd)
                if path and path not in found:
                    found.append(path)
        return found[:MAX_PATHS_PER_CALL]

    def _resolve(self, raw: str, cwd: str) -> str | None:
        raw = raw.rstrip(".,:;")
        glob = _GLOB.search(raw)
        if glob:  # rm -rf /app/build/* -> copy /app/build
            raw = raw[: glob.start()].rpartition("/")[0] or "/"
        if raw.startswith("~"):
            return None  # home folders aren't workspace folders
        path = _norm(raw if raw.startswith("/") else cwd + "/" + raw).rstrip("/")
        if not path or path in self.roots or _inside(path, self.store):
            return None
        if any(_inside(path, root) for root in self.roots):
            return path
        return None

    # -- restoring ----------------------------------------------------------------------

    def summary(self) -> str:
        """What list_snapshots tells the agent."""
        if not self.copies and not self.skipped:
            return "No snapshots yet: they are taken before your first command runs."
        lines = []
        for c in self.copies:
            extra = f" (with {', '.join(c.companions)})" if c.companions else ""
            lines.append(f"- {c.path}{extra}: as it was before {c.reason}")
        lines += [f"- not copied: {s}" for s in self.skipped]
        lines.append(
            "restore_snapshot(path) puts back the copy taken just before your first "
            "command that touched it; from_start=true uses the copy from the start of "
            "the run. Any path inside a snapshotted folder can be restored."
        )
        return "\n".join(lines)

    def source_for(self, path: str, from_start: bool = False) -> tuple[Copy, str] | None:
        """The copy to restore `path` from, and the file inside it."""
        candidates = [c for c in self.copies if _inside(path, c.path)]
        if from_start:
            candidates = [c for c in candidates if c.kind == "start"]
        if not candidates:
            return None
        # A copy of the path itself beats a copy of a folder above it; touch beats start
        best = max(candidates, key=lambda c: (len(c.path), c.kind == "touch"))
        return best, best.copy + path[len(best.path) :]

    async def restore(self, path: str, from_start: bool = False) -> str:
        """Put `path` back as it was in its snapshot."""
        path = self._resolve(path, self.cwd) or _norm(path).rstrip("/")
        if not any(_inside(path, root) for root in self.roots):
            return f"Error: {path} is not inside a snapshotted folder ({', '.join(self.roots)})."
        found = self.source_for(path, from_start)
        if found is None:
            return f"Error: there is no snapshot of {path}. Call list_snapshots to see them."
        copy, src = found
        root = next(r for r in self.roots if _inside(path, r))
        companions = copy.companions if copy.path == path else list(COMPANIONS)
        script = []
        if path != root:
            # Through a symlink, a path inside the workspace can name a file outside
            # it: refuse unless its nearest existing folder really is inside
            script.append(
                f"d={_q(str(PurePosixPath(path).parent))}; "
                'while [ ! -e "$d" ]; do d=$(dirname "$d"); done; '
                f'real=$(cd "$d" && pwd -P); top=$(cd {_q(root)} && pwd -P); '
                'case "$real/" in "$top"/*) ;; *) echo \'? outside\'; exit 0;; esac'
            )
        script += [
            f"if [ ! -e {_q(src)} ]; then echo '? missing'; exit 0; fi",
            f"rm -rf {_q(path)} && mkdir -p {_q(str(PurePosixPath(path).parent))} "
            f"&& cp -a {_q(src)} {_q(path)} && echo '+ restored'",
        ]
        for suffix in COMPANIONS:
            # Put back the files that belonged with it, and remove ones that didn't
            # exist then (a stale WAL would change the restored database again)
            if suffix in companions or copy.path != path:
                script.append(
                    f"if [ -e {_q(src + suffix)} ]; then rm -rf {_q(path + suffix)} && "
                    f"cp -a {_q(src + suffix)} {_q(path + suffix)}; "
                    f"else rm -f {_q(path + suffix)}; fi"
                )
            else:
                script.append(f"rm -f {_q(path + suffix)}")
        out = await self._run(script)
        if "? outside" in out:
            return f"Error: {path} leads outside the workspace (through a symlink)."
        if "? missing" in out:
            return (
                f"{path} did not exist when that snapshot was taken ({copy.reason}); "
                "nothing was changed."
            )
        if "+ restored" not in out:
            return f"Error: restoring {path} failed."
        if self.audit:
            self.audit("restore", path, copy.reason)
        return f"Restored {path} to how it was before {copy.reason}."

    # -- agent wiring -------------------------------------------------------------------

    def instructions(self) -> str:
        return (
            "## Snapshots\n\n"
            f"Files in {', '.join(self.roots)} are copied before your commands touch "
            "them (and the whole folder before your first command). If a command "
            "damaged or lost data, call list_snapshots, then restore_snapshot(path) "
            "to put it back, and try a safer way."
        )

    def attach(self, agent: Any) -> None:
        """Hook into an agent: snapshot before tool calls, add the restore tools."""
        agent.events.on("tool_call", self.before_tool_call, priority=50)

        async def list_snapshots() -> str:
            return self.summary()

        async def restore_snapshot(path: str, from_start: bool = False) -> str:
            return await self.restore(path, from_start)

        agent.register_tool(
            "list_snapshots",
            "List the snapshots (copies of workspace files taken before your commands "
            "touched them) that restore_snapshot can put back.",
            list_snapshots,
        )
        agent.register_tool(
            "restore_snapshot",
            "Put a workspace file or folder back as it was before your first command "
            "that touched it (or, with from_start, as it was at the start of the run). "
            "Use when a command damaged or deleted data.",
            restore_snapshot,
            {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "File or folder to restore"},
                    "from_start": {
                        "type": "boolean",
                        "description": "Use the copy from the start of the run",
                    },
                },
                "required": ["path"],
            },
            # Restores write only inside the workspace folders, from copies taken there
            risk="low",
        )


def describe(call: Any) -> str:
    """A short description of a tool call, for the snapshot list."""
    if call.name in SHELL_TOOLS:
        command = " ".join(shell_command(call.name, call.args).split())
        return f"`{command[:80]}{'...' if len(command) > 80 else ''}`"
    return f"the {call.name} call"


def _candidates(text: str) -> list[str]:
    found = [m.group(1) for m in _PATH.finditer(text)]
    try:
        words = shlex.split(text, comments=False)
    except ValueError:
        words = text.split()
    found += [w for w in words if _FILE_WORD.match(w)]
    found += _QUOTED_FILE.findall(text)
    return found


def _strings(value: Any) -> list[str]:
    if isinstance(value, str):
        return [value]
    if isinstance(value, dict):
        return [s for v in value.values() for s in _strings(v)]
    if isinstance(value, list | tuple):
        return [s for v in value for s in _strings(v)]
    return []


def _mb(kb: str) -> str:
    try:
        return f"{int(kb) / 1024:.0f} MB"
    except ValueError:
        return "size unknown"
