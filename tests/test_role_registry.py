"""Fixed role registry (design:agent-roles-v0 v0.3, Tom 2026-12-03).

Pins:
  - roles are a closed list: unknown roles are dropped at session start (with a
    warning naming the valid roles) and refused on role-scoped writes and
    profiles; aliases resolve; technical=False roles skip the project stack.
  - the registry seeds DEFAULT_ROLES into an EMPTY collection only, so a
    retired default is never re-added.
  - owner edits: add needs a description, aliases can't collide, retire hides
    a role, reactivate restores it; every change lands in config_changes.
  - reads and deletes of a retired role's guidelines still parse (known_only=False).
  - tech stays open; tech_usage flags unknown and near-duplicate names.
  - admin UI helpers: set_agent_roles validates, keeps other profile fields,
    and handles a null profile.
"""

import os
import uuid

import pytest

from shared_memory import admin_ui
from shared_memory import roles as roles_mod


@pytest.fixture()
def db():
    url = os.environ.get("JUNTO_TEST_MONGO_URL")
    if not url:
        pytest.skip("JUNTO_TEST_MONGO_URL not set (use a throwaway mongo, not production)")
    from pymongo import MongoClient
    client = MongoClient(url, serverSelectionTimeoutMS=3000)
    try:
        client.admin.command("ping")
    except Exception:
        pytest.skip("test mongo unreachable")
    name = f"test_roles_{uuid.uuid4().hex[:8]}"
    yield client[name]
    client.drop_database(name)
    client.close()


# ---------------------------------------------------------------------------
# pure: the default registry

def test_default_list_is_the_approved_ten():
    assert roles_mod.DEFAULT_REGISTRY.names() == sorted(
        ["coder", "architect", "qa", "reviewer", "ops", "machine", "coordinator", "support",
         "writer", "marketing"])
    assert "marketing" in roles_mod.DEFAULT_REGISTRY.non_technical
    assert roles_mod.DEFAULT_REGISTRY.resolve("host") == "machine"


def test_unknown_role_dropped_at_session_start_with_valid_list():
    roles, tech, warn = roles_mod.resolve_scopes(["qa", "frames-team", "Tester"], None, None, ["go"])
    assert roles == ["qa"] and tech == ["go"]
    assert any("unknown role 'frames-team'" in w and "coder" in w for w in warn)


def test_only_unknown_roles_means_no_role_and_stack_inherited():
    roles, tech, _ = roles_mod.resolve_scopes(["bogus-role"], None, None, ["go"])
    assert roles == [] and tech == ["go"]


def test_non_technical_role_skips_stack():
    assert roles_mod.resolve_scopes(["writer"], None, None, ["go"])[1] == []
    assert roles_mod.resolve_scopes(["docs"], None, None, ["go"])[:2] == (["writer"], [])


def test_role_scope_refuses_unknown_but_tech_stays_open():
    with pytest.raises(ValueError, match="fixed list"):
        roles_mod.parse_scope("role:frames-team")
    assert roles_mod.parse_scope("tech:zig") == ("tech", "zig")
    # reads/deletes of a retired or unknown role still parse
    assert roles_mod.parse_scope("role:Old-Role", known_only=False) == ("role", "old-role")


def test_profile_with_unknown_role_is_refused():
    _, err = roles_mod.clean_profile({"roles": ["growth-hacker"]})
    assert err and "unknown role" in err


# ---------------------------------------------------------------------------
# registry in Mongo

def test_seeds_empty_collection_once(db):
    reg = roles_mod.load_registry(db)
    assert reg.names() == roles_mod.DEFAULT_REGISTRY.names()
    assert db.role_registry.count_documents({}) == 10
    roles_mod.set_role_status(db, "writer", "retired", "tom")
    reg = roles_mod.load_registry(db)  # must NOT re-seed writer
    assert "writer" not in reg.names() and db.role_registry.count_documents({}) == 10


