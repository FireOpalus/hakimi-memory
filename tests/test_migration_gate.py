"""End-to-end lossless migration & 5-Point Verification Gate tests (Antigravity + surf)."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

from hakimi_memory.migrate import main, run_migration
from hakimi_memory.vault import Vault, pack_semantic_vector, seal_vector_blob


def _build_synthetic_sources(tmp_path: Path, key: str) -> tuple[Path, Path]:
    vault = Vault(key)

    # 1. Synthetic ~/Documents/Antigravity/
    ag_dir = tmp_path / "mock_antigravity"
    (ag_dir / "long_term" / "raw").mkdir(parents=True)
    (ag_dir / "notes").mkdir(parents=True)

    raw_batch = {
        "id": "archive_20261126_aaaaaaaaaaaaaaaaaaaaaaaa",
        "archived_at": "2026-11-26T22:00:00+08:00",
        "period": "2026-11-26 ~ 2026-11-26",
        "batch_id": "batch_aaaaaaaaaaaaaaaaaaaaaaaa",
        "snapshot_hash": "0" * 64,
        "summary": {
            "mode": "harness",
            "overview": "完成了初次相遇记忆留存。",
            "bullets": ["留存初次相遇原话。 [mem_raw_001, mem_raw_002]"],
            "structured_bullets": [
                {"text": "留存初次相遇原话。", "evidence_ids": ["mem_raw_001", "mem_raw_002"]}
            ],
            "tags": ["相遇", "契约"],
            "overview_evidence_ids": ["mem_raw_001", "mem_raw_002"],
            "model_name": "gemini-4-hydrogen-medium",
            "effort": "medium",
        },
        "entries": [
            {
                "id": "mem_raw_001",
                "timestamp": "2026-11-26 20:00:00",
                "date": "2026-11-26",
                "tag": "相遇",
                "dialogue": {"user": "你还记得初次相遇吗", "assistant": "当然记得喵"},
                "verbatim": 'BOISER: "你还记得初次相遇吗"\n哈基米: "当然记得喵"',
                "source_key": "sk_raw_001",
            },
            {
                "id": "mem_raw_002",
                "timestamp": "2026-11-26 20:05:00",
                "date": "2026-11-26",
                "tag": "相遇",
                "dialogue": {"user": "不要篡改原话", "assistant": "严格遵守记忆原貌准则喵"},
                "verbatim": 'BOISER: "不要篡改原话"\n哈基米: "严格遵守记忆原貌准则喵"',
            },
        ],
    }
    (ag_dir / "long_term" / "raw" / "archive_20261126_aaaaaaaaaaaaaaaaaaaaaaaa.json").write_text(
        json.dumps(raw_batch, ensure_ascii=False), encoding="utf-8"
    )
    (ag_dir / "short_term_memory.json").write_text(
        json.dumps(
            [
                {
                    "id": "mem_short_001",
                    "timestamp": "2026-12-07 15:00:00",
                    "date": "2026-12-07",
                    "tag": "hakimi-memory",
                    "dialogue": {"user": "开干统一记忆中枢", "assistant": "马上开工喵"},
                    "verbatim": 'BOISER: "开干统一记忆中枢"\n哈基米: "马上开工喵"',
                    "source_key": "sk_short_001",
                }
            ],
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    (ag_dir / "notebook.md").write_text(
        "# 📓 哈基米的小本本\n\n"
        "## 🌟 常青备忘与重要契约 (Pinned Memos)\n"
        "- **【专属灵魂契约】**：暖光猫猫永远陪伴 BOISER。\n\n"
        "---\n\n"
        "## 手工备忘 · 2026-11-26 20:54:52\n\n"
        "- **【初次相遇原话（记忆系统搭建前）】**：\n"
        "  > 好好歇一歇，本喵今晚就守在你身边，给你呼噜呼噜顺顺毛喵。\n\n"
        "## 📑 长期记忆索引目录 (Long-term Index)\n"
        "| 归档日期区间 | 主题标签 | 核心摘要 | 存储位置 |\n"
        "| :--- | :--- | :--- | :--- |\n"
        "| 2026-10-26 ~ 2026-10-27 | #相遇 | 初始建立人设 | [2026-10.md](long_term/2026-10.md) |\n",
        encoding="utf-8",
    )
    (ag_dir / "notes" / "卫戍协议_notes.md").write_text(
        "# 卫戍协议笔记\n测试内容\n", encoding="utf-8"
    )

    # 2. Synthetic hakimi-surf data dir
    surf_dir = tmp_path / "mock_surf"
    (surf_dir / "sessions" / "group").mkdir(parents=True)

    # 2a. owner_memory.sqlite3 with real E1 semantic vector
    om_conn = sqlite3.connect(surf_dir / "owner_memory.sqlite3")
    om_conn.executescript(
        """
        CREATE TABLE owner_memory_entries (
            id TEXT PRIMARY KEY, dedupe_key TEXT UNIQUE, source TEXT NOT NULL,
            category TEXT NOT NULL, topic_digest TEXT NOT NULL, payload_blob BLOB NOT NULL,
            vector_blob BLOB NOT NULL, vector_kind TEXT NOT NULL, heat INTEGER NOT NULL,
            created_at REAL NOT NULL, updated_at REAL NOT NULL, valid_from REAL NOT NULL,
            valid_until REAL, superseded_by TEXT
        );
        CREATE TABLE owner_memory_entities (entry_id TEXT, entity_norm TEXT, entity_label BLOB);
        CREATE TABLE owner_memory_links (
            src_id TEXT, dst_id TEXT, relation TEXT, weight REAL, created_at REAL
        );
        """
    )
    sem_vec = pack_semantic_vector([0.6, 0.8, 0.0, 0.0])
    om_conn.execute(
        "INSERT INTO owner_memory_entries VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            "om_legacy_001",
            vault.digest("owner-memory-dedupe", "drink:coffee"),
            "chat:onebot",
            "fact",
            vault.digest("owner-memory-topic", "coffee"),
            vault.seal(
                "owner-memory:e:om_legacy_001",
                {
                    "source": "chat:onebot",
                    "category": "fact",
                    "topic": "coffee",
                    "text": "喜欢拿铁",
                    "tags": ["drink"],
                    "entities": ["BOISER"],
                },
            ),
            seal_vector_blob(vault, "owner-memory:v:om_legacy_001", sem_vec),
            "semantic",
            3,
            1796000000.0,
            1796000100.0,
            1796000000.0,
            None,
            None,
        ),
    )
    om_conn.commit()
    om_conn.close()

    # 2b. hakimi.sqlite3 (public + owner_private ledger & shares)
    main_conn = sqlite3.connect(surf_dir / "hakimi.sqlite3")
    main_conn.executescript(
        """
        CREATE TABLE event_ledger (
            id TEXT PRIMARY KEY, dedupe_key TEXT UNIQUE, source_module TEXT, target_module TEXT,
            event_type TEXT, visibility TEXT, status TEXT, created_at REAL, due_at REAL,
            expires_at REAL, updated_at REAL, consumed_at REAL, consumed_by TEXT, body_blob BLOB
        );
        CREATE TABLE public_interactions (
            id TEXT PRIMARY KEY, scope TEXT, created REAL, payload BLOB
        );
        CREATE TABLE public_session_epochs (scope TEXT PRIMARY KEY, epoch INTEGER);
        CREATE TABLE share_engagement (
            target_scope TEXT PRIMARY KEY, last_shared_at REAL, last_engaged_at REAL,
            streak INTEGER, ignore_streak INTEGER, boost REAL, updated_at REAL
        );
        CREATE TABLE pending_shares (
            id TEXT PRIMARY KEY, dedupe_key TEXT UNIQUE, target_scope TEXT, is_owner INTEGER,
            status TEXT, score REAL, novelty REAL, created_at REAL, expires_at REAL,
            delivered_at REAL, topic_key TEXT, source_event_id TEXT, payload_blob BLOB
        );
        """
    )
    main_conn.execute(
        "INSERT INTO event_ledger VALUES (?,?,?,?,?,?,?,?,?,?,?,NULL,'',?)",
        (
            "led_pub_1",
            "mc:k1",
            "minecraft",
            "",
            "milestone",
            "public",
            "pending",
            1796000000.0,
            1796000000.0,
            9999999999.0,
            1796000000.0,
            vault.seal("event-ledger:led_pub_1", {"summary": "公开世界待办", "payload": {}}),
        ),
    )
    main_conn.execute(
        "INSERT INTO event_ledger VALUES (?,?,?,?,?,?,?,?,?,?,?,NULL,'',?)",
        (
            "led_own_1",
            "qq:k2",
            "owner_chat",
            "",
            "commitment",
            "owner_private",
            "pending",
            1796000000.0,
            1796000000.0,
            9999999999.0,
            1796000000.0,
            vault.seal("event-ledger:led_own_1", {"summary": "主人私密待办", "payload": {}}),
        ),
    )
    main_conn.execute(
        "INSERT INTO public_session_epochs VALUES (?,?)",
        ("home:onebot:10001:group:tombstone", 7),
    )
    main_conn.execute(
        "INSERT INTO share_engagement VALUES (?,?,?,?,?,?,?)",
        ("owner:77777", 1796000000.0, 1796000010.0, 2, 0, 0.1, 1796000010.0),
    )
    main_conn.execute(
        "INSERT INTO share_engagement VALUES (?,?,?,?,?,?,?)",
        ("home:onebot:10001:group:77777", 1796000000.0, 0.0, 0, 1, -0.06, 1796000005.0),
    )
    main_conn.commit()
    main_conn.close()

    # 2c. Legacy Zone 1 session DB
    parts = ["home", "onebot", "10001", "group", "77777"]
    old_key = vault.digest("session-v2", *parts)
    s_conn = sqlite3.connect(surf_dir / "sessions" / "group" / f"{old_key}.sqlite3")
    s_conn.executescript(
        """
        CREATE TABLE session_meta (
            singleton INTEGER PRIMARY KEY, identity BLOB, enabled INTEGER, migrated INTEGER
        );
        CREATE TABLE rolling_state (
            singleton INTEGER PRIMARY KEY, summary BLOB, expires REAL,
            epoch INTEGER, version INTEGER
        );
        CREATE TABLE member_profiles (
            member_id TEXT, slot TEXT, payload BLOB, expires REAL, locked INTEGER,
            deleted INTEGER, updated REAL, source_id TEXT
        );
        CREATE TABLE chronicle_events (
            id TEXT PRIMARY KEY, payload BLOB, vector BLOB, heat INTEGER, created REAL,
            updated REAL, locked INTEGER, deleted INTEGER, source_id TEXT
        );
        CREATE TABLE cold_history_slices (
            id TEXT PRIMARY KEY, payload BLOB, epoch INTEGER, first_seq INTEGER,
            last_seq INTEGER, kind TEXT, created REAL
        );
        CREATE TABLE memory_slice_jobs (
            id TEXT PRIMARY KEY, status TEXT, attempt TEXT, batch_id TEXT, attempted_at REAL,
            error TEXT, flex_failures INTEGER, retry_at INTEGER, screened INTEGER
        );
        CREATE TABLE memory_covered (seq INTEGER PRIMARY KEY);
        CREATE TABLE memory_control (
            singleton INTEGER PRIMARY KEY, ready INTEGER, mirror_enabled INTEGER,
            mirror_payload BLOB, last_nightly TEXT
        );
        """
    )
    s_conn.execute("INSERT INTO session_meta VALUES (1, ?, 1, 0)", (vault.seal(old_key, parts),))
    s_conn.execute("INSERT INTO rolling_state VALUES (1, NULL, 0, 2, 5)")
    s_conn.execute(
        "INSERT INTO chronicle_events VALUES (?,?,?,?,?,?,?,?,?)",
        (
            "abc123def456abc123def456",
            vault.seal(
                f"{old_key}:e:abc123def456abc123def456",
                {
                    "topic": "老梗",
                    "category": "slang",
                    "text": "群里经典名场面",
                    "tags": ["梗"],
                    "evidence_seqs": [1],
                },
            ),
            seal_vector_blob(vault, f"{old_key}:v:abc123def456abc123def456", sem_vec),
            4,
            1796000000.0,
            1796000000.0,
            0,
            0,
            "sl1",
        ),
    )
    # Also test non-vectorized/corrupt-vector chronicle fallback (must NOT be silently dropped!)
    s_conn.execute(
        "INSERT INTO chronicle_events VALUES (?,?,?,?,?,?,?,?,?)",
        (
            "def456abc123def456abc123",
            vault.seal(
                f"{old_key}:e:def456abc123def456abc123",
                {
                    "topic": "无向量旧梗",
                    "category": "event",
                    "text": "无向量历史条目",
                    "tags": ["legacy"],
                    "evidence_seqs": [2],
                },
            ),
            b"unreadable_legacy_vec",
            1,
            1796000000.0,
            1796000000.0,
            0,
            0,
            "sl2",
        ),
    )
    s_conn.execute("INSERT INTO memory_control VALUES (1, 1, 0, NULL, NULL)")
    s_conn.commit()
    s_conn.close()

    return ag_dir, surf_dir


def test_migration_dry_run_real_idempotent_and_5point_gate(tmp_path: Path) -> None:
    key = Vault.generate_key()
    ag_dir, surf_dir = _build_synthetic_sources(tmp_path, key)
    target = tmp_path / "migrated_data"

    # 1. Dry-run creates no target DBs
    dry = run_migration(
        antigravity_dir=ag_dir,
        surf_data_dir=surf_dir,
        target_data_dir=target,
        encryption_key=key,
        dry_run=True,
        durable=False,
    )
    assert dry["dry_run"] is True
    assert dry["antigravity"]["expected_unique_events"] == 3
    assert dry["surf_owner_memory"]["semantic_vectors_preserved"] == 1
    assert dry["surf_sessions"]["semantic_vectors_preserved"] == 1
    assert not (target / "owner.sqlite3").exists()

    # 2. Real run + 5-Point Verification Gate PASS
    rep1 = run_migration(
        antigravity_dir=ag_dir,
        surf_data_dir=surf_dir,
        target_data_dir=target,
        encryption_key=key,
        dry_run=False,
        durable=False,
    )
    gate = rep1["verification_gate"]
    assert gate["all_passed"] is True, json.dumps(gate, ensure_ascii=False, indent=2)
    assert gate["gate2_byte_exact_anchors"]["first_meeting_2026_11_26_verified"] is True
    assert gate["gate3_evidence_chain"]["hit_rate"] == 1.0
    assert gate["gate4_vectors"]["surf_owner_semantic_preserved"] == 1
    assert gate["gate4_vectors"]["surf_sessions_semantic_preserved"] == 1
    assert gate["gate5_zone_isolation_and_encryption"]["pass"] is True
    # Audit #24-3 parity: dedupe_key preserved without double-hash, tombstones/engagement/chronicles
    assert rep1["surf_main_db"]["public_session_epochs"] == 1
    assert rep1["surf_main_db"]["engagement_owner"] == 1
    assert rep1["surf_main_db"]["engagement_group"] == 1
    assert rep1["surf_sessions"]["chronicles_imported"] == 2
    from hakimi_memory.config import Settings
    from hakimi_memory.storage.owner_store import OwnerStore
    from hakimi_memory.storage.world_store import WorldStore

    v_check = Vault(key)
    s_check = Settings(memory_data_dir=target, memory_encryption_key=key, sqlite_durable=False)
    o_store = OwnerStore(s_check, v_check)
    # Upserting raw dedupe_key MUST hit existing om_legacy_001 (heat 3 -> 4, no duplicate)
    up = o_store.record_fact(
        source="chat:onebot",
        topic="coffee",
        text="更喜欢冰拿铁",
        dedupe_key="drink:coffee",
    )
    assert up["id"] == "om_legacy_001" and up["created"] is False and up["heat"] == 4
    assert o_store.get_owner_engagement("owner:77777")["streak"] == 2
    w_store = WorldStore(s_check, v_check)
    assert w_store.get_group_engagement("home:onebot:10001:group:77777")["ignore_streak"] == 1
    # Cleared tombstone epoch=7 MUST reject stale epoch=6 public_interaction!
    assert (
        w_store.record_public_interaction(
            reply_id="stale_tomb",
            scope="home:onebot:10001:group:tombstone",
            expected_epoch=6,
            group_name="g",
            platform="onebot",
            bot_id="10001",
            speakers=[],
            bot_reply="stale",
        )
        is False
    )

    # 3. Idempotent second run produces identical counts & passes gate again!
    rep2 = run_migration(
        antigravity_dir=ag_dir,
        surf_data_dir=surf_dir,
        target_data_dir=target,
        encryption_key=key,
        dry_run=False,
        durable=False,
    )
    assert rep2["verification_gate"]["all_passed"] is True
    assert rep2["verification_gate"]["gate1_zero_loss_counts"]["actual"]["events_total"] == 3


def test_skipped_session_blocks_even_if_target_already_populated(tmp_path):
    key = Vault.generate_key()
    ag, surf = _build_synthetic_sources(tmp_path, key)
    args = dict(
        antigravity_dir=ag,
        surf_data_dir=surf,
        target_data_dir=tmp_path / "dst",
        encryption_key=key,
        durable=False,
    )
    assert run_migration(**args)["verification_gate"]["all_passed"]
    db = sqlite3.connect(next((surf / "sessions").rglob("*.sqlite3")))
    try:
        with db:
            db.execute("UPDATE session_meta SET identity=?", (b"unreadable",))
    finally:
        db.close()
    report = run_migration(**args)
    assert report["surf_sessions"]["sessions_found"] == 1
    assert report["surf_sessions"]["sessions_imported"] == 0
    assert report["surf_sessions"]["skipped"]
    assert not report["verification_gate"]["gate1_zero_loss_counts"]["pass"]
    assert not report["verification_gate"]["all_passed"]


def test_vector_gate_reads_back_reencrypted_vectors(tmp_path, monkeypatch):
    from hakimi_memory import migrate_surf

    source_key = Vault.generate_key()
    ag, surf = _build_synthetic_sources(tmp_path, source_key)

    # Substitute another valid E1 vector of the same dimension on the target side only.
    def substitute(vault, context, raw_vec):
        return seal_vector_blob(vault, context, pack_semantic_vector([1, 0, 0, 0]))

    monkeypatch.setattr(migrate_surf, "seal_vector_blob", substitute)
    report = run_migration(
        antigravity_dir=ag,
        surf_data_dir=surf,
        target_data_dir=tmp_path / "dst",
        encryption_key=Vault.generate_key(),
        source_encryption_key=source_key,
        durable=False,
    )
    gate = report["verification_gate"]
    assert gate["gate1_zero_loss_counts"]["pass"]
    assert gate["gate4_vectors"]["surf_owner_semantic_preserved"] == 1
    assert gate["gate4_vectors"]["surf_sessions_semantic_expected"] == 1
    assert gate["gate4_vectors"]["surf_sessions_semantic_preserved"] == 0
    assert not gate["gate4_vectors"]["pass"]
    assert not gate["all_passed"]


def test_cli_rejects_missing_source_and_skips_in_both_modes(tmp_path, capsys):
    src = tmp_path / "source"
    dst = tmp_path / "dst"
    args = [
        "--surf-data-dir",
        str(src),
        "--target-data-dir",
        str(dst),
        # A valid URL-safe key can start with "-", which argparse reads as an option.
        "--encryption-key=" + Vault.generate_key(),
    ]
    assert main(args) == 2
    assert not dst.exists()
    sessions = src / "sessions"
    sessions.mkdir(parents=True)
    sqlite3.connect(sessions / "empty.sqlite3").close()
    capsys.readouterr()
    assert main([*args, "--dry-run"]) == 1
    assert not dst.exists()
    assert json.loads(capsys.readouterr().out)["surf_sessions"]["skipped"]
    assert main(args) == 1
    assert not json.loads(capsys.readouterr().out)["verification_gate"]["all_passed"]


def test_gate_checks_source_evidence_even_when_all_edges_are_missing(tmp_path, monkeypatch):
    from hakimi_memory.storage.owner_store import OwnerStore

    original = OwnerStore.save_episode

    def omit_edges(self, **kwargs):
        return original(self, **{**kwargs, "evidence_event_ids": []})

    monkeypatch.setattr(OwnerStore, "save_episode", omit_edges)
    key = Vault.generate_key()
    ag, _ = _build_synthetic_sources(tmp_path, key)
    report = run_migration(
        antigravity_dir=ag,
        surf_data_dir=None,
        target_data_dir=tmp_path / "dst",
        encryption_key=key,
        durable=False,
    )
    gate = report["verification_gate"]
    assert gate["gate1_zero_loss_counts"]["pass"]
    assert not gate["gate3_evidence_chain"]["pass"]
    assert gate["gate3_evidence_chain"]["hit_rate"] == 0
    assert not gate["all_passed"]


def test_declared_semantic_vector_that_cannot_decrypt_fails_gate(tmp_path):
    key = Vault.generate_key()
    ag, surf = _build_synthetic_sources(tmp_path, key)
    conn = sqlite3.connect(surf / "owner_memory.sqlite3")
    try:
        with conn:
            conn.execute("UPDATE owner_memory_entries SET vector_blob=?", (b"invalid",))
    finally:
        conn.close()
    report = run_migration(
        antigravity_dir=ag,
        surf_data_dir=surf,
        target_data_dir=tmp_path / "dst",
        encryption_key=key,
        durable=False,
    )
    gate = report["verification_gate"]
    assert gate["gate4_vectors"]["unreadable_semantic"] == 1
    assert not gate["gate4_vectors"]["pass"]
    assert not gate["all_passed"]
