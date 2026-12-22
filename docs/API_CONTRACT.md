# Hakimi Memory Service — Frozen API Contract (v1)

> **Status**: FROZEN v1.0 (Milestone 1)
> **Service**: `hakimi-memory` (FastAPI + Uvicorn, default port `12150`, TZ `Asia/Shanghai`)
> **Protocols**: REST/JSON (`/v1/*`) + Streamable HTTP MCP (`/mcp`, JSON-RPC 2.0)

---

## 1. Security Zones, Physical DB Isolation & Capability Tokens

Every authenticated request MUST send:

```http
Authorization: Bearer <token>
```

Tokens are **never** accepted in URL query strings or request bodies. All token comparisons use constant-time `hmac.compare_digest`.

### 1.1 Physical Database Layout

| Zone | Physical SQLite File(s) | Encryption at Rest | Contents |
| :--- | :--- | :--- | :--- |
| **Zone 2 (`owner`)** | `data/owner.sqlite3` | Vault Fernet (context-bound, wire-compatible with `hakimi-surf` `Vault`) | Layer 0 immutable `events` + `event_amendments`, Layer 1 `notebook_entries` + `notebook_revisions` + `notes_docs`, Layer 2 `episodes` + `episode_evidence` + bi-temporal `semantic_facts` + `fact_entities` + `fact_links` + `fact_evidence` + `conversation_titles`, `owner_ledger` (`visibility="owner_private"`), `owner_pending_shares` (`is_owner=1`), `owner_share_engagement`, Layer 3 `:memory:` FTS5 + E1 `float16` vectors |
| **Self (`self`)** | `data/self.sqlite3` | Vault Fernet (context-bound to `self:event:*` / `self:fact:<tier>:<domain_scope>:*`) | Hakimi's independent autonomous experience store (`self_events` with SQLite `BEFORE UPDATE`/`BEFORE DELETE` immutability triggers, bi-temporal `self_facts` with `visibility_tier` ∈ `{"self_personal", "self_social"}` and `domain_scope`, `self_fact_entities`, `self_fact_links`, `self_fact_evidence`; zero `episodes`); lazy DB init, encrypted cold backup only (never exported to plaintext Drive) |
| **Zone 1 (`session`)** | `data/sessions/<sha256(scope)>.sqlite3` | Vault Fernet (context-bound to `scope`) | Per-conversation isolated `session_meta` (incl. `archived_owner_legacy`), `rolling_state`, `member_profiles` (`archived` + `profile_revisions`), `chronicle_events` (`archived` + `chronicle_revisions`), immutable `cold_history_slices` (`BEFORE UPDATE` SQLite trigger), `memory_slice_jobs`, `memory_covered`, `memory_control` |
| **Zone 0 (`world`)** | `data/world.sqlite3` | Vault Fernet (context-bound) | Public `event_ledger` (`visibility="public"` ONLY), `public_interactions` + `public_session_epochs`, group `pending_shares` (`is_owner=0` ONLY), group-only `share_engagement`, `world_events`, and fail-closed scrubbed long-term `public_experiences` (`lineage_id` linked) |
| **Zone K (`knowledge`)** | `data/knowledge.sqlite3` | Vault Fernet (context-bound) | Independent multimodal Knowledge Vault (`knowledge_docs`, `knowledge_chunks`, `knowledge_assets`); excluded from `SessionStart` pre-recall |

> **Hard Physical Isolation Invariant**:
> - `owner_private` ledger entries, `is_owner=true` pending shares, and owner `share_engagement` are physically stored in `owner.sqlite3` (Zone 2), **never** in `world.sqlite3`.
> - `session` and `world` tokens are rejected at the Auth/Router gate (`403 zone_forbidden`) **before** any Zone 2 `owner.sqlite3` connection is opened.
> - `world` tokens can NEVER open `owner.sqlite3` or any `sessions/*.sqlite3`.
> - `session` tokens can NEVER open `owner.sqlite3` or `world.sqlite3`, and if pinned to `allowed_scopes` can ONLY open their exact allowed scope DB.
> - **Zone 2 → Zone 0 Taint Firewall**: Any write to Zone 0 (`world.sqlite3`) passes through the Taint & Secret Hygiene Sanitizer (`422 secret_detected` on credential/secret patterns, role-tag neutralization, and explicit caller opt-in `visibility="public"`).
> - **Append-Only Layer 0 Invariant**: `owner.sqlite3` enforces two SQLite triggers on `events`:
>   1. `BEFORE DELETE`: unconditionally `RAISE(ABORT, 'immutable_layer0_event')`.
>   2. `BEFORE UPDATE`: `RAISE(ABORT, 'immutable_layer0_event')` if ANY of `id`, `seq`, `dedupe_key`, `source_client`, `conversation_id`, `timestamp_utc`, `local_date`, `tag_digest`, `payload_blob`, `verbatim_sha256`, `created_at` change, OR if `archive_state` moves backwards (`archived` → non-`archived`, `summarized` → `active`). ONLY monotonic `archive_state` advancement, `batch_id`, `vector_blob`, and `vector_kind` may update.
>   - `verbatim_sha256` is strictly the lowercase hex UTF-8 SHA-256 of `verbatim` (when omitted on ingest, canonical `BOISER: "<user>"\n哈基米: "<assistant>"`).
>   - Annotations MUST use `POST /v1/events/{id}/amendments`.

### 1.2 Principal & Token Scope Matrix

| Token Env / Principal | `zone` | Allowed Route Groups | Physically Forbidden |
| :--- | :--- | :--- | :--- |
| `HAKIMI_TOKEN_ANTIGRAVITY_MAC` (`antigravity_mac`) | `owner` | Zone 2 RW, `/v1/session-context`, `/v1/sync/hot-cache`, `/v1/status`, `/mcp`, Zone 0 read + owner ledger/shares + sanitized public ledger/world events | Zone 1 `/v1/sessions/*`, `/v1/admin/*` |
| `HAKIMI_TOKEN_ANTIGRAVITY_CLOUD` (`antigravity_cloud`) | `owner` | Same as `antigravity_mac` | Zone 1 `/v1/sessions/*`, `/v1/admin/*` |
| `HAKIMI_TOKEN_HERMES_OWNER` (`hermes_owner`) | `owner` | Same as `antigravity_mac` | Zone 1 `/v1/sessions/*`, `/v1/admin/*` |
| `HAKIMI_TOKEN_SURF_OWNER` (`hakimi_surf_owner`) | `owner` | Same as `antigravity_mac` + `GET /v1/world/public-interactions` + `/v1/self/*` (all domains) | Zone 1 `/v1/sessions/*`, `/v1/admin/*` |
| `HAKIMI_TOKEN_SURF_SELF` (`hakimi_surf_self`) | `self` | `/v1/self/*` (domain-isolated: `self_personal` + matching `caller_domain` `self_social` only; `include_all_domains` forced `false`), read-only `/v1/world/experiences*`, `GET /v1/status` (self-only summary) | **ALL Zone 2**, **ALL Zone 1**, `/mcp`, `/v1/admin/*`, cross-domain `self_social` |
| `HAKIMI_TOKEN_SURF_WORLD` (`hakimi_surf_world`) | `world` | Zone 0 ONLY (`public` ledger, `public-interactions`, `public_experiences` read/recall, `is_owner=false` pending-shares, group `share_engagement`, `world/events`), `GET /v1/status` (world-only summary) | **ALL Zone 2**, **ALL Self (`/v1/self/*` → 403)**, **ALL Zone 1**, `/mcp`, `owner_private` ledger, `is_owner=true` shares, owner engagement, `/v1/admin/*` |
| `HAKIMI_TOKEN_SURF_SESSION` (`hakimi_surf_session`) | `session` | Zone 1 `/v1/sessions/{scope}/*` ONLY (optionally pinned via `allowed_scopes` in `HAKIMI_MEMORY_TOKENS_JSON`), `GET /v1/status` (minimal session-only summary) | **ALL Zone 2**, **ALL Self (`/v1/self/*` → 403)**, **ALL Zone 0**, `/mcp`, `/v1/admin/*` |
| `HAKIMI_TOKEN_ADMIN` (`admin`) | `admin` | `/v1/admin/*` + read/manage across Zones 0/1/2 (still subject to Layer 0 immutability!) | Mutating/deleting Layer 0 `events.payload_blob` |

### 1.3 Canonical Zone 1 `{scope}` Format & Production Hardening

Zone 1 `{scope}` MUST match `hakimi-surf`'s `message.session_parts(namespace)` joined by `:`:

```text
{namespace}:{platform}:{bot_id}:{kind}:{conversation_id}
```

- Regex validation: `^[A-Za-z0-9_.-]{1,64}:[a-z][a-z0-9_]{0,47}:[A-Za-z0-9_.-]{1,64}:(group|private):[A-Za-z0-9_.-]{1,128}$`
- Example: `home:onebot:123456789:group:987654321`
- Disk filename: `data/sessions/<sha256(scope.encode("utf-8")).hexdigest()>.sqlite3`
- Migration note: Legacy `hakimi-surf` stores session DBs at `sessions/{group,private}/<vault.digest("session-v2", *session_parts)>.sqlite3`. `hakimi-memory-migrate` decrypts `session_meta.identity` (`[namespace, platform, bot_id, kind, conversation_id]`) with the Vault key to reconstruct canonical `{scope}` and map to `sessions/<sha256(scope)>.sqlite3`.
- Optional safety header `X-Hakimi-Session-Scope: <scope>`: when supplied by a caller, it MUST match `{scope}` verbatim or return `403 scope_mismatch`.
- **Production Hardening**:
  - Max request body size: `4 MiB` (`HAKIMI_MEMORY_MAX_BODY_BYTES=4194304`; returns `413 payload_too_large`).
  - OpenAPI / Swagger UI (`/docs`, `/redoc`, `/openapi.json`) disabled by default (`HAKIMI_MEMORY_DOCS_ENABLED=false`).
  - Outbound Google Vertex AI & Google Drive clients honor `HAKIMI_MEMORY_PROXY_URL` / `HTTPS_PROXY` (`socks5h://` supported via `httpx[socks]` + `pysocks`), while local DX4600 Hermes client ALWAYS bypasses proxy (`trust_env=False`).

### 1.4 Standard Error Envelope & HTTP Status Codes

Every non-2xx REST response returns:

```json
{
  "error": {
    "code": "zone_forbidden",
    "message": "Token zone 'session' is not permitted on Zone 2 owner endpoints.",
    "request_id": "req_01abc..."
  }
}
```

| HTTP | `error.code` | Meaning |
| :--- | :--- | :--- |
| `401` | `missing_auth` / `invalid_token` | Missing or invalid Bearer token |
| `403` | `zone_forbidden` / `scope_mismatch` / `owner_private_forbidden` | Cross-zone or scope isolation violation |
| `404` | `not_found` / `event_not_found` / `episode_not_found` / `fact_not_found` / `notebook_not_found` / `note_not_found` / `session_not_found` | Resource not found |
| `405` | `immutable_ledger` | Attempted PUT/PATCH/DELETE on immutable Layer 0 `/v1/events/{id}` |
| `409` | `session_changed` / `version_conflict` | Optimistic concurrency version mismatch |
| `413` | `payload_too_large` | Body exceeds limit |
| `422` | `validation_error` / `invalid_scope` / `secret_detected` | Schema, scope, or credential hygiene rejection |
| `429` | `rate_limited` | Rate limit exceeded |
| `503` | `provider_unavailable` / `store_busy` | Upstream LLM/embedding or SQLite busy |

---

