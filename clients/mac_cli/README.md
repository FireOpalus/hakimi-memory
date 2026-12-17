# `mac_cli` — Mac Thin Client & 4-Tier Auto-Router for `hakimi-memory`

Pure **Python 3.9+ standard library** thin client, CLI, and stdio MCP bridge designed to work out of the box with macOS's built-in `/Library/Developer/CommandLineTools/Library/Frameworks/Python3.framework/Versions/3.9/bin/python3.9`.

## 4-Tier Auto-Routing

On every request, `EndpointRouter` selects the fastest reachable tier (150ms fast probe on LAN/Mesh, 60s cached route in `~/.hakimi-memory/route_cache.json`):

1. **Tier 1 (LAN)**: `http://192.168.50.116:12150` — `< 1 ms`, bypasses local HTTP proxies.
2. **Tier 2 (Headscale WireGuard P2P Mesh)**: `http://100.64.x.x:12150` — `~15–35 ms`, bypasses local HTTP proxies.
3. **Tier 3 (KR HTTPS)**: `https://memory.boiser-tech.cloud` — TLS 1.3 fallback (`no-redirect` auth safety).
4. **Tier 4 (Offline Local SQLite)**: `~/.hakimi-memory/cache.sqlite3` (hot cache) + `~/.hakimi-memory/outbox.sqlite3` (durable WAL write-ahead queue replayed idempotently by `dedupe_key`).

## Quick Setup (Run Only After Phase 1 Migration Gate Passes)

```bash
# 1. Generate 0600 ~/.hakimi-memory/config.json (starts in legacy mode by default; replace 100.64.0.1 with DX4600's actual Headscale IP from `tailscale ip -4`)
python3 clients/mac_cli/cli.py init-config --mode legacy --mesh-url http://100.64.0.1:12150

# 2. Store the antigravity_mac Bearer token in 0600 ~/.hakimi-memory/token
umask 077 && printf '%s\n' '<HAKIMI_TOKEN_ANTIGRAVITY_MAC>' > ~/.hakimi-memory/token

# 3. Probe all 4 tiers and warm the offline SQLite hot cache
python3 clients/mac_cli/cli.py route-probe
python3 clients/mac_cli/cli.py sync-cache --full

# 4. Flip ~/.hakimi-memory/config.json "mode" to "unified" when ready for cutover
```

## Antigravity transcript recovery

The Mac Stop hook can scan its main conversation for completed user and assistant pairs. Background work can continue while a completed reply enters the outbox. If the assistant later adds a different final reply to the same user step, the new event links to the earlier event through `metadata.previous_event_id`. The outbox stores hash receipts separately from the seven-day sent queue. Canceled responses, tool-only results, archive maintenance and spawned agents are excluded.

For a fresh installation of the unified Mac plugin, copy `__init__.py`, `config.py`, `client.py`, `router.py`, `local_store.py`, `mcp_stdio_bridge.py` and `agy.py` into its `scripts/hakimi_thin/` directory. Apply [the hook changes](agy_hooks.patch) from the plugin root with `git apply` after checking compatibility with `git apply --check`. The patch targets the v2 unified hooks.

Configure the following fields in the Mac client's private `config.json`.

- Set `agy_capture_from` to an ISO 8601 cutover timestamp with a time zone. An empty value keeps the original Stop behavior.
- Set `agy_capture_all_models` to `true` to record main turns across models. Gemini retains exclusive access to automatic SessionStart injection.
- With `compact_history` enabled, the client requests up to `inject_recent` recent turns across active and processed events. A value of 40 fits a broad window into the default 32,000-character budget by marking long replies as excerpts (without injecting legacy episodic `archive_hints`). Use `memory_read_conversation` / `read-conversation` to expand surrounding turns, `memory_get_evidence` / `evidence` to verify exact dialogue by ID, and `memory_review_conversation` / `review-conversation` when an explicit whole-conversation summary is requested.

To compare local profiles against the owner API, run this command from the repository root. You can repeat `--mac` or provide `--cloud` for a local copy of a cloud profile.

```bash
python3 -m clients.mac_cli.agy_reconcile --lan-only \
  --mac ~/.gemini/antigravity --mac ~/.gemini/antigravity-cli
```

The default run reports counts without appending events. It checks main sessions listed in each profile's `conversation_summaries.db` with available JSONL transcripts and matches the UTC second and SHA-256 of the exact dialogue. Missing transcripts and incomplete turns cannot be verified. After reviewing the counts and backing up the owner database, add `--apply` to append missing pairs and verify their timestamps and hashes by reading them back. The procedure preserves the existing events and their original IDs.

For context-aware recall, the Stop hook records `previous_user_step` when the prior turn is complete. A value of `-1` marks a boundary. A revision's `previous_event_id` identifies a different answer to that same user step. The hot cache keeps the bounded `event_context` excerpt, earlier evidence IDs, and recent semantic facts for offline use (excluding retired episodic summaries from default offline recall).

The [AGY maintenance guide](../../docs/AGY_CONTEXT.md) covers `--origins-only`, optional `--archive-root`, and the difference between a transcript and an earlier archived turn. This mode emits private matching metadata to a pipe. Keep it out of logs.

## Rollback

Set `"mode": "legacy"` in `~/.hakimi-memory/config.json` (or `MEMORY_KEEPER_MODE=legacy`) to return immediately to v1 local JSON hooks without touching `~/Documents/Antigravity/`.
