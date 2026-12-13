"""Split a shell command line into every simple command it would run.

The guardrails judge commands, so they need to know what the commands are: not
only the first word, but each one after a newline, `;`, `&` or `|`, inside
`( ... )`, `{ ...; }`, `if`/`for`/`while`, `$( ... )`, behind `env`/`timeout`/
`sudo`, and in the text handed to another shell (`bash -c`, `eval`, a heredoc,
`echo ... | sh`).

This reads the shell's grammar; it never runs anything. It is not a full shell:
values only known at run time stay as `$NAME`, and text that can't be parsed
raises ParseError, which callers treat as high risk.
"""

from __future__ import annotations

import itertools
import re
import shlex
import threading
from dataclasses import dataclass, field
from pathlib import Path

MAX_DEPTH = 6  # commands inside commands, followed this deep
MAX_COMMANDS = 1000  # in one command line
MAX_EXPANSION = 64  # words one `{a,b}` or variable may turn into

SHELLS = frozenset({"bash", "sh", "zsh", "dash", "ksh", "fish", "ash"})

_OPERATORS = ("&&", "||", ";;&", ";;", ";&", "|&", ";", "&", "|", "(", ")", "\n")
_OPERATORS = tuple(sorted(_OPERATORS, key=len, reverse=True))
_REDIRECT = re.compile(r"(\d*|&|\{\w+\})(<<<|<<-|<<|<>|<&|>>|>\||>&|<|>)")
_HEREDOC = re.compile(r"""<<(?!<)(-?)[ \t]*(['"\\]?)([\w.-]+)\2?""")
_ASSIGNMENT = re.compile(r"^([A-Za-z_]\w*)(?:\[[^\]]*\])?\+?=(.*)$", re.DOTALL)
_KEYWORDS = frozenset(
    {"if", "then", "elif", "else", "fi", "while", "until", "do", "done", "!", "{", "}", "esac"}
)

# Commands that run the command given in their arguments, with the options that
# take a separate value, and how many plain arguments come before that command
_WRAPPERS: dict[str, tuple[frozenset[str], int]] = {
    "sudo": (
        frozenset(
            [
                "-u",
                "-g",
                "-h",
                "-p",
                "-C",
                "-T",
                "-U",
                "-r",
                "-t",
                "-D",
                "-R",
                "--user",
                "--group",
                "--chdir",
            ]
        ),
        0,
    ),
    "doas": (frozenset(["-u", "-C"]), 0),
    "env": (frozenset(["-u", "-C", "--unset", "--chdir"]), 0),
    "nohup": (frozenset(), 0),
    "setsid": (frozenset(), 0),
    "command": (frozenset(), 0),
    "builtin": (frozenset(), 0),
    "exec": (frozenset({"-a"}), 0),
    "time": (frozenset(["-o", "-f", "--output", "--format"]), 0),
    "nice": (frozenset(["-n", "--adjustment"]), 0),
    "ionice": (frozenset(["-c", "-n", "-p", "--class", "--classdata"]), 0),
    "stdbuf": (frozenset(["-i", "-o", "-e", "--input", "--output", "--error"]), 0),
    "timeout": (frozenset(["-s", "-k", "--signal", "--kill-after"]), 1),
    "gtimeout": (frozenset(["-s", "-k", "--signal", "--kill-after"]), 1),
    "busybox": (frozenset(), 0),
    "toybox": (frozenset(), 0),
    "xargs": (
        frozenset(
            [
                "-I",
                "-n",
                "-P",
                "-L",
                "-a",
                "-d",
                "-s",
                "-E",
                "-J",
                "-R",
                "--max-args",
                "--max-procs",
                "--replace",
                "--arg-file",
                "--delimiter",
                "--max-lines",
                "--max-chars",
            ]
        ),
        0,
    ),
    "watch": (frozenset(["-n", "--interval"]), 0),
    "chroot": (frozenset(), 1),
    "unshare": (frozenset(), 0),
    "nsenter": (frozenset(["-t", "--target"]), 0),
    "taskset": (frozenset(), 1),
    "caffeinate": (frozenset(["-t", "-w"]), 0),
    "strace": (frozenset(["-o", "-e", "-p", "-s", "-u"]), 0),
    "flock": (frozenset(["-w", "-E", "--timeout"]), 1),
    "coproc": (frozenset(), 0),
}
_DECLARES = frozenset({"export", "local", "declare", "readonly", "typeset"})
PRIVILEGED = frozenset({"sudo", "doas", "chroot", "nsenter"})