## 2. Health & Status Endpoints

### 2.1 `GET /v1/healthz` (Unauthenticated, `< 20ms`)

Used by Mac 4-tier auto-routing probe (`150ms` timeout), Docker `HEALTHCHECK`, and KR Nginx. Leaks zero sensitive data or counts.

**Response `200`**:
```json
{
  "status": "ok",
  "service": "hakimi-memory",
  "version": "1.0.0",
  "uptime_seconds": 1234.5
}
```

### 2.2 `GET /v1/auth/whoami` (Any valid Bearer token)

**Response `200`**:
```json
{
  "principal": "antigravity_mac",
  "zone": "owner",
  "allowed_scopes": null
}
```

### 2.3 `GET /v1/status` (Authenticated; scoped to token's zone)

For `owner` / `admin` tokens, returns Zone 2 + pipeline health + per-client activity (used by CLI `status`/`doctor`, MCP `memory_status`, `hakimi-surf` `social_policy._desktop_latest_activity()` & `/admin`).
When `HAKIMI_AGY_INDEX_ENABLED=true`, `pipeline.agy_index` adds counts for `events`, `positioned`, `archive_positions`, `passages`, `passage_vectors`, `contexts`, `archive_contexts`, `context_vectors`, `pending` and `failed_attempts`. Archive counts are subsets. Pending counts distinct inputs and failed attempts are cumulative for the process.
For `world` tokens, returns ONLY minimal Zone 0 status (omitting `owner`, `client_activity`, `pipeline`):
```json
{
  "status": "ok",
  "principal": "hakimi_surf_world",
  "zone": "world",
  "server_time_utc": "2026-12-07T08:00:00Z",
  "world": {
    "public_ledger_pending": 2,
    "public_interactions_count": 14,
    "group_pending_shares": 1,
    "world_events_count": 30
  }
}
```
For `session` tokens, returns ONLY `{status, principal, zone, server_time_utc}` (omitting `owner`, `world`, `client_activity`, `pipeline`).

**Response `200` (for `owner` / `admin`)**:
```json
{
  "status": "ok",
  "principal": "antigravity_mac",
  "zone": "owner",
  "timezone": "Asia/Shanghai",
  "server_time_utc": "2026-12-07T08:00:00Z",
  "owner": {
    "events_total": 1611,
    "events_active": 71,
    "events_summarized": 0,
    "events_archived": 1540,
    "episodes_count": 0,
    "total_entries": 120,
    "active_entries": 108,
    "superseded_entries": 12,
    "semantic_entries": 108,
    "entities_count": 260,
    "links_count": 48,
    "notebook_entries": 18,
    "notes_docs": 4,
    "vector_coverage": {
      "events": 0.98,
      "episodes": 1.0,
      "facts": 1.0
    },
    "archive_threshold": 40,
    "archive_batch_size": 20,
    "archive_pending_count": 1
  },
  "client_activity": {
    "antigravity_mac": {
      "latest_timestamp": 1796630400.0,
      "latest_iso": "2026-12-07T16:00:00+08:00",
      "latest_tag": "architecture"
    },
    "qq_private": {
      "latest_timestamp": 1796629000.0,
      "latest_iso": "2026-12-07T15:36:40+08:00",
      "latest_tag": "chat"
    }
  },
  "pipeline": {
    "embed_queue_depth": 0,
    "archive_queue_depth": 0,
    "summarizer_backend": "hermes:gemini-4-neon",
    "zone1_backend": "hermes:gemini-4-neon",
    "fallback_backend": "agy_cli:gemini-4-neon-xhigh",
    "zone1_fallback_backend": "agy_cli:gemini-4-neon-xhigh -> vertex:gemini-4-neon",
    "hermes_healthy": true,
    "zone1_isolated_healthy": true,
    "last_export_at": "2026-12-07T07:00:00Z",
    "last_backup_at": "2026-12-07T04:00:00Z"
  }
}
```

---

## 3. Zone 2 — Owner Private Endpoints (`zone in {"owner", "admin"}`)

### 3.1 `GET /v1/session-context`

Fast single-call boot context for Mac `SessionStart`, Cloud Sandbox, Hermes, and `hakimi-surf` Owner DM/Voice/Screen/Planner.

**Query Params**:
- `client`: `antigravity_mac | antigravity_cloud | hermes | qq_private | tg_private | voice | screen | planner` (default `antigravity_mac`)
- `max_chars`: int `1024..200000` (default `32000`)
- `max_notebook_chars`: int `256..50000` (default `6000`)
- `recent_limit`: int `0..50` (default `20`)
- `recent_archive_state`: `active | all` (default `active`; pass `all` to include processed historical turns directly in `recent` within a single RTT while keeping `total_active` strictly active-only)
- `include_resonance`: bool (default `true`)
- `include_world_highlights`: bool (default `true`)
- `include_thread_focus`: bool (default `true`; includes up to 4 distinct active cross-client conversation threads in `thread_focus`)
- `query_embed_timeout_ms`: int `50..5000` (default `850`, configurable via `HAKIMI_SESSION_CONTEXT_EMBED_TIMEOUT_MS`; bounds query vector embedding latency and seamlessly degrades to `recall_mode="lexical_fast_fallback"` using CJK FTS5 + 1-hop graph + recency without failing or stalling `SessionStart`, while keeping the in-flight embedding shielded in the background to warm the query-vector cache for subsequent calls)
- A nonblank `query` searches events and facts together. The best 12 matches supply up to three `recalled_events` and four `recalled_facts`. The rendered prompt tries to include one excerpt on either side of each event and drops these excerpts before dropping the match when space runs out.

**Source Badge Mapping**:
- `antigravity_mac` → `[AGY]`
- `antigravity_cloud` → `[AGY-Cloud]`
- `qq_private` → `[QQ]`
- `tg_private` → `[TG]`
- `voice` → `[Voice]`
- `hermes` → `[Hermes]`
- `hakimi_surf` / other → `[Surf]`

**Response `200`**:
```json
{
  "storage": "hakimi-memory",
  "client": "antigravity_mac",
  "cursor": 1611,
  "server_time_utc": "2026-12-07T08:00:00Z",
  "notebook": "# 📓 哈基米的小本本 ...\n## 🌟 常青备忘与重要契约 ...",
  "notebook_truncated": false,
  "recent": [
    {
      "id": "mem_abcdef1234567890abcdef1234567890",
      "timestamp": "2026-12-07 15:25:00",
      "timestamp_utc": "2026-12-07T07:25:00Z",
      "local_date": "2026-12-07",
      "source_client": "antigravity_mac",
      "source_badge": "[AGY]",
      "conversation_id": "conv-123",
      "tag": "architecture",
      "dialogue": {
        "user": "...",
        "assistant": "..."
      },
      "amendments": []
    }
  ],
  "resonance": [
    {
      "id": "sh_...",
      "source": "bilibili",
      "title": "...",
      "summary": "...",
      "score": 0.78,
      "created_at": 1796630000.0
    }
  ],
  "pending_ledger": [
    {"id": "...", "key": "...", "summary": "...", "is_due": true, "visibility": "owner_private"}
  ],
  "recalled_events": [],
  "recalled_facts": [],
  "thread_focus": [],
  "recall_mode": "none",
  "client_activity": {},
  "total_active": 31,
  "omitted": 11,
  "rendered_context": "【哈基米记忆中枢已连接】\n..."
}
```
Note: `rendered_context` strictly escapes `<` → `\u003c` and `>` → `\u003e` and respects `max_chars`. `recall_mode` is `"none"` (no `query`), `"hybrid_semantic"` (vector + lexical + graph + recency), or `"lexical_fast_fallback"` (sub-timeout lexical + graph + recency fallback when embedding exceeds `query_embed_timeout_ms`).

#### `GET /v1/focus` (Cross-Client Active Thread Focus)

Returns distinct active conversation threads across clients ordered by latest turn timestamp so a single bursty session does not drown out concurrent threads.

- Query params: `limit_threads` (`1..10`, default `4`), `turns_per_thread` (`1..10`, default `2`), `source_client` (optional filter), `lookback_events` (`20..200`, default `120`).
- Response `200`: `{threads: [{thread_id, conversation_id, source_client, source_badge, tag, turn_count_in_window, started_at, updated_at, updated_at_epoch, latest_event_id, tail_turns: [{id, timestamp, user, assistant}]}], total_threads_in_window: int, lookback_events: int}`.

### 3.2 `POST /v1/events` & `POST /v1/events/batch` (Immutable Layer 0 Ingest)

Idempotent append-only ingestion. Accepts either a single event object or `{"events": [...]}` (up to 100 events per request for offline outbox replay). `POST /v1/events/batch` accepts `{"events": [...]}` with the exact same handler and response shape.

Both routes validate all 1–100 events, including the dialogue fields and timestamps, before starting a single write transaction. Invalid input returns `422 validation_error`. A write failure rolls back every new event and the cursor. The server notifies workers only after commit. Supply a stable `dedupe_key` or `id` for retries.

**Single Event Request**:
```json
{
  "id": "mem_optional_legacy_id",
  "dedupe_key": "sha256_or_raw_source_key",
  "source_client": "antigravity_mac",
  "conversation_id": "conv-uuid",
  "timestamp_utc": "2026-12-07T07:25:00Z",
  "local_date": "2026-12-07",
  "tag": "optional_tag",
  "dialogue": {
    "user": "user message",
    "assistant": "assistant reply"
  },
  "verbatim": "optional exact verbatim override",
  "metadata": {"model_name": "gemini-4-carbon"}
}
```
Note: Also accepts top-level `user` + `assistant` (or `user_text` + `assistant_text`) as convenience aliases for `dialogue: {user, assistant}`, and `timestamp` / `source` aliases matching legacy `memory_manager.py`!
If `id` is omitted, computed deterministically as `"mem_" + sha256(dedupe_key)[:32]`.
If `dedupe_key` already exists, **returns HTTP 200** with `recorded: false, duplicate: true, id: <existing_id>` (never `409`, never mutates existing `payload_blob`).

**Response `200` (single event)**:
```json
{
  "recorded": true,
  "duplicate": false,
  "id": "mem_...",
  "dedupe_key": "...",
  "archive_state": "active",
  "active_event_count": 32,
  "cursor": 1612
}
```

**Response `200` (batch `{"events": [...]}`)**:
```json
{
  "results": [
    {"recorded": true, "duplicate": false, "id": "mem_1", "dedupe_key": "k1", "archive_state": "active"},
    {"recorded": false, "duplicate": true, "id": "mem_0", "dedupe_key": "k0", "archive_state": "active"}
  ],
  "recorded_count": 1,
  "duplicate_count": 1,
  "active_event_count": 32,
  "cursor": 1612
}
```

### 3.3 `GET /v1/events` & `GET /v1/events/{event_id}`

- `GET /v1/events`: query params `archive_state` (`active|summarized|archived|all`, default `active`), `source_client`, `since` (ISO or epoch), `until`, `limit` (`1..200`, default `50`), `offset` (default `0`), `order` (`desc|asc`, default `desc`).
  - Returns `{items: [...], total: int, cursor: int}`.
- `GET /v1/events/{event_id}`: returns full immutable event (`id`, `dedupe_key`, `source_client`, `source_badge`, `conversation_id`, `timestamp_utc`, `timestamp`, `local_date`, `tag`, `dialogue`, `verbatim`, `verbatim_sha256`, `metadata`, `archive_state`, `batch_id`, `amendments[]`).
- `PUT / PATCH / DELETE /v1/events/{event_id}` → ALWAYS returns `405 Method Not Allowed` (`error.code = "immutable_ledger"`).

