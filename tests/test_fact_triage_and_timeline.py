"""Tests for Entity Bi-Temporal Evolution Timeline, Fact Triage Inbox, and CLI importer."""

from __future__ import annotations

import base64
import json
import sqlite3
from pathlib import Path

import pytest

from hakimi_memory.auth import ApiError
from hakimi_memory.config import Settings
from hakimi_memory.storage.owner_store import OwnerStore
from hakimi_memory.vault import Vault, pack_semantic_vector, seal_vector_blob
from scripts.import_triage_candidates import (
    REVIEWED_PLAN_CONTEXT,
    TRIAGE_BUNDLE_CONTEXT,
    run_import,
)
from scripts.import_triage_candidates import (
    main as cli_main,
)

from .conftest import OWNER_TOKEN


def test_layer0_immutability_preserved_with_fact_candidates_schema(
    settings: Settings,
) -> None:
    vault = Vault(settings.effective_encryption_key)
    owner = OwnerStore(settings, vault)
    owner.initialize()

    ev = owner.ingest_event(
        user_text="Keep Layer 0 immutable forever",
        assistant_text="Confirmed: events triggers cannot be weakened.",
        timestamp_utc=1700000000.0,
    )
    conn = sqlite3.connect(settings.owner_db_path)
    try:
        tables = {
            r[0]
            for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }
        assert "fact_candidates" in tables

        with pytest.raises(sqlite3.IntegrityError, match="immutable_layer0_event"):
            conn.execute("UPDATE events SET source_client='tampered' WHERE id=?", (ev["id"],))
        with pytest.raises(sqlite3.IntegrityError, match="immutable_layer0_event"):
            conn.execute("DELETE FROM events WHERE id=?", (ev["id"],))
    finally:
        conn.close()


