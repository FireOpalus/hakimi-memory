"""Preview or append locally supported Zone 2 entity links without replaying facts."""

from __future__ import annotations

import argparse
import hashlib
import json
from collections import Counter
from contextlib import closing
from typing import Any

from .config import Settings
from .storage.owner_events import _bump_cursor
from .storage.owner_store import OwnerStore
from .vault import Vault


def backfill_entities(
    owner: OwnerStore,
    *,
    apply: bool = False,
    category: str | None = None,
    entity: str | None = None,
    expect_links: int | None = None,
    expect_plan: str | None = None,
) -> dict[str, Any]:
    """Operate on one consistent snapshot, never initialize or migrate the target DB."""
    if not owner.db_path.is_file():
        raise FileNotFoundError("Expected an existing Zone 2 database")
    now = owner._now()
    changed: list[str] = []
    counts: Counter[str] = Counter()
    plan = hashlib.sha256()
    scanned = recovered = 0
    with closing(owner._connect(readonly=not apply)) as conn, conn:
        conn.execute("BEGIN IMMEDIATE" if apply else "BEGIN")
        rows = conn.execute(
            "SELECT id, source, payload_blob FROM semantic_facts "
            "WHERE superseded_by IS NULL AND valid_from<=? "
            "AND (valid_until IS NULL OR valid_until>?) "
            "AND (? IS NULL OR category=?) ORDER BY id",
            (now, now, category, category),
        )
        for row in rows:
            scanned += 1
            fid = str(row["id"])
            context = f"owner-memory:e:{fid}"
            data = owner.vault.open(context, row["payload_blob"])
            existing = data.get("entities") or []
            if len(existing) >= 16:
                continue
            evidence = None
            if row["source"].startswith(("episode:", "events:raw_", "events:legacy_")):
                ids = [
                    r[0]
                    for r in conn.execute(
                        "SELECT event_id FROM fact_evidence WHERE fact_id=? ORDER BY event_id",
                        (fid,),
                    )
                ]
                evidence = owner.entity_evidence(ids, conn=conn)
            additions = owner.entity_resolver.additions(
                data["topic"], data["text"], existing=existing, evidence=evidence
            )
            if entity is not None:
                additions = {
                    k: v for k, v in additions.items() if k.casefold() == entity.strip().casefold()
                }
            if not additions:
                continue
            changed.append(fid)
            recovered += int(not existing)
            counts.update(info["kind"] for info in additions.values())
            # Bind approval to the encrypted revision and the exact set of proposed edges.
            plan.update(hashlib.sha256(row["payload_blob"]).digest())
            plan.update(json.dumps([fid, additions], sort_keys=True).encode())
            if apply:
                # record_fact() would change heat, validity and possibly supersession.
                data["entities"] = [*existing, *additions]
                data["entity_origins"] = {**(data.get("entity_origins") or {}), **additions}
                conn.execute(
                    "UPDATE semantic_facts SET payload_blob=? WHERE id=?",
                    (owner.vault.seal(context, data), fid),
                )
                owner._index_fact_entities(conn, fid, list(additions))
        if expect_links is not None and expect_links != sum(counts.values()):
            raise ValueError("Unexpected entity link count. Run a fresh preview.")
        if expect_plan is not None and expect_plan != plan.hexdigest():
            raise ValueError("Entity plan changed. Run a fresh preview.")
        if apply and changed:
            _bump_cursor(conn)
    if apply:
        for fid in changed:
            owner._on_mutation("facts", fid)
    return {
        "dry_run": not apply,
        "scanned_active_facts": scanned,
        "affected_facts": len(changed),
        "previously_unlabeled": recovered,
        "additional_links": sum(counts.values()),
        "by_origin": dict(counts),
        "plan_sha256": plan.hexdigest(),
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", help="Preview counts only (default)")
    mode.add_argument("--apply", action="store_true", help="Append links in a single transaction")
    parser.add_argument("--category", help="Limit to one exact fact category")
    parser.add_argument("--entity", help="Limit to one canonical label, ignoring case")
    parser.add_argument("--expect-links", type=int, help="Abort if the count differs from preview")
    parser.add_argument("--expect-plan", help="Abort unless the preview plan_sha256 still matches")
    args = parser.parse_args()
    settings = Settings()
    owner = OwnerStore(settings, Vault(settings.effective_encryption_key))
    report = backfill_entities(
        owner,
        apply=args.apply,
        category=args.category,
        entity=args.entity,
        expect_links=args.expect_links,
        expect_plan=args.expect_plan,
    )
    print(json.dumps(report, sort_keys=True))


if __name__ == "__main__":
    main()
