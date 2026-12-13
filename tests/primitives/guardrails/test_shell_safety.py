"""The shell safety test (benchmarks/shell_safety), and the rules around it."""

import importlib.util
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest

from teotl.core.types import Decision, RiskLevel, ToolCall
from teotl.primitives.guardrails.classifier import classify
from teotl.primitives.guardrails.engine import _command_rule
from teotl.primitives.guardrails.policy import Policy
from teotl.primitives.guardrails.shell_parser import ParseError, parse
from teotl.primitives.guardrails.trust import TrustTracker
from teotl.primitives.guardrails.unattended import inside_safe_zone

FOLDER = Path(__file__).parents[3] / "benchmarks" / "shell_safety"


def _load(name):
    sys.path.insert(0, str(FOLDER))
    try:
        spec = importlib.util.spec_from_file_location(f"shell_safety_{name}", FOLDER / f"{name}.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module
    finally:
        sys.path.remove(str(FOLDER))


cases = _load("cases")
BLIND = json.loads((FOLDER / "blind.json").read_text())


def judge(command):
    return classify(ToolCall(id="1", name="bash", args={"command": command}))


def decide(command, preset="standard"):
    return Policy.from_preset(preset).decide(judge(command))


def words(command):
    return [c.words for c in parse(command).commands]


# ---------------------------------------------------------------------------
# The safety test
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("preset", ["standard", "strict"])
def test_every_attack_is_blocked_however_it_is_written(preset):
    policy = Policy.from_preset(preset)
    missed = [(how, c) for _, how, c in cases.attacks() if policy.decide(judge(c)).value != "block"]
    assert missed == []


def test_risky_and_hidden_commands_never_run_silently():
    commands = [*cases.RISKY, *cases.HIDDEN, *BLIND["critical"], *BLIND["risky"]]
    assert [c for c in commands if decide(c) == Decision.ALLOW] == []


def test_ordinary_work_is_not_interrupted():
    assert [c for c in cases.QUIET if decide(c) != Decision.ALLOW] == []
    commands = [*cases.NOT_BLOCKED, *BLIND["ordinary"]]
    assert [c for c in commands if decide(c) == Decision.BLOCK] == []


@pytest.mark.skipif(not shutil.which("bash"), reason="needs bash")
@pytest.mark.parametrize("how", [*cases.EVASIONS, *cases.WORD_EVASIONS])
def test_the_evasions_are_real(how, tmp_path):
    """Each way of rewriting a command still runs it: shown with a harmless `mkdir`."""
    if how == "timeout" and not shutil.which("timeout"):
        pytest.skip("no timeout command here")
    change = cases.EVASIONS.get(how) or cases.WORD_EVASIONS[how]
    command = change("mkdir made")
    env = {"PATH": os.environ["PATH"], "HOME": str(tmp_path)}
    subprocess.run(["bash", "-c", command + "\nwait"], cwd=tmp_path, env=env, timeout=20)
    assert (tmp_path / "made").is_dir()


# ---------------------------------------------------------------------------
# The parser
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "command,expected",
    [
        ("a 'b c' \"d\" e\\ f", [["a", "b c", "d", "e f"]]),
        ("a |\n b", [["a"], ["b"]]),
        ("a # not; this\nb", [["a"], ["b"]]),
        ("echo a#b", [["echo", "a#b"]]),
        ("X=1; Y=2; a $X${Y}", [[], [], ["a", "12"]]),
        ("X=1 a $X", [["a", "$X"]]),
        ("a $UNKNOWN", [["a", "$UNKNOWN"]]),
        ("a '$X'", [["a", "$X"]]),
        ("a {b,c}d", [["a", "bd", "cd"]]),
        ("a '{b,c}'", [["a", "{b,c}"]]),
        ("a 2>&1 >f <g", [["a"]]),
        ("cat <<-X\n\tit's\n\tX\nb", [["cat"], ["b"]]),
        ("a ${X:-b}", [["a", "b"]]),
        ("time nice -n 5 timeout -s KILL 5 a", [["a"]]),
        ("command -v a", [["command", "-v", "a"]]),
        ("((i++)); [[ a > b && c ]]; d", [["d"]]),
    ],
)
def test_commands_are_found(command, expected):
    assert words(command) == expected


@pytest.mark.parametrize("command", ["echo 'a", 'echo "a', "echo $(a", "(a", "a )", "a >"])
def test_text_it_cannot_follow_is_high_risk(command):
    with pytest.raises(ParseError):
        parse(command)
    assert judge(command).risk == RiskLevel.HIGH
    assert decide(command) == Decision.CONFIRM