def test_entity_timeline_aliases_bidirectional_lineage_and_evidence(
    tmp_path: Path,
    vault_key: str,
) -> None:
    cfg = Settings(
        memory_data_dir=tmp_path / "timeline_data",
        memory_encryption_key=vault_key,
        token_antigravity_mac=OWNER_TOKEN,
        owner_entity_aliases={"SearchEngine": ("SE-Core", "SearchV2")},
        background_workers_enabled=False,
        sqlite_durable=False,
    )
    vault = Vault(cfg.effective_encryption_key)
    owner = OwnerStore(cfg, vault)
    owner.initialize()

    ev1 = owner.ingest_event(
        user_text="Start SE-Core on port 8080",
        assistant_text="SE-Core listening on 8080",
        timestamp_utc=1000.0,
    )
    ev2 = owner.ingest_event(
        user_text="Move port to 9090",
        assistant_text="Updated port to 9090",
        timestamp_utc=2000.0,
    )
    ev3 = owner.ingest_event(
        user_text="Switch SearchV2 to port 12150",
        assistant_text="SearchEngine now on 12150",
        timestamp_utc=3000.0,
    )

    # Step 1: tagged with alias "SE-Core"
    f1 = owner.record_fact(
        source="manual",
        topic="Service Port",
        text="Runs on port 8080",
        category="decision",
        entities=["SE-Core"],
        evidence_event_ids=[ev1["id"]],
        valid_from=1000.0,
        now=1000.0,
    )
    # Step 2: supersedes f1, OMITS the SearchEngine entity tag altogether!
    f2 = owner.record_fact(
        source="manual",
        topic="Service Port",
        text="Migrated to port 9090",
        category="decision",
        entities=["DX4600"],
        evidence_event_ids=[ev2["id"]],
        supersede_id=f1["id"],
        valid_from=2000.0,
        now=2000.0,
    )
    # Step 3: supersedes f2, tagged with another alias "SearchV2" (or even omitted!)
    f3 = owner.record_fact(
        source="manual",
        topic="Service Port",
        text="Standardized on port 12150",
        category="decision",
        entities=["DX4600"],
        evidence_event_ids=[ev3["id"]],
        supersede_id=f2["id"],
        valid_from=3000.0,
        now=3000.0,
    )
    # Independent second active fact using alias "SearchV2"
    f_indep = owner.record_fact(
        source="manual",
        topic="Index Engine",
        text="SearchV2 uses SQLite FTS5 CJK tokenizer",
        category="preference",
        entities=["SearchV2"],
        valid_from=1500.0,
        now=1500.0,
    )

    # Query via canonical name or alternate alias -> traverses f1 -> f2 -> f3 forward!
    tl = owner.get_entity_timeline("searchengine", include_evidence=True, limit=100)
    assert tl["entity"] == "SearchEngine"
    assert "SearchEngine" in tl["matched_aliases"]
    assert "SE-Core" in tl["matched_aliases"]
    assert "SearchV2" in tl["matched_aliases"]
    assert tl["total"] == 4
    assert tl["active_count"] == 2
    assert tl["historical_count"] == 2

    # Chronological order: f1 (1000) -> f_indep (1500) -> f2 (2000) -> f3 (3000)
    assert [it["id"] for it in tl["items"]] == [f1["id"], f_indep["id"], f2["id"], f3["id"]]
    items_by_id = {it["id"]: it for it in tl["items"]}
    assert items_by_id[f1["id"]]["supersedes_ids"] == []
    assert items_by_id[f2["id"]]["supersedes_ids"] == [f1["id"]]
    assert items_by_id[f3["id"]]["supersedes_ids"] == [f2["id"]]
    assert items_by_id[f2["id"]]["evidence_events"][0]["id"] == ev2["id"]

    # Chains group [f1, f2, f3] into one 3-step active chain and [f_indep] into a 1-step chain
    chains_by_head = {c["head_fact_id"]: c for c in tl["chains"]}
    assert set(chains_by_head) == {f3["id"], f_indep["id"]}
    evo_chain = chains_by_head[f3["id"]]
    assert evo_chain["is_active"] is True
    assert evo_chain["step_count"] == 3
    assert evo_chain["fact_ids"] == [f1["id"], f2["id"], f3["id"]]

    # Backward traversal when seed only tagged the newest fact ("AGY" -> "Antigravity")
    f_old_no_tag = owner.record_fact(
        source="manual",
        topic="Hook Timeout",
        text="Hook timeout was 2.0s",
        entities=[],
        valid_from=500.0,
        now=500.0,
    )
    f_new_agy = owner.record_fact(
        source="manual",
        topic="Hook Timeout",
        text="AGY hook timeout reduced to 450ms",
        entities=["AGY"],
        supersede_id=f_old_no_tag["id"],
        valid_from=600.0,
        now=600.0,
    )
    tl_agy = owner.get_entity_timeline("Antigravity", include_evidence=False, limit=10)
    assert tl_agy["entity"] == "Antigravity"
    assert [it["id"] for it in tl_agy["items"]] == [f_old_no_tag["id"], f_new_agy["id"]]
    assert all(it["evidence_events"] == [] for it in tl_agy["items"])

    # Limit capping keeps chronological ordering and accurate total counts
    tl_capped = owner.get_entity_timeline("SearchEngine", limit=2)
    assert tl_capped["total"] == 4
    assert len(tl_capped["items"]) == 2
    assert tl_capped["items"][0]["valid_from"] <= tl_capped["items"][1]["valid_from"]