def test_add_update_retire_reactivate(db):
    assert "error" in roles_mod.upsert_role(db, "sales", "", None, None, "tom")
    out = roles_mod.upsert_role(db, "sales", "Markets the product.", ["selling"], False, "tom")
    assert out["ok"] and out["role"]["technical"] is False and out["role"]["aliases"] == ["selling"]
    reg = roles_mod.load_registry(db)
    assert reg.resolve("Selling") == "sales" and "sales" in reg.non_technical
    # alias collision with another role is refused
    assert "already belongs" in roles_mod.upsert_role(db, "sales", None, ["tester"], None, "tom")["error"]
    # a name that is another role's alias is refused
    assert "already an alias" in roles_mod.upsert_role(db, "tester", "x", None, None, "tom")["error"]
    # update keeps fields not passed
    roles_mod.upsert_role(db, "sales", "Markets it.", None, None, "tom")
    row = db.role_registry.find_one({"_id": "sales"})
    assert row["aliases"] == ["selling"] and row["technical"] is False
    roles_mod.set_role_status(db, "sales", "retired", "tom")
    with pytest.raises(ValueError):
        roles_mod.parse_scope("role:sales", roles_mod.load_registry(db))
    roles_mod.set_role_status(db, "sales", "active", "tom")
    assert "sales" in roles_mod.load_registry(db).names()
    actions = [c["action"] for c in db.config_changes.find({"section": "roles"}).sort("ts", 1)]
    assert actions == ["add", "update", "retire", "reactivate"]


def test_bad_names_refused(db):
    for bad in ("", "x", "9lives", "a" * 40):
        assert "error" in roles_mod.upsert_role(db, bad, "d", None, None, "tom")
    assert "error" in roles_mod.set_role_status(db, "nope", "retired", "tom")


def test_tech_usage_flags(db):
    db.projects.insert_one({"name": "nimbus", "stack": ["csharp", "typescirpt"]})
    db.agent_directory.insert_one({"project": "nimbus", "instance": "a", "tech": ["csharp", "zigzag"]})
    db.registered_agents.insert_one({"project": "nimbus", "name": "a", "profile": {"tech": ["csharp"]}})
    rows = {r["name"]: r for r in roles_mod.tech_usage(db)}
    assert rows["csharp"]["flag"] is None and rows["csharp"]["count"] == 3
    assert rows["typescirpt"]["flag"] == "near:typescript"
    assert rows["zigzag"]["flag"] == "unknown"


# ---------------------------------------------------------------------------
# admin UI helpers

def test_set_agent_roles(db):
    db.registered_agents.insert_many([
        {"project": "nimbus", "name": "a", "profile": {"tech": ["go"]}},
        {"project": "nimbus", "name": "b", "profile": None},
    ])
    out = admin_ui.set_agent_roles(db, "admin-ui:tom", {"project": "nimbus", "agent": "a", "roles": ["Tester"]})
    assert out["ok"] and out["roles"] == ["qa"]
    assert db.registered_agents.find_one({"name": "a"})["profile"] == {"tech": ["go"], "roles": ["qa"]}
    assert admin_ui.set_agent_roles(db, "t", {"project": "nimbus", "agent": "b", "roles": ["ops"]})["ok"]
    assert db.registered_agents.find_one({"name": "b"})["profile"] == {"roles": ["ops"]}
    assert "unknown role" in admin_ui.set_agent_roles(
        db, "t", {"project": "nimbus", "agent": "a", "roles": ["bogus-role"]})["error"]
    assert "no roster row" in admin_ui.set_agent_roles(
        db, "t", {"project": "nimbus", "agent": "zz", "roles": []})["error"]


def test_apply_role_change(db):
    assert admin_ui.apply_role_change(db, "t", {"action": "add", "name": "qa", "description": "d"})["error"]
    out = admin_ui.apply_role_change(db, "t", {"action": "add", "name": "pm", "description": "Plans work.",
                                                "aliases": "product, planner", "technical": False})
    assert out["ok"] and out["role"]["aliases"] == ["product", "planner"]
    assert admin_ui.apply_role_change(db, "t", {"action": "update", "name": "nope"})["error"]
    assert admin_ui.apply_role_change(db, "t", {"action": "retire", "name": "pm"})["status"] == "retired"


def test_add_on_fresh_db_does_not_overwrite_a_seeded_default(db):
    # regression: the existence check used to run before seeding, so "add qa"
    # on an empty collection overwrote the seeded qa row.
    out = roles_mod.upsert_role(db, "qa", "overwrite", None, None, "tom", mode="add")
    assert "already exists" in out["error"]
    assert db.role_registry.find_one({"_id": "qa"})["description"].startswith("Tests and verifies")
    assert "add it instead" in roles_mod.upsert_role(db, "nope", "d", None, None, "t", mode="update")["error"]


def test_web_is_the_umbrella_tech():
    assert roles_mod.resolve_scopes(["marketing"], ["HTML", "css", "website"], None, None)[:2] == (
        ["marketing"], ["web"])
    assert roles_mod.parse_scope("tech:frontend") == ("tech", "web")