_GIT_VALUE_OPTIONS = frozenset({"-C", "-c", "--git-dir", "--work-tree", "--namespace"})


class ParseError(ValueError):
    """The text isn't shell this module can follow (an unclosed quote, say)."""


class TooMuchWork(ParseError):
    """Text built (or unlucky enough) to take very long to read."""


class _Budget(threading.local):
    """Looking for a closing bracket or quote can mean reading the same text over and
    over ("((((((..."). Each search spends from this, so reading always ends soon."""

    left = 0

    def spend(self, steps: int) -> None:
        self.left -= steps
        if self.left < 0:
            raise TooMuchWork("too complicated to read")


_budget = _Budget()


@dataclass
class Word:
    """One shell word. `mask` says how each character of `text` was written:
    `u` unquoted, `d` in double quotes, `q` literal (single-quoted or escaped)."""

    text: str = ""
    mask: str = ""
    inner: list[str] = field(default_factory=list)  # $(...), `...`, <(...), >(...)
    started: bool = False  # '' is a word too


@dataclass
class Command:
    """A simple command, with its wrappers (`sudo`, `env`, ...) taken off."""

    words: list[str]  # what runs; [] for a bare assignment or redirect
    written: list[str]  # as written, wrappers included
    wrappers: list[str] = field(default_factory=list)
    writes: list[str] = field(default_factory=list)  # files output is redirected to
    reads: list[str] = field(default_factory=list)  # files read with `<`
    text: str = ""  # the source text
    depth: int = 0  # 0: in the command line itself, 1+: inside another command
    pipeline: int = 0  # commands with the same number are piped together
    stage: int = 0  # place in that pipeline
    cwd: str | None = None  # the folder a `cd` in this command line moved to
    inner: list[str] = field(default_factory=list)  # its substitutions, as text
    sets: list[str] = field(default_factory=list)  # variables set by it or for it
    credentials: list[str] | None = None  # kept here by bash_analyzer
    stdin_code: bool = False  # a shell that runs what it's piped, which isn't known

    @property
    def name(self) -> str:
        return Path(self.words[0]).name if self.words else ""

    @property
    def args(self) -> list[str]:
        return self.words[1:]

    def forms(self) -> list[list[str]]:
        """The word lists rules are matched against: as written, then unwrapped,
        with the command's folder dropped and git's global options skipped."""
        found = []
        for words in (self.written, self.words):
            if not words:
                continue
            words = [Path(words[0]).name or words[0], *words[1:]]
            if words[0] == "git":
                words = ["git", *skip_options(words[1:], _GIT_VALUE_OPTIONS)]
            if words not in found:
                found.append(words)
        return found


@dataclass
class Script:
    """Everything a command line would run."""

    commands: list[Command]
    multi_line: bool = False  # several commands on separate lines
    compound: bool = False  # subshells, groups, loops, conditionals, functions
    too_deep: bool = False  # nested further than MAX_DEPTH


def skip_options(args: list[str], takes_value: frozenset[str]) -> list[str]:
    """`args` from the first one that isn't an option."""
    i = 0
    while i < len(args) and args[i].startswith("-") and args[i] != "-":
        if args[i] == "--":
            return args[i + 1 :]
        i += 2 if args[i] in takes_value else 1
    return args[i:]


# ---------------------------------------------------------------------------
# Reading words and operators
# ---------------------------------------------------------------------------


def closing_paren(text: str, start: int) -> int:
    """Index of the `)` closing a `(` just before `start`."""
    depth, i = 1, start
    heredocs: list[tuple[bool, str]] = []
    while i < len(text):
        _budget.spend(1)
        c = text[i]
        if c == "<" and (match := _HEREDOC.match(text, i)):
            # Its body is text: an apostrophe in it doesn't open a quote
            heredocs.append((bool(match.group(1)), match.group(3)))
            i = match.end()
            continue
        if text.startswith("<<<", i):
            i += 3
            continue
        if c == "\n" and heredocs:
            i += 1
            for tabs, tag in heredocs:
                while i < len(text):
                    end = text.find("\n", i)
                    end = len(text) if end == -1 else end
                    line = text[i:end]
                    i = min(end + 1, len(text))
                    if (line.lstrip("\t") if tabs else line) == tag:
                        i = end  # the newline may start another command
                        break
            heredocs = []
            continue
        if c == "\\":
            i += 2
            continue
        if c == "'":
            i = _find(text, "'", i + 1)
        elif c == '"':
            i = _closing_double(text, i + 1)
        elif c == "`":
            i = _closing_backtick(text, i + 1)
        elif c == "(":
            depth += 1
        elif c == ")":
            depth -= 1
            if depth == 0:
                return i
        i += 1
    raise ParseError("unclosed (")


