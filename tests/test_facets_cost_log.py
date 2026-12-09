"""facets_cost_log (design:facets-ablation-v0): one row per extraction run with
the local-model call count and duration, written even when extraction fails."""

import asyncio

from shared_memory import claim_gate, facets


class _Col:
    def __init__(self):
        self.rows = []

    def create_index(self, *a, **k):
        pass

    def insert_one(self, doc):
        self.rows.append(doc)


class _DB:
    def __init__(self):
        self.facets_cost_log = _Col()
        self.stored = {}

    def __getattr__(self, name):  # learning_facets / learning_claims writes
        raise AttributeError(name)


class _Chroma:
    async def get(self, ids, include=None):
        return {"metadatas": [{}]}

    async def update(self, **k):
        pass


def test_cost_row_on_success(monkeypatch):
    db = _DB()

    async def fake_claim(client, title, details, task=None):
        return "A claim."

    async def one(*a, **k):
        return "durable"

    async def trig(*a, **k):
        return ["when X"]

    monkeypatch.setattr(claim_gate, "_cached_claim", lambda db, i: None)
    monkeypatch.setattr(claim_gate, "_cache_claim", lambda db, i, c: None)
    monkeypatch.setattr(claim_gate, "extract_claim", fake_claim)
    monkeypatch.setattr(facets, "extract_operation", one)
    monkeypatch.setattr(facets, "extract_shelf_life", one)
    monkeypatch.setattr(facets, "extract_trigger", trig)
    monkeypatch.setattr(facets, "_store_facets", lambda db, i, f: None)
    asyncio.run(facets._extract_and_store(db, _Chroma(), "learning_x", "T", "body"))
    row = db.facets_cost_log.rows[0]
    assert row["doc_id"] == "learning_x" and row["calls"] == 4 and row["ok"] is True
    assert row["seconds"] >= 0 and "model" in row


def test_cost_row_on_failure(monkeypatch):
    db = _DB()

    async def boom(*a, **k):
        raise RuntimeError("model down")

    monkeypatch.setattr(claim_gate, "_cached_claim", lambda db, i: "cached")
    monkeypatch.setattr(facets, "extract_operation", boom)
    asyncio.run(facets._extract_and_store(db, _Chroma(), "learning_y", "T", "body"))
    row = db.facets_cost_log.rows[0]
    assert row["ok"] is False and row["calls"] == 3