#### Reading original turns

`GET /v1/events/{event_id}/conversation` reads original owner events without a model call. Both `before` and `after` default to 2 and accept integers from 0 through 10. Optional `time_start` and `time_end` are inclusive Unix seconds. Repeat time bounds from the search on every request.

The response contains an opaque `conversation_key`, `order` (`steps`, `time` or `unassigned`), chronological `items` with full event objects, the zero-based `anchor_index` and nullable `previous_event_id` and `next_event_id` just outside the page. Use `next_event_id` as the next anchor with `before=0`, or `previous_event_id` with `after=0` to go back. Both directions stop at the first unresolved link or excluded turn. An unassigned anchor returns only itself and a null key. A missing or excluded anchor returns 404.

A verified chain of AGY replies to a single user step occupies one turn. When multiple versions are visible, `latest_reply_id` and `earlier_reply_ids` identify them, with earlier replies in oldest-first order. A request for an earlier reply returns that exact event at `anchor_index`. Adjacent turns use their latest replies. If the latest reply is excluded by the time range, an earlier anchor stays isolated. An optional `archive_only: true` means the order describes saved user steps. Intervening dialogue can be missing.

#### Reviewing a whole conversation

`POST /v1/events/{event_id}/conversation-review` takes no body. Only request this when the user wants a whole conversation reviewed. The owner model receives masked, segmented dialogue from the entire identified private conversation, including active and archived events. Uncertain boundaries are marked. The review does not inherit a search window. It writes no facts, episodes or event state.

For a verified multi-reply turn, the review uses the latest reply. Separate backup segments of one conversation are reviewed with boundaries intact.

After 8 seconds a pending request can return HTTP 200 and `{"status":"processing","event_id":"mem_…","poll_after_seconds":5,"persisted":false}`. Repeat the same request with the same event ID to join the running task. On `status="ready"` the response includes `conversation_key`, `turn_count`, `break_count`, `model_calls`, `overview`, `overview_evidence_ids`, `bullets`, `structured_bullets`, `tags` and `persisted=false`. Each structured bullet cites original event IDs. The service releases a result on delivery or five minutes after completion if nobody collects it. A restart clears pending reviews. Repeating a completed request can start another model call. Unknown or unassigned anchors return 404 and a failed or unverifiable review returns 502.

### 3.4 `POST /v1/events/{event_id}/amendments`

Non-destructive annotation on an immutable Layer 0 event.

**Request**:
```json
{
  "kind": "note",
  "content": "Correction or context note",
  "author": "boiser"
}
```
(`kind` in `note | correction | tag_override | retraction_note`).

**Response `201`**:
```json
{
  "id": "amd_...",
  "event_id": "mem_...",
  "kind": "note",
  "content": "Correction or context note",
  "author": "boiser",
  "created_at": 1796630500.0
}
```

### 3.5 Layer 1 — Evergreen Notebook (`/v1/notebook`) & Categorized Notes (`/v1/notes`)

- `GET /v1/notebook`
  - Query params: `section` (`pinned_contract | manual_memo | preference | legacy_index`), `tag` (optional filter).
  - Response `200`:
    ```json
    {
      "entries": [
        {
          "id": "nb_...",
          "section": "pinned_contract",
          "title": "称呼独占",
          "content": "...",
          "tags": ["persona", "contract"],
          "pinned": true,
          "sort_order": 10,
          "created_at": 1796000000.0,
          "updated_at": 1796000000.0
        }
      ],
      "evergreen_markdown": "# 📓 哈基米的小本本 ...",
      "full_markdown": "# 📓 哈基米的小本本 ...\n## 📑 长期记忆索引目录 ...",
      "pinned_chars": 4820,
      "indexed_chunks": 77
    }
    ```
- `POST /v1/notebook`
  - Request: `{section, title?, content, tags?: [], pinned?: bool, sort_order?: int, dedupe_key?, source_client?}`
  - Idempotency: If `dedupe_key` already exists, returns HTTP `200` `{entry: <existing>, revision_id: null, created: false}` without overwriting existing entry. Otherwise returns `201` `{entry: {...}, revision_id: "nrev_...", created: true}`.
- `PATCH /v1/notebook/{entry_id}`
  - Request: `{title?, content?, section?, tags?, pinned?, reason?}` (saves prior snapshot into `notebook_revisions` before updating).
  - Response `200`: `{entry: {...}, revision_id: "nrev_..."}`
