"""Agent roles + tech scoping (design:agent-roles-v0).

An agent is identified by project (where) + instance (who). Roles add the
KIND of work (coder, qa, ...) and tech adds the technology (csharp, go, ...).
Both are declared at memory_start_session. Roles are a FIXED list kept in the
role_registry collection (Tom 2026-12-03): unknown roles are dropped at session
start and refused on writes, and only the owner adds roles. Tech stays an open
set; tech_usage() flags odd names for the nightly librarian. They select:

    guidelines  scope "role:<name>"           (role layer; tech has none in v0)
    skills      scope.role / scope.tech
    learnings   scope "role:<name>" | "tech:<name>"  → the shared_scoped
                collection, metadata scope_key, visible only to callers
                holding that role/tech, never synced to peers (v0)

Pure helpers, except the registry functions (load_registry, upsert_role,
set_role_status), tech_usage() and leak_terms(), which read or write Mongo.
"""

import difflib
import re
from dataclasses import dataclass, field
from typing import Any, Dict, FrozenSet, Iterable, List, Optional, Tuple

# Chroma shared bucket for role/tech-scoped records (SHARED_PREFIX + this).
SCOPED_BUCKET = "scoped"
SCOPED_COLLECTION = "shared_scoped"

SCOPE_KINDS = ("role", "tech")

# The roles seeded into an EMPTY role_registry (Tom approved this list
# 2026-12-03). After seeding, the collection is the source of truth: edit roles
# with memory_admin role_* or the /admin Roles tab, not here. (machine was
# split out of ops by Tom later on 2026-12-03.)
#   name: (description, aliases, technical)
# technical=False roles do not inherit the project's tech stack.
DEFAULT_ROLES: Dict[str, Tuple[str, List[str], bool]] = {
    "coder": ("Writes and changes code.",
              ["dev", "developer", "engineer", "programmer", "coding"], True),
    "architect": ("Designs systems and the contracts between components.",
                  ["arch", "architecture"], True),
    "qa": ("Tests and verifies work; finds defects.",
           ["tester", "test", "testing", "quality"], True),
    "reviewer": ("Reviews other agents' changes before they land.", ["review"], True),
    "ops": ("DevOps: builds, CI/CD, deploys, releases, backups and service monitoring. "
            "Machine control (hosts, reboots, hypervisors) is the machine role.",
            ["devops", "sre", "infra"], True),
    "machine": ("Controls an actual machine: host/hypervisor avatars, OS updates, reboots, "
                "VMs and containers, hardware and watchdogs.",
                ["host", "host-avatar", "sysadmin", "hypervisor"], True),
    "coordinator": ("Routes work between agents and tracks a project's state.",
                    ["coord", "lead"], True),
    "support": ("Answers users and triages their problems.", ["helpdesk"], False),
    "marketing": ("Marketing: page layout and planning, copy, campaigns, ads and brand "
                  "consistency. Simple web pages count; the web how-to lives in tech:web.",
                  ["ads", "campaigns", "growth"], False),
    "writer": ("Writes docs, copy and other prose.", ["docs", "content", "copywriter"], False),
}

ROLE_REGISTRY_COLLECTION = "role_registry"

TECH_ALIASES: Dict[str, str] = {
    "c#": "csharp", "cs": "csharp", "c-sharp": "csharp",
    "golang": "go", "js": "javascript", "ts": "typescript", "py": "python",
    "node": "nodejs", "node.js": "nodejs", ".net": "dotnet",
    "mongo": "mongodb", "postgres": "postgresql",
    # One umbrella for web work (Tom 2026-12-03): layout, html, css, images,
    # front ends. Split css/images out later only if web lessons get noisy.
    "frontend": "web", "front-end": "web", "webdev": "web", "website": "web",
    "html": "web", "css": "web",
}

# Tech names the librarian treats as normal. Anything else in use is flagged
# (tech_usage), never refused: tech is an open set (Tom 2026-12-03).
KNOWN_TECH = frozenset({
    "csharp", "dotnet", "aspnet", "go", "python", "javascript", "typescript",
    "nodejs", "react", "vue", "svelte", "nextjs", "web", "java",
    "kotlin", "swift", "rust", "c", "cpp", "php", "ruby", "bash", "powershell",
    "sql", "mongodb", "postgresql", "mysql", "sqlite", "redis", "chromadb",
    "docker", "kubernetes", "terraform", "aws", "azure", "gcp", "linux",
    "windows", "nginx", "mqtt", "graphql", "fastapi", "flask", "django",
    "unity", "android", "ios", "esp32", "arduino", "home-assistant", "mcp",
})


