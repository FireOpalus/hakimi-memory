"""hakimi-memory-migrate: Idempotent lossless importer + 5-Point Verification Gate.

STRICT READ-ONLY GUARANTEE ON SOURCES:
- NEVER modifies, moves, or deletes files inside ~/Documents/Antigravity/ or hakimi-surf data.
- Supports --dry-run and full idempotent re-runs with zero duplication or data drift.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from contextlib import closing
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from fastapi.testclient import TestClient
from pydantic import SecretStr

from .app import MemoryService, create_app
from .config import Settings
from .migrate_surf import (
    SurfManifest,
    import_surf_main_db,
    import_surf_owner_memory,
    import_surf_sessions,
    verify_surf_manifest,
)
from .storage.owner_store import OwnerStore
from .storage.session_store import SessionStoreManager
from .storage.world_store import WorldStore
from .vault import Vault

_TZ = ZoneInfo("Asia/Shanghai")
_MEM_ID_RE = re.compile(r"mem_[A-Za-z0-9_-]+")
_PINNED_BULLET_RE = re.compile(r"^- \*\*【([^】]+)】\*\*[:：]?\s*(.*)$")


def _parse_local_ts(ts_str: str, fallback_date: str) -> float:
    s = str(ts_str or "").strip()
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d"):
        try:
            dt = datetime.strptime(s[:19], fmt).replace(tzinfo=_TZ)
            return dt.timestamp()
        except ValueError:
            continue
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=_TZ)
        return dt.timestamp()
    except ValueError:
        pass
    try:
        return datetime.strptime(fallback_date[:10], "%Y-%m-%d").replace(tzinfo=_TZ).timestamp()
    except ValueError:
        return 0.0


def _normalize_legacy_entry(entry: dict[str, Any]) -> dict[str, Any]:
    """Adapt any legacy 1.0/1.1/1.2 entry without altering its original verbatim text."""
    verbatim = entry.get("verbatim")
    if not isinstance(verbatim, str) and isinstance(entry.get("content"), str):
        verbatim = entry["content"]
    dialogue = entry.get("dialogue")
    if not isinstance(dialogue, dict):
        dialogue = {"user": "（历史记录）", "assistant": str(verbatim or "")}
    user_txt = str(dialogue.get("user") or "")
    asst_txt = str(dialogue.get("assistant") or "")
    if not isinstance(verbatim, str):
        verbatim = f'BOISER: "{user_txt}"\n哈基米: "{asst_txt}"'
    eid = str(entry["id"])
    source_key = str(entry.get("source_key") or "").strip() or f"legacy_id:{eid}"
    ts_str = str(entry.get("timestamp") or "")
    date_str = str(entry.get("date") or ts_str[:10] or "2026-10-27")
    return {
        "id": eid,
        "dedupe_key": source_key,
        "timestamp_str": ts_str,
        "timestamp_epoch": _parse_local_ts(ts_str, date_str),
        "local_date": date_str,
        "tag": str(entry.get("tag") or "dialogue"),
        "user": user_txt,
        "assistant": asst_txt,
        "verbatim": verbatim,
        "verbatim_sha256": hashlib.sha256(verbatim.encode("utf-8")).hexdigest(),
    }


def parse_notebook_markdown(raw_md: str) -> list[dict[str, Any]]:
    """Split notebook.md into structured lossless entries preserving exact UTF-8 text of memos."""
    sections = re.split(r"(?m)(?=^## )", raw_md)
    entries: list[dict[str, Any]] = []
    sort_idx = 10

    for block in sections:
        block_stripped = block.strip()
        if not block_stripped.startswith("## "):
            continue
        lines = block_stripped.splitlines()
        heading = lines[0].strip()
        body = "\n".join(lines[1:]).strip()
        # Strip trailing horizontal rule separators from section body
        body_clean = re.sub(r"\n+---\s*$", "", body).strip()

        if "常青备忘" in heading or "Pinned Memos" in heading:
            for line in body_clean.splitlines():
                ln = line.strip()
                if not ln.startswith("- "):
                    continue
                m = _PINNED_BULLET_RE.match(ln)
                title = m.group(1).strip() if m else ""
                dk = f"nb_pinned:{hashlib.sha256(ln.encode('utf-8')).hexdigest()[:20]}"
                entries.append(
                    {
                        "section": "pinned_contract",
                        "title": title,
                        "content": ln,
                        "tags": ["pinned", "evergreen"],
                        "pinned": True,
                        "sort_order": sort_idx,
                        "dedupe_key": dk,
                        "original_heading": heading,
                    }
                )
                sort_idx += 10
        elif "手工备忘" in heading:
            title = (
                heading.split("·", 1)[1].strip() if "·" in heading else heading.lstrip("#").strip()
            )
            ts = _parse_local_ts(title, "2026-11-26")
            memo_raw = f"{heading}\n{body_clean}".encode()
            dk = f"nb_memo:{hashlib.sha256(memo_raw).hexdigest()[:20]}"
            entries.append(
                {
                    "section": "manual_memo",
                    "title": title,
                    "content": body_clean,
                    "tags": ["manual_memo"],
                    "pinned": True,
                    "sort_order": sort_idx,
                    "dedupe_key": dk,
                    "original_heading": heading,
                    "created_at": ts if ts > 0 else None,
                }
            )
            sort_idx += 10
        elif "长期记忆索引" in heading:
            # Preserve any legacy hand-written index row that doesn't link to an archive_xxx anchor
            for line in body_clean.splitlines():
                ln = line.strip()
                if (
                    not ln.startswith("|")
                    or "---" in ln
                    or "归档日期区间" in ln
                    or "时间区间" in ln
                ):
                    continue
                if "#archive_" not in ln:
                    dk = f"nb_legacy_idx:{hashlib.sha256(ln.encode('utf-8')).hexdigest()[:20]}"
                    entries.append(
                        {
                            "section": "legacy_index",
                            "title": "legacy_index_row",
                            "content": ln,
                            "tags": ["legacy_index"],
                            "pinned": False,
                            "sort_order": sort_idx,
                            "dedupe_key": dk,
                            "original_heading": heading,
                        }
                    )
                    sort_idx += 10
    return entries


def import_antigravity_dir(
    antigravity_dir: Path,
    *,
    owner_store: OwnerStore,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Losslessly import ~/Documents/Antigravity/ (READ-ONLY) into Zone 2 owner.sqlite3."""
    root = antigravity_dir.expanduser().resolve()
    raw_dir = root / "long_term" / "raw"
    raw_files = sorted(raw_dir.glob("*.json")) if raw_dir.is_dir() else []
    short_file = root / "short_term_memory.json"
    notebook_file = root / "notebook.md"
    notes_dir = root / "notes"

    expected_event_ids: set[str] = set()
    anchor_event_hashes: dict[str, str] = {}
    episodes_expected = 0
    episode_evidence_pairs: list[tuple[str, str]] = []
    raw_events_count = 0
    short_events_count = 0

    # 1. Import raw archive batches + episodes (authoritative JSONs)
    for raw_path in raw_files:
        archive = json.loads(raw_path.read_text(encoding="utf-8"))
        ep_id = str(archive.get("id") or raw_path.stem)
        batch_id = str(archive.get("batch_id") or ep_id)
        period = str(archive.get("period") or "")
        archived_at_str = str(archive.get("archived_at") or "")
        archived_ts = _parse_local_ts(archived_at_str, period[:10] or "2026-11-01")
        # Derive month from archive_YYYYMM... or archived_at
        m_match = re.match(r"archive_(\d{4})(\d{2})", ep_id)
        month = (
            f"{m_match.group(1)}-{m_match.group(2)}"
            if m_match
            else archived_at_str[:7] or "2026-11"
        )

        batch_entries = archive.get("entries") or []
        batch_event_ids: list[str] = []
        batch_timestamps: list[float] = []

        for idx, raw_entry in enumerate(batch_entries):
            norm = _normalize_legacy_entry(raw_entry)
            batch_event_ids.append(norm["id"])
            batch_timestamps.append(norm["timestamp_epoch"])
            expected_event_ids.add(norm["id"])
            raw_events_count += 1
            if idx == 0 or idx == len(batch_entries) - 1:
                anchor_event_hashes[norm["id"]] = norm["verbatim_sha256"]
            if not dry_run:
                owner_store.ingest_event(
                    user_text=norm["user"],
                    assistant_text=norm["assistant"],
                    source_client="antigravity_mac",
                    conversation_id="legacy_antigravity",
                    dedupe_key=norm["dedupe_key"],
                    event_id=norm["id"],
                    timestamp_utc=norm["timestamp_epoch"],
                    local_date=norm["local_date"],
                    local_timestamp_str=norm["timestamp_str"],
                    tag=norm["tag"],
                    verbatim=norm["verbatim"],
                    metadata={"migrated_from": raw_path.name},
                    archive_state="archived",
                    batch_id=batch_id,
                )

        summary = archive.get("summary") or {}
        bullets = list(summary.get("bullets") or [])
        structured_bullets = list(summary.get("structured_bullets") or [])
        tags = list(summary.get("tags") or [])
        overview = str(summary.get("overview") or "")
        ov_eids = list(summary.get("overview_evidence_ids") or [])
        cited_in_bullets: set[str] = set()
        for b in bullets:
            cited_in_bullets.update(_MEM_ID_RE.findall(str(b)))
        all_ep_ev_ids = list(dict.fromkeys([*batch_event_ids, *ov_eids, *sorted(cited_in_bullets)]))
        for ev_id in all_ep_ev_ids:
            episode_evidence_pairs.append((ep_id, ev_id))

        episodes_expected += 1
        if not dry_run:
            owner_store.save_episode(
                episode_id=ep_id,
                batch_id=batch_id,
                period=period,
                month=month,
                start_ts=min(batch_timestamps) if batch_timestamps else archived_ts,
                end_ts=max(batch_timestamps) if batch_timestamps else archived_ts,
                overview=overview,
                bullets=bullets,
                structured_bullets=structured_bullets,
                tags=tags,
                evidence_event_ids=all_ep_ev_ids,
                overview_evidence_ids=ov_eids,
                mode=str(summary.get("mode") or "harness"),
                model_meta={
                    "model_name": summary.get("model_name"),
                    "effort": summary.get("effort"),
                    "execution": summary.get("execution"),
                },
                snapshot_hash=str(archive.get("snapshot_hash") or ""),
                mark_events_archived=True,
                created_at=archived_ts if archived_ts > 0 else None,
            )

    # 2. Import active short_term_memory.json
    if short_file.is_file():
        short_entries = json.loads(short_file.read_text(encoding="utf-8"))
        for idx, raw_entry in enumerate(short_entries):
            norm = _normalize_legacy_entry(raw_entry)
            expected_event_ids.add(norm["id"])
            short_events_count += 1
            if idx == 0 or idx == len(short_entries) - 1:
                anchor_event_hashes[norm["id"]] = norm["verbatim_sha256"]
            if not dry_run:
                owner_store.ingest_event(
                    user_text=norm["user"],
                    assistant_text=norm["assistant"],
                    source_client="antigravity_mac",
                    conversation_id="legacy_short_term",
                    dedupe_key=norm["dedupe_key"],
                    event_id=norm["id"],
                    timestamp_utc=norm["timestamp_epoch"],
                    local_date=norm["local_date"],
                    local_timestamp_str=norm["timestamp_str"],
                    tag=norm["tag"],
                    verbatim=norm["verbatim"],
                    metadata={"migrated_from": "short_term_memory.json"},
                    archive_state="active",
                )

    # 3. Import notebook.md (byte-exact preservation of contracts & 2026-11-26 初次相遇原话)
    notebook_entries_parsed: list[dict[str, Any]] = []
    notebook_anchor_hashes: dict[str, str] = {}
    expect_first_meeting = False
    if notebook_file.is_file():
        nb_raw = notebook_file.read_text(encoding="utf-8")
        expect_first_meeting = "初次相遇原话" in nb_raw
        notebook_entries_parsed = parse_notebook_markdown(nb_raw)
        for item in notebook_entries_parsed:
            sha = hashlib.sha256(item["content"].encode("utf-8")).hexdigest()
            notebook_anchor_hashes[item["dedupe_key"]] = sha
            if not dry_run:
                owner_store.add_notebook_entry(
                    section=item["section"],
                    title=item["title"],
                    content=item["content"],
                    tags=item["tags"],
                    pinned=item["pinned"],
                    sort_order=item["sort_order"],
                    dedupe_key=item["dedupe_key"],
                    source_client="migration",
                    original_heading=item.get("original_heading", ""),
                    created_at=item.get("created_at"),
                )

    # 4. Import notes/*.md (skipping static archive subdirs like audit_100_reviewed)
    notes_anchor_hashes: dict[str, str] = {}
    note_files = sorted(notes_dir.glob("*.md")) if notes_dir.is_dir() else []
    for nf in note_files:
        raw_text = nf.read_text(encoding="utf-8")
        slug = nf.stem
        notes_anchor_hashes[slug] = hashlib.sha256(raw_text.encode("utf-8")).hexdigest()
        if not dry_run:
            owner_store.upsert_note_doc(
                slug=slug,
                title=slug,
                category="notes",
                tags=["migrated_note"],
                content=raw_text,
                mode="replace",
                source_client="migration",
            )

    return {
        "raw_archive_files": len(raw_files),
        "raw_events_seen": raw_events_count,
        "short_term_events_seen": short_events_count,
        "expected_unique_events": len(expected_event_ids),
        "expected_episodes": episodes_expected,
        "expected_notebook_entries": len(notebook_entries_parsed),
        "expected_notes_docs": len(note_files),
        "anchor_event_hashes": anchor_event_hashes,
        "notebook_anchor_hashes": notebook_anchor_hashes,
        "notes_anchor_hashes": notes_anchor_hashes,
        "expect_first_meeting": expect_first_meeting,
        "episode_evidence_pairs": len(episode_evidence_pairs),
        "expected_evidence": episode_evidence_pairs,
    }


