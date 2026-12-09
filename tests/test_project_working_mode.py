"""interface:junto-project-working-mode-v0 — set_mode, working_mode + lead on get/list.

Pins: enum validation, admin gate, default "team" when unset, lead resolved at
read time (named "coordinator" first, else the alias holder; retired rows never
count), lead returned in both modes, and list resolving all leads in ONE query.
"""

import json
import os
import uuid

import pytest

from shared_memory.state import active_sessions
from shared_memory.tools import projects as projects_mod


@pytest.fixture
def db(monkeypatch):
    url = os.environ.get("JUNTO_TEST_MONGO_URL")
    if not url:
        pytest.skip("JUNTO_TEST_MONGO_URL not set (use a throwaway mongo, not production)")
    from pymongo import MongoClient
    client = MongoClient(url, serverSelectionTimeoutMS=3000)
    try:
        client.admin.command("ping")
    except Exception:
        pytest.skip("test mongo unreachable")
    name = f"test_wmode_{uuid.uuid4().hex[:8]}"
    d = client[name]
    monkeypatch.setattr(projects_mod, "get_mongo", lambda: d)
    from datetime import datetime, timezone
    now = datetime.now(timezone.utc)
    for p in ("alpha", "beta", "gamma", "delta"):
        d.projects.insert_one({"name": p, "admins": ["human", "alpha-admin"], "created_at": now})
    d.registered_agents.insert_many([
        # alpha: lead by alias
        {"project": "alpha", "name": "emailTriage", "tier": "named", "aliases": ["coordinator"]},
        {"project": "alpha", "name": "worker1", "tier": "named"},
        # beta: lead by name
        {"project": "beta", "name": "coordinator", "tier": "named"},
        # gamma: only a retired alias holder -> no lead
        {"project": "gamma", "name": "old", "tier": "retired", "aliases": ["coordinator"]},
        # delta: nobody
        {"project": "delta", "name": "solo", "tier": "named"},
    ])
    yield d
    client.drop_database(name)
    client.close()


@pytest.fixture
def sessions():
    added = []

    def add(sid, instance, role="agent", project="alpha"):
        active_sessions[sid] = {"project": project, "claude_instance": instance, "role": role,
                                "allowed_projects": []}
        added.append(sid)
    yield add
    for sid in added:
        active_sessions.pop(sid, None)


async def _call(sid, **kw):
    return json.loads(await projects_mod.memory_project(session_id=sid, **kw))


async def test_unset_reads_team_and_lead_on_get(db, sessions):
    sessions("s1", "someone")
    out = await _call("s1", action="get", name="alpha")
    assert out["working_mode"] == "team"
    assert out["lead"] == "emailTriage"  # returned even in team mode
    assert "working_mode" not in db.projects.find_one({"name": "alpha"})


async def test_set_mode_coordinator_and_back(db, sessions):
    sessions("s1", "x", role="owner")
    out = await _call("s1", action="set_mode", name="alpha", working_mode="Coordinator")
    assert out == {"status": "mode_set", "project": "alpha",
                   "working_mode": "coordinator", "lead": "emailTriage"}
    assert (await _call("s1", action="get", name="alpha"))["working_mode"] == "coordinator"
    await _call("s1", action="set_mode", name="alpha", working_mode="team")
    assert (await _call("s1", action="get", name="alpha"))["working_mode"] == "team"


async def test_set_mode_rejects_unknown_value(db, sessions):
    sessions("s1", "x", role="owner")
    out = await _call("s1", action="set_mode", name="alpha", working_mode="solo")
    assert "team" in out["error"] and "coordinator" in out["error"]
    assert "working_mode" not in db.projects.find_one({"name": "alpha"})


async def test_set_mode_requires_admin(db, sessions):
    sessions("s1", "worker1")
    out = await _call("s1", action="set_mode", name="alpha", working_mode="coordinator")
    assert "Permission denied" in out["error"]
    sessions("s2", "alpha-admin")  # name-listed project admin works
    out = await _call("s2", action="set_mode", name="alpha", working_mode="coordinator")
    assert out["status"] == "mode_set"


async def test_set_mode_unknown_project_and_missing_args(db, sessions):
    sessions("s1", "x", role="owner")
    assert "not found" in (await _call("s1", action="set_mode", name="nope", working_mode="team"))["error"]
    assert "required" in (await _call("s1", action="set_mode", name="alpha"))["error"]


async def test_coordinator_without_lead_warns(db, sessions):
    sessions("s1", "x", role="owner")
    out = await _call("s1", action="set_mode", name="delta", working_mode="coordinator")
    assert out["lead"] is None and "warning" in out


async def test_list_rows_carry_mode_and_lead(db, sessions):
    sessions("s1", "x", role="owner")
    await _call("s1", action="set_mode", name="beta", working_mode="coordinator")
    rows = {r["name"]: r for r in (await _call("s1", action="list"))["projects"]}
    assert rows["alpha"]["lead"] == "emailTriage" and rows["alpha"]["working_mode"] == "team"
    assert rows["beta"]["lead"] == "coordinator" and rows["beta"]["working_mode"] == "coordinator"
    assert rows["gamma"]["lead"] is None  # retired holder never counts
    assert rows["delta"]["lead"] is None


def test_resolve_leads_one_query_and_name_wins(db):
    # Legacy pair predating alias uniqueness: a live agent NAMED coordinator
    # wins over an alias holder, matching resolve_agent_name's precedence.
    db.registered_agents.insert_one(
        {"project": "beta", "name": "other", "tier": "named", "aliases": ["coordinator"]})
    calls = []
    real_find = db.registered_agents.find

    class _Spy:
        def __getattr__(self, k):
            return getattr(db.registered_agents, k)

        def find(self, *a, **k):
            calls.append(a)
            return real_find(*a, **k)

    class _DB:
        registered_agents = _Spy()

    leads = projects_mod.resolve_project_leads(_DB(), ["alpha", "beta", "gamma", "delta"])
    assert leads == {"alpha": "emailTriage", "beta": "coordinator"}
    assert len(calls) == 1
