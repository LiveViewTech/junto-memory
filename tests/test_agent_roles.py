"""Agent roles + tech scoping (design:agent-roles-v0, P1).

Pins:
  - name resolution: explicit > profile > project stack (technical roles only),
    aliases, dedupe; write-scope parsing; profile secret refusal; leak hints.
  - record_learning / store with scope role:/tech: land in shared_scoped with
    scope_key + origin metadata; the legacy path is untouched.
  - memory_query scans shared_scoped ONLY for the caller's own scope keys.
  - guidelines: role layer served + labelled only when present; role scope
    names normalized on write; tech-scoped guidelines refused.
  - skills: declared roles match, cross-project role/tech skills surface,
    scope.tech filters.
  - start_session: roles/tech/runtime resolved + returned; a caller that
    passes none of them gets no new keys and unlabelled guidelines.
"""

import json

import pytest

from shared_memory import auth as auth_mod
from shared_memory import roles as roles_mod
from shared_memory.state import active_sessions
from shared_memory.tools import guidelines as g_mod
from shared_memory.tools import query as q
from shared_memory.tools import sessions as sessions_mod
from shared_memory.tools import skills as sk
from shared_memory.tools import storage


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    monkeypatch.setattr(auth_mod, "AUTH_ENABLED", False)
    active_sessions.clear()
    yield
    active_sessions.clear()


# ---------------------------------------------------------------------------
# pure helpers
# ---------------------------------------------------------------------------

def test_resolve_explicit_roles_and_aliases():
    roles, tech, warn = roles_mod.resolve_scopes(["Tester", "qa", "Dev"], ["C#", "golang"], None, None)
    assert roles == ["qa", "coder"]
    assert tech == ["csharp", "go"]
    assert any("'Tester' -> 'qa'" in w for w in warn)


def test_resolve_profile_then_stack_inheritance():
    roles, tech, _ = roles_mod.resolve_scopes(None, None, {"roles": ["coder"]}, ["csharp", "ts"])
    assert roles == ["coder"] and tech == ["csharp", "typescript"]
    # no role at all still inherits (most likely a coder)
    assert roles_mod.resolve_scopes(None, None, None, ["go"])[1] == ["go"]
    # a non-technical role does not
    assert roles_mod.resolve_scopes(["support"], None, None, ["go"])[1] == []
    # profile tech beats stack; explicit [] beats both
    assert roles_mod.resolve_scopes(None, None, {"tech": ["python"]}, ["go"])[1] == ["python"]
    assert roles_mod.resolve_scopes(None, [], {"tech": ["python"]}, ["go"])[1] == []


def test_parse_scope():
    assert roles_mod.parse_scope(None) == (None, None)
    assert roles_mod.parse_scope("global") == ("global", None)
    assert roles_mod.parse_scope("role:Tester") == ("role", "qa")
    assert roles_mod.parse_scope("tech:C#") == ("tech", "csharp")
    for bad in ("team:x", "role:", "role"):
        with pytest.raises(ValueError):
            roles_mod.parse_scope(bad)


def test_clean_profile_refuses_secrets_and_normalizes():
    _, err = roles_mod.clean_profile({"runtime": {"api_key": "sk-x"}})
    assert err and "api_key_ref" in err
    _, err = roles_mod.clean_profile({"runtime": {"$bad": 1}})
    assert err
    out, err = roles_mod.clean_profile({"roles": ["Tester"], "tech": ["c#"],
                                        "runtime": {"api_key_ref": "vault:x"}})
    assert err is None and out["roles"] == ["qa"] and out["tech"] == ["csharp"]


def test_find_leaks_whole_word():
    assert roles_mod.find_leaks("the Nimbus frames poll", ["nimbus"]) == ["nimbus"]
    assert roles_mod.find_leaks("nimbusness", ["nimbus"]) == []
    assert roles_mod.find_leaks("email triage box", ["email_triage"]) == ["email_triage"]


# ---------------------------------------------------------------------------
# storage
# ---------------------------------------------------------------------------

class _AddCol:
    def __init__(self, name):
        self.name = name
        self.metas, self.ids = [], []

    async def add(self, ids, documents, metadatas):
        self.ids += ids
        self.metas += metadatas

    async def upsert(self, ids, documents, metadatas):
        await self.add(ids, documents, metadatas)

    async def query(self, *a, **k):
        return {"ids": [[]], "documents": [[]], "metadatas": [[]], "distances": [[]]}

    async def get(self, *a, **k):
        return {"ids": [], "documents": [], "metadatas": [], "embeddings": []}


