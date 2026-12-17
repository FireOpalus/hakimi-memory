# `antigravity_cloud` — Antigravity Cloud Sandbox Kit (`hakimi-cloud` v2)

Replaces the legacy Google Drive OR-Set sync (`gdrive_sync.py`) in `FireOpalus/hakimi-cloud` with direct HTTPS + Streamable HTTP MCP access to `hakimi-memory` (`https://memory.boiser-tech.cloud`).

## Contents

- `cloud_boot.py` — Zero-dependency Python 3.9+ HTTPS client (`cloud-boot`, `record`, `record-batch`, `flush`, `recall`, `read-conversation`, `review-conversation`, `evidence`, `note`, `status`) with local warm cache & outbox.
- `mcp_config.json` — Native Antigravity Streamable HTTP MCP config using `${HAKIMI_MEMORY_TOKEN}` plugin variable (zero hardcoded secrets).
- `mcp_config.stdio_fallback.json` — Optional stdio MCP fallback when `HAKIMI_MEMORY_TOKEN` is injected via shell environment.
- `hooks/` — Modernized `SessionStart` (1.5s budget) and `Stop` hooks yielding to local Mac `memory-keeper` when opened on Mac.
- `SKILL.md` — Drop-in replacement for `hakimi-cloud/.agents/skills/cloud-memory/SKILL.md`.

## Cutover Steps (After Phase 1 + KR TLS Ready)

1. Copy `cloud_boot.py`, `mcp_config.json`, `hooks/*`, and `SKILL.md` into `FireOpalus/hakimi-cloud`.
2. Provide `HAKIMI_MEMORY_TOKEN` (`antigravity_cloud` principal) via Antigravity plugin variable setup or Cloud Sandbox secret env.
3. Verify `python3 cloud_boot.py status` and `python3 cloud_boot.py cloud-boot`.
