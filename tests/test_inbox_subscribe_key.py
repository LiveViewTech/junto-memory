"""Inbox subscribe/unsubscribe key the bucket by the CANONICAL uri.

Senders (_live_subscribers_count, _notify_inbox) look up inbox_uri(), whose
project is normalized (lowercase, '-'/' ' -> '_'). _on_subscribe used to store
the RAW uri, so a client subscribing as inbox://My-Project/agent passed authz
yet sat in a bucket nobody read: live_subscribers=0, no push, no error.
Reported by juntoTom (msg_20e062aa714c, seen on LVT v1.43.3).
"""

import asyncio
from types import SimpleNamespace

import pytest

import shared_memory.tools.messaging as m


def _run(coro):
    return asyncio.new_event_loop().run_until_complete(coro)


@pytest.fixture
def env(monkeypatch):
    session = object()
    fake = SimpleNamespace(_mcp_server=SimpleNamespace(
        request_context=SimpleNamespace(session=session)))
    monkeypatch.setattr(m, "mcp", fake)
    monkeypatch.setattr(m, "_check_inbox_authz", lambda p, a: (True, ""))
    monkeypatch.setattr(m, "_resolve_caller_identity", lambda: None)
    monkeypatch.setattr(m, "log_audit", lambda *a, **k: None)
    monkeypatch.setattr(m, "inbox_subscriptions", {})
    return session


@pytest.mark.parametrize("raw", [
    "inbox://my-project/agent1",
    "inbox://My_Project/agent1",
    "inbox://MY-PROJECT/agent1",
])
def test_variant_spellings_are_visible_to_senders(env, raw):
    _run(m._on_subscribe(raw))
    assert m._live_subscribers_count("my-project", "agent1") == 1
    assert list(m.inbox_subscriptions) == [m.inbox_uri("my_project", "agent1")]


def test_unsubscribe_with_raw_spelling_removes_canonical_bucket(env):
    _run(m._on_subscribe("inbox://My-Project/agent1"))
    _run(m._on_unsubscribe("inbox://My-Project/agent1"))
    assert m.inbox_subscriptions == {}
    assert m._live_subscribers_count("my_project", "agent1") == 0


def test_agent_name_stays_case_sensitive(env):
    _run(m._on_subscribe("inbox://junto/Agent1"))
    assert m._live_subscribers_count("junto", "Agent1") == 1
    assert m._live_subscribers_count("junto", "agent1") == 0
