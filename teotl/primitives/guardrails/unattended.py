"""What to do with "ask first" actions when nobody is watching.

Interactive runs ask a person. Unattended runs (no UI: headless `agent.run()`,
the planner-worker harness, the daemon) use one of three modes:

- ``safe_zone`` (default): allow the action only if it is a plain file operation
  whose every path is inside the agent's safe zone (its project folder);
  refuse everything else.
- ``refuse``: refuse every action that would need confirmation.
- ``approve``: approve everything that isn't blocked (the pre-0.2.9 behavior).
  Logged loudly; not recommended.

Blocked actions stay blocked in every mode.
"""

from __future__ import annotations

import logging
import os
import re
import shlex
from pathlib import Path
from typing import TYPE_CHECKING, Any

from teotl.core.types import SHELL_TOOLS, shell_command
from teotl.primitives.guardrails.bash_analyzer import sed_only_edits
from teotl.primitives.guardrails.shell_parser import ParseError, parse

if TYPE_CHECKING:
    from collections.abc import Iterable

logger = logging.getLogger(__name__)

MODES = ("safe_zone", "refuse", "approve")

# Commands whose effect is limited to the files named in their arguments
_FILE_COMMANDS = frozenset(
    {
        "rm",
        "rmdir",
        "mv",
        "cp",
        "mkdir",
        "touch",
        "tee",
        "echo",
        "printf",
        "cat",
        "sed",
        "ls",
        "pwd",
    }
)
# Commands that only read or report (arguments may be anything); fine to chain
_NEUTRAL_COMMANDS = frozenset({"true", "echo", "printf", "pwd", "ls"})
_FILE_TOOLS = frozenset(
    {"write_file", "create_file", "str_replace", "edit_file", "read_file", "view", "view_image"}
)


def validate_mode(mode: str) -> str:
    if mode not in MODES:
        raise ValueError(f"Invalid unattended mode {mode!r}: use one of {', '.join(MODES)}")
    return mode


def resolve_safe_zone(zones: Iterable[str | Path] | None, cwd: Path | None = None) -> list[Path]:
    """Resolve safe-zone folders, dropping (with a warning) any that would cover too much.

    With no folders given, the safe zone is the current working directory.
    A safe zone of `/`, the home folder, or a folder containing the home folder
    would make "inside the safe zone" mean "almost anywhere", so it's ignored.
    """
    home = Path.home().resolve()
    candidates = list(zones) if zones else [cwd or Path.cwd()]
    resolved: list[Path] = []
    for zone in candidates:
        path = Path(os.path.expanduser(str(zone))).resolve()
        if path == Path(path.anchor) or path == home or home.is_relative_to(path):
            logger.warning(
                f"Ignoring safe zone {path}: it would cover your whole home folder or disk. "
                "Pass safe_zone=[...] with a specific project folder."
            )
            continue
        resolved.append(path)
    return resolved


def _inside(path: Path, zones: list[Path]) -> bool:
    return any(path == zone or path.is_relative_to(zone) for zone in zones)


def _resolve(arg: str, cwd: Path) -> Path | None:
    """Resolve a path argument; None if it can't be known statically."""
    if not arg or "$" in arg or "`" in arg:
        expanded = arg.replace("${HOME}", "~").replace("$HOME", "~")
        if "$" in expanded or "`" in expanded:
            return None
        arg = expanded
    if re.search(r"\{.*(?:,|\.\.).*\}", arg) or re.search(r"[*?\[].*/\.\.(?:/|$)", arg):
        return None  # `{a,../b}` and `*/../..` aren't one known place
    path = Path(os.path.expanduser(arg))
    if not path.is_absolute():
        path = cwd / path
    # Resolve "..", symlinks, and glob parents ("build/*" -> "build")
    parts = []
    for part in path.parts:
        if any(c in part for c in "*?["):
            break
        parts.append(part)
    return Path(*parts).resolve() if parts else None


def _file_arguments(name: str, args: list[str]) -> tuple[list[str], str]:
    """The files a plain file command touches, or why that can't be said."""
    files: list[str] = []
    scripts: list[str] = []
    options = True
    i = 0
    while i < len(args):
        arg = args[i]
        i += 1
        if not options or not arg.startswith("-") or arg == "-":
            files.append(arg)
        elif arg == "--":
            options = False
        elif name == "sed" and arg in ("-e", "--expression"):
            scripts.append(args[i] if i < len(args) else "")
            i += 1
        elif not re.fullmatch(r"-[A-Za-z0-9]+|--[A-Za-z-]+", arg) and not (
            name == "sed" and re.fullmatch(r"-i[\w.~-]+", arg)
        ):
            # `cp -t/etc`, `--target-directory=/etc`, `sed --file=x`
            return [], f"option {arg!r} can't be checked"
        elif name == "sed" and not re.fullmatch(r"-[nErsi]+|-i[\w.~-]*|--in-place", arg):
            return [], f"option {arg!r} can't be checked"
    if name == "sed":
        if not scripts:
            scripts, files = files[:1], files[1:]
        if not any(re.match(r"-\w*i|--in-place", a) for a in args):
            return [], "sed without -i doesn't change files"
        if not all(sed_only_edits(s) for s in scripts):
            return [], "the sed script can't be checked"
    return files, ""