def test_fact_triage_lifecycle_redaction_warnings_and_promotion(
    settings: Settings,
) -> None:
    vault = Vault(settings.effective_encryption_key)
    owner = OwnerStore(settings, vault)
    owner.initialize()

    ev_clean = owner.ingest_event(
        user_text="I prefer concise engineering summaries",
        assistant_text="Noted concise style preference",
        timestamp_utc=1700001000.0,
    )
    ev_amended = owner.ingest_event(
        user_text="Server IP is 10.0.0.9",
        assistant_text="Recorded 10.0.0.9",
        timestamp_utc=1700002000.0,
    )
    owner.add_amendment(
        ev_amended["id"],
        kind="correction",
        content="Actually 100.64.0.1 over Headscale",
        author="BOISER",
    )

    # Pre-existing active fact to test duplicate_fact_id detection
    existing_fact = owner.record_fact(
        source="manual",
        topic="Deploy Host",
        text="DX4600 hosts Hakimi Memory Hub",
        category="fact",
        dedupe_key="dk_existing_host",
        now=1700001500.0,
    )

    sem_vec = pack_semantic_vector([0.125] * 32)
    imp = owner.import_fact_candidates(
        [
            # 1. Event category (lower priority) with missing event + correction amendment
            {
                "category": "event",
                "topic": "Mesh Migration",
                "text": f"Token {OWNER_TOKEN} used during migration",
                "entities": ["DX4600"],
                "entity_origins": {
                    "DX4600": {"kind": "mention", "evidence_event_ids": [ev_amended["id"]]}
                },
                "evidence_event_ids": [ev_amended["id"], "mem_missing_999"],
                "valid_from": 1700002000.0,
                "embedding": sem_vec,
            },
            # 2. Preference category (highest priority), no vector yet
            {
                "category": "preference",
                "topic": "Response Style",
                "text": "Prefer concise code-first explanations",
                "tags": ["style"],
                "entities": ["BOISER"],
                "evidence_event_ids": [ev_clean["id"]],
                "valid_from": 1700001000.0,
            },
            # 3. Milestone matching existing active fact by casefolded topic+text
            {
                "category": "milestone",
                "topic": "deploy host",
                "text": "dx4600 hosts hakimi memory hub",
            },
            # 4. Duplicate within same import batch -> counted as duplicate
            {
                "category": "preference",
                "topic": "response style",
                "text": "PREFER CONCISE CODE-FIRST EXPLANATIONS",
            },
            # 5. Empty topic -> skipped
            {"category": "fact", "topic": "   ", "text": "Missing topic"},
        ],
        batch_id="batch_alpha",
        now=1700003000.0,
    )
    assert imp["batch_id"] == "batch_alpha"
    assert imp["imported"] == 3
    assert imp["duplicates"] == 1
    assert imp["skipped"] == 1
    assert len(imp["ids"]) == 3

    # Verify zero plaintext claim or secret leakage in SQLite raw bytes
    raw_db_bytes = settings.owner_db_path.read_bytes()
    assert b"Prefer concise code-first" not in raw_db_bytes
    assert OWNER_TOKEN.encode("utf-8") not in raw_db_bytes

    # List pending candidates -> sorted preference -> milestone -> event
    listed = owner.list_fact_candidates(status="pending", include_evidence=True)
    assert listed["total"] == 3
    assert listed["counts_by_status"] == {"pending": 3, "approved": 0, "skipped": 0}
    assert listed["counts_by_category"] == {"preference": 1, "milestone": 1, "event": 1}
    assert [it["category"] for it in listed["items"]] == ["preference", "milestone", "event"]

    pref_cand, mile_cand, ev_cand = listed["items"]
    assert OWNER_TOKEN not in ev_cand["text"]
    assert pref_cand["duplicate_fact_id"] is None
    assert pref_cand["evidence_warnings"] == []
    assert pref_cand["evidence_events"][0]["id"] == ev_clean["id"]
    assert pref_cand["has_semantic_vector"] is False

    assert mile_cand["duplicate_fact_id"] == existing_fact["id"]
    assert "missing_event:mem_missing_999" in ev_cand["evidence_warnings"]
    assert f"amendment:correction:{ev_amended['id']}" in ev_cand["evidence_warnings"]
    assert ev_cand["has_semantic_vector"] is True

    # Inspect raw candidate helper for on-the-fly embedding
    raw_for_embed = owner.get_fact_candidate_raw_for_embed(pref_cand["id"])
    assert raw_for_embed is not None
    assert raw_for_embed["has_semantic_vector"] is False
    assert "Response Style" in raw_for_embed["embed_text"]

    # Approve ev_cand WITHOUT passing embedding -> reuses stored semantic vector + preserves fields
    dec_ev = owner.decide_fact_candidate(ev_cand["id"], action="approve", now=1700004000.0)
    assert dec_ev["status"] == "approved"
    assert dec_ev["idempotent"] is False
    promoted_ev_fact = owner.get_fact(dec_ev["promoted_fact_id"])
    assert promoted_ev_fact is not None
    assert promoted_ev_fact["vector_kind"] == "semantic"
    assert promoted_ev_fact["valid_from"] == 1700002000.0
    assert promoted_ev_fact["entity_origins"] == {
        "DX4600": {"kind": "mention", "evidence_event_ids": [ev_amended["id"]]}
    }
    assert set(promoted_ev_fact["evidence_event_ids"]) == {ev_amended["id"], "mem_missing_999"}

    # Repeat approve is idempotent
    dec_ev_again = owner.decide_fact_candidate(ev_cand["id"], action="approve", now=1700004005.0)
    assert dec_ev_again["idempotent"] is True
    assert dec_ev_again["promoted_fact_id"] == dec_ev["promoted_fact_id"]

    # Approve mile_cand with supersede_id + fresh on-the-fly embedding
    fresh_vec = pack_semantic_vector([0.5] * 32)
    dec_mile = owner.decide_fact_candidate(
        mile_cand["id"],
        action="approve",
        embedding=fresh_vec,
        supersede_id=existing_fact["id"],
        now=1700004010.0,
    )
    assert existing_fact["id"] in dec_mile["superseded_ids"]
    old_reloaded = owner.get_fact(existing_fact["id"])
    assert (
        old_reloaded is not None and old_reloaded["superseded_by"] == dec_mile["promoted_fact_id"]
    )

    # Skip and Reset via batch_decide_fact_candidates
    batch_skip = owner.batch_decide_fact_candidates(
        [pref_cand["id"]], action="skip", now=1700004020.0
    )
    assert batch_skip["updated"] == 1
    assert batch_skip["skipped"] == 1
    assert owner.list_fact_candidates(status="pending")["total"] == 0

    batch_reset = owner.batch_decide_fact_candidates(
        [pref_cand["id"]], action="reset", now=1700004030.0
    )
    assert batch_reset["reset"] == 1
    assert owner.list_fact_candidates(status="pending")["total"] == 1

    # Error handling: 404 missing & 422 invalid action
    with pytest.raises(ApiError) as e404:
        owner.decide_fact_candidate("fc_does_not_exist", action="skip")
    assert e404.value.status_code == 404

    with pytest.raises(ApiError) as e422:
        owner.decide_fact_candidate(pref_cand["id"], action="explode")
    assert e422.value.status_code == 422


