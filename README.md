# Hakimi Memory (`hakimi-memory`)

Unified, physically zone-isolated memory hub for **Antigravity (Mac & Cloud)**, **`hakimi-surf` (QQ / TG / MC / Bilibili / Voice)**, and **DX4600 Hermes Agent**.

## Architecture Highlights

- **Three Physically Isolated SQLite Security Zones** (all encrypted at rest via `hakimi-surf`-compatible Fernet `Vault`):
  - **Zone 2 (`data/owner.sqlite3`)**: Owner private memory (Layer 0 immutable append-only `events` + `event_amendments`, Layer 1 `notebook_entries` + `notebook_revisions` + `notes_docs`, Layer 2 `episodes` + bi-temporal `semantic_facts` + 1-hop `fact_entities`/`fact_links`, plus private `owner_ledger`, `owner_pending_shares`, `owner_share_engagement`).
  - **Zone 1 (`data/sessions/<sha256(scope)>.sqlite3`)**: One isolated SQLite database per conversation scope (`{namespace}:{platform}:{bot_id}:{kind}:{conversation_id}`), full `DualMemory` parity with immutable `cold_history_slices`.
  - **Zone 0 (`data/world.sqlite3`)**: Public `event_ledger`, `public_interactions`, group `pending_shares`, group `share_engagement`, and `world_events`. Physically contains zero `owner_private` data.
- **Layer 3 Hybrid Retrieval**: In-memory SQLite `:memory:` FTS5 (CJK bigram + ASCII tokenization, zero plaintext FTS5 on disk) + `gemini-embedding-001` 768-dim `float16` NumPy dot product + 1-hop entity/link graph + recency/heat + RRF fusion.
- **Zone-Isolated LLM Pipeline**:
  - Zone 2 background archival (`40 -> 20`) & fact extraction: Priority 1 local DX4600 Hermes isolated zero-tool profile (`POST /p/memory-isolated/v1/chat/completions`, proxy bypassed, rejects tool calls, auto-cleans ephemeral sessions) → Priority 2 Vertex AI `gemini-4-hydrogen` (`store=False`, via SOCKS5 egress proxy).
  - Zone 1 group compression: NEVER calls Owner-privileged Hermes; routes through the strictly tool-less, zero-MCP, zero-memory `memory-isolated` profile (when `HAKIMI_HERMES_ISOLATED_MODEL` is set) with transparent failover to isolated Vertex AI `gemini-4-hydrogen`.
- **Dual Protocols**: REST `/v1/*` + Stateless Streamable HTTP MCP `/mcp` (7 tools, `owner|admin` only). See [docs/API_CONTRACT.md](docs/API_CONTRACT.md).
- **One-Way Drive Exporter & Encrypted Backup**: Exports readable Markdown to `Antigravity_Memory_Export/` and encrypted `VACUUM INTO` backups (7 daily + 4 weekly) to `Hakimi_Memory_Backup/`. Strictly refuses to touch legacy `Antigravity_Memory` (`1WctDT2BK3osejwowFcoEuMy6cBD_PhEx`).

## Quick Commands

```bash
# Development setup (Python 3.12 + uv)
uv sync --python 3.12

# Lint, format check & tests
uv run ruff check .
uv run ruff format --check .
uv run pytest tests/ -q

# Lossless migration & 5-Point Verification Gate (--dry-run first)
uv run hakimi-memory-migrate \
  --antigravity-dir ~/Documents/Antigravity \
  --surf-data-dir /path/to/surf/data \
  --target-data-dir /volume2/docker/hakimi/memory/data \
  --dry-run
```

Before switching services, check that the full migration exits with code 0 and reports `verification_gate.all_passed=true`. Skipped sessions and unreadable public interactions or pending shares block verification. The gate checks source record IDs in each session and compares decrypted E1 vector bytes under the target key. Legacy records without semantic vectors can still pass verification. A dry run checks sources only.

## Standalone Memory Inspector & Diagnostics Hub (`12151`)

The Memory Inspector runs on its own dedicated port (default `127.0.0.1:12151`, isolated from the client API on `12150`) with zero external CDNs, fail-closed authentication (`HAKIMI_INSPECTOR_TOKEN`, falling back to `HAKIMI_TOKEN_ADMIN`; HTTP `503` if neither is set), HMAC-SHA256 signed `HttpOnly` / `SameSite=Strict` session cookies, strict CSP headers, and Layer 0 immutability enforcement.

- **Features**: 3-Zone Overview & SQLite/WAL/Fernet storage status, 8-category Memory Health Checkup (`duplicate_facts` safe dry-run/confirm bi-temporal supersede, fragmented facts, orphan evidence, graph/bi-temporal hygiene, embedding coverage, archive backlog, SQLite `quick_check` & encryption audit), Interactive Retrieval Debugger (4-way RRF breakdown, channel ablations, 1-hop graph paths, bi-temporal `as_of` time-travel), Memory Explorer (Layer 0–2 + Zone 1/0 + SVG 1-hop ego-graph + Evidence Drawer), and built-in Retrieval Recall Benchmark.

```bash
# Run standalone Inspector locally against an encrypted data directory (defaults to 127.0.0.1:12151)
HAKIMI_MEMORY_ENCRYPTION_KEY=... HAKIMI_INSPECTOR_TOKEN=... \
  uv run hakimi-memory-inspector --data-dir ./data --host 127.0.0.1 --port 12151

# Or enable dual-port mode inside the main service (shares one live MemoryService instance)
HAKIMI_INSPECTOR_ENABLED=true HAKIMI_INSPECTOR_HOST=127.0.0.1 HAKIMI_INSPECTOR_PORT=12151 \
  uv run hakimi-memory

# Run the deterministic 4-way ablation Retrieval Recall Benchmark via CLI
uv run python -m hakimi_memory.eval_benchmark
uv run python -m hakimi_memory.eval_benchmark --json
```

Set `HAKIMI_AGY_INDEX_ENABLED=true` to include the complete AGY text, passage vectors and
short-reply context in owner recall. This is enabled on DX4600 and defaults to off on new
installations. Read the [deployment results and maintenance guide](docs/AGY_CONTEXT.md)
and the [initial passage experiment](docs/AGY_PASSAGE_TRIAL.md) before backfilling.

> **DX4600 Deployment Note**: In `compose.yaml`, port `12151` is bound IPv4-only (`0.0.0.0:12151:12151`, never `[::]`) for LAN/Tailscale access only and is not forwarded through public tunnels.
