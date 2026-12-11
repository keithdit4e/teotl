"""Skill registry: discovery, loading, and progressive disclosure."""

from __future__ import annotations

import base64
import io
import logging
import shlex
import tarfile
import uuid
from pathlib import Path
from typing import TYPE_CHECKING, Any

from teotl.core.paths import teotl_home
from teotl.primitives.skills.loader import SkillLoader

if TYPE_CHECKING:
    from teotl.core.types import SkillFull, SkillMeta

logger = logging.getLogger(__name__)

# A skill copied to where the agent's commands run: at most this much
MAX_COPY_BYTES = 5_000_000
MAX_COPY_FILES = 500
_CHUNK = 60_000  # base64 characters per command (command-line length limits)
_SKIP = {"__pycache__", ".git", ".venv", "node_modules", ".DS_Store"}


class SkillNotFound(Exception):
    """Raised when a requested skill is not in the registry."""

    pass


class SkillRegistry:
    """
    Progressive disclosure for integrations and capabilities.

    Cost model:
    - 10 skills registered = ~500 tokens (descriptions only, always in context)
    - 1 skill activated = ~500-2000 tokens (full SKILL.md, temporary)
    - MCP equivalent = ~30,000+ tokens (all tool schemas, permanent)

    Usage:
        registry = SkillRegistry(["filesystem", "git", "gmail"])
        descriptions = registry.get_descriptions()  # Always in context
        instructions = await registry.activate("gmail")  # On-demand
    """

    def __init__(
        self,
        enabled: list[str] | None = None,
        *,
        run: Any = None,
        store: str | None = None,
        stage: Any = None,
    ) -> None:
        """
        Args:
            enabled: Skill names to register (None: all found).
            run: When the agent's commands run somewhere else (a container, a VM),
                runs a shell command there and returns (exit code, output). A skill's
                folder is then copied there when it's loaded, and its instructions
                name that copy, so its scripts and files can be used.
            store: Folder for those copies, where commands run.
            stage: For a Docker sandbox: a function returning (folder on this machine,
                the same folder as the container sees it). A loaded skill is copied
                into it.
        """
        self.skills: dict[str, SkillMeta] = {}
        self.active: dict[str, SkillFull] = {}
        self.run = run
        self.store = store or f"/tmp/teotl-skills-{uuid.uuid4().hex[:8]}"
        self.stage = stage
        # Where each loaded skill's folder is where commands run, or why it isn't
        self.copies: dict[str, str] = {}
        self.copy_errors: dict[str, str] = {}
        self._discover(enabled)

    def _discover(self, enabled: list[str] | None) -> None:
        """Scan skill directories for SKILL.md files."""
        search_paths = [
            teotl_home() / "skills",  # User skills (~/.teotl/skills, or legacy ~/.forge/skills)
            Path(__file__).parent.parent.parent / "skills",  # Bundled skills (teotl/skills/)
        ]

        # Also check TEOTL_SKILLS_PATH (and legacy FORGE_SKILLS_PATH) env vars
        import os

        for env_var in ("TEOTL_SKILLS_PATH", "FORGE_SKILLS_PATH"):
            extra_paths = os.environ.get(env_var, "")
            if extra_paths:
                for p in extra_paths.split(":"):
                    search_paths.append(Path(p))

        for search_path in search_paths:
            if not search_path.exists():
                continue

            for skill_dir in sorted(search_path.iterdir()):
                skill_file = skill_dir / "SKILL.md"
                if not skill_file.exists():
                    continue

                try:
                    meta = SkillLoader.parse_frontmatter(skill_file)

                    # If enabled list is provided, only register those skills
                    if enabled is not None and meta.name not in enabled:
                        continue

                    self.skills[meta.name] = meta
                    logger.debug(f"Discovered skill: {meta.name}")

                except Exception as e:
                    logger.warning(f"Failed to load skill from {skill_dir}: {e}")

        logger.info(f"Registered {len(self.skills)} skills: {list(self.skills.keys())}")

    def get_descriptions(self) -> str:
        """
        Returns compact descriptions for ALL registered skills.

        This is always in context. ~50 tokens per skill.
        The LLM reads these to decide which skills are relevant.
        """
        if not self.skills:
            return ""

        lines = ["## Available capabilities"]
        for name, meta in self.skills.items():
            active_marker = " [active]" if name in self.active else ""
            lines.append(f"- **{name}**: {meta.description}{active_marker}")
        lines.append("")
        lines.append(
            "Before doing a task one of these covers, call the `load_skill` tool with its "
            "name to load its full instructions."
        )
        return "\n".join(lines)

    async def activate(self, skill_name: str) -> str:
        """
        Load full SKILL.md into context.

        Called when the agent decides it needs a skill based on the description.
        Returns the full instructions for injection into the conversation.
        """
        if skill_name in self.active:
            if self._elsewhere and skill_name not in self.copies:
                await self._copy(skill_name, Path(self.skills[skill_name].path))
            return self._render(self.active[skill_name], self._location(skill_name))

        meta = self.skills.get(skill_name)
        if not meta:
            raise SkillNotFound(
                f"Skill '{skill_name}' not found. Available: {list(self.skills.keys())}"
            )

        skill_file = meta.path / "SKILL.md"
        full = SkillLoader.parse_full(skill_file)
        self.active[skill_name] = full

        logger.info(f"Activated skill: {skill_name} ({len(full.instructions)} chars)")
        if self._elsewhere and skill_name not in self.copies:
            await self._copy(skill_name, Path(meta.path))
        return self._render(full, self._location(skill_name))

    @property
    def _elsewhere(self) -> bool:
        """Do the agent's commands run where this machine's skill folders can't be seen?"""
        return self.run is not None or self.stage is not None

    def _location(self, skill_name: str) -> str:
        """The skill's folder as the agent's commands see it."""
        if not self._elsewhere:
            return str(self.skills[skill_name].path)
        if skill_name in self.copies:
            return self.copies[skill_name]
        why = self.copy_errors.get(skill_name, "it wasn't copied")
        return (
            f"(not available where your commands run: {why}. Files and scripts the "
            "instructions below name can't be used.)"
        )

    @staticmethod
    def _render(skill: SkillFull, location: str | None = None) -> str:
        """Skill instructions plus its directory, so bundled scripts and files can be found."""
        return f"Skill directory: {location or skill.meta.path}\n\n{skill.instructions}"

    async def _copy(self, skill_name: str, folder: Path) -> None:
        """Copy a skill's folder to where the agent's commands run.

        Copied whole or not at all: a skill over the size limits, or one that can't be
        unpacked there, is reported, not half-copied. Symbolic links aren't followed.
        """
        self.copy_errors.pop(skill_name, None)
        files = []
        total = 0
        for path in sorted(folder.rglob("*")):
            parts = path.relative_to(folder).parts
            if any(p in _SKIP for p in parts) or path.is_symlink() or not path.is_file():
                continue
            files.append(path)
            total += path.stat().st_size
        if len(files) > MAX_COPY_FILES or total > MAX_COPY_BYTES:
            self.copy_errors[skill_name] = (
                f"it has {len(files)} files, {total / 1_000_000:.1f} MB (the copy limit is "
                f"{MAX_COPY_FILES} files, {MAX_COPY_BYTES / 1_000_000:.0f} MB)"
            )
            return
        if self.run is None:
            self._copy_staged(skill_name, folder, files)
            return
        buffer = io.BytesIO()
        with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
            for path in files:
                archive.add(str(path), arcname=str(path.relative_to(folder)), recursive=False)
        data = base64.b64encode(buffer.getvalue()).decode()
        q = shlex.quote
        target = f"{self.store}/{folder.name}"
        packed = f"{self.store}/{folder.name}.tgz.b64"
        try:
            # A failed write shows up in the last step: the archive won't unpack
            await self.run(f"mkdir -p {q(self.store)} && : > {q(packed)}")
            for i in range(0, len(data), _CHUNK):
                await self.run(f"printf %s {q(data[i : i + _CHUNK])} >> {q(packed)}")
            _, out = await self.run(
                f"rm -rf {q(target)} && mkdir -p {q(target)} && base64 -d < {q(packed)} | "
                f"tar -xzf - -C {q(target)} 2>&1 && rm -f {q(packed)} && echo __COPIED__"
            )
        except Exception as e:  # the environment's runner failed
            out = f"{type(e).__name__}: {e}"
        if "__COPIED__" not in out:
            self.copy_errors[skill_name] = f"copying it failed: {out.strip()[-200:]}"
            return
        self.copies[skill_name] = target
        logger.info(f"Copied skill {skill_name} to {target} where commands run")

    def _copy_staged(self, skill_name: str, folder: Path, files: list[Path]) -> None:
        """Copy into a folder on this machine that the sandbox container sees."""
        import shutil

        try:
            host, inner = self.stage()
            target = Path(host) / folder.name
            shutil.rmtree(target, ignore_errors=True)
            for path in files:
                dest = target / path.relative_to(folder)
                dest.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(path, dest)
        except Exception as e:
            self.copy_errors[skill_name] = f"copying it failed: {type(e).__name__}: {e}"
            return
        self.copies[skill_name] = f"{inner.rstrip('/')}/{folder.name}"

    async def remove_copies(self) -> None:
        """Remove the copied skill folders (at the end of a run)."""
        if self.run is not None and self.copies:
            await self.run(f"rm -rf {shlex.quote(self.store)}")
        self.copies.clear()

    def deactivate(self, skill_name: str) -> None:
        """Remove skill instructions from active context."""
        if skill_name in self.active:
            del self.active[skill_name]
            logger.debug(f"Deactivated skill: {skill_name}")

    def deactivate_all(self) -> None:
        """Deactivate all skills (e.g., during compaction)."""
        self.active.clear()

    def is_active(self, skill_name: str) -> bool:
        """Check if a skill is currently loaded."""
        return skill_name in self.active

    def get_active_instructions(self) -> str:
        """Get combined instructions for all active skills."""
        if not self.active:
            return ""

        parts = []
        for name, skill in self.active.items():
            parts.append(f"## Skill: {name}\n\n{self._render(skill)}")
        return "\n\n---\n\n".join(parts)

    @property
    def registered_count(self) -> int:
        return len(self.skills)

    @property
    def active_count(self) -> int:
        return len(self.active)
