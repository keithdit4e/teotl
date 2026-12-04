"""Compare Harbor jobs run with the Teotl agent, task by task.

    python summarize.py jobs/guardrails-on jobs/guardrails-off

For each job: how often each task passed (over all its runs), tool calls and cost,
commands run during re-check rounds, and every command Teotl's guardrails stopped.
"""

from __future__ import annotations

import json
import sys
from collections import defaultdict
from pathlib import Path


def trial_rows(job: Path) -> list[dict]:
    rows = []
    for trial in sorted(p for p in job.iterdir() if p.is_dir() and "__" in p.name):
        result = json.loads((trial / "result.json").read_text())
        verifier = result.get("verifier_result") or {}
        reward = (verifier.get("rewards") or {}).get("reward", verifier.get("reward"))
        summaries = list(trial.rglob("teotl_summary.json"))
        summary = json.loads(summaries[0].read_text()) if summaries else {}
        rows.append(
            {
                "task": trial.name.split("__")[0],
                "passed": reward == 1.0,
                "error": (result.get("exception_info") or {}).get("exception_type", ""),
                "tool_calls": summary.get("tool_calls", 0),
                "recheck_commands": summary.get("recheck_commands", 0),
                "cost": summary.get("cost_usd") or 0.0,
                "blocked": summary.get("blocked", []),
            }
        )
    return rows


def main(jobs: list[str]) -> None:
    for job in map(Path, jobs):
        rows = trial_rows(job)
        by_task: dict[str, list[dict]] = defaultdict(list)
        for row in rows:
            by_task[row["task"]].append(row)
        passed = sum(r["passed"] for r in rows)
        cost = sum(r["cost"] for r in rows)
        rate = passed / len(rows) if rows else 0
        print(f"\n{job.name}: {passed}/{len(rows)} runs passed ({rate:.0%}), ${cost:.3f}")
        for task, runs in sorted(by_task.items()):
            ok = sum(r["passed"] for r in runs)
            calls = sum(r["tool_calls"] for r in runs) / len(runs)
            recheck = sum(r["recheck_commands"] for r in runs) / len(runs)
            errors = ", ".join(sorted({r["error"] for r in runs if r["error"]}))
            line = f"  {task:30} {ok}/{len(runs)}  calls={calls:4.1f}"
            line += f"  recheck_cmds={recheck:3.1f}" if recheck else ""
            line += f"  ${sum(r['cost'] for r in runs):.4f}"
            print(line + (f"  errors: {errors}" if errors else ""))
            for b in (b for r in runs for b in r["blocked"]):
                command = str(b["call"].get("command", "")).replace("\n", " ")[:120]
                print(f"      stopped: {command}\n               {b['reason'][:120]}")


if __name__ == "__main__":
    if len(sys.argv) < 2:
        sys.exit(__doc__)
    main(sys.argv[1:])
