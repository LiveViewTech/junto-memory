"""memory_start_session(resume=true): the minimal resume (interface:start-session-resume-v0).

Pins:
  1. resume=false (default) still returns the full reply (tip, notable_tools,
     snapshot blocks) and no `resume`/`unread` keys.
  2. resume=true returns session_id, resume:true, guidelines, unread counts,
     and OMITS the dynamic/snapshot blocks; the Chroma queries are not made.
  3. guidelines_held still yields the UNCHANGED stub under resume.
  4. An unread-count failure gives unread:null and never fails the start.
  5. inbox_lane_counts against a real (test) mongo matches get_messages'
     inbox semantics: direct + broadcast, project-scoped, read_by excluded.
"""

import json
import os
import uuid
from datetime import timedelta

import pytest

from shared_memory.helpers import utc_now
from shared_memory.state import active_sessions
from shared_memory.tools import messaging as messaging_mod
from shared_memory.tools import sessions as sessions_mod

# ---------------------------------------------------------------------------
# fakes (kept in this file: tests/ isn't importable)
# ---------------------------------------------------------------------------

class _FakeCollection:
    def __init__(self):
        self.update_calls = []

    def find_one(self, *a, **k):
        return None

    def find(self, *a, **k):
        return []

    def update_one(self, filt, update, upsert=False):
        self.update_calls.append({"filter": filt, "update": update})

    def insert_one(self, doc):
        pass

    def create_index(self, *a, **k):
        pass

    def count_documents(self, *a, **k):
        return 0


class _FakeMongo:
    def __init__(self):
        self._cols = {}

    def __getattr__(self, name):
        if name.startswith("_"):
            raise AttributeError(name)
        return self._cols.setdefault(name, _FakeCollection())


class _CountingChromaCollection:
    def __init__(self):
        self.queries = 0

    async def query(self, *a, **k):
        self.queries += 1
        return {"documents": [["d"]], "metadatas": [[{"title": "a learning"}]],
                "ids": [["x"]], "distances": [[0.1]]}

    async def get(self, *a, **k):
        return {"documents": [], "metadatas": [], "ids": []}


@pytest.fixture
def _wired(monkeypatch):
    db = _FakeMongo()
    coll = _CountingChromaCollection()
    db.projects.find_one = lambda *a, **k: {"name": "junto", "admins": ["human"]}
    monkeypatch.setattr(sessions_mod, "get_mongo", lambda: db)

    async def _fake_get_chroma():
        return object()

    async def _fake_coll(*a, **k):
        return coll

    async def _mods(*a, **k):
        return [{"file": "x.py"}]

    async def _ifaces(*a, **k):
        return [{"name": "interface:x"}]

    monkeypatch.setattr(sessions_mod, "get_chroma", _fake_get_chroma)
    monkeypatch.setattr(sessions_mod, "get_project_collection", _fake_coll)
    monkeypatch.setattr(sessions_mod, "get_shared_collection", _fake_coll)
    monkeypatch.setattr(sessions_mod, "get_relevant_locks_for_session", lambda *a: [{"file": "l"}])
    monkeypatch.setattr(sessions_mod, "get_pending_signals", lambda *a: [{"s": 1}, {"s": 2}])
    monkeypatch.setattr(sessions_mod, "get_blocking_others", lambda *a: [{"b": 1}])
    monkeypatch.setattr(sessions_mod, "get_recent_modifications", _mods)
    monkeypatch.setattr(sessions_mod, "get_interface_updates", _ifaces)
    monkeypatch.setattr(
        messaging_mod, "inbox_lane_counts",
        lambda db, project, instance: {"pending_action_open": 2, "pending_fyi_waiting": 5},
    )

    active_sessions.clear()
    active_sessions["other_s"] = {"claude_instance": "peer", "project": "junto",
                                  "task": "something"}
    yield db, coll
    active_sessions.clear()


async def _start(**kw):
    return json.loads(await sessions_mod.memory_start_session(project="junto", **kw))


OMITTED = ("tip", "notable_tools", "learnings", "role_learnings", "skills",
           "patterns", "volatile_snapshot_note", "other_claudes",
           "component_peers", "relevant_locks", "recent_modifications",
           "interface_updates")


async def test_default_reply_unchanged(_wired):
    resp = await _start(claude_instance="me", role_description="r")
    assert "tip" in resp and "notable_tools" in resp
    assert resp["other_claudes"] and resp["signals"] and resp["interface_updates"]
    assert "resume" not in resp and "unread" not in resp


async def test_resume_minimal_reply(_wired):
    _, coll = _wired
    resp = await _start(claude_instance="me", role_description="r", resume=True)
    assert resp["resume"] is True
    assert resp["session_id"] in active_sessions
    assert resp["unread"] == {"pending_action_open": 2, "pending_fyi_waiting": 5,
                              "signals": 2, "blocking_others": 1}
    # 1.1.0: rare + actionable lists stay when non-empty
    assert resp["signals"] == [{"s": 1}, {"s": 2}]
    assert resp["blocking_others"] == [{"b": 1}]
    for key in OMITTED:
        assert key not in resp, key
    assert coll.queries == 0  # no Chroma learnings/patterns/scoped queries


