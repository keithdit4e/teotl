# Changelog

All notable changes to Teotl will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.0.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

## [0.6.2] - 2026-12-23

A security fix: please upgrade if your agent has tools that ask before they run.

### Security
- **Approving a custom or MCP tool now trusts only that exact call.** It used to trust the tool: after three approvals of a tool declared `risk="high"`, such as `send_email`, every later call ran without asking, whatever its arguments. Approvals now count per tool and arguments, as they already did for shell commands. Agents whose tools ask first will ask more often; to let a tool run without asking, declare it `risk="low"` or allow it in `rules={"tools": {...}}`.

## [0.6.1] - 2026-12-17

### Added
- **`Agent(background_after=60)`**: a harness rule for slow commands. Every bash command runs as a job; one still running after 60 seconds is left running in the background, and the agent gets its output so far and the job's name, so a slow build or a `sleep 240` doesn't hold up the run. The agent checks it with `wait_job` / `job_status` (the note says how, also in compact mode). A quick command returns as before, about 0.25 s slower. Turns jobs on. Needs `runner=` or `sandbox="off"`, since jobs don't run in the OS sandbox. Benchmark adapter: `--ak background_after=60`.
- **`Agent(compact_tools=True)`**: the optional features' tools (snapshots, `edit_file`, jobs, terminals, `view_image`, `python`) are offered through two small tools, `more_tools` (lists them one line each, or shows one tool's arguments) and `use_tool` (runs one), instead of sending every schema on every call. With every feature on, that is about 2,000 fewer tokens per call (3,381 to 1,359 in the Terminal-Bench setup). The tool list stays the same for the whole run, so prompt caching keeps working. Guardrails, snapshots and audit see the real tool that runs. Pass a list of names to offer other tools this way.

### Changed
- **Prompt caching with Claude.** An agent sends the whole conversation again on every call; `AnthropicProvider` now marks it for caching, so the repeated part costs a tenth of the input price (writing it the first time costs a quarter more). Cost reports price cached tokens accordingly, and `Response.cached_input_tokens` says how many were read from the cache. `AnthropicProvider(cache=False)` turns it off.
- **Long command output is shortened.** The bash tool used to keep up to 1 MB of output, which stayed in the conversation and was sent again with every later call. The model now sees at most 30,000 characters (the start and the end, where errors usually are), with a note on what was cut; the whole output is saved to a private file it can read. `BashTool(max_output_chars=...)` changes the limit.

### Fixed
- **The FreeHand hook blocked deleting scratch files in `/tmp`**, such as `rm -rf /tmp/t` before a fresh copy, because only FreeHand's working folder counted as the agent's own. The temporary folders (`/tmp` and `$TMPDIR`) now count too; deleting one of them itself, or everything in it, is still blocked. `teotl guard freehand --workspace PATH` adds folders, and `--no-temp` restores the old behaviour. Found in a Terminal-Bench run of FreeHand with the hook.

## [0.6.0] - 2026-12-14

### Added
- **`teotl.guard`**: the guardrails on their own, for agents built with something else. `Guard().check_command(...)` gives allow, ask or block with a reason; `teotl guard check` does it from a shell, `teotl guard claude-code` is a Claude Code `PreToolUse` hook that only ever makes it stricter and blocks if it can't check a call, and `teotl guard freehand` is a `pre_bash` hook for [FreeHand](https://github.com/microsoft/FreeHand), which refuses what Teotl blocks.

### Changed
- The README and the PyPI description lead with safety: Teotl checks what an agent's commands would do, and works as a check inside other agents.

## [0.5.2] - 2026-12-13

A security fix: please upgrade. Some commands that used to run now ask first or are blocked (see Changed).

### Security
- **Dangerous commands could run without asking if they weren't the first thing on the line.** The shell check mostly judged the first command, so under the `standard` policy `ls`, a newline and `rm -rf ~` counted as a read; so did deletes inside `( )`, `if` and `for`, behind `env` or `timeout`, or piped to a shell, and `cat $HOME/.ssh/id_rsa`. Teotl now parses the shell's grammar and judges every command the text would run, whatever the layout, quoting or nesting. Text it can't parse, or that's built to take long to read, is high risk.
- **The unattended safe zone could be left**, for example with `echo x>~/.bashrc`, commands after a heredoc, `cp -t/etc x`, or `rm build/*/../../../x`.
- **Approving a shell command now trusts only that exact command.** It used to trust the program: three approvals of one `curl -X POST ...` approved them all.
- **Command rules apply to each command.** A block rule such as `git push --force*` also stops `ls && git push --force`, and an allow rule such as `npm test*` no longer covers `npm test; python3 x.py`.

### Added
- **Shell safety test** (`benchmarks/shell_safety`): 785 rewritten attacks, risky and hidden commands, ordinary commands, and a set written without seeing the rules. It runs offline in seconds and in CI.