def _bash_inside_safe_zone(command: str, zones: list[Path], cwd: Path) -> tuple[bool, str]:
    try:
        script = parse(command)
    except ParseError:
        return (False, "command couldn't be parsed")
    if script.multi_line:
        return (False, "multi-line command can't be checked")
    if script.too_deep or any(c.inner or c.depth for c in script.commands):
        return (False, "command substitution can't be checked")
    if script.compound:
        return (False, "a loop, condition or ( ) group can't be checked")
    cwd_now = cwd
    for part in script.commands:
        name, paths = part.name, [*part.writes, *part.reads]
        if part.wrappers:
            return (False, f"`{part.wrappers[0]}` isn't a plain file operation")
        if name == "cd":
            target = _resolve(part.args[0] if part.args else "~", cwd_now)
            if target is None or part.stage:
                return (False, "cd target can't be determined")
            cwd_now = target
        elif name and (name not in _FILE_COMMANDS or part.words[0] != name):
            return (False, f"`{name}` isn't a plain file operation")
        elif name and name not in _NEUTRAL_COMMANDS:
            files, why = _file_arguments(name, part.args)
            if why:
                return (False, why)
            paths += files
        for raw in paths:
            if raw in ("/dev/null", "/dev/stdout", "/dev/stderr"):
                continue
            path = _resolve(raw, cwd_now)
            if path is None:
                return (False, f"path {raw!r} can't be determined")
            if not _inside(path, zones):
                return (False, f"{path} is outside the safe zone")
    return (True, "")


def inside_safe_zone(tool_name: str, args: dict[str, Any], zones: list[Path]) -> tuple[bool, str]:
    """Is this tool call a file operation confined to the safe zone?

    Returns (inside, reason it isn't). Anything not understood is "not inside".
    """
    if not zones:
        return (False, "no safe zone is set")
    cwd = Path.cwd().resolve()
    if tool_name in SHELL_TOOLS:
        return _bash_inside_safe_zone(shell_command(tool_name, args), zones, cwd)
    if tool_name in _FILE_TOOLS:
        path = _resolve(str(args.get("path", "")), cwd)
        if path is None:
            return (False, "path can't be determined")
        if not _inside(path, zones):
            return (False, f"{path} is outside the safe zone")
        return (True, "")
    return (False, f"`{tool_name}` isn't a file operation")


# Commands that delete the files named in their arguments
_DELETE_COMMANDS = frozenset({"rm", "rmdir", "unlink"})
_HEREDOC = re.compile(r"""<<-?\s*(['"]?)(\w+)\1""")