def run_verification_gate(
    *,
    settings: Settings,
    vault: Vault,
    owner_store: OwnerStore,
    world_store: WorldStore,
    session_store: SessionStoreManager,
    ag_report: dict[str, Any],
    surf_owner_report: dict[str, Any],
    surf_main_report: dict[str, Any],
    surf_sessions_report: dict[str, Any],
    manifest: SurfManifest | None = None,
) -> dict[str, Any]:
    """Execute the mandatory 5-Point Migration Verification Gate."""
    manifest = manifest or SurfManifest()
    stats = owner_store.stats()

    # Gate 1 compares against the source inventory, including skipped databases.
    verified = verify_surf_manifest(manifest, owner_store, session_store)
    main_tables = (
        (
            owner_store,
            {
                "ledger_owner_private": "owner_ledger",
                "pending_shares_owner": "owner_pending_shares",
                "engagement_owner": "owner_share_engagement",
            },
        ),
        (
            world_store,
            {
                "ledger_public": "event_ledger",
                "pending_shares_group": "pending_shares",
                "engagement_group": "share_engagement",
                "public_interactions": "public_interactions",
                "public_session_epochs": "public_session_epochs",
            },
        ),
    )
    main_checks = {}
    for store, tables in main_tables:
        with closing(store._connect(readonly=True)) as conn:
            for name, table in tables.items():
                actual = conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
                main_checks[f"surf_{name}_match"] = actual >= surf_main_report.get(name, 0)
    g1_checks = {
        **main_checks,
        "surf_main_no_skips": not surf_main_report.get("skipped"),
        "events_count_match": stats["events_total"] == ag_report["expected_unique_events"],
        "episodes_count_match": stats["episodes_count"] == ag_report["expected_episodes"],
        "notebook_entries_match": stats["notebook_entries"]
        >= ag_report["expected_notebook_entries"],
        "notes_docs_match": stats["notes_docs"] == ag_report["expected_notes_docs"],
        "surf_owner_facts_match": verified["facts"] == surf_owner_report["entries"],
        "surf_sessions_match": (
            not surf_sessions_report["skipped"]
            and verified["sessions"]
            == surf_sessions_report["sessions_found"]
            == surf_sessions_report["sessions_imported"]
        ),
    }
    gate1_pass = all(g1_checks.values())

    # Gate 2: Byte-exact UTF-8 SHA-256 anchor check
    event_hash_mismatches: list[str] = []
    for eid, expected_sha in ag_report["anchor_event_hashes"].items():
        ev = owner_store.get_event(eid)
        if ev is None or hashlib.sha256(ev["verbatim"].encode()).hexdigest() != expected_sha:
            event_hash_mismatches.append(eid)

    nb_by_dk = {
        e["dedupe_key"]: e for e in owner_store.list_notebook_entries() if e.get("dedupe_key")
    }
    nb_hash_mismatches: list[str] = []
    first_meeting_verified = False
    for dk, expected_sha in ag_report["notebook_anchor_hashes"].items():
        entry = nb_by_dk.get(dk)
        if entry is None or hashlib.sha256(entry["content"].encode()).hexdigest() != expected_sha:
            nb_hash_mismatches.append(dk)
        elif "初次相遇原话" in entry["content"]:
            first_meeting_verified = True

    notes_mismatches: list[str] = []
    for slug, expected_sha in ag_report["notes_anchor_hashes"].items():
        doc = owner_store.get_note_doc(slug)
        if doc is None or hashlib.sha256(doc["content"].encode()).hexdigest() != expected_sha:
            notes_mismatches.append(slug)

    expect_fm = bool(ag_report.get("expect_first_meeting", False))
    gate2_pass = not (event_hash_mismatches or nb_hash_mismatches or notes_mismatches) and (
        first_meeting_verified or not expect_fm
    )

    # Gate 3 also catches an entirely missing edge, which a dangling-link query cannot see.
    expected_links = set(ag_report.get("expected_evidence", ()))
    with closing(owner_store._connect(readonly=True)) as conn:
        actual_links = {
            (str(r[0]), str(r[1]))
            for r in conn.execute("SELECT episode_id, event_id FROM episode_evidence")
        }
        dangling = {
            (str(r[0]), str(r[1]))
            for r in conn.execute(
                "SELECT ee.episode_id, ee.event_id FROM episode_evidence ee "
                "LEFT JOIN events e ON e.id = ee.event_id "
                "LEFT JOIN episodes ep ON ep.id = ee.episode_id "
                "WHERE e.id IS NULL OR ep.id IS NULL"
            )
        }
    missing = (expected_links - actual_links) | dangling
    missing_evidence = [{"episode_id": ep, "event_id": ev} for ep, ev in sorted(missing)]
    total_links = len(expected_links | actual_links)
    hit_rate = round((total_links - len(missing)) / total_links, 6) if total_links else 1.0
    gate3_pass = not missing

    # Gate 4: Vector coverage & preservation
    expected_owner = surf_owner_report["semantic_vectors_preserved"]
    expected_sessions = surf_sessions_report["semantic_vectors_preserved"]
    gate4 = {
        "pass": (
            manifest.unreadable_semantic == 0
            and verified["owner_vectors"] == expected_owner
            and verified["session_vectors"] == expected_sessions
        ),
        "vector_coverage": stats["vector_coverage"],
        "unreadable_semantic": manifest.unreadable_semantic,
        "surf_owner_semantic_expected": expected_owner,
        "surf_owner_semantic_preserved": verified["owner_vectors"],
        "surf_sessions_semantic_expected": expected_sessions,
        "surf_sessions_semantic_preserved": verified["session_vectors"],
        "backfill_remaining": len(owner_store.select_backfill_candidates(limit=5000)),
    }

    # Gate 5: Live Zone Isolation Penetration Test + Encryption-at-Rest Check
    test_cfg = settings.model_copy(
        update={
            "background_workers_enabled": False,
            "token_surf_session": SecretStr("gate-session-tok-123456"),
            "token_surf_world": SecretStr("gate-world-tok-123456"),
            "token_antigravity_mac": SecretStr("gate-owner-tok-123456"),
        }
    )
    svc = MemoryService(test_cfg, vault=vault)
    app = create_app(test_cfg, service=svc)
    pen_failures: list[str] = []
    with TestClient(app) as client:
        for tok_name, hdr in (
            ("session", {"Authorization": "Bearer gate-session-tok-123456"}),
            ("world", {"Authorization": "Bearer gate-world-tok-123456"}),
        ):
            for method, url, payload in (
                ("GET", "/v1/events", None),
                ("GET", "/v1/notebook", None),
                ("GET", "/v1/facts", None),
                ("POST", "/v1/recall", {"query": "初次相遇"}),
                ("GET", "/v1/session-context", None),
                ("GET", "/v1/sync/hot-cache", None),
                ("POST", "/mcp", {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}),
                ("GET", "/v1/world/ledger?include_owner_private=true", None),
                ("GET", "/v1/world/pending-shares?is_owner=true", None),
            ):
                resp = client.request(method, url, headers=hdr, json=payload)
                if resp.status_code != 403:
                    pen_failures.append(f"{tok_name}:{method}:{url}->{resp.status_code}")

    # Encryption-at-rest raw byte check on owner.sqlite3
    raw_owner_bytes = owner_store.db_path.read_bytes() if owner_store.db_path.exists() else b""
    plaintext_leaks = [
        marker
        for marker in ("初次相遇原话", "呼噜呼噜顺顺毛", "专属灵魂契约")
        if marker.encode("utf-8") in raw_owner_bytes
    ]
    gate5_pass = not pen_failures and not plaintext_leaks

    all_passed = gate1_pass and gate2_pass and gate3_pass and gate4["pass"] and gate5_pass
    return {
        "all_passed": all_passed,
        "gate1_zero_loss_counts": {"pass": gate1_pass, "checks": g1_checks, "actual": stats},
        "gate2_byte_exact_anchors": {
            "pass": gate2_pass,
            "events_checked": len(ag_report["anchor_event_hashes"]),
            "event_mismatches": event_hash_mismatches,
            "notebook_checked": len(ag_report["notebook_anchor_hashes"]),
            "notebook_mismatches": nb_hash_mismatches,
            "first_meeting_2026_11_26_verified": first_meeting_verified,
            "notes_checked": len(ag_report["notes_anchor_hashes"]),
            "notes_mismatches": notes_mismatches,
        },
        "gate3_evidence_chain": {
            "pass": gate3_pass,
            "total_links": total_links,
            "hit_rate": hit_rate,
            "missing_count": len(missing_evidence),
            "missing_sample": missing_evidence[:20],
        },
        "gate4_vectors": gate4,
        "gate5_zone_isolation_and_encryption": {
            "pass": gate5_pass,
            "penetration_failures": pen_failures,
            "plaintext_leaks_on_disk": plaintext_leaks,
        },
    }