@pytest.fixture
def _store(monkeypatch):
    cols = {}

    async def _chroma():
        return object()

    async def _proj(client, project):
        return cols.setdefault(f"proj_{project}", _AddCol(f"proj_{project}"))

    async def _shared(client, kind):
        return cols.setdefault(f"shared_{kind}", _AddCol(f"shared_{kind}"))

    async def _nodup(*a, **k):
        return None

    async def _nosimilar(*a, **k):
        return []

    monkeypatch.setattr(storage, "get_chroma", _chroma)
    monkeypatch.setattr(storage, "get_project_collection", _proj)
    monkeypatch.setattr(storage, "get_shared_collection", _shared)
    monkeypatch.setattr(storage, "check_duplicate", _nodup)
    monkeypatch.setattr(storage, "_find_similar_learnings", _nosimilar)
    monkeypatch.setattr(storage, "get_mongo", lambda: None)
    monkeypatch.setattr(storage.facets_mod if hasattr(storage, "facets_mod") else storage,
                        "get_mongo", lambda: None, raising=False)
    active_sessions["s1"] = {"claude_instance": "frames-team", "project": "nimbus",
                             "role": "agent", "allowed_projects": ["nimbus"],
                             "roles": ["qa"], "tech": [],
                             "runtime": {"model": "qwen3.8:27b"}}
    return cols


async def test_record_learning_role_scope_goes_to_scoped(_store):
    out = json.loads(await storage.memory_record_learning(
        "s1", "Never trust the author's test report", "Re-run it yourself.",
        scope="role:QA"))
    col = _store["shared_scoped"]
    assert out["scope"] == "role:qa" and "scope_warnings" not in out
    meta = col.metas[0]
    assert meta["scope_key"] == "role:qa"
    assert meta["origin_project"] == "nimbus" and meta["origin_agent"] == "frames-team"
    assert meta["authoring_model"] == "qwen3.8:27b"
    assert meta["project"] == ""
    assert "proj_nimbus" not in _store


async def test_record_learning_scope_warns_on_undeclared_and_leak(_store, monkeypatch):
    monkeypatch.setattr(roles_mod, "leak_terms", lambda db, p: ["nimbus"])
    out = json.loads(await storage.memory_record_learning(
        "s1", "async void swallows exceptions", "Seen in the Nimbus frames API.",
        scope="tech:c#"))
    assert out["scope"] == "tech:csharp"
    assert len(out["scope_warnings"]) == 2


async def test_record_learning_legacy_path_unchanged(_store):
    out = json.loads(await storage.memory_record_learning(
        "s1", "A project fact", "Only nimbus cares.", project="nimbus"))
    assert "scope" not in out and "scope_warnings" not in out
    meta = _store["proj_nimbus"].metas[0]
    assert "scope_key" not in meta and meta["project"] == "nimbus"
    assert "shared_scoped" not in _store


async def test_record_learning_bad_scope_and_global_conflict(_store):
    out = json.loads(await storage.memory_record_learning("s1", "t", "d", scope="team:x"))
    assert "error" in out
    out = json.loads(await storage.memory_record_learning("s1", "t", "d", project="nimbus",
                                                          scope="global"))
    assert "error" in out


async def test_store_role_scope(_store):
    out = json.loads(await storage.memory_store(
        "s1", "QA checklist", "1. reproduce 2. verify", "pattern", scope="role:qa"))
    assert out["scope"] == "role:qa"
    assert _store["shared_scoped"].metas[0]["scope_key"] == "role:qa"


# ---------------------------------------------------------------------------
# query
# ---------------------------------------------------------------------------

class _QCol:
    def __init__(self, name):
        self.name = name
        self.wheres = []

    async def query(self, query_texts=None, query_embeddings=None, n_results=3, where=None, **k):
        self.wheres.append(where)
        if self.name == "shared_scoped":
            return {"ids": [["learning_a"]], "documents": [["# QA lesson\n\nbody"]],
                    "metadatas": [[{"title": "QA lesson", "type": "learning", "status": "active",
                                    "scope_key": "role:qa", "origin_project": "nimbus",
                                    "created": "2026-12-02T00:00:00+00:00",
                                    "updated": "2026-12-02T00:00:00+00:00"}]],
                    "distances": [[0.1]]}
        return {"ids": [[]], "documents": [[]], "metadatas": [[]], "distances": [[]]}


