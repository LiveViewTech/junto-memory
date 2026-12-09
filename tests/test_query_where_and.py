"""memory_query: status + memory_types must reach Chroma as ONE $and operator.

Chroma rejects a where with two top-level keys ("Expected where to have exactly
one operator"). memory_query built {"status": "active", "type": {"$in": [...]}}
so every memory_types query errored on every collection and came back empty
with scan_errors (juntoTom, msg_20e062aa714c).
"""

import asyncio
import json

import shared_memory.query_config as qc
import shared_memory.tools.query as q


def _run(coro):
    return asyncio.new_event_loop().run_until_complete(coro)


class StrictCol:
    """Rejects multi-operator wheres the way Chroma does."""

    def __init__(self, name):
        self.name, self.wheres = name, []

    async def query(self, query_texts=None, query_embeddings=None, n_results=3, where=None):
        self.wheres.append(where)
        if where is not None and len(where) != 1:
            raise ValueError(f"Expected where to have exactly one operator, got {where}")
        meta = {"title": "T", "status": "active", "type": "learning"}
        return {"ids": [["d1"]], "documents": [["body"]], "metadatas": [[meta]],
                "distances": [[0.2]]}


def _setup(monkeypatch):
    cols = {"proj": StrictCol("proj_x"), "patterns": StrictCol("shared_patterns"),
            "context": StrictCol("shared_context")}

    async def _ret(v):
        return v

    async def _noop(*a, **k):
        return None
    monkeypatch.setattr(q, "require_session", lambda sid: None)
    monkeypatch.setitem(q.active_sessions, "s", {"claude_instance": "t"})
    monkeypatch.setattr(q, "get_chroma", lambda: _ret(object()))
    monkeypatch.setattr(q, "get_mongo", lambda: None)
    monkeypatch.setattr(q, "get_project_collection", lambda c, p: _ret(cols["proj"]))
    monkeypatch.setattr(q, "get_shared_collection", lambda c, n: _ret(cols[n]))
    monkeypatch.setattr(q, "embed_query_once", lambda col, text: _ret([0.1]))
    monkeypatch.setattr(q, "update_access_stats", _noop)
    cfg = {"default_expand": True, "default_expand_top": 0, "default_snippet_length": 200,
           "lexical_max": 0, "chunk_index": False, "rerank": False, "rerank_min": 0.5}
    monkeypatch.setattr(qc, "get_effective_config", lambda db, project=None: cfg)
    return cols


def test_memory_types_query_scans_without_errors(monkeypatch):
    cols = _setup(monkeypatch)
    d = json.loads(_run(q.memory_query("s", "x", project="x", memory_types=["learning"])))
    assert not d.get("scan_errors"), d.get("scan_errors")
    assert d["results"], "results must not be empty"
    for col in cols.values():
        for w in col.wheres:
            assert w == {"$and": [{"status": "active"}, {"type": {"$in": ["learning"]}}]}


def test_single_condition_stays_unwrapped(monkeypatch):
    cols = _setup(monkeypatch)
    _run(q.memory_query("s", "x", project="x"))
    assert cols["proj"].wheres[0] == {"status": "active"}