def test_import_triage_candidates_cli_json_jsonl_and_plan_enc(
    settings: Settings,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    vault = Vault(settings.effective_encryption_key)
    owner = OwnerStore(settings, vault)
    owner.initialize()

    # 1. JSON file (--dry-run then --apply via CLI main)
    json_path = tmp_path / "cands.json"
    json_path.write_text(
        json.dumps(
            {
                "items": [
                    {
                        "category": "preference",
                        "topic": "CLI Output",
                        "text": "CLI tools should emit deterministic JSON",
                    }
                ]
            }
        ),
        encoding="utf-8",
    )

    monkeypatch.setenv("HAKIMI_MEMORY_DATA_DIR", str(settings.memory_data_dir))
    monkeypatch.setenv("HAKIMI_MEMORY_ENCRYPTION_KEY", settings.effective_encryption_key)

    rc_dry = cli_main(["--input", str(json_path), "--batch-id", "cli_json_b1", "--dry-run"])
    assert rc_dry == 0
    out_dry = json.loads(capsys.readouterr().out)
    assert out_dry["mode"] == "dry_run"
    assert out_dry["would_import"] == 1
    assert owner.list_fact_candidates(status="all")["total"] == 0

    rc_apply = cli_main(["--input", str(json_path), "--batch-id", "cli_json_b1", "--apply"])
    assert rc_apply == 0
    raw_stdout = capsys.readouterr().out
    assert "deterministic JSON" not in raw_stdout
    out_apply = json.loads(raw_stdout)
    assert out_apply["mode"] == "apply"
    assert out_apply["imported"] == 1

    # 2. JSONL file
    jsonl_path = tmp_path / "cands.jsonl"
    jsonl_path.write_text(
        "\n".join(
            [
                json.dumps({"category": "decision", "topic": "T1", "text": "Decision one"}),
                json.dumps({"category": "milestone", "topic": "T2", "text": "Milestone two"}),
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    res_jsonl = run_import(owner, input_path=jsonl_path, batch_id="b_jsonl", apply=True)
    assert res_jsonl["format"] == "jsonl"
    assert res_jsonl["imported"] == 2

    # 3. Sealed reviewed supplement plan.enc (REVIEWED_PLAN_CONTEXT)
    fid = "om_" + "a" * 20
    dk_digest = vault.digest("owner-memory-dedupe", "plan_enc_dk_1")
    topic_hash = vault.digest("owner-memory-topic", "sealed plan topic")
    body_blob = vault.seal(
        f"owner-memory:e:{fid}",
        {
            "source": "events:raw_" + "b" * 24,
            "category": "fact",
            "topic": "Sealed Plan Topic",
            "text": "Extracted from encrypted reviewed plan.enc",
            "tags": ["reviewed"],
            "entities": ["DX4600"],
            "entity_origins": {"DX4600": {"kind": "mention", "evidence_event_ids": ["mem_1"]}},
        },
    )
    sem_vec = pack_semantic_vector([0.25] * 32)
    vec_blob = seal_vector_blob(vault, f"owner-memory:v:{fid}", sem_vec)
    plan_payload = {
        "guard": "0" * 64,
        "embedding": [owner.s.embedding_model, 32],
        "batches": [
            {
                "semantic_facts": [
                    [
                        fid,
                        dk_digest,
                        "events:raw_" + "b" * 24,
                        "fact",
                        topic_hash,
                        {"blob": base64.b64encode(body_blob).decode("ascii")},
                        {"blob": base64.b64encode(vec_blob).decode("ascii")},
                        "semantic",
                        1,
                        1700010000.0,
                        1700010000.0,
                        1700010000.0,
                        None,
                        None,
                    ]
                ],
                "fact_entities": [],
                "fact_evidence": [[fid, "mem_1"]],
            }
        ],
    }
    plan_path = tmp_path / "supplement.plan.enc"
    plan_path.write_bytes(vault.seal(REVIEWED_PLAN_CONTEXT, plan_payload))

    res_plan = run_import(owner, input_path=plan_path, batch_id="b_plan_enc", apply=True)
    assert res_plan["format"] == "plan.enc"
    assert res_plan["imported"] == 1

    # Also test direct encrypted triage bundle (TRIAGE_BUNDLE_CONTEXT)
    bundle_path = tmp_path / "bundle.enc"
    bundle_path.write_bytes(
        vault.seal(
            TRIAGE_BUNDLE_CONTEXT,
            {"items": [{"category": "fact", "topic": "Bundle", "text": "Direct sealed bundle"}]},
        )
    )
    res_bundle = run_import(owner, input_path=bundle_path, apply=True)
    assert res_bundle["imported"] == 1

    plan_cands = owner.list_fact_candidates(batch_id="b_plan_enc")["items"]
    assert len(plan_cands) == 1
    assert plan_cands[0]["topic"] == "Sealed Plan Topic"
    assert plan_cands[0]["has_semantic_vector"] is True
    assert plan_cands[0]["evidence_event_ids"] == ["mem_1"]