def run_migration(
    *,
    antigravity_dir: Path | None,
    surf_data_dir: Path | None,
    target_data_dir: Path,
    encryption_key: str,
    source_encryption_key: str | None = None,
    dry_run: bool = False,
    durable: bool = True,
) -> dict[str, Any]:
    """Run full lossless migration + 5-point Verification Gate."""
    for source in (antigravity_dir, surf_data_dir):
        if source is not None and not source.is_dir():
            raise NotADirectoryError(f"Migration source directory not found: {source}")
    settings = Settings(
        memory_data_dir=target_data_dir,
        memory_encryption_key=encryption_key,
        background_workers_enabled=False,
        sqlite_durable=durable,
    )
    target_vault = Vault(encryption_key)
    src_vault = Vault(source_encryption_key or encryption_key)
    owner_store = OwnerStore(settings, target_vault)
    world_store = WorldStore(settings, target_vault)
    session_store = SessionStoreManager(settings, target_vault)

    if not dry_run:
        owner_store.initialize()
        world_store.initialize()
        settings.sessions_dir.mkdir(parents=True, exist_ok=True, mode=0o700)

    ag_report = (
        import_antigravity_dir(antigravity_dir, owner_store=owner_store, dry_run=dry_run)
        if antigravity_dir is not None
        else {
            "raw_archive_files": 0,
            "raw_events_seen": 0,
            "short_term_events_seen": 0,
            "expected_unique_events": 0,
            "expected_episodes": 0,
            "expected_notebook_entries": 0,
            "expected_notes_docs": 0,
            "anchor_event_hashes": {},
            "notebook_anchor_hashes": {},
            "notes_anchor_hashes": {},
            "expect_first_meeting": False,
            "episode_evidence_pairs": 0,
        }
    )

    manifest = SurfManifest()
    surf_owner_report = (
        import_surf_owner_memory(
            surf_data_dir / "owner_memory.sqlite3",
            src_vault=src_vault,
            owner_store=owner_store,
            manifest=manifest,
            dry_run=dry_run,
        )
        if surf_data_dir is not None
        else {
            "present": False,
            "entries": 0,
            "semantic_vectors_preserved": 0,
            "entities": 0,
            "links": 0,
        }
    )
    surf_main_report = (
        import_surf_main_db(
            surf_data_dir / "hakimi.sqlite3",
            src_vault=src_vault,
            owner_store=owner_store,
            world_store=world_store,
            dry_run=dry_run,
        )
        if surf_data_dir is not None
        else {
            "present": False,
            "ledger_public": 0,
            "ledger_owner_private": 0,
            "public_interactions": 0,
            "pending_shares_group": 0,
            "pending_shares_owner": 0,
        }
    )
    surf_sessions_report = (
        import_surf_sessions(
            surf_data_dir / "sessions",
            src_vault=src_vault,
            session_store=session_store,
            manifest=manifest,
            dry_run=dry_run,
        )
        if surf_data_dir is not None
        else {
            "present": False,
            "sessions_found": 0,
            "sessions_imported": 0,
            "profiles_imported": 0,
            "chronicles_imported": 0,
            "semantic_vectors_preserved": 0,
            "cold_slices_imported": 0,
            "skipped": [],
        }
    )

    surf_owner_report["unreadable_semantic"] = manifest.unreadable_semantic
    report: dict[str, Any] = {
        "dry_run": dry_run,
        "target_data_dir": str(target_data_dir),
        "antigravity": {
            k: v
            for k, v in ag_report.items()
            if k
            not in {
                "anchor_event_hashes",
                "notebook_anchor_hashes",
                "notes_anchor_hashes",
                "expected_evidence",
            }
        },
        "surf_owner_memory": surf_owner_report,
        "surf_main_db": surf_main_report,
        "surf_sessions": surf_sessions_report,
    }
    if not dry_run:
        report["verification_gate"] = run_verification_gate(
            settings=settings,
            vault=target_vault,
            owner_store=owner_store,
            world_store=world_store,
            session_store=session_store,
            ag_report=ag_report,
            surf_owner_report=surf_owner_report,
            surf_main_report=surf_main_report,
            surf_sessions_report=surf_sessions_report,
            manifest=manifest,
        )
        vector_gate = report["verification_gate"]["gate4_vectors"]
        for section, prefix in (
            (surf_owner_report, "surf_owner"),
            (surf_sessions_report, "surf_sessions"),
        ):
            section["semantic_vectors_expected"] = vector_gate[f"{prefix}_semantic_expected"]
            section["semantic_vectors_preserved"] = vector_gate[f"{prefix}_semantic_preserved"]
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Hakimi Memory lossless migrator & 5-point verification gate"
    )
    parser.add_argument(
        "--antigravity-dir", type=Path, default=None, help="Read-only ~/Documents/Antigravity path"
    )
    parser.add_argument(
        "--surf-data-dir", type=Path, default=None, help="Read-only hakimi-surf data dir"
    )
    parser.add_argument(
        "--target-data-dir", type=Path, required=True, help="Target hakimi-memory data dir"
    )
    parser.add_argument(
        "--encryption-key",
        default="",
        help="Target Vault Fernet key (or HAKIMI_MEMORY_ENCRYPTION_KEY)",
    )
    parser.add_argument(
        "--source-encryption-key", default="", help="Optional source surf Vault key if different"
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Inspect & validate counts without writing target DBs",
    )
    parser.add_argument(
        "--report-out", type=Path, default=None, help="Optional path to write JSON report"
    )
    args = parser.parse_args(argv)

    env_settings = Settings()
    enc_key = args.encryption_key.strip() or env_settings.effective_encryption_key
    if not enc_key:
        print(json.dumps({"error": "missing_encryption_key"}), file=sys.stderr)
        return 2

    try:
        report = run_migration(
            antigravity_dir=args.antigravity_dir,
            surf_data_dir=args.surf_data_dir,
            target_data_dir=args.target_data_dir,
            encryption_key=enc_key,
            source_encryption_key=args.source_encryption_key.strip() or None,
            dry_run=args.dry_run,
        )
    except NotADirectoryError as exc:
        print(json.dumps({"error": str(exc)}), file=sys.stderr)
        return 2
    rendered = json.dumps(report, ensure_ascii=False, indent=2)
    if args.report_out is not None:
        args.report_out.parent.mkdir(parents=True, exist_ok=True)
        args.report_out.write_text(rendered + "\n", encoding="utf-8")
    print(rendered)
    if (
        report["surf_sessions"]["skipped"]
        or report["surf_main_db"].get("skipped")
        or report["surf_owner_memory"]["unreadable_semantic"]
    ):
        return 1
    if not args.dry_run and not report.get("verification_gate", {}).get("all_passed", False):
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
