"""compact_tools: extra tools offered through more_tools / use_tool."""

import pytest

from teotl.core.agent import Agent
from teotl.core.tools.compact import EXTRA_TOOLS, summary
from tests.core.test_custom_tools_and_skills import (
    RecordingUI,
    ScriptedProvider,
    call,
    tool_results,
)


def sent_names(provider, turn=0):
    return [t.name for t in provider.calls[turn]["tools"]]


def email_agent(provider, risk="low", **kwargs):
    sent = []
    agent = Agent(provider=provider, skills=[], compact_tools=["send_email"], **kwargs)
    agent.register_tool(
        "send_email",
        "Send an email. Use it only when asked.",
        lambda to: sent.append(to) or f"sent to {to}",
        {"type": "object", "properties": {"to": {"type": "string"}}, "required": ["to"]},
        risk=risk,
    )
    return agent, sent


@pytest.mark.asyncio
async def test_extra_tools_are_listed_not_sent(tmp_path):
    provider = ScriptedProvider()
    agent = Agent(
        provider=provider,
        skills=[],
        edit_tool=True,
        jobs=True,
        compact_tools=True,
        workdir=str(tmp_path),
    )
    await agent.run("hi")

    names = sent_names(provider)
    assert names == ["bash", "more_tools", "use_tool"]
    listing = provider.calls[0]["tools"][1].description
    for tool in ("edit_file", "start_job", "wait_job"):
        assert f"- {tool}: " in listing


@pytest.mark.asyncio
async def test_without_compact_tools_every_schema_is_sent(tmp_path):
    provider = ScriptedProvider()
    await Agent(provider=provider, skills=[], edit_tool=True, workdir=str(tmp_path)).run("hi")
    assert sent_names(provider) == ["bash", "edit_file"]


@pytest.mark.asyncio
async def test_more_tools_shows_a_tools_arguments():
    provider = ScriptedProvider(call("more_tools", name="send_email"))
    agent, _ = email_agent(provider)
    await agent.run("what can you do?")

    text = tool_results(provider, 1)[0]["content"]
    assert "Send an email" in text
    assert '"to"' in text


@pytest.mark.asyncio
async def test_use_tool_runs_the_real_tool():
    provider = ScriptedProvider(call("use_tool", name="send_email", args={"to": "a@b.c"}))
    agent, sent = email_agent(provider)
    response = await agent.run("email a@b.c")

    assert sent == ["a@b.c"]
    assert tool_results(provider, 1)[0]["content"] == "sent to a@b.c"
    # Recorded as the tool that actually ran
    assert response.tool_calls_made[0].name == "send_email"


@pytest.mark.asyncio
async def test_a_direct_call_to_a_hidden_tool_still_works():
    provider = ScriptedProvider(call("send_email", to="a@b.c"))
    agent, sent = email_agent(provider)
    await agent.run("email a@b.c")
    assert sent == ["a@b.c"]


@pytest.mark.asyncio
@pytest.mark.parametrize("risk,confirmations,ran", [("medium", 1, True), ("critical", 0, False)])
async def test_guardrails_judge_the_real_tool(risk, confirmations, ran):
    provider = ScriptedProvider(call("use_tool", name="send_email", args={"to": "a@b.c"}))
    agent, sent = email_agent(provider, risk=risk, policy="standard")
    ui = RecordingUI(approve=True)
    await agent.run("email a@b.c", ui=ui)

    assert len(ui.confirmations) == confirmations
    assert bool(sent) == ran
    if confirmations:
        assert "send_email" in ui.confirmations[0]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "args,error",
    [
        ({"name": "rm_everything", "args": {}}, "No extra tool named 'rm_everything'"),
        ({"name": "bash", "args": {"command": "ls"}}, "No extra tool named 'bash'"),
        ({"name": "send_email", "args": "a@b.c"}, "args must be an object"),
    ],
)
async def test_use_tool_refuses_what_it_does_not_offer(args, error):
    provider = ScriptedProvider(call("use_tool", **args))
    agent, sent = email_agent(provider)
    await agent.run("go")

    result = tool_results(provider, 1)[0]
    assert result["is_error"]
    assert error in result["content"]
    assert sent == []


@pytest.mark.asyncio
async def test_the_tool_list_stays_the_same_between_calls():
    # Prompt caching needs the same tools on every call
    provider = ScriptedProvider(
        call("more_tools", name="send_email"),
        call("use_tool", name="send_email", args={"to": "a@b.c"}),
    )
    agent, _ = email_agent(provider)
    await agent.run("email a@b.c")

    assert len(provider.calls) == 3
    first = provider.calls[0]["tools"]
    assert all(c["tools"] == first for c in provider.calls)


def test_every_feature_tool_is_an_extra(tmp_path):
    agent = Agent(
        provider=ScriptedProvider(),
        skills=[],
        snapshots=[str(tmp_path)],
        edit_tool=True,
        jobs=True,
        terminals=True,
        view_image=True,
        python_session=True,
        workdir=str(tmp_path),
    )
    features = {t.name for t in agent._tools} - {"bash", "load_skill"}
    assert features == set(EXTRA_TOOLS)


@pytest.mark.parametrize(
    "text,expected",
    [
        ("Run a command. It returns output.", "Run a command"),
        ("Line one\nline two", "Line one line two"),
        ("x" * 200, "x" * 67 + "..."),
        ("Look at an image (PNG, JPEG): a chart", "Look at an image"),
    ],
)
def test_summary(text, expected):
    assert summary(text) == expected
