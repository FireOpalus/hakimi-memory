# Workspace Bus V1 (`clients.workspace_bus`)

Zero-dependency (Python 3.9+ stdlib only) local RAM-disk SQLite bus for **explicit-publish** multi-harness coordination (Antigravity, Codex, Claude, etc.) plus an aligned V2 remote Workspace Memory HTTP bridge.

> **Explicit-publish only**: V1 never auto-captures ambient CWD chat transcripts. Harnesses explicitly publish concise engineering cards (`decision`, `architecture`, `pitfall`, `handoff`, `review`, `status`, `question`, `note`) and path leases. Verbose `dialogue` entries are excluded from `brief` and default `promote`.

---

## Storage & Fail-Closed RAM-Disk Semantics

| Mode (`storage_mode`) | Trigger | Path | Write Behavior |
|---|---|---|---|
| `ramdisk` (default) | No `--bus-dir` / `HAKIMI_BUS_DIR` | `/Users/boiser/.gemini/antigravity/.ramdisk_mnt/workspace_bus` | Writes **fail closed** (`code: "ramdisk_unavailable"`, exit `1`) if RAM disk mount is missing or a symlink. Reads (`status`, `brief`, `read`, `leases`) succeed read-only and report `ramdisk_available: false`, `writable: false`. |
| `disk_fallback` | `--allow-disk-fallback` or `HAKIMI_BUS_ALLOW_DISK_FALLBACK=1` when RAM disk is unavailable | `/tmp/hakimi_workspace_bus` | Writes allowed on disk; surfaced explicitly via `storage_mode: "disk_fallback"`. |
| `explicit_dir` | `--bus-dir <dir>` or `HAKIMI_BUS_DIR=<dir>` | `<dir>` | Writes allowed in the explicit directory. |

Security invariants:
- Per-workspace SQLite filename: `<full_64_hex_sha256(workspace_id)>.sqlite3` (matches V2).
- Enforced permissions: `0700` directory, `0600` DB + `-wal`/`-shm` sidecars; symlinks rejected (`dir`, non-system `parent`, `db`, sidecars, `O_NOFOLLOW`).
- SQLite `WAL` mode, `busy_timeout=5000`, `BEGIN IMMEDIATE` write transactions, `BEGIN` snapshot reads.
- All `summary`, `body`, `intent`, `refs`, and `tags` are credential-redacted (`[REDACTED]` / `[REDACTED_PRIVATE_KEY]`) before writing to SQLite.

---

## Canonical `workspace_id` Rules

Precedence: `--workspace-id` > `HAKIMI_WORKSPACE_ID` > git `origin` remote > `local:<safe-basename>:<sha256(realpath)[:12]>`.

- **Git `origin` supplies a default suggestion only — never an authorization grant.**
- **Platform-aware case normalization**:
  - Hostname is always lowercased (credentials, default ports, query/fragment, and `.git` stripped).
  - Repo path is lowercased **only** for canonically case-insensitive hosts (`github.com`, `bitbucket.org`).
  - Repo path case is **preserved verbatim** for all other git hosts (e.g. self-hosted GitLab/Gitea/custom SSH) and `local:` IDs.
- Strict validator (aligned with V2): length `2..160`, starts with alphanumeric, chars `[A-Za-z0-9._:/-]`, forbids `..`, `.` path segments, `//`, `::`, leading/trailing `/` or `:`, backslashes, whitespace, and control chars.

---

## Lease Ownership, Multi-Instance Conflicts & Crash Recovery

- Every `claim` binds to `(harness, instance_id)` and issues a random opaque `lease_token` (`secrets.token_urlsafe(32)`).
  - Only `sha256(lease_token)` is stored in `token_hash`.
  - `lease_token` is returned **once** in the `claim` response and is **never** exposed in `leases` or `brief`.
- If `--instance-id` is omitted, each `claim` gets a fresh unique `instance_id` (`<harness>:<rand12>`), so two separate processes of the **same** harness (e.g. two Codex runs) conflict atomically on overlapping parent/child paths (`src/` vs `src/a.py`, `.`, `*`), while sibling prefixes (`src` vs `src2`, `src/a.py` vs `src/b.py`) do not conflict.
- Re-claiming the exact same `(instance_id, paths, worktree)` requires `--lease-token` (or `--force`).
- `renew` and `release` verify `hmac.compare_digest(sha256(lease_token), token_hash)` unless `--force` is passed.
- Pass `--pid <long_lived_pid>` when claiming from a persistent worker/harness process; same-host dead PIDs (`ESRCH` only, never `EPERM` or other hosts) and expired TTL leases are automatically reclaimed during `claim`, `leases`, and `brief`.

---

## CLI Contract (`temp-workspace` / `python3 -m clients.workspace_bus`)

Global flags (accepted before or after subcommand):
- `--json` — machine-readable JSON output (default is compact markdown)
- `--workspace-id <id>` — explicit canonical workspace ID
- `--bus-dir <path>` — explicit storage directory (`explicit_dir` mode)
- `--cwd <path>` — directory for default workspace ID resolution
- `--allow-disk-fallback` — explicitly allow `/tmp/hakimi_workspace_bus` when RAM disk is unavailable

Exit codes:
- `0` — success
- `1` — validation error, `ramdisk_unavailable`, `invalid_lease_token`, SQLite/IO error, or V2 HTTP failure
- `2` — `claim` rejected due to active lease conflict (JSON includes structured `conflicts` list)

