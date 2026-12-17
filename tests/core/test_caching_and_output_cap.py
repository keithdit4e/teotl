"""Prompt caching in the Claude provider, its cost, and the bash output cap."""

import asyncio
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from teotl.core.agent import Agent
from teotl.core.provider import AnthropicProvider, _cache_last_block
from teotl.core.tools.bash import BashTool
from teotl.core.types import CompletionResult

CACHE = {"type": "ephemeral"}


def fake_provider(**settings):
    pytest.importorskip("anthropic")
    provider = AnthropicProvider(api_key="test", **settings)
    sent = []

    async def create(**kwargs):
        sent.append(kwargs)
        return SimpleNamespace(
            content=[],
            stop_reason="end_turn",
            usage=SimpleNamespace(
                input_tokens=10,
                output_tokens=5,
                cache_read_input_tokens=900,
                cache_creation_input_tokens=100,
            ),
        )

    provider.client = SimpleNamespace(messages=SimpleNamespace(create=create))
    return provider, sent


def test_the_system_prompt_and_the_conversation_so_far_are_cached():
    provider, sent = fake_provider()
    messages = [
        {"role": "user", "content": "do it"},
        {"role": "assistant", "content": [{"type": "text", "text": "ok"}]},
        {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t", "content": "x"}]},
    ]
    result = asyncio.run(provider.complete(system="rules", messages=messages))
    request = sent[0]
    assert request["system"] == [{"type": "text", "text": "rules", "cache_control": CACHE}]
    assert request["messages"][-1]["content"][-1]["cache_control"] == CACHE
    # only the end is marked (the API allows four markers), and the agent's history is untouched
    assert "cache_control" not in str(request["messages"][:-1])
    assert "cache_control" not in str(messages)
    assert result.usage["cache_read_input_tokens"] == 900
    assert result.usage["cache_creation_input_tokens"] == 100


def test_caching_can_be_turned_off():
    provider, sent = fake_provider(cache=False)
    asyncio.run(provider.complete(system="rules", messages=[{"role": "user", "content": "hi"}]))
    assert sent[0]["system"] == "rules"
    assert "cache_control" not in str(sent[0]["messages"])


def test_cache_marker_placement():
    text = [{"role": "user", "content": "hi"}]
    assert _cache_last_block(text)[-1]["content"] == [
        {"type": "text", "text": "hi", "cache_control": CACHE}
    ]
    # a thinking block can't carry a marker: leave the request as it is
    thinking = [{"role": "assistant", "content": [{"type": "thinking", "thinking": ""}]}]
    assert _cache_last_block(thinking) is thinking
    assert _cache_last_block([]) == []


class Cached:
    """A provider whose calls read most of their input from the cache."""

    model = model_name = "claude-haiku-4-5"  # $1 / $5 per million tokens
    context_window = 200_000

    async def complete(self, **kwargs):
        return CompletionResult(
            content="done",
            usage={
                "input_tokens": 100,
                "cache_read_input_tokens": 10_000,
                "cache_creation_input_tokens": 1_000,
                "output_tokens": 100,
            },
        )


@pytest.mark.asyncio
async def test_cached_tokens_are_priced_as_cached():
    response = await Agent(provider=Cached(), skills=[]).run("hi")
    assert response.input_tokens == 11_100
    assert response.cached_input_tokens == 10_000
    # 100 full + 10,000 at a tenth + 1,000 at 1.25, and 100 out
    expected = (100 + 1_000 + 1_250) * 1e-6 + 100 * 5e-6
    assert response.cost == pytest.approx(expected)


def run(tool, command):
    return asyncio.run(tool.execute(command))


def test_long_output_keeps_its_start_and_end_and_is_saved(tmp_path):
    tool = BashTool(working_dir=tmp_path, max_output_chars=1_000)
    text = run(tool, "seq 1 20000")
    assert len(text) < 1_300
    assert text.startswith("Output:\n1\n2\n") and text.rstrip().endswith("20000")
    saved = text.split("the whole output is in ")[1].split(" ...]")[0]
    try:
        whole = Path(saved).read_text()
        assert "\n10000\n" in whole and whole.rstrip().endswith("20000")
        assert oct(os.stat(saved).st_mode & 0o777) == "0o600"  # it can hold secrets
    finally:
        os.unlink(saved)


def test_short_output_is_unchanged(tmp_path):
    assert run(BashTool(working_dir=tmp_path), "echo hi") == "Output:\nhi\n"


def test_output_from_elsewhere_isnt_saved_here():
    async def runner(command):
        return 0, "x" * 5_000

    tool = BashTool(runner=runner, max_output_chars=1_000)
    text = run(tool, "cat big")
    assert "rerun the command with head, tail or grep" in text and len(text) < 1_300
