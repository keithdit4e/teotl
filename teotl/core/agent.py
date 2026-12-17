"""The agent loop. Thin by design."""

from __future__ import annotations

import inspect
import logging
import re
from functools import partial
from typing import TYPE_CHECKING, Any

import ulid

from teotl.core.events import EventBus
from teotl.core.session import Session
from teotl.core.types import (
    UI,
    Extension,
    Response,
    ToolCall,
    ToolDefinition,
    ToolErrorOutput,
    ToolOutput,
    ToolResult,
)
from teotl.primitives.guardrails.prompt_injection import (
    build_injection_resistant_prompt,
    detect_injection,
    validate_instructions,
)

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from teotl.core.provider import Provider

logger = logging.getLogger(__name__)


# Tool names accepted by the model APIs (Anthropic/OpenAI/Gemini)
_TOOL_NAME_RE = re.compile(r"^[a-zA-Z0-9_-]{1,64}$")
_TOOL_RISKS = ("low", "medium", "high", "critical")

# A response cut off at the output-token limit is retried with this note, up to
# MAX_CUT_OFFS times in a row
MAX_CUT_OFFS = 3
CUT_OFF_NOTE = (
    "Your last response was cut off: it reached the output limit before it finished, "
    "so nothing in it was run. Keep each response shorter: write a long file in "
    "several smaller pieces (several tool calls), and keep your reasoning brief."
)


def _add_user_text(messages: list[dict[str, Any]], text: str) -> None:
    """Add text to the conversation as the user, after the last message."""
    last = messages[-1] if messages else None
    if last is None or last.get("role") != "user":
        messages.append({"role": "user", "content": text})
        return
    content = last["content"]
    if isinstance(content, str):
        content = [{"type": "text", "text": content}]
    # A new dict: the old one may also be held by the session
    messages[-1] = {**last, "content": [*content, {"type": "text", "text": text}]}


# Images stay in the conversation until this many newer ones follow; each is resent
# with every request, so older ones are replaced by a short note
MAX_IMAGES_KEPT = 3
IMAGE_DROPPED_NOTE = (
    "(This image was removed from the conversation to save space; view it again if you need it.)"
)


_IMAGE_DATA = re.compile(r"'data': '[A-Za-z0-9+/=]{100,}'")


def _result_content(result: ToolResult) -> str | list[dict[str, Any]]:
    """A tool result as the model gets it: text, or text and image blocks."""
    text = result.error if result.is_error else result.output
    if not result.images or result.is_error:
        return text or ""
    blocks: list[dict[str, Any]] = [{"type": "text", "text": text}] if text else []
    for image in result.images:
        if image.label:
            blocks.append({"type": "text", "text": f"Image: {image.label}"})
        blocks.append(
            {
                "type": "image",
                "source": {"type": "base64", "media_type": image.media_type, "data": image.data},
            }
        )
    return blocks


def _drop_old_images(messages: list[dict[str, Any]], keep: int = MAX_IMAGES_KEPT) -> None:
    """Replace all but the newest `keep` images in the conversation with a note."""
    seen = 0
    for i in range(len(messages) - 1, -1, -1):
        content = messages[i].get("content")
        if not isinstance(content, list):
            continue
        changed = False
        new_content = []
        for block in reversed(content):
            if isinstance(block, dict) and block.get("type") == "tool_result":
                inner = block.get("content")
                if isinstance(inner, list) and any(
                    isinstance(b, dict) and b.get("type") == "image" for b in inner
                ):
                    kept = []
                    for b in reversed(inner):
                        if isinstance(b, dict) and b.get("type") == "image":
                            seen += 1
                            if seen > keep:
                                b, changed = {"type": "text", "text": IMAGE_DROPPED_NOTE}, True
                        kept.append(b)
                    block = {**block, "content": list(reversed(kept))}
            elif isinstance(block, dict) and block.get("type") == "image":
                seen += 1
                if seen > keep:
                    block, changed = {"type": "text", "text": IMAGE_DROPPED_NOTE}, True
            new_content.append(block)
        if changed:
            # New dicts: the old ones may also be held elsewhere
            messages[i] = {**messages[i], "content": list(reversed(new_content))}


class _HeadlessUI:
    """UI used when no one is watching (no ui= passed to Agent.run).

    Guardrails see `unattended = True` and apply the agent's unattended mode
    (safe_zone / refuse / approve) instead of asking.
    """

    unattended = True

    def __init__(self, auto_approve: bool = False) -> None:
        self.auto_approve = auto_approve

    async def confirm(self, message: str, *, title: str = "") -> bool:
        return self.auto_approve

    async def display(self, message: str) -> None:
        pass

    async def input(self, prompt: str = "") -> str:
        return ""

    async def error(self, message: str) -> None:
        logger.error(message)


