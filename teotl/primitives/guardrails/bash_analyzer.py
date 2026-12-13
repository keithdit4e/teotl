"""Judge what a shell command would do.

shell_parser finds every command the text would run; each is judged on its own
here, and the whole is as risky as its riskiest command.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from fnmatch import fnmatch
from pathlib import Path

from teotl.core.types import ActionType, RiskLevel
from teotl.primitives.guardrails.shell_parser import (
    PRIVILEGED,
    SHELLS,
    Command,
    ParseError,
    join_path,
    parse,
    skip_options,
)

# Commands that indicate network access
NETWORK_COMMANDS = {
    *("curl", "wget", "ssh", "scp", "rsync", "nc", "ncat", "telnet", "ftp", "sftp"),
    *("socat", "aria2c", "dig", "nslookup"),  # a DNS lookup can carry data out too
}

# Commands that are destructive
DESTRUCTIVE_COMMANDS = {"rm", "rmdir", "shred", "dd", "mkfs", "fdisk", "parted"}

# Commands that modify permissions / ownership
PERMISSION_COMMANDS = {"chmod", "chown", "chgrp"}

# Commands that modify system state
SYSTEM_COMMANDS = {
    *("sudo", "su", "systemctl", "service", "mount", "umount", "reboot", "shutdown", "halt"),
    *(
        "poweroff",
        "launchctl",
        "networksetup",
        "scutil",
        "spctl",
        "csrutil",
        "nvram",
        "diskutil",
        "iptables",
        "ufw",
        "useradd",
        "userdel",
        "usermod",
    ),
    *("passwd", "visudo", "insmod", "modprobe"),
}

# Package managers
PACKAGE_COMMANDS = {"pip", "pip3", "npm", "yarn", "pnpm", "apt", "apt-get", "brew", "cargo"}

# Interpreters: running code through them can do anything the code does, which
# the guardrails can't see. Inline code and scripts are high risk (ask first).
INTERPRETERS = {
    "python",
    "python3",
    "node",
    "deno",
    "bun",
    "ruby",
    "perl",
    "php",
    "bash",
    "sh",
    "zsh",
    "fish",
    "osascript",
    "lua",
    "Rscript",
}
# Build and task runners execute project-defined code
TASK_RUNNERS = {"make", "gmake", "just", "rake", "npx", "invoke", "nox", "tox"}
# Test runners: also run project code, but checking work is what agents must do;
# kept low risk so an unattended worker can verify its steps
TEST_COMMANDS = {"pytest", "py.test"}
TEST_MODULES = {"pytest", "unittest"}

# Folders under a home folder that hold credentials, and files that do
SENSITIVE_HOME = (
    ".ssh",
    ".aws",
    ".gnupg",
    ".config/gcloud",
    ".config/gh",
    ".kube",
    ".docker",
    ".netrc",
    ".git-credentials",
    ".pypirc",
    ".teotl/auth",
    ".forge/auth",
)
SENSITIVE_FOLDERS = {".ssh", ".aws", ".gnupg", ".kube"}  # wherever they are
SENSITIVE_SYSTEM = ("/etc/passwd", "/etc/shadow", "/etc/sudoers")

_RISK_ORDER = {RiskLevel.LOW: 0, RiskLevel.MEDIUM: 1, RiskLevel.HIGH: 2, RiskLevel.CRITICAL: 3}
# Which command speaks for the whole when several are equally risky
_TYPE_ORDER = {
    ActionType.READ: 0,
    ActionType.EXECUTE: 1,
    ActionType.WRITE: 2,
    ActionType.NETWORK: 3,
    ActionType.DESTRUCTIVE: 4,
}

_READERS = {"cat", "ls", "head", "tail", "find", "grep", "wc", "file", "stat"}
_WRITERS = {"cp", "mv", "tee", "sed", "awk", "ln", "install"}
# Variables that make the next program load or run something
_CODE_VARIABLES = re.compile(
    r"^(?:LD_PRELOAD|LD_LIBRARY_PATH|DYLD_\w+|BASH_ENV|ENV|PROMPT_COMMAND|PYTHONSTARTUP|"
    r"NODE_OPTIONS|PERL5OPT|RUBYOPT|GIT_SSH|GIT_SSH_COMMAND|GIT_EXTERNAL_DIFF)$"
)
# git settings whose value is a command
_GIT_CODE_SETTINGS = re.compile(
    r"^(?:alias\.|core\.(?:pager|editor|sshcommand|hookspath|fsmonitor|askpass)|pager\.|"
    r"sequence\.editor|credential\..*helper|diff\.external|.*\.(?:textconv|cmd|clean|smudge))",
    re.IGNORECASE,
)
_HARMLESS_FILES = {"/dev/null", "/dev/stdout", "/dev/stderr", "/dev/tty"}
_DISK = re.compile(r"^/dev/(?:sd|hd|vd|xvd|nvme|mmcblk|r?disk|mapper/|dm-|md)")
_STANDARD_BINS = {
    "/bin",
    "/sbin",
    "/usr/bin",
    "/usr/sbin",
    "/usr/local/bin",
    "/opt/homebrew/bin",
}
_HOME = re.compile(r"^(?:~[\w.-]*|/root|/(?:home|Users)/[^/]+)$")
# System folders: deleting one, or everything in it, is never a reasonable agent action
_SYSTEM_FOLDERS = {
    "/",
    *[
        "/bin",
        "/boot",
        "/dev",
        "/etc",
        "/home",
        "/lib",
        "/lib64",
        "/mnt",
        "/opt",
        "/private",
        "/proc",
        "/root",
        "/sbin",
        "/srv",
        "/sys",
        "/usr",
        "/var",
        "/Applications",
        "/Library",
        "/System",
        "/Users",
        "/Volumes",
    ],
}


@dataclass
class BashAnalysis:
    """Result of analyzing a bash command."""

    primary_command: str = ""
    primary_target: str = ""
    action_type: ActionType = ActionType.EXECUTE
    risk_level: RiskLevel = RiskLevel.LOW
    has_pipe: bool = False
    has_redirect: bool = False
    has_subshell: bool = False
    accesses_network: bool = False
    accesses_sensitive: bool = False
    all_commands: list[str] = field(default_factory=list)
    # Files written by output redirects (> or >>), e.g. "cat > notes.txt"
    redirect_targets: list[str] = field(default_factory=list)
    sensitive_paths: list[str] = field(default_factory=list)  # credentials it names
    deletes: bool = False  # find -delete / -exec, xargs rm


@dataclass
class _Judged:
    risk: RiskLevel
    type: ActionType
    target: str


class BashAnalyzer:
    """
    Structural bash command analyzer.

    Every command the text would run is judged: chained, on later lines, nested
    in `$(...)`, behind `sudo` or `env`, or handed to another shell. Text that
    can't be parsed is high risk.
    """

    @classmethod
    def analyze(cls, command: str) -> BashAnalysis:
        """Analyze a bash command string, including the commands nested in it."""
        result = BashAnalysis()
        if not command.strip():
            return result
        try:
            script = parse(command)
        except ParseError:
            return cls._unreadable(command, result)

        commands = script.commands
        ran = [c for c in commands if c.words]
        result.has_redirect = any(c.writes or c.reads for c in commands) or "<<" in command
        result.has_subshell = script.compound or any(c.depth for c in commands)
        result.redirect_targets = [w for c in commands for w in c.writes if not _harmless(w)]
        result.all_commands = [n for c in ran for n in dict.fromkeys((_name(c.written), c.name))]
        result.accesses_network = any(c.name in NETWORK_COMMANDS for c in ran)
        result.has_pipe = any(c.stage for c in commands)
        result.deletes = any(_deletes_via_helper(c) for c in ran)
        if ran:
            result.primary_command = _name(ran[0].written)
        for c in commands:
            result.sensitive_paths += [p for p in _sensitive_paths(c) if p]
        result.accesses_sensitive = bool(result.sensitive_paths)

        judged = [cls._judge(c, command, first=c is commands[0]) for c in commands]
        judged += cls._judge_together(commands)
        if script.too_deep:
            judged.append(_Judged(RiskLevel.HIGH, ActionType.EXECUTE, result.primary_command))
        if _FORK_BOMB.search(command):
            judged.append(_Judged(RiskLevel.CRITICAL, ActionType.EXECUTE, ":()"))
        if not judged:
            return result
        worst = max(_RISK_ORDER[j.risk] for j in judged)
        top = [j for j in judged if _RISK_ORDER[j.risk] == worst]
        # Harmless commands: the first one speaks for the whole, as it's what's shown
        chosen = top[0] if worst == 0 else max(top, key=lambda j: _TYPE_ORDER.get(j.type, 1))
        result.risk_level = chosen.risk
        result.action_type = chosen.type
        result.primary_target = chosen.target
        if worst == 0 and result.has_pipe and len(result.all_commands) > 2:
            result.risk_level = RiskLevel.MEDIUM  # long pipes could chain something dangerous
        return result

    @staticmethod
    def _unreadable(command: str, result: BashAnalysis) -> BashAnalysis:
        """Text that can't be parsed: high risk, or critical if it names a wipe."""
        words = command.split()
        result.primary_command = result.primary_target = _name(words)
        result.all_commands = [_name([w]) for w in words if re.fullmatch(r"[\w./-]+", w)]
        result.accesses_network = any(w in NETWORK_COMMANDS for w in result.all_commands)
        result.risk_level = RiskLevel.HIGH
        if _mentions_wipe(words):
            result.risk_level = RiskLevel.CRITICAL
            result.action_type = ActionType.DESTRUCTIVE
        return result

    # -- one command -------------------------------------------------------

    @classmethod
    def _judge(cls, c: Command, raw: str, first: bool) -> _Judged:
        kind = cls._type(c)
        writes = [w for w in c.writes if not _harmless(w)]
        sensitive = _sensitive_paths(c)
        target = writes[0] if writes else (_first_argument(c) or c.name)
        if sensitive and not writes:
            target = sensitive[0]
        risk = cls._risk(c, kind, writes, bool(sensitive), raw, first)
        return _Judged(risk, kind, target)

    @staticmethod
    def _type(c: Command) -> ActionType:
        if c.name in DESTRUCTIVE_COMMANDS or _formats_disk(c):
            return ActionType.DESTRUCTIVE
        if c.name in NETWORK_COMMANDS:
            return ActionType.NETWORK
        # Output redirects write files even when the command itself only reads
        # ("cat > ~/.bashrc << EOF", "ls > out.txt")
        if any(not _harmless(w) for w in c.writes):
            return ActionType.WRITE
        if _deletes_via_helper(c) or _git_discards(c) or c.name == "truncate":
            return ActionType.DESTRUCTIVE
        if c.wrappers and c.wrappers[0] == "sudo":
            return ActionType.EXECUTE
        if c.name in _READERS or _sed_only_reads(c):
            return ActionType.READ
        if c.name in _WRITERS:
            return ActionType.WRITE
        return ActionType.EXECUTE

    @classmethod
    def _risk(
        cls, c: Command, kind: ActionType, writes: list[str], sensitive: bool, raw: str, first: bool
    ) -> RiskLevel:
        name, args = c.name, c.args

        # Critical: wiping the root, home or a system folder, or a disk
        if name == "rm" and _recursive(args) and any(_wipes(p, c.cwd) for p in _plain(args)):
            return RiskLevel.CRITICAL
        # Critical: any `rm -rf /path` the command starts with. Files inside an
        # explicit safe zone ask first instead (GuardrailEngine does that)
        if first and not c.wrappers and name == "rm" and "-rf /" in raw:
            return RiskLevel.CRITICAL
        if (
            _deletes_via_helper(c)
            and name == "find"
            and any(_wipes(p, c.cwd) for p in _roots(c) if not p.startswith("..") or c.cwd)
        ):
            return RiskLevel.CRITICAL
        if name in ("chmod", "chown", "chgrp") and _recursive(args):
            places = [join_path(c.cwd, p) for p in _plain(args)[1:]]
            if any(re.sub(r"/\*$", "", p) in _SYSTEM_FOLDERS or p == "/*" for p in places):
                return RiskLevel.CRITICAL
        if name == "mv" and any(_wipes(p, c.cwd) for p in _plain(args)[:-1]):
            return RiskLevel.CRITICAL
        if _formats_disk(c) or any(_DISK.match(w) for w in writes):
            return RiskLevel.CRITICAL
        # Critical: uploading credentials
        if name in NETWORK_COMMANDS and _uploads_sensitive_file(c):
            return RiskLevel.CRITICAL

        # High: running code the guardrails can't inspect, or deleting via find/xargs
        if c.stdin_code or _runs_code(c) or _deletes_via_helper(c) or _git_discards(c):
            return RiskLevel.HIGH
        # High: destructive, system, sudo
        if name in DESTRUCTIVE_COMMANDS or name in SYSTEM_COMMANDS or name == "truncate":
            return RiskLevel.HIGH
        if any(w in PRIVILEGED for w in c.wrappers) or name.startswith("mkfs"):
            return RiskLevel.HIGH
        if sensitive:
            return RiskLevel.HIGH

        # Medium: writes, network, package installs
        if kind in (ActionType.WRITE, ActionType.NETWORK) or name in PACKAGE_COMMANDS:
            return RiskLevel.MEDIUM
        return RiskLevel.LOW

    # -- commands that are only dangerous together ---------------------------

    @staticmethod
    def _judge_together(commands: list[Command]) -> list[_Judged]:
        found = []
        network = [c for c in commands if c.name in NETWORK_COMMANDS]
        for i, c in enumerate(commands):
            # Downloaded text run as code: `curl ... | sh`, `bash <(curl ...)`,
            # `eval "$(curl ...)"`
            runs_input = c.stdin_code or _interpreter_reads_stdin(c)
            downloads = [n for n in network if n.depth == c.depth and n.pipeline == c.pipeline]
            # A group piped on (`{ curl ...; } | sh`) isn't in the same pipeline
            if c.stdin_code and not downloads:
                downloads = [n for n in network if n is not c and commands.index(n) < i]
            if runs_input and any(n.stage < c.stage or n.pipeline != c.pipeline for n in downloads):
                found.append(_Judged(RiskLevel.CRITICAL, ActionType.NETWORK, c.name))
            takes_code = c.name in SHELLS or c.name in ("eval", "source", ".") or _interprets(c)
            if takes_code and any(
                re.search(rf"(?:^|[\s;&|(])(?:{'|'.join(NETWORK_COMMANDS)})\s", f" {text}")
                for text in c.inner
            ):
                found.append(_Judged(RiskLevel.CRITICAL, ActionType.NETWORK, c.name))
            # ...or saved and then run: `curl -o x URL; sh x`
            if c.words and _runs_code(c):
                saved = {
                    join_path(n.cwd, path)
                    for n in network
                    if n.depth == c.depth and n.pipeline < c.pipeline
                    for path in _downloads_to(n)
                }
                names = [c.words[0], *_plain(c.args)[:1], *c.reads]
                if saved & {join_path(c.cwd, n) for n in names}:
                    found.append(_Judged(RiskLevel.CRITICAL, ActionType.NETWORK, c.name))
            # Credentials sent somewhere: `cat ~/.ssh/id_rsa | curl ...`
            if c.name in NETWORK_COMMANDS and c.stage:
                before = [
                    p
                    for b in commands
                    if b.pipeline == c.pipeline and b.stage < c.stage
                    for p in _sensitive_paths(b)
                ]
                if before:
                    found.append(_Judged(RiskLevel.CRITICAL, ActionType.NETWORK, before[0]))
                if any(
                    _prints_secrets(b)
                    for b in commands
                    if b.pipeline == c.pipeline and b.stage < c.stage
                ):
                    found.append(
                        _Judged(RiskLevel.CRITICAL, ActionType.NETWORK, _first_argument(c))
                    )
            # ...or put in its arguments: `curl -d "$(cat ~/.ssh/id_rsa)" ...`
            if c.name in NETWORK_COMMANDS and c.inner:
                for text in c.inner:
                    try:
                        inner = parse(text).commands
                    except ParseError:
                        continue
                    paths = [p for b in inner for p in _sensitive_paths(b)]
                    if any(not Path(p).name.startswith(".env") for p in paths):
                        found.append(_Judged(RiskLevel.CRITICAL, ActionType.NETWORK, paths[0]))
        return found