def _find(text: str, what: str, start: int) -> int:
    end = text.find(what, start)
    if end == -1:
        raise ParseError(f"unclosed {what}")
    return end


def _closing_backtick(text: str, start: int) -> int:
    i = start
    while i < len(text):
        _budget.spend(1)
        if text[i] == "`":
            return i
        i += 2 if text[i] == "\\" else 1
    raise ParseError("unclosed `")


def _closing_double(text: str, start: int) -> int:
    i = start
    while i < len(text):
        _budget.spend(1)
        c = text[i]
        if c == '"':
            return i
        if c == "\\":
            i += 2
        elif text.startswith("$(", i):
            i = closing_paren(text, i + 2) + 1
        elif c == "`":
            i = _closing_backtick(text, i + 1) + 1
        else:
            i += 1
    raise ParseError('unclosed "')


def _closing_brace(text: str, start: int) -> int:
    depth, i = 1, start
    while i < len(text):
        _budget.spend(1)
        c = text[i]
        if c == "\\":
            i += 2
            continue
        if c == "{":
            depth += 1
        elif c == "}":
            depth -= 1
            if depth == 0:
                return i
        i += 1
    raise ParseError("unclosed ${")


def expansions(text: str) -> list[str]:
    """The `$(...)` and backtick commands in text the shell expands (double-quoted
    text, arithmetic, an unquoted heredoc's body)."""
    found, i = [], 0
    while i < len(text):
        if text[i] == "\\":
            i += 2
        elif text[i] == "`":
            end = _closing_backtick(text, i + 1)
            found.append(text[i + 1 : end])
            i = end + 1
        elif text.startswith("$((", i) and _is_arithmetic(text, i + 1):
            i += 3  # arithmetic, but a $(...) inside it still runs
        elif text.startswith("$(", i):
            end = closing_paren(text, i + 2)
            found.append(text[i + 2 : end])
            i = end + 1
        else:
            i += 1
    return found


def _is_arithmetic(text: str, i: int) -> bool:
    """`((` at `i` opens arithmetic: the inner `(` closes with `))`."""
    if not text.startswith("((", i):
        return False
    try:
        end = closing_paren(text, i + 2)
    except TooMuchWork:
        raise
    except ParseError:
        return False
    return text[end + 1 : end + 2] == ")"


_ANSI = {"n": "\n", "t": "\t", "r": "\r", "a": "\a", "b": "\b", "e": "\x1b", "0": "\0"}


def _ansi_c(text: str, start: int) -> tuple[str, int]:
    """The value of `$'...'`, and the index after it."""
    out, i = [], start
    while i < len(text):
        if text[i] == "'":
            return "".join(out), i + 1
        if text[i] != "\\":
            out.append(text[i])
            i += 1
            continue
        for pattern, base in (
            (r"\\x([0-9a-fA-F]{1,2})", 16),
            (r"\\u([0-9a-fA-F]{1,4})", 16),
            (r"\\U([0-9a-fA-F]{1,8})", 16),
            (r"\\([0-7]{1,3})", 8),
        ):
            match = re.compile(pattern).match(text, i)
            if match:
                code = int(match.group(1), base)
                out.append(chr(code) if code < 0x110000 else "?")
                i = match.end()
                break
        else:
            follows = text[i + 1 : i + 2]
            out.append(_ANSI.get(follows, follows))
            i += 2
    raise ParseError("unclosed $'")


@dataclass
class _Token:
    kind: str  # "word", "op", "redirect", "arith"
    start: int
    end: int
    value: str = ""  # the operator
    word: Word | None = None
    body: str | None = None  # a heredoc's text
    literal: bool = False  # the heredoc's tag was quoted: nothing in it is expanded
    strip_tabs: bool = False


