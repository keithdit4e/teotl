"""Approving a tool call says nothing about the same tool with other arguments."""

from __future__ import annotations

import pytest

from teotl.core.types import EventResult, ToolCall
from teotl.primitives.guardrails import GuardrailEngine


class CountingUI:
    """A person who approves everything, and how often they were asked."""

    unattended = False

    def __init__(self) -> None:
        self.asked = 0

    async def confirm(self, message: str, *, title: str = "") -> bool:
        self.asked += 1
        return True


@pytest.fixture
def engine(tmp_path, monkeypatch):
    monkeypatch.setenv("TEOTL_HOME", str(tmp_path))
    engine = GuardrailEngine("standard")
    engine.set_tool_risk("send_email", "high")
    engine.set_tool_risk("delete_record", "high")
    engine.set_tool_risk("mail.send", "high")
    return engine


async def ask(engine, ui, name, args) -> bool:
    """Make the call; True if the person was asked."""
    before = ui.asked
    result = await engine.evaluate(EventResult(data=ToolCall(id="1", name=name, args=args)), ui=ui)
    assert not result.blocked
    return ui.asked > before


async def test_different_arguments_always_ask(engine):
    ui = CountingUI()
    for i in range(6):
        assert await ask(engine, ui, "send_email", {"to": f"person{i}@example.com"})


async def test_same_call_is_trusted_after_three_approvals(engine):
    ui = CountingUI()
    first = {"to": "a@example.com", "body": {"x": 1, "y": 2}}
    reordered = {"body": {"y": 2, "x": 1}, "to": "a@example.com"}
    assert await ask(engine, ui, "send_email", first)
    assert await ask(engine, ui, "send_email", reordered)
    assert await ask(engine, ui, "send_email", first)
    assert not await ask(engine, ui, "send_email", reordered)
    # One changed value, however deep, asks again
    assert await ask(engine, ui, "send_email", {"to": "a@example.com", "body": {"x": 1, "y": 3}})


async def test_same_arguments_to_another_tool_ask(engine):
    ui = CountingUI()
    for _ in range(4):
        await ask(engine, ui, "send_email", {"id": 7})
    assert await ask(engine, ui, "delete_record", {"id": 7})


async def test_tools_without_arguments_are_told_apart(engine):
    ui = CountingUI()
    for _ in range(4):
        await ask(engine, ui, "send_email", {})
    assert await ask(engine, ui, "delete_record", {})


async def test_mcp_tools_ask_for_different_arguments(engine):
    ui = CountingUI()

    def call(to):
        return {"server": "mail", "tool": "send", "args": {"to": to}}

    for i in range(5):
        assert await ask(engine, ui, "mcp_execute", call(f"p{i}@example.com"))
    for _ in range(3):
        await ask(engine, ui, "mcp_execute", call("a@example.com"))
    assert not await ask(engine, ui, "mcp_execute", call("a@example.com"))