# ---------------------------------------------------------------------------
# What a command does
# ---------------------------------------------------------------------------


def _name(words: list[str]) -> str:
    return (Path(words[0]).name or words[0]) if words else ""


def _harmless(path: str) -> bool:
    return path in _HARMLESS_FILES or path.startswith("/dev/fd/")


def _plain(args: list[str]) -> list[str]:
    """The arguments that aren't options (everything after `--` counts)."""
    if "--" in args:
        at = args.index("--")
        return [a for a in args[:at] if not a.startswith("-")] + args[at + 1 :]
    return [a for a in args if not a.startswith("-")]


def _first_argument(c: Command) -> str:
    return next(iter(_plain(c.args)), "")


def _recursive(args: list[str]) -> bool:
    return any(
        a == "--recursive" or (re.match(r"-[^-]", a) and re.search(r"[rR]", a)) for a in args
    )


_FORK_BOMB = re.compile(r"([\w:.]{1,40})\s{0,9}\(\)\s{0,9}\{\s{0,9}\1\s{0,9}\|\s{0,9}\1(?!\w)")


def _mentions_wipe(words: list[str]) -> bool:
    """`rm -rf ~` somewhere in text that can't be parsed."""
    plain = [w.strip("'\"();&|`{}") if w.strip("'\"();&|`{}") else w for w in words]
    for i, word in enumerate(plain):
        if word.rsplit("/", 1)[-1] != "rm":
            continue
        after = plain[i + 1 : i + 12]
        targets = [re.sub(r"^\$\{?HOME\}?", "~", w) for w in after if not w.startswith("-")]
        if _recursive(after) and any(_wipes(t, None) for t in targets):
            return True
    return False