class _Lexer:
    def __init__(self, text: str) -> None:
        self.text = text
        self.i = 0
        self.tokens: list[_Token] = []
        self.heredocs: list[_Token] = []

    def run(self) -> list[_Token]:
        text, n = self.text, len(self.text)
        while self.i < n:
            c = text[self.i]
            if c in " \t\r":
                self.i += 1
            elif text.startswith("\\\n", self.i):
                self.i += 2
            elif c == "#":
                end = text.find("\n", self.i)
                self.i = n if end == -1 else end
            elif c == "\n":
                self.tokens.append(_Token("op", self.i, self.i + 1, "\n"))
                self.i += 1
                self._read_heredocs()
            elif _is_arithmetic(text, self.i):
                end = closing_paren(text, self.i + 2) + 2
                word = Word(inner=expansions(text[self.i : end]))
                self.tokens.append(_Token("arith", self.i, end, word=word))
                self.i = end
            elif not text.startswith(("<(", ">("), self.i) and (
                match := _REDIRECT.match(text, self.i)
            ):
                self._redirect(match)
            else:
                op = next((o for o in _OPERATORS if text.startswith(o, self.i)), None)
                if op:
                    self.tokens.append(_Token("op", self.i, self.i + len(op), op))
                    self.i += len(op)
                else:
                    start = self.i
                    word = self._word()
                    self.tokens.append(_Token("word", start, self.i, word=word))
        self._read_heredocs()
        return self.tokens

    def _redirect(self, match: re.Match) -> None:
        start, op = self.i, match.group(2)
        self.i = match.end()
        while self.i < len(self.text) and (
            self.text[self.i] in " \t" or self.text.startswith("\\\n", self.i)
        ):
            self.i += 2 if self.text[self.i] == "\\" else 1
        word = self._word()
        if not word.started:
            raise ParseError("a redirect without a file")
        token = _Token("redirect", start, self.i, op, word)
        if op in ("<<", "<<-"):
            token.literal = "q" in word.mask or "d" in word.mask or word.text == ""
            token.strip_tabs = op == "<<-"
            self.heredocs.append(token)
        self.tokens.append(token)

    def _read_heredocs(self) -> None:
        for token in self.heredocs:
            lines = []
            while self.i < len(self.text):
                end = self.text.find("\n", self.i)
                end = len(self.text) if end == -1 else end
                line = self.text[self.i : end]
                self.i = min(end + 1, len(self.text))
                if token.strip_tabs:
                    line = line.lstrip("\t")
                if line == token.word.text:
                    break
                lines.append(line)
            token.body = "\n".join(lines)
        self.heredocs = []

    def _word(self) -> Word:
        text, n = self.text, len(self.text)
        chars: list[str] = []
        mask: list[str] = []
        word = Word()

        def add(value: str, how: str) -> None:
            chars.append(value)
            mask.append(how * len(value))

        while self.i < n:
            c = text[self.i]
            if c == "\\":
                if self.i + 1 >= n:
                    add("\\", "q")
                    self.i += 1
                elif text[self.i + 1] == "\n":
                    self.i += 2
                else:
                    add(text[self.i + 1], "q")
                    self.i += 2
                word.started = True
            elif c == "'":
                end = _find(text, "'", self.i + 1)
                add(text[self.i + 1 : end], "q")
                self.i = end + 1
                word.started = True
            elif text.startswith("$'", self.i):
                value, self.i = _ansi_c(text, self.i + 2)
                add(value, "q")
                word.started = True
            elif c == '"' or text.startswith('$"', self.i):
                start = self.i + (1 if c == '"' else 2)
                end = _closing_double(text, start)
                self._double(text[start:end], add, word)
                self.i = end + 1
                word.started = True
            elif c == "`" or c == "$" or text.startswith(("<(", ">("), self.i):
                self.i = self._expansion(text, self.i, "u", add, word)
                word.started = True
            elif c in " \t\r\n;&|()<>":
                break
            else:
                add(c, "u")
                self.i += 1
                word.started = True
        word.text, word.mask = "".join(chars), "".join(mask)
        return word

    def _double(self, body: str, add, word: Word) -> None:
        i = 0
        while i < len(body):
            c = body[i]
            if c == "\\" and body[i + 1 : i + 2] in ("$", "`", '"', "\\", "\n"):
                if body[i + 1] != "\n":
                    add(body[i + 1], "q")
                i += 2
            elif c in "$`":
                i = self._expansion(body, i, "d", add, word)
            else:
                add(c, "d")
                i += 1

    @staticmethod
    def _expansion(text: str, i: int, how: str, add, word: Word) -> int:
        """Copy a `$...`, backtick or `<(...)` at `i`, noting the commands in it."""
        if text[i] == "`":
            end = _closing_backtick(text, i + 1) + 1
            word.inner.append(re.sub(r"\\([`$\\])", r"\1", text[i + 1 : end - 1]))
        elif text.startswith("$((", i) and _is_arithmetic(text, i + 1):
            end = closing_paren(text, i + 3) + 2
            word.inner += expansions(text[i + 3 : end - 2])
        elif text.startswith(("$(", "<(", ">("), i):
            end = closing_paren(text, i + 2) + 1
            word.inner.append(text[i + 2 : end - 1])
        elif text.startswith("${", i):
            end = _closing_brace(text, i + 2) + 1
            word.inner += expansions(text[i + 2 : end - 1])
        else:
            match = re.compile(r"\$(?:\w+|[@*#?$!-])?").match(text, i)
            end = match.end()
        # Parentheses of a substitution aren't words: mark it opaque ("s")
        opaque = text[i : i + 2] in ("$(", "<(", ">(") or text[i] == "`"
        add(text[i:end], "s" if opaque else how)
        return end


