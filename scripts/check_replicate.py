"""Maintainer check of image-studio's models against Replicate. Bills nothing.

    uv run python scripts/check_replicate.py            # report
    uv run python scripts/check_replicate.py --record   # report, then record today's versions as the baseline

For every entry in models.toml it reports whether the entry still matches the model's live schema, and whether
the model's latest version changed since the versions recorded in replicate-versions.json (the baseline from the
last release). It then lists image models in Replicate's image collections that models.toml does not have yet,
most-run first, as candidates to look at. Uses the token from .env, like setup.sh.

Exit code: 0 when every entry matches and no version changed (or --record just set the baseline), 2 when an entry
needs a look, 1 when the check itself failed for some model or for the collections. --record refuses to record
when any model failed, and merges into the existing baseline.
"""

from __future__ import annotations

import asyncio
import json
import logging
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from studio import models  # noqa: E402
from studio.config import API, TOKEN  # noqa: E402
from studio.adapters.replicate import client, headers  # noqa: E402

logging.getLogger("httpx").setLevel(logging.WARNING)

BASELINE = ROOT / "replicate-versions.json"
COLLECTION_WORDS = ("image", "edit", "upscal", "super-resolution", "restoration")
SHOW_CANDIDATES = 25


async def get_json(c, url: str) -> dict:
    r = await c.get(url, headers=headers(), timeout=30)
    r.raise_for_status()
    return r.json()


async def pages(c, url: str):
    while url:
        data = await get_json(c, url)
        for item in data.get("results") or []:
            yield item
        nxt = data.get("next")
        url = nxt if nxt and nxt != "null" else None


async def check_entries(c, baseline: dict) -> tuple[list[dict], dict]:
    rows, seen = [], {}
    for key, m in models.load_models().items():
        row = {"model": key, "slug": m.slug}
        try:
            schema = await models.schema_for(m, refresh=True)
            problems = models.check_entry(m, schema)
            row["schema"] = "ok" if not problems else "problem: " + "; ".join(problems)
            data = await get_json(c, f"{API}/models/{m.slug}")
            latest = data.get("latest_version") or {}
            row["version"] = latest.get("id") or "none published"
            row["version_date"] = (latest.get("created_at") or "")[:10] or "?"
            row["run_count"] = data.get("run_count")
            seen[m.slug] = {"version": row["version"], "created_at": latest.get("created_at")}
            before = (baseline.get(m.slug) or {}).get("version")
            row["changed"] = ("not in baseline" if before is None
                              else "no" if before == row["version"] else f"yes (was {str(before)[:12]})")
        except Exception as e:
            row["schema"] = f"problem: {e}"
            row["changed"] = "unknown"
            row["failed"] = True
        rows.append(row)
    return rows, seen


async def candidates(c, known: set[str]) -> tuple[list[dict], list[str]]:
    slugs = [col["slug"] async for col in pages(c, f"{API}/collections")
             if any(w in col["slug"] for w in COLLECTION_WORDS) and "video" not in col["slug"]]
    found: dict[str, dict] = {}
    for slug in slugs:
        col = await get_json(c, f"{API}/collections/{slug}")
        for mdl in col.get("models") or []:
            full = f"{mdl.get('owner')}/{mdl.get('name')}"
            if full in known:
                continue
            entry = found.setdefault(full, {"slug": full, "run_count": mdl.get("run_count") or 0,
                                             "description": (mdl.get("description") or "")[:100],
                                             "collections": []})
            entry["collections"].append(slug)
    ranked = sorted(found.values(), key=lambda x: x["run_count"], reverse=True)
    return ranked[:SHOW_CANDIDATES], slugs


async def run(record: bool) -> int:
    if not TOKEN:
        print("No Replicate token: put REPLICATE_API_TOKEN in .env (./setup.sh does this).")
        return 1
    baseline = json.loads(BASELINE.read_text()) if BASELINE.exists() else {}
    collections_error = None
    async with client() as c:
        rows, seen = await check_entries(c, baseline)
        try:
            cands, scanned = await candidates(c, {m.slug for m in models.load_models().values()})
        except Exception as e:
            cands, scanned, collections_error = [], [], str(e)

    print("models.toml entries")
    for r in rows:
        print(f"  {r['model']:<16} schema {r['schema'][:150]}")
        print(f"  {'':<16} version {str(r.get('version'))[:12]} ({r.get('version_date', '?')}), "
              f"changed since baseline: {r['changed']}")
    if collections_error:
        print(f"\nCould not list Replicate's collections: {collections_error}")
    else:
        print(f"\nImage models not in models.toml, most-run first (from {', '.join(scanned) or 'no matching collections'})")
        for x in cands:
            print(f"  {x['slug']:<45} runs {x['run_count']:>12,}  {x['description']}")

    failed = [r["model"] for r in rows if r.get("failed")]
    if not baseline and not record:
        print(f"\nNo baseline yet ({BASELINE.name}): run with --record after checking the entries.")
    if record:
        if failed:
            print(f"\nNot recorded: the check failed for {', '.join(failed)}.")
        else:
            BASELINE.write_text(json.dumps(dict(sorted({**baseline, **seen}.items())), indent=2) + "\n")
            print(f"\nRecorded {len(seen)} versions in {BASELINE.name}.")
    if failed or collections_error:
        print(f"\nThe check failed for: {', '.join(failed + (['collections'] if collections_error else []))}")
        return 1
    broken = [r["model"] for r in rows if r["schema"] != "ok"]
    changed = [r["model"] for r in rows if r["changed"].startswith("yes") or (r["changed"] == "not in baseline" and baseline and not record)]
    if broken or (changed and not record):
        print(f"\nNeeds a look: {', '.join(dict.fromkeys(broken + ([] if record else changed)))}")
        return 2
    print("\nEvery entry matches" + (" and the baseline is recorded." if record else " and no version changed."))
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(run("--record" in sys.argv)))