@pytest.fixture
def _query(monkeypatch):
    cols = {}

    async def _chroma():
        return object()

    async def _proj(client, project):
        return cols.setdefault(f"proj_{project}", _QCol(f"proj_{project}"))

    async def _shared(client, kind):
        return cols.setdefault(f"shared_{kind}", _QCol(f"shared_{kind}"))

    async def _embed(col, text):
        return None

    async def _noop(*a, **k):
        return None

    from shared_memory import query_config as qc
    monkeypatch.setattr(q, "get_chroma", _chroma)
    monkeypatch.setattr(q, "get_mongo", lambda: None)
    monkeypatch.setattr(q, "get_project_collection", _proj)
    monkeypatch.setattr(q, "get_shared_collection", _shared)
    monkeypatch.setattr(q, "embed_query_once", _embed)
    monkeypatch.setattr(q, "update_access_stats", _noop)
    monkeypatch.setattr(qc, "get_effective_config", lambda db, project=None: {
        "default_expand": True, "default_expand_top": 0, "default_snippet_length": 200,
        "lexical_max": 0, "chunk_index": False, "rerank": False, "shelf_life_decay": False})
    return cols


def _session(sid, roles, tech=()):
    active_sessions[sid] = {"claude_instance": "a", "project": "other", "role": "agent",
                            "allowed_projects": ["other"], "roles": list(roles),
                            "tech": list(tech)}


async def test_query_reads_scoped_only_for_own_keys(_query):
    _session("qa1", ["qa"], ["csharp"])
    out = json.loads(await q.memory_query("qa1", "how to verify"))
    w = _query["shared_scoped"].wheres[0]
    assert {"scope_key": {"$in": ["role:qa", "tech:csharp"]}} in w["$and"]
    hit = [r for r in out["results"] if r["source"] == "role:qa"]
    assert hit and hit[0]["origin_project"] == "nimbus"


async def test_query_without_roles_never_touches_scoped(_query):
    _session("plain", [])
    await q.memory_query("plain", "how to verify")
    assert "shared_scoped" not in _query
    assert "shared_patterns" in _query


# ---------------------------------------------------------------------------
# guidelines
# ---------------------------------------------------------------------------

class _GCursor(list):
    def sort(self, *a, **k):
        return self


class _GCol:
    def __init__(self, rows):
        self.rows = rows
        self.upserts = []

    def find(self, q, *a, **k):
        return _GCursor(r for r in self.rows
                        if r["scope"] == q.get("scope") and r.get("active", True))

    def find_one(self, q, *a, **k):
        return None

    def update_one(self, filt, update, upsert=False):
        self.upserts.append((filt, update))


class _GDB:
    def __init__(self, rows):
        self.guidelines = _GCol(rows)


def test_guidelines_role_layer(monkeypatch):
    rows = [{"name": "g", "scope": "global", "rule": "G", "priority": 10},
            {"name": "p", "scope": "nimbus", "rule": "P", "priority": 20},
            {"name": "r", "scope": "role:qa", "rule": "R", "priority": 30},
            {"name": "c", "scope": "role:coder", "rule": "C", "priority": 30}]
    monkeypatch.setattr(g_mod, "get_mongo", lambda: _GDB(rows))
    got = g_mod.get_guidelines_for_session("nimbus", roles=["qa"])
    assert [(g["scope"], g["rule"]) for g in got] == [
        ("global", "G"), ("project:nimbus", "P"), ("role:qa", "R")]
    assert [g["rule"] for g in g_mod.get_guidelines_for_session("nimbus")] == ["G", "P"]


def test_guidelines_invariant_layer_sorts_first(monkeypatch):
    rows = [{"name": "g", "scope": "global", "rule": "G", "priority": 1},
            {"name": "p", "scope": "nimbus", "rule": "P", "priority": 2},
            {"name": "i", "scope": "global", "rule": "I", "priority": 90, "invariant": True}]
    monkeypatch.setattr(g_mod, "get_mongo", lambda: _GDB(rows))
    got = g_mod.get_guidelines_for_session("nimbus")
    assert [(g["scope"], g["rule"]) for g in got] == [
        ("invariant", "I"), ("global", "G"), ("project:nimbus", "P")]


