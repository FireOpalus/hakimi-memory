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

## Rollback

Set `"mode": "legacy"` in `~/.hakimi-memory/config.json` (or `MEMORY_KEEPER_MODE=legacy`) to return immediately to v1 local JSON hooks without touching `~/Documents/Antigravity/`.