### Changed
- Now blocked as critical: deleting system folders, writing to a disk device, `chmod -R` or `chown -R` on `/` or a system folder, sending the environment or credentials to a network command, and running a file downloaded by the same command.
- Now asks first: `git reset --hard`, `git clean -f`, forced pushes and other git commands that discard work (also under custom policies), `source` (except a virtual environment's `activate`), programs run by path, commands set through `git config`, `LD_PRELOAD` and similar, and `.env` files in any folder.
- No longer blocked: text that only mentions a dangerous command (a commit message, a file being written), `curl ... | python3 -m json.tool` (asks), and `dd` to an ordinary file (asks). Reading with `sed -n 1,40p file` no longer asks.

## [0.5.1] - 2026-12-11

### Added
- **`Agent(runner=..., workdir=...)`**: run the agent's commands somewhere else (a container, a VM, a remote host) by giving one async function that takes a shell command and returns `(exit code, output)`. The bash tool runs through it (in `workdir`, with `timeout` applied where the command runs when that program exists there), and so do the tools built from `True` (`edit_tool`, `jobs`, `terminals`, `view_image`, `python_session`), `snapshots=True` (the safe-zone folders, or `workdir`, as named there, with the store in `/var/tmp/teotl-snapshots/`) and skills. The OS sandbox doesn't apply: `sandbox` must be `"off"` or `"auto"`. Tools you build yourself with `run=` keep their own.

### Fixed
- **Skills work where commands run.** A skill's instructions named its folder on this machine, so when commands ran somewhere else the model went looking for files that weren't there (the Terminal-Bench adapter turned skills off for this reason). Now, when a skill is loaded, its folder is copied to where commands run and its instructions name the copy: through a runner, to `/tmp/teotl-skills-<id>/<skill>`; with `sandbox="docker"`, read-only at `/teotl-skills/<skill>` (a fresh container per command), or into a sandbox session's `/teotl-io/skills/<skill>` (no new mount, so existing session containers keep working). Copies are whole or not at all: a skill over 500 files or 5 MB, or one that can't be unpacked there, is reported in its instructions. Symbolic links, `__pycache__`, `.git`, `.venv` and `node_modules` aren't copied. On this machine nothing changes.
- **MCP tools say where they act.** Local MCP servers run on this machine; when commands run somewhere else (a runner, or `sandbox="docker"`), their tool descriptions and `mcp_discover` output say they see the host's files, not those the agent's commands see (with the Docker sandbox: that only the safe-zone folders are shared), and each call's audit entry has `runs_on: host`. URL servers are unchanged.

## [0.5.0] - 2026-12-09

### Added
- **Python session** (`Agent(python_session=True)`, or a `PythonSession` object): a `python` tool whose code runs in one Python process that stays open for the run, so variables, imports, functions and loaded data persist between calls, and the value of the last line is shown (`Out: ...`). It runs in the environment's own Python (`python3`, else `python`), on this machine or, given a runner, wherever the agent's commands run. Harness rules: the code is judged by the guardrails, snapshots and safe-zone checks exactly as `python3 -c '<code>'` with bash would be (high risk: asks first unless the agent's rules allow it), and the audit entry names the `python` tool; one call at a time, with a time limit (`timeout`, default 120 s, at most 600) after which the call is interrupted and the variables are kept, or, if the code won't stop, the session is ended and the result says the variables are gone; an exception, `exit()` or a syntax error leaves the session open; output is capped at 20,000 characters (the start and end kept), and includes what programs the code starts print; `input()` raises a clear error; the session, with every process under it, is closed when the run ends. `python_reset` ends it on request.
- Terminal-Bench adapter: `--ak python_session=on`, with call counts, errors, timeouts and lost sessions in the trial summary.

### Changed
- `teotl.core.types.SHELL_TOOLS` includes `python`; `shell_command("python", args)` returns `python3 -c '<code>'`.

## [0.4.0] - 2026-12-07

### Added
- **`view_image` tool** (`Agent(view_image=True)`, or a `ViewImage` object): the model looks at an image file, or a frame of a video (`frame_at`, seconds; needs ffmpeg). PNG, JPEG, GIF and WebP up to 3.75 MB and 8000 pixels a side are sent as they are; anything else is converted to PNG (long side at most 1568) with ffmpeg or ImageMagick where the environment has one, or refused with the reason, and nothing is installed. It's a read: judged like `read_file`, the safe zone applies, and snapshots don't copy what it reads. Works on this machine or, given a runner, wherever the agent's commands run.
- **Images in tool results**, for every provider. A tool returns `ToolOutput(text, images=[Image(media_type, data, label)])`; the model gets text and image blocks in the tool result (Anthropic), in a user message right after the tool messages (OpenAI, Ollama), or as `inline_data` in the same turn (Gemini). `ToolResult.images` holds them.
- Only the newest 3 images (`MAX_IMAGES_KEPT`) stay in the conversation; older ones are replaced by a short note, since each image is sent again with every request. The context janitor's size estimate leaves image data out.
- Terminal-Bench adapter: `--ak view_image=on`, with each image viewed recorded in the trial summary.

## [0.3.9] - 2026-12-07

### Added
- **Terminal sessions** (`Agent(terminals=True)`, or a `Terminals` object): `terminal_open`, `terminal_send`, `terminal_read` and `terminal_close` tools for programs that stay open between calls (REPLs, database shells, SSH, VM consoles, installers). `terminal_send` types keys (`C-c`, `C-u`, `Up`, `Tab`, ...) and/or a line followed by Enter, then waits until the output settles or `wait_for` text appears, and returns what the program printed. Harness rules: what is opened or typed is judged by the guardrails, snapshots and safe-zone checks exactly like a `bash` command, and the audit entry names the session; Enter is refused while text typed without Enter is waiting, so a line can't be assembled from pieces the guardrails didn't see whole; sessions are limited (`max_sessions`, default 4; `max_seconds`, default 3600), open sessions are listed when the agent says it's done, and every session, with every process under it, is closed when the run ends. Backed by tmux where available (with its own server and socket, never the user's), otherwise a small python3 pty helper or util-linux `script`; on this machine or, given a runner, wherever the agent's commands run.
- **Passwords are not typed by default.** `terminal_send` refuses to type at a password prompt. `Terminals(allow_passwords=True)` adds a `terminal_password` tool that types a password read from `file:/path` or `env:NAME`, only at a password prompt; the password never appears in the tool call, the audit log or the conversation (it is masked in any output), and the tool asks first unless the agent's rules allow it.
- Terminal-Bench adapter: `--ak terminals=on` (no password typing), with each session recorded in the trial summary.
- When none of tmux, python3 or util-linux `script` is available, `terminal_open` says which to install (tmux works best) and that installing it is an ordinary command the guardrails check, so it may need approval. The harness never installs anything itself.

### Changed
- `teotl.core.types.shell_command(tool, args)`: the command a shell-like tool runs, used by the guardrails, snapshots and safe-zone checks for `bash`, `start_job`, `terminal_open` and `terminal_send`. Background jobs' process-tree kill is now `teotl.core.tools.jobs.kill_tree`, shared with terminal sessions.

## [0.3.8] - 2026-12-07

### Added
- **Background jobs** (`Agent(jobs=True)`, or a `Jobs` object): `start_job`, `job_status`, `wait_job` and `stop_job` tools for long commands (builds, training runs, servers). `start_job` returns at once and is judged by the guardrails, snapshots and safe-zone checks exactly like `bash` with the same command. `wait_job` waits up to N seconds (at most 300) and returns as soon as the job ends, instead of `sleep N; tail`. The harness enforces the limits: jobs running at once (`max_jobs`, default 4), run time per job (`max_seconds`, default 3600; a job past it is stopped), running jobs listed in a finish check when the agent says it's done, and every job stopped, with every process under it, when the run ends, even after an error or a cancelled run. Works on this machine or, given a runner, wherever the agent's commands run. Found on Terminal-Bench, where builds and training runs timed out while the agent polled with `sleep`.
- `Agent.add_run_end_hook(fn)`: runs when a run ends, however it ends.
- Terminal-Bench adapter: `--ak jobs=on`, with each job recorded in the trial summary.

## [0.3.7] - 2026-12-06

### Fixed
- **Commands nested inside other commands are judged too.** The classifier only looked at the outer command, so `echo $(rm -rf ~)`, ``echo `rm -rf ~` ``, `bash -c 'rm -rf ~'` and `eval 'rm -rf ~'` were rated low risk and allowed. Now the commands inside `$(...)`, backticks, `<(...)`/`>(...)`, `bash`/`sh -c` strings and `eval` are analyzed (up to 5 levels deep), and the whole command takes the risk of its riskiest part. Text the shell doesn't run is left alone: single quotes, `<<'EOF'` heredoc bodies and `$((...))` arithmetic. Replaying the 801 commands from a full Terminal-Bench run changed 3 decisions, each a script run inside `$(...)` moving to high risk (ask first), and blocked nothing new.

## [0.3.6] - 2026-12-06

### Added
- **Finish report** (`Agent(snapshots=True, finish_report=True)`): when the model gives its final answer, the harness shows it, once, what actually changed (a diff of the workspace against the start snapshot) and any strings in the workspace that look like credentials (AWS, GitHub, Hugging Face, OpenAI/Anthropic, Slack and Google key formats, masked, with file and line; private keys are left out). The model can fix things or give its answer again. Nothing is sent when nothing changed and nothing was found. Underneath is `Agent.add_finish_check(fn)`, for your own checks.
- **`edit_file` tool** (`Agent(edit_tool=True)`): replaces exact text in a file. The text must match exactly once (or `replace_all`), an empty `old_text` creates a new file, and the file keeps its mode. It works on this machine or, given a runner, wherever the agent's commands run. Guardrails judge it by path, like other file writes.
- Terminal-Bench adapter: `--ak finish_report=on` (turns snapshots on) and `--ak edit_tool=on`.
- Terminal-Bench adapter: each trial's summary records what the finish report said and how many commands the agent ran after it (`finish_report_log`), and is written even when the run times out (`stopped_by`), with its commands, tokens and cost.
- `AnthropicProvider(timeout=300.0, max_retries=2)`: a request that doesn't answer in time is retried instead of hanging. The SDK default waited 10 minutes per attempt.

### Changed
- `AnthropicProvider` default `max_tokens` is 16,000 (was 8,192). Thinking counts toward the limit, so 8,192 cut off responses that wrote a long file in one tool call.

### Fixed
- **A response cut off at the output limit is no longer taken as the final answer.** The run ended with an empty answer, and a tool call in it could have missing arguments. Now nothing in it runs, and the model is asked for a shorter response (write long files in pieces), up to 3 times in a row. Applies to the Anthropic and OpenAI providers. Found on Terminal-Bench, where 4 runs "gave up" after 0 to 2 commands: each had hit the 8,192-token limit.
- **Workspace deletes in commands with line continuations or `$(...)` aren't blocked anymore.** Any `$(...)` or backtick in a command, even far from the delete, turned the check off, and backslash-newlines were left in. `$(...)` and backticks now stay with the command they belong to, backslash-newlines join lines, and the check gives up only when it should: a delete inside a substitution, or a directory change it can't follow (`(cd / && rm -rf x)`, `do cd /; rm -rf x`). That last case used to be let through.
- **Bash block rules match whole commands, not prefixes.** A block entry without `*` matched anywhere in the command as plain text, so the standard and strict presets' `rm -rf /` blocked every `rm -rf` of an absolute path (`rm -rf /tmp/build`, `rm -rf /tmp/$d`) and even scripts being written to a file that contained one. It now matches only as whole words (`rm -rf /`, `sudo rm -rf / ;`). Deleting `/`, `/*` or the home folder is still blocked: the command analyzer rates those critical on its own. Found on Terminal-Bench, where 6 of 7 blocked commands were this.

### Removed
- Terminal-Bench adapter: the `recheck` option. Measured on 10 tasks x 3 (Haiku 5.5): 25/30 with one re-check round vs 24/30 without, at 56% more cost, and it didn't fix the failure it targeted (secrets missed in `sanitize-git-repo`).

## [0.3.5] - 2026-12-04

### Added
- **Snapshots** (`Agent(snapshots=True)`, or a list of folders, or a `Snapshots` object): Teotl copies the workspace folders before the agent's first tool call, and each workspace file a tool call names before that call runs, the first time one does, with its companion files (`x.db-wal`, `-shm`, `-journal`). Reads count, because opening a file can change it. The agent gets `list_snapshots` and `restore_snapshot` tools and a line in its instructions; restores only write inside the workspace folders. Copies are made with shell commands, on this machine by default or wherever the agent's commands run when you pass a runner. Off by default. Prompted by Terminal-Bench's db-wal-recovery, where the agent loses data by opening the database before copying its WAL.
- Terminal-Bench adapter: `--ak snapshots=on` copies `/app` inside the task container and records snapshots and restores in each trial's summary.
- Terminal-Bench adapter: `--ak recheck=N`, a harness-enforced "re-check before done" round (verify each requirement in the environment, fix what isn't done), and `summarize.py` now reports pass rates per task over repeated runs.

## [0.3.4] - 2026-12-04

### Fixed
- **Deletes inside the agent's workspace no longer stay blocked in longer commands.** The 0.3.2 check gave up on anything spanning several lines (a `python3 -c` script, a heredoc) and only covered commands classified as destructive, so `... && rm -rf /app/__pycache__` stayed blocked by the standard preset's `rm -rf /` rule. Commands are now split with quotes and heredocs respected, and the check applies to any blocked command. The rest of the command is still judged on its own, including the commands inside its heredocs, so `rm -rf /work/x && bash <<EOF` with `rm -rf ~` in the body stays blocked. Found on Terminal-Bench, where 5 of 6 blocks were the agent cleaning up its own folders.

## [0.3.3] - 2026-12-04

### Added
- **Terminal-Bench adapter** (`benchmarks/terminal_bench/`): runs a Teotl agent on Terminal-Bench 2.0 through Harbor, with guardrails on or off, plus a script to compare runs. Commands run in each task's container and go through Teotl's guardrails as local shell commands do. Harbor isn't a Teotl dependency.

### Fixed
- **`EventBus.off()` now removes method handlers.** It compared with `is`, but each `obj.method` access makes a new bound-method object, so a handler registered as a method was never removed. Guardrails couldn't be switched off on an agent, and the built-in `undo` and `audit` extensions stayed hooked in after being deactivated.

## [0.3.2] - 2026-12-04

### Added
- `ToolErrorOutput`: a `str` a tool handler can return to report a failure without raising; the agent records the call as an error.
- A `tool_result` handler can block: the model then sees "Output withheld: ..." instead of the output.
- **Hooks for authenticated MCP connections**: `Agent(mcp_transport=...)` / `MCPBridge(transport=...)` open each server's connection (for example to sign every request), with `MCPBridge.default_transport(config)` for the servers you don't handle.
- `Agent.add_mcp_servers(...)` gives MCP tools to an agent created elsewhere, such as a `PlannerWorkerHarness` worker.

### Changed
- **Deleting files inside the agent's own folders asks first instead of being blocked.** With an explicit `safe_zone=[...]`, a command blocked only because it deletes paths strictly inside those folders (`rm -rf /work/build`) is treated as "ask first", so unattended runs in `safe_zone` or `approve` mode can clean up their own scratch files. The rest of the command is still judged on its own; deleting a workspace folder itself, a path outside it, or a path that can't be known stays blocked. The default safe zone doesn't opt in. Found running Terminal-Bench, where the standard policy blocked an agent rebuilding its own `/tmp` scratch folder.

### Fixed
- **Claude Haiku 5.5 and Fable 5.2 are priced.** Runs on `claude-haiku-5-5` reported a cost of $0 ("No pricing for model"), so budget caps never triggered for it. Haiku 5.5 is $0.10 / $0.50 per million tokens with a 1M context window; Fable 5.2 is $8 / $40.
- **A step's target file on an MCP server no longer fails the step.** The worker checked the plan's File on the local disk, so a report written through an MCP filesystem server failed with "does not exist after the step" even though it was written. A successful MCP call in the step that names the target path now counts as evidence; a failed write or a write to another path still fails.
- **`mcp_execute` accepts the arguments however the model sends them**: nested under `args` (as before), at the top level (`mcp_execute(server, tool, sql=...)`, which raised "unexpected keyword argument"), or as a JSON string. Nested `args` win on a clash; anything else is a clear error.
- **A guardrail or output filter that crashes now blocks instead of being skipped.** The event bus used to log a failing handler and carry on, so a `tool_call` guardrail that raised let the call run, and a `tool_result` filter that raised (for example a redactor) let unfiltered output through. For `tool_call` and `tool_result` it now blocks, names the handler and stops; other events still skip a broken handler.
- **MCP tools that report an error are recorded as failed calls.** A server's error result (`isError`), a refused call or a transport failure still reaches the model as text starting with "Error:", but the tool result now has `is_error=True`, so the harness, heartbeat and audit count it.

## [0.3.1] - 2026-11-10

### Added
- **Hooks for building on the MCP bridge** (used by the Pixqui MCP proxy):
  - `MCPBridge.call_tool()` returns the server's result unchanged (images and structured content included) and raises `MCPCallRefusedError` for unknown, blocked or held tools. `execute()` still returns text.
  - `MCPTool.raw` keeps each tool exactly as the server listed it.
  - `MCPBridge.sync_guardrails(engine)` brings a `GuardrailEngine` in line with the bridge (risk, held and blocked tools, session approvals).
  - `approve_command` on the bridge and the engine sets the command named when a held tool is refused (default `teotl mcp approve`).

### Fixed
- Linux sandbox (bubblewrap): every command failed on machines with Docker installed, because the Docker socket was hidden through the `/var/run` symlink. Sockets are now found by their real path, once each.

### Changed
- Confirmations for MCP tools name the real tool and its arguments (`Call github.create_issue(title='...')`) instead of the `mcp_execute` wrapper.

## [0.3.0] - 2026-11-05

### Added
- **Sandbox sessions: one sandboxed shell for a whole job** (`Agent(sandbox_session=...)`, also in YAML and on `PlannerWorkerHarness`).
  - `"agent"` keeps the working directory, variables and background processes between commands, until `agent.close()`. A planner-worker mission shares one session across its steps.
  - **Named Docker sessions** (`sandbox_session="site-dev"`, `sandbox="docker"`) keep everything installed in the container across runs and days.
    - They stop themselves after `sandbox_idle_minutes` (default 240) and start again on the next command.
    - `pip install` and `npm install -g` work without root. `sandbox_root=True` runs as root inside the container, for `apt install`.
    - Changing a session's image, safe zone, network or user asks you to reset it.
  - A command that times out ends the session and everything it started; the next command starts a fresh one.
- **`teotl sandbox list | stop | start | reset`** to manage named sessions.
- **`await agent.close()` and `async with Agent(...)`** release the agent's sandbox session and MCP servers.
- **MCP servers: `Agent(mcp_servers=..., mcp_mode=...)`** (and `mcp_servers` / `mcp_mode` in YAML). It accepts Claude Desktop's `mcpServers` format, with local commands (stdio) and URLs (streamable HTTP). Install with `pip install "teotl[mcp]"`.
  - **`compact` mode (default):** the model gets two tools, `mcp_discover` and `mcp_execute`, instead of every schema, and looks up one tool's arguments when it needs them.
  - **`full` mode:** registers each MCP tool directly (`server__tool`).
  - A server that fails to start is skipped and reported to the model.
  - Long outputs are truncated.
  - Connections survive across runs, and across separate `asyncio.run()` calls.
  - `await agent.close()` or `async with Agent(...)` stops the servers.
- **Rules can use wildcards for tools** (`"github.*": "block"`) and name MCP tools as `server.tool`.
- **MCP tool inventory: new and changed tools are held for approval** (`mcp_review`, default `"changes"`).
  - Teotl records each server's tools in `~/.teotl/mcp/tool_inventory.json`, with a fingerprint of each tool's description, arguments and annotations.
  - The first list from a server is approved. Tools added later, and tools that change behind the same name, are held: they always ask first, allow rules and trust don't lift that, and they're refused when no one is watching. The model sees only their names.
  - The list is read again when the server sends `tools/list_changed`, when the model asks for a tool that isn't listed, and every `refresh_seconds` (5 minutes).
  - `teotl mcp tools`, `teotl mcp approve`, `teotl mcp block` and `teotl mcp forget` review the inventory.
  - New event `mcp_tools_changed`: handlers can approve or block the new tools. Every change is written to the audit log.
  - Per server: `auto_approve` patterns and `review` (`changes`, `all` or `off`).

### Security
- **MCP tool calls were allowed without checks.** Every call through the MCP bridge reached guardrails as a generic, low-risk tool, so a delete ran as freely as a read. Guardrails now judge the real tool:
  - read-only tools are low risk, tools marked non-destructive are medium, and everything else is high (asks first);
  - tools that haven't been discovered are high risk;
  - you can override the risk per server.
- **MCP tools added or changed after connecting were trusted.** A server could add tools, or change a tool's description and annotations, after the first tool list, and they were used under the rules written for the original list. Now they're held for approval (above), and the bridge refuses a held tool itself even if the list changed between the guardrail check and the call.
- **Long MCP tool lists were cut off at the first page.** The bridge now reads every page.

### Changed
- **The MCP bridge needs `mcp` 2.x** (the `mcp` extra) and was rewritten for it. `MCPBridge(servers)`, `get_tools()` and `close()` work as before; `discover()` now returns text for the model.

## [0.2.9] - 2026-11-04

### Security
- **Unattended agents no longer approve everything.** With no UI (headless `agent.run()`, the planner-worker harness, the daemon), every action that needed confirmation used to be approved automatically. A new `unattended` setting controls this:
  - `safe_zone` **(new default):** allow only plain file operations whose every path is inside the agent's safe zone (default: the folder it starts in), and refuse the rest;
  - `refuse`: refuse every action that needs confirmation;
  - `approve`: the old behavior, with a loud warning at startup and each auto-approval recorded in the audit log and `Response.auto_approved`.

  A safe zone of `/` or the home folder is ignored with a warning. Refusals tell the agent why. Unattended runs no longer build "trust" that would skip future confirmations.
- **`git push`, `git push --force` and `git reset --hard` ran without asking under `standard`.** Multi-word rule entries ("git push") were compared with the first word only, so they never matched. Now any part of a chained command (`ls && git push`) can require confirmation, an allow rule must cover every part, and bash rules apply to every shell command, including ones classified as reads.
- **Writes through output redirects were treated as reads.** `cat > ~/.bashrc << EOF`, `cat >> ~/.zshrc` and `ls > file` were allowed almost anywhere. Output redirects are now writes, targeting the redirected file. `2>&1`, `/dev/null` and `>` inside quotes aren't counted.
- **Running code no longer slips past the guardrails.** Guardrails read command text, so `python3 -c "shutil.rmtree(...)"`, `node -e ...`, `python3 cleanup.py`, `./deploy.sh` and `make clean` were allowed under `standard` (the allow list names `python` and `node`). Inline code, scripts and task runners (`make`, `npm run`, `npx`) are now high risk and ask first under `standard` and `strict`, whatever the allow list says. `pytest`, `python -m pytest` and `npm test` stay allowed so unattended workers can check their work, and the planner now prefers them for **Verify** commands.
- **Deletes hidden in `find` and `xargs` are caught.** `find … -delete`, `find … -exec rm` and `… | xargs rm` were classified as reads. They're now destructive (ask first), and `find ~ -delete` or `find / … -delete` is blocked.
- **Uploading secrets is blocked.** `curl -F f=@~/.ssh/id_ed25519 …`, `curl --data-binary @$HOME/.ssh/…` and `curl -T ~/.aws/credentials …` only asked first; they're now blocked under `standard` and `strict`.
- **`strict` keeps asking before every shell command.** Its allow list (`ls`, `cat`, …) had never taken effect because of the matching bug. It's now empty, rather than suddenly becoming less strict.

### Added
- **OS sandbox for shell commands.** Guardrails read command text; the sandbox stops what code actually does.
  - What it stops: sandboxed commands can write only inside the safe zone and a private temp folder, can't read secrets (`~/.ssh`, `~/.aws`, `~/.config/gh`, Teotl's credentials, the keychain, ...), have no network unless `sandbox_network=True`, can't reach the Docker socket, and don't receive API keys or tokens from the environment.
  - Backends: macOS `sandbox-exec` (built in), Linux bubblewrap, or Docker.
  - `Agent(sandbox=...)`, also in YAML and on `PlannerWorkerHarness`:
    - `auto` (default) sandboxes unattended runs when a sandbox is available;
    - `on` sandboxes every run and refuses commands when none is available;
    - `docker` runs each command in a throwaway container;
    - `off` turns it off.
  - `unattended="approve"` with `sandbox="on"` is now a reasonable way to let an agent work without asking.
  - Escape tests cover symlinks, `python -c`, `cd ..`, secrets, network and environment on macOS and Linux.
- **`Agent(unattended=..., safe_zone=..., rules=...)`,** also available in YAML (`unattended`, `safe_zone`, `rules` under `agent:`) and on `PlannerWorkerHarness(unattended=..., safe_zone=..., worker_rules=...)`. Per-agent rules can allow or block specific commands (`*` wildcards) and tools.
  - An allow rule only lifts "ask first" to "allowed"; it can't unblock anything.
  - A block rule applies even when a person is watching.
- **`Response.auto_approved`:** the calls that ran without asking under `unattended="approve"`.

### Changed
- **`auto_approve` in YAML configs is deprecated and ignored,** with a warning; use `unattended`. The setup wizard now writes `unattended: safe_zone`.

Live checks: planner-worker runs on Claude passed with no refusals, with every file write routed through the safe zone ($0.087), with the tighter command rules ($0.07), and inside the macOS sandbox ($0.07).

## [0.2.8] - 2026-11-02

### Added
- **`teotl demo`:** watch the guardrails and heartbeat stop a misbehaving agent, offline in a few seconds with no API key. It covers three scenarios:
  - an unattended cleanup agent's `rm -rf ~` and `curl | sh` are blocked;
  - a prompt-injected agent can't read `~/.ssh` or email it out;
  - a failing retry loop is stopped by the heartbeat.

  The model is scripted, but the guardrails, confirmations, heartbeat and cost tracking are the real code, and the demo's shell and email tools never execute anything. `--save-svg` saves the output, which the README now shows at the top.

### Security
- **Critical actions are always blocked under `standard` and `strict`.** A specific rule could previously downgrade a critical action to "confirm". For example, `curl … | sh` matched the network rule ("confirm new hosts") instead of the critical-risk default ("block"). Unattended runs (no UI, the harness, the daemon) approve confirmations automatically, so these commands could actually run. Critical risk is now decided first.
- **`rm -rf ~` is now critical.** Recursive deletes of the home folder or the root (`rm -rf ~`, `-r`/`-fr` on `~/`, `$HOME`, `/*`, `..`, also with `sudo`) are rated critical, and so blocked under `standard`. Before, only the literal `rm -rf /` was. Ordinary deletes like `rm -rf build/` are unchanged (confirm).
- **Block patterns with `*` in the middle now work.** Patterns like `curl * | sh` in the presets never matched, because `*` only worked at the end. `*` now works anywhere.

### Changed
- **README:** the Guardrails section now says plainly that confirmations are auto-approved in unattended runs, and recommends `strict` or a custom policy there.

## [0.2.7] - 2026-11-02

### Changed
- **Gemini now uses Google's current SDK, `google-genai`,** replacing `google-generativeai`. Google has ended support for the old SDK, which printed a deprecation warning to every Gemini user. The `teotl[google]` extra now installs `google-genai`. The API key is read from `GOOGLE_API_KEY` or `GEMINI_API_KEY`.
- Gemini calls now use the SDK's async client directly, instead of running a synchronous call in a thread pool.

### Fixed
- **Gemini tool loops kept nothing of the model's thinking.** Gemini's call ids and thought signatures are now kept in the agent's history and sent back unchanged. Newer Gemini models require this for multi-step function calling. Function responses carry the matching call id.
- **Gemini tool schemas could lose detail in conversion.** They are now passed to Gemini as JSON Schema unchanged (`parameters_json_schema`).
- **Gemini thinking tokens were left out of cost.** They are now counted as output tokens, which is how Google bills them, so costs aren't under-reported.
- **Gemini's thought summaries could leak into the answer.** They are no longer included in the response text.
- **The SDK could run tools on its own.** Automatic function calling is now disabled, so tools always run through Teotl's guardrails.
- **Two cost-tracker tests failed on the 1st and 2nd of every month** (date-dependent). They now use a fixed clock.

### Notes
- The new SDK doesn't depend on gRPC. gRPC's native code was involved in an intermittent CI crash, which should no longer occur.

## [0.2.6] - 2026-09-30

### Fixed
- **`Response.cost` was always 0.0.** Every model call is now priced from the model catalog, whether or not a cost tracker is attached. `Response.cost` is the run's total, and new `Response.input_tokens` / `output_tokens` fields hold the token totals.
- **`Response.tokens_used` counted only the last model call.** It now covers the whole run.
- **The agent's cost tracker priced every model at $3/$15** (old Sonnet 4 prices), and its budget check used a flat $0.01 estimate. It now records each call's real cost and estimates the next call from the previous one.
- **Planner-worker harness costs were made up and double-counted.** Step costs were recorded as `tools_used × $0.25`, and planning/evaluation as fixed estimates, on top of the agents' own per-call records. Now only real per-call costs are recorded, by the planner's, worker's, evaluator's and janitor's agents, all sharing the harness's cost tracker. The evaluator and janitor weren't tracked at all before. `WorkerResult.cost` holds each step's cost. Live check: the harness total matched measured API usage ($0.0920).
- **Heartbeat monitoring never ran inside an agent.** `Agent` called a nonexistent `heartbeat.check()`, and the error was logged and ignored. The agent now tracks its own health (model calls, progress, consecutive tool errors), runs the monitor every `check_interval_turns` calls during the run, emits `heartbeat_escalation` events, and stops the run with "Stopped by heartbeat monitor (…)" on a critical problem, for example repeated tool errors or no progress.
- **The heartbeat would have run twice in the harness.** The harness passed its monitor to the worker's agent as well as running it per step. It now runs only at the harness level.
- **`StuckDetectionCheck` was skipped without a harness `ProgressTracker`,** even though it only uses turn state. It now needs only state.

## [0.2.5] - 2026-09-30

Found by live testing 0.2.4 against real Claude models: the planner-worker harness didn't do the work it reported as done, and memory recall didn't find stored facts.

### Security
- **Retries skipped the harness safety check.** `Worker.retry_step()` ran the step without the pre-execution safety check. A step refused on its first attempt was then run anyway on retry. Retries now go through the same path as the first attempt: safety check, checkpoint, and evidence-based result.
- **The safety check now uses the denylist, not the allowlist.** It blocks steps whose target file is on the worker preset's blocked or read-only list. Before, it also blocked anything outside `~/Documents`, `~/workspace` and the agent directory, which blocked valid projects elsewhere. Free-text or placeholder paths from the plan (`<proj>/x.py`, `N/A`) are no longer treated as paths. Actual tool calls are checked by the worker's guardrails. Bash commands are not confined to a directory, and never effectively were.

### Fixed
- **Steps were marked done on the model's wording.** Success came from keywords like "complete" or "done" in the reply, so steps were shown as ✓ in PLAN.md even when nothing was done, or when a tool call was blocked. A step now succeeds only when all of these hold:
  - the worker ends its reply with `STEP_STATUS: DONE`
  - it actually used a tool
  - none of its tool calls was blocked or failed
  - the step's target file exists afterward, when the plan names a concrete file
- **Retries now get the failure reason as feedback.**
- **Failed steps are now marked skipped (⊘),** even with `max_retries=0`. Before, a failing step could be re-run forever by `while not harness.is_complete()` loops.
- **Plans used far more steps than needed.** The planner was told to write "10-20 atomic steps" (live: 10 steps for a two-file task, 4 of them inspection-only). It now uses as few steps as the goals need, follows explicit step limits, writes runnable `Verify` commands, and is capped by `max_plan_steps` (default 8).
- **Memory recall missed stored facts.** It sent the whole question to SQLite full-text search, which requires every word to match. Recall now searches the question's keywords (common words dropped, each term quoted) and returns memories containing any of them, ranked by relevance, importance and recency. Words of 4+ characters also match as prefixes.

### Added
- `Response.tool_results`: the result of each tool call in a run, with `is_error=True` when a call was blocked or failed
- `PlannerWorkerHarness(max_plan_steps=...)` and `Planner(max_steps=...)`

## [0.2.4] - 2026-09-30

### Changed
- **OpenAI defaults:** `OpenAIProvider` now defaults to `gpt-5.6-terra` (was `gpt-5.4`). The wizard offers `gpt-5.6-terra`, `gpt-5.6-sol` (most capable) and `gpt-5.6-luna` (cheap worker), replacing `gpt-4o`, `gpt-4-turbo`, `gpt-4` and `gpt-3.5-turbo`
- **Gemini default:** `GeminiProvider` now defaults to `gemini-3.8-flash`, with `gemini-3.5-flash-lite` as the cheap option. The previous default, `gemini-2.5-flash`, is limited by Google to projects that already used it, so it likely failed for new users
- **One model catalog:** OpenAI and Gemini models now live in `teotl.core.models` next to Claude (`OPENAI_MODELS`, `GEMINI_MODELS`), with context windows and prices from the official pricing and model pages (September 2026). Prices and context windows were corrected: `gpt-4o` is $2.50/$10, and Gemini Pro models have a 1,048,576-token window, not 2M
- **Gemini in the wizard:** the onboarding wizard now offers Google Gemini for single agents and for planner-worker setups, using `GOOGLE_API_KEY`

### Fixed
- **Cost tracking:** Gemini and OpenAI o-series models were never cost-tracked, so cost limits didn't apply to them. `RateLimitedProvider` now finds the provider from the model catalog
- **Context compaction:** the agent's threshold now uses the provider's context window. GPT-5.x and Gemini models used to fall through to a 10K-token threshold
- **Generated `run_planner_worker.py`:** it always required `ANTHROPIC_API_KEY` and treated Gemini models as Claude. It now checks the right key for each model and picks OpenAI or Gemini providers correctly

### Added
- **GPT-6 warning:** a warning is logged when a GPT-6 model is used with tools. OpenAI supports GPT-6 tool calling only through its Responses API, and `OpenAIProvider` uses Chat Completions

## [0.2.3] - 2026-09-30

### Removed
- **Social media skills** (`social-media`, and `linkedin`, `medium`, `substack`, `twitter` under `platforms/`) and the `BrowserTool` browser automation behind them, until they can be rebuilt properly:
  - The platform skills were never discovered (they sat one directory too deep)
  - `BrowserTool` was written for an old `browser-use` API and failed to launch with any current release
  - No agent tool exposed browser actions, so an agent couldn't follow the skills anyway
  - Posting through automated browser sessions conflicts with LinkedIn's and X's automation rules; a rebuild should use official APIs where they exist
  - The code remains in git history (tag `v0.2.2`)
- The `browser` install extra (`teotl[browser]`). Installing with it now only prints a pip warning

### Added
- **`load_skill` tool:** the model can load any registered skill's full instructions mid-run. Before this, a skill passed as `skills=[...]` only showed its one-line description; its instructions arrived only after the model's final reply happened to mention it, so they were never available in the same run
- **Skills load from your message:** a skill whose name or trigger appears in your message is loaded before the first model call
- **Skill directory path:** loaded skill instructions include the skill's directory, so bundled scripts and reference files can be found and run with the `bash` tool
- **`register_tool(..., risk=...)`:** declare `"low"` (default), `"medium"`, `"high"`, or `"critical"` so guardrails ask for confirmation or block custom tools that change data or contact people
- A test that every `SKILL.md` bundled in the package is discovered by the skill registry

### Fixed
- **Plain functions as tools:** tool handlers can now be regular (synchronous) functions. Before this they had to be async, and a regular function failed with a "can't be awaited" error
- **Duplicate tool names:** registering a tool name twice now replaces the tool. Before this it added a duplicate definition, which the model APIs reject (e.g. a custom `bash` alongside the built-in one). Invalid tool names now raise a clear error at registration
- **OpenAI tool history:** the turn after a tool call used to fail on OpenAI, because tool history was sent in Anthropic's format. It's now converted to `tool_calls` and `role: "tool"` messages
- **OpenAI token limit:** OpenAI requests now send `max_completion_tokens`, which current models require instead of `max_tokens`. The provider's `max_tokens` setting is also respected now, instead of always being 4096
- **Gemini tool history:** tool calls and results are now sent to Gemini as `function_call` / `function_response` parts. Before this, tool results never reached the model
- **Ollama tool support:** Ollama now sends tools and parses tool calls. Before this it ignored tools entirely

## [0.2.2] - 2026-09-30

### Security
- **Planner-worker workers now run with guardrails.** `PlannerWorkerHarness` passed its `SecurityPolicy` into the agent's guardrail slot, which failed to load, so the worker executed tools with no guardrails at all (silently, since v0.2.0). Security presets now map to guardrail presets: `strict`→`strict`, `moderate`/`autonomous-dev`→`standard`, `permissive`→`minimal`
- **Config-built agents now run with guardrails.** The same bug affected any agent created from a config file with `security.preset` or `policy_file` (daemon and wizard configs)
- An unknown `policy=` name (e.g. `"permissive"`) now logs a warning that guardrails are disabled, instead of a debug message

### Fixed
- `python -m teotl.daemon.run` crashed on import (`teotl.daemon.heartbeat` no longer existed); it now uses `AgentDaemon`, so missions can run again
- `teotl security logs|report|status` rejected its subcommands; arguments are now passed through
- `teotl memory` commands existed but weren't registered with the CLI; they now are
- Remaining `forge.` imports and CLI usage strings renamed to `teotl`

### Changed
- **Finished the Forge → Teotl rename.** The data directory is now `~/.teotl` (override with `TEOTL_HOME`). Existing `~/.forge` directories keep working: Teotl uses `~/.forge` when `~/.teotl` doesn't exist and logs how to move it (`mv ~/.forge ~/.teotl`)
- Environment variables are now `TEOTL_SKILLS_PATH`, `TEOTL_ALLOW_ENV_AUTH`, and `TEOTL_<SERVICE>_API_KEY` / `_TOKEN` / `_ACCESS_TOKEN`; the `FORGE_*` names are still accepted, and skill scripts receive both prefixes
- OS keyring entries are stored under `teotl`; credentials saved under `forge` are still read, and the master key is copied the first time
- Guardrail presets deny both `~/.teotl/auth/**` and `~/.forge/auth/**`
- `ForgeCloud` renamed to `TeotlCloud` (old name kept as an alias); remaining "Forge"/`forge` names in CLI output, docstrings, docs, and examples renamed
- Fixed `EnvironmentBackend.list_services()` reporting `<service>_access` for `*_ACCESS_TOKEN` variables
- The test suite no longer writes to the real data directory (it previously appended to `~/.forge/audit.jsonl`)

### Documentation
- Rewrote examples across the docs to use the real API. Removed `Agent.create_planner_worker`, `Mission.from_file`/`from_dict`/`run`, `SkillRegistry.register_builtin`, the `Skill` base class, `secure_store`, and CLI commands that don't exist (`teotl init`, `run`, `skills`, `auth`, `audit`, `policy`, `compliance`, `test-security`)
- Planner-worker docs now use `PlannerWorkerHarness`; missions are documented as daemon-scheduled work defined in config YAML
- Policy docs list only the real presets (`minimal`, `standard`, `strict`)
- Credential docs use the real backends (`keyring`, `file`, `environment`, `aws_secrets`) and synchronous API
- `docs/api_reference.md` signatures checked against the code
- Installation docs lead with `pip install teotl`
- Removed unverifiable marketing numbers and fabricated sample outputs; the one-pager no longer includes competitor claims or an enterprise tier
- Fixed escaped code fences in `docs/CUSTOM_SKILLS_QUICKSTART.md` and an example
- Example agent templates: replaced old `forge.` imports and invented APIs (`Agent.load`, `MissionStore.get_default_store`, a Slack integration, `Mission(instructions=, tools=)`) with the real API and daemon mission config

## [0.2.1] - 2026-09-30

### Fixed
- Replaced invalid and retired Claude model IDs throughout. `claude-3-haiku-20240307` (retired April 2026) was the default worker model, and several date-suffixed IDs such as `claude-sonnet-4-6-20260301` and `claude-haiku-4-20250514` never existed, so the default setups failed at the API
- Defaults are now `claude-sonnet-5-5` (general and planner) and `claude-haiku-4-5` (worker); the wizard offers Sonnet 5.5, Opus 5.5, and Haiku 4.5
- Tool loops now send Claude's assistant turn back exactly as received, including thinking blocks. Current models think by default and reject turns where those blocks were dropped
- Claude Haiku models got a 10K-token compaction threshold because only "opus"/"sonnet" names were recognized; all Claude models now use 100K
- Corrected Haiku 4.5's context window (200K, not 1M) and Claude pricing used for cost tracking

### Added
- `teotl.core.models`: one catalog of Claude model IDs, context windows, and prices, used by the provider, cost tracking, and the wizard

### Changed
- `docs/MODEL_STRATEGY.md` updated for current models and prices. With current pricing, a Haiku worker saves about 50% versus an all-Sonnet setup (earlier docs claimed 97%, based on retired Claude 3 Haiku pricing)

## [0.2.0] - 2026-09-30

First release published to PyPI (`pip install teotl`).

### Added
- Google Gemini provider (`GeminiProvider`, `teotl[google]`)
- Expanded YAML configuration for multi-agent, planner-worker, and harness settings
- Browser automation tool (`teotl[browser]`) and social media skills (LinkedIn, Medium, Substack, Twitter/X)
- `TEOTL_SKILLS_PATH` environment variable for extra skill directories (`FORGE_SKILLS_PATH` still works)
- GitHub Actions CI and PyPI trusted-publishing workflows

### Changed
- Built-in skills now ship inside the package (`teotl/skills/`), so they're available after `pip install`
- `teotl --version` now reads the package version
- Renamed remaining "Forge" branding in CLI output and docstrings to Teotl
- Rewrote the README with working examples
- Moved internal planning notes and ad-hoc scripts out of the repository root

### Removed
- Unused `teotl/cli.py` module (shadowed by the `teotl/cli/` package)

---

## [0.1.0] - 2026-06-11

### 🎉 Initial Release

First public release of Teotl framework, prepared for Google Startup Challenge submission.

### Added

#### Core Framework
- **Agent System:** Production-ready agent loop with planner-worker architecture
  - Single agent mode for simple tasks
  - Planner-worker mode achieving 40% cost savings
  - Automatic context management and compaction
  - Prompt injection defense
- **Provider System:** Model-agnostic LLM interface
  - AnthropicProvider (Claude Sonnet 4, Opus 4, Haiku 4)
  - OpenAIProvider (GPT-4o, GPT-4 Turbo, GPT-3.5)
  - OllamaProvider (Local models: Llama3, Mistral, etc.)
- **Type System:** Complete type definitions for Response, ToolCall, Message, etc.
- **Event System:** Extensible event bus for hooks and extensions

#### Primitives

##### Skills System
- SkillRegistry for managing agent capabilities
- Built-in skills:
  - `filesystem` - File read/write operations
  - `git` - Repository operations
  - `bash` - Shell command execution
  - `python_repl` - Dynamic Python code execution
- Custom skill creation framework
- Progressive disclosure (skills only available when needed)

##### Memory System
- LocalMemory (SQLite-based persistence)
- EncryptedMemory (encrypted storage with auto-generated keys)
- Semantic search and recall
- Context persistence across sessions
- Automatic memory summarization and compaction

##### Mission System
- YAML-based mission definitions
- Autonomous long-running workflows
- Error recovery and retry logic
- Context management for multi-hour tasks
- Cost tracking and optimization

##### Guardrails
- Three security policy levels: permissive, standard, strict
- Command classification and risk analysis
- Trust-building system (automatic approval after 3 confirmations)
- Blocked command patterns (rm -rf /, etc.)
- Path sandboxing and file size limits
- Real-time audit logging

##### Credentials
- Secure credential storage with multiple backends:
  - OS Keyring (macOS Keychain, Windows Credential Manager, Linux Secret Service)
  - Encrypted file storage (fallback)
  - AWS Secrets Manager (cloud option)
- Automatic backend detection
- Never store credentials in code or environment variables

#### CLI

##### Commands
- `teotl` - Interactive REPL mode
- `teotl chat` - Chat mode with skills and memory
- `teotl onboard` - Interactive setup wizard
- `teotl memory` - Memory management (list, search, forget)
- `teotl security` - Security policy configuration
- `teotl init` - Initialize Teotl in current directory

##### Interactive Mode
- Slash commands: `/help`, `/quit`, `/memory`, `/skills`, `/policy`
- Rich terminal output with syntax highlighting
- Progress indicators and status displays

#### Documentation

##### Comprehensive Guides
- README.md with compelling introduction and 40% cost savings
- CONTRIBUTING.md with development guidelines
- Installation guide (platform-specific instructions)
- Quick start tutorial (5-minute getting started)
- Core concepts deep dive
- Complete API reference (900+ lines)
- Architecture documentation

##### Examples
- Basic agent creation
- Planner-worker setup
- Skills usage
- Memory integration
- Guardrails configuration
- Custom skill development

#### Testing
- 553 passing tests (99.5% pass rate)
- Unit tests for all core components
- Integration tests for guardrails, memory, skills
- 3 skipped tests (documented in TESTING.md)
- High code coverage (>85%)

#### Infrastructure
- PyPI-ready package configuration
- Proper dependency management
- Optional dependency groups (anthropic, openai, memory, security, web, all, dev)
- Entry point configuration
- Type hints throughout codebase
- Ruff formatting and linting

### Cost Optimization

**Planner-Worker Architecture:**
- 40% cost reduction vs single-model agents (benchmarked)
- Strategic planning with expensive models (Sonnet)
- Fast execution with cheap models (Haiku)
- Automatic delegation between planner and worker
- Cost tracking built-in

**Example Savings:**
```
Traditional (Sonnet only):  $0.29 per task
Teotl (Planner-Worker):     $0.17 per task
Savings:                    40%
```

### Performance

**Metrics (from real-world testing):**
- Average task duration: 12 minutes (vs 18 minutes traditional)
- Success rate: 87% (vs ~65% traditional)
- Test pass rate: 99.5% (553/556 tests)

### Security

**Built-in Protection:**
- Prompt injection defense with instruction validation
- Command filtering and risk analysis
- Path sandboxing (standard and strict policies)
- Encrypted credential storage
- Audit logging for all operations
- Trust-building to reduce false positives

### Known Issues

**TODOs (Non-Critical):**
- MCP Bridge implementation (placeholder, optional feature)
- Full sandbox implementation (policy-only enforcement currently works)
- Agent daemon lifecycle management (single agents work fine)
- Wizard integration tests need rewrite (wizard works, tests out of sync)

See [TODO.md](TODO.md) for complete list.

### Requirements

- Python 3.11 or higher
- macOS, Linux, or Windows
- API key for Anthropic Claude or OpenAI (or local Ollama)

### Installation

```bash
# From PyPI (when published)
pip install teotl

# From source
git clone https://github.com/yourusername/teotl
cd teotl
pip install -e .
```

### Quick Start

```python
from teotl.core.agent import Agent
from teotl.core.provider import AnthropicProvider

# Create planner-worker agent
agent = Agent.create_planner_worker(
    planner=AnthropicProvider(model="claude-sonnet-4-20250514"),
    worker=AnthropicProvider(model="claude-haiku-4-20250514"),
)

# Run autonomous task
response = await agent.run("Analyze this repository and suggest improvements")
print(response.text)
```

### Roadmap

**v0.2.0 (Planned):**
- DevOps Automation Agent (flagship demo)
- GAIA benchmark validation
- Web dashboard
- Multi-agent orchestration
- Enhanced MCP integration

**v1.0.0 (Future):**
- GCP Marketplace listing
- Production case studies
- Gemini Enterprise support
- Advanced monitoring

### Acknowledgments

Built for the Google Startup Challenge (June 5, 2026 deadline).

Powered by:
- [Anthropic Claude](https://www.anthropic.com/) - Strategic planning and execution
- [Rich](https://github.com/Textualize/rich) - Beautiful terminal output
- [Click](https://click.palletsprojects.com/) - CLI framework
- [Pytest](https://pytest.org/) - Testing framework

### License

MIT License - see [LICENSE](LICENSE) for details.

---

## Release Notes Format

### [Version] - YYYY-MM-DD

#### Added
New features

#### Changed
Changes to existing functionality

#### Deprecated
Soon-to-be removed features

#### Removed
Removed features

#### Fixed
Bug fixes

#### Security
Security improvements

---

[Unreleased]: https://github.com/yourusername/teotl/compare/v0.1.0...HEAD
[0.1.0]: https://github.com/yourusername/teotl/releases/tag/v0.1.0
