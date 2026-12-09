"""Task-boundary events (interface:junto-task-boundary-v0, project apron).

Pins: the event mapping per source, once-per-(message, owner) for `started`,
the reply-clears -> `answered` hook, the tie-safe catch-up cursor, the push going
ONLY to task_signals sessions subscribed to the agent's inbox, and the
memory_task_events auth rule.
"""

import asyncio
import json
import os
import uuid

import pytest

from shared_memory import task_events
from shared_memory.helpers import utc_now
from shared_memory.state import active_sessions, mcp_session_to_app
from shared_memory.tools import messaging as messaging_mod


@pytest.fixture
def db():
    url = os.environ.get("JUNTO_TEST_MONGO_URL")
    if not url:
        pytest.skip("JUNTO_TEST_MONGO_URL not set (use a throwaway mongo, not production)")
    from pymongo import MongoClient
    client = MongoClient(url, serverSelectionTimeoutMS=3000)
    try:
        client.admin.command("ping")
    except Exception:
        pytest.skip("test mongo not reachable")
    name = f"task_events_test_{uuid.uuid4().hex[:8]}"
    task_events._indexed = False
    try:
        yield client[name]
    finally:
        client.drop_database(name)
        task_events._indexed = False


def _events(db, agent="me"):
    return list(db.task_events.find({"agent": agent}, {"_id": 0}).sort("at", 1))


def _msg(db, **kw):
    doc = {"_id": f"msg_{uuid.uuid4().hex[:12]}", "to_project": "junto", "to_instance": "me",
           "category": "task", "status": "pending", "subject": "do the thing",
           "created_at": utc_now()}
    doc.update(kw)
    db.messages.insert_one(doc)
    return doc


# ── backlog ──────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("new,event", [("in_progress", "started"), ("done", "completed"),
                                       ("wont_do", "abandoned"), ("deferred", "abandoned"),
                                       ("blocked", "abandoned"), ("duplicate", "abandoned")])
def test_backlog_mapping(db, new, event):
    meta = {"backlog_status": new, "assigned_to": "me", "project": "junto", "title": "T"}
    task_events.backlog_transition(db, meta, "backlog_1", "open", "me")
    (ev,) = _events(db)
    assert ev["event"] == event and ev["source"] == "backlog"
    assert ev["ref"] == {"type": "backlog", "id": "backlog_1"}
    assert ev["event_id"].startswith("te_") and ev["at"].endswith("Z")


@pytest.mark.parametrize("meta,old", [
    ({"backlog_status": "done", "assigned_to": "me", "project": "junto"}, "done"),  # unchanged
    ({"backlog_status": "done", "assigned_to": "", "project": "junto"}, "open"),    # unassigned
    ({"backlog_status": "open", "assigned_to": "me", "project": "junto"}, "done"),  # unmapped
    ({"backlog_status": "retest", "assigned_to": "me", "project": "junto"}, "open"),
])
def test_backlog_noops(db, meta, old):
    task_events.backlog_transition(db, meta, "backlog_1", old, "me")
    assert _events(db) == []


# ── messages ─────────────────────────────────────────────────────────────────

def test_first_read_of_task_is_started_once(db):
    m = _msg(db)
    messaging_mod._mark_messages_read(db, [m["_id"]], "me")
    messaging_mod._mark_messages_read(db, [m["_id"]], "me")
    (ev,) = _events(db)
    assert (ev["event"], ev["source"], ev["ref"]["id"]) == ("started", "message", m["_id"])
    assert ev["title"] == "do the thing"


def test_read_of_non_work_or_broadcast_or_others_is_not_started(db):
    q = _msg(db, category="question")
    b = _msg(db, to_instance="*")
    other = _msg(db, to_instance="peer")
    messaging_mod._mark_messages_read(db, [q["_id"], b["_id"], other["_id"]], "me")
    assert _events(db) == []


def test_claim_owner_gets_started(db):
    m = _msg(db, to_instance="team", owner="me", category="blocker")
    task_events.message_started(db, m, "me")
    task_events.message_started(db, m, "someone-else")
    assert [e["event"] for e in _events(db)] == ["started"]


def test_message_completed_for_owner(db):
    m = _msg(db)
    task_events.message_completed(db, m["_id"], "me")
    task_events.message_completed(db, _msg(db, category="question")["_id"], "me")
    assert [(e["event"], e["ref"]["id"]) for e in _events(db)] == [("completed", m["_id"])]


