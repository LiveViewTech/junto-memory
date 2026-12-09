"""Write-time guideline conflict check (design:agent-roles-v0 §4, P2).

Pins: which rules a project/role rule is compared against; the precedence
verdict per hit; batching under the judge's context; reply parsing; and the
advisory posture (gate off / model failure never blocks the write).
"""

import asyncio
import json

import shared_memory.guideline_conflicts as gc
import shared_memory.tools.guidelines as gl


class FakeGuidelines:
    def __init__(self, docs):
        self.docs = [dict(d, _id=i) for i, d in enumerate(docs)]

    def find(self, q):
        return [d for d in self.docs if all(d.get(k) == v for k, v in q.items())]

    def find_one(self, q):
        rows = self.find(q)
        return rows[0] if rows else None

    def update_one(self, q, update, upsert=False):
        vals = update.get("$set", {})
        row = self.find_one(q)
        if row:
            row.update(vals)
        elif upsert:
            self.docs.append({**q, **vals, "_id": len(self.docs)})


class FakeDB:
    def __init__(self, docs):
        self.guidelines = FakeGuidelines(docs)


def _row(name, scope, rule="r", invariant=False, active=True):
    return {"name": name, "scope": scope, "rule": rule, "invariant": invariant, "active": active}


CORPUS = [
    _row("inv", "global", "never bypass the gate", invariant=True),
    _row("g", "global", "be concise"),
    _row("p1", "nimbus", "deploy on fridays"),
    _row("p2", "junto", "junto thing"),
    _row("rq", "role:qa", "qa thing"),
    _row("rc", "role:coder", "coder thing"),
    _row("off", "global", "inactive", active=False),
]


def _names(rules):
    return sorted((r["name"], r["layer"]) for r in rules)


def test_project_rule_compares_invariant_global_roles_and_own_project():
    got = gc.comparison_rules(FakeDB(CORPUS), "new", "nimbus")
    assert _names(got) == [("g", "global"), ("inv", "invariant"), ("p1", "project"),
                           ("rc", "role"), ("rq", "role")]


def test_role_rule_compares_invariant_global_projects_and_own_role():
    got = gc.comparison_rules(FakeDB(CORPUS), "new", "role:qa")
    assert _names(got) == [("g", "global"), ("inv", "invariant"), ("p1", "project"),
                           ("p2", "project"), ("rq", "role")]


def test_the_row_being_replaced_is_excluded():
    got = gc.comparison_rules(FakeDB(CORPUS), "p1", "nimbus")
    assert "p1" not in [r["name"] for r in got]


def test_winner_follows_precedence():
    assert gc._winner("project", "invariant") == "existing"
    assert gc._winner("project", "global") == "new"
    assert gc._winner("project", "role") == "new"
    assert gc._winner("role", "project") == "existing"
    assert gc._winner("role", "global") == "new"
    assert gc._winner("role", "role") == "ambiguous"
    assert gc._winner("project", "project") == "ambiguous"


def test_parse_reply():
    assert gc.parse_reply("NONE", 5) == []
    assert gc.parse_reply("none.", 5) == []
    assert gc.parse_reply("3, 1, 3, 9", 5) == [3, 1]
    assert gc.parse_reply("", 5) is None
    assert gc.parse_reply("I think so", 5) is None


def test_batches_respect_the_char_budget():
    rules = [{"rule": "x" * 5000} for _ in range(7)]  # each cut to 3000
    batches = gc._batches(rules)
    assert sum(len(b) for b in batches) == 7
    for b in batches:
        assert sum(min(len(r["rule"]), gc.RULE_HEAD_CHARS) + 40 for r in b) <= gc.BATCH_CHARS


def _check(db, scope, rule, monkeypatch, reply):
    monkeypatch.setenv("JUNTO_CLAIM_GATE_ENABLED", "true")
    prompts = []

    async def fake_chat(client, system, user, max_tokens, extract=False, task=None):
        prompts.append((user, task))
        if isinstance(reply, Exception):
            raise reply
        return reply(user) if callable(reply) else reply

    monkeypatch.setattr(gc.claim_gate, "_chat", fake_chat)
    return asyncio.run(gc.check_rule(db, "new", scope, rule)), prompts


def _index_of(prompt, rule_text):
    for line in prompt.splitlines():
        if line.endswith(rule_text) and line[0].isdigit():
            return line.split(".")[0]
    raise AssertionError(rule_text)


def test_hits_map_back_to_rules_with_verdicts(monkeypatch):
    db = FakeDB(CORPUS)
    res, prompts = _check(
        db, "nimbus", "bypass the gate on fridays", monkeypatch,
        lambda p: f"{_index_of(p, 'never bypass the gate')}, {_index_of(p, 'be concise')}")
    assert res["status"] == "ok" and res["checked"] == 5
    by = {c["name"]: c["wins"] for c in res["conflicts"]}
    assert by == {"inv": "existing", "g": "new"}
    assert prompts[0][1] == "judge"


def test_gate_off_skips_without_calling(monkeypatch):
    monkeypatch.delenv("JUNTO_CLAIM_GATE_ENABLED", raising=False)
    res = asyncio.run(gc.check_rule(FakeDB(CORPUS), "new", "nimbus", "x"))
    assert res["status"] == "skipped" and res["conflicts"] == []


def test_model_failure_is_unavailable_not_raised(monkeypatch):
    res, _ = _check(FakeDB(CORPUS), "nimbus", "x", monkeypatch, RuntimeError("down"))
    assert res["status"] == "unavailable" and res["conflicts"] == []


def test_unparsable_reply_is_unavailable(monkeypatch):
    res, _ = _check(FakeDB(CORPUS), "nimbus", "x", monkeypatch, "hmm")
    assert res["status"] == "unavailable"


def _tool(db, monkeypatch, **kw):
    monkeypatch.setattr(gl, "get_mongo", lambda: db)
    return json.loads(asyncio.run(gl.memory_guidelines(**kw)))


def test_set_writes_even_when_a_conflict_is_found(monkeypatch):
    db = FakeDB(CORPUS)
    _check(db, "nimbus", "x", monkeypatch, "1")  # installs the fake judge
    res = _tool(db, monkeypatch, action="set", name="newp", rule="x", scope="nimbus")
    assert res["status"] == "created"
    assert len(res["conflict_check"]["conflicts"]) == 1
    assert db.guidelines.find_one({"name": "newp", "scope": "nimbus"})


def test_check_action_does_not_write(monkeypatch):
    db = FakeDB(CORPUS)
    _check(db, "role:qa", "x", monkeypatch, "NONE")
    res = _tool(db, monkeypatch, action="check", name="newr", rule="x", scope="role:qa")
    assert res["written"] is False and res["conflict_check"]["status"] == "ok"
    assert db.guidelines.find_one({"name": "newr"}) is None


def test_check_refuses_global_scope(monkeypatch):
    res = _tool(FakeDB(CORPUS), monkeypatch, action="check", rule="x", scope="global")
    assert "error" in res
