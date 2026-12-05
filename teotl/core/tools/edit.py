"""edit_file: change a file by replacing exact text.

Agents that edit with `sed` or a Python one-liner often change more than they meant
(a regex that matches twice, a line rewritten with quotes added). This tool changes
only the text it is given, and fails loudly instead of guessing:

- `old_text` must appear exactly once (or pass `replace_all`), character for
  character, including whitespace
- an empty `old_text` creates a file that doesn't exist yet

It reads and writes files on this machine by default, or wherever the agent's
commands run when given a runner (the same kind snapshots use), so it works inside
a container too.

    agent = Agent(provider, edit_tool=True)
"""

from __future__ import annotations

import base64
import shlex
import uuid
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

Runner = Callable[[str], Awaitable[tuple[int, str]]]

MAX_BYTES = 2_000_000
CHUNK = 64_000  # base64 characters per command (a multiple of 4), under shell arg limits
CONTEXT_LINES = 3

DESCRIPTION = (
    "Edit a file by replacing exact text. old_text must match the file exactly "
    "(including whitespace and indentation) and appear exactly once, unless "
    "replace_all is true; only that text changes. Use an empty old_text to create a "
    "new file. Prefer this over sed, awk or scripts for changing files: it can't "
    "change more than you give it."
)

PARAMETERS = {
    "type": "object",
    "properties": {
        "path": {"type": "string", "description": "Absolute path of the file"},
        "old_text": {"type": "string", "description": "Exact text to replace"},
        "new_text": {"type": "string", "description": "Text to put in its place"},
        "replace_all": {
            "type": "boolean",
            "description": "Replace every occurrence instead of exactly one",
        },
    },
    "required": ["path", "old_text", "new_text"],
}


class EditError(Exception):
    pass


class EditTool:
    """The edit_file tool.

    Args:
        run: Runs a shell command where the agent's commands run; returns
            (exit code, output). Without one, files are edited on this machine.
        cwd: Folder relative paths are resolved against.
    """

    def __init__(self, run: Runner | None = None, cwd: str | None = None) -> None:
        self.run = run
        self.cwd = cwd

    async def edit(self, path: str, old_text: str, new_text: str, replace_all: bool = False) -> str:
        try:
            path = self._absolute(path)
            current = await self._read(path)
            if current is None:
                if old_text:
                    raise EditError(f"{path} does not exist.")
                await self._write(path, new_text)
                return f"Created {path} ({_count_lines(new_text)} lines)."
            if not old_text:
                raise EditError(
                    f"{path} already exists: give the text to replace in old_text "
                    "(an empty old_text only creates new files)."
                )
            count = current.count(old_text)
            if count == 0:
                raise EditError(
                    f"old_text was not found in {path}. It must match exactly, "
                    "including whitespace and line breaks: read the file and copy the "
                    "text from it."
                )
            if count > 1 and not replace_all:
                raise EditError(
                    f"old_text appears {count} times in {path}. Include more of the "
                    "surrounding text so it matches once, or set replace_all."
                )
            start = current.index(old_text)
            updated = current.replace(old_text, new_text, -1 if replace_all else 1)
            await self._write(path, updated)
        except EditError as e:
            return f"Error: {e}"
        done = f"Edited {path}: replaced {count if replace_all else 1} occurrence(s)."
        return done + "\n" + _snippet(updated, start, len(new_text))

    def _absolute(self, path: str) -> str:
        if path.startswith("/"):
            return path
        if path.startswith("~"):
            raise EditError("Use an absolute path, not ~.")
        base = self.cwd or str(Path.cwd())
        return base.rstrip("/") + "/" + path

    # -- reading and writing, here or through the runner --------------------------------

    async def _read(self, path: str) -> str | None:
        if self.run is None:
            p = Path(path)
            if not p.exists():
                return None
            if not p.is_file():
                raise EditError(f"{path} is not a regular file.")
            if p.stat().st_size > MAX_BYTES:
                raise EditError(f"{path} is too big to edit with this tool.")
            return _decode(p.read_bytes(), path)
        q = shlex.quote(path)
        code, out = await self.run(
            f"if [ ! -e {q} ]; then echo __MISSING__; "
            f"elif [ ! -f {q} ]; then echo __NOTFILE__; "
            f'elif [ "$(wc -c < {q})" -gt {MAX_BYTES} ]; then echo __TOOBIG__; '
            f"else base64 < {q}; fi"
        )
        out = out.strip()
        if out == "__MISSING__":
            return None
        if out == "__NOTFILE__":
            raise EditError(f"{path} is not a regular file.")
        if out == "__TOOBIG__":
            raise EditError(f"{path} is too big to edit with this tool.")
        if code != 0:
            raise EditError(f"couldn't read {path}: {out[-300:]}")
        try:
            data = base64.b64decode("".join(out.split()), validate=True)
        except ValueError as e:
            raise EditError(f"couldn't read {path}: {e}") from e
        return _decode(data, path)

    async def _write(self, path: str, text: str) -> None:
        data = text.encode()
        if self.run is None:
            p = Path(path)
            p.parent.mkdir(parents=True, exist_ok=True)
            with p.open("wb") as f:  # rewrite in place: keeps the file's mode and owner
                f.write(data)
            return
        encoded = base64.b64encode(data).decode()
        tmp = f"/tmp/.teotl-edit-{uuid.uuid4().hex}"
        q, qt = shlex.quote(path), shlex.quote(tmp)
        chunks = [encoded[i : i + CHUNK] for i in range(0, len(encoded), CHUNK)] or [""]
        for i, chunk in enumerate(chunks):
            op = ">" if i == 0 else ">>"
            code, out = await self.run(f"printf %s {shlex.quote(chunk)} | base64 -d {op} {qt}")
            if code != 0:
                await self.run(f"rm -f {qt}")
                raise EditError(f"couldn't write {path}: {out[-300:]}")
        # cat into the file (not mv) so it keeps its mode, owner and hard links
        parent = shlex.quote(str(Path(path).parent))
        code, out = await self.run(
            f"mkdir -p {parent} && cat {qt} > {q}; s=$?; rm -f {qt}; exit $s"
        )
        if code != 0:
            raise EditError(f"couldn't write {path}: {out[-300:]}")

    # -- agent wiring -------------------------------------------------------------------

    def attach(self, agent: Any) -> None:
        agent.register_tool("edit_file", DESCRIPTION, self.edit, PARAMETERS, risk="medium")


def _decode(data: bytes, path: str) -> str:
    try:
        return data.decode()
    except UnicodeDecodeError as e:
        raise EditError(f"{path} isn't a UTF-8 text file.") from e


def _count_lines(text: str) -> int:
    return text.count("\n") + (0 if text.endswith("\n") or not text else 1)


def _snippet(text: str, start: int, length: int) -> str:
    """The edited lines with a few lines around them, numbered."""
    lines = text.splitlines()
    first = text.count("\n", 0, start)
    last = text.count("\n", 0, start + length)
    lo, hi = max(0, first - CONTEXT_LINES), min(len(lines), last + CONTEXT_LINES + 1)
    shown = [f"{n + 1:>5}  {lines[n]}" for n in range(lo, hi)]
    if len(shown) > 40:
        shown = shown[:20] + ["  ..."] + shown[-20:]
    return "\n".join(shown)