@dataclass(frozen=True)
class RoleRegistry:
    """The active roles and their aliases (alias and name -> canonical name)."""
    roles: Dict[str, Dict[str, Any]] = field(default_factory=dict)
    aliases: Dict[str, str] = field(default_factory=dict)
    non_technical: FrozenSet[str] = frozenset()

    def names(self) -> List[str]:
        return sorted(self.roles)

    def resolve(self, raw: str) -> Optional[str]:
        """Canonical active role for `raw` (name or alias), else None."""
        low = (raw or "").strip().lower()
        return self.aliases.get(low) or self.aliases.get(_slug(low))


def registry_from_rows(rows: Iterable[Dict[str, Any]]) -> RoleRegistry:
    """Build a RoleRegistry from role_registry rows (retired rows are skipped)."""
    roles: Dict[str, Dict[str, Any]] = {}
    aliases: Dict[str, str] = {}
    non_tech = set()
    for r in rows:
        name = r.get("name")
        if not name or r.get("status", "active") != "active":
            continue
        roles[name] = r
        aliases[name] = name
        for a in r.get("aliases") or []:
            aliases.setdefault(str(a).lower(), name)
        if not r.get("technical", True):
            non_tech.add(name)
    return RoleRegistry(roles, aliases, frozenset(non_tech))


def _default_rows() -> List[Dict[str, Any]]:
    return [{"name": n, "description": d, "aliases": list(a), "technical": t,
             "status": "active"} for n, (d, a, t) in DEFAULT_ROLES.items()]


DEFAULT_REGISTRY = registry_from_rows(_default_rows())


def load_registry(db) -> RoleRegistry:
    """The live role registry. Seeds DEFAULT_ROLES into an empty collection.

    Seeding only ever happens on an EMPTY collection, so a role the owner
    retired is never re-added. Falls back to DEFAULT_REGISTRY when Mongo is
    unavailable (the defaults are the approved list, so this stays locked).
    """
    if db is None:
        return DEFAULT_REGISTRY
    try:
        col = db[ROLE_REGISTRY_COLLECTION]
        if col.estimated_document_count() == 0:
            from shared_memory.helpers import utc_now
            now = utc_now()
            for row in _default_rows():
                col.update_one({"_id": row["name"]},
                               {"$setOnInsert": {**row, "created_at": now,
                                                 "created_by": "seed"}},
                               upsert=True)
        return registry_from_rows(col.find({}))
    except Exception:
        return DEFAULT_REGISTRY


def list_roles(db, include_retired: bool = False) -> List[Dict[str, Any]]:
    """Registry rows for display (seeds first, like load_registry)."""
    load_registry(db)
    if db is None:
        return _default_rows()
    q = {} if include_retired else {"status": "active"}
    out = []
    for r in db[ROLE_REGISTRY_COLLECTION].find(q).sort("name", 1):
        r.pop("_id", None)
        out.append(r)
    return out