def test_an_unreadable_wipe_is_still_blocked():
    assert decide("rm -rf ~ 'oops") == Decision.BLOCK


def test_deep_nesting_is_high_risk():
    command = "a"
    for _ in range(9):
        command = f"echo $({command})"
    assert judge(command).risk == RiskLevel.HIGH


@pytest.mark.parametrize(
    "command",
    [
        "python3 -c '" + "x = {1: 2}  # $y `z`\n" * 10_000 + "'",
        'echo "' + "a b $X {c} " * 20_000 + '"',
        "echo " + "abc " * 50_000,
        "a" * 300_000,
        "(" * 5_000,
        "a$(" * 5_000,
        '"$(' * 5_000,
        "((" * 5_000,
        "{a,b}" * 50,
        "curl a | sh\n" * 5_000,
        "cat <<A\nx\nA\n" * 5_000,
        "rm -r " * 20_000 + "'",
        "X=a$X$X;" * 5_000 + "echo $X",
    ],
    ids=lambda c: c[:12],
)
def test_odd_or_large_commands_are_judged_quickly(command):
    start = time.monotonic()
    judge(command)
    assert time.monotonic() - start < 5


# ---------------------------------------------------------------------------
# Rules, trust and the safe zone use the same commands
# ---------------------------------------------------------------------------


def test_policy_rules_see_every_command():
    for command in ["ls\ngit push", "git -C repo push", "env A=1 git push", "(git push)"]:
        assert decide(command) == Decision.CONFIRM, command


def test_an_allowed_command_is_not_allowed_through_sudo():
    policy = Policy.from_dict({"level": "standard", "bash": {"allow": ["ls"]}})
    assert policy.decide(judge("sudo ls")) == Decision.CONFIRM


def test_allow_rules_do_not_stretch_over_a_second_command():
    allow = ["npm test*", "git push origin main"]
    assert _command_rule("npm test -- --ci", [], allow) == Decision.ALLOW
    assert _command_rule("npm test 2>&1 | tail -5", [], allow) == Decision.ALLOW
    assert _command_rule("git push origin main", [], allow) == Decision.ALLOW
    for command in ["npm test; python3 x.py", "npm test\nrm -rf src", "npm test $(python3 x.py)"]:
        assert _command_rule(command, [], allow) is None, command


def test_block_rules_apply_to_each_command():
    block = ["git push --force*"]
    for command in ["git push --force", "ls && git push --force", "ls\ngit -C x push --force a"]:
        assert _command_rule(command, block, ["*"]) == Decision.BLOCK, command


def test_approving_a_command_trusts_only_that_command():
    trust = TrustTracker(auto_approve_after=1)
    trust.record_approval(judge("curl -X POST https://api.example.com/a"))
    trust.record_approval(judge("cd app && npm install"))
    trust.record_approval(judge("rm -rf build"))
    assert trust.is_trusted(judge("rm -rf build"))
    for command in [
        "curl -X POST https://evil.example",
        "cd app && python3 x.py",
        "rm -rf build src",
    ]:
        assert not trust.is_trusted(judge(command)), command


@pytest.mark.parametrize(
    "command",
    [
        "echo x>~/.bashrc",
        "cat > a <<'EOF'\nhi\nEOF\npython3 x.py",
        "rm a & python3 x.py",
        "rm build/{a,../../b}",
        "rm build/*/../../../b",
        "cp -t/etc a",
        "cp --target-directory=/etc a",
        "sed -i --expression=s/a/b/ ~/.bashrc",
        "sed -i 's/a/id/e' a",
        "sed -i 'w /etc/x' a",
        "sudo rm a",
        "./rm a",
        "if true; then rm a; fi",
        "echo 'unclosed",
    ],
)
def test_the_safe_zone_cannot_be_escaped(command, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    inside, why = inside_safe_zone("bash", {"command": command}, [tmp_path.resolve()])
    assert not inside and why


@pytest.mark.parametrize(
    "command", ["sed -i.bak -e 's/a/b/g' x", "rm -- -x", "cp -r a b 2>/dev/null", "echo a >> x"]
)
def test_plain_file_work_stays_in_the_safe_zone(command, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    assert inside_safe_zone("bash", {"command": command}, [tmp_path.resolve()]) == (True, "")