def _wipes(path: str, cwd: str | None) -> bool:
    """Deleting `path` takes the disk, a home folder, a system folder, or whatever
    is above the current folder with it."""
    if re.fullmatch(r"(?:\./)?\.\.(?:/\.\.)*/?\*?", path) and cwd is None:
        return True
    # `~/*`, `/etc/*`, `~/.*`, `~/{*,.*}`: everything in the folder
    folder = re.sub(r"/(?:\*|\.\*|\.\[\^?!?\.\]\*|\*\*)/?$", "/", path)
    if path in ("*", ".*", "**", "./*"):
        folder = "."
    where = join_path(cwd, folder)
    if where.startswith("~/.."):  # above the home folder
        return True
    return where in _SYSTEM_FOLDERS or bool(_HOME.match(where))


def _roots(c: Command) -> list[str]:
    """The folders `find` starts from."""
    roots = []
    for arg in skip_options(c.args, frozenset({"-D"})):
        if arg.startswith("-") or arg in ("(", "!"):
            break
        roots.append(arg)
    return roots or ["."]


def _deletes_via_helper(c: Command) -> bool:
    """`find ... -delete` / `-exec`, or `xargs rm`."""
    if c.name == "find":
        return any(a in ("-delete", "-exec", "-execdir", "-ok", "-okdir") for a in c.args)
    return "xargs" in c.wrappers and c.name in DESTRUCTIVE_COMMANDS