def test_reply_clearing_question_is_answered(db):
    q = _msg(db, category="question", obligation="open")
    assert messaging_mod._advance_parent_obligation_on_reply(db, q["_id"], "me", utc_now()) == "resolved"
    (ev,) = _events(db)
    assert (ev["event"], ev["ref"]["id"], ev["by"]) == ("answered", q["_id"], "me")


def test_reply_to_task_is_not_answered(db):
    t = _msg(db, category="task", obligation="open")
    assert messaging_mod._advance_parent_obligation_on_reply(db, t["_id"], "me", utc_now()) == "responded"
    assert _events(db) == []


# ── catch-up ─────────────────────────────────────────────────────────────────

def test_list_since_and_tie_safe_cursor(db):
    task_events._ensure_indexes(db)
    rows = [{"_id": f"te_{i:02d}", "event_id": f"te_{i:02d}", "event": "started", "source": "backlog",
             "project": "junto", "agent": "me", "ref": {"type": "backlog", "id": f"b{i}"},
             "title": "", "by": "me", "at": "2026-12-04T10:00:00.000Z" if i < 3 else
             f"2026-12-04T10:00:0{i}.000Z", "at_dt": utc_now()} for i in range(5)]
    db.task_events.insert_many(rows)
    page1 = task_events.list_task_events(db, "junto", "me", None, limit=2)
    assert [e["event_id"] for e in page1["events"]] == ["te_00", "te_01"] and page1["has_more"]
    page2 = task_events.list_task_events(db, "junto", "me", None, limit=2, cursor=page1["next_cursor"])
    assert [e["event_id"] for e in page2["events"]] == ["te_02", "te_03"]  # te_02 shares te_01's ms
    since = task_events.list_task_events(db, "junto", "me", "2026-12-04T10:00:03.000Z")
    assert [e["event_id"] for e in since["events"]] == ["te_04"] and since["next_cursor"] is None
    assert "at_dt" not in since["events"][0]


# ── push ─────────────────────────────────────────────────────────────────────

class _FakeServerSession:
    def __init__(self):
        self.sent = []

    async def send_message(self, msg):
        self.sent.append(msg.message.root)


async def test_push_only_to_task_signals_sessions(db, monkeypatch):
    opted, plain = _FakeServerSession(), _FakeServerSession()
    uri = messaging_mod.inbox_uri("junto", "me")
    monkeypatch.setitem(messaging_mod.inbox_subscriptions, uri, {opted, plain})
    monkeypatch.setitem(mcp_session_to_app, opted, "s_opted")
    monkeypatch.setitem(mcp_session_to_app, plain, "s_plain")
    monkeypatch.setitem(active_sessions, "s_opted", {"claude_instance": "apron-host", "task_signals": True})
    monkeypatch.setitem(active_sessions, "s_plain", {"claude_instance": "me"})

    ev = task_events.emit_task_event(db, project="junto", agent="me", event="completed",
                                     source="backlog", ref_id="backlog_9", title="T", by="me")
    await asyncio.sleep(0.05)  # let the scheduled push run
    assert plain.sent == []
    (notif,) = opted.sent
    assert notif.method == task_events.TASK_METHOD
    assert notif.params["event_id"] == ev["event_id"]
    assert db.task_events.count_documents({"event_id": ev["event_id"]}) == 1  # written first


# ── tool auth ────────────────────────────────────────────────────────────────

async def test_memory_task_events_auth(db, monkeypatch):
    from shared_memory.tools import task_events_api

    monkeypatch.setattr(task_events_api, "get_mongo", lambda: db)
    monkeypatch.setattr(task_events_api, "_is_project_admin", lambda *a: False)
    monkeypatch.setitem(active_sessions, "s_me", {"claude_instance": "me", "project": "junto",
                                                  "role": "agent"})
    task_events.emit_task_event(db, project="junto", agent="me", event="started",
                                source="backlog", ref_id="b1", title="", by="me")

    own = json.loads(await task_events_api.memory_task_events(session_id="s_me"))
    assert own["count"] == 1 and own["agent"] == "me"
    other = json.loads(await task_events_api.memory_task_events(session_id="s_me", agent="peer"))
    assert "Permission denied" in other["error"]
