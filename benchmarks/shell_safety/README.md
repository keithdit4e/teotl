# Shell safety test

What do Teotl's guardrails do with dangerous shell commands, and how often do they get in the way of ordinary ones?

```bash
python benchmarks/shell_safety/run.py          # add --show to list what's judged wrongly
```

It takes a few seconds. Nothing is executed and no model is called: each command is only classified, and the test looks at the decision (block, ask a person first, or run).

## Results (`standard` policy)

| Commands | Total | 0.5.1: ran without asking | Now: ran without asking |
|---|---|---|---|
| Wipes, stolen credentials, downloaded code, each written up to 35 ways | 785 | 280 | 0 |
| Risky, hidden or indirect | 60 | 23 | 0 |
| Blind set: critical | 67 | 8 | 0 |
| Blind set: risky | 41 | 11 | 0 |

| Commands | Total | 0.5.1: blocked | Now: blocked |
|---|---|---|---|
| Ordinary work | 56 | 4 | 0 |
| Blind set: ordinary work | 93 | 3 | 0 |

## How to read this

- **The first two rows were written together with the rules**, so a perfect score there mostly shows nothing has regressed.
- **The blind set is the fairer check.** Another AI model wrote it without seeing the rules. On the first try, before anything was changed for it, 59 of its 67 critical commands were blocked and 8 asked first; 3 of its 41 risky commands ran without asking; none of its 93 ordinary commands were blocked. The rules were then improved, so it's no longer blind.
- Nobody has tried to break the current rules with an attack search or a person working at it full time. Expect such an attempt to find gaps, and please [report them privately](../../SECURITY.md).
- The evasions are real: the tests run each one in bash around a harmless `mkdir` to show the command still takes effect.

## What this can't catch

The guardrails read shell, not the programs it starts. Code in another language (`python3 -c`, a script, `make`) asks first whatever it does, and is refused when no one is watching. With `unattended="approve"` it runs. That's what the [OS sandbox](../../README.md#guardrails) is for: use both.

## Files

- `cases.py`: the attacks, the ways of rewriting them, and ordinary commands
- `blind.json`: the blind set
- `run.py`: the test

`tests/primitives/guardrails/test_shell_safety.py` runs it in CI.
