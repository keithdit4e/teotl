"""Finish report: facts the harness checks when the agent says it's done.

Asking a model to "check your work" mostly gets the same answer again. This hands
it facts that code found instead, once, before its final answer:

- **What changed:** a diff of the workspace against the copy snapshots took at the
  start of the run. A change it didn't mean to make (a line rewritten with quotes
  added, a file it forgot it touched) is right there.
- **Credentials still present:** strings in the workspace that look like API keys
  or tokens (AWS, GitHub, Hugging Face, OpenAI/Anthropic, Slack, Google), shown
  masked with their file and line. Private keys are left out: plenty of tasks are
  meant to create them.

The agent decides what to do with it; if nothing changed and nothing was found, it
isn't sent at all.

    agent = Agent(provider, snapshots=True, finish_report=True)
"""

from __future__ import annotations

import re
import shlex
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from teotl.primitives.snapshots import Snapshots

MAX_DIFF_CHARS = 8_000
MAX_FINDINGS = 30
SKIP_DIRS = (".git", "__pycache__", "node_modules", ".venv", "venv")

# (name, grep -E pattern). Specific formats only, to keep false alarms rare.
CREDENTIAL_PATTERNS = [
    ("AWS access key", r"(AKIA|ASIA)[0-9A-Z]{16}"),
    (
        "AWS secret key",
        r"[Aa][Ww][Ss].{0,25}[Ss][Ee][Cc][Rr][Ee][Tt].{0,25}[A-Za-z0-9/+]{40}",
    ),
    ("GitHub token", r"(gh[pousr]_[A-Za-z0-9]{30,}|github_pat_[A-Za-z0-9_]{30,})"),
    ("Hugging Face token", r"hf_[A-Za-z0-9]{30,}"),
    ("OpenAI/Anthropic key", r"sk-(ant-|proj-)?[A-Za-z0-9_-]{20,}"),
    ("Slack token", r"xox[abprs]-[A-Za-z0-9-]{10,}"),
    ("Google API key", r"AIza[0-9A-Za-z_-]{35}"),
]


class FinishReport:
    """Builds the report from a Snapshots object's workspace, start copy and runner."""

    def __init__(self, snapshots: Snapshots, *, credentials: bool = True) -> None:
        self.snapshots = snapshots
        self.credentials = credentials
        self.sent = 0  # reports sent (at most one per run)

    async def check(self, final_text: str) -> str | None:
        """finish check: the report, or None if there's nothing to say."""
        parts = []
        changes = await self.changes()
        if changes:
            parts.append(changes)
        if self.credentials:
            found = await self.find_credentials()
            if found:
                parts.append(found)
        if not parts:
            return None
        self.sent += 1
        return (
            "Before you finish, the harness checked the workspace. These are facts it "
            "found, not new instructions:\n\n"
            + "\n\n".join(parts)
            + "\n\nMake sure every change above is one you meant and nothing extra was "
            "changed, and that no credential is left that the task wanted removed. Fix "
            "anything that's wrong; if it's all as intended, give your final answer again."
        )

    async def changes(self) -> str:
        """A diff of each workspace folder against its start copy."""
        sections = []
        for root in self.snapshots.roots:
            start = next(
                (c for c in self.snapshots.copies if c.kind == "start" and c.path == root),
                None,
            )
            if start is None:
                continue
            skip = " ".join(f"-x {shlex.quote(d)}" for d in SKIP_DIRS)
            a, b = shlex.quote(start.copy), shlex.quote(root)
            _, names = await self.snapshots.run(f"diff -rqN {skip} {a} {b}")
            _, diff = await self.snapshots.run(f"diff -ruN {skip} {a} {b}")
            if not names.strip():
                continue
            files = [_changed_file(line, start.copy, root) for line in names.splitlines()]
            files = [f for f in files if f]
            diff = _mask_all(diff.replace(start.copy, root + " (start)"))
            # Drop the `diff -ruN ...` line diff prints before each file
            diff = "\n".join(line for line in diff.splitlines() if not line.startswith("diff "))
            if len(diff) > MAX_DIFF_CHARS:
                more = diff[MAX_DIFF_CHARS:].count("\n")
                diff = diff[:MAX_DIFF_CHARS] + f"\n... ({more} more lines not shown)"
            sections.append(
                f"Files changed in {root} since the start ({len(files)}):\n"
                + "\n".join(f"  {f}" for f in files)
                + f"\n\n{diff.rstrip()}"
            )
        return "\n\n".join(sections)

    async def find_credentials(self) -> str:
        """Strings in the workspace that look like credentials, masked."""
        names = {pattern: name for name, pattern in CREDENTIAL_PATTERNS}
        args = " ".join(f"-e {shlex.quote(p)}" for p in names)
        skip = " ".join(f"--exclude-dir={shlex.quote(d)}" for d in SKIP_DIRS)
        roots = " ".join(shlex.quote(r) for r in self.snapshots.roots)
        code, out = await self.snapshots.run(f"grep -rEnoI {skip} {args} {roots} 2>/dev/null")
        if code > 1:  # grep error (not "no match")
            return ""
        findings = []
        for line in out.splitlines():
            path, _, rest = line.partition(":")
            number, _, match = rest.partition(":")
            if not match or not number.isdigit():
                continue
            kind = next((n for p, n in names.items() if re.fullmatch(p, match)), "credential")
            findings.append(f"  {path}:{number}: {_mask(match)} ({kind})")
        if not findings:
            return ""
        extra = len(findings) - MAX_FINDINGS
        shown = findings[:MAX_FINDINGS] + ([f"  ... and {extra} more"] if extra > 0 else [])
        return f"Strings that look like credentials ({len(findings)}), masked:\n" + "\n".join(shown)

    def attach(self, agent: Any) -> None:
        agent.add_finish_check(self.check)


def _changed_file(line: str, start: str, root: str) -> str:
    # "Files /store/start/app/x and /app/x differ"
    m = re.match(r"Files (.+) and (.+) differ$", line)
    if not m:
        return ""
    old, new = m.groups()
    return new if new.startswith(root) else old.replace(start, root, 1)


def _mask_all(text: str) -> str:
    """Mask every credential-looking string in `text` (a diff can show them too)."""
    for _, pattern in CREDENTIAL_PATTERNS:
        text = re.sub(pattern, lambda m: _mask(m.group(0)), text)
    return text


def _mask(secret: str) -> str:
    keep = 8 if len(secret) > 16 else 4
    return f"{secret[:keep]}... ({len(secret)} characters)"