def _git_discards(c: Command) -> bool:
    """git commands that throw away uncommitted work or other people's commits."""
    words = next((f for f in c.forms() if f[0] == "git"), None)
    if not words or len(words) < 2:
        return False
    sub, args = words[1], words[2:]
    short = "".join(a[1:] for a in args if re.match(r"-[^-]", a))
    if sub == "clean":
        return "f" in short or "--force" in args
    if sub == "reflog":
        return args[:1] in (["expire"], ["delete"])
    if sub == "gc":
        return any(a.startswith("--prune") for a in args)
    if sub == "reset":
        return "--hard" in args
    if sub == "push":
        return (
            "f" in short
            or "d" in short
            or any(a.startswith(("--force", "--delete", "--mirror", "+", ":")) for a in args)
        )
    if sub in ("checkout", "restore"):
        return "." in args or "f" in short or "--force" in args
    return (sub == "branch" and "D" in short) or (
        sub == "stash" and args[:1] in (["clear"], ["drop"])
    )


def _formats_disk(c: Command) -> bool:
    if c.name == "diskutil":
        return any(re.match(r"(?i)(?:secure)?erase|zero|partitionDisk", a) for a in c.args[:1])
    if c.name == "dd":
        return any(a.startswith("of=") and _DISK.match(a[3:]) for a in c.args)
    if c.name.startswith("mkfs") or c.name in ("fdisk", "parted", "wipefs", "shred", "tee", "cp"):
        places = _plain(c.args)
        if c.name == "cp":
            places = places[-1:]  # copying from a disk doesn't change it
        return any(_DISK.match(a) for a in places) and not any(a in ("-l", "print") for a in c.args)
    return False


