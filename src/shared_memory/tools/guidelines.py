"""Guidelines tools - server-managed behavioral rules for agents."""

import json

from mcp.server.fastmcp import Context

from shared_memory import config
from shared_memory.app import mcp
from shared_memory.clients import get_mongo
from shared_memory.helpers import utc_now_iso

# Global-scope guidelines are CODE-MANAGED: the source of truth is
# GLOBAL_GUIDELINES in src/shared_memory/global_guidelines.py, re-asserted into
# db.guidelines by seed_global_guidelines() on every boot. A live DB edit to a
# global row is therefore reverted at the next restart, which used to happen
# SILENTLY — memory_guidelines(set/delete) returned success and the change
# vanished hours later. This tool now REFUSES to set or delete global rows so the
# API can no longer modify them at all (Tom, 2026-08-11: "the global rules are
# only set or changed with my approval to you" — learning_66a2a5d8bb8f13c1). The
# boot seeder writes db.guidelines directly and does NOT route through this tool,
# so it is unaffected by this guard.
GLOBAL_WRITE_REFUSAL = (
    "Global-scope guidelines are code-managed and cannot be set or deleted via "
    "memory_guidelines. The source of truth is GLOBAL_GUIDELINES in "
    "src/shared_memory/global_guidelines.py — edit it there and deploy (the boot "
    "seeder re-asserts it on every server). Governance: global rules change ONLY "
    "with Tom's approval routed through memory@junto (learning_66a2a5d8bb8f13c1). "
    "Project-scoped guidelines (scope=<project>) are still writable here."
)


# A project or role rule may not reuse an invariant's name: it would read as an
# override of a rule no layer may override (design:agent-roles-v0 §4, Tom
# 2026-12-03). Name-level only; the semantic conflict check is guideline_conflicts.check_rule.
INVARIANT_SHADOW_REFUSAL = (
    "'{name}' is a global INVARIANT guideline; no project or role rule may use "
    "its name. Pick another name. Invariants change only in code, with the "
    "approval of the human who owns this server (src/shared_memory/global_guidelines.py)."
)

OWNER_PHRASE = "the human who owns this Junto server"


def _with_owner(rule: str) -> str:
    """Name the server owner inside an invariant rule when JUNTO_OWNER_NAME is set.

    Only the first occurrence of OWNER_PHRASE is suffixed ("... server (Name)");
    the stored rule text stays generic, so the public code ships no names.
    """
    owner = config.SERVER_OWNER_NAME
    if not owner or OWNER_PHRASE not in rule:
        return rule
    return rule.replace(OWNER_PHRASE, f"{OWNER_PHRASE} ({owner})", 1)


def get_guidelines_for_session(project: str = None, roles: list = None) -> list:
    """Fetch all applicable guidelines for a session.

    Returns global + role (scope "role:<name>", design:agent-roles-v0) +
    project guidelines, sorted by priority. Each row's `scope` names its layer;
    precedence on a conflict is invariant > project > role > global.
    A global row with invariant=True comes back as scope "invariant" and sorts
    ahead of every other row (design:agent-roles-v0 §4, layer 1).
    Called internally by memory_start_session.
    """
    db = get_mongo()
    if db is None:
        return []

    guidelines = []

    # Global guidelines (scope="global")
    for doc in db.guidelines.find({"scope": "global", "active": True}).sort("priority", 1):
        guidelines.append({
            "name": doc["name"],
            "scope": "invariant" if doc.get("invariant") else "global",
            "rule": _with_owner(doc["rule"]) if doc.get("invariant") else doc["rule"],
            "priority": doc.get("priority", 50),
        })

    # Project-specific guidelines
    if project:
        normalized = project.lower().replace("-", "_").replace(" ", "_")
        for doc in db.guidelines.find({"scope": normalized, "active": True}).sort("priority", 1):
            guidelines.append({
                "name": doc["name"],
                "scope": f"project:{project}",
                "rule": doc["rule"],
                "priority": doc.get("priority", 50),
            })

    # Role guidelines (one layer per declared role)
    for role in roles or []:
        for doc in db.guidelines.find({"scope": f"role:{role}", "active": True}).sort("priority", 1):
            guidelines.append({
                "name": doc["name"],
                "scope": f"role:{role}",
                "rule": doc["rule"],
                "priority": doc.get("priority", 50),
            })

    # Invariants first, then by priority (lower = more important)
    guidelines.sort(key=lambda g: (g["scope"] != "invariant", g["priority"]))

    return guidelines


