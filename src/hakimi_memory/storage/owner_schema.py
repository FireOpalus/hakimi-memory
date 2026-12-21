"""DDL statements and immutability triggers for Zone 2 owner.sqlite3."""

from __future__ import annotations

OWNER_SCHEMA_STATEMENTS: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS meta_state (
        key TEXT PRIMARY KEY,
        value TEXT NOT NULL
    )
    """,
    "INSERT OR IGNORE INTO meta_state(key, value) VALUES ('cursor', '0')",
    # Layer 0: Append-only immutable raw events
    """
    CREATE TABLE IF NOT EXISTS events (
        id TEXT PRIMARY KEY,
        seq INTEGER NOT NULL,
        dedupe_key TEXT UNIQUE NOT NULL,
        source_client TEXT NOT NULL,
        conversation_id TEXT NOT NULL DEFAULT '',
        timestamp_utc REAL NOT NULL,
        local_date TEXT NOT NULL,
        tag_digest TEXT NOT NULL DEFAULT '',
        payload_blob BLOB NOT NULL,
        verbatim_sha256 TEXT NOT NULL,
        archive_state TEXT NOT NULL DEFAULT 'active'
            CHECK(archive_state IN ('active', 'summarized', 'archived')),
        batch_id TEXT,
        vector_blob BLOB,
        vector_kind TEXT NOT NULL DEFAULT 'none',
        created_at REAL NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_events_seq ON events(seq DESC)",
    "CREATE INDEX IF NOT EXISTS idx_events_state_ts "
    "ON events(archive_state, timestamp_utc ASC, seq ASC)",
    "CREATE INDEX IF NOT EXISTS idx_events_client_ts ON events(source_client, timestamp_utc DESC)",
    "CREATE INDEX IF NOT EXISTS idx_events_vkind ON events(vector_kind, seq DESC)",
    # Strict SQLite immutability enforcement on Layer 0 raw payload & identity columns
    """
    CREATE TRIGGER IF NOT EXISTS trg_events_immutable_update
    BEFORE UPDATE ON events
    WHEN NEW.id != OLD.id
      OR NEW.seq != OLD.seq
      OR NEW.dedupe_key != OLD.dedupe_key
      OR NEW.source_client != OLD.source_client
      OR NEW.conversation_id != OLD.conversation_id
      OR NEW.timestamp_utc != OLD.timestamp_utc
      OR NEW.local_date != OLD.local_date
      OR NEW.tag_digest != OLD.tag_digest
      OR NEW.payload_blob != OLD.payload_blob
      OR NEW.verbatim_sha256 != OLD.verbatim_sha256
      OR NEW.created_at != OLD.created_at
      OR (OLD.archive_state = 'archived' AND NEW.archive_state != 'archived')
      OR (OLD.archive_state = 'summarized' AND NEW.archive_state = 'active')
    BEGIN
        SELECT RAISE(ABORT, 'immutable_layer0_event');
    END
    """,
    """
    CREATE TRIGGER IF NOT EXISTS trg_events_immutable_delete
    BEFORE DELETE ON events
    BEGIN
        SELECT RAISE(ABORT, 'immutable_layer0_event');
    END
    """,
    """
    CREATE TABLE IF NOT EXISTS event_amendments (
        id TEXT PRIMARY KEY,
        event_id TEXT NOT NULL REFERENCES events(id),
        kind TEXT NOT NULL CHECK(kind IN ('note', 'correction', 'tag_override', 'retraction_note')),
        author TEXT NOT NULL DEFAULT '',
        content_blob BLOB NOT NULL,
        created_at REAL NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_event_amendments_ev "
    "ON event_amendments(event_id, created_at ASC)",
    # Layer 1: Evergreen Notebook + Revisions + Categorized Notes
    """
    CREATE TABLE IF NOT EXISTS notebook_entries (
        id TEXT PRIMARY KEY,
        dedupe_key TEXT UNIQUE,
        section TEXT NOT NULL CHECK(
            section IN ('pinned_contract', 'manual_memo', 'preference', 'legacy_index')
        ),
        pinned INTEGER NOT NULL DEFAULT 1 CHECK(pinned IN (0, 1)),
        sort_order INTEGER NOT NULL DEFAULT 1000,
        payload_blob BLOB NOT NULL,
        content_sha256 TEXT NOT NULL,
        vector_blob BLOB,
        vector_kind TEXT NOT NULL DEFAULT 'none',
        created_at REAL NOT NULL,
        updated_at REAL NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_notebook_section_order "
    "ON notebook_entries(section, sort_order ASC, created_at ASC)",
    """
    CREATE TABLE IF NOT EXISTS notebook_revisions (
        id TEXT PRIMARY KEY,
        entry_id TEXT NOT NULL REFERENCES notebook_entries(id),
        payload_blob BLOB NOT NULL,
        created_at REAL NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_notebook_revisions_entry "
    "ON notebook_revisions(entry_id, created_at DESC)",
    """
    CREATE TABLE IF NOT EXISTS notes_docs (
        id TEXT PRIMARY KEY,
        slug TEXT UNIQUE NOT NULL,
        category TEXT NOT NULL DEFAULT 'general',
        payload_blob BLOB NOT NULL,
        content_sha256 TEXT NOT NULL,
        vector_blob BLOB,
        vector_kind TEXT NOT NULL DEFAULT 'none',
        created_at REAL NOT NULL,
        updated_at REAL NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS notes_revisions (
        id TEXT PRIMARY KEY,
        doc_id TEXT NOT NULL REFERENCES notes_docs(id),
        payload_blob BLOB NOT NULL,
        created_at REAL NOT NULL
    )
    """,
    # Layer 2: Episodes (40->20 archive batches) + Evidence
    """
    CREATE TABLE IF NOT EXISTS episodes (
        id TEXT PRIMARY KEY,
        batch_id TEXT UNIQUE NOT NULL,
        period TEXT NOT NULL,
        month TEXT NOT NULL,
        start_ts REAL NOT NULL,
        end_ts REAL NOT NULL,
        payload_blob BLOB NOT NULL,
        vector_blob BLOB,
        vector_kind TEXT NOT NULL DEFAULT 'none',
        created_at REAL NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_episodes_month ON episodes(month DESC, end_ts DESC)",
    "CREATE INDEX IF NOT EXISTS idx_episodes_vkind ON episodes(vector_kind, end_ts DESC)",
    """
    CREATE TABLE IF NOT EXISTS episode_evidence (
        episode_id TEXT NOT NULL REFERENCES episodes(id),
        event_id TEXT NOT NULL,
        PRIMARY KEY(episode_id, event_id)
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_episode_evidence_ev ON episode_evidence(event_id)",
    # Layer 2: Bi-temporal Semantic Facts + 1-Hop Entity Graph + Evidence
    """
    CREATE TABLE IF NOT EXISTS semantic_facts (
        id TEXT PRIMARY KEY,
        dedupe_key TEXT UNIQUE,
        source TEXT NOT NULL,
        category TEXT NOT NULL DEFAULT 'event',
        topic_digest TEXT NOT NULL,
        payload_blob BLOB NOT NULL,
        vector_blob BLOB NOT NULL,
        vector_kind TEXT NOT NULL DEFAULT 'legacy_hash',
        heat INTEGER NOT NULL DEFAULT 1,
        created_at REAL NOT NULL,
        updated_at REAL NOT NULL,
        valid_from REAL NOT NULL,
        valid_until REAL,
        superseded_by TEXT
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_facts_active "
    "ON semantic_facts(superseded_by, valid_from, valid_until, updated_at DESC)",
    "CREATE INDEX IF NOT EXISTS idx_facts_topic ON semantic_facts(topic_digest, superseded_by)",
    "CREATE INDEX IF NOT EXISTS idx_facts_vkind "
    "ON semantic_facts(vector_kind, superseded_by, updated_at DESC)",
    """
    CREATE TABLE IF NOT EXISTS fact_entities (
        fact_id TEXT NOT NULL,
        entity_norm TEXT NOT NULL,
        entity_label BLOB NOT NULL,
        PRIMARY KEY(fact_id, entity_norm)
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_fact_entities_norm ON fact_entities(entity_norm, fact_id)",
    """
    CREATE TABLE IF NOT EXISTS fact_links (
        src_id TEXT NOT NULL,
        dst_id TEXT NOT NULL,
        relation TEXT NOT NULL,
        weight REAL NOT NULL DEFAULT 1.0,
        created_at REAL NOT NULL,
        PRIMARY KEY(src_id, dst_id, relation)
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_fact_links_src ON fact_links(src_id)",
    "CREATE INDEX IF NOT EXISTS idx_fact_links_dst ON fact_links(dst_id)",
    """
    CREATE TABLE IF NOT EXISTS fact_evidence (
        fact_id TEXT NOT NULL,
        event_id TEXT NOT NULL,
        PRIMARY KEY(fact_id, event_id)
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_fact_evidence_ev ON fact_evidence(event_id)",
    # Zone 2 physical isolation tables for owner_private ledger & is_owner=1 pending shares
    """
    CREATE TABLE IF NOT EXISTS owner_ledger (
        id TEXT PRIMARY KEY,
        dedupe_key TEXT UNIQUE,
        source_module TEXT NOT NULL,
        target_module TEXT NOT NULL DEFAULT '',
        event_type TEXT NOT NULL,
        visibility TEXT NOT NULL DEFAULT 'owner_private' CHECK(visibility = 'owner_private'),
        status TEXT NOT NULL DEFAULT 'pending' CHECK(status IN ('pending', 'consumed', 'expired')),
        created_at REAL NOT NULL,
        due_at REAL NOT NULL,
        expires_at REAL NOT NULL,
        updated_at REAL NOT NULL,
        consumed_at REAL,
        consumed_by TEXT NOT NULL DEFAULT '',
        body_blob BLOB NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_owner_ledger_active "
    "ON owner_ledger(status, due_at, expires_at)",
    """
    CREATE TABLE IF NOT EXISTS owner_pending_shares (
        id TEXT PRIMARY KEY,
        dedupe_key TEXT UNIQUE,
        target_scope TEXT NOT NULL,
        is_owner INTEGER NOT NULL DEFAULT 1 CHECK(is_owner = 1),
        status TEXT NOT NULL DEFAULT 'pending'
            CHECK(status IN ('pending', 'delivered', 'expired', 'dismissed')),
        score REAL NOT NULL DEFAULT 0.0,
        novelty REAL NOT NULL DEFAULT 0.5,
        created_at REAL NOT NULL,
        expires_at REAL NOT NULL,
        delivered_at REAL,
        topic_key TEXT NOT NULL DEFAULT '',
        source_event_id TEXT NOT NULL DEFAULT '',
        payload_blob BLOB NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_owner_shares_status "
    "ON owner_pending_shares(status, expires_at, score DESC)",
    """
    CREATE TABLE IF NOT EXISTS owner_share_engagement (
        target_scope TEXT PRIMARY KEY,
        last_shared_at REAL NOT NULL DEFAULT 0.0,
        last_engaged_at REAL NOT NULL DEFAULT 0.0,
        streak INTEGER NOT NULL DEFAULT 0,
        ignore_streak INTEGER NOT NULL DEFAULT 0,
        boost REAL NOT NULL DEFAULT 0.0,
        updated_at REAL NOT NULL DEFAULT 0.0
    )
    """,
    # Content-hash embedding cache (avoids duplicate Vertex billing)
    """
    CREATE TABLE IF NOT EXISTS embedding_cache (
        content_hash TEXT PRIMARY KEY,
        model TEXT NOT NULL,
        dim INTEGER NOT NULL,
        vector_blob BLOB NOT NULL,
        created_at REAL NOT NULL
    )
    """,
    # An encrypted, verifiable ordering overlay. Never rewrite a Layer 0 event.
    """
    CREATE TABLE IF NOT EXISTS agy_origins (
        event_id TEXT PRIMARY KEY REFERENCES events(id),
        position_blob BLOB NOT NULL
    )
    """,
    # Layer 2 Staging: Encrypted Fact Triage Inbox (human-in-the-loop promotion to semantic_facts)
    """
    CREATE TABLE IF NOT EXISTS fact_candidates (
        id TEXT PRIMARY KEY,
        batch_id TEXT NOT NULL,
        dedupe_key TEXT UNIQUE,
        category TEXT NOT NULL,
        status TEXT NOT NULL DEFAULT 'pending'
            CHECK(status IN ('pending', 'approved', 'skipped')),
        payload_blob BLOB NOT NULL,
        vector_blob BLOB,
        vector_kind TEXT NOT NULL DEFAULT 'none'
            CHECK(vector_kind IN ('none', 'semantic', 'legacy_hash')),
        promoted_fact_id TEXT,
        created_at REAL NOT NULL,
        updated_at REAL NOT NULL,
        decided_at REAL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_fact_candidates_status_cat_created "
    "ON fact_candidates(status, category, created_at DESC)",
    "CREATE INDEX IF NOT EXISTS idx_fact_candidates_batch "
    "ON fact_candidates(batch_id, created_at DESC)",
    # Encrypted whole-conversation titles (keyed strictly by 24-hex Conversation.id digest)
    """
    CREATE TABLE IF NOT EXISTS conversation_titles (
        conversation_key TEXT PRIMARY KEY,
        payload_blob BLOB NOT NULL,
        updated_at REAL NOT NULL
    )
    """,
    # Persistent human-confirmed non-duplicate ("Keep Both") pairs for checkup suppression
    """
    CREATE TABLE IF NOT EXISTS duplicate_dismissals (
        fact_a TEXT NOT NULL,
        fact_b TEXT NOT NULL,
        reason TEXT NOT NULL DEFAULT '',
        created_at REAL NOT NULL,
        PRIMARY KEY(fact_a, fact_b),
        CHECK(fact_a < fact_b)
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_duplicate_dismissals_created "
    "ON duplicate_dismissals(created_at DESC)",
)

# Indexes on columns added by idempotent ALTER TABLE migrations for pre-existing DBs.
OWNER_POST_MIGRATION_STATEMENTS: tuple[str, ...] = (
    "CREATE INDEX IF NOT EXISTS idx_notebook_vkind "
    "ON notebook_entries(vector_kind, updated_at DESC)",
    "CREATE INDEX IF NOT EXISTS idx_notes_vkind ON notes_docs(vector_kind, updated_at DESC)",
)
