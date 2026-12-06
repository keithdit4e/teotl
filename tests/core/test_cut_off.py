"""A response cut off at the output limit isn't a final answer, and isn't run."""

from types import SimpleNamespace

import pytest

from teotl.core.agent import CUT_OFF_NOTE, MAX_CUT_OFFS, Agent
from teotl.core.provider import AnthropicProvider
from teotl.core.types import CompletionResult, ToolCall


class Scripted:
    model = model_name = "scripted"
    context_window = 200_000

    def __init__(self, *results):
        self.results = list(results)
        self.messages = []

    async def complete(self, messages=None, **kwargs):
        self.messages.append([dict(m) for m in messages or []])
        return self.results.pop(0) if self.results else CompletionResult(content="final")


def cut_off(*tool_calls):
    return CompletionResult(tool_calls=list(tool_calls), done=not tool_calls, truncated=True)


@pytest.mark.asyncio
async def test_a_cut_off_response_is_retried_not_taken_as_the_answer():
    provider = Scripted(cut_off(), CompletionResult(content="real answer"))
    response = await Agent(provider=provider, skills=[]).run("write a big file")
    assert response.text == "real answer"
    retry = provider.messages[1][-1]  # the user turn, with the note added
    assert retry["role"] == "user"
    assert retry["content"][-1] == {"type": "text", "text": CUT_OFF_NOTE}


@pytest.mark.asyncio
async def test_a_tool_call_in_a_cut_off_response_doesnt_run():
    ran = []
    provider = Scripted(
        cut_off(ToolCall(id="t1", name="note", args={"text": "half a fi"})),
        CompletionResult(content="done"),
    )
    agent = Agent(provider=provider, skills=[])
    agent.register_tool(
        "note", "Write a note", lambda text: ran.append(text) or "ok", {"type": "object"}
    )
    response = await agent.run("go")
    assert ran == [] and response.tool_calls_made == []
    assert response.text == "done"


@pytest.mark.asyncio
async def test_the_note_follows_tool_results():
    provider = Scripted(
        CompletionResult(tool_calls=[ToolCall(id="t1", name="note", args={})], done=False),
        cut_off(),
    )
    agent = Agent(provider=provider, skills=[])
    agent.register_tool("note", "Write a note", lambda: "ok", {"type": "object"})
    await agent.run("go")
    last = provider.messages[2][-1]["content"]
    assert last[0]["type"] == "tool_result" and last[-1]["text"] == CUT_OFF_NOTE


@pytest.mark.asyncio
async def test_it_stops_after_too_many_cut_offs_in_a_row():
    provider = Scripted(*[cut_off() for _ in range(MAX_CUT_OFFS + 1)])
    response = await Agent(provider=provider, skills=[]).run("go")
    assert response.text.startswith(f"Stopped: {MAX_CUT_OFFS + 1} responses in a row")
    assert len(provider.messages) == MAX_CUT_OFFS + 1


def test_anthropic_provider_sets_a_timeout_and_reads_the_stop_reason(monkeypatch):
    pytest.importorskip("anthropic")
    provider = AnthropicProvider(api_key="test", timeout=42.0, max_retries=5)
    assert provider.client.timeout == 42.0 and provider.client.max_retries == 5
    assert provider.max_tokens == 16_000

    async def create(**kwargs):
        return SimpleNamespace(
            content=[],
            stop_reason="max_tokens",
            usage=SimpleNamespace(input_tokens=1, output_tokens=16_000),
        )

    provider.client = SimpleNamespace(messages=SimpleNamespace(create=create))
    import asyncio

    result = asyncio.run(provider.complete(messages=[{"role": "user", "content": "x"}]))
    assert result.truncated