def upsert_role(db, name: str, description: Optional[str], aliases: Optional[List[str]],
                technical: Optional[bool], actor: str, mode: Optional[str] = None
                ) -> Dict[str, Any]:
    """Add a role, or update one's description/aliases/technical. Owner-only
    (the caller checks). Re-activates a retired role of the same name.
    mode="add" refuses an existing active role; mode="update" refuses an
    unknown one; None does either."""
    from shared_memory.helpers import utc_now
    slug = _slug(name or "")
    if not slug or not re.fullmatch(r"[a-z][a-z0-9-]{1,30}", slug):
        return {"error": f"invalid role name {name!r}: 2-31 chars, a-z 0-9 and '-', "
                         "starting with a letter"}
    reg = load_registry(db)
    clean_aliases = None
    if aliases is not None:
        clean_aliases = []
        for a in aliases:
            a2 = _slug(str(a))
            if not a2 or a2 == slug:
                continue
            owner = reg.aliases.get(a2)
            if owner and owner != slug:
                return {"error": f"alias {a2!r} already belongs to role {owner!r}"}
            if a2 not in clean_aliases:
                clean_aliases.append(a2)
    if slug not in reg.roles and reg.aliases.get(slug):
        return {"error": f"{slug!r} is already an alias of role {reg.aliases[slug]!r}"}
    col = db[ROLE_REGISTRY_COLLECTION]
    existing = col.find_one({"_id": slug})
    if mode == "add" and existing is not None and existing.get("status") == "active":
        return {"error": f"role {slug!r} already exists; update it instead"}
    if mode == "update" and existing is None:
        return {"error": f"unknown role {slug!r}; add it instead"}
    now = utc_now()
    if existing is None and not (description or "").strip():
        return {"error": "a new role needs a description"}
    sets: Dict[str, Any] = {"name": slug, "status": "active", "updated_at": now,
                            "updated_by": actor}
    if description is not None and description.strip():
        sets["description"] = description.strip()[:300]
    if clean_aliases is not None:
        sets["aliases"] = clean_aliases
    if technical is not None:
        sets["technical"] = bool(technical)
    on_insert = {"created_at": now, "created_by": actor}
    if existing is None:
        if clean_aliases is None:
            on_insert["aliases"] = []
        if technical is None:
            on_insert["technical"] = True
    col.update_one({"_id": slug}, {"$set": sets, "$setOnInsert": on_insert}, upsert=True)
    _log_change(db, actor, "add" if existing is None else
                ("reactivate" if existing.get("status") == "retired" else "update"), slug, sets)
    row = col.find_one({"_id": slug}, {"_id": 0})
    return {"ok": True, "action": "added" if existing is None else "updated", "role": row}


def set_role_status(db, name: str, status: str, actor: str) -> Dict[str, Any]:
    """Retire or re-activate a role. Retiring hides it from new sessions and
    refuses new role:<name> writes; existing records stay but stop surfacing."""
    if status not in ("active", "retired"):
        return {"error": "status must be 'active' or 'retired'"}
    from shared_memory.helpers import utc_now
    slug = _slug(name or "")
    col = db[ROLE_REGISTRY_COLLECTION]
    load_registry(db)
    r = col.update_one({"_id": slug}, {"$set": {"status": status, "updated_at": utc_now(),
                                                 "updated_by": actor}})
    if r.matched_count == 0:
        return {"error": f"unknown role {slug!r}"}
    _log_change(db, actor, "retire" if status == "retired" else "reactivate", slug, {})
    return {"ok": True, "role": slug, "status": status}


def _log_change(db, actor, action, role, fields) -> None:
    try:
        from shared_memory.helpers import utc_now
        db.config_changes.insert_one({
            "ts": utc_now(), "actor": actor, "section": "roles", "scope": "server",
            "key": role, "action": action,
            "requested": {k: v for k, v in fields.items() if k not in ("updated_at",)},
            "effective_before": None, "effective_after": None,
        })
    except Exception:
        pass


def unknown_role_message(raw: str, registry: RoleRegistry) -> str:
    return (f"unknown role {raw!r}: roles are a fixed list ({', '.join(registry.names())}). "
            "Ask Tom to add a role (memory_admin role_add or the /admin Roles tab).")


_SLUG_RE = re.compile(r"[^a-z0-9.+#-]+")


def _slug(raw: str) -> str:
    s = _SLUG_RE.sub("-", (raw or "").strip().lower())
    return s.strip("-")


def normalize_names(raw: Optional[Iterable[str]], aliases: Dict[str, str]
                    ) -> Tuple[List[str], List[str]]:
    """Lowercase-slug + alias + dedupe a role/tech list (order kept).

    Returns (names, notes). Notes name each alias applied, so start_session
    can show the agent what it was resolved to.
    """
    names: List[str] = []
    notes: List[str] = []
    for item in raw or []:
        if not isinstance(item, str):
            continue
        low = item.strip().lower()
        target = aliases.get(low) or aliases.get(_slug(low)) or _slug(low)
        if not target:
            continue
        if target != _slug(low):
            notes.append(f"{item!r} -> {target!r}")
        if target not in names:
            names.append(target)
    return names, notes


def normalize_roles(raw: Optional[Iterable[str]], registry: RoleRegistry
                    ) -> Tuple[List[str], List[str], List[str]]:
    """Map a role list onto the registry. Returns (roles, alias_notes, unknown)."""
    roles: List[str] = []
    notes: List[str] = []
    unknown: List[str] = []
    for item in raw or []:
        if not isinstance(item, str) or not item.strip():
            continue
        target = registry.resolve(item)
        if target is None:
            unknown.append(item)
            continue
        if target != item.strip().lower():
            notes.append(f"{item!r} -> {target!r}")
        if target not in roles:
            roles.append(target)
    return roles, notes, unknown