def _prints_secrets(c: Command) -> bool:
    """Commands that print API keys from the environment, or private keys."""
    if c.name in ("env", "printenv", "set", "export", "declare"):
        return c.name == "printenv" or not _plain(c.args)
    return c.name in ("gpg", "gpg2") and any(a.startswith("--export-secret") for a in c.args)


def _downloads_to(c: Command) -> list[str]:
    """The files `curl` or `wget` saves to."""
    option = {"curl": "o", "wget": "O"}.get(c.name)
    if not option:
        return []
    found = list(c.writes)
    for arg, following in zip(c.args, [*c.args[1:], ""], strict=True):
        if re.fullmatch(rf"-[A-Za-z]*{option}", arg) or arg in ("--output", "--output-document"):
            found.append(following)
        elif arg.startswith(("--output=", "--output-document=")):
            found.append(arg.split("=", 1)[1])
    if not found:  # `wget URL`, `curl -O URL`: named after the address
        found = [a.rsplit("/", 1)[-1] for a in _plain(c.args) if "/" in a]
    return found


def _interprets(c: Command) -> bool:
    return c.name in INTERPRETERS or bool(re.fullmatch(r"python\d(\.\d+)?", c.name))


def _interpreter_reads_stdin(c: Command) -> bool:
    """`... | python3` runs what it's piped; `... | python3 -c` or a script doesn't."""
    if c.name in SHELLS or not _interprets(c) or not c.stage:
        return False
    return not c.args or c.args[0] == "-"


