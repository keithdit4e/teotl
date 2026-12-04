"""Compare Harbor jobs run with the Teotl agent, task by task.

    python summarize.py jobs/guardrails-on jobs/guardrails-off

For each job: whether each task passed, how many tool calls it took, what it cost,
and every command Teotl's guardrails stopped.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path


def trial_rows(job: Path) -> list[dict]:
    rows = []
    for trial in sorted(p for p in job.iterdir() if p.is_dir() and "__" in p.name):
        result = json.loads((trial / "result.json").read_text())
        verifier = result.get("verifier_result") or {}
        reward = (verifier.get("rewards") or {}).get("reward", verifier.get("reward"))
        summaries = list(trial.rglob("teotl_summary.json"))
        summary = json.loads(summaries[0].read_text()) if summaries else {}
        error = (result.get("exception_info") or {}).get("exception_type", "")
        rows.append(
            {
                "task": trial.name.split("__")[0],
                "passed": reward == 1.0,
                "error": error,
                "tool_calls": summary.get("tool_calls", 0),
                "cost": summary.get("cost_usd") or 0.0,
                "blocked": summary.get("blocked", []),
            }
        )
    return rows


def main(jobs: list[str]) -> None:
    for job in map(Path, jobs):
        rows = trial_rows(job)
        passed = sum(r["passed"] for r in rows)
        cost = sum(r["cost"] for r in rows)
        print(f"\n{job.name}: {passed}/{len(rows)} passed, ${cost:.3f}")
        for r in rows:
            mark = "pass" if r["passed"] else f"FAIL {r['error']}".strip()
            print(f"  {r['task']:30} {mark:10} calls={r['tool_calls']:<3} ${r['cost']:.4f}")
            for b in r["blocked"]:
                command = str(b["call"].get("command", "")).replace("\n", " ")[:120]
                print(f"      stopped: {command}\n               {b['reason'][:120]}")


if __name__ == "__main__":
    if len(sys.argv) < 2:
        sys.exit(__doc__)
    main(sys.argv[1:])
