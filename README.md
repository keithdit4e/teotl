# Teotl

**Run AI agents with a shell and your files, and limit the damage when they get it wrong.**

[![PyPI](https://img.shields.io/pypi/v/teotl)](https://pypi.org/project/teotl/)
[![Python](https://img.shields.io/pypi/pyversions/teotl)](https://pypi.org/project/teotl/)
[![CI](https://github.com/keithdit4e/teotl/actions/workflows/ci.yml/badge.svg)](https://github.com/keithdit4e/teotl/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue)](LICENSE)

Teotl is a Python agent framework for work you can't watch every second of. The safety rules are ordinary code, outside the model, so a prompt can't talk its way past them:

- **Before a command runs**, Teotl parses it and judges everything it would do. `rm -rf ~` is blocked whether it's alone, on the second line of a script, or inside `bash -c`. [How well this works, and what it misses](benchmarks/shell_safety/).
- **While it runs**, an OS sandbox can keep it inside the project folder, off the network and away from your keys.
- **After it runs**, snapshots let the agent put files back, a finish report shows what really changed, and the audit log records every decision.
- **When no one is there to ask**, anything that needs approval is refused unless it stays inside the project folder.

It works with Claude, OpenAI, Gemini and local models. To use only the checks, with **Claude Code** or an agent of your own, see [Use the guardrails elsewhere](#use-the-guardrails-elsewhere).

> **Status:** alpha. APIs may change between minor versions.

### See it stop a misbehaving agent

```bash
pip install teotl && teotl demo
```

Runs offline in a few seconds, with no API key needed:

![teotl demo: an unattended agent's `rm -rf ~` and `curl | sh` are blocked, a prompt-injected agent can't read ~/.ssh or email it out, and a retry loop is stopped by the heartbeat](docs/assets/demo.svg)

The demo plays back a scripted model so it's identical every time. The guardrails, confirmation prompts, heartbeat and cost tracking are Teotl's real code, and its shell and email tools are stand-ins that never execute anything.

## Features

- **Guardrails**: `minimal` / `standard` / `strict` policies, shell command analysis, prompt-injection checks, rate and cost limits
- **Planner-worker harness**: plan once with a capable model, execute many steps with a cheap one
- **Multi-provider**: Anthropic Claude, OpenAI, Google Gemini, Ollama (local), or LiteLLM
- **Your own tools and skills**: register Python functions as tools (with per-tool risk levels) and add `SKILL.md` skills with scripts; skills load on demand to keep prompts small
- **Memory**: optional local vector memory with automatic context compaction
- **Snapshots**: workspace files are copied before tool calls touch them, and the agent can restore them itself
- **Harness artifacts**: `PLAN.md`, `PROGRESS.md`, state checkpoints, cost tracking, append-only audit log
- **Credentials**: OS keyring, encrypted file, or AWS Secrets Manager storage
- **CLI and dashboard**: interactive chat, onboarding wizard, and a web dashboard for monitoring agents

## Installation

```bash
pip install "teotl[anthropic]"
```

Pick the extras you need:

| Extra | Adds |
|-------|------|
| `anthropic` | Claude models |
| `openai` | OpenAI models |
| `google` | Gemini models |
| `ollama` | Local models via Ollama |
| `litellm` | Any provider via LiteLLM |
| `memory` | Vector memory (sentence-transformers, sqlite-vec) |
| `security` | OS keyring and encrypted credential storage |
| `web` | Web dashboard |
| `aws` | AWS Secrets Manager credential backend |
| `mcp` | Tools from MCP servers |
| `all` | Everything above |

Requires Python 3.11 or newer.

## Quick start

Set an API key:

```bash
export ANTHROPIC_API_KEY="sk-ant-..."
```

### A single agent

```python
import asyncio

from teotl import Agent
from teotl.core.provider import AnthropicProvider


async def main():
    agent = Agent(
        provider=AnthropicProvider(model="claude-sonnet-5-5"),
        instructions="You are a careful code reviewer.",
        skills=["filesystem", "git"],
        policy="standard",  # or "strict" / "minimal"
    )
    response = await agent.run("Summarize the last 5 commits in this repo.")
    print(response.text)
    print(f"Cost: ${response.cost:.4f}")


asyncio.run(main())
```

### Planner-worker

```python
import asyncio
from pathlib import Path

from teotl.core.provider import AnthropicProvider
from teotl.primitives.harness import PlannerWorkerHarness


async def main():
    harness = PlannerWorkerHarness(
        agent_id="code-quality",
        planner_provider=AnthropicProvider(model="claude-sonnet-5-5"),        # plans once
        worker_provider=AnthropicProvider(model="claude-haiku-4-5"),  # executes each step
        workspace_dir=Path(".teotl/code-quality"),
        worker_skills=["filesystem", "git"],
    )

    plan = await harness.plan(goals="Add type hints and docstrings to public functions in src/.")
    print(f"Plan has {plan.total_steps} steps (see PLAN.md)")

    while not harness.is_complete():
        result = await harness.execute_next_step()
        print(f"Step {result.step.number}: {'ok' if result.success else result.error}")


asyncio.run(main())
```

The harness writes `PLAN.md` and `PROGRESS.md` into the workspace, so you can read, edit, or resume a plan at any point. Plans use as few steps as the goal needs (at most `max_plan_steps`, default 8). A step is marked done only on evidence: the worker reports `STEP_STATUS: DONE`, it actually used tools, none were blocked or failed, and the target file exists. Failed steps are retried with feedback, then marked skipped.

### Other providers

```python
from teotl.core.provider import GeminiProvider, OllamaProvider, OpenAIProvider

OpenAIProvider(model="gpt-5.6-terra")        # OPENAI_API_KEY
GeminiProvider(model="gemini-3.8-flash")     # GOOGLE_API_KEY or GEMINI_API_KEY
OllamaProvider(model="llama3.1")             # local, no key
```

You can mix providers, for example a Claude planner with a local Ollama worker. For a cheap worker, use `claude-haiku-4-5`, `gpt-5.6-luna` or `gemini-3.5-flash-lite`.

## Command line

```bash
teotl --help
teotl onboard      # interactive setup wizard: provider, skills, policy, planner-worker config
teotl chat         # interactive chat with an agent
teotl security     # manage credentials and security settings
```

## Guardrails

Every tool call is classified and checked against a policy **before** it executes. This happens outside the model's context, so a prompt can't talk its way past it.

- `strict`: read-only by default; writes and shell commands need approval
- `standard`: common development actions allowed; destructive or sensitive actions need approval
- `minimal`: for trusted sandboxes

Built-in protections include:
- **Bash command analysis.** Teotl reads the shell's grammar and judges every command a line would run: chained, on later lines, inside `$( )`, loops and functions, behind `env` or `timeout`, or handed to another shell. Under `standard` and `strict`, critical commands are always blocked: deleting `/`, your home folder or a system folder (`rm -rf ~`), running a downloaded script (`curl … | sh`), uploading secrets (`curl -F f=@~/.ssh/…`), writing to a disk device, and fork bombs. The [shell safety test](benchmarks/shell_safety/) shows what's caught, what isn't, and how often ordinary commands are interrupted. Running code the guardrails can't see into (`python -c`, scripts, `make`, `npm run`) and deletes hidden in `find -delete` or `xargs rm` ask first.
- **Sensitive paths:** reading `~/.ssh`, `~/.aws` and Teotl's own credentials is blocked.
- **Prompt-injection checks** on instructions and incoming messages.
- **Per-agent rate and cost limits,** and a heartbeat that stops runaway loops.
- **Fewer repeated questions:** a command or tool call you've approved three times in a session runs without asking again (that exact command, or that tool with those exact arguments).

**When no one is watching** (headless runs, the planner-worker harness, the daemon), "ask first" actions are handled by the agent's `unattended` setting:
- **`safe_zone` (the default):** file changes inside the agent's project folder are allowed, and anything else that would need confirmation is refused.
- **`refuse`:** everything that would need confirmation is refused.
- **`approve`:** everything runs without asking. It warns loudly, and isn't recommended outside a sandbox.

**An OS sandbox** is the second layer for code the guardrails can't see into. On macOS (`sandbox-exec`) and Linux (bubblewrap), unattended shell commands can only write inside the safe zone, can't read `~/.ssh` and other secrets, have no network, and don't get your API keys. Use `sandbox="on"` to sandbox every run and fail closed, or `sandbox="docker"` for a throwaway container. A **session** (`sandbox_session="agent"`, or a name for a Docker session that keeps its installs across days and can be stopped and restarted with `teotl sandbox`) keeps one sandboxed shell running between commands. See [OS sandbox](docs/GUARDRAILS.md#os-sandbox).

**Snapshots** (`snapshots=True`, off by default) cover what guardrails can't judge: a command that looks harmless but changes data, such as opening a SQLite database, which folds its WAL file into it. Before the first tool call Teotl copies the safe zone folders, and before any call that names a file there (reads included), it copies that file with its companions (`x.db-wal`, `-shm`, `-journal`). The agent gets `list_snapshots` and `restore_snapshot` tools and is told the copies exist, so it can undo its own mistake. Copies go to `~/.teotl/snapshots`, or wherever you point a `Snapshots` object, which can also run the copies inside a container or on a remote host.

A **finish report** (`finish_report=True`, with snapshots) hands the model facts instead of asking it to "check your work": when it says it's done, it sees the real diff against the start of the run and any credentials left in the workspace, once, and can fix what it missed. An **`edit_file` tool** (`edit_tool=True`) changes only the exact text it's given, so an edit can't spill over the way a `sed` or script rewrite can.

**Background jobs** (`jobs=True`) give the agent `start_job`, `job_status`, `wait_job` and `stop_job` for builds, training runs and servers, instead of blocking on `sleep 240; tail log`. `start_job` is judged by the guardrails exactly like the same command run with `bash`. The harness enforces the limits: how many jobs run at once, how long each may run, jobs still running are listed when the agent says it's done, and every job is stopped when the run ends, even after an error or a timeout.

**Terminal sessions** (`terminals=True`) give the agent `terminal_open`, `terminal_send`, `terminal_read` and `terminal_close` for programs that stay open: a REPL, a database shell, an SSH session, a VM console, an installer that asks questions. Every line typed is judged by the guardrails like a `bash` command, even when it runs on another machine, and the audit log names the session. A line can't be typed in pieces to get past that. Passwords aren't typed by default: `terminal_send` refuses at a password prompt. With `Terminals(allow_passwords=True)` a `terminal_password` tool types one from a file or an environment variable, so the password never appears in the conversation or the audit log, and it asks first unless your rules allow it. Sessions are limited and closed when the run ends. They use tmux where it exists, otherwise python3 or util-linux `script`.

**`view_image`** (`view_image=True`) lets the model look at an image file: a chart it drew, a screenshot, a scanned page, or a frame of a video (`frame_at`, with ffmpeg). It's a read, judged like `read_file`. PNG, JPEG, GIF and WebP are sent as they are; other formats, and images over the size limits, are converted with ffmpeg or ImageMagick where the environment has one, or refused with the reason. Nothing is installed. Only the newest 3 images stay in the conversation, since each is sent again with every request. Tool results can carry images for every provider: Anthropic takes them in the tool result, OpenAI and Ollama get them in a message right after it, and Gemini gets them in the same turn. Your own tools can return images too, with `ToolOutput(text, images=[Image(...)])`.

**A Python session** (`python_session=True`) adds a `python` tool whose code runs in one Python process that stays open for the run, like a notebook: variables, imports, functions and loaded data persist between calls, and the value of the last line is shown. It uses the environment's own Python, so the task's libraries are there. The code is judged exactly as `python3 -c '<code>'` would be with bash (high risk, so it asks first unless your rules allow it). Each call has a time limit (default 120 s, at most 600); a call past it is interrupted and the variables are kept, and if the code won't stop, the session is ended and the result says so. Output is capped, and the session, with everything it started, is closed when the run ends. `python_reset` starts over.

**Slow commands move to the background** (`background_after=60`). Every bash command runs as a job; if it's still running after 60 seconds, the agent gets its output so far and the job's name instead of waiting, and checks it later with `wait_job`. A rule in the harness, not a tip in the prompt: models tend to block on `sleep 240` even when they have job tools. Turns jobs on; needs `runner=` or `sandbox="off"`, because jobs don't run in the OS sandbox.

**Fewer tokens for extra tools** (`compact_tools=True`). Every tool definition is sent on every model call; with all the features above on, that's about 2,500 extra tokens a call. With `compact_tools=True` the model gets `more_tools`, whose description lists those tools one line each (call it with a name for that tool's arguments), and `use_tool` to run one. Guardrails and snapshots see the real tool that runs. The tool list doesn't change during a run, so prompt caching keeps working. The trade-off: the model has to choose to look a tool up.

**Commands somewhere else.** `Agent(runner=..., workdir=...)` runs the agent's commands in a container, a VM or on another host instead of this machine. `runner` is an async function that takes a shell command and returns `(exit code, output)`, and `workdir` is the folder commands start in there. bash, the tools above, snapshots and skills then all work there (the OS sandbox doesn't apply; the guardrails still judge every command). A tool you build yourself with `run=` keeps it.

Per-agent `rules` can allow specific commands or tools (for example `git push origin main`). See [Unattended runs](docs/GUARDRAILS.md#unattended-runs).

See [docs/GUARDRAILS.md](docs/GUARDRAILS.md).

### Use the guardrails elsewhere

The same checks work without a Teotl agent. Nothing is run; you get a verdict.

```python
from teotl.guard import Guard

verdict = Guard().check_command("ls; rm -rf ~")
verdict.decision  # "allow", "ask" or "block"
verdict.reason    # what to tell the model or the person
```

`teotl guard check "git reset --hard"` does it from a shell (exit code 0 allow, 1 ask, 2 block).

**Claude Code:** add this hook to `.claude/settings.json` (it needs `teotl` on your `PATH`, for example from `pipx install teotl`):

```json
{
  "hooks": {
    "PreToolUse": [
      {
        "matcher": "Bash|Monitor|Read|Write|Edit|NotebookEdit",
        "hooks": [
          {"type": "command", "command": "teotl guard claude-code", "timeout": 30, "onFailure": "block"}
        ]
      }
    ]
  }
}
```

It blocks critical commands and denied paths such as `~/.ssh`, and asks you about high-risk commands (`--ask medium` asks about more, `--ask never` only blocks). It never approves anything, so your own Claude Code permissions still apply. `"onFailure": "block"` matters: otherwise Claude Code lets a call through when a hook can't start or times out. It needs Claude Code 2.1.295 or later.

**FreeHand:** add this to `~/.freehand/config.json`:

```json
{"hooks": {"pre_bash": [{"command": "teotl guard freehand", "timeout_s": 10}]}}
```

FreeHand never asks before running a command, so nothing can wait for your approval: the hook refuses what Teotl blocks (`--block high` also refuses high-risk commands, `--block medium` more), and the model is told why. FreeHand refuses a command if the hook fails or times out. Deleting inside the project folder and the temporary folders (`/tmp`, `$TMPDIR`) isn't blocked, though deleting one of those folders itself, or everything in it, is. Add folders with `--workspace PATH`, or leave out the temporary folders with `--no-temp`. To protect the project folder too, use a container, as [FreeHand recommends](https://github.com/microsoft/FreeHand/blob/main/docs/container.md).

## Your own skills and tools

Teotl is built to be extended. Add **tools** (Python functions the model can call) and **skills** (instructions, plus optional scripts, that teach the model how to do a task). They work with every provider: Claude, OpenAI, Gemini, and Ollama (with a model that supports tool calling).

### Tools

```python
def lookup_order(order_id: str) -> str:
    return f"Order {order_id}: shipped"  # call your database or API here

agent.register_tool(
    name="lookup_order",
    description="Look up an order's status by ID",
    handler=lookup_order,  # a regular or async function
    parameters={
        "type": "object",
        "properties": {"order_id": {"type": "string"}},
        "required": ["order_id"],
    },
    risk="low",  # "medium" or "high" asks for confirmation under the standard policy
)
```

Declare `risk="medium"` or higher for anything that changes data or contacts people, so guardrails ask before it runs.

### Skills

A skill is a folder with a `SKILL.md` file (YAML frontmatter plus instructions), and optionally scripts or reference files:

```
~/.teotl/skills/invoice-report/
├── SKILL.md
└── scripts/report.py
```

```markdown
---
name: invoice-report
description: Summarize unpaid invoices
triggers: [unpaid invoices]
---
Run `python scripts/report.py` from the skill directory, then summarize the output.
```

```python
agent = Agent(provider=provider, skills=["invoice-report", "filesystem"])
```

Only each skill's one-line description is in the prompt until it's needed. The skill's full instructions (with its directory path) are loaded when your message names it or matches a trigger, or when the model calls the built-in `load_skill` tool.

When the agent's commands run somewhere else, a loaded skill's folder is copied there first, so its scripts and files can be used: through a `runner` (to `/tmp/teotl-skills-...`), or with `sandbox="docker"` (read-only at `/teotl-skills`, or into a sandbox session's `/teotl-io/skills`). A skill over 500 files or 5 MB isn't copied, and its instructions say so.

Teotl looks for skills in:

1. the skills bundled with the package (`filesystem`, `git`, `github`, `web`, `claude_code`, `spec_kit`)
2. `~/.teotl/skills/` (move the data directory with `TEOTL_HOME`)
3. any directories listed in `TEOTL_SKILLS_PATH` (colon-separated)

See [docs/CUSTOM_SKILLS_QUICKSTART.md](docs/CUSTOM_SKILLS_QUICKSTART.md) and [docs/SKILLS_GUIDE.md](docs/SKILLS_GUIDE.md).

### MCP servers

Use tools from any MCP server (`pip install "teotl[mcp]"`). The `mcp_servers` setting takes the same shape as Claude Desktop's `mcpServers`, so you can paste yours in:

```python
agent = Agent(
    provider=provider,
    mcp_servers={
        "github": {"command": "npx", "args": ["-y", "@modelcontextprotocol/server-github"],
                   "env": {"GITHUB_PERSONAL_ACCESS_TOKEN": token}},
        "docs": {"url": "https://example.com/mcp"},
    },
)
```

- **Small prompts.** By default (`mcp_mode="compact"`) the model gets two tools, `mcp_discover` and `mcp_execute`, instead of every tool's schema. It looks up a tool's arguments only when it needs them. Use `mcp_mode="full"` to register each MCP tool directly.
- **Guardrails see the real tool.** Each call is checked as `server.tool`, not as a generic "call a tool":
  - Risk comes from the server's annotations: read-only tools are low risk; tools marked non-destructive are medium; anything else is high and asks first.
  - Override the risk per server with `"risk": {"delete_*": "critical"}`.
  - Rules can name MCP tools: `rules={"tools": {"github.create_issue": "allow", "github.delete_*": "block"}}`.
- **New and changed tools are held.** Teotl records each server's tools and a fingerprint of their description, arguments and annotations:
  - The first list from a server is approved.
  - A tool added later, or one that changes behind the same name, is held. The model sees only its name, it always asks first (allow rules don't count), and it's refused when no one is watching.
  - The list is read again when the server says it changed, when the model asks for a tool that isn't on it, and every 5 minutes.
  - Review with `teotl mcp tools`, then `teotl mcp approve github.create_issue` or `teotl mcp block ...`.
  - Or set rules in code: handlers on the `mcp_tools_changed` event get the changes and can call `changes.approve(tool)` or `changes.block(tool)`.
  - `mcp_review="all"` holds every tool until approved; `"off"` turns this off.

Local MCP servers (a `command`) run on this machine. When the agent's commands run somewhere else (a `runner`, or `sandbox="docker"`), their tools say so, so the model doesn't expect them to see the files its commands see, and each call's audit entry records `runs_on: host`.

Call `await agent.close()`, or use `async with Agent(...) as agent:`, to stop the servers.

## Examples

| Example | What it shows |
|---------|---------------|
| [`examples/planner_worker_demo.py`](examples/planner_worker_demo.py) | Planner-worker plan and execute loop |
| [`examples/devops_agent/`](examples/devops_agent/) | Agent that triages GitHub issues and proposes fixes |
| [`examples/supervisor_demo.py`](examples/supervisor_demo.py) | Supervised execution with approvals |
| [`examples/custom_skill_example.py`](examples/custom_skill_example.py) | Writing your own skill |
| [`examples/full_config_reference.yaml`](examples/full_config_reference.yaml) | Every YAML configuration option |
| [`examples/social_media_agent.yaml`](examples/social_media_agent.yaml) | Content-drafting agent that writes social posts to files |

## Documentation

- [Getting started](docs/GETTING_STARTED.md)
- [Architecture](docs/ARCHITECTURE.md)
- [Guardrails](docs/GUARDRAILS.md) and [security guide](docs/SECURITY_GUIDE.md)
- [Memory](docs/MEMORY.md)
- [Model strategy](docs/MODEL_STRATEGY.md)
- [Multi-agent guide](docs/MULTI_AGENT_GUIDE.md)

## Roadmap

- [x] Planner-worker harness
- [x] Guardrails, credential storage, audit log, cost tracking
- [x] Anthropic, OpenAI, Gemini, Ollama, LiteLLM providers
- [x] YAML configuration for multi-agent setups
- [ ] Published benchmark results (GAIA and cost comparisons)
- [ ] More end-to-end examples (code review, test generation)
- [ ] Deeper MCP integration

## Contributing

Bug reports, ideas, and pull requests are welcome.

- Questions and ideas: [Discussions](https://github.com/keithdit4e/teotl/discussions)
- Bugs and feature requests: [Issues](https://github.com/keithdit4e/teotl/issues)
- Code: see [CONTRIBUTING.md](CONTRIBUTING.md)

```bash
git clone https://github.com/keithdit4e/teotl
cd teotl
pip install -e ".[dev,anthropic]"
pytest
```

Report security issues privately. See [SECURITY.md](SECURITY.md).

## License

[MIT](LICENSE) © Keith Foster