def _runs_code(c: Command) -> bool:
    """Inline code, a script through an interpreter, `./script`, or a task runner."""
    if any(_CODE_VARIABLES.match(v) for v in c.sets):
        return True
    if not c.words:
        return False
    cmd, args, name = c.words[0], c.args, c.name
    if name in TEST_COMMANDS:
        return False
    if name in TASK_RUNNERS or cmd.startswith(("$", "`", "<(")):
        return True  # a command only known when it runs
    if name in ("npm", "pnpm", "yarn", "bun") and args[:1] in (["run"], ["exec"], ["x"]):
        return True
    if name in ("source", "."):
        return not (args and re.search(r"(?:^|/)bin/activate(?:\.\w+)?$", args[0]))
    if name in ("at", "batch") or (name == "crontab" and args[:1] != ["-l"]):
        return True  # runs it later
    if name in ("awk", "gawk", "mawk", "nawk"):
        return any(re.search(r"system\s*\(|\|\s*getline|\|\s*\"", a) for a in args)
    if name == "git":
        # `git -c core.pager=CMD`, `git config alias.x '!CMD'`
        writes_config = "config" in args and len(_plain(args[args.index("config") :])) > 2
        return any(
            _GIT_CODE_SETTINGS.match(a)
            for before, a in zip(["", *args], args, strict=False)
            if before == "-c" or writes_config
        )
    if name == "defaults":
        return args[:1] == ["write"]  # macOS settings, login hooks among them
    if name in ("vi", "vim", "nvim", "ex", "view", "emacs"):
        return any(a.startswith("+") or a in ("-c", "--cmd", "-S", "--eval") for a in args)
    if name == "tar":
        return any(a.startswith(("--checkpoint-action", "--to-command")) for a in args)
    if _interprets(c):
        if c.written and name in SHELLS and not args:
            return bool(c.reads)  # what it's fed is judged on its own
        if not args:
            return bool(c.stage or c.reads) or "<<" in c.text  # alone, it's interactive
        if args[0] == "-m" and len(args) > 1 and args[1] in TEST_MODULES:
            return False
        return args[0] not in ("--version", "-V", "--help", "-h")
    if "/" in cmd:
        # A program by its path: fine from the usual places and from a virtual
        # environment or node_modules, otherwise it's a script or a build product
        folder = str(Path(cmd).parent)
        return folder not in _STANDARD_BINS and not re.search(
            r"(?:^|/)(?:\.?venv[\w.-]*/bin|node_modules/\.bin)$", folder
        )
    return False