# ---------------------------------------------------------------------------
# Expanding words
# ---------------------------------------------------------------------------


def _braces(text: str, mask: str) -> list[tuple[str, str]]:
    """Expand unquoted `{a,b}`: the shell runs `{rm,-rf,x}` as `rm -rf x`."""
    i = 0
    while (i := text.find("{", i)) != -1:
        if mask[i] != "u" or (i and text[i - 1] == "$"):
            i += 1
            continue
        depth, commas, end = 0, [], -1
        for j in range(i, len(text)):
            if mask[j] != "u":
                continue
            if text[j] == "{":
                depth += 1
            elif text[j] == "}":
                depth -= 1
                if depth == 0:
                    end = j
                    break
            elif text[j] == "," and depth == 1:
                commas.append(j)
        if end == -1 or not commas:
            i += 1
            continue
        out: list[tuple[str, str]] = []
        edges = [i, *commas, end]
        for a, b in zip(edges, edges[1:], strict=False):
            whole = text[:i] + text[a + 1 : b] + text[end + 1 :]
            whole_mask = mask[:i] + mask[a + 1 : b] + mask[end + 1 :]
            out += _braces(whole, whole_mask)
            if len(out) > MAX_EXPANSION:
                raise ParseError("too many words in { }")
        return out
    return [(text, mask)]


_VARIABLE = re.compile(r"\$(\w+)|\$\{(\w+)(?::?[-=](.*?))?\}", re.DOTALL)


def _expand(word: Word, variables: dict[str, list[str]]) -> list[str]:
    """The words this one becomes, with variables set in the command filled in.

    `$HOME` is written `~`. A variable with several possible values (a `for` loop)
    gives all of them; one whose value isn't known stays `$NAME`.
    """
    results: list[str] = []
    for text, mask in _braces(word.text, word.mask):
        if not any(c == "$" and m in "ud" for c, m in zip(text, mask, strict=True)):
            results.append(text)
            continue
        pieces: list[list[str]] = [[""]]  # alternatives for each part of the word
        split = False
        i = 0
        while i < len(text):
            match = _VARIABLE.match(text, i) if text[i] == "$" and mask[i] in "ud" else None
            if not match:
                pieces.append([text[i]])
                i += 1
                continue
            name = match.group(1) or match.group(2)
            values = list(variables.get(name, []))
            if match.group(3) is not None:
                values.append(match.group(3))  # ${X:-default}
            pieces.append(values or [match.group(0)])
            split = split or (mask[i] == "u" and any(re.search(r"\s", v) for v in values))
            i = match.end()
        made = [""]
        for options in pieces:
            made = [m + o for m in made for o in options]
            if len(made) > MAX_EXPANSION:
                raise ParseError("too many possible values")
        for value in made:
            results += value.split() if split else [value]
    return results


# ---------------------------------------------------------------------------
# Finding the commands
# ---------------------------------------------------------------------------