async def test_guideline_set_normalizes_role_scope_and_refuses_tech(monkeypatch):
    db = _GDB([])
    monkeypatch.setattr(g_mod, "get_mongo", lambda: db)
    out = json.loads(await g_mod.memory_guidelines("set", name="x", rule="y", scope="role:Tester"))
    assert "error" not in out
    assert db.guidelines.upserts[0][0] == {"name": "x", "scope": "role:qa"}
    out = json.loads(await g_mod.memory_guidelines("set", name="x", rule="y", scope="tech:go"))
    assert "error" in out


# ---------------------------------------------------------------------------
# skills
# ---------------------------------------------------------------------------

class _SCol:
    def __init__(self, rows):
        self.rows = rows

    def find(self, q, *a, **k):
        out = []
        for r in self.rows:
            if r["project"] != q["project"] or r["status"] != q["status"]:
                continue
            if "$or" in q:
                sc = r.get("scope") or {}
                ok = any((sc.get("role") in c.get("scope.role", {}).get("$in", []))
                         or (sc.get("tech") in c.get("scope.tech", {}).get("$in", []))
                         for c in q["$or"])
                if not ok:
                    continue
            out.append(r)
        return out


def _skill(sid, project, **scope):
    return {"_id": sid, "name": sid, "trigger": "t", "project": project, "status": "active",
            "updated": "2026-12-01", "scope": {"project": project, **scope}}


def test_skills_match_declared_roles_and_cross_project(monkeypatch):
    rows = [_skill("proj-qa", "nimbus", role="qa"),
            _skill("proj-coder", "nimbus", role="coder"),
            _skill("any", "nimbus"),
            _skill("shared-qa", "", role="qa"),
            _skill("shared-plain", ""),
            _skill("cs-only", "nimbus", tech="csharp"),
            _skill("shared-go", "", tech="go")]
    monkeypatch.setattr(sk, "get_mongo", lambda: type("D", (), {"skills": _SCol(rows)})())
    ids = {d["id"] for d in sk.get_scope_matched_skills("nimbus", "frames-team",
                                                         roles=["qa"], tech=["go"])}
    assert ids == {"proj-qa", "any", "shared-qa", "shared-go"}
    legacy = {d["id"] for d in sk.get_scope_matched_skills("nimbus", "frames-team", "a qa agent")}
    assert legacy == {"proj-qa", "any"}


# ---------------------------------------------------------------------------
# start_session
# ---------------------------------------------------------------------------

class _FColl:
    def __init__(self):
        self.update_calls = []

    def find_one(self, *a, **k):
        return None

    def find(self, *a, **k):
        return []

    def update_one(self, filt, update, upsert=False):
        self.update_calls.append({"filter": filt, "update": update})


class _FMongo:
    def __init__(self):
        self._cols = {}

    def __getattr__(self, name):
        if name.startswith("_"):
            raise AttributeError(name)
        return self._cols.setdefault(name, _FColl())


class _FChroma:
    def __init__(self):
        self.wheres = []

    async def query(self, *a, where=None, **k):
        self.wheres.append(where)
        return {"documents": [[]], "metadatas": [[]], "ids": [[]], "distances": [[]]}

    async def get(self, *a, **k):
        return {"documents": [], "metadatas": [], "ids": []}