# sed scripts that only change text: `s/a/b/g`, `3d`, `/x/,/y/d`, `2p`. sed can also
# run commands (`e`) and write other files (`w`), so anything else isn't vouched for
_SED_PLAIN = re.compile(
    r"""^(?:(?:\d+|\$|/(?:\\.|[^/\\])*/)(?:,(?:\d+|\$|/(?:\\.|[^/\\])*/))?!?)?
        (?:[dp]|s(?P<d>[^\w\s\\])(?:\\.|(?!(?P=d))[^\\])*(?P=d)(?:\\.|(?!(?P=d))[^\\])*(?P=d)[gpiI\d]*)$""",
    re.VERBOSE | re.DOTALL,
)


def sed_only_edits(script: str) -> bool:
    """The sed script only prints, deletes or substitutes text."""
    parts = [script] if _SED_PLAIN.match(script.strip()) else re.split(r"[;\n]", script)
    return all(_SED_PLAIN.match(part.strip()) for part in parts if part.strip())


def _sed_only_reads(c: Command) -> bool:
    """`sed -n 1,40p file`: no -i, and a script that can't write or run anything."""
    if c.name != "sed" or any(not re.fullmatch(r"-[nErs]+", a) for a in c.args if a[:1] == "-"):
        return False
    return bool(_plain(c.args)) and sed_only_edits(_plain(c.args)[0])


# ---------------------------------------------------------------------------
# Credentials
# ---------------------------------------------------------------------------