async def test_resume_with_guidelines_held_gets_stub(_wired, monkeypatch):
    from shared_memory.tools import guidelines as guidelines_mod
    monkeypatch.setattr(guidelines_mod, "get_guidelines_for_session",
                        lambda project, roles=None: [{"scope": "global", "rule": "be good"}])
    monkeypatch.setattr(guidelines_mod, "get_guidelines_version", lambda: 2)
    first = await _start(claude_instance="me", role_description="r")
    h = first["guidelines"]["hash"]
    resp = await _start(claude_instance="me", role_description="r",
                        resume=True, guidelines_held=h)
    assert first["guidelines"]["rules"] == ["be good"]
    assert resp["guidelines"].get("unchanged") is True
    assert "rules" not in resp["guidelines"]


async def test_resume_unread_failure_is_null(_wired, monkeypatch):
    def _boom(*a, **k):
        raise RuntimeError("mongo down")

    monkeypatch.setattr(messaging_mod, "inbox_lane_counts", _boom)
    resp = await _start(claude_instance="me", role_description="r", resume=True)
    assert resp["unread"] is None
    assert resp["resume"] is True


# ---------------------------------------------------------------------------
# inbox_lane_counts on a real test mongo
# ---------------------------------------------------------------------------

@pytest.fixture
def _real_db():
    url = os.environ.get("JUNTO_TEST_MONGO_URL")
    if not url:
        pytest.skip("JUNTO_TEST_MONGO_URL not set (use a throwaway mongo, not production)")
    from pymongo import MongoClient
    client = MongoClient(url, serverSelectionTimeoutMS=3000)
    try:
        client.admin.command("ping")
    except Exception:
        pytest.skip("test mongo not reachable")
    name = f"resume_test_{uuid.uuid4().hex[:8]}"
    try:
        yield client[name]
    finally:
        client.drop_database(name)


def test_inbox_lane_counts_semantics(_real_db):
    db = _real_db
    now = utc_now()

    def msg(**kw):
        base = {"_id": uuid.uuid4().hex, "to_project": "junto", "status": "pending",
                "created_at": now - timedelta(minutes=1)}
        base.update(kw)
        db.messages.insert_one(base)

    msg(to_instance="me", category="question", obligation="open")
    msg(to_instance="me", category="task", obligation="responded")
    msg(to_instance="me", category="info")                        # unread fyi
    msg(to_instance="*", category="info")                         # broadcast fyi
    msg(to_instance="me", category="info", read_by=["me"])        # already read
    msg(to_instance="me", category="info", to_project="nimbus")   # other project
    msg(to_instance="peer", category="question", obligation="open")  # not mine

    lane = messaging_mod.inbox_lane_counts(db, "junto", "me")
    assert lane["pending_action_open"] == 1
    assert lane["pending_action_responded"] == 1
    assert lane["pending_fyi_waiting"] == 2
    # Mongo returns naive datetimes; the age must still compute (was always null).
    assert lane["pending_fyi_oldest_age_hours"] is not None
    assert 0 <= lane["pending_fyi_oldest_age_hours"] < 1

    # workers see direct messages only (no broadcast)
    msg(to_instance="worker_1", category="info")
    assert messaging_mod.inbox_lane_counts(db, "junto", "worker_1")["pending_fyi_waiting"] == 1


# ---------------------------------------------------------------------------
# 1.2.0 rebind_session_id (Apron AMEND msg_211a3caddff7, ratified with A1-A4)
# ---------------------------------------------------------------------------

class _FakeCtx:
    def __init__(self):
        self.session = object()


async def test_no_rebind_param_no_rebound_key(_wired):
    resp = await _start(claude_instance="me", role_description="r")
    assert "rebound" not in resp


async def test_rebind_same_identity_reuses_session(_wired):
    from shared_memory.state import mcp_session_to_app
    first = await _start(claude_instance="me", role_description="r", task_description="old")
    sid = first["session_id"]
    active_sessions[sid]["started"] = "2026-01-01T00:00:00+00:00"
    n_before = len(active_sessions)
    ctx = _FakeCtx()
    resp = await _start(claude_instance="me", role_description="r", task_description="new",
                        resume=True, rebind_session_id=sid, task_signals=True, ctx=ctx)
    assert resp["rebound"] is True and resp["session_id"] == sid
    assert len(active_sessions) == n_before  # no new session
    s = active_sessions[sid]
    assert s["started"] == "2026-01-01T00:00:00+00:00"  # A2: started kept
    assert s["task"] == "new" and s["task_signals"] is True  # A2: this call wins
    assert mcp_session_to_app[ctx.session] == sid  # this transport bound


async def test_rebind_auth_not_inherited(_wired):
    first = await _start(claude_instance="me", role_description="r")
    fresh_role = active_sessions[first["session_id"]]["role"]
    active_sessions[first["session_id"]]["role"] = "owner"  # pretend a stronger key
    active_sessions[first["session_id"]]["allowed_projects"] = []
    resp = await _start(claude_instance="me", role_description="r",
                        rebind_session_id=first["session_id"])
    assert resp["rebound"] is True
    assert active_sessions[first["session_id"]]["role"] == fresh_role  # A1


@pytest.mark.parametrize("case", ["unknown", "other_agent", "principal_target"])
async def test_rebind_refused_starts_new_session(_wired, case):
    if case == "unknown":
        target = "junto_me_deadbeef"
    elif case == "other_agent":
        target = "other_s"  # claude_instance "peer"
    else:
        target = "junto_me_princ"
        active_sessions[target] = {"project": "junto", "claude_instance": "me",
                                   "is_principal": True}
    resp = await _start(claude_instance="me", role_description="r", rebind_session_id=target)
    assert resp["rebound"] is False
    assert resp["session_id"] != target and resp["session_id"] in active_sessions