### Subcommands

| Subcommand | Purpose | Key Flags |
|---|---|---|
| `workspace-id` | Show canonical ID, DB path, `storage_mode`, `ramdisk_available` | global flags |
| `status` | Show `storage_mode`, `ramdisk_available`, `writable`, `db_exists`, `host_id` | global flags |
| `brief` | Session-start briefing (storage mode + active leases + high-signal cards + counts) | `--limit 12` |
| `post` | Explicitly publish a redacted card (idempotent per workspace on `--dedupe-key`) | `--harness`, `--kind`, `--summary`, `--body`, `--body-file`, `--file`, `--commit-sha`, `--ref`, `--conversation-id`, `--tag`, `--dedupe-key` |
| `read` | Chronological cursor read (`seq > since`) | `--since 0`, `--limit 30`, `--kind`, `--harness`, `--unpromoted-only` |
| `claim` | Acquire path-prefix lease; returns `lease_token` once | `--harness`, `--path`/positional paths, `--instance-id`, `--pid`, `--lease-token`, `--ttl 1800`, `--worktree`, `--branch`, `--intent`, `--force` |
| `renew` | Extend active lease TTL | `<lease_id>` / `--lease-id`, `--lease-token`, `--ttl 1800`, `--force` |
| `release` | Release active lease(s) | `--lease-id`, `--lease-token`, `--instance-id`, `--harness`, `--force` |
| `leases` | List active leases (never prints tokens) | `--include-expired` |
| `prune` | Remove aged messages/inactive leases and cap retention | `--max-messages 500`, `--max-age-days 7` |
| `promote` | Push unpromoted V1 cards to V2 `POST /v1/workspaces/entries` | `--dry-run`, `--limit 50`, `--kind`, `--url`, `--token-file` |
| `pull` | Read V2 `brief`, `entries`, or `recall` (read-only, never writes to V1) | `--dry-run`, `--entries`, `--after-seq`, `--query`, `--kind`, `--harness`, `--limit`, `--url`, `--token-file` |
| `dialogue` | Read full transparent workspace dialogue turns (local RAM disk or `--remote` DX4600 V2) | `--since 0`, `--limit 10`, `--harness`, `--remote`, `--url`, `--token-file`, `--owner-token` |

### V2 Remote Bridge Contract (`promote` / `pull`)

- Fixed endpoints (workspace ID is **never** placed in URL or query params):
  - `POST /v1/workspaces/entries`
  - `GET /v1/workspaces/entries`
  - `GET /v1/workspaces/brief`
  - `POST /v1/workspaces/recall`
  - `POST /v1/workspaces/entries/{entry_id}/supersede`
- Required headers:
  - `X-Hakimi-Workspace: <canonical_workspace_id>`
  - `Authorization: Bearer <token>`
- Credentials are read from `HAKIMI_WORKSPACE_TOKEN` or `--token-file <path>` (intentionally no `--token` CLI flag so secrets never enter argv/history). Base URL comes from `HAKIMI_WORKSPACE_URL` or `--url`.

---

## Minimal Examples

```bash
# 1. Check storage mode and resolved workspace ID
python3 -m clients.workspace_bus status --json
python3 -m clients.workspace_bus brief

# 2. Claim a path lease (save lease_id + lease_token from JSON output)
CLAIM=$(python3 -m clients.workspace_bus claim \
  --harness codex \
  --instance-id codex-session-1 \
  --pid $$ \
  --path clients/workspace_bus/ \
  --branch feat/bus \
  --intent "Implement V1 phase 2" \
  --json)
LEASE_ID=$(python3 -c 'import json,sys; print(json.load(sys.stdin)["lease"]["lease_id"])' <<< "$CLAIM")
LEASE_TOK=$(python3 -c 'import json,sys; print(json.load(sys.stdin)["lease_token"])' <<< "$CLAIM")

# 3. Publish an idempotent handoff card
python3 -m clients.workspace_bus post \
  --harness codex \
  --kind handoff \
  --summary "V1 CLI and tests passing" \
  --file clients/workspace_bus/cli.py \
  --dedupe-key "codex:handoff:v1-p2" \
  --json

# 4. Renew and release using the opaque lease_token
python3 -m clients.workspace_bus renew --lease-id "$LEASE_ID" --lease-token "$LEASE_TOK" --ttl 1800 --json
python3 -m clients.workspace_bus release --lease-id "$LEASE_ID" --lease-token "$LEASE_TOK" --json

# 5. Promote high-signal V1 cards to V2 / pull remote V2 brief
python3 -m clients.workspace_bus promote --dry-run --json
HAKIMI_WORKSPACE_URL="https://memory.example.com" \
  python3 -m clients.workspace_bus promote --token-file ~/.config/hakimi/ws.token --json
HAKIMI_WORKSPACE_URL="https://memory.example.com" \
  python3 -m clients.workspace_bus pull --token-file ~/.config/hakimi/ws.token --json
```

### Optional MCP Stdio Server

Exposes `bus_brief`, `bus_post`, `bus_read`, `bus_claim`, `bus_renew`, `bus_release` over newline-delimited JSON-RPC 2.0 stdio:

```bash
python3 -m clients.workspace_bus.mcp_server
```