class Agent:
    """
    The Teotl agent loop.

    Thin by design — the loop coordinates between:
    - Provider (LLM API)
    - Session (conversation history)
    - EventBus (hooks for guardrails, memory, etc.)
    - Skills (progressive disclosure)
    - Memory (cross-session persistence)

    Everything else is an extension.
    """

    def __init__(
        self,
        provider: Provider,
        instructions: str | Callable[..., str] = "",
        skills: list[str] | None = None,
        policy: str | Any = "standard",
        memory: Any | None = None,
        extensions: list[Extension] | None = None,
        tools: list[ToolDefinition] | None = None,
        session_dir: Path | None = None,
        max_turns: int = 50,
        enable_injection_defense: bool = True,
        # Harness components (optional)
        cost_tracker: Any | None = None,
        audit_logger: Any | None = None,
        checkpoint_manager: Any | None = None,
        heartbeat_monitor: Any | None = None,
        state_manager: Any | None = None,
        # Context management (auto-enabled with memory)
        enable_auto_compact: bool | None = None,  # Auto-enabled when memory enabled
        compact_every: int = 15,  # Compact every N turns
        max_context_tokens: int | None = None,  # Auto-detected from model if None
        # Unattended runs (no ui= given): what to do with "ask first" actions
        unattended: str = "safe_zone",
        safe_zone: list[str | Path] | None = None,
        rules: dict[str, Any] | None = None,
        # OS sandbox for shell commands (see teotl/core/tools/os_sandbox.py)
        sandbox: str = "auto",
        sandbox_network: bool = False,
        sandbox_image: str | None = None,
        sandbox_session: str | None = None,
        sandbox_idle_minutes: int = 240,
        sandbox_root: bool = False,
        # Where the agent's commands run, when that isn't this machine (a container, a
        # VM, a remote host): an async function taking a shell command and returning
        # (exit code, output). bash, the optional tools below, snapshots and skills
        # then all work there, and the OS sandbox doesn't apply (sandbox must be "off"
        # or "auto"). `workdir` is the folder commands start in there.
        runner: Callable[[str], Any] | None = None,
        workdir: str | None = None,
        # Copy workspace files before tool calls touch them (see teotl/primitives/snapshots.py):
        # True for the safe zone folders, a list of folders, or a Snapshots object
        snapshots: bool | list[str | Path] | Any = False,
        # When the agent says it's done, show it a diff against the start snapshot and
        # any credentials left in the workspace, once (needs snapshots; see
        # teotl/primitives/finish_report.py)
        finish_report: bool = False,
        # An edit_file tool that replaces exact text (teotl/core/tools/edit.py)
        edit_tool: bool = False,
        # Background job tools: start_job, job_status, wait_job, stop_job
        # (teotl/core/tools/jobs.py). True, or a Jobs object
        jobs: bool | Any = False,
        # Terminal session tools: terminal_open, terminal_send, terminal_read,
        # terminal_close (teotl/core/tools/terminals.py). True, or a Terminals object
        terminals: bool | Any = False,
        # A view_image tool: the model looks at an image file or a video frame
        # (teotl/core/tools/images.py). True, or a ViewImage object
        view_image: bool | Any = False,
        # A python tool: code runs in a Python session that stays open for the run, so
        # variables persist (teotl/core/tools/python_session.py). True, or a
        # PythonSession object
        python_session: bool | Any = False,
        # Offer the optional features' tools through two small tools, more_tools and
        # use_tool, instead of sending every schema on every call
        # (teotl/core/tools/compact.py). True for the built-in extras, or a list of
        # tool names to offer this way
        compact_tools: bool | list[str] = False,
        # A harness rule for slow commands: every bash command runs as a background
        # job, and one still running after this many seconds is left running while the
        # agent gets its output so far and the job's name (turns jobs on; needs
        # runner= or sandbox="off", since jobs don't run in the OS sandbox)
        background_after: int | None = None,
        # Tools from MCP servers (see teotl/primitives/integrations/mcp_bridge.py)
        mcp_servers: Any = None,
        mcp_mode: str = "compact",
        mcp_review: str = "changes",
        mcp_transport: Any = None,
    ) -> None:
        self.provider = provider
        self.instructions = instructions
        self.max_turns = max_turns
        self.enable_injection_defense = enable_injection_defense

        # Validate instructions for security issues
        if enable_injection_defense and instructions:
            inst_str = instructions if isinstance(instructions, str) else ""
            is_safe, reason = validate_instructions(inst_str)
            if not is_safe:
                logger.warning(f"Instructions validation warning: {reason}")

        # Core systems
        self.events = EventBus()
        self.session = Session(
            path=session_dir / f"{ulid.new().str}.jsonl" if session_dir else None
        )
        self._tools: list[ToolDefinition] = tools or []
        self._bash_tool: Any = None
        self._finish_checks: list[Callable] = []
        self._run_end_hooks: list[Callable] = []
        self._tool_handlers: dict[str, Callable] = {}
        self._commands: dict[str, Callable] = {}

        self.runner = runner
        self.workdir = workdir
        if runner is not None:
            if sandbox not in ("auto", "off"):
                raise ValueError(
                    f"sandbox={sandbox!r} can't be used with a runner: commands run where "
                    "the runner runs them, not on this machine. Use sandbox='off'."
                )
            sandbox = "off"
        # Raw safe zone folders: with a runner they name folders where commands run
        self._safe_zone_given = [str(z) for z in safe_zone] if safe_zone else []

        # Core primitives (lazy-loaded to avoid circular imports)
        self._init_guardrails(policy)
        self._init_unattended(unattended, safe_zone, rules)
        self._init_sandbox(
            sandbox,
            sandbox_network,
            sandbox_image,
            session=sandbox_session,
            idle_minutes=sandbox_idle_minutes,
            docker_root=sandbox_root,
        )
        self.mcp = None
        if mcp_servers:
            self.add_mcp_servers(
                mcp_servers, mode=mcp_mode, review=mcp_review, transport=mcp_transport
            )
        self._mcp_tool_names: set[str] = set()  # tools registered from MCP (full mode)
        self._init_memory(memory)
        self._init_skills(skills)
        self._init_snapshots(snapshots)
        if finish_report:
            if self.snapshots is None:
                raise ValueError("finish_report=True needs snapshots (the diff is against them)")
            from teotl.primitives.finish_report import FinishReport

            FinishReport(self.snapshots).attach(self)
        if edit_tool:
            from teotl.core.tools.edit import EditTool

            EditTool(run=runner, cwd=workdir).attach(self)
        self.jobs = None
        if background_after is not None:
            if background_after < 1:
                raise ValueError("background_after must be at least 1 second")
            if self.runner is None and self.os_sandbox.mode != "off":
                raise ValueError(
                    "background_after runs commands as jobs, which don't use the OS "
                    "sandbox: use it with runner=... or sandbox='off'"
                )
            jobs = jobs or True
        if jobs:
            from teotl.core.tools.jobs import Jobs

            self.jobs = jobs if isinstance(jobs, Jobs) else Jobs(**self._where())
            self.jobs.attach(self)
            if background_after is not None and self._bash_tool is not None:
                self._bash_tool.handoff = partial(self.jobs.hand_off, after=background_after)
        self.terminals = None
        if terminals:
            from teotl.core.tools.terminals import Terminals

            self.terminals = (
                terminals if isinstance(terminals, Terminals) else Terminals(**self._where())
            )
            self.terminals.attach(self)
        self.images = None
        if view_image:
            from teotl.core.tools.images import ViewImage

            self.images = (
                view_image if isinstance(view_image, ViewImage) else ViewImage(**self._where())
            )
            self.images.attach(self)
        self.python_session = None
        if python_session:
            from teotl.core.tools.python_session import PythonSession

            self.python_session = (
                python_session
                if isinstance(python_session, PythonSession)
                else PythonSession(**self._where())
            )
            self.python_session.attach(self)
        from teotl.core.tools import compact as _compact

        if compact_tools is True:
            self.compact_tools: set[str] = set(_compact.EXTRA_TOOLS)
        elif compact_tools:
            self.compact_tools = set(compact_tools)
        else:
            self.compact_tools = set()
        if self.compact_tools:
            self._tool_handlers[_compact.MORE_TOOLS] = lambda name=None: _compact.describe(
                self._hidden_tools(), name
            )

        # Harness components (optional, for production safety)
        self.cost_tracker = cost_tracker
        self._cost_warned = False
        # Health state for the heartbeat monitor (model calls, progress, tool errors)
        self._health: dict[str, Any] = {
            "current_turn": 0,
            "last_progress_turn": 0,
            "consecutive_errors": 0,
            "last_error": None,
        }
        self.audit_logger = audit_logger
        self.checkpoint_manager = checkpoint_manager
        self.heartbeat = heartbeat_monitor
        self.state_manager = state_manager

        # Context management (auto-enabled with memory)
        self._init_janitor(
            enable_auto_compact=enable_auto_compact,
            compact_every=compact_every,
            max_context_tokens=max_context_tokens,
        )

        # Activate extensions
        for ext in extensions or []:
            self.register_extension(ext)

    def _init_guardrails(self, policy: str | Any) -> None:
        """Initialize guardrails if available."""
        try:
            from teotl.primitives.guardrails.engine import GuardrailEngine

            self.guardrails = GuardrailEngine(policy)
            self.events.on("tool_call", self.guardrails.evaluate, priority=-100)
            logger.debug(f"Guardrails initialized with policy: {policy}")
        except Exception as e:
            # Loud on purpose: a bad policy name must not silently disable guardrails
            logger.warning(f"Guardrails DISABLED - could not load policy {policy!r}: {e}")
            self.guardrails = None

    def _init_unattended(
        self, mode: str, safe_zone: list[str | Path] | None, rules: dict[str, Any] | None
    ) -> None:
        """Configure what guardrails do with "ask first" actions when no one is watching."""
        from teotl.primitives.guardrails.unattended import resolve_safe_zone, validate_mode

        self.unattended = validate_mode(mode)
        # The sandbox uses the safe zone folders in every mode
        self._zone_folders = resolve_safe_zone(safe_zone)
        self.safe_zone = self._zone_folders if mode == "safe_zone" else []
        if mode == "approve":
            logger.warning(
                "⚠️  unattended='approve': actions that need confirmation will run WITHOUT "
                "asking when no one is watching (deleting files, git push, sending email, ...). "
                "Use unattended='safe_zone' (the default), or pair 'approve' with "
                "sandbox='on' or 'docker'."
            )
        if self.guardrails is not None:
            self.guardrails.unattended_mode = mode
            self.guardrails.safe_zone = self.safe_zone
            # Only folders the caller named, not the default (the starting folder)
            self.guardrails.workspace = self._zone_folders if safe_zone else []
            self.guardrails.rules = dict(rules or {})

    def _init_sandbox(self, mode: str, network: bool, image: str | None, **session: Any) -> None:
        """Configure the OS sandbox the bash tool runs commands in."""
        from teotl.core.tools.os_sandbox import DEFAULT_IMAGE, SandboxSettings

        self.os_sandbox = SandboxSettings(
            mode=mode,
            zones=self._zone_folders,
            network=network,
            image=image or DEFAULT_IMAGE,
            **session,
        )
        self.sandbox = self.os_sandbox.mode

    def _skill_stage(self) -> Callable[[], tuple[Any, str]] | None:
        """With a Docker sandbox: where loaded skills are copied, and where it sees them."""
        if self.runner is not None or self.os_sandbox.mode != "docker":
            return None
        from pathlib import Path

        settings = self.os_sandbox
        if settings.session_scope is None:
            # A fresh container per command: a read-only folder mounted in each one
            from teotl.core.paths import teotl_home

            # One folder for all agents (a skill's copy is replaced when it's loaded);
            # it must exist before a container mounts it
            host = teotl_home() / "sandbox-skills"
            host.mkdir(parents=True, exist_ok=True)
            settings.read_only = [(host, "/teotl-skills")]

            def one_shot() -> tuple[Path, str]:
                return host, "/teotl-skills"

            return one_shot

        def in_session() -> tuple[Path, str]:
            # The session's own exchange folder, already mounted at /teotl-io
            import os

            backend = settings.backend()
            if backend is None:
                raise RuntimeError("Docker isn't available")
            session = settings.session(backend, Path.cwd().resolve(), dict(os.environ))
            host = Path(session.io_host) / "skills"
            host.mkdir(parents=True, exist_ok=True)
            return host, "/teotl-io/skills"

        return in_session

    def _where(self) -> dict[str, Any]:
        """Where tools built from True run: through the runner, in workdir."""
        return {"run": self.runner, "cwd": self.workdir} if self.runner is not None else {}

    def _init_snapshots(self, snapshots: Any) -> None:
        """Copy workspace files before tool calls touch them, and add the restore tools."""
        from teotl.primitives.snapshots import Snapshots

        self.snapshots: Snapshots | None = None
        if snapshots is None or snapshots is False:
            return
        if isinstance(snapshots, Snapshots):
            self.snapshots = snapshots
        else:
            from pathlib import Path

            from teotl.core.paths import teotl_home
            from teotl.primitives.guardrails.unattended import resolve_safe_zone

            if self.runner is not None:
                # Folders where commands run, as given (not resolved on this machine)
                roots = (
                    (self._safe_zone_given or ([self.workdir] if self.workdir else []))
                    if snapshots is True
                    else [str(f) for f in snapshots]
                )
                if not roots:
                    raise ValueError("snapshots=True with a runner needs safe_zone or workdir")
                self.snapshots = Snapshots(
                    roots,
                    f"/var/tmp/teotl-snapshots/{ulid.new().str}",
                    run=self.runner,
                    cwd=self.workdir,
                )
            else:
                folders = self._zone_folders if snapshots is True else resolve_safe_zone(snapshots)
                if not folders:
                    raise ValueError("snapshots=True needs a safe zone folder to snapshot")
                store = teotl_home() / "snapshots" / ulid.new().str
                self.snapshots = Snapshots(
                    [str(f) for f in folders], str(store), cwd=str(Path.cwd().resolve())
                )
        if self.snapshots.audit is None and self.guardrails is not None:
            self.snapshots.audit = self._audit_snapshot
        self.snapshots.attach(self)

    def add_finish_check(self, check: Callable) -> None:
        """Run `check(final_text)` when the model gives its final answer.

        If it returns text, the model gets that text as a new message and continues
        instead of finishing; each run does this at most once, so the model's next
        final answer stands. Checks may be sync or async.
        """
        self._finish_checks.append(check)

    def add_run_end_hook(self, hook: Callable) -> None:
        """Run `hook()` when a run ends, however it ends (an answer, an error, a
        timeout that cancels it). Hooks may be sync or async."""
        self._run_end_hooks.append(hook)

    async def _run_end(self) -> None:
        for hook in self._run_end_hooks:
            try:
                done = hook()
                if inspect.isawaitable(done):
                    await done
            except Exception as e:  # cleanup must not hide the run's own result or error
                logger.warning(f"Run end hook failed: {e}")

    async def _run_finish_checks(self, final_text: str) -> str | None:
        notes = []
        for check in self._finish_checks:
            try:
                note = check(final_text)
                if inspect.isawaitable(note):
                    note = await note
            except Exception as e:  # a broken check must not stop the agent finishing
                logger.warning(f"Finish check failed: {e}")
                continue
            if note:
                notes.append(str(note))
        return "\n\n".join(notes) or None

    def _audit_snapshot(self, event: str, path: str, detail: str) -> None:
        from teotl.core.types import Action, ActionType, RiskLevel

        if self.guardrails is not None:
            action = Action(type=ActionType.WRITE, target=path, risk=RiskLevel.LOW)
            self.guardrails.audit.log(action, event, detail)

    def _init_memory(self, memory: Any | None) -> None:
        """Initialize memory system if available."""
        try:
            # Only auto-create memory if explicitly enabled
            # Store whether memory was user-provided
            self._memory_user_provided = memory is not None

            if memory is None:
                # Don't auto-create memory - let user opt-in
                self.memory = None
                logger.debug("Memory system not initialized (opt-in required)")
            else:
                self.memory = memory
                logger.debug("Memory system initialized")
        except Exception as e:
            logger.debug(f"Memory not initialized: {e}")
            self.memory = None
            self._memory_user_provided = False

    def _init_skills(self, skills: list[str] | None) -> None:
        """Initialize skills registry if available."""
        try:
            from teotl.primitives.skills.registry import SkillRegistry

            # Where commands run elsewhere (a runner, a Docker sandbox), a loaded
            # skill's folder is copied there, so its scripts and files can be used
            self.skills = SkillRegistry(skills, run=self.runner)
            if self.skills.registered_count:
                self.skills.stage = self._skill_stage()
            logger.debug(f"Skills initialized: {skills}")

            # Auto-register bash tool for skill execution, and load_skill so the
            # model can pull in a skill's full instructions when it needs them
            self._register_bash_tool()
            if self.skills.registered_count:
                self._register_load_skill_tool()
        except Exception as e:
            logger.debug(f"Skills not initialized: {e}")
            self.skills = None

    def _init_janitor(
        self,
        enable_auto_compact: bool | None,
        compact_every: int,
        max_context_tokens: int | None,
    ) -> None:
        """Initialize context janitor if memory is enabled.

        The janitor automatically manages context size by:
        1. Extracting key decisions from agent responses
        2. Storing decisions as memories (not just logs)
        3. Compacting context when thresholds are reached
        4. Preserving important information while resetting context

        Args:
            enable_auto_compact: Enable automatic compaction (default: True if memory enabled)
            compact_every: Compact every N turns (default: 15)
            max_context_tokens: Max tokens before forced compaction (default: auto-detect from model)
        """
        # Auto-enable if memory is enabled and not explicitly disabled
        if enable_auto_compact is None:
            enable_auto_compact = self.memory is not None

        if not enable_auto_compact:
            self.janitor = None
            logger.debug("Context janitor disabled")
            return

        if not self.memory:
            logger.warning("Context janitor requires memory system - disabling janitor")
            self.janitor = None
            return

        try:
            from teotl.primitives.harness.janitor import ContextJanitor

            # Auto-detect max_context_tokens from model if not specified
            if max_context_tokens is None:
                max_context_tokens = self._detect_context_limit()

            # Create janitor with memory integration
            self.janitor = ContextJanitor(
                agent_id=getattr(self, "agent_id", "agent"),
                workspace_dir=self.session.path.parent if self.session.path else None,
                compact_every=compact_every,
                decision_extractor=None,  # Use default keyword extraction
            )

            # Store config
            self.janitor.max_context_tokens = max_context_tokens
            self.janitor.compact_every = compact_every
            self.janitor._memory = self.memory  # Link to memory system

            logger.info(
                f"Context janitor initialized: compact_every={compact_every}, "
                f"max_tokens={max_context_tokens}"
            )
        except Exception as e:
            logger.debug(f"Janitor not initialized: {e}")
            self.janitor = None

    def _detect_context_limit(self) -> int:
        """Auto-detect context window limit from model name.

        Returns:
            Recommended max context tokens before compaction
        """
        # Prefer the provider's known context window: compact at half of it, capped at
        # 100K tokens (every current Claude, GPT-5.x and Gemini model has 200K+)
        window = getattr(self.provider, "context_window", None)
        if isinstance(window, int) and window > 0:
            return min(window // 2, 100_000)

        model = self.provider.model.lower()

        # Claude models (200K-1M context)
        if model.startswith("claude"):
            # Compact well before the smallest current window (Haiku 4.5, 200K)
            return 100_000

        # GPT-4 Turbo (128K context)
        if "gpt-4-turbo" in model or "gpt-4-1106" in model:
            return 64_000

        # GPT-4 (8K or 32K context)
        if "gpt-4-32k" in model:
            return 16_000
        if "gpt-4" in model:
            return 4_000

        # GPT-3.5 (16K context)
        if "gpt-3.5" in model or "gpt-35" in model:
            return 8_000

        # Default: conservative 10K tokens
        logger.warning(f"Unknown model '{model}' - using default context limit of 10,000 tokens")
        return 10_000

    def _register_bash_tool(self) -> None:
        """Register bash tool for executing skill commands."""
        try:
            from teotl.core.tools.bash import create_bash_tool

            bash_tool = create_bash_tool(self)
            self._bash_tool = bash_tool
            tool_def = bash_tool.get_tool_definition()

            self.register_tool(
                name=tool_def["name"],
                description=tool_def["description"],
                parameters=tool_def["parameters"],
                handler=bash_tool.execute,
            )

            logger.info("Bash tool registered for skill execution")
        except Exception as e:
            logger.warning(f"Failed to register bash tool: {e}")

    def _register_load_skill_tool(self) -> None:
        """Register the load_skill tool (progressive disclosure of skill instructions)."""

        async def load_skill(name: str) -> str:
            try:
                return await self.skills.activate(name)
            except Exception as e:
                available = ", ".join(sorted(self.skills.skills))
                return f"Could not load skill {name!r}: {e}. Available skills: {available}"

        self.register_tool(
            name="load_skill",
            description=(
                "Load the full instructions for one of the available skills listed in the "
                "system prompt. Call this before doing a task that a skill covers."
            ),
            handler=load_skill,
            parameters={
                "type": "object",
                "properties": {"name": {"type": "string", "description": "Skill name"}},
                "required": ["name"],
            },
        )

    # -------------------------------------------------------------------
    # Public API
    # -------------------------------------------------------------------

    async def run(self, message: str, *, ui: UI | None = None) -> Response:
        """
        Execute a single user turn through the agent loop.

        This may result in multiple LLM calls if the agent uses tools.

        Args:
            message: User's input message.
            ui: UI adapter for confirmations and display. Defaults to headless.

        Returns:
            Response with the agent's final text and metadata.
        """
        try:
            return await self._run(message, ui=ui)
        finally:
            await self._run_end()

    async def _run(self, message: str, *, ui: UI | None = None) -> Response:
        ui = ui or _HeadlessUI()
        from teotl.core.tools.os_sandbox import RUN_UNATTENDED

        RUN_UNATTENDED.set(bool(getattr(ui, "unattended", False)))
        await self._ensure_mcp()

        # Emit session start on first message
        if self.session.message_count == 0:
            await self.events.emit("session_start", self.session)

        # Emit turn start
        await self.events.emit("turn_start", {"message": message}, ui=ui)

        # Check for prompt injection if defense is enabled
        if self.enable_injection_defense:
            is_suspicious, reason = detect_injection(message, strict=False)
            if is_suspicious:
                logger.warning(f"Potential prompt injection detected: {reason}")
                # Log the event but don't block - use defenses instead
                await self.events.emit(
                    "injection_detected", {"message": message, "reason": reason}, ui=ui
                )

        # Retrieve relevant memories if memory system is enabled
        memory_context = ""
        if self.memory:
            try:
                memories = await self.memory.recall(message, limit=10)
                if memories:
                    memory_context = self.memory.format_for_context(memories, token_budget=500)
            except Exception as e:
                logger.warning(f"Failed to recall memories: {e}")

        # Load skills the user's message names or triggers, so their instructions
        # are in the system prompt from the first model call
        await self._auto_activate_skills(message)

        # Build context with injection defenses
        system_prompt = self._build_system_prompt(memory_context=memory_context)

        # Apply injection-resistant formatting if enabled
        if self.enable_injection_defense:
            system_prompt, formatted_message = build_injection_resistant_prompt(
                system_prompt, message, delimiter_style="xml"
            )
            # Store the formatted message for context
            self.session.add_user(formatted_message)
        else:
            self.session.add_user(message)

        messages = self.session.get_context_messages()

        # Agent loop — may iterate if tool calls are made
        all_tool_calls: list[ToolCall] = []
        all_tool_results: list[ToolResult] = []
        turns = 0

        if self.guardrails is not None:
            self.guardrails.auto_approved.clear()
        run_input_tokens = 0
        run_cached_tokens = 0
        run_output_tokens = 0
        run_cost = 0.0
        last_call_cost = 0.0
        halted_reason: str | None = None
        finish_checked = False
        cut_offs = 0

        while turns < self.max_turns:
            turns += 1

            # Cost tracking: check the budget before the call, estimating from the
            # previous call's real cost (can_spend raises BudgetExceededError)
            if self.cost_tracker:
                estimated_cost = last_call_cost or 0.01
                if not self.cost_tracker.can_spend(estimated_cost):
                    logger.error("Budget exceeded, halting execution")
                    break

            result = await self.provider.complete(
                system=system_prompt,
                messages=messages,
                tools=self._visible_tools() or None,
            )

            # Cost: price this call from the model catalog and add it to the run totals
            usage = getattr(result, "usage", None) or {}
            cache_read = usage.get("cache_read_input_tokens", 0) or 0
            cache_write = usage.get("cache_creation_input_tokens", 0) or 0
            output_tokens = usage.get("output_tokens", 0) or 0
            # Every input token sent; with caching the API counts cached ones separately
            input_tokens = (usage.get("input_tokens", 0) or 0) + cache_read + cache_write
            # Cached reads cost a tenth of the input price, cache writes a quarter more
            cost = self._call_cost(
                input_tokens - cache_read - cache_write + 0.1 * cache_read + 1.25 * cache_write,
                output_tokens,
            )
            run_cached_tokens += cache_read
            run_input_tokens += input_tokens
            run_output_tokens += output_tokens
            run_cost += cost
            last_call_cost = cost
            self._health["current_turn"] += 1
            if self.cost_tracker:
                self.cost_tracker.record(cost, f"turn_{turns}")

            # Audit logging: Log LLM interaction
            if self.audit_logger:
                self.audit_logger.log_agent_turn(
                    turn=turns,
                    prompt=message if turns == 1 else "continuation",
                    response=result.content,
                    model=self.provider.model,
                    cost=cost,
                    tool_calls=[{"name": tc.name, "args": tc.args} for tc in result.tool_calls]
                    if result.tool_calls
                    else [],
                    success=True,
                )

            if result.truncated:
                # Cut off at the output limit: it isn't a final answer, and a tool
                # call in it may be incomplete, so nothing in it runs
                cut_offs += 1
                if cut_offs > MAX_CUT_OFFS:
                    halted_reason = (
                        f"Stopped: {cut_offs} responses in a row were cut off at the output limit."
                    )
                    break
                logger.warning("Response cut off at the output limit; asking for a shorter one")
                _add_user_text(messages, CUT_OFF_NOTE)
                continue
            cut_offs = 0

            if result.done and self._finish_checks and not finish_checked:
                finish_checked = True
                note = await self._run_finish_checks(result.content or "")
                if note:
                    # Keep the answer in the conversation, then let the model respond
                    answer = list(result.assistant_content or []) or [
                        {"type": "text", "text": result.content or "Done."}
                    ]
                    messages.append({"role": "assistant", "content": answer})
                    messages.append({"role": "user", "content": note})
                    continue

            if result.done:
                # No tool calls — final response (counts as progress)
                self._health["last_progress_turn"] = self._health["current_turn"]
                self.session.add_assistant(result.content)

                # Auto-activate skills mentioned in response
                await self._auto_activate_skills(result.content)
                break

            # Add assistant message with tool use. Prefer the provider's native
            # blocks so thinking blocks are echoed back unchanged.
            if result.assistant_content:
                assistant_content = list(result.assistant_content)
            else:
                assistant_content = []
                if result.content:
                    assistant_content.append({"type": "text", "text": result.content})

                for tool_call in result.tool_calls:
                    assistant_content.append(
                        {
                            "type": "tool_use",
                            "id": tool_call.id,
                            "name": tool_call.name,
                            "input": tool_call.args,
                        }
                    )

            messages.append(
                {
                    "role": "assistant",
                    "content": assistant_content,
                }
            )

            # Process tool calls and collect results
            tool_result_content = []
            for tool_call in result.tool_calls:
                tool_call = self._unwrap_tool_call(tool_call)
                all_tool_calls.append(tool_call)
                tool_result = await self._handle_tool_call(tool_call, ui=ui)
                all_tool_results.append(tool_result)
                self._record_tool_health(tool_result)

                tool_result_content.append(
                    {
                        "type": "tool_result",
                        "tool_use_id": tool_call.id,
                        "content": _result_content(tool_result),
                        "is_error": tool_result.is_error,
                    }
                )

            # Add user message with tool results
            messages.append(
                {
                    "role": "user",
                    "content": tool_result_content,
                }
            )
            _drop_old_images(messages)

            # Auto-activate skills mentioned in assistant response
            await self._auto_activate_skills(result.content)

            # Heartbeat: stop a run that's stuck or failing repeatedly
            halted_reason = await self._run_heartbeat(ui=ui)
            if halted_reason:
                break

        else:
            logger.warning(f"Agent hit max turns ({self.max_turns})")

        # Emit turn end
        await self.events.emit("turn_end", {"message": message, "response": result}, ui=ui)

        # State management: Update persistent state
        if self.state_manager:
            try:
                self.state_manager.save(
                    current_turn=turns,
                    last_response=result.content[:100] if result.content else "",
                    phase="executing",
                )
            except Exception as e:
                logger.warning(f"State update failed: {e}")

        # Extract memories from this turn if memory system is enabled
        # This is lightweight - full extraction happens at session end
        if self.memory:
            await self._extract_turn_memories(message, result.content)

        # Context management: Track decisions and compact if needed
        if self.janitor:
            try:
                # Estimate context size from messages
                # Rough estimate; image data isn't text, so it's left out
                context_snapshot = _IMAGE_DATA.sub("'data': '<image>'", str(messages))

                # Process turn (extracts decisions, stores as memories) - await async method
                await self.janitor.after_turn(result.content, context_snapshot)

                # Check if context should be compacted
                if self.janitor.should_compact():
                    logger.info(
                        f"Context compaction triggered at turn {turns} "
                        f"(~{self.janitor._estimated_tokens} tokens)"
                    )
                    # Compact context (logs decisions to DECISION_LOG.md and stores as memories)
                    self.janitor.compact()

                    # Note: We DON'T clear the session.messages list because:
                    # 1. Session is append-only by design (audit trail)
                    # 2. Next turn will use memory.recall() to retrieve important decisions
                    # 3. Token budget in get_context_messages() limits what goes to LLM
                    # 4. This preserves full history while managing context window

                    # Reset token estimate (next turn starts fresh)
                    self.janitor._estimated_tokens = 2000  # Roughly: system + recent messages

                    logger.info(
                        "Context compaction complete - important decisions stored as memories"
                    )
            except Exception as e:
                logger.warning(f"Context compaction failed: {e}")

        return Response(
            text=halted_reason or result.content,
            tool_calls_made=all_tool_calls,
            tokens_used=run_input_tokens + run_output_tokens,
            cost=run_cost,
            tool_results=all_tool_results,
            input_tokens=run_input_tokens,
            output_tokens=run_output_tokens,
            cached_input_tokens=run_cached_tokens,
            auto_approved=list(self.guardrails.auto_approved) if self.guardrails else [],
        )

    def _call_cost(self, input_tokens: float, output_tokens: int) -> float:
        """USD cost of one model call, from the model catalog (0.0 if unknown)."""
        from teotl.core.models import provider_for
        from teotl.primitives.guardrails.rate_limiter import estimate_cost

        model = getattr(self.provider, "model", "") or ""
        provider = provider_for(model)
        if provider is None:
            if not self._cost_warned:
                logger.warning(f"No pricing for model {model!r}; its cost is reported as $0")
                self._cost_warned = True
            return 0.0
        return estimate_cost(provider, model, input_tokens, output_tokens)

    def _record_tool_health(self, tool_result: ToolResult) -> None:
        """Update heartbeat state: a successful tool call is progress, errors accumulate."""
        if tool_result.is_error:
            self._health["consecutive_errors"] += 1
            self._health["last_error"] = (tool_result.error or "")[:200]
        else:
            self._health["consecutive_errors"] = 0
            self._health["last_progress_turn"] = self._health["current_turn"]

    async def _run_heartbeat(self, *, ui: UI) -> str | None:
        """Run the heartbeat monitor when due. Returns a halt message on critical issues."""
        if not self.heartbeat:
            return None
        try:
            if not self.heartbeat.should_run_heartbeat(self._health["current_turn"]):
                return None
            result = self.heartbeat.heartbeat(state=self._health)
        except Exception as e:
            logger.warning(f"Heartbeat monitoring failed: {e}")
            return None

        critical = []
        for escalation in result.get("escalations", []):
            logger.warning(f"Heartbeat escalation: {escalation.title} - {escalation.message}")
            await self.events.emit("heartbeat_escalation", escalation, ui=ui)
            if escalation.severity == "critical":
                critical.append(escalation)
        if critical:
            reasons = "; ".join(f"{e.title}: {e.message}" for e in critical)
            return f"Stopped by heartbeat monitor ({reasons})"
        return None

    async def _ensure_mcp(self) -> None:
        """Connect to the MCP servers (first run) and register their tools."""
        if self.mcp is None or self.mcp.connected:
            return
        from teotl.primitives.integrations.mcp_bridge import DISCOVER_TOOL, EXECUTE_TOOL

        await self.mcp.connect()
        if self.mcp.mode == "compact":
            definitions = {d.name: d for d in self.mcp.get_tools()}
            handlers = {DISCOVER_TOOL: self.mcp.discover, EXECUTE_TOOL: self.mcp.execute}
            for name, handler in handlers.items():
                d = definitions[name]
                self.register_tool(name, d.description, handler, d.parameters)
        self._sync_mcp()

    def _sync_mcp(self) -> None:
        """Bring guardrails (and, in full mode, the tool list) in line with the bridge."""
        if self.mcp is None:
            return
        if self.guardrails is not None:
            self.mcp.sync_guardrails(self.guardrails)
        else:
            self.mcp.reload_inventory()
        if self.mcp.mode != "full":
            return
        definitions = {d.name: d for d in self.mcp.get_tools()}
        # Drop MCP tools that were removed, or are now held or blocked
        for stale in self._mcp_tool_names - set(definitions):
            self._tools = [t for t in self._tools if t.name != stale]
            self._tool_handlers.pop(stale, None)
        self._mcp_tool_names = set(definitions)
        for name, d in definitions.items():
            tool = self.mcp.tool_for_full_name(name)
            if tool is None:
                continue

            async def call(_server: str = tool.server, _tool: str = tool.name, **args: Any) -> str:
                return await self.mcp.execute(_server, _tool, args)

            self.register_tool(name, d.description, call, d.parameters, risk=tool.risk.value)
            if self.guardrails is not None:
                self.guardrails.set_tool_alias(name, tool.qualified)

    async def _on_mcp_change(self, changes: Any) -> None:
        """A server's tools changed: update guardrails, log it, tell event handlers.

        Handlers on ``mcp_tools_changed`` get the ToolChanges (``.added``,
        ``.changed``, ``.removed``, ``.held``) and can call ``changes.approve(tool)``
        or ``changes.block(tool)`` to set rules for the new tools.
        """
        self._sync_mcp()
        if self.guardrails is not None:
            from teotl.core.types import Action, ActionType, RiskLevel

            risk = self.mcp.tool_risk() if self.mcp else {}
            for kind, names in (
                ("added", changes.added),
                ("changed", changes.changed),
                ("removed", changes.removed),
            ):
                for name in names:
                    target = f"{changes.server}.{name}"
                    self.guardrails.audit.log(
                        Action(
                            type=ActionType.EXECUTE,
                            target=target,
                            risk=risk.get(target, RiskLevel.HIGH),
                            details={"mcp_tool_change": kind, "held": name in changes.held},
                        ),
                        f"mcp_tool_{kind}",
                        changes.summary(),
                    )
        await self.events.emit("mcp_tools_changed", changes)
        self._sync_mcp()  # handlers may have approved or blocked tools

    async def close(self) -> None:
        """Release what the agent holds open: MCP server connections and its sandbox
        session.

        A named Docker session keeps running until it's idle; `teotl sandbox stop`
        stops it sooner.
        """
        try:
            if self.mcp is not None:
                await self.mcp.close()
        finally:
            await self.os_sandbox.close()

    async def __aenter__(self) -> Agent:
        return self

    async def __aexit__(self, *exc: Any) -> None:
        await self.close()

    def add_mcp_servers(
        self,
        servers: Any,
        *,
        mode: str = "compact",
        review: str = "changes",
        transport: Any = None,
    ) -> None:
        """Give this agent tools from MCP servers (what ``Agent(mcp_servers=...)`` does).

        For agents created by something else, such as a ``PlannerWorkerHarness`` worker. Call it before
        the agent's first run; the servers connect on that run. ``transport`` is passed to ``MCPBridge``.
        """
        if self.mcp is not None:
            raise ValueError("this agent already has MCP servers; pass them all at once")
        from teotl.primitives.integrations.mcp_bridge import HOST_NOTE, HOST_NOTE_DOCKER, MCPBridge

        self.mcp = MCPBridge(servers, mode=mode, review=review, transport=transport)
        self.mcp.on_change.append(self._on_mcp_change)
        # Local servers run here; say so when the agent's commands run somewhere else
        if self.runner is not None:
            self.mcp.host_note = HOST_NOTE
        elif self.os_sandbox.mode == "docker":
            self.mcp.host_note = HOST_NOTE_DOCKER
        if self.guardrails is not None:
            self.mcp.session_approved = self.guardrails.session_approved
            if self.mcp.host_note:
                self.guardrails.mcp_on_host = set(self.mcp.local_servers())

    def register_tool(
        self,
        name: str,
        description: str,
        handler: Callable,
        parameters: dict[str, Any] | None = None,
        *,
        risk: str = "low",
    ) -> None:
        """Register a tool the agent can use.

        Args:
            name: Tool name (letters, digits, `_` or `-`; at most 64 characters).
            description: What the tool does; the model reads this to decide when to call it.
            handler: Function called with the tool's arguments as keyword arguments.
                May be a regular function or an async function. Its return value is
                converted to a string and sent back to the model.
            parameters: JSON Schema for the arguments.
            risk: How guardrails treat calls to this tool: "low" (default), "medium",
                "high", or "critical". Under the `standard` policy, low runs without
                asking, medium and high ask for confirmation, and critical is blocked.

        Registering a name that already exists replaces the earlier tool.
        """
        if not _TOOL_NAME_RE.match(name):
            raise ValueError(f"Invalid tool name {name!r}: use 1-64 letters, digits, '_' or '-'")
        if risk not in _TOOL_RISKS:
            raise ValueError(f"Invalid risk {risk!r}: use one of {', '.join(_TOOL_RISKS)}")

        self._tools = [t for t in self._tools if t.name != name]
        self._tools.append(
            ToolDefinition(
                name=name,
                description=description,
                parameters=parameters or {"type": "object", "properties": {}},
            )
        )
        self._tool_handlers[name] = handler
        if self.guardrails is not None:
            self.guardrails.set_tool_risk(name, risk)

    def _hidden_tools(self) -> dict[str, ToolDefinition]:
        """Registered tools offered through more_tools / use_tool."""
        return {t.name: t for t in self._tools if t.name in self.compact_tools}

    def _visible_tools(self) -> list[ToolDefinition]:
        """The tool definitions sent to the model."""
        hidden = self._hidden_tools()
        if not hidden:
            return list(self._tools)
        from teotl.core.tools import compact as _compact

        shown = [t for t in self._tools if t.name not in hidden]
        return shown + _compact.definitions(list(hidden.values()))

    def _unwrap_tool_call(self, tool_call: ToolCall) -> ToolCall:
        """A use_tool call as the real tool's call (unchanged if it isn't one, or is invalid)."""
        if not self.compact_tools or tool_call.name != "use_tool":
            return tool_call
        from teotl.core.tools import compact as _compact

        real = _compact.unwrap(tool_call, self._hidden_tools())
        return real if isinstance(real, ToolCall) else tool_call

    def register_command(self, name: str, handler: Callable) -> None:
        """Register a slash command (e.g., /undo, /memory)."""
        self._commands[name] = handler

    def register_extension(self, extension: Extension) -> None:
        """Activate an extension on this agent."""
        extension.activate(self)
        logger.info(f"Extension activated: {extension.name} v{extension.version}")

    async def activate_skill(self, skill_name: str) -> str:
        """
        Manually activate a skill by name.

        Args:
            skill_name: Name of the skill to activate

        Returns:
            The full skill instructions loaded into context

        Raises:
            ValueError: If skills system is not initialized
            SkillNotFound: If skill_name is not registered
        """
        if not self.skills:
            raise ValueError("Skills system not initialized")

        instructions = await self.skills.activate(skill_name)
        logger.info(f"Manually activated skill: {skill_name}")
        return instructions

    def deactivate_skill(self, skill_name: str) -> None:
        """
        Manually deactivate a skill by name.

        Args:
            skill_name: Name of the skill to deactivate
        """
        if not self.skills:
            return

        self.skills.deactivate(skill_name)
        logger.info(f"Manually deactivated skill: {skill_name}")

    def list_skills(self) -> dict[str, str]:
        """
        List all registered skills with their descriptions.

        Returns:
            Dict mapping skill names to descriptions
        """
        if not self.skills:
            return {}

        return {name: meta.description for name, meta in self.skills.skills.items()}

    def list_active_skills(self) -> list[str]:
        """
        List all currently active skills.

        Returns:
            List of active skill names
        """
        if not self.skills:
            return []

        return list(self.skills.active.keys())

    async def remember(
        self,
        content: str,
        *,
        importance: int = 5,
        tags: list[str] | None = None,
        ttl_days: int | None = None,
    ) -> str:
        """
        Manually store a memory.

        Args:
            content: The content to remember
            importance: Importance rating 1-10 (default: 5)
            tags: Optional list of tags for categorization
            ttl_days: Time-to-live in days (None = use importance-based default)

        Returns:
            Memory ID

        Raises:
            ValueError: If memory system is not initialized
        """
        if not self.memory:
            raise ValueError("Memory system not initialized")

        from teotl.core.types import MemoryMeta

        memory_id = await self.memory.remember(
            content,
            MemoryMeta(
                source="manual",
                importance=importance,
                tags=tags or [],
                session_id=self.session.id if hasattr(self.session, "id") else None,
            ),
            ttl_days=ttl_days,
        )
        logger.info(f"Manually stored memory: {content[:50]}...")
        return memory_id

    async def recall(self, query: str, *, limit: int = 10) -> list:
        """
        Manually retrieve memories.

        Args:
            query: Search query
            limit: Maximum number of memories to return

        Returns:
            List of Memory objects

        Raises:
            ValueError: If memory system is not initialized
        """
        if not self.memory:
            raise ValueError("Memory system not initialized")

        memories = await self.memory.recall(query, limit=limit)
        logger.info(f"Retrieved {len(memories)} memories for query: {query}")
        return memories

    async def forget(self, memory_id: str) -> bool:
        """
        Delete a specific memory.

        Args:
            memory_id: ID of the memory to delete

        Returns:
            True if deleted, False if not found

        Raises:
            ValueError: If memory system is not initialized
        """
        if not self.memory:
            raise ValueError("Memory system not initialized")

        deleted = await self.memory.forget(memory_id)
        if deleted:
            logger.info(f"Deleted memory: {memory_id}")
        return deleted

    async def list_memories(self, *, limit: int = 100, offset: int = 0) -> list:
        """
        List all memories with pagination.

        Args:
            limit: Maximum number of memories to return
            offset: Number of memories to skip

        Returns:
            List of Memory objects

        Raises:
            ValueError: If memory system is not initialized
        """
        if not self.memory:
            raise ValueError("Memory system not initialized")

        return await self.memory.list_all(limit=limit, offset=offset)

    # -------------------------------------------------------------------
    # Internal
    # -------------------------------------------------------------------

    def _build_system_prompt(self, *, memory_context: str = "") -> str:
        """Assemble the full system prompt.

        Includes:
        1. Base instructions (who the agent is, what it does)
        2. Workspace context (where it is, what it's working on)
        3. State context (what phase, what progress)
        4. Skill descriptions (what tools are available)
        5. Memory context (what it remembers from previous turns)
        """
        parts: list[str] = []

        # Base instructions (identity and capabilities)
        instructions = self.instructions
        if callable(instructions):
            instructions = instructions()
        if instructions:
            parts.append(instructions)

        # Workspace and state context (mission, phase, progress)
        # This is CRITICAL after compaction - agent needs to know where it is!
        workspace_context = self._build_workspace_context()
        if workspace_context:
            parts.append(workspace_context)

        snapshots = getattr(self, "snapshots", None)
        if snapshots is not None:
            parts.append(snapshots.instructions())

        # Skill descriptions (always in context, ~50 tokens each)
        if self.skills:
            descriptions = self.skills.get_descriptions()
            if descriptions:
                parts.append(descriptions)

            # Active skill instructions (loaded on-demand, ~500-2000 tokens each)
            active_instructions = self.skills.get_active_instructions()
            if active_instructions:
                parts.append("## Active Skills\n\n" + active_instructions)

        # Memory context (relevant memories, budget-aware)
        if memory_context:
            parts.append("## Relevant Context from Memory\n\n" + memory_context)

        return "\n\n".join(parts)

    def _build_workspace_context(self) -> str:
        """Build workspace and state context for system prompt.

        This provides critical situational awareness, especially after compaction.

        Returns:
            Formatted workspace context string
        """
        context_parts: list[str] = []

        # State manager provides execution state
        if self.state_manager:
            try:
                state = self.state_manager.load()

                context_parts.append("## Current Execution Context")
                context_parts.append("")

                # Phase information
                if state.get("phase"):
                    context_parts.append(f"**Phase:** {state.get('phase')}")

                # Step/turn information
                if state.get("current_step"):
                    context_parts.append(f"**Current Step:** {state.get('current_step')}")
                if state.get("current_turn"):
                    context_parts.append(f"**Turn:** {state.get('current_turn')}")

                # Progress information
                if state.get("last_progress_turn"):
                    context_parts.append(
                        f"**Last Progress:** Turn {state.get('last_progress_turn')}"
                    )

                # Error/health information
                if state.get("consecutive_errors", 0) > 0:
                    context_parts.append(
                        f"**⚠️ Consecutive Errors:** {state.get('consecutive_errors')}"
                    )
                    if state.get("last_error"):
                        context_parts.append(f"**Last Error:** {state.get('last_error')}")

                # Halt status
                if state.get("halted"):
                    context_parts.append(
                        f"**⚠️ HALTED:** {state.get('halt_reason', 'Unknown reason')}"
                    )

                context_parts.append("")

            except Exception as e:
                logger.debug(f"Could not load state for context: {e}")

        # Janitor provides decision log context (high-level summary)
        if self.janitor:
            try:
                # Read recent decisions from decision log
                if self.janitor.decision_log_path.exists():
                    log_content = self.janitor.decision_log_path.read_text()

                    # Extract last 5 decisions for context
                    import re

                    decisions = re.findall(r"\*\*Turn \d+\*\*[^:]*: (.+)", log_content)

                    if decisions:
                        context_parts.append("## Recent Decisions (from Decision Log)")
                        context_parts.append("")

                        # Show last 5 decisions for quick context
                        for decision in decisions[-5:]:
                            context_parts.append(f"- {decision}")

                        context_parts.append("")

            except Exception as e:
                logger.debug(f"Could not load decision log for context: {e}")

        if not context_parts:
            return ""

        return "\n".join(context_parts)

    async def _extract_turn_memories(self, user_message: str, assistant_response: str) -> None:
        """
        Extract memorable facts from turn using lightweight pattern matching.

        Looks for explicit memory patterns like:
        - "Remember that..."
        - "My name is..."
        - "I prefer..."
        - "Note that..."

        Full LLM-based extraction happens at session end for better accuracy.
        """
        import re

        from teotl.core.types import MemoryMeta

        # Pattern definitions: (pattern, store_full_match)
        # If store_full_match=True, store entire matched statement (for short extracts like names)
        # If store_full_match=False, store only the captured group
        patterns = [
            (r"(?i)remember (?:that )?(.+?)(?:[.!?]|$)", False),
            (
                r"(?i)((?:my|the|our) name is [A-Z][a-z]+(?:\s+[A-Z][a-z]+)*)(?:[.!?]|$)",
                True,
            ),  # "My name is Alice"
            (r"(?i)(i (?:prefer|like|want|need|use) .+?)(?:[.!?]|$)", True),  # "I prefer dark mode"
            (r"(?i)note (?:that )?(.+?)(?:[.!?]|$)", False),
            (r"(?i)(?:please )?keep in mind (?:that )?(.+?)(?:[.!?]|$)", False),
        ]

        # Check user message for explicit memory requests
        for pattern, store_full in patterns:
            matches = re.finditer(pattern, user_message)
            for match in matches:
                content = match.group(1).strip()

                # For patterns where we store the full match (like "My name is Alice"),
                # use the entire captured statement even if short
                if store_full or (len(content) > 10 and len(content) < 500):
                    try:
                        await self.memory.remember(
                            content,
                            MemoryMeta(
                                source="explicit",
                                importance=8,  # User explicitly asked to remember
                                session_id=self.session.id if hasattr(self.session, "id") else None,
                            ),
                        )
                        logger.info(f"Stored explicit memory: {content[:50]}...")
                    except Exception as e:
                        logger.warning(f"Failed to store memory: {e}")

    async def _auto_activate_skills(self, content: str) -> None:
        """
        Automatically activate skills mentioned in the LLM's response.

        Scans the response for skill names and trigger keywords. If a skill
        is mentioned but not yet active, loads its full instructions for the
        next turn.
        """
        if not self.skills:
            return

        content_lower = content.lower()

        # Check all registered skills
        for skill_name, skill_meta in self.skills.skills.items():
            # Skip if already active
            if self.skills.is_active(skill_name):
                continue

            # Check if skill name or any trigger appears in response
            should_activate = False

            # Check skill name
            if skill_name.lower() in content_lower:
                should_activate = True

            # Check triggers
            for trigger in skill_meta.triggers:
                if trigger.lower() in content_lower:
                    should_activate = True
                    break

            # Activate skill if matched
            if should_activate:
                try:
                    await self.skills.activate(skill_name)
                    logger.info(f"Auto-activated skill: {skill_name}")
                except Exception as e:
                    logger.warning(f"Failed to auto-activate skill {skill_name}: {e}")

    async def _handle_tool_call(self, tool_call: ToolCall, *, ui: UI) -> ToolResult:
        """Process a single tool call through the event system."""
        # use_tool(name, args) becomes a call of the real tool, so guardrails,
        # snapshots and audit judge the tool that actually runs
        tool_call = self._unwrap_tool_call(tool_call)
        if tool_call.name == "use_tool" and self.compact_tools:
            from teotl.core.tools import compact as _compact

            problem = _compact.unwrap(tool_call, self._hidden_tools())
            return ToolResult(call_id=tool_call.id, error=str(problem), is_error=True)

        # 1. Emit tool_call event (guardrails hook here)
        event_result = await self.events.emit("tool_call", tool_call, ui=ui)

        if event_result.blocked:
            return ToolResult(
                call_id=tool_call.id,
                error=f"Blocked: {event_result.reason}",
                is_error=True,
            )

        # 2. Execute the tool
        handler = self._tool_handlers.get(tool_call.name)
        if handler is None:
            return ToolResult(
                call_id=tool_call.id,
                error=f"Unknown tool: {tool_call.name}",
                is_error=True,
            )

        try:
            output = handler(**tool_call.args)
            if inspect.isawaitable(output):
                output = await output
            if isinstance(output, ToolErrorOutput):
                result = ToolResult(call_id=tool_call.id, error=str(output), is_error=True)
            elif isinstance(output, ToolOutput):
                result = ToolResult(
                    call_id=tool_call.id, output=output.text, images=list(output.images)
                )
            else:
                result = ToolResult(call_id=tool_call.id, output=str(output))
        except Exception as e:
            logger.error(f"Tool {tool_call.name} failed: {e}")
            result = ToolResult(
                call_id=tool_call.id,
                error=str(e),
                is_error=True,
            )

        # 3. Emit tool_result event (output filtering hook)
        post_event = await self.events.emit("tool_result", result, ui=ui)
        if post_event.blocked:
            # A filter withheld the output, or crashed (fail closed): never pass it on unfiltered
            return ToolResult(
                call_id=tool_call.id,
                error=f"Output withheld: {post_event.reason}",
                is_error=True,
            )
        if post_event.data is not None:
            result = post_event.data

        return result
