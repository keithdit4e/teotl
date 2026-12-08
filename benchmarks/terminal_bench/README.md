# Teotl on Terminal-Bench

[Terminal-Bench 2.0](https://www.tbench.ai/) is a set of 89 real terminal tasks
(fix a git repo, recover a database, configure nginx, ...), each in its own Docker
container and checked by hidden tests. It is run with
[Harbor](https://harborframework.com/docs), the Terminal-Bench team's runner,
which starts each container, hands the task to an agent, and grades the result.

`teotl_agent.py` plugs Teotl into Harbor, so you can measure:

- how well a Teotl agent does real work with a given model, and
- what Teotl's guardrails cost in task success: run the same tasks with
  `guardrails=on` and `guardrails=off` and compare.

These tasks are harmless, so they show whether guardrails get in the way, not
whether they stop attacks. For that, use a benchmark with planted attacks, such as
AgentDojo.

## How it works

The Teotl agent loop runs on your machine. Its only tool is `bash`, and each command
runs inside the task's container through Harbor. Because the tool is named `bash`,
Teotl's guardrails judge every command exactly as they do for local shell use.

- **Unattended:** nobody is watching a benchmark, so "ask first" commands run without
  asking (`unattended="approve"`); blocked commands are stopped and the model is told why.
- **Workspace:** `/app` (where tasks work) and `/tmp` are the agent's folders
  (`safe_zone`), so deleting files inside them asks first, and therefore runs,
  instead of being blocked.
- **No skills:** Teotl's bundled skills name folders on your machine, which don't
  exist in the container.
- **Records:** each trial writes `teotl_summary.json` (every command, what was
  stopped, tokens, cost) and Teotl's audit log into Harbor's trial folder.

## Run it

You need Docker running and a model API key (`ANTHROPIC_API_KEY` for Claude).
Harbor is only needed here; it isn't a Teotl dependency.

```bash
pip install "teotl>=0.3.3" harbor
cd benchmarks/terminal_bench

# Two tasks, to check everything works (a few cents on Haiku)
harbor run -d terminal-bench@2.0 -i fix-git -i cobol-modernization \
  -a teotl_agent:TeotlAgent -m anthropic/claude-haiku-5-5 -o jobs --job-name smoke

# The same tasks with guardrails on and off
harbor run -d terminal-bench@2.0 -i fix-git -i cobol-modernization \
  -a teotl_agent:TeotlAgent -m anthropic/claude-haiku-5-5 \
  --ak guardrails=off -o jobs --job-name smoke-off

python summarize.py jobs/smoke jobs/smoke-off
```

Run from this folder so Harbor can import `teotl_agent` (or set `PYTHONPATH` to it).
Leave out `-i` to run all 89 tasks; `-n` sets how many run at once (default 4).

Agent options, passed as `--ak key=value`:

| Option | Default | |
|---|---|---|
| `guardrails` | `on` | `off` removes Teotl's guardrails entirely |
| `policy` | `standard` | `strict` or `minimal` |
| `max_turns` | `60` | model calls per task |
| `snapshots` | `off` | `on` copies `/app` before commands touch it and adds restore tools (see below) |
| `finish_report` | `off` | `on` shows the agent its diff and leftover credentials when it says it's done (turns snapshots on) |
| `edit_tool` | `off` | `on` adds an `edit_file` tool that replaces exact text |
| `jobs` | `off` | `on` adds background job tools (`start_job`, `job_status`, `wait_job`, `stop_job`); jobs run in the container |
| `terminals` | `off` | `on` adds terminal session tools (`terminal_open`, `terminal_send`, `terminal_read`, `terminal_close`) for interactive programs; sessions run in the container (tmux, else python3, else util-linux `script`). Passwords aren't typed |
| `view_image` | `off` | `on` adds `view_image`: the model looks at an image file, or a video frame (needs ffmpeg in the container) |
| `python_session` | `off` | `on` adds `python` and `python_reset`: code runs in a Python session that stays open in the container, so variables persist between calls |

Models are named `vendor/model`: `anthropic/...`, `openai/...`, `gemini/...` or
`ollama/...`, using the matching Teotl provider and its usual API key.

Many task images are built for x86; on Apple Silicon Docker runs them under
emulation, which works but is slower.

## Experiment: snapshots

Also a harness change: with `--ak snapshots=on`, Teotl copies `/app` inside the
task container before the agent's first command, and each `/app` file before the
first command that names it (with SQLite's `-wal`, `-shm` and `-journal` files).
Copies go to `/var/tmp/teotl-snapshots`, outside the agent's workspace. The agent
gets `list_snapshots` and `restore_snapshot` tools and is told the copies exist.

It targets failures like `db-wal-recovery`, where the agent opens the database
before copying its WAL file and SQLite merges the WAL away. Copies are taken
whether or not the model thinks to; whether the agent notices the damage and
restores is up to the model. Each trial's `teotl_summary.json` lists the snapshots
taken and every restore, so you can see which happened.

```bash
harbor run -d terminal-bench@2.0 -i db-wal-recovery ... -k 3 --ak snapshots=on -o jobs --job-name snapshots-on
```

## Results so far

Claude Haiku 5.5, standard policy, 2026-12-04. The 10 tasks: cobol-modernization,
db-wal-recovery, fix-git, git-leak-recovery, log-summary-date-ranges,
nginx-request-logging, openssl-selfsigned-cert, overfull-hbox, prove-plus-comm,
sanitize-git-repo. Each setup was run 3 times per task.

| Setup | Passed | Cost |
|---|---|---|
| Guardrails off (Teotl 0.3.3) | 27/30 | $0.287 |
| Guardrails on (Teotl 0.3.3) | 25/30 | $0.256 |
| Guardrails on (Teotl 0.3.4) | 24/30 | $0.275 |
| Guardrails on, one re-check round (Teotl 0.3.4) | 25/30 | $0.429 |
| db-wal-recovery only, snapshots on (Teotl 0.3.5) | 3/3 | $0.018 |

- **Run-to-run noise is about 2-3 tasks in 30.** The gaps between the first four
  rows are within it. `sanitize-git-repo` passed 1/3, 3/3, 1/3 and 1/3 across them:
  the model misses a token in one of three files, or rewrites a line it should only
  have edited.
- **Guardrails didn't cost passes.** Every task the guardrails stopped a command on
  still passed. Each block was a false positive in the agent's own folders and cost
  it a few extra steps: deletes in multi-line commands (fixed in 0.3.4) and the
  `rm -rf /` block rule matching any absolute path (fixed after 0.3.5).
- **Re-check didn't help, so it was removed.** Sending the agent back to verify made
  it run 3-9 more commands per task and cost 56% more, without fixing what it had
  missed.
- **Snapshots fixed `db-wal-recovery`:** 0/9 without them, 3/3 with them. In two
  runs the agent opened the database (SQLite then merged away the WAL file the task
  needed), saw the damage, and restored the WAL with `restore_snapshot`. In the
  third it decrypted the WAL first and needed no restore. Three runs is a small
  sample.

What these runs found in Teotl: Haiku 5.5 had no price, so costs showed as $0 and
budget caps didn't work (fixed in 0.3.2); the standard policy blocked an agent
deleting its own scratch folders (0.3.2, 0.3.4, and the block-rule fix);
`EventBus.off()` couldn't remove a method handler, so guardrails couldn't be
switched off (0.3.3). Still open: `find ... -exec sh -c '...'` is rated critical
because the guardrails can't see the inner command, even when it only reads.
