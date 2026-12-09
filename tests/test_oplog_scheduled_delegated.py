"""Scheduled reminders and delegation notices write a message.sent op_log row.

Before the fix only memory_send_message wrote op_log
(learning_85acaaeb750849b4). A reminder or delegation notice cited by id
in a state spec looked like a bad id once its messages doc aged out, and
neither replicated to a peer.
"""

import pytest

from shared_memory import op_log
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


@pytest.fixture
def emitted(monkeypatch):
    calls = []

    def _fake(db, op_type, actor, ref, payload, intent_id=None):
        calls.append({"op_type": op_type, "actor": actor, "ref": ref, "payload": payload})
        return {"_id": "op_x"}

    monkeypatch.setattr(scheduler_mod, "emit_op_log", _fake)
    monkeypatch.setattr(op_log, "emit_op_log", _fake)
    return calls


async def test_scheduled_reminder_emits_message_sent(emitted):
    db = _Db()
    sched = {"_id": "sched_1", "agent_instance": "me", "agent_project": "junto",
             "message": "keepalive n=1", "category": "info",
             "created_by_session": "junto_me_1"}
    mid = await scheduler_mod._materialize_one(db, sched)
    assert mid
    assert len(emitted) == 1
    row = emitted[0]
    assert row["op_type"] == "message.sent"
    assert row["ref"] == {"collection": "messages", "doc_id": mid}
    assert row["actor"] == {"agent": "me", "project": "junto", "session_id": "junto_me_1"}
    assert row["payload"] is db.messages.docs[0]


async def test_scheduled_insert_failure_emits_nothing(emitted):
    class _Boom(_Db):
        def __init__(self):
            super().__init__()

            def _raise(doc):
                raise RuntimeError("mongo down")
            self.messages.insert_one = _raise

    sched = {"_id": "sched_2", "agent_instance": "me", "agent_project": "junto",
             "message": "x", "category": "task"}
    assert await scheduler_mod._materialize_one(_Boom(), sched) is None
    assert emitted == []


async def test_delegation_notice_emits_message_sent(emitted):
    from shared_memory import delegation

    db = _Db()
    sent = await delegation.send_notices(db, [{
        "to": ["junto/me"], "category": "info", "kind": "delegated_result",
        "subject": "done", "body": "result body",
    }])
    assert sent == 1
    assert len(emitted) == 1
    row = emitted[0]
    doc = db.messages.docs[0]
    assert row["op_type"] == "message.sent"
    assert row["ref"] == {"collection": "messages", "doc_id": doc["_id"]}
    assert row["actor"]["agent"] == "delegation"
    assert row["payload"] is doc
