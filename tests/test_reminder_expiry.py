"""A materialized reminder gets the same differential TTL as memory_send_message.

Before the fix _materialize_one inserted NO expire_at: the message never expired
until the next boot's backfill stamped created+7d. That piled up keepalive FYIs
(nimbusSupport: 39 info reminders older than 48h) and would make an unacked
ACTION reminder vanish after 7 days.
"""

from datetime import timedelta

import pytest

from shared_memory.config import MESSAGE_INFO_TTL_HOURS
from shared_memory.helpers import utc_now
from shared_memory.tools import messaging as messaging_mod
from shared_memory.tools import scheduler as scheduler_mod


class _Messages:
    def __init__(self):
        self.docs = []

    def insert_one(self, doc):
        self.docs.append(doc)


class _Db:
    def __init__(self):
        self.messages = _Messages()


@pytest.fixture(autouse=True)
def _no_push(monkeypatch):
    async def _noop(*a, **k):
        return None
    monkeypatch.setattr(messaging_mod, "_notify_inbox_for_send", _noop)


def _sched(category):
    return {"_id": "sched_1", "agent_instance": "me", "agent_project": "junto",
            "message": "keepalive n=1", "category": category}


async def test_info_reminder_expires_in_48h():
    db = _Db()
    before = utc_now()
    assert await scheduler_mod._materialize_one(db, _sched("info"))
    exp = db.messages.docs[0]["expire_at"]
    assert exp is not None
    assert before + timedelta(hours=MESSAGE_INFO_TTL_HOURS) <= exp
    assert exp <= utc_now() + timedelta(hours=MESSAGE_INFO_TTL_HOURS)


@pytest.mark.parametrize("category", ["task", "question", "blocker"])
async def test_action_reminder_never_expires_while_unacked(category):
    db = _Db()
    assert await scheduler_mod._materialize_one(db, _sched(category))
    doc = db.messages.docs[0]
    assert "expire_at" in doc and doc["expire_at"] is None


@pytest.mark.parametrize("body,flag", [
    ("reminder-expiry deploy check: ignore", False),     # was flagged by the old copy
    ("check production dashboards", False),
    ("then rm -rf /tmp/x", True),
    ("git push --force origin main", True),
    ("DROP TABLE users", True),
])
async def test_reminder_destructive_flag_matches_live_send(body, flag):
    db = _Db()
    s = _sched("info")
    s["message"] = body
    assert await scheduler_mod._materialize_one(db, s)
    assert db.messages.docs[0]["require_human"] is flag