def get_guidelines_version(db=None) -> int:
    """Monotonic corpus version (design:guideline-trim-v0 instrumentation).

    Bumped by any script/tool that mutates the guidelines corpus; stamped into
    every session record at start so compliance data is attributable to the
    exact block the agent held (trickle adoption becomes a natural experiment,
    not a confound). 0 = pre-versioning corpus."""
    if db is None:
        db = get_mongo()
    if db is None:
        return 0
    try:
        doc = db.guidelines_meta.find_one({"_id": "version"})
        return int(doc["value"]) if doc else 0
    except Exception:
        return 0


def bump_guidelines_version(db, actor: str) -> int:
    """Increment the corpus version. Call from any corpus mutation path."""
    from shared_memory.helpers import utc_now
    doc = db.guidelines_meta.find_one_and_update(
        {"_id": "version"},
        {"$inc": {"value": 1}, "$set": {"updated": utc_now(), "updated_by": actor}},
        upsert=True, return_document=True,
    )
    return int(doc["value"]) if doc else 1


def _resolve_named(db, name: str, normalized_scope: str):
    """Find the guideline row `name` for get/delete -> (doc|None, error|None).

    scope given (not "global") -> that project's row only. scope left at the
    default "global" -> the global row if one exists, else the single project
    row with that name; several project rows -> an error naming their scopes.
    """
    if normalized_scope != "global":
        return db.guidelines.find_one({"name": name, "scope": normalized_scope}), None
    rows = list(db.guidelines.find({"name": name}))
    for row in rows:
        if row.get("scope") == "global":
            return row, None
    if len(rows) > 1:
        scopes = sorted(r.get("scope", "") for r in rows)
        return None, {"error": f"Guideline '{name}' exists in several projects {scopes}; pass scope=<project>",
                      "scopes": scopes}
    return (rows[0] if rows else None), None