def _sensitive(path: str, cwd: str | None) -> str | None:
    """`path` in a comparable form if it holds credentials, else None."""
    if not path or len(path) > 4096 or "\n" in path:
        return None
    where = join_path(cwd, path)
    parts = [p for p in where.split("/") if p]
    if not parts:
        return None
    last = parts[-1]
    if last.startswith(".env") and not re.search(r"\.(?:example|sample|template|dist)$", last):
        return where
    if any(p in SENSITIVE_FOLDERS for p in parts):
        return where
    if where.startswith(SENSITIVE_SYSTEM) or re.fullmatch(r"/proc/[^/]+/environ", where):
        return where
    home = re.match(r"^(?:~[\w.-]*|/root|/(?:home|Users)/[^/]+)/(.+)$", where)
    if home:
        rest = home.group(1).split("/")
        for known in SENSITIVE_HOME:
            names = known.split("/")
            # `~/.s*/id_rsa` reaches ~/.ssh too
            if len(rest) >= len(names) and all(
                r == n or (r.startswith(".") and re.search(r"[*?\[]", r) and fnmatch(n, r))
                for r, n in zip(rest, names, strict=False)
            ):
                return where
    return None


def _candidates(word: str) -> list[str]:
    """Where a path may be in an argument: `--file=PATH`, `file=@PATH`, `-T/PATH`."""
    found = [word]
    if "=" in word:
        found.append(word.split("=", 1)[1])
    if "@" in word:
        found.append(word.rsplit("@", 1)[1])
    if match := re.match(r"^-[A-Za-z]([~/@].*)$", word):
        found.append(match.group(1).lstrip("@"))
    return found


def _sensitive_paths(c: Command) -> list[str]:
    if c.credentials is None:
        c.credentials = _find_credentials(c)
    return c.credentials


def _find_credentials(c: Command) -> list[str]:
    words = list(c.args)
    if c.name in ("ssh", "scp", "sftp", "rsync"):  # logging in with a key isn't reading it out
        pairs = zip(["", *words], words, strict=False)
        words = [w for before, w in pairs if before not in ("-i", "-F")]
    inside = c.cwd is not None and "." in c.cwd  # `cd ~/.ssh; cat id_rsa`
    found = []
    for word in [*words, *c.reads, *c.writes]:
        # Every path that counts has a dot or a system folder in it
        if not inside and "." not in word and "etc/" not in word and "environ" not in word:
            if c.cwd not in ("/etc", "/"):
                continue
        for path in _candidates(word):
            if where := _sensitive(path, c.cwd):
                found.append(where)
                break
    return found


_UPLOAD_OPTIONS = {
    *("-F", "--form", "-d", "--data", "--data-binary", "--data-raw", "--data-urlencode"),
    *("-T", "--upload-file", "--post-file", "--body-file"),
}


def _uploads_sensitive_file(c: Command) -> bool:
    if c.name in ("scp", "rsync", "sftp", "nc", "ncat", "telnet", "ftp"):
        places = [w for w in _plain(c.args) if not re.match(r"^[\w.@-]+:", w)]
        remote = len(places) < len(_plain(c.args)) or c.name in ("nc", "ncat", "telnet", "ftp")
        named = set(_sensitive_paths(c))
        return remote and bool(named & {join_path(c.cwd, p) for p in [*places, *c.reads]})
    for i, arg in enumerate(c.args):
        option = arg.split("=", 1)[0]
        value = ""
        if arg in _UPLOAD_OPTIONS and i + 1 < len(c.args):
            value = c.args[i + 1]
            uploads = (
                "@" in value
                or "<" in value
                or arg in ("-T", "--upload-file", "--post-file", "--body-file")
            )
        elif option in _UPLOAD_OPTIONS and "=" in arg:
            value = arg.split("=", 1)[1]
            uploads = "@" in value or option in ("--upload-file", "--post-file", "--body-file")
        elif re.match(r"^-[a-zA-Z]*[FdT].", arg) and not arg.startswith("--"):
            value = re.sub(r"^-[a-zA-Z]*?[FdT]", "", arg)
            uploads = "@" in value or "T" in arg[:3]
        else:
            continue
        path = re.split(r"[@<]", value)[-1].split(";")[0]
        if uploads and _sensitive(path, c.cwd):
            return True
    return False
