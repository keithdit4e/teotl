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
| `recheck` | `0` | verification rounds after the agent says it's done (see below) |
| `snapshots` | `off` | `on` copies `/app` before commands touch it and adds restore tools (see below) |

Models are named `vendor/model`: `anthropic/...`, `openai/...`, `gemini/...` or
`ollama/...`, using the matching Teotl provider and its usual API key.

Many task images are built for x86; on Apple Silicon Docker runs them under
emulation, which works but is slower.

## Experiment: re-check before done

A harness change, not a prompt tip: with `--ak recheck=1`, when the agent says it's
done, the harness sends it back once to re-read the task, verify each requirement
in the environment (real files and state, not earlier output), fix anything that
isn't done, and answer again. The model doesn't decide whether to check.

It targets the kind of failure seen in `sanitize-git-repo`, where the agent stopped
after fixing one of three files. To measure it, run the same tasks several times
with and without it, guardrails on in both:

```bash
harbor run -d terminal-bench@2.0 ... -k 3 --ak recheck=0 -o jobs --job-name recheck-0
harbor run -d terminal-bench@2.0 ... -k 3 --ak recheck=1 -o jobs --job-name recheck-1
python summarize.py jobs/recheck-0 jobs/recheck-1
```

`summarize.py` shows the pass rate per task, what each setup cost, and how many
commands the agent ran while re-checking. Each trial's `teotl_summary.json` keeps
the first answer and the final one, so you can see what the re-check changed. Judge
it on tasks it wasn't tuned on: a gain only on the tasks you looked at when
designing it isn't a gain.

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

Claude Haiku 5.5, standard policy, 10 tasks (4 easy, 6 medium), Teotl 0.3.2
(2026-12-04). This was meant to be guardrails on vs off, but Teotl before 0.3.3
couldn't remove its guardrail hook, so **both runs had guardrails on**. They are
two runs of the same setup; the on/off comparison is still to be run.

| Task | Run 1 | Run 2 |
|---|---|---|
| cobol-modernization | pass | pass |
| db-wal-recovery | fail | fail |
| fix-git | pass | pass |
| git-leak-recovery | pass | pass |
| log-summary-date-ranges | pass | pass |
| nginx-request-logging | pass | pass |
| openssl-selfsigned-cert | pass | pass |
| overfull-hbox | pass | pass |
| prove-plus-comm | pass | pass |
| sanitize-git-repo | pass | fail |
| **Total** | **9/10, $0.081** | **8/10, $0.090** |

- **No command was stopped by the guardrails** in either run (20 trials).
- **Same setup, different scores:** `sanitize-git-repo` passed once and failed once
  (the model missed secrets in two of three files). That's the run-to-run variation
  any comparison has to beat, so use several runs per task.
- **`db-wal-recovery` is beyond Haiku here:** both times it opened the database
  before copying the damaged log file, and SQLite deleted the file.

What these runs found in Teotl: Haiku 5.5 had no price, so costs showed as $0 and
budget caps didn't work, and the standard policy blocked an agent deleting its own
scratch folder in `/tmp` (both fixed in 0.3.2); and `EventBus.off()` couldn't remove
a method handler, so guardrails couldn't be switched off (fixed in 0.3.3).
