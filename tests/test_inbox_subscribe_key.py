"""Regression: a plugin launched with a non-normalized project (hyphen, case,
space) must land in the same inbox_subscriptions bucket that senders read.

Before the fix _on_subscribe keyed the bucket by the raw uri_str while
_live_subscribers_count/_notify_inbox used inbox_uri() (normalized), so
JUNTO_PROJECT=spg-safenow subscribed OK but live_subscribers stayed 0.
"""

import asyncio
from unittest.mock import MagicMock

import pytest
from pydantic import AnyUrl

from shared_memory.tools import messaging as m


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    m.inbox_subscriptions.clear()
    yield
    m.inbox_subscriptions.clear()


def _subscribe(monkeypatch, raw_uri, session):
    monkeypatch.setattr(m, "_check_inbox_authz", lambda p, a: (True, "self"))
    monkeypatch.setattr(m, "_resolve_caller_identity", lambda: None)
    monkeypatch.setattr(m, "log_audit", lambda *a, **k: None)
    ctx = MagicMock()
    ctx.session = session
    monkeypatch.setattr(m.mcp._mcp_server.__class__, "request_context",
                        property(lambda self: ctx), raising=False)
    asyncio.run(m._on_subscribe(AnyUrl(raw_uri)))


@pytest.mark.parametrize("raw", [
    "inbox://spg-safenow/juntoRoy",
    "inbox://SPG_SafeNow/juntoRoy",
    "inbox://spg_safenow/juntoRoy",
])
def test_subscribe_bucket_matches_sender_key(monkeypatch, raw):
    sess = object()
    _subscribe(monkeypatch, raw, sess)
    assert m._live_subscribers_count("spg_safenow", "juntoRoy") == 1
    assert list(m.inbox_subscriptions) == [m.inbox_uri("spg_safenow", "juntoRoy")]


def test_unsubscribe_removes_normalized_bucket(monkeypatch):
    sess = object()
    _subscribe(monkeypatch, "inbox://spg-safenow/juntoRoy", sess)
    ctx = MagicMock()
    ctx.session = sess
    monkeypatch.setattr(m, "log_audit", lambda *a, **k: None)
    monkeypatch.setattr(m, "_resolve_caller_identity", lambda: None)
    asyncio.run(m._on_unsubscribe(AnyUrl("inbox://spg-safenow/juntoRoy")))
    assert m._live_subscribers_count("spg_safenow", "juntoRoy") == 0


def test_agent_name_stays_case_sensitive(monkeypatch):
    _subscribe(monkeypatch, "inbox://spg-safenow/juntoRoy", object())
    assert m._live_subscribers_count("spg_safenow", "juntoroy") == 0