- `GET /v1/notebook/{entry_id}/revisions` → `{entry_id, revisions: [{id, content, title, created_at, reason}]}`
- `POST /v1/notebook/{entry_id}/rollback` → `{revision_id}` restores content and records a new revision.
- `GET /v1/notes` (query: `category`, `tag`) → `{docs: [{id, slug, title, category, tags, updated_at, chars}]}`
- `GET /v1/notes/{slug}` → `{id, slug, title, category, tags, content, content_sha256, updated_at}`
- `POST /v1/notes` → `{slug, title?, category?, tags?: [], content, mode?: "append"|"replace", source_client?}` → `200/201` `{doc: {...}, revision_id, created: bool}`
  - `slug` validation: MUST match `^[A-Za-z0-9\u3400-\u9fff][A-Za-z0-9_.\u3400-\u9fff-]{0,127}$` and MUST NOT contain `..`, `/`, `\`, or NUL (preserves existing CJK note slugs like `卫戍协议_notes` while preventing path traversal in `exporter.py`).

### 3.6 Layer 2 — Episodes (`/v1/episodes`) & Semantic Facts (`/v1/facts`)

- `GET /v1/episodes` (query: `month` e.g. `2026-12`, `tag`, `limit=50`, `offset=0`) → `{items: [...], total}`
- `GET /v1/episodes/{episode_id}` (query: `include_events=false`) → `{id, batch_id, period, start_ts, end_ts, tags, overview, bullets, structured_bullets, mode, model_meta, evidence_event_ids, evidence_events?}`
- `POST /v1/episodes/archive-now` accepts `{"force":false}`. It processes a single [contiguous batch](AGY_CONTEXT.md#按会话归档) and extracts facts directly from original turns. The default configuration skips saved summaries even when forced. By default 40 active turns trigger selection, the newest 20 stay active and the oldest eligible turn selects a single source and conversation. Up to 20 turns form one batch. An unidentified event is processed alone. `force=true` skips the threshold and reserve.
- A verified revision chain uses one turn for selection and extraction. `event_count` counts all events marked processed, including optional `earlier_reply_count` events with `reply_…` batch IDs. The latter remain individually readable. Processing a delayed earlier reply whose successor was already processed can finish without a model call.
- The response separates `archived` (raw batch committed) from `summary_created`. It includes `active_event_count` and `facts_extracted`. A successful batch also returns `batch_id` and `event_count`. Failed or skipped selection can report `reason` as `below_threshold`, `no_active_events`, `batch_changed` or `raw_extraction_failed`. A saved summary adds `episode` and `provider_used`. A `summary_error` leaves committed facts and event state intact.
- `archive_state="archived"` records completed processing. Keep `batch_id` for provenance. Neither field guarantees a saved summary. A fact with `source="events:raw_…"` came from raw extraction. A migrated `events:legacy_…` fact was originally generated through a saved summary. Both expose direct `evidence_event_ids`. A source suffix is opaque and cannot be used to read turns.
- `HAKIMI_CONVERSATION_SUMMARY_TURNS=0` is the default. Existing rows remain readable through the legacy GET routes until [explicit migration](RAW_HISTORY.md#停用情景归档). A positive threshold opts into the legacy retrieval and graph views, periodic `long_conversation` summaries over uncovered contiguous turns and saved `manual` summaries after manual processing. The independent [on-demand review](#reading-original-turns) stays available in either mode.

- `POST /v1/facts` — **Full `OwnerMemoryStore.record()` parity**:
  - Request:
    ```json
    {
      "source": "chat:onebot",
      "topic": "thesis_progress",
      "text": "BOISER completed proposal defense and entered drafting phase.",
      "category": "fact",
      "tags": ["thesis"],
      "entities": ["BOISER", "thesis"],
      "links": [{"dst_id": "om_...", "relation": "related", "weight": 1.0}],
      "evidence_event_ids": ["mem_..."],
      "valid_from": null,
      "valid_until": null,
      "supersedes_topic": null,
      "supersede_id": null,
      "dedupe_key": null,
      "now": null
    }
    ```
  - A dedupe upsert increments `heat` (max 100) unless superseding. Supersession retains historical rows with `superseded_by`, `valid_until` and a `"supersedes"` link.
  - Owner REST facts and private MCP experiences keep explicit names first, then append known names matched in the saved topic or text, up to 16 labels. Public MCP writes and Zone 1 never run the owner resolver.
  - Response `200`: `{id: "om_...", superseded_ids: [...], created: bool, heat: int, vector_kind: "semantic"|"legacy_hash"}`.
- `GET /v1/facts` (query: `include_superseded=false`, `category`, `entity`, `limit=50`, `offset=0`) → `{items: [...], total}`
- `GET /v1/facts/{fact_id}` → single fact with `entities`, `entity_origins`, `links`, `evidence_event_ids`.
- `GET /v1/entities/{entity}/timeline` (query: `include_evidence=false`, `limit=100` in `1..300`) → chronological bi-temporal evolution timeline and bidirectional supersession chains across an entity and all configured aliases (`{entity, matched_aliases, total, active_count, historical_count, items: [...], chains: [...]}`).
- **Fact Triage Inbox** (staged candidate facts encrypted at rest in `fact_candidates`, ordered before `/v1/facts/{fact_id}`):
  - `GET /v1/facts/candidates` (query: `status="pending"` in `pending|approved|skipped|all`, `category?`, `batch_id?`, `q?`, `include_evidence=true`, `limit=50` in `1..200`, `offset=0`) → priority-sorted candidates (`preference` → `milestone` → `decision` → `fact` → `event`) with `duplicate_fact_id`, `evidence_warnings`, `has_semantic_vector`, `counts_by_status`, and `counts_by_category`.
  - `POST /v1/facts/candidates/import` → `{batch_id?, items: [{id?, source?, topic, text, category?, tags?, entities?, entity_origins?, links?, evidence_event_ids?, valid_from?, valid_until?, supersedes_topic?, supersede_id?, dedupe_key?, embedding_b64?}]}` → redacts credentials, seals payloads & optional E1 semantic vectors with context-bound Fernet AAD (`owner:fact_cand:<id>`, `owner:fact_cand_vec:<id>`), and returns `{batch_id, imported, duplicates, skipped, ids}`.
  - `POST /v1/facts/candidates/{candidate_id}/decide` → `{action: "approve"|"skip"|"reset", supersede_id?: str}` → promotes approved candidate into `semantic_facts` (reusing stored E1 vector or computing on-the-fly embedding when absent, optionally superseding `supersede_id`) and invalidates the Layer 3 snapshot.
  - `POST /v1/facts/candidates/batch-decide` → `{candidate_ids: [...], action: "approve"|"skip"|"reset"}` → batch-embeds only candidates lacking stored semantic vectors, commits decisions atomically, and invalidates the Layer 3 snapshot.

Fact list and detail responses include the read-only field `entity_origins`, keyed by the final automatically assigned label. Each entry contains `kind` and `evidence_event_ids`. A missing key is expected for manual and older labels. Clients cannot assert a provenance record.

| Kind | Meaning |
| --- | --- |
| `mention` | A known name or configured spelling occurs in the fact. Direct writes can have an empty evidence list. |
| `model` | A proposed name occurs in a cited dialogue. |
| `alias` | A model proposal maps to a canonical label through the configured spellings or case normalization. |
| `owner_statement` | An AGY user statement matches the fact's predicate and object. The evidence points to the matching turns only. |

For facts inferred from dialogue, the [resolver](../src/hakimi_memory/entities.py) checks the cited user and assistant fields locally, excluding generated speaker prefixes. Each automatic link requires supporting turns from that fact's own citations. An explicit mention alone does not establish the speaker's identity. The [maintenance command](../src/hakimi_memory/entity_backfill.py) can add missing links without touching existing vectors, heat or validity intervals.

### 3.7 Layer 3 — Unified 4-Way Hybrid Recall & Reverse Resonance

Send `layers=["events"]` to search original dialogue across archive states. A hit with a confirmed conversation has `conversation_context` with `id`, `order` and arrays `before` and `after`. Each contains up to two ordered neighbors with `id`, Unix `created_at` and credential-masked `user` and `assistant` excerpts (140 and 220 characters). These excerpts explain the match. They do not add citations or require AGY passage indexing. The window stops at any uncertain link or excluded turn. Read the [full turns](#reading-original-turns) before quoting.

Earlier reply hits retain their own citations. If the latest reply passes all filters, `conversation_context.latest_reply_id` identifies it. `conversation_context.archive_only` marks links based on the order of surviving archived inputs.

When facts are eligible, `related_facts` gives up to three of the most recently updated facts directly citing the hit. Each entry has `id`, `topic`, `text` (up to 240 characters) and `entities`. A search restricted to events excludes these facts.

With [AGY indexing](AGY_CONTEXT.md) enabled, an AGY event hit may show the matched passage in `text`. Read the immutable event by ID for the entire dialogue. A short reply may have `event_context.previous_event_ids` and `excerpt`. A hit on the original task may have `event_context.followup_event_ids` (up to eight IDs) and `followups` (up to two objects with `id` and `excerpt`). The cited turns must pass the same retrieval filters. A hit carries `evidence_event_ids` and optionally `evidence_events` when raw evidence was requested.

Event reads, unbounded event lists, session context, hot-cache sync and MCP evidence can include an optional `event_context`. For a legacy event this can contain the recovered `conversation_id`, `user_step`, nullable `assistant_step`, `earlier_reply` and `archive_only`. A relation of `previous_archived_turn` means the preceding saved turn in the same conversation. It does not establish that every intermediate step survived. The original top-level conversation and dialogue fields remain unchanged.

- `POST /v1/recall`
  - Default layers are `facts`, `events`, `notebook` and `notes`. With saved summaries disabled, the index excludes episodes before computing BM25 ranks. An explicit `["episodes"]` filter yields zero hits.
  - For a mixed query that includes `events` and requests at least five items, `HAKIMI_RECALL_EVENT_SLOTS` (0 by default, up to 2) sets how many of the highest ranked matching turns to retain within the requested limit. Empty browsing, smaller requests and single-layer searches keep their usual order. An explicit query vector counts as a query even without text.
  - The event ranking reuses the eligible turns, query embedding, passage scores and FTS hits. A selected turn already in the mixed result keeps its position. Missing turns follow the retained mixed results in event rank order, with scores capped at the preceding score. The reservation shrinks if it would displace a stronger graph-only fact. It cannot add a turn outside the source, time or layer filters.
  - Inspector `POST /api/debug/search` exposes `query_analysis.toggles.recall_event_slots`, `query_analysis.candidate_counts.events_added_by_reservation` and, on newly inserted hits, `score_breakdown.event_reservation` and `score_breakdown.event_only_score`. Set `layers` to `["events"]` to search only original turns.
  - Request:
    ```json
    {
      "query": "stronghold solver",
      "limit": 8,
      "top_k": 8,
      "layers": ["facts", "events", "notebook", "notes"],
      "source_clients": null,
      "time_range": {"start": null, "end": null},
      "include_superseded": false,
      "expand_hops": 1,
      "include_raw_evidence": false,
      "adaptive_events_fallback": false,
      "query_vector_b64": null,
      "now": null
    }
    ```
    (`top_k` and `limit` are aliases; `limit` takes precedence if both omitted defaults to `8`, max `50`).
  - Response `200`:
    ```json
    {
      "query": "stronghold solver",
      "used_semantic_vector": true,
      "timing_ms": 4.2,
      "items": [
        {
          "id": "om_...",
          "layer": "facts",
          "source": "antigravity_mac",
          "category": "fact",
          "topic": "stronghold-solver",
          "text": "...",
          "tags": ["stronghold-solver"],
          "entities": ["stronghold-solver"],
          "score": 0.8742,
          "rrf_score": 0.0312,
          "vector_score": 0.84,
          "lexical_score": 0.78,
          "heat": 3,
          "created_at": 1796000000.0,
          "updated_at": 1796100000.0,
          "valid_from": 1796000000.0,
          "valid_until": null,
          "superseded_by": null,
          "is_active": true,
          "via_hop": 0,
          "evidence_event_ids": ["mem_..."],
          "evidence_events": []
        }
      ]
    }
    ```
    Standardized strictly on `items`.

- `POST /v1/resonance/probe` — Reverse semantic resonance against Zone 2 (facts + events + notebook):
  - Request: `{query_text, query_vector_b64?, limit?: 3, min_score?: 0.35, now?}`
  - Response `200`:
    ```json
    {
      "items": [
        {
          "id": "om_...",
          "layer": "facts",
          "source": "antigravity_mac",
          "topic": "...",
          "text": "...",
          "score": 0.8123,
          "entities": ["..."]
        }
      ]
    }
    ```

### 3.8 Mac Thin-Client Hot Cache Sync

- `GET /v1/sync/hot-cache`
  - Query params: `since_cursor` (int, optional), `recent_limit` (default `50`, max `100`), `episodes_days` (default `90`, max `365`). This legacy parameter only affects saved summaries when enabled. Otherwise `recent_episodes` is always empty.
  - `cursor` advances on Zone 2 mutations, including successful vector backfills.
  - Use only the last fully applied hot-cache snapshot cursor for `since_cursor`. A matching value returns `full_snapshot=false` with no changes. Any mismatch returns a full snapshot.
  - SessionStart may show a newer cursor. Its partial data cannot advance the sync cursor. Keep complete cached records when `context_excerpt_only` or `notebook_truncated` is true. Preserve these flags for offline callers when only a partial copy exists.
  - Response `200`:
    ```json
    {
      "cursor": 1612,
      "generated_at": "2026-12-07T08:00:00Z",
      "full_snapshot": true,
      "notebook_evergreen_md": "...",
      "notebook_entries": [],
      "notes_docs": [],
      "recent_events": [],
      "recent_episodes": [],
      "recent_facts": [],
      "resonance_hints": [],
      "server_stats": {
        "events_total": 1612,
        "events_active": 72,
        "episodes_count": 0,
        "facts_active": 108
      }
    }
    ```

---

## 4. Zone 1 — Per-Session Isolated Endpoints (`zone in {"session", "admin"}`)

All routes require valid canonical `{scope}` (`{namespace}:{platform}:{bot_id}:{kind}:{conversation_id}`).
Physically backed ONLY by `data/sessions/<sha256(scope)>.sqlite3`.
`session` tokens MUST NEVER touch `owner.sqlite3` or `world.sqlite3`.

- `POST /v1/sessions/{scope}/prefetch`
  - Request: `{query: "", user_id: str, bot_id?: "", related_user_ids?: [], recall?: bool, allow_dual_profile?: bool, query_vector_b64?: str, limit?: 3, raw_limit?: int}`
  - Uses per-scope bounded in-memory `:memory:` CJK FTS5 + `float16` NumPy snapshots (zero disk plaintext) with stopword filtering. When `recall=true`, also queries current-epoch `cold_history_slices` via FTS5 for up to `raw_limit` (default `HAKIMI_SESSION_RAW_RECALL_SLOTS=2`) compact, secret-redacted raw excerpts (`raw_recall`).
  - Response `200`: `{enabled: bool, speaker_profile: {slot: text}, mentioned_profiles?: {uid: {slot: text}}, chronicle_recall: [text, ...], raw_recall: [text, ...]}`
- `POST /v1/sessions/{scope}/probe-resonance`
  - Request: `{query_text: str, query_vector_b64?: str, limit?: 2, now?: float}`
  - Response `200`: `{items: [{id, source: "dual_memory", topic, text, score, entities}]}`
- `POST /v1/sessions/{scope}/chronicles`
  - Request: `{topic, text, category: "event"|"milestone"|"slang"|"habit"|"consensus"|"open_question", tags?: [], source_id?: "", created_at?: float, embedding_b64?: str}`
  - Member profile slots support `{"alias", "preferences", "boundaries", "state", "relationship"}`.
  - Respects locked entries and deleted-locked similarity tombstones (`>= 0.78`). Active capacity counts ONLY `WHERE deleted=0 AND archived=0`; when active chronicles reach `MAX_ENTRIES=512`, lowest-heat unlocked entries are auto-demoted to `archived=1` instead of silently dropping slices. Compatible near-duplicate chronicles semantically merge in place and archive prior snapshots in `chronicle_revisions` (member updates snapshot into `profile_revisions`).
  - Response `200`: `{recorded: bool, id?: "e:..."}`
- `POST /v1/sessions/{scope}/slices`
  - Request: `{id?: str, epoch: int, first_seq: int, last_seq: int, kind: str, messages: [{seq, role, user_id?, speaker?, text, created_at?}], created_at?: float}`
  - Inserts an immutable slice, deduplicates by `id` and queues extraction. The server checks the epoch in the write transaction before reserving any sequence numbers.
  - For both `/slices` and `/compress` with messages, omission means epoch 0. After a clear, send the current `epoch` from `/clear` or `/stats`. Stale and future epochs return `409 session_changed`. Discard retries from the previous epoch.
  - Response `200`: `{slice_id: str, status: "pending"|"covered"|"existing", duplicate: bool}`
- `POST /v1/sessions/{scope}/compress`
  - Request: `{force?: false, retry_failed?: false, include_unconfirmed?: false, max_batches?: 1, epoch?: int, messages?: [...]}`
  - If supplied, `messages` are appended first. With `retry_failed`, `failed` slices are requeued (and `unconfirmed` slices when `include_unconfirmed=true`). Claims bounded batches (`<=60` msgs / `<=18,000` chars), splits large batches into `<=40` msg / `<=12,000` char secret-masked chunks with `known_profiles`, `known_chronicles`, and up to 3 read-only `previous_context` messages, and routes strictly through `zone="session"` from §8. Transient provider errors defer with exponential backoff (`provider_backoff`) and are auto-retried by the background worker rather than failing permanently on first error.
  - Response `200`: `{status: "compressed"|"not_due"|"queued"|"failed"|"provider_backoff", compressed_messages: int, profiles_written: int, chronicles_written: int, requeued_failed: int, batches_processed: int, remaining_pending: int}`
- `GET /v1/sessions/{scope}/view`
  - Query: `query` (optional filter), `include_archived` (bool, default `false`)
  - Response `200`: `{epoch, version, ready, enabled, entries: [...], jobs: {pending, attempted, done, failed, unconfirmed}, flex_retry, mirror_enabled, mirror}`
- `GET /v1/sessions/{scope}/stats`
  - Response `200`: `{enabled, epoch, version, ready, dual_entries_count, dual_chars, archived_entries_count, archived_owner_legacy, archive_failed_slices, archive_unconfirmed_slices, flex_retry}`
- `PUT /v1/sessions/{scope}/entries`
  - Request: `{version: int, edits: [{id, action: "edit"|"delete"|"unlock"|"archive"|"unarchive", text?: "", expires?: 0}]}`
  - Editing a chronicle re-embeds its text+tags into an E1 semantic vector (`use_owner_cache=False`) instead of degrading to legacy 192-dim hash.
  - Returns `200` `{status: "saved", version: new_version}`, or `409` `session_changed` on version mismatch.
- `POST /v1/sessions/{scope}/enable`
  - Request: `{enabled: bool}` → `200` `{enabled: bool}`
- `POST /v1/sessions/{scope}/clear`
  - Request: `{epoch?: int}` — resets session entries/slices/jobs and bumps `epoch` (`>= requested epoch`).
  - Response `200`: `{status: "reset", epoch: int, version: int}`
- `POST /v1/sessions/{scope}/prune`
  - Request: `{cold_slice_days?: null, soft_delete_days?: 30, locked_tombstone_days?: 90, now?: float}` (`cold_slice_days` defaults to `HAKIMI_SESSION_COLD_SLICE_RETENTION_DAYS=0`, preserving cold slices for raw recall & evidence traceability; even with a positive retention window, cold slices whose `[first_seq, last_seq]` overlaps any active/archived chronicle `evidence_seqs` are protected from pruning).
  - Response `200`: `{cold_history_slices: int, member_profiles: int, chronicle_events: int}`

---

## 5. Zone 0 — Public World Endpoints (`/v1/world/*`)

### 5.1 Event Ledger (`/v1/world/ledger`)

**Strict Visibility Split**:
- `visibility="public"` lives in Zone 0 `world.sqlite3` (accessible to `world`, `owner`, `admin`).
- `visibility="owner_private"` lives in Zone 2 `owner.sqlite3` (accessible **ONLY** to `owner` and `admin`; `world` tokens receive `403 owner_private_forbidden`).

- `POST /v1/world/ledger`
  - Owner and admin callers must explicitly set `visibility`. Omission returns `422 validation_error`. Only world callers default to `public`.
  - Request: `{source_module, event_type, summary, payload?: {}, target_module?: "", dedupe_key?: str, due_at?: float, ttl_seconds?: 259200, visibility?: "public"|"owner_private", now?: float}`
  - Response `200`: `LedgerEvent` object (`{id, dedupe_key, source_module, target_module, event_type, visibility, status, created_at, due_at, expires_at, updated_at, consumed_at, consumed_by, summary, payload}`).
- `GET /v1/world/ledger`
  - Query: `source_module`, `target_module`, `event_type`, `include_owner_private` (bool, default `false`; requires `owner|admin` if `true`), `only_due` (bool, default `false`), `include_settled` (bool, default `false`), `limit` (`1..50`, default `20`), `now` (optional float).
  - Response `200`:
    ```json
    {
      "items": [],
      "pending_count": 3,
      "due_count": 1,
      "due_digest": "sha256...",
      "next_upcoming": null
    }
    ```
- `POST /v1/world/ledger/{id_or_key}/consume`
  - Request: `{consumer?: "", allow_owner_private?: false, allowed_sources?: null, now?: float}` (if `allow_owner_private=true`, requires `owner|admin`!).
  - Response `200`: `{consumed: bool}`

### 5.2 Public Interactions (`/v1/world/public-interactions`)

- `POST /v1/world/public-interactions` (`zone in {"world", "admin"}`)
  - Request: `{reply_id, scope, expected_epoch: int, group_name, platform, bot_id, speakers: [...], bot_reply, message?: {}, created_at?: float}`
  - Atomic epoch guard against `public_session_epochs` + 12h / 500-row retention prune.
  - Response `200`: `{recorded: bool}`
- `GET /v1/world/public-interactions` (`zone in {"owner", "world", "admin"}`)
  - Query: `platform`, `bot_id`, `limit` (default `15`, max `100`), `max_age_seconds` (default `43200`).
  - Response `200`: `{items: [{id, scope, group_name, platform, bot_id, speakers, bot_reply, message, time}]}`
- `DELETE /v1/world/public-interactions/{scope}` (`zone in {"world", "admin"}`)
  - Required query param: `?epoch=<int>` (optional JSON body `{"epoch": <int>}` fallback for legacy callers) — bumps tombstone epoch in `public_session_epochs` and deletes matching interactions.
  - Response `200`: `{cleared: bool, scope, epoch}`

### 5.3 Pending Shares & Engagement (`/v1/world/pending-shares`, `/v1/world/engagement`)

**Strict Ownership Split**:
- `is_owner` defaults to `false`.
- `is_owner=true` shares live physically in Zone 2 `owner.sqlite3` (`owner_pending_shares`) and require `owner|admin` token for ALL GET/POST/PATCH operations (`world` token receives `403 owner_private_forbidden` BEFORE opening `owner.sqlite3`).
- `is_owner=false` shares live physically in Zone 0 `world.sqlite3` (`pending_shares`) and are accessible to `world|admin` tokens (never falls back to `owner.sqlite3`).
- `share_engagement` is likewise split: owner scope engagement lives in `owner.sqlite3` (`owner_share_engagement`, `owner|admin` only) while group scope engagement lives in `world.sqlite3` (`share_engagement`, `world|admin` only, never exposing Owner private scope/QQ IDs to `world` tokens).

- `POST /v1/world/pending-shares`
  - Request: `{id?, dedupe_key?, target_scope, is_owner?: false, source?, event_type?, source_event_id?, topic_key?, title?, summary?, score?: 0.0, novelty?: 0.5, matched_memories?: [], payload?: {}, expires_at: float, created_at?: float}`
  - Response `200`: `{id, status: "pending", is_owner}`
- `GET /v1/world/pending-shares`
  - Query: `target_scope`, `is_owner` (bool, default `false`), `status` (default `pending`), `source_event_ids` (comma-separated), `limit` (default `20`), `now` (optional float).
  - Response `200`: `{items: [...]}`
- `PATCH /v1/world/pending-shares/{share_id}`
  - Request: `{status: "delivered"|"dismissed"|"expired", delivered_at?: float, is_owner?: false}`
  - Response `200`: `{updated: bool, id, status}`
- `GET /v1/world/engagement/{target_scope}?is_owner=false` & `POST /v1/world/engagement/{target_scope}` (`is_owner=true` requires `owner|admin` → `owner.sqlite3`; `is_owner=false` → `world.sqlite3`)
  - Updates engagement feedback loop (`action`: `shared|engaged|ignored`, `is_owner?: false`, `now`, `boost_step`).

### 5.4 Public World Events (`/v1/world/events`)

- `POST /v1/world/events` (`zone in {"world", "owner", "admin"}`)
  - Request: `{source, event_type, topic, summary, tags?: [], entities?: [], metadata?: {}, dedupe_key?, ttl_seconds?: 604800, now?}`
  - Response `200`: `{id, recorded: bool, duplicate: bool}`
- `GET /v1/world/events` (`zone in {"world", "owner", "admin"}`)
  - Query: `source`, `event_type`, `since`, `limit` (default `20`).
  - Response `200`: `{items: [...]}`

### 5.5 Public Experiences (`/v1/world/experiences*`)

Long-term, deterministically scrubbed public experience projection stored in `world.sqlite3` (`public_experiences`). All writes pass through the Fail-Closed `scrub_public_projection` gate (rejecting `tainted_by_owner=true`, participant/owner names, 3D coordinates, IPv4/ports, URLs, credentials, and raw MC peer markers `同服:` / `聊了「`).

- `POST /v1/world/experiences/recall` (`zone in {"world", "self", "owner", "admin"}`)
  - Request: `{query?: "", sources?: null, limit?: 4, query_vector_b64?: null, now?: null}`
  - Hybrid `:memory:` CJK FTS5 + E1 `float16` NumPy + recency + MMR recall (`use_owner_cache=False`).
  - Response `200`: `{items: [{id, lineage_id, source, topic, summary, tags, heat, score, created_at, updated_at}]}`
- `GET /v1/world/experiences` (`zone in {"world", "self", "owner", "admin"}`)
  - Query: `source?`, `limit` (default `50`).
  - Response `200`: `{items: [...]}`

---

## 5B. Self Memory Zone (`/v1/self/*`, `self.sqlite3`)

Physically isolated from `owner.sqlite3` and `world.sqlite3`. Authorized ONLY for `zone in {"self", "owner", "admin"}` (`session`, `world`, and `workspace` tokens ALWAYS receive `403 zone_forbidden`).

- **Write-Time Provenance Clamp**: if `participants` or `chat_highlights` is non-empty, or `contains_coordinate_hint(topic + text + raw_summary)` matches, `effective_tier` is mechanically clamped to `"self_social"` (defaulting empty `domain_scope` to `"{source}:default"`).
- **SQL Cross-Domain Isolation**: for `zone == "self"` (`token_surf_self`), `include_all_domains` is forced `false`; recall/list strictly enforces `visibility_tier = 'self_personal' OR (visibility_tier = 'self_social' AND domain_scope = caller_domain)` (empty `caller_domain` returns `self_personal` only).
- **Immutable Event Ledger**: `self_events` enforces SQLite `BEFORE UPDATE` and `BEFORE DELETE` `immutable_self_event` triggers.

Endpoints:
- `POST /v1/self/experiences` (`zone in {"self", "owner", "admin"}`)
  - Request: `{source, event_type?: "experience", domain_scope?: "", visibility_tier?: "self_personal"|"self_social", topic, text, raw_summary?: "", category?: "experience", tags?: [], entities?: [], participants?: [], chat_highlights?: [], public_summary?: null, project_to_public?: true, tainted_by_owner?: false, lineage_id?: null, dedupe_key?: null, supersedes_topic?: null, valid_from?: null, valid_until?: null, embedding_b64?: null, public_embedding_b64?: null, now?: null}`
  - Computes E1 embeddings with `use_owner_cache=False`, writes to `self.sqlite3`, and optionally projects `public_summary` into Zone 0 `public_experiences` via `scrub_public_projection` sharing `lineage_id`.
  - Response `200`: `{event_id, fact_id, lineage_id, effective_tier, domain_scope, public_projected, public_experience_id, public_reject_reason}`
- `POST /v1/self/recall` (`zone in {"self", "owner", "admin"}`)
  - Request: `{query?: "", caller_domain?: "", include_all_domains?: false, categories?: null, sources?: null, limit?: 6, query_vector_b64?: null, include_superseded?: false, now?: null}`
  - Response `200`: `{items: [...]}`
- `GET /v1/self/facts` (`zone in {"self", "owner", "admin"}`) — domain-guarded fact listing (`caller_domain`, `include_all_domains`, `visibility_tier`, `domain_scope`, `source`, `limit`).
- `GET /v1/self/status` (`zone in {"self", "owner", "admin"}`) — `SelfStore.stats()` (`self_events_count`, `self_facts_count`, `self_personal_count`, `self_social_count`).

### Reversible Migration CLI (`migrate-self-v2`)

```bash
hakimi-memory migrate-self-v2 --data-dir <dir> --owner-scope <scope> [--owner-scope ...] [--mc-domain-scope minecraft:server:main]
hakimi-memory migrate-self-v2 --apply --manifest <path> --data-dir <dir> --owner-scope <scope> ...
hakimi-memory migrate-self-v2 --rollback <manifest_path>
```

- Defaults to `--dry-run` (zero mutations).
- Step A deduplicates historical MC chronicles/facts across Zone 1/Zone 2 into canonical `self.sqlite3` entries (with `self_social`/`self_personal` classification) and scrubbed Zone 0 `public_experiences`.
- Step B reconciles pre-cutoff Owner private Zone 1 `cold_history_slices` & non-MC chronicles into `owner.sqlite3` preserving original timestamps and evidence links.
- Step C verifies recall before marking migrated legacy owner Zone 1 DBs `enabled=0, archived_owner_legacy=1` (preserving all rows intact) and writes a `0600` rollback manifest; `--rollback` losslessly restores pre-migration state.

---

## 6. Admin Endpoints (`/v1/admin/*`, `zone == "admin"`)

- `GET  /v1/admin/stats` — Full cross-zone observability (Zone 2 + Zone 0 + Zone 1 aggregates, vector coverage, queue depths, LLM router failover stats, last export/backup timestamps).
- `GET  /v1/admin/sessions` — List all Zone 1 session DB summaries (`scope`, `scope_hash`, `enabled`, `ready`, `epoch`, `version`, `dual_entries_count`, `dual_chars`, `archive_failed_slices`, `archive_unconfirmed_slices`).
- `POST /v1/admin/backfill` — `{zone: "owner"|"self"|"world"|"sessions"|"workspaces"|"knowledge"|"all", limit: 50}` → `{zone, updated: int}` (non-owner backfills strictly use `use_owner_cache=False`; Workspace V2 uses 4-part AAD `workspace:<sha256>:workspace_entries:vector:<entry_id>`).
- `POST /v1/admin/export` — Trigger one-way Google Drive readable Markdown export to `Antigravity_Memory_Export/` (strictly never touches `Antigravity_Memory/`).
- `POST /v1/admin/backup` — Create and verify an encrypted SQLite snapshot. `verified` describes local integrity. `drive_status` is `disabled`, `missing_oauth`, `failed` or `uploaded`. Only `uploaded` includes a confirmed `drive_file_id`. A verified local snapshot can return HTTP 200 with a failed upload.
- Scheduled exports and backups run independently when enabled. Drive retries use the newest verified encrypted snapshot and recheck its SHA-256 before upload. The pending retry lives in memory. Pipeline status reports local verification time, the last successful upload, errors and the next retry time separately.

---

## 7. Native Streamable HTTP MCP Server (`/mcp`)

- Endpoint: `POST /mcp` (requires `Authorization: Bearer <token>` with `zone in {"owner", "admin"}`; `session` or `world` tokens ALWAYS receive `403 zone_forbidden`).
- Transport: Stateless Streamable HTTP JSON-RPC 2.0 returning `Content-Type: application/json` (accepting `Accept: application/json` or `application/json, text/event-stream`).
- Supported JSON-RPC methods:
  - `initialize` → protocolVersion `"2025-03-26"`, capabilities `{tools: {}}`, serverInfo `{name: "hakimi-memory", version: "1.0.0"}`
  - `notifications/initialized` → `202 Accepted` (or `200` empty ack)
  - `ping` → `{}`
  - `tools/list` → lists all 13 tools below
  - `tools/call` → executes tool and returns MCP `{content: [{type: "text", text: "<json>"}], isError: false}`

### Exposed MCP Tools

| Tool | Required Args | Optional Args | Description |
| :--- | :--- | :--- | :--- |
| `memory_recall` | `query` | `top_k` (8), `time_range`, `source_clients`, `layers`, `include_evidence` (false), `expand_hops` (1), `adaptive_events_fallback` (true) | 4-way RRF hybrid search (FTS5 + `gemini-embedding-001` + 1-hop graph + recency/heat) across Zone 2 |
| `memory_read_conversation` | `event_id` | `before` (2), `after` (2), `time_range` (`start` and `end` in Unix seconds) | Read a [window of original dialogue](#reading-original-turns) without calling a model |
| `memory_review_conversation` | `event_id` | *(none)* | Request a [cited review](#reviewing-a-whole-conversation) of all turns in the conversation. Repeat with the same ID while processing |
| `memory_get_evidence` | `ids` (`list[str]`) | `include_amendments` (true) | Fetch original turns (`mem_*`) or surviving legacy summaries by ID |
| `memory_add_note` | `section`, `content` | `title`, `tags`, `slug` | Add evergreen memo (`pinned_contract`/`manual_memo`/`preference`) or categorized `/notes` entry (`note_doc`) |
| `memory_record_experience` | `summary` | `topic`, `entities`, `tags`, `source` (`hermes`), `visibility` (`owner_private`\|`public`), `dedupe_key`, `evidence_event_ids` | Record cross-client milestone/discovery into Zone 2 `semantic_facts` (or Zone 0 `world_events` if `public`) |
| `memory_list_recent` | *(none)* | `limit` (20), `source_filter`, `archive_state` (`active`) | Chronological cross-client interaction timeline with `[AGY]`/`[AGY-Cloud]`/`[QQ]`/`[TG]`/`[Voice]`/`[Hermes]` badges |
| `memory_status` | *(none)* | *(none)* | Unified memory health, counts, vector coverage, archive progress, per-client last active time |
| `memory_amend_event` | `event_id`, `content` | `kind` (`note`\|`correction`\|`tag_override`\|`retraction_note`) | Attach non-destructive annotation to an immutable Layer 0 event |
| `memory_latest_focus` | *(none)* | `limit_threads` (4), `turns_per_thread` (2, max `10`), `source_clients` | Distinct active conversation threads across clients ordered by latest turn timestamp |
| `memory_entity_timeline` | `entity` | `include_evidence` (false), `limit` (50, max `300`) | Chronological bi-temporal evolution timeline and supersession chains for an entity or alias |
| `memory_search_knowledge` | `query` | `top_k` (8, max `30`), `origin`, `category`, `modality`, `tag` | Hybrid CJK FTS5 + 768d multimodal semantic RRF search across Zone K isolated Knowledge Vault (`knowledge.sqlite3`) |
| `memory_save_knowledge` | `title`, `content` | `summary`, `category` (`concept`), `modality` (`markdown`\|`latex`\|`code`), `tags`, `entities`, `source_uri`, `formula_latex`, `pinned` (false) | Save a curated durable knowledge card into Zone K `knowledge.sqlite3` without polluting `SessionStart` context |

---

## 8. Background Summarizer & Fact-Extractor Failover Policy (Zone-Isolated)

All server-side summarization routes through `pipeline/llm_router.py` with **strict security-zone routing**:

- **Zone 2 session grouping and fact extraction** (`archiver.py` and `fact_extractor.py`)
  1. **Priority 1 — Local DX4600 Hermes isolated profile** uses `POST /p/memory-isolated/v1/chat/completions` with `provider="google-ai-ultra"`, `model="gemini-4-neon"`, `model_options={"reasoning_effort": "xhigh"}`, `stream=false`, an ephemeral `X-Hermes-Session-Key: memory-bg:<job_id>` and `trust_env=False`. It requests a JSON object and includes the schema in the system prompt. It rejects tool calls and attempts `DELETE /api/sessions/{X-Hermes-Session-Id}` after a response. The router skips Hermes when unconfigured or in cooldown.
  2. **Priority 2** is selected by `HAKIMI_OWNER_LLM_FALLBACK`. The default `vertex` preserves the existing Vertex route. DX4600 uses [`agy_cli`](../clients/agy_cli/README.md) for owner jobs, including on-demand reviews. Each call opens a fresh mutually authenticated connection to the paired Mac. The worker runs one tool-disabled AGY CLI task with `gemini-4-neon-xhigh` and exits. Unavailable workers, invalid replies and timeouts fail the call without forwarding owner content to Vertex. Failed background extraction keeps its source events active. Interactive callers can retry their request.
  3. [The router](../src/hakimi_memory/pipeline/llm_router.py) falls back on provider errors, timeouts, rejected tool calls or failure to parse a JSON object. Evidence validation happens after routing. The [direct extractor](../src/hakimi_memory/pipeline/fact_extractor.py) masks configured secrets and recognized credential patterns before splitting dialogue into parts of up to 20 turns or 32,000 body characters. Up to two preceding excerpts can resolve references. Each fact must cite at least one current turn and can cite preceding turns supplied in that request. Unknown and context-only citations fail the batch. An empty fact list is valid.
  4. [Batch commit](../src/hakimi_memory/storage/archive_plan.py) rechecks activity and continuity before publishing facts, entity links and event state in one transaction. Failed extraction leaves the batch active. With a positive summary threshold, saved summaries run separately after commit. Only explicitly checkpointed pre-upgrade jobs resume through the legacy path. Historical episodes otherwise remain unchanged.

- **Zone 1 (`session_compressor.py`, untrusted group chats)**:
  - **NEVER routes through Owner-privileged default Hermes Agent** (prevents prompt injection from untrusted QQ/TG group messages from invoking Zone 2 MCP tools or exfiltrating `USER.md`).
  - Routes through the strictly tool-less, zero-MCP, zero-memory `memory-isolated` profile (`platform_toolsets.api_server: []`, dedicated profile-scoped `API_SERVER_KEY`) when `HAKIMI_HERMES_ISOLATED_MODEL` is configured (independent circuit breaker & 35s timeout).
  - **Priority 2 fallback** is selected by `HAKIMI_SESSION_LLM_FALLBACK` (`vertex` | `agy_cli` | `vertex_then_agy` | `agy_then_vertex`; default `vertex`). When an `agy_cli` mode is enabled, Zone 1 reuses the strictly tool-less, zero-memory (`MEMORY_KEEPER_ARCHIVE_WORKER=1`, `toolPermission="strict"`, empty sandbox workspace) Mac AGY CLI relay (`gemini-4-neon-xhigh`) after full secret masking. The Vertex fallback uses `HAKIMI_LLM_FALLBACK_MODEL` (DX4600: `gemini-4-neon`), `HAKIMI_LLM_FALLBACK_THINKING_LEVEL` (`MINIMAL`..`XHIGH`, DX4600: `XHIGH`, automatic `max_output_tokens=65536` for `HIGH`/`XHIGH`), `HAKIMI_LLM_FALLBACK_TIMEOUT_SECONDS` (DX4600: `300`), and streaming `generate_content_stream` (`store=False`, zero tools, zero owner context) to avoid unary gateway 504 timeouts during deep thinking. On DX4600, `HAKIMI_SESSION_LLM_FALLBACK=agy_then_vertex` uses Mac `agy_cli` first when online and transparently fails over to streaming Vertex `gemini-4-neon (XHIGH)` whenever Mac is offline, busy, or times out.

**Observability.** Owner and admin status expose `pipeline.fallback_backend`, `pipeline.zone1_fallback_backend` and `pipeline.agy_cli`. The authenticated Inspector overview exposes the same fields under `pipeline.llm_router` plus `llm_fallback_thinking_level`, `session_llm_fallback`, and owner/session fallback counts. `agy_cli` is null when neither `owner_llm_fallback` nor `session_llm_fallback` enables AGY CLI. In on-demand mode it reports `mode`, `busy`, `pending`, `successes`, `failures` and a sanitized `last_error`. Idle status makes no network request. Counters reset on restart. Embeddings always stay on Vertex `gemini-embedding-001`.

## 9. Inspector dialogue paths (port 12151)

`GET /api/graph/constellation` requires an Inspector session or its configured bearer token. The Inspector falls back to the admin token if no separate token is configured. Responses use `Cache-Control: no-store`. The client API on port 12150 does not serve this route.

Omit the six optional query parameters to load all eligible records. Each of `max_facts`, `max_events`, `max_episodes`, `max_notebook`, `max_notes` and `max_sessions` independently accepts a positive integer with no application maximum. A zero or negative limit returns 422. To constrain just evidence to 500 turns, request `GET /api/graph/constellation?max_events=500`. When limited, evidence cited by loaded facts or episodes takes priority over other turns, newest first within each group. Facts are ordered by heat and update time. `include_superseded` defaults to true and filters before the fact limit.

The six booleans in `truncated` use the same names without `max_`. A flag is true only if a limit excluded eligible records. `counts.by_kind` describes loaded nodes before client-side visibility and time filters. Entities are derived from the selected facts. Edges require both endpoints. Session nodes expose summaries. Passage embeddings do not produce separate stars.

The web UI requests `compact_events=true` and loads the constellation progressively in three tiers. Optional query parameters `tier` (`"core"` | `"full"`, default `"full"`), `include_checkup` (`bool`, default `true`), and `refresh` (`bool`, default `false`, bypasses & invalidates the server-side cursor-keyed constellation/topic-model cache) control progressive payloads while preserving backward compatibility for direct callers. When `tier="core"`, the response returns only `fact`, `entity`, `notebook` and `note` nodes and edges between them (plus fact-vector `topic_map` when `include_topics=true`), skipping `event`, `episode`, `conversation`, `dialogue_turns` and `session` rows while reporting the full eligible node scale in `expected_node_count`. When `include_checkup=false`, `run_checkup()` is skipped and the response returns `checkup_pending=true`, `health_score=null`, `health_status="pending"`, `summary_counts={}` and `duplicate_pairs=[]` so the client can fetch `GET /api/checkup` asynchronously in the background. Every response includes `tier`, `expected_node_count` and `checkup_pending`. Every selected event remains in the graph with a preview, a shortened `text`, `meta.compact=true` and an amendment count. Selecting a star loads its original dialogue from `GET /api/explore/events/{event_id}`. The default for direct API calls remains `compact_events=false`, which includes `meta.dialogue`. For large graphs clients may request gzip with `Accept-Encoding: gzip`. The browser's scale controls start in unrestricted mode even if an older build saved numeric defaults.

With [AGY indexing](AGY_CONTEXT.md) enabled, `dialogue_turns` contains brief previews from linked Zone 2 events, including events outside the graph's `max_events` window. Each turn has `id`, `created_at` (Unix seconds), `source`, `user` and `assistant`. A follow-up also has `previous_id`, an excerpt of the earlier answer in `proposal`, and `archived`. When `archived` is true, the previous saved turn may be separated by missing steps. Only directly linked pairs whose endpoints are loaded produce directed `followup` edges. The UI filters both endpoints at the selected time. With indexing disabled the array is empty.

The Inspector loads an out-of-window original using `GET /api/explore/events/{event_id}`. This read leaves graph membership and stored events unchanged.

### Optional topic layout

The default request omits `topic_map`. Pass `include_topics=true` to add it to the same graph. This flag works independently of `compact_events` and the six size controls.

| Field in `topic_map` | Meaning |
| --- | --- |
| `version` | Integer schema version, currently 1. |
| `group_count` | Number of private topics fitted in this response, from 0 to 20 (adaptive spherical UPGMA + positive-hemisphere silhouette selection). Zero means the view should fall back to the original layout. |
| `secondary_ratio` | An original turn qualifies for a second topic when its score reaches this fraction of a positive first score. Currently 0.55. |
| `by_node` | Maps loaded Zone 2 graph node IDs to ordered, distinct integer group indices in `[0, group_count)`. The first is the home group. Unassigned nodes and Zone 1 sessions have no entry. |
| `topic_affinity` | Symmetric `group_count × group_count` cosine similarity matrix between topic centroids, rounded to 4 decimals and bounded to `[0, 1]`. |
| `topic_coords` | Deterministic 2D manifold centroids `[x, y]` in `[-1, 1]` for each topic group (`group_count` entries) derived via SVD/PCA of topic centers. |
| `node_coords` | Maps loaded Zone 2 vectorized node IDs (`fact`, `event`, `notebook`, `note`) to deterministic 2D semantic manifold coordinates `[x, y]` in `[-1, 1]`. Never exposes raw vectors or dialogue text. |

Indices are local to the response. Each node still has one ID and contributes once to `counts`. Facts have at most one assignment. Turns and conversations can have two. Entity hubs can occur in all topics supported by their linked facts. The client derives display names from eligible fact tags and entities and shows group sessions separately.

Only compatible vectors of active Zone 2 facts in the loaded window train the centers. A turn can borrow scores directly across a loaded `next_turn` link. Missing turns, version edges and unconfirmed breaks cannot bridge the gap. Existing references can place nodes without a usable vector. These display hints add no graph edges or stored associations. They expose no raw vectors or extra dialogue text and require no provider requests.

### Original conversation paths

The `conversations` array groups loaded Zone 2 turns independently of AGY passage indexing or episode membership. Each entry includes an opaque `id`, `source_badge`, `order` (`steps` or `time`), optional `title`, and `turns`. Each turn includes `id`, Unix `created_at`, optional `step` and `linked`, which indicates a confirmed link from the preceding visible turn. Active and archived events share the same path. Source clients stay separate. Unassigned events remain available individually.

Each group has a `kind="conversation"` node exposing summarized session star titles (`label` and `meta.title_origin`, `"llm"` from encrypted `conversation_titles` or `"synthesized"` deterministic fallback), with client-side `cutoff`-safe fallback synthesis during historical timeline replay. A `conversation_start` edge joins it to the start of each visible run. A directed `next_turn` edge joins adjacent turns within a run. No extra limit applies to conversation nodes. A `max_events` window can remove members but cannot connect across an omitted turn. Raw conversation IDs are absent from this index. Independent Zone 1 session nodes remain separate.

For a verified multi-reply turn, `earlier_replies` lists visible versions with `id`, `created_at` and `reply_step`. A `reply_version` edge connects each one to the displayed answer. All replies retain their own evidence nodes. When only an earlier answer is in range, `partial` marks that turn and links stop on both sides. `segment_start` marks an independent backup segment within the same session. `archive_only` marks a saved input whose exact assistant step is unknown. Adjacent saved inputs carry `meta.archived=true` on their `next_turn` edge.

### Episode conversation paths

With saved summaries disabled, `episode_threads` is empty, episode nodes and edges are absent and `max_episodes` cannot re-enable them. With legacy summaries enabled, `episode_threads` works independently of AGY semantic indexing. Each item has an opaque keyed `id`, `source_badge`, `order` (`steps` or `time`) and `segments`. Each segment carries `episode_id`, `turns` (raw event `id`, Unix `created_at`, optional `step`) and the incoming `relation` (`null`, `ordered`, `shared` or `outside`). A single episode may occur in more than one conversation or in multiple non-contiguous segments. The array carries no dialogue text or raw conversation identifiers. Single-episode sessions are available from their episode inspector.

Only adjacent visible segments produce `episode_thread` edges. A directed edge indicates verified relative step order. An undirected edge indicates shared identity with uncertain order. Each `meta.threads` object maps thread IDs to Unix visibility times for the corresponding transition. Multiple sessions can share a link. A pair may have both types through different sessions. An explicit `max_episodes` limit hides omitted segments without joining across a gap. `max_events` limits rendered evidence nodes independently. The timeline filters each individual turn and each edge membership. These paths are derived from private Zone 2 evidence and do not add retrieval neighbors or expose group session content.

### Inspector V2 Explorer, Bi-Temporal Contradictions & Fact Triage Routes

In addition to `GET /api/overview` and `GET /api/checkup` (which includes `contradictions` and `metrics.contradiction_candidates` alongside the 8 health checks), port `12151` exposes:

- `GET /api/self/facts` — Read-only Inspector listing of `self.sqlite3` facts (`tier?`, `domain_scope?`, `source?`, `include_superseded=false`, `limit=100`).
- `GET /api/world/experiences` — Read-only Inspector listing of Zone 0 `public_experiences` (`source?`, `limit=100`).
- `GET /api/graph/constellation` (alias `GET /api/constellation`) — Includes `self_fact` (`zone="self"`, `visibility_tier`, `domain_scope`, `lineage_id`, `[Self]`), `public_experience` (`zone=0`, `lineage_id`, `[Z0]`), cross-zone `"projection"` edges by shared `lineage_id`, and accurate Zone 1 session labels (`QQ 群 ...`, `Telegram 私聊 ...`, `session_kind`, `platform`, `archived_owner_legacy`).
- `GET /api/overview` — Includes `self` stats (`self_events_count`, `self_facts_count`, `self_personal_count`, `self_social_count`) and `world.public_experiences_count`.
- `GET /api/explore/workspaces` — Workspace V2 summary cards and decrypted entry browsing (`workspace_id?`, `kind?`, `harness?`, `q?`, `include_superseded=false`, `limit=50`, `offset=0`).
- `GET /api/explore/entities/timeline?entity=<name>` — Entity bi-temporal evolution timeline and supersession chains (`include_evidence=true`, `limit=100`).
- `GET /api/triage/candidates`, `POST /api/triage/candidates/{candidate_id}/decide`, `POST /api/triage/candidates/batch-decide` — Protected Fact Triage Inbox listing, single approve/skip/reset (with optional `supersede_id`), and batch decisions.
- `POST /api/checkup/dismiss-duplicate` — Persist a canonical ordered non-duplicate ("Keep Both") pair (`{fact_id_a, fact_id_b, reason?}`, `extra="forbid"`) in Zone 2 `duplicate_dismissals` without mutating Layer 0 `events`, `semantic_facts`, `fact_links`, or `fact_entities`; returns `404 fact_not_found` if either fact is missing, `409 fact_not_active` if either fact is already superseded, and idempotently returns `already_dismissed=true` without bumping the cursor if already recorded.
- `POST /api/checkup/undismiss-duplicate` — Remove a persisted non-duplicate dismissal (`{fact_id_a, fact_id_b}`, `extra="forbid"`; idempotent `was_dismissed: bool`, `layer0_untouched: true`) and invalidate constellation caches so subsequent checkups re-evaluate the pair.
- `GET /api/checkup/dismissed-duplicates` — List persisted non-duplicate dismissals (`limit=100`, `1..200`) enriched with current `fact_a_topic`, `fact_b_topic`, `fact_a_active`, `fact_b_active`, `reason`, and `created_at` (`{items, total}`); `GET /api/checkup`'s `duplicate_facts` check also exposes `dismissed_items` and `metrics.{dismissed_pairs, dismissed_pairs_skipped}` and suppresses dismissed pairs from checkup warnings and Constellation X-Ray `duplicate` arcs.
- `POST /api/actions/backfill` — Multi-zone vector backfill (`zone: "owner"|"self"|"world"|"sessions"|"workspaces"|"knowledge"|"all"`, `limit: 32`, max `200`).

---

## 10. Zone V2 — Per-Workspace Isolated Endpoints (`/v1/workspaces/*`)

Physically backed ONLY by `data/workspaces/<sha256(workspace_id)>.sqlite3` (`0o700` dir, `0o600` DB files, symlink rejection, WAL + `BEGIN IMMEDIATE` writes, `BEGIN` snapshot reads). Workspace operations NEVER open `owner.sqlite3`, `world.sqlite3`, or `sessions/*.sqlite3`, NEVER touch Zone 2 embedding caches (`use_owner_cache=False`), and NEVER route through Owner LLM / Hermes / AGY paths.

### 10.1 Canonical Workspace IDs & Deny-by-Default Authorization

- **Fixed paths only**: repository paths NEVER appear in URL paths or query strings. Pass the workspace ID exclusively in a single `X-Hakimi-Workspace` request header.
  - Missing or duplicate `X-Hakimi-Workspace` headers return `422 invalid_workspace_id`.
  - Supplying `workspace_id` or `workspace` in query parameters returns `422 workspace_conflict`.
  - Supplying unknown fields (including `workspace_id` / `workspace`) in JSON request bodies returns `422 validation_error` (`extra="forbid"`).
- **Platform-aware case canonicalization**:
  - For `host/path` workspace IDs, the host is lowercased; the repository path is lowercased ONLY for canonically case-insensitive hosts (`github.com`, `bitbucket.org`).
  - All other git hosts (e.g. self-hosted GitLab/Gitea/custom SSH hosts) and `local:<name>:<hash>` IDs preserve exact path case so distinct repositories never collapse into a single permission domain.
- **Strict 4-part AAD binding**: every Vault-encrypted blob binds `(zone, workspace_hash, table, record_id)`:
  - `workspace:<sha256>:workspace_meta:singleton`
  - `workspace:<sha256>:workspace_entries:payload:<entry_id>`
  - `workspace:<sha256>:workspace_entries:vector:<entry_id>`
- **Deny-by-default `zone="workspace"` tokens**:
  - Configured via `HAKIMI_MEMORY_TOKENS_JSON` (requires non-empty `allowed_scopes` list of valid canonical workspace IDs; wildcard `"*"` is rejected at load time) or `HAKIMI_TOKEN_WORKSPACE` + `HAKIMI_WORKSPACE_ALLOWED_IDS` (empty allowlist denies ALL workspaces; `"*"` is rejected).
  - `workspace` tokens are authorized ONLY on `/v1/workspaces/*` (excluding `/v1/workspaces/list`) for explicitly allowed workspace IDs, and receive `403 zone_forbidden` on all Zone 2 Owner, Zone 0 World, Zone 1 Session, `/v1/status`, `/v1/admin/*`, and `/mcp` endpoints (and `401` on Inspector port 12151).
  - Authorization runs strictly BEFORE opening or creating any workspace DB file or invoking the embedder (`403 workspace_forbidden` leaves zero files on disk).

### 10.2 Endpoints

- `POST /v1/workspaces/entries` (`zone in {"workspace", "owner", "admin"}` + `X-Hakimi-Workspace`)
  - Request (`extra="forbid"`): `{kind: "dialogue"|"decision"|"handoff"|"review"|"architecture"|"pitfall"|"status"|"note", harness: str, summary: str, body?: "", files?: [], commit_sha?: "", tags?: [], conversation_id?: "", refs?: [], dedupe_key?: str, embedding_b64?: str, meta?: {}, now?: float}`
  - Redacts credentials (PEM keys, provider tokens, URL credentials, `CREDENTIAL_RE`, and configured secrets) BEFORE embedding (`use_owner_cache=False`), hashing (`content_sha256`), and Vault encryption.
  - Idempotent on `dedupe_key`.
  - Response `200`: `{recorded: bool, duplicate: bool, entry: WorkspaceEntry}`
- `GET /v1/workspaces/entries` (`zone in {"workspace", "owner", "admin"}` + `X-Hakimi-Workspace`)
  - Query: `after_seq` (`>= 0`, default `0`; `after_seq == 0` returns newest-first, `after_seq > 0` returns ascending incremental polling batches), `kind?`, `harness?`, `include_superseded` (default `false`), `limit` (`1..200`, default `30`).
  - Side-effect-free on nonexistent workspaces (returns `{workspace_id, cursor: 0, items: []}` without creating a DB file).
  - Response `200`: `{workspace_id: str, cursor: int, items: [WorkspaceEntry, ...]}`
- `GET /v1/workspaces/brief` (`zone in {"workspace", "owner", "admin"}` + `X-Hakimi-Workspace`)
  - Query: `limit_decisions` (`0..50`, default `8`), `limit_recent` (`0..50`, default `8`).
  - Response `200`: `{workspace_id, cursor, stats: {total_entries, active_entries, superseded_entries, by_kind, by_harness}, active_decisions, recent_handoffs, recent_entries}`
- `POST /v1/workspaces/recall` (`zone in {"workspace", "owner", "admin"}` + `X-Hakimi-Workspace`)
  - Request (`extra="forbid"`): `{query?: "", query_vector_b64?: str, kinds?: [...], harness?: str, include_superseded?: false, limit?: 10, now?: float}`
  - Hybrid semantic/legacy vector + lexical + recency scoring strictly within this single workspace DB (`use_owner_cache=False`).
  - Response `200`: `{workspace_id, cursor, items: [{...WorkspaceEntry, score: float}, ...]}`
- `POST /v1/workspaces/entries/{entry_id}/supersede` (`zone in {"workspace", "owner", "admin"}` + `X-Hakimi-Workspace`)
  - Request (`extra="forbid"`): `{superseded_by: str, harness?: "", now?: float}`
  - Returns `404 entry_not_found` if missing, `409 already_superseded` if superseded by a different target, idempotent `200` if already superseded by the same target.
  - Response `200`: `{superseded: true, already_superseded: bool, entry: WorkspaceEntry}`
- `GET /v1/workspaces/list` (`zone in {"owner", "admin"}` ONLY — `workspace` tokens ALWAYS receive `403 zone_forbidden`)
  - Response `200`: `{workspaces: [{workspace_id, workspace_hash, cursor, entry_count, active_entry_count, created_at, updated_at}, ...]}`

### 10.3 Encrypted Backups

- `MemoryExporter` snapshots `workspaces/*.sqlite3` alongside `owner.sqlite3`, `world.sqlite3`, and `sessions/*.sqlite3` inside admin/owner encrypted backups (`POST /v1/admin/backup`).
- `MemoryExporter.restore_encrypted_backup(...)` verifies every SQLite member via `PRAGMA integrity_check`, enforces `0o700`/`0o600` and symlink refusal, and remains backward-compatible with legacy pre-V2 backups that contain no `workspaces/` directory.

---

## 11. Zone K — Isolated Multimodal Knowledge Vault (`/v1/knowledge/*` & Inspector `/api/knowledge/*`)

Physically isolated in `data/knowledge.sqlite3` (`0o600`, Fernet-encrypted payloads & vectors, symlink refusal, WAL + `BEGIN IMMEDIATE`). Zone K shares the `gemini-embedding-2` (768d) embedding backbone while staying strictly separated from `owner.sqlite3` (`SessionStart` pre-recall NEVER injects Zone K items).

### 11.1 Authorization & Isolation

- Requires `zone in {"owner", "admin"}` on `/v1/knowledge/*` (and Inspector auth cookie/bearer on `/api/knowledge/*`).
- `world`, `session`, and `workspace` tokens always receive `403 zone_forbidden` on `/v1/knowledge/*`.
- `MemoryExporter` includes `knowledge.sqlite3` in encrypted backups and restores it with `PRAGMA integrity_check` while remaining backward-compatible with pre-Zone-K backups.

### 11.2 REST & Inspector Endpoints

- `GET /v1/knowledge/stats` (Inspector: `GET /api/knowledge/stats`) — counts by `origin`, `category`, `modality`, total chunks, and embedding coverage.
- `GET /v1/knowledge/docs` (Inspector: `GET /api/knowledge/docs`) — list/filter documents (`origin?`, `category?`, `modality?`, `tag?`, `include_archived=false`, `limit`, `offset`); each doc includes `has_asset: bool`.
- `GET /v1/knowledge/docs/{doc_id}` (Inspector: `GET /api/knowledge/docs/{doc_id}`) — full decrypted knowledge document (`has_asset: bool`), chunks, formula/code metadata, and Layer 0 evidence provenance IDs.
- `GET /v1/knowledge/docs/{doc_id}/asset` (Inspector: `GET /api/knowledge/docs/{doc_id}/asset`) — decrypt and stream the original encrypted binary asset (images/PDFs) from `knowledge_assets` with `X-Content-Type-Options: nosniff`, `Cache-Control: private, max-age=3600`, sandboxed `Content-Security-Policy` (`default-src 'none'; img-src 'self' data:; style-src 'unsafe-inline'; sandbox`), and `Content-Disposition` (`inline` for PNG/JPEG/WebP/PDF; `attachment` for SVG or other types); returns `404 knowledge_asset_not_found` if absent.
- `POST /v1/knowledge/search` (Inspector: `POST /api/knowledge/search`) — hybrid CJK FTS5 + 768d multimodal semantic RRF search (`query`, `top_k`, `origin?`, `category?`, `modality?`, `tag?`, `include_archived=false`).
- `GET /api/knowledge/link-targets` (Inspector-only, read-only) — query linkable memory targets (`q?`, `limit=30`) returning `{entities, memories}` (always surfacing `notebook` entries first alongside active `fact`, `self_fact`, and `note` nodes with exact graph node IDs; never creates missing SQLite DBs).
- `POST /v1/knowledge/upload` (Inspector: `POST /api/knowledge/upload`) — JSON base64 upload & multimodal ingestion (`{filename, content_b64, mime_type?, title?, category?, tags?, entities?, related_memory_ids?, caption?, source_uri?, pinned?, preview_data_url?}`) supporting Markdown, PDF, LaTeX/BibTeX, code, and images up to `HAKIMI_KNOWLEDGE_MAX_UPLOAD_BYTES` (default 15 MiB). `entities` and `related_memory_ids` each accept up to 32 entries (`related_memory_ids` validates `notebook:` / `note:` / `fact:` / `self:` / `entity:` prefixes).
- `POST /v1/knowledge/ingest-text` (Inspector: `POST /api/knowledge/ingest-text`) — save structured Markdown/LaTeX/code knowledge cards directly (supports optional `entities` and `related_memory_ids`, max 32 each).
- `POST /v1/knowledge/distill` (Inspector: `POST /api/knowledge/distill`) — trigger strict manual/batch distillation from recent Layer 0 dialogues into durable `auto_distilled` cards.
- `PATCH /v1/knowledge/docs/{doc_id}` / `DELETE /v1/knowledge/docs/{doc_id}` (and Inspector mirrors) — pin/archive/update metadata (including `entities` and `related_memory_ids`, invalidating constellation caches on Inspector writes) or delete documents.
- `GET /api/graph/constellation?include_knowledge=true|false` (default `true`) — projects Zone K documents onto the outer Knowledge Star Ring as `zone=4` `knowledge_card` / `knowledge_doc` nodes with `knowledge_evidence`, `knowledge_entity` (explicit + auto-detected entity mentions), and `knowledge_memory` (manual `related_memory_ids` incl. `notebook:main` alias + 768d cross-modal/semantic Top-3 links to `notebook`/`note`/`fact`/`self_fact`) provenance edges without altering inner `topic_map` clustering. Independent `self_fact` nodes also carry read-only Plan A hybrid topic homing & semantic sub-cluster metadata (`homing_mode`, `homing_source`, `primary_topic_id`, `secondary_topic_id`, `topic_affinity_score`, `topic_affinity_angle`, `semantic_coord`, `self_cluster_id`, `self_cluster_label`, `self_cluster_terms`, `self_cluster_angle`) without modifying Zone 2 `topic_map["by_node"]`.

### 11.3 MCP Tools (Total: 13 Tools)

- `memory_search_knowledge` — hybrid CJK FTS5 + 768d multimodal semantic search over Zone K (`query`, `top_k`, `origin?`, `category?`, `modality?`, `tag?`).
- `memory_save_knowledge` — save a durable curated Markdown/LaTeX/code knowledge card into `knowledge.sqlite3` without polluting `SessionStart` context.
