# `openclaw` — DX4600 OpenClaw Integration Kit (`hakimi-memory`)

Integrates DX4600 OpenClaw (`ghcr.io/openclaw/openclaw:2026.12.2`, `/volume2/docker/openclaw/`) with the co-located `hakimi-memory` service over Docker internal network `hakimi-mem-net` (`http://hakimi-memory:12150`, `< 0.3 ms`).

## Contents

- `openclaw.mcp.patch.json` — Streamable HTTP MCP server entry for `openclaw.json` (`mcp.servers.hakimi-memory`).
- `apply_openclaw_patch.py` — Safe idempotent JSON merge patcher (with `--dry-run` & automatic timestamped backup; also supports `--enable-chat-completions` for `hakimi-memory` Priority-1 summarizer).
- `compose.network.override.example.yaml` — Attaches `openclaw-gateway` to `hakimi-mem-net` and adds `hakimi-memory,172.27.0.10` to `NO_PROXY`/`no_proxy` (bypassing `http://mihomo:7890`).
- `evergreen_projector.py` — One-way read-only projector writing `/volume2/docker/openclaw/workspace/HAKIMI_EVERGREEN_DIGEST.md` (`0400`) with SHA-256 no-op diffing.
- `AGENTS_MEMORY_SNIPPET.md` — Instructions snippet for OpenClaw workspace `AGENTS.md`.

## Cutover Steps (Run Only After Phase 1 Migration Gate Passes)

1. Attach `openclaw-gateway` to `hakimi-mem-net` and update `NO_PROXY`/`no_proxy` (see `compose.network.override.example.yaml`).
2. Dry-run then apply the MCP patch with `HAKIMI_TOKEN_OPENCLAW_OWNER` in env:
   ```bash
   python3 apply_openclaw_patch.py --config /volume2/docker/openclaw/openclaw.json --enable-chat-completions --dry-run
   python3 apply_openclaw_patch.py --config /volume2/docker/openclaw/openclaw.json --enable-chat-completions
   ```
3. Project the read-only evergreen digest (and schedule hourly via cron/timer):
   ```bash
   HAKIMI_TOKEN_OPENCLAW_OWNER=... python3 evergreen_projector.py \
     --api-url http://127.0.0.1:12150 \
     --output /volume2/docker/openclaw/workspace/HAKIMI_EVERGREEN_DIGEST.md
   ```
4. Append `AGENTS_MEMORY_SNIPPET.md` to `/volume2/docker/openclaw/workspace/AGENTS.md` and restart `openclaw-gateway`.
