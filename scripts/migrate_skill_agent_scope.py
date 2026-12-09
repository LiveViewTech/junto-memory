"""Move legacy instance-name skill roles to agent scope (design:agent-roles-v0 §5, P2).

Before the registry check, memory_register_skill accepted any string as
`role`, and some skills used an agent's instance name (e.g. role="mobile-team").
Those are really agent-scoped. This moves each such `scope.role` to
`scope.agent` and clears `scope.role`, so `role` only ever holds a registry role.

A row is migrated only when its role is NOT a registry role (name or alias)
AND it names a registered agent in the skill's own project. Anything else
that does not resolve is reported and left alone.

Dry run by default. Run inside the server container:

    docker exec -i mcp-rag-arch python - < scripts/migrate_skill_agent_scope.py
    docker exec -i mcp-rag-arch python - --apply < scripts/migrate_skill_agent_scope.py

Idempotent: a migrated row has no role left to move. Undo per row:
    $set {"scope.role": <agent>, "scope.agent": None}
"""

import sys

from shared_memory.clients import get_mongo
from shared_memory.roles import load_registry


def plan(db):
    """Return (moves, unresolved): moves = [(_id, project, name, agent)]."""
    registry = load_registry(db)
    moves, unresolved = [], []
    for d in db.skills.find({"scope.role": {"$nin": [None, ""]}},
                            {"project": 1, "name": 1, "scope": 1}):
        role = d["scope"]["role"]
        if registry.resolve(role):
            continue
        project = d.get("project") or ""
        if project and db.registered_agents.find_one(
                {"project": project, "name": role}, {"_id": 1}):
            moves.append((d["_id"], project, d.get("name"), role))
        else:
            unresolved.append((d["_id"], project or "(shared)", d.get("name"), role))
    return moves, unresolved


def main(argv):
    apply = "--apply" in argv
    db = get_mongo()
    if db is None:
        print("MongoDB unavailable")
        return 1
    moves, unresolved = plan(db)
    for _id, project, name, agent in moves:
        print(f"{'MOVE' if apply else 'would move'}: {project}/{name} ({_id}) role={agent!r} -> agent")
        if apply:
            db.skills.update_one({"_id": _id, "scope.role": agent},
                                 {"$set": {"scope.agent": agent, "scope.role": None}})
    for _id, project, name, role in unresolved:
        print(f"UNRESOLVED (left alone): {project}/{name} ({_id}) role={role!r}")
    print(f"{len(moves)} {'moved' if apply else 'to move'}, {len(unresolved)} unresolved"
          + ("" if apply else " (dry run; pass --apply)"))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