def join_path(cwd: str | None, path: str) -> str:
    """`path` seen from `cwd`, without `.` and `..`. `~` stands for the home folder;
    a relative path stays relative when the folder isn't known."""
    if not path.startswith(("/", "~")):
        if cwd is None or path.startswith("$"):
            return path
        path = f"{cwd.rstrip('/')}/{path}"
    root = "/" if path.startswith("/") else ""
    parts: list[str] = []
    for part in path.split("/"):
        if part in ("", "."):
            continue
        if part == "..":
            if parts and parts != ["~"] and parts[-1] != "..":
                parts.pop()
            elif parts:
                parts.append("..")
        else:
            parts.append(part)
    return root + "/".join(parts) if parts or root else "."


def unwrap(words: list[str]) -> tuple[list[str], list[str], list[str]]:
    """Take `sudo`, `env X=1`, `timeout 5` and so on off the front of a command.

    Returns (the command, the wrappers taken off, code given to `env -S`).
    """
    wrappers: list[str] = []
    code: list[str] = []
    while words:
        name = Path(words[0]).name
        if name not in _WRAPPERS:
            break
        if name == "command" and words[1:2] in (["-v"], ["-V"]):
            break  # only says where the command is
        takes_value, plain = _WRAPPERS[name]
        if name == "env":
            for i, arg in enumerate(words[1:], 1):
                if arg in ("-S", "--split-string") and i + 1 < len(words):
                    code.append(" ".join(words[i + 1 :]))
                elif arg.startswith(("-S", "--split-string=")):
                    code.append(re.sub(r"^(-S|--split-string=)", "", " ".join(words[i:])))
                if not arg.startswith("-") and not _ASSIGNMENT.match(arg):
                    break
        if name == "flock" and "-c" in words[:-1]:
            code.append(words[words.index("-c") + 1])
            break
        rest = skip_options(words[1:], takes_value)[plain:]
        while rest and name in ("env", "sudo") and _ASSIGNMENT.match(rest[0]):
            rest = rest[1:]
        if not rest:
            break  # `env`, `sudo -l`: nothing is run
        wrappers.append(name)
        words = rest
    return words, wrappers, code


def _shell_code(words: list[str]) -> tuple[list[str], bool]:
    """(code a shell command line carries, whether the shell reads stdin for more)."""
    args = words[1:]
    i = 0
    while i < len(args):
        arg = args[i]
        if re.fullmatch(r"-[A-Za-z]*c[A-Za-z]*", arg):
            rest = skip_options(args[i + 1 :], frozenset())
            return rest[:1], False
        if arg in ("-o", "+o", "-O", "+O", "--rcfile", "--init-file"):
            i += 2
            continue
        if arg in ("-s", "-", "/dev/stdin"):
            return [], True
        if arg.startswith(("-", "+")):
            i += 1
            continue
        return [], False  # a script file
    return [], not any(a in ("--version", "--help") for a in args)


def _printed(command: Command, bodies: list[str]) -> str | None:
    """What `echo`, `printf` or `cat <<EOF` prints, if it can be read off."""
    if command.inner:
        return None
    if command.name == "echo":
        args = command.args
        while args and re.fullmatch(r"-[neE]+", args[0]):
            args = args[1:]
        return " ".join(args).replace("\\n", "\n")
    if command.name == "printf" and command.args:
        text = command.args[0]
        for value in command.args[1:]:
            text = re.sub(r"%[sbq]", lambda _m, v=value: v, text, count=1)
        return text.replace("\\n", "\n")
    if command.name == "cat" and bodies and all(a == "-" for a in command.args):
        return "\n".join(bodies)
    return None


