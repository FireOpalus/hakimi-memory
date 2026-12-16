# `hermes` — DX4600 Hermes Agent Integration Kit (`hakimi-memory`)

Integrates DX4600 Hermes Agent (`nousresearch/hermes-agent:latest`, `/volume2/docker/hermes/`) with the co-located `hakimi-memory` service over Docker internal network `hakimi-mem-net` (`http://hakimi-memory:12150`, `< 0.3 ms`).

## Contents

- `hermes.mcp.patch.yaml` — Streamable HTTP MCP server entry for `/volume2/docker/hermes/data/config.yaml` (`mcp_servers.hakimi-memory`), using Hermes's native `${HAKIMI_TOKEN_HERMES_OWNER}` `.env` interpolation.
- `apply_hermes_patch.py` — Safe, idempotent, comment-preserving YAML patcher for Hermes `config.yaml` (supports `--dry-run`, automatic timestamped backups, default `${VAR}` placeholder mode, and optional `--inline-token`).
- `compose.network.override.example.yaml` — Attaches `hermes-agent` to external `hakimi-mem-net` and adds `hakimi-memory,172.27.0.10` to `NO_PROXY`/`no_proxy` (bypassing `http://mihomo:7890`).
- `evergreen_projector.py` — Optional one-way read-only projector writing `/volume2/docker/hermes/workspace/HAKIMI_EVERGREEN_DIGEST.md` (`0400`) with SHA-256 no-op diffing.
- `MEMORY_INSTRUCTIONS_SNIPPET.md` — Concise instructions snippet for Hermes (`SOUL.md` or workspace instructions).

## Cutover Steps

1. Attach `hermes-agent` to `hakimi-mem-net` and append `hakimi-memory,172.27.0.10` to `NO_PROXY`/`no_proxy` (see `compose.network.override.example.yaml`).
2. Put `HAKIMI_TOKEN_HERMES_OWNER=<token>` into `/volume2/docker/hermes/data/.env` (`chmod 600`), matching `/volume2/docker/hakimi/memory/secrets/tokens.env`.
3. Dry-run then apply the MCP patch to `/volume2/docker/hermes/data/config.yaml`:
   ```bash
   python3 apply_hermes_patch.py --config /volume2/docker/hermes/data/config.yaml --dry-run
   python3 apply_hermes_patch.py --config /volume2/docker/hermes/data/config.yaml
   ```
4. Recreate `hermes-agent` (`docker compose up -d`) and verify MCP discovery (`hakimi-memory` exposes [nine Zone 2 memory tools](../../docs/API_CONTRACT.md#exposed-mcp-tools)).
5. (Optional) Project the read-only evergreen digest into `/volume2/docker/hermes/workspace/HAKIMI_EVERGREEN_DIGEST.md`:
   ```bash
   HAKIMI_TOKEN_HERMES_OWNER=... python3 evergreen_projector.py \
     --api-url http://127.0.0.1:12150 \
     --output /volume2/docker/hermes/workspace/HAKIMI_EVERGREEN_DIGEST.md
   ```