@pytest.fixture
def _wired(monkeypatch):
    db = _FMongo()
    db.projects.find_one = lambda *a, **k: {"name": "nimbus", "admins": ["human"],
                                            "stack": ["csharp"]}
    chroma_coll = _FChroma()

    async def _chroma():
        return object()

    async def _coll(*a, **k):
        return chroma_coll

    async def _empty(*a, **k):
        return []

    monkeypatch.setattr(sessions_mod, "get_mongo", lambda: db)
    monkeypatch.setattr(sessions_mod, "get_chroma", _chroma)
    monkeypatch.setattr(sessions_mod, "get_project_collection", _coll)
    monkeypatch.setattr(sessions_mod, "get_shared_collection", _coll)
    monkeypatch.setattr(sessions_mod, "get_relevant_locks_for_session", lambda *a: [])
    monkeypatch.setattr(sessions_mod, "get_pending_signals", lambda *a: [])
    monkeypatch.setattr(sessions_mod, "get_blocking_others", lambda *a: [])
    monkeypatch.setattr(sessions_mod, "get_recent_modifications", _empty)
    monkeypatch.setattr(sessions_mod, "get_interface_updates", _empty)
    seen = {}

    def _guidelines(project, roles=None):
        seen["roles"] = roles
        rows = [{"rule": "G", "scope": "global"}, {"rule": "P", "scope": "project:nimbus"}]
        if roles:
            rows.append({"rule": "R", "scope": f"role:{roles[0]}"})
        return rows

    monkeypatch.setattr(g_mod, "get_guidelines_for_session", _guidelines)
    monkeypatch.setattr(g_mod, "get_guidelines_version", lambda db=None: 2)
    return db, chroma_coll, seen


async def test_start_session_with_roles(_wired):
    db, chroma_coll, seen = _wired
    out = json.loads(await sessions_mod.memory_start_session(
        project="nimbus", claude_instance="qa-bot", role_description="qa",
        roles=["Tester"], runtime={"model": "kimi-k2", "capabilities": {"push": "tmux"},
                                   "bad.key": 1}))
    assert out["roles"] == ["qa"] and out["tech"] == ["csharp"]
    assert any("Tester" in w for w in out["role_warnings"])
    assert seen["roles"] == ["qa"]
    rules = out["guidelines"]["rules"]
    assert rules[:3] == ["G", "[project:nimbus] P", "[role:qa] R"]
    assert rules[-1] == sessions_mod.ROLE_PRECEDENCE_RULE
    sess = active_sessions[out["session_id"]]
    assert sess["roles"] == ["qa"] and sess["tech"] == ["csharp"]
    assert sess["runtime"] == {"model": "kimi-k2", "capabilities": {"push": "tmux"}}
    assert any({"scope_key": {"$in": ["role:qa", "tech:csharp"]}} in (w or {}).get("$and", [])
               for w in chroma_coll.wheres)
    dir_sets = [c["update"].get("$set", {}) for c in db.agent_directory.update_calls]
    assert any(s.get("roles") == ["qa"] and s.get("last_runtime") for s in dir_sets)


async def test_start_session_without_roles_is_unchanged(_wired, monkeypatch):
    db, chroma_coll, seen = _wired
    # A project with no stack: nothing to derive, so no new keys at all.
    db.projects.find_one = lambda *a, **k: {"name": "nimbus", "admins": ["human"]}
    out = json.loads(await sessions_mod.memory_start_session(
        project="nimbus", claude_instance="plain", role_description="x"))
    for k in ("roles", "tech", "role_warnings", "role_learnings"):
        assert k not in out
    assert out["guidelines"]["rules"] == ["G", "P"]
    assert seen["roles"] == []
    dir_sets = [c["update"].get("$set", {}) for c in db.agent_directory.update_calls]
    assert not any("roles" in s for s in dir_sets)


async def test_start_session_labels_invariants_with_and_without_roles(_wired, monkeypatch):
    db, chroma_coll, seen = _wired
    db.projects.find_one = lambda *a, **k: {"name": "nimbus", "admins": ["human"]}

    def _guidelines(project, roles=None):
        rows = [{"rule": "I", "scope": "invariant"}, {"rule": "G", "scope": "global"},
                {"rule": "P", "scope": "project:nimbus"}]
        if roles:
            rows.append({"rule": "R", "scope": f"role:{roles[0]}"})
        return rows

    monkeypatch.setattr(g_mod, "get_guidelines_for_session", _guidelines)
    lab = sessions_mod.INVARIANT_LABEL
    out = json.loads(await sessions_mod.memory_start_session(
        project="nimbus", claude_instance="plain", role_description="x"))
    assert out["guidelines"]["rules"] == [f"{lab} I", "G", "P"]
    out = json.loads(await sessions_mod.memory_start_session(
        project="nimbus", claude_instance="qa-bot", role_description="x", roles=["qa"]))
    assert out["guidelines"]["rules"][:4] == [f"{lab} I", "G", "[project:nimbus] P", "[role:qa] R"]