class _Parser:
    def __init__(
        self,
        depth: int,
        variables: dict[str, list[str]],
        cwd: str | None,
        numbers: itertools.count,
    ) -> None:
        self.numbers = numbers  # shared, so every pipeline has its own number
        self.depth = depth
        self.variables = variables
        self.cwd = cwd
        self.script = Script([])
        self.pipeline = next(numbers)
        self.stage = 0
        self.piped: list[tuple[Command, list[str]]] = []

    def run(self, text: str) -> Script:
        tokens = _Lexer(text).run()
        scopes: list[str | None] = []  # the folder to go back to at each `)`
        cases = 0
        current: list[_Token] = []
        last_line = None  # whether a newline ended an earlier command
        i = 0
        while i < len(tokens):
            token = tokens[i]
            i += 1
            if token.kind == "arith":
                self._nested(token.word.inner)
                continue
            if token.kind != "op":
                value = token.word.text if token.kind == "word" else ""
                plain = token.kind == "word" and set(token.word.mask) <= {"u"}
                at_start = not any(t.kind == "word" for t in current)
                if plain and at_start and value in _KEYWORDS:
                    self.script.compound = True
                    if value == "esac":
                        cases = max(0, cases - 1)
                    continue
                if plain and at_start and value == "[[":
                    while i < len(tokens) and not (
                        tokens[i].kind == "word" and tokens[i].word.text == "]]"
                    ):
                        if tokens[i].word:
                            self._nested(tokens[i].word.inner)
                        i += 1
                    i += 1
                    continue
                if plain and at_start and value in ("for", "select", "case", "function"):
                    self.script.compound = True
                    i = self._header(value, tokens, i)
                    cases += value == "case"
                    continue
                if last_line:
                    self.script.multi_line = True
                current.append(token)
                continue
            # An operator ends the command before it
            if token.value == ")" and cases and not scopes:
                self._nested([s for t in current for s in t.word.inner])
                current = []  # a `case` pattern
                self._next_pipeline()
                continue
            if current:
                ended = self._command(text, current, background=token.value == "&")
                last_line = last_line or (token.value == "\n" and ended)
            if len(self.script.commands) > MAX_COMMANDS:
                raise TooMuchWork("too many commands")
            current = []
            if token.value in ("|", "|&"):
                self.stage += 1
                continue
            if token.value == "\n" and self.stage and not self._stage_done():
                continue  # `a |` goes on with the next line
            if token.value == "(":
                self.script.compound = True
                scopes.append(self.cwd)
            elif token.value == ")":
                if not scopes:
                    raise ParseError("unexpected )")
                self.cwd = scopes.pop()
            self._next_pipeline()
        if current:
            self._command(text, current, background=False)
        if scopes:
            raise ParseError("unclosed (")
        return self.script

    def _stage_done(self) -> bool:
        return any(c.pipeline == self.pipeline and c.stage == self.stage for c, _ in self.piped)

    def _next_pipeline(self) -> None:
        self.pipeline = next(self.numbers)
        self.stage = 0
        self.piped = []

    def _header(self, keyword: str, tokens: list[_Token], i: int) -> int:
        """Read past `for x in ...`, `case x in` or `function f`; the words are data."""
        words: list[Word] = []
        while i < len(tokens) and tokens[i].kind == "word":
            words.append(tokens[i].word)
            i += 1
            if keyword == "function" or (keyword == "case" and words[-1].text == "in"):
                break
        for word in words:
            self._nested(word.inner)
        if keyword in ("for", "select") and len(words) > 2 and words[1].text == "in":
            values = [v for w in words[2:] for v in self._words(w)]
            self._assign(words[0].text, values)
        return i

    def _assign(self, name: str, values: list[str]) -> None:
        known = self.variables.setdefault(name, [])
        known += [v for v in values if v not in known][:MAX_EXPANSION]

    def _words(self, word: Word) -> list[str]:
        return _expand(word, self.variables)

    def _nested(self, texts: list[str]) -> None:
        """Commands inside this one: judged like any other."""
        for text in texts:
            if self.depth + 1 > MAX_DEPTH:
                self.script.too_deep = True
                return
            parser = _Parser(self.depth + 1, dict(self.variables), self.cwd, self.numbers)
            script = parser.run(text)
            self.script.commands += script.commands
            self.script.too_deep |= script.too_deep

    def _command(self, text: str, tokens: list[_Token], background: bool) -> bool:
        words: list[str] = []
        writes: list[str] = []
        reads: list[str] = []
        bodies: list[str] = []
        inner: list[str] = []
        assignments: list[tuple[str, list[str]]] = []
        for token in tokens:
            inner += token.word.inner
            if token.kind == "redirect":
                if token.value in ("<<", "<<-"):
                    bodies.append(token.body or "")
                    if not token.literal:
                        inner += expansions(token.body or "")
                    continue
                for target in self._words(token.word):
                    if token.value == "<<<":
                        bodies.append(target)
                    elif token.value == "<":
                        reads.append(target)
                    elif token.value in (">&", "<&") and re.fullmatch(r"\d*-?", target):
                        pass  # 2>&1
                    else:
                        writes.append(target)
                        if token.value == "<>":
                            reads.append(target)
                continue
            assigned = _ASSIGNMENT.match(token.word.text) if not words else None
            if assigned and token.word.mask[assigned.start(2) - 1 : assigned.start(2)] == "u":
                skip = assigned.start(2)
                value = Word(token.word.text[skip:], token.word.mask[skip:])
                values = [" ".join(self._words(value))]
                if token.word.inner:
                    values = [f"${assigned.group(1)}"]  # only known at run time
                assignments.append((assigned.group(1), values))
                continue
            words += self._words(token.word)

        for name, values in assignments:
            self._assign(name, values)
        run, wrappers, code = unwrap(words)
        if run and run[0] in _DECLARES:
            for arg in run[1:]:
                if match := _ASSIGNMENT.match(arg):
                    self._assign(match.group(1), [match.group(2)])
        command = Command(
            words=run,
            written=words,
            wrappers=wrappers,
            writes=writes,
            reads=reads,
            text=text[tokens[0].start : tokens[-1].end],
            depth=self.depth,
            pipeline=self.pipeline,
            stage=self.stage,
            cwd=self.cwd,
            inner=inner,
            sets=[name for name, _ in assignments]
            + [m.group(1) for w in words[: len(words) - len(run)] if (m := _ASSIGNMENT.match(w))]
            + [
                m.group(1)
                for w in (run[1:] if run and run[0] in _DECLARES else [])
                if (m := _ASSIGNMENT.match(w))
            ],
        )
        self.script.commands.append(command)
        before = [(c, b) for c, b in self.piped if c.stage == self.stage - 1]
        self.piped.append((command, bodies))

        code += self._code(command, bodies, before)
        self._nested(inner + code)
        if command.name in ("cd", "pushd") and not self.stage and not background:
            target = skip_options(command.args, frozenset())
            if not target:
                self.cwd = "~"
            elif target[0] == "-" or "$" in target[0] or "`" in target[0]:
                self.cwd = None
            else:
                moved = join_path(self.cwd, target[0])
                self.cwd = moved if moved.startswith(("/", "~")) else None
        elif command.name == "popd":
            self.cwd = None
        return True

    def _code(
        self, command: Command, bodies: list[str], before: list[tuple[Command, list[str]]]
    ) -> list[str]:
        """Shell text this command runs: `bash -c`, `eval`, a heredoc fed to `sh`..."""
        name, args = command.name, command.args
        if name == "eval":
            return [" ".join(args)]
        if name == "alias":
            return [a.split("=", 1)[1] for a in args if "=" in a]
        if name == "trap" and len(args) > 1 and args[0] not in ("-", ""):
            return [args[0]]
        if name in ("su", "script", "runuser"):
            return [args[i + 1] for i, a in enumerate(args[:-1]) if a in ("-c", "--command")]
        if name == "ssh":
            rest = skip_options(
                args,
                frozenset(
                    ["-i", "-l", "-o", "-p", "-F", "-J", "-L", "-R", "-D", "-b", "-c", "-m", "-E"]
                ),
            )
            return [" ".join(rest[1:])] if len(rest) > 1 else []
        if name == "find":
            found: list[str] = []
            for i, arg in enumerate(args):
                if arg in ("-exec", "-execdir", "-ok", "-okdir"):
                    stop = next(
                        (j for j in range(i + 1, len(args)) if args[j] in (";", "+")), len(args)
                    )
                    found.append(_quoted(args[i + 1 : stop]))
            return found
        if name not in SHELLS:
            return []
        code, reads_stdin = _shell_code(command.words)
        if not reads_stdin:
            return code
        if bodies:
            return [bodies[-1]]
        printed = _printed(*before[-1]) if before else None
        if printed is not None and not command.reads:
            return [printed]
        # Something is fed to it that can't be read here
        command.stdin_code = bool(command.reads or command.stage)
        return []


def _quoted(words: list[str]) -> str:
    # `~` was already expanded or written by us for $HOME: leave it readable
    return " ".join(w if re.fullmatch(r"~[\w./*-]*", w) else shlex.quote(w) for w in words)


def parse(command: str) -> Script:
    """Every command `command` would run, nested ones included.

    Raises ParseError if the text can't be followed.
    """
    _budget.left = 2_000_000 + 10 * len(command)
    home = {"HOME": ["~"]}
    parser = _Parser(0, home, None, itertools.count())
    try:
        return parser.run(command)
    except RecursionError as e:
        raise ParseError("nested too deeply") from e
