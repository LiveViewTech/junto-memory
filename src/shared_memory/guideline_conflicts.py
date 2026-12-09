"""Write-time guideline conflict check (design:agent-roles-v0 §4 "Conflict
catching (a)", P2).

When a project or role guideline is set (or pre-checked with action="check"),
the new rule is compared against the rules of the OTHER layers it can meet in
one session, and every contradiction is reported with the layer that wins
under the precedence invariant > project > role > global (Tom's decision 4:
surface real conflicts, never silently resolve them).

What a new rule is compared against:
  project:<P> rule -> invariant + global + every role rule + other <P> rules
  role:<R> rule    -> invariant + global + every project rule + other role:<R> rules
(Different roles never meet: one role per agent, decision 10.)

Failure posture: ADVISORY, NEVER BLOCKS (same as claim_gate). The write is the
load-bearing operation. Gate disabled, endpoint down, timeout, unparsable reply
-> status "unavailable"/"skipped" and the write goes ahead.

Model + transport: claim_gate._chat with the JUDGE model and X-Infer-Task
"judge" (the router's junto allowlist). The judge has num_ctx 8192 on sage, so
existing rules are sent in batches of <= BATCH_CHARS, each rule cut to
RULE_HEAD_CHARS. One call per batch.

Precision is UNCALIBRATED (no eval set yet): the reply says so, and a hit is a
prompt to look, not a verdict.
"""

import logging
import re
from typing import Dict, List, Optional

from shared_memory import claim_gate

logger = logging.getLogger(__name__)

RULE_HEAD_CHARS = 3000
BATCH_CHARS = 14000
REPLY_MAX_TOKENS = 40
CALL_TIMEOUT_S = 60.0

CONFLICT_SYSTEM = (
    "You check behavioral rules given to AI coding agents. You get a NEW rule "
    "and a numbered list of EXISTING rules. An agent may be given the NEW rule "
    "together with any of the EXISTING rules.\n"
    "List the numbers of EXISTING rules that the NEW rule CONTRADICTS: in some "
    "concrete situation, obeying the NEW rule means disobeying that EXISTING "
    "rule (opposite instructions about the same action).\n"
    "NOT a contradiction: different subjects; the NEW rule is stricter, more "
    "specific, or adds a step; the rules complement each other.\n"
    "Reply with ONLY the numbers, comma-separated (e.g. 3, 7), or NONE."
)

PRECEDENCE = ("invariant", "project", "role", "global")


def _layer(scope: str, invariant: bool = False) -> str:
    if invariant:
        return "invariant"
    if scope == "global":
        return "global"
    if scope.startswith("role:"):
        return "role"
    return "project"


def _winner(new_layer: str, other_layer: str) -> str:
    """'existing' / 'new' / 'ambiguous' (same layer) under PRECEDENCE."""
    a, b = PRECEDENCE.index(new_layer), PRECEDENCE.index(other_layer)
    if a == b:
        return "ambiguous"
    return "new" if a < b else "existing"


def comparison_rules(db, name: str, scope: str) -> List[Dict]:
    """The active rules a new (name, scope) rule can meet in one session."""
    new_layer = _layer(scope)
    out = []
    for doc in db.guidelines.find({"active": True}):
        s = doc.get("scope", "")
        if s == scope and doc.get("name") == name:
            continue  # the row being replaced
        layer = _layer(s, bool(doc.get("invariant")))
        if layer in ("invariant", "global"):
            pass
        elif s == scope:
            pass  # same project / same role
        elif new_layer == "project" and layer == "role":
            pass
        elif new_layer == "role" and layer == "project":
            pass
        else:
            continue
        out.append({"name": doc.get("name", ""), "scope": s, "layer": layer,
                    "rule": doc.get("rule", "")})
    return out


def _batches(rules: List[Dict]) -> List[List[Dict]]:
    batches, cur, size = [], [], 0
    for r in rules:
        n = min(len(r["rule"]), RULE_HEAD_CHARS) + 40
        if cur and size + n > BATCH_CHARS:
            batches.append(cur)
            cur, size = [], 0
        cur.append(r)
        size += n
    if cur:
        batches.append(cur)
    return batches


def _prompt(new_rule: str, batch: List[Dict]) -> str:
    lines = [f"NEW rule:\n{new_rule[:RULE_HEAD_CHARS]}\n", "EXISTING rules:"]
    for i, r in enumerate(batch, 1):
        lines.append(f"{i}. {r['rule'][:RULE_HEAD_CHARS]}")
    lines.append("\nNumbers of EXISTING rules the NEW rule contradicts (or NONE):")
    return "\n".join(lines)


def parse_reply(raw: str, n: int) -> Optional[List[int]]:
    """1-based indexes in range, deduped, in order. None = unparsable."""
    text = (raw or "").strip()
    if not text:
        return None
    if text.upper().startswith("NONE"):
        return []
    nums = [int(x) for x in re.findall(r"\d+", text)]
    if not nums:
        return None
    seen, out = set(), []
    for k in nums:
        if 1 <= k <= n and k not in seen:
            seen.add(k)
            out.append(k)
    return out


async def check_rule(db, name: str, scope: str, rule: str) -> Dict:
    """Run the check. Never raises. Returns the `conflict_check` block:
    {status: ok|skipped|unavailable|partial, checked, conflicts[...], note}."""
    note = ("Advisory, uncalibrated local-model check: verify each hit. "
            "Precedence: invariant > project > role > global.")
    if not claim_gate.gate_enabled():
        return {"status": "skipped", "reason": "JUNTO_CLAIM_GATE_ENABLED is off",
                "conflicts": [], "note": note}
    rules = comparison_rules(db, name, scope)
    if not rules:
        return {"status": "ok", "checked": 0, "conflicts": [], "note": note}
    new_layer = _layer(scope)
    conflicts, failed = [], 0
    batches = _batches(rules)
    try:
        import httpx
        timeout = httpx.Timeout(CALL_TIMEOUT_S, connect=3.0)
        async with httpx.AsyncClient(timeout=timeout) as client:
            for batch in batches:
                try:
                    raw = await claim_gate._chat(
                        client, CONFLICT_SYSTEM, _prompt(rule, batch),
                        REPLY_MAX_TOKENS, task="judge")
                except Exception as e:  # noqa: BLE001 - advisory
                    logger.warning("guideline conflict check: batch failed (%s)", e)
                    failed += 1
                    continue
                idx = parse_reply(raw, len(batch))
                if idx is None:
                    logger.warning("guideline conflict check: unparsable reply %r", raw[:80])
                    failed += 1
                    continue
                for k in idx:
                    r = batch[k - 1]
                    w = _winner(new_layer, r["layer"])
                    conflicts.append({
                        "name": r["name"], "scope": r["scope"], "layer": r["layer"],
                        "wins": w,
                        "meaning": {
                            "existing": "the existing rule wins; the new rule is ignored where they clash",
                            "new": "the new rule wins where they clash (an override; make sure it is meant)",
                            "ambiguous": "same layer: no precedence; reword one of them",
                        }[w],
                    })
    except Exception as e:  # noqa: BLE001 - advisory
        logger.warning("guideline conflict check failed (%s)", e)
        return {"status": "unavailable", "reason": type(e).__name__,
                "conflicts": [], "note": note}
    if failed == len(batches):
        status = "unavailable"
    elif failed:
        status = "partial"
    else:
        status = "ok"
    return {"status": status, "checked": len(rules), "batches": len(batches),
            "failed_batches": failed, "conflicts": conflicts, "note": note}