@mcp.tool()
async def memory_guidelines(
    action: str,
    name: str = None,
    rule: str = None,
    scope: str = "global",
    priority: int = 50,
    ctx: Context = None
) -> str:
    """
    Manage server-side behavioral guidelines that ALL agents receive at session start.

    These replace CLAUDE.md rules — update once here, every agent on every machine
    picks them up immediately on their next session.

    Actions:
        list   - Show all guidelines (optionally filtered by scope)
        set    - Create or update a guideline (requires name + rule)
        delete - Remove a guideline by name (+ scope when the name exists in
                 several projects)
        get    - Get a single guideline by name (+ scope, same rule)
        check  - Dry run: run the conflict check for `rule` at `scope`
                 (project or role:<name>) WITHOUT writing anything

    CONFLICT CHECK (design:agent-roles-v0 §4, advisory): `set` and `check` on a
    project or role rule compare it with the invariant, global and other-layer
    rules an agent can hold alongside it, using the local judge model. The
    reply carries `conflict_check` {status, conflicts: [{name, scope, layer,
    wins, meaning}], note}. `wins` follows invariant > project > role > global
    ("existing" = your rule loses where they clash; "ambiguous" = same layer).
    It never blocks the write; hits are uncalibrated, so read each one. It can
    take tens of seconds (one model call per ~14K chars of compared rules).

    ⛔ GLOBAL SCOPE IS READ-ONLY THROUGH THIS TOOL. `set` and `delete` on a
    global-scope guideline are refused with an error — global rules are
    code-managed in src/shared_memory/global_guidelines.py and re-seeded on every
    boot. `list`/`get` still work at every scope. Project-scoped rules
    (scope=<project>) remain fully writable.

    Args:
        action: One of: list, set, delete, get, check
        name: Guideline name (e.g., "freshness_check", "function_registry").
            Unique per scope: the same name can be set once in each project.
        rule: The behavioral rule text. Be explicit — agents will follow this literally.
        scope: "global" (all projects), a project name for project-specific rules,
            or "role:<name>" for every agent holding that role in any project
            (design:agent-roles-v0; Tom approves role rules like global ones)
        priority: 1-100, lower = shown first. Default 50.
    """
    db = get_mongo()
    if db is None:
        return json.dumps({"error": "MongoDB not available"})

    if (scope or "").strip().lower().startswith(("role:", "tech:")):
        # design:agent-roles-v0: role layer. Same name normalization as
        # start_session's roles, so "role:Tester" lands on "role:qa".
        from shared_memory import roles as roles_mod
        try:
            _kind, _rname = roles_mod.parse_scope(
                scope, roles_mod.load_registry(db), known_only=(action == "set"))
        except ValueError as e:
            return json.dumps({"error": str(e)})
        if _kind != "role":
            return json.dumps({"error": "tech-scoped guidelines are not supported "
                                        "(design:agent-roles-v0 §4); use scope='role:<name>' "
                                        "or record a tech-scoped learning"})
        normalized_scope = f"role:{_rname}"
    else:
        normalized_scope = scope.lower().replace("-", "_").replace(" ", "_")

    if action == "list":
        query = {}
        if scope != "global":
            query["scope"] = normalized_scope
        docs = list(db.guidelines.find(query).sort("priority", 1))
        guidelines = []
        for doc in docs:
            guidelines.append({
                "name": doc["name"],
                "scope": doc["scope"],
                "rule": doc["rule"],
                "priority": doc.get("priority", 50),
                "active": doc.get("active", True),
                "invariant": bool(doc.get("invariant")),
                "updated": doc.get("updated", ""),
                "updated_by": doc.get("updated_by", ""),
            })
        return json.dumps({"guidelines": guidelines, "count": len(guidelines)}, indent=2)

    elif action == "set":
        if normalized_scope == "global":
            return json.dumps({"error": GLOBAL_WRITE_REFUSAL, "scope": "global", "rejected": True})
        if not name or not rule:
            return json.dumps({"error": "Both 'name' and 'rule' are required for set action"})
        if db.guidelines.find_one({"name": name, "scope": "global", "invariant": True}):
            return json.dumps({"error": INVARIANT_SHADOW_REFUSAL.format(name=name),
                               "scope": normalized_scope, "rejected": True})

        now = utc_now_iso()
        # Keyed on (name, scope): the same rule name can exist once per project
        # (e.g. park_on_idle_nudge in nimbus + junto). Name-only keying moved
        # the row between scopes on 2026-10-26.
        existing = db.guidelines.find_one({"name": name, "scope": normalized_scope})

        db.guidelines.update_one(
            {"name": name, "scope": normalized_scope},
            {"$set": {
                "name": name,
                "rule": rule,
                "scope": normalized_scope,
                "priority": max(1, min(100, priority)),
                "active": True,
                "updated": now,
            }},
            upsert=True
        )

        action_taken = "updated" if existing else "created"

        try:
            from shared_memory.audit import log_audit
            log_audit(f"guideline.{action_taken}", "admin", normalized_scope,
                      {"name": name, "priority": priority})
        except Exception:
            pass

        from shared_memory.guideline_conflicts import check_rule
        conflict_check = await check_rule(db, name, normalized_scope, rule)
        return json.dumps({"status": action_taken, "name": name, "scope": normalized_scope,
                           "priority": priority, "conflict_check": conflict_check})

    elif action == "delete":
        if not name:
            return json.dumps({"error": "'name' is required for delete action"})
        # Guard on the TARGET's actual scope, not the (default-global) scope param:
        # a caller deleting a project rule need not pass scope, so we must not
        # infer intent from it. A global row is code-managed and undeletable here.
        # With a project scope passed, delete exactly that row; without one,
        # the name must be unambiguous among project rows.
        target, err = _resolve_named(db, name, normalized_scope)
        if err:
            return json.dumps(err)
        if target and target.get("scope") == "global":
            return json.dumps({"error": GLOBAL_WRITE_REFUSAL, "scope": "global", "rejected": True})
        result = db.guidelines.delete_one({"_id": target["_id"]}) if target else None
        if result is not None and result.deleted_count:
            try:
                from shared_memory.audit import log_audit
                log_audit("guideline.deleted", "admin", target.get("scope", ""), {"name": name})
            except Exception:
                pass
            return json.dumps({"status": "deleted", "name": name, "scope": target.get("scope")})
        return json.dumps({"error": f"Guideline '{name}' not found"})

    elif action == "get":
        if not name:
            return json.dumps({"error": "'name' is required for get action"})
        doc, err = _resolve_named(db, name, normalized_scope)
        if err:
            return json.dumps(err)
        if not doc:
            return json.dumps({"error": f"Guideline '{name}' not found"})
        return json.dumps({
            "name": doc["name"],
            "scope": doc["scope"],
            "rule": doc["rule"],
            "priority": doc.get("priority", 50),
            "active": doc.get("active", True),
            "updated": doc.get("updated", ""),
        }, indent=2)

    elif action == "check":
        if normalized_scope == "global":
            return json.dumps({"error": "check needs scope=<project> or role:<name>; "
                                        "global rules are code-managed"})
        if not rule:
            return json.dumps({"error": "'rule' is required for check action"})
        from shared_memory.guideline_conflicts import check_rule
        result = await check_rule(db, name or "", normalized_scope, rule)
        return json.dumps({"status": "checked", "name": name, "scope": normalized_scope,
                           "written": False, "conflict_check": result}, indent=2)

    else:
        return json.dumps({"error": f"Unknown action '{action}'. Use: list, set, delete, get, check"})