def resolve_scopes(roles_arg: Optional[List[str]], tech_arg: Optional[List[str]],
                   profile: Optional[dict], project_stack: Optional[List[str]],
                   registry: Optional[RoleRegistry] = None
                   ) -> Tuple[List[str], List[str], List[str]]:
    """Resolve an agent's (roles, tech, warnings) at session start.

    roles: explicit arg > profile.roles > [], filtered to the registry. An
           unknown or retired role is DROPPED with a warning; the session
           still starts (an agent that can't start is worse than one with no role).
    tech:  explicit arg > profile.tech (when not None) > project stack, the
           last only when some role is technical (or there is no role).
    """
    registry = registry or DEFAULT_REGISTRY
    profile = profile or {}
    warnings: List[str] = []
    src_roles = roles_arg if roles_arg is not None else profile.get("roles")
    roles, notes, unknown = normalize_roles(src_roles, registry)
    warnings += [f"role alias applied: {n}" for n in notes]
    warnings += [unknown_role_message(u, registry) + " Role ignored." for u in unknown]

    if tech_arg is not None:
        src_tech = tech_arg
    elif profile.get("tech") is not None:
        src_tech = profile.get("tech")
    elif not roles or any(r not in registry.non_technical for r in roles):
        src_tech = project_stack or []
    else:
        src_tech = []
    tech, notes = normalize_names(src_tech, TECH_ALIASES)
    warnings += [f"tech alias applied: {n}" for n in notes]
    return roles, tech, warnings


def scope_keys(roles: Iterable[str], tech: Iterable[str]) -> List[str]:
    """The scope_key values a caller may read: role:<r> and tech:<t>."""
    return [f"role:{r}" for r in roles or []] + [f"tech:{t}" for t in tech or []]


def parse_scope(scope: Optional[str], registry: Optional[RoleRegistry] = None,
                known_only: bool = True) -> Tuple[Optional[str], Optional[str]]:
    """Parse a write-side scope string.

    None/"" -> (None, None) (legacy behaviour: project if given, else global).
    "project" / "global" -> (kind, None). "role:<x>" / "tech:<x>" -> (kind,
    normalized name). Raises ValueError on anything else, including a role
    that is not in the registry (DEFAULT_REGISTRY when none is passed).
    known_only=False accepts any role name (slugged) for reads and deletes, so
    records under a retired role stay reachable.
    """
    if scope is None or not str(scope).strip():
        return None, None
    s = str(scope).strip()
    low = s.lower()
    if low in ("project", "global"):
        return low, None
    kind, sep, name = s.partition(":")
    kind = kind.strip().lower()
    if not sep or kind not in SCOPE_KINDS:
        raise ValueError(
            f"invalid scope {scope!r}: use 'project', 'global', 'role:<name>' "
            "or 'tech:<name>'")
    if not name.strip():
        raise ValueError(f"invalid scope {scope!r}: empty {kind} name")
    if kind == "role":
        registry = registry or DEFAULT_REGISTRY
        target = registry.resolve(name)
        if target is None and not known_only:
            target = _slug(name) or None
        if target is None:
            raise ValueError(unknown_role_message(name.strip(), registry))
        return kind, target
    names, _ = normalize_names([name], TECH_ALIASES)
    if not names:
        raise ValueError(f"invalid scope {scope!r}: empty {kind} name")
    return kind, names[0]


def leak_terms(db, project: Optional[str]) -> List[str]:
    """Identifiers that should not appear in a role/tech-scoped record written
    from `project`: the project name and display name. Best-effort; [] on error.

    Deliberately narrow (agent names like 'memory' or 'coordinator' are common
    words). Customer names / hostnames are the librarian's nightly pass (P2).
    """
    if not project:
        return []
    terms = {project}
    try:
        if db is not None:
            row = db.projects.find_one({"name": project}, {"display_name": 1}) or {}
            if row.get("display_name"):
                terms.add(str(row["display_name"]))
    except Exception:
        pass
    return sorted(t for t in terms if t and len(t) >= 3)


def find_leaks(text: str, terms: Iterable[str]) -> List[str]:
    """Terms found in `text` as whole words (case-insensitive)."""
    hits = []
    for t in terms:
        variants = {t, t.replace("_", "-"), t.replace("_", " ")}
        for v in variants:
            if re.search(rf"(?<![A-Za-z0-9]){re.escape(v)}(?![A-Za-z0-9])", text or "", re.I):
                hits.append(t)
                break
    return hits


