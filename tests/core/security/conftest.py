"""Fixtures for the security tests."""

import resource

import pytest


@pytest.fixture(autouse=True)
def resource_limits(monkeypatch):
    """Record resource limits instead of setting them: they'd apply to the whole test
    run, can't be raised again, and later tests would run out of memory."""
    calls = {}
    monkeypatch.setattr(resource, "setrlimit", lambda which, limits: calls.update({which: limits}))
    return calls
