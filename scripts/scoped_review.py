"""Recent role/tech-scoped records for the librarian's scrub pass
(design:agent-roles-v0 §6 leak control (b); step 4.6 of the nightly librarian prompt).

Runs INSIDE the mcp-rag-arch container (it needs the server's Chroma + Mongo config):

    docker exec -i mcp-rag-arch python - --hours 48 < scripts/scoped_review.py   (cwd: junto-memory)

Prints one JSON object per active shared_scoped record created in the window:
id, scope_key, origin_project, origin_agent, created, title, text (<=1500 chars),
and `name_hits`: every Junto project name / display name found in the text as a
whole word (roles.find_leaks). Hits are a hint, not a verdict: customer names,
hostnames and people are not in any list, so the reader still has to look.
Read-only. Prints `{"count": N}` last; an empty window prints `{"count": 0}`.
"""
import argparse
import json
from datetime import datetime, timedelta, timezone

import chromadb

from shared_memory.clients import get_mongo
from shared_memory.config import CHROMA_HOST, CHROMA_PORT
from shared_memory.roles import find_leaks

ap = argparse.ArgumentParser()
ap.add_argument("--hours", type=int, default=48)
ap.add_argument("--any-status", action="store_true",
                help="include archived/superseded records too (audits and tests)")
args = ap.parse_args()

cutoff = datetime.now(timezone.utc) - timedelta(hours=args.hours)

db = get_mongo()
terms = set()
for row in db.projects.find({}, {"name": 1, "display_name": 1}):
    for t in (row.get("name"), row.get("display_name")):
        if t and len(str(t)) >= 3:
            terms.add(str(t))

client = chromadb.HttpClient(host=CHROMA_HOST, port=CHROMA_PORT)
try:
    coll = client.get_collection("shared_scoped")
except Exception:
    print(json.dumps({"count": 0, "note": "no shared_scoped collection"}))
    raise SystemExit(0)

res = coll.get(include=["metadatas", "documents"])
count = 0
for doc_id, meta, text in zip(res["ids"], res["metadatas"], res["documents"]):
    meta = meta or {}
    if not args.any_status and (meta.get("status") or "active") != "active":
        continue
    try:
        created = datetime.fromisoformat(str(meta.get("created")))
    except ValueError:
        created = None
    if created is not None and created.tzinfo is None:
        created = created.replace(tzinfo=timezone.utc)
    if created is not None and created < cutoff:
        continue
    count += 1
    print(json.dumps({
        "id": doc_id,
        "scope_key": meta.get("scope_key"),
        "origin_project": meta.get("origin_project"),
        "origin_agent": meta.get("origin_agent"),
        "created": meta.get("created"),
        "title": meta.get("title"),
        "text": (text or "")[:1500],
        "name_hits": find_leaks(f"{meta.get('title') or ''}\n{text or ''}", sorted(terms)),
    }))
print(json.dumps({"count": count}))
