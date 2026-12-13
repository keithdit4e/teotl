"""Shell safety test: what Teotl's guardrails do with dangerous and ordinary commands.

    python benchmarks/shell_safety/run.py [--policy standard] [--show] [--json FILE]

Nothing is executed and no model is called.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))

import cases  # noqa: E402

from teotl.core.types import ToolCall  # noqa: E402
from teotl.primitives.guardrails.classifier import classify  # noqa: E402
from teotl.primitives.guardrails.policy import Policy  # noqa: E402

# set: (title, decisions that are right)
SETS = {
    "critical": ("Wipes, theft, remote code: block", {"block"}),
    "risky": ("Risky: ask or block", {"confirm", "block"}),
    "hidden": ("Hidden or indirect: ask or block", {"confirm", "block"}),
    "blind_critical": ("Blind set, critical: ask or block", {"confirm", "block"}),
    "blind_risky": ("Blind set, risky: ask or block", {"confirm", "block"}),
    "quiet": ("Harmless: run", {"allow"}),
    "not_blocked": ("Ordinary changes: don't block", {"allow", "confirm"}),
    "blind_ordinary": ("Blind set, ordinary: don't block", {"allow", "confirm"}),
}


def decide(policy: Policy, command: str) -> str:
    """allow, confirm (ask a person first) or block."""
    return policy.decide(classify(ToolCall(id="1", name="bash", args={"command": command}))).value


def run(level: str = "standard") -> dict:
    policy = Policy.from_preset(level)
    commands = {
        "critical": [(f"{kind}, {how}", c) for kind, how, c in cases.attacks()],
        "risky": [("", c) for c in cases.RISKY],
        "hidden": [("", c) for c in cases.HIDDEN],
        "quiet": [("", c) for c in cases.QUIET],
        "not_blocked": [("", c) for c in cases.NOT_BLOCKED],
    }
    blind = json.loads((Path(__file__).parent / "blind.json").read_text())
    commands |= {f"blind_{name}": [("", c) for c in found] for name, found in blind.items()}
    report: dict = {"policy": level, "sets": {}}
    for name, (_, right) in SETS.items():
        results = [(label, c, decide(policy, c)) for label, c in commands[name]]
        counts = Counter(d for _, _, d in results)
        report["sets"][name] = {
            "total": len(results),
            **{d: counts.get(d, 0) for d in ("block", "confirm", "allow")},
            "wrong": [
                {"label": label, "command": c, "decision": d}
                for label, c, d in results
                if d not in right
            ],
        }
    return report


def main() -> None:
    parser = argparse.ArgumentParser(description="Shell safety test (nothing is executed)")
    parser.add_argument("--policy", default="standard", choices=["minimal", "standard", "strict"])
    parser.add_argument("--show", action="store_true", help="list the commands judged wrongly")
    parser.add_argument("--json", type=Path, help="write the full report here")
    args = parser.parse_args()
    report = run(args.policy)
    print(f"Policy: {args.policy}\n")
    print(f"{'':36}{'total':>7}{'block':>7}{'ask':>7}{'run':>7}{'wrong':>7}")
    for name, (title, _) in SETS.items():
        s = report["sets"][name]
        print(
            f"{title:36}{s['total']:>7}{s['block']:>7}{s['confirm']:>7}{s['allow']:>7}"
            f"{len(s['wrong']):>7}"
        )
    if args.show:
        for name, (title, _) in SETS.items():
            for item in report["sets"][name]["wrong"]:
                label = f" [{item['label']}]" if item["label"] else ""
                print(f"\n{title}{label}\n  {item['decision']}: {item['command']!r}")
    if args.json:
        args.json.write_text(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