# Keys that must never hold a secret value in a stored profile: the profile
# carries a REFERENCE (api_key_ref), never the key (design:agent-roles-v0 §2).
_SECRET_KEYS = frozenset({"api_key", "apikey", "key", "token", "secret", "password",
                          "auth_token", "anthropic_auth_token"})


def clean_profile(profile, registry: Optional[RoleRegistry] = None
                  ) -> Tuple[Optional[dict], Optional[str]]:
    """Validate an agent profile for storage. Returns (profile, error).

    Normalizes roles/tech like start_session does; an unknown role is an error. Refuses secret-looking keys
    at any depth and Mongo-unsafe keys. Other fields are stored as given (the
    shape is shared with Apron's per-agent config and will grow).
    """
    if not isinstance(profile, dict):
        return None, "profile must be an object"

    def _walk(node, path):
        if isinstance(node, dict):
            for k, v in node.items():
                if not isinstance(k, str) or not k or "." in k or k.startswith("$"):
                    return f"invalid key {k!r} at {path or 'profile'}"
                if k.lower() in _SECRET_KEYS:
                    return (f"refusing secret-looking field {path + k!r}: store a "
                            "reference in runtime.api_key_ref, never the key")
                err = _walk(v, f"{path}{k}.")
                if err:
                    return err
        elif isinstance(node, list):
            for v in node:
                err = _walk(v, path)
                if err:
                    return err
        return None

    err = _walk(profile, "")
    if err:
        return None, err
    out = dict(profile)
    if "roles" in out:
        registry = registry or DEFAULT_REGISTRY
        out["roles"], _, unknown = normalize_roles(out.get("roles") or [], registry)
        if unknown:
            return None, unknown_role_message(unknown[0], registry)
    if out.get("tech") is not None:
        out["tech"], _ = normalize_names(out.get("tech") or [], TECH_ALIASES)
    return out, None


def tech_usage(db) -> List[Dict[str, Any]]:
    """Every tech name in use, where it is used, and a flag when it looks odd.

    Tech is an open set (Tom 2026-12-03), so nothing is refused; this is what
    the nightly librarian and the /admin Roles tab read. Sources: project
    stacks, stored agent profiles, the roster's resolved tech, and skill
    scope.tech. (Role/tech-scoped learnings live in Chroma and are not read.)
    flag: None | "unknown" (not in KNOWN_TECH) | "near:<name>" (looks like a
    variant of a known or more-used name — a splinter to merge with an alias).
    """
    uses: Dict[str, Dict[str, set]] = {}

    def _add(names, where, who):
        for n in names or []:
            if isinstance(n, str) and n:
                uses.setdefault(n, {}).setdefault(where, set()).add(who)

    if db is None:
        return []
    try:
        for p in db.projects.find({"stack": {"$exists": True}}, {"name": 1, "stack": 1}):
            _add(p.get("stack"), "project_stack", p.get("name"))
        for a in db.registered_agents.find({"profile.tech": {"$type": "array"}},
                                           {"name": 1, "project": 1, "profile.tech": 1}):
            _add((a.get("profile") or {}).get("tech"), "profile",
                 f"{a.get('name')}@{a.get('project')}")
        for a in db.agent_directory.find({"tech": {"$type": "array", "$ne": []}},
                                         {"instance": 1, "project": 1, "tech": 1}):
            _add(a.get("tech"), "agent", f"{a.get('instance')}@{a.get('project')}")
        for sk in db.skills.find({"scope.tech": {"$exists": True}}, {"name": 1, "scope.tech": 1}):
            _add([(sk.get("scope") or {}).get("tech")], "skill", sk.get("name"))
    except Exception:
        pass

    def _count(n):
        return sum(len(v) for v in uses[n].values())

    out = []
    for name in sorted(uses):
        flag = None
        if name not in KNOWN_TECH:
            peers = [k for k in KNOWN_TECH | set(uses) if k != name
                     and (k in KNOWN_TECH or _count(k) > _count(name))]
            near = difflib.get_close_matches(name, peers, n=1, cutoff=0.8)
            flag = f"near:{near[0]}" if near else "unknown"
        out.append({"name": name, "flag": flag, "count": _count(name),
                    "used_by": {k: sorted(v) for k, v in uses[name].items()}})
    return out