def split_commands(command: str) -> list[tuple[str, bool]] | None:
    """Split a shell command into its simple commands, respecting quotes and heredocs.

    Splits on `&&`, `||`, `;`, `&` and newlines that aren't quoted. A pipeline stays
    one part (flagged True). A heredoc's body stays with the command that reads it,
    and a `$(...)` or backtick substitution with the command it's part of. A
    backslash-newline joins lines, as in the shell. Returns None if the quoting
    doesn't close.
    """
    parts: list[tuple[str, bool]] = []
    current: list[str] = []
    piped = False
    quote = ""
    depth = 0  # inside $( ... ): nothing splits there
    heredocs: list[str] = []
    i, n = 0, len(command)

    def finish() -> None:
        nonlocal current, piped
        text = "".join(current).strip()
        if text:
            parts.append((text, piped))
        current, piped = [], False

    while i < n:
        c = command[i]
        if quote:
            current.append(c)
            if c == "\\" and quote == '"' and i + 1 < n:
                current.append(command[i + 1])
                i += 1
            elif c == quote:
                quote = ""
            i += 1
            continue
        if c == "\\" and i + 1 < n:
            # A backslash-newline continues the line
            current.append(" " if command[i + 1] == "\n" else command[i : i + 2])
            i += 2
            continue
        if c in "'\"`":
            quote = c
            current.append(c)
            i += 1
            continue
        if c == "<" and command.startswith("<<", i) and not command.startswith("<<<", i):
            match = _HEREDOC.match(command, i)
            if match:
                heredocs.append(match.group(2))
                current.append(match.group(0))
                i = match.end()
                continue
        if command.startswith("$(", i):
            depth += 1
            current.append("$(")
            i += 2
            continue
        if depth:
            if c == "(":
                depth += 1
            elif c == ")":
                depth -= 1
            current.append(c)
            i += 1
            continue
        if c == "\n":
            if heredocs:
                # The body, up to each terminator line, belongs to this command
                rest = command[i + 1 :].split("\n")
                consumed = 0
                for tag in heredocs:
                    while consumed < len(rest) and rest[consumed].strip() != tag:
                        consumed += 1
                    if consumed == len(rest):
                        return None  # unterminated heredoc
                    consumed += 1
                body = "\n".join(rest[:consumed])
                current.append("\n" + body)
                i += 1 + len(body)
                heredocs = []
                continue
            finish()
            i += 1
            continue
        two = command[i : i + 2]
        if two in ("&&", "||"):
            finish()
            i += 2
            continue
        if c == ";":
            finish()
            i += 1
            continue
        if c == "&" and two != "&>" and (i == 0 or command[i - 1] not in "<>"):
            finish()  # runs in the background; what follows is another command
            i += 1
            continue
        if c == "|":
            piped = True
        current.append(c)
        i += 1
    if quote or heredocs or depth:
        return None
    finish()
    return parts


# A delete command anywhere in a part, as its own word
_DELETES = re.compile(r"(?:^|[\s(){};&|`])(?:rm|rmdir|unlink)(?:\s|$|[;)&|`])")
# A cd (or pushd/popd) anywhere in a part, as its own word
_CHANGES_DIR = re.compile(r"(?:^|[\s(){};&|])(?:cd|pushd|popd)(?:\s|$|[;)&|])")


def without_workspace_deletes(command: str, zones: list[Path], cwd: Path) -> str | None:
    """The command with its deletions inside the workspace taken out.

    Returns the rest of the command (possibly ""), to be judged on its own, when at
    least one part is a plain delete (`rm`, `rmdir`, `unlink`) and every such part
    deletes only paths strictly inside a workspace folder, never the folder itself.
    Returns None when that can't be shown: no workspace, a delete outside it, or a
    delete whose paths can't be known statically ($VARS, $(...), backticks).
    """
    if not zones:
        return None
    parts = split_commands(command)
    if parts is None:
        return None
    cwd_now = cwd
    rest: list[str] = []
    removed = False
    for segment, piped in parts:
        first = segment.split(None, 1)[0]
        name = Path(first).name
        if name not in _DELETE_COMMANDS and name != "cd":
            if _CHANGES_DIR.search(segment):
                return None  # a directory change it can't follow ("(cd x", "do cd x")
            if ("$(" in segment or "`" in segment) and _DELETES.search(segment):
                return None  # a delete inside $(...) or backticks: keep the block
            rest.append(segment)
            continue
        try:
            tokens = shlex.split(segment)
        except ValueError:
            return None
        if name == "cd":
            # Follow plain `cd`s so relative paths resolve where the shell would be
            if piped or len(tokens) > 2:
                return None
            target = _resolve(tokens[1] if len(tokens) > 1 else "~", cwd_now)
            if target is None:
                return None
            cwd_now = target
            rest.append(segment)
            continue
        # A delete that is piped into, or that redirects, isn't plain: keep its block
        if piped or any(re.match(r"^\d?[<>]", arg) for arg in tokens[1:]):
            return None
        paths = [arg for arg in tokens[1:] if not arg.startswith("-")]
        if not paths:
            return None
        for raw in paths:
            path = _resolve(raw, cwd_now)
            if path is None or not any(path != z and path.is_relative_to(z) for z in zones):
                return None
        removed = True
    return " && ".join(rest) if removed else None


def parts_to_judge(command: str) -> list[str]:
    """The command, plus each command inside its heredoc bodies.

    `bash <<'EOF' ... EOF` runs its body, which the classifier doesn't look into,
    so whatever is left after taking workspace deletes out is judged with its
    heredoc bodies as commands too.
    """
    judged = [command]
    lines = command.split("\n")
    i = 0
    while i < len(lines):
        tags = [m.group(2) for m in _HEREDOC.finditer(lines[i])]
        i += 1
        for tag in tags:
            body = []
            while i < len(lines) and lines[i].strip() != tag:
                body.append(lines[i])
                i += 1
            i += 1
            judged += [part for part, _ in split_commands("\n".join(body)) or []]
    return judged
