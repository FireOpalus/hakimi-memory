"""Unit, security, CLI, V2 bridge, and MCP tests for Workspace Bus V1 (Phase 2)."""

from __future__ import annotations

import hashlib
import io
import json
import os
import sqlite3
import stat
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from clients.workspace_bus import (  # noqa: E402
    REDACTED,
    REDACTED_PRIVATE_KEY,
    WORKSPACE_HEADER,
    RamdiskUnavailableError,
    V2BridgeConfig,
    V2BridgeError,
    V2WorkspaceBridge,
    WorkspaceBus,
    build_local_workspace_id,
    db_filename_for_workspace,
    load_token_from_file,
    normalize_git_remote,
    normalize_scope_path,
    paths_overlap,
    redact_text,
    resolve_bus_dir,
    resolve_bus_storage,
    resolve_workspace_id,
    validate_workspace_id,
)
from clients.workspace_bus import store as bus_store  # noqa: E402
from clients.workspace_bus.cli import run_cli  # noqa: E402
from clients.workspace_bus.mcp_server import WorkspaceBusMcpServer  # noqa: E402

# ---------------------------------------------------------------------------
# 1. Canonical Workspace ID tests (platform-aware case rules)
# ---------------------------------------------------------------------------


class TestWorkspaceId:
    @pytest.mark.parametrize(
        ("url", "expected"),
        [
            # Case-insensitive platforms: github.com & bitbucket.org lowercase host + path
            ("git@GitHub.COM:FireOpalus/Hakimi-Memory.git", "github.com/fireopalus/hakimi-memory"),
            (
                "https://github.com/FireOpalus/Hakimi-Memory.git",
                "github.com/fireopalus/hakimi-memory",
            ),
            ("https://github.com/FireOpalus/Hakimi-Memory/", "github.com/fireopalus/hakimi-memory"),
            (
                "https://alice:supersecret@github.com/FireOpalus/Hakimi-Memory.git",
                "github.com/fireopalus/hakimi-memory",
            ),
            (
                "https://ghp_secret1234567890abcdef@github.com/FireOpalus/Hakimi-Memory.git",
                "github.com/fireopalus/hakimi-memory",
            ),
            (
                "ssh://git@github.com:22/FireOpalus/Hakimi-Memory.git",
                "github.com/fireopalus/hakimi-memory",
            ),
            ("git@BitBucket.org:MyTeam/MyRepo.git", "bitbucket.org/myteam/myrepo"),
            # Other git hosts: lowercase host ONLY, preserve exact path case
            (
                "https://Git.Corp.Local:8443/Group/Sub/Repo.git?foo=1#main",
                "git.corp.local:8443/Group/Sub/Repo",
            ),
            (
                "git@GitLab.Example.com:Team/Nested/Project.git",
                "gitlab.example.com/Team/Nested/Project",
            ),
            ("https://GitLab.com/Org/CaseRepo.git", "gitlab.com/Org/CaseRepo"),
        ],
    )
    def test_normalize_git_remote(self, url: str, expected: str) -> None:
        assert normalize_git_remote(url) == expected

    def test_case_sensitive_hosts_do_not_collapse_distinct_repos(self) -> None:
        upper = normalize_git_remote("git@gitlab.corp.internal:Team/Alpha.git")
        lower = normalize_git_remote("git@gitlab.corp.internal:team/alpha.git")
        assert upper == "gitlab.corp.internal/Team/Alpha"
        assert lower == "gitlab.corp.internal/team/alpha"
        assert upper != lower
        assert db_filename_for_workspace(upper) != db_filename_for_workspace(lower)

    def test_validate_workspace_id_platform_canonicalization(self) -> None:
        assert (
            validate_workspace_id("GitHub.com/FireOpalus/Hakimi-Memory")
            == "github.com/fireopalus/hakimi-memory"
        )
        assert validate_workspace_id("BitBucket.org:443/Team/Repo") == "bitbucket.org:443/team/repo"
        assert (
            validate_workspace_id("GitLab.Example.com:8443/Team/Repo")
            == "gitlab.example.com:8443/Team/Repo"
        )
        assert validate_workspace_id("local:My-Repo:a1b2c3d4e5f6") == "local:My-Repo:a1b2c3d4e5f6"
        assert db_filename_for_workspace(
            "GitHub.com/FireOpalus/Hakimi-Memory"
        ) == db_filename_for_workspace("github.com/fireopalus/hakimi-memory")

    @pytest.mark.parametrize(
        "url",
        [
            "",
            "file:///Users/boiser/repo",
            "/Users/boiser/repo",
            "C:\\repo\\project",
            "https://github.com/../etc/passwd",
            "https://github.com/",
        ],
    )
    def test_normalize_git_remote_rejects_non_remote(self, url: str) -> None:
        assert normalize_git_remote(url) is None

    @pytest.mark.parametrize(
        "bad_id",
        [
            "",
            "a",
            ".",
            "..",
            "../escape",
            "a/../b",
            "github.com/org/./repo",
            "a/.",
            "./a",
            "local::abc",
            "local:abc:",
            ":local:abc",
            "/leading",
            "trailing/",
            "a//b",
            "a\\b",
            "has space",
            "ctrl\x00char",
            "new\nline",
            "query?x=1",
            "frag#1",
            "-leading-dash",
            "a" * 161,
        ],
    )
    def test_validate_workspace_id_rejects_invalid(self, bad_id: str) -> None:
        with pytest.raises(ValueError):
            validate_workspace_id(bad_id)

    def test_explicit_and_env_override_precedence(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        monkeypatch.setenv("HAKIMI_WORKSPACE_ID", "github.com/env/repo")
        assert resolve_workspace_id(cwd=tmp_path) == "github.com/env/repo"
        assert (
            resolve_workspace_id(cwd=tmp_path, workspace_id="github.com/arg/repo")
            == "github.com/arg/repo"
        )
        monkeypatch.setenv("HAKIMI_WORKSPACE_ID", "../bad")
        with pytest.raises(ValueError):
            resolve_workspace_id(cwd=tmp_path)

    def test_git_repo_and_local_fallback_preserves_case(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        monkeypatch.delenv("HAKIMI_WORKSPACE_ID", raising=False)

        # Non-git dir -> local:<safe-basename>:<sha256[:12]> preserving case
        plain = tmp_path / "My Project!"
        plain.mkdir()
        ws_plain = resolve_workspace_id(cwd=plain)
        assert ws_plain.startswith("local:My-Project:")
        assert len(ws_plain.split(":")[-1]) == 12
        assert ws_plain == build_local_workspace_id(plain)

        # Git repo without origin remote -> local fallback anchored at git root even from subdir
        repo = tmp_path / "Demo_Repo"
        sub = repo / "nested" / "dir"
        sub.mkdir(parents=True)
        subprocess.run(["git", "init", "-q"], cwd=str(repo), check=True)
        ws_root = resolve_workspace_id(cwd=repo)
        ws_sub = resolve_workspace_id(cwd=sub)
        assert ws_root == ws_sub == build_local_workspace_id(repo)
        assert ws_root.startswith("local:Demo_Repo:")

        # Adding GitHub origin remote lowercases host + path
        subprocess.run(
            ["git", "remote", "add", "origin", "https://tok:pass@github.com/Org/Demo-Repo.git"],
            cwd=str(repo),
            check=True,
        )
        assert resolve_workspace_id(cwd=sub) == "github.com/org/demo-repo"


# ---------------------------------------------------------------------------
# 2. Storage, RAM-disk fail-closed, full SHA-256, permissions, symlink checks
# ---------------------------------------------------------------------------


class TestStorageSecurity:
    def test_ramdisk_fail_closed_and_explicit_disk_fallback(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        monkeypatch.delenv("HAKIMI_BUS_DIR", raising=False)
        monkeypatch.delenv("HAKIMI_BUS_ALLOW_DISK_FALLBACK", raising=False)
        missing_mnt = tmp_path / "missing_ramdisk_mnt"
        fake_fallback = tmp_path / "disk_fallback_dir"
        monkeypatch.setattr(bus_store, "DEFAULT_RAMDISK_MNT", missing_mnt)
        monkeypatch.setattr(bus_store, "FALLBACK_BUS_DIR", fake_fallback)

        # Default fails closed when RAM disk is unavailable (even with whitespace HAKIMI_BUS_DIR)
        monkeypatch.setenv("HAKIMI_BUS_DIR", "   ")
        with pytest.raises(RamdiskUnavailableError) as exc_info:
            resolve_bus_dir()
        assert exc_info.value.code == "ramdisk_unavailable"
        monkeypatch.delenv("HAKIMI_BUS_DIR", raising=False)

        # WorkspaceBus stays read-only, creates NO files, fails closed on ALL writes
        bus = WorkspaceBus(workspace_id="github.com/org/repo")
        assert bus.storage_mode == "ramdisk"
        assert bus.ramdisk_available is False
        assert bus.writable is False
        assert not missing_mnt.exists()
        assert not fake_fallback.exists()

        st = bus.status()
        assert st["storage_mode"] == "ramdisk"
        assert st["ramdisk_available"] is False
        assert st["writable"] is False
        assert st["db_exists"] is False

        br = bus.brief()
        assert br["storage_mode"] == "ramdisk"
        assert br["ramdisk_available"] is False
        assert br["writable"] is False
        assert br["cards"] == []
        assert bus.read()["messages"] == []
        assert bus.leases() == []

        with pytest.raises(RamdiskUnavailableError):
            bus.post("codex", "status", "blocked write")
        with pytest.raises(RamdiskUnavailableError):
            bus.claim("codex", ["src/"])
        with pytest.raises(RamdiskUnavailableError):
            bus.renew("lease_1")
        with pytest.raises(RamdiskUnavailableError):
            bus.release(harness="codex", force=True)
        with pytest.raises(RamdiskUnavailableError):
            bus.mark_promoted(["msg_1"])
        with pytest.raises(RamdiskUnavailableError):
            bus.prune()
        assert not missing_mnt.exists()

        # Symlink mount point is also treated as unavailable (fails closed)
        target = tmp_path / "other"
        target.mkdir()
        sym_mnt = tmp_path / "sym_mnt"
        sym_mnt.symlink_to(target)
        monkeypatch.setattr(bus_store, "DEFAULT_RAMDISK_MNT", sym_mnt)
        with pytest.raises(RamdiskUnavailableError):
            resolve_bus_dir()

        # Explicit opt-in via allow_disk_fallback=True works and reports disk_fallback
        assert resolve_bus_dir(allow_disk_fallback=True) == fake_fallback
        fb_bus = WorkspaceBus(workspace_id="github.com/org/repo", allow_disk_fallback=True)
        assert fb_bus.storage_mode == "disk_fallback"
        assert fb_bus.ramdisk_available is False
        assert fb_bus.writable is True
        assert fb_bus.post("codex", "status", "on disk fallback")["posted"] is True
        assert fb_bus.brief()["storage_mode"] == "disk_fallback"

        # Env opt-in works too
        monkeypatch.setenv("HAKIMI_BUS_ALLOW_DISK_FALLBACK", "1")
        path, mode, ok = resolve_bus_storage()
        assert (path, mode, ok) == (fake_fallback, "disk_fallback", False)

        # Available RAM disk mount takes precedence
        real_mnt = tmp_path / "real_ramdisk_mnt"
        real_mnt.mkdir()
        monkeypatch.setattr(bus_store, "DEFAULT_RAMDISK_MNT", real_mnt)
        monkeypatch.delenv("HAKIMI_BUS_ALLOW_DISK_FALLBACK", raising=False)
        ram_bus = WorkspaceBus(workspace_id="github.com/org/repo")
        assert ram_bus.storage_mode == "ramdisk"
        assert ram_bus.ramdisk_available is True
        assert ram_bus.bus_dir == real_mnt / "workspace_bus"
        assert ram_bus.post("codex", "status", "on ramdisk")["posted"] is True

        # Mid-life unmount fails closed instead of recreating a directory under missing mount
        monkeypatch.setattr(bus_store, "DEFAULT_RAMDISK_MNT", tmp_path / "unmounted_now")
        with pytest.raises(RamdiskUnavailableError):
            ram_bus.post("codex", "status", "after unmount")

        # Explicit bus_dir / HAKIMI_BUS_DIR sets explicit_dir mode
        env_dir = tmp_path / "env_bus"
        arg_dir = tmp_path / "arg_bus"
        monkeypatch.setenv("HAKIMI_BUS_DIR", str(env_dir))
        assert resolve_bus_storage()[1] == "explicit_dir"
        assert resolve_bus_dir(arg_dir) == arg_dir

    def test_full_sha256_filename_permissions_and_wal(self, tmp_path: Path) -> None:
        bus_dir = tmp_path / "bus"
        bus_dir.mkdir(mode=0o755)
        ws_id = "github.com/fireopalus/hakimi-memory"
        bus = WorkspaceBus(workspace_id=ws_id, bus_dir=bus_dir)

        expected_hash = hashlib.sha256(ws_id.encode("utf-8")).hexdigest()
        expected_name = f"{expected_hash}.sqlite3"
        assert len(expected_hash) == 64
        assert db_filename_for_workspace(ws_id) == expected_name
        assert bus.db_path == bus_dir / expected_name
        assert bus.storage_mode == "explicit_dir"

        assert stat.S_IMODE(os.lstat(bus_dir).st_mode) == 0o700
        assert stat.S_IMODE(os.lstat(bus.db_path).st_mode) == 0o600

        bus.post("codex", "status", "checking WAL")
        conn = sqlite3.connect(str(bus.db_path))
        try:
            mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
            assert str(mode).lower() == "wal"
        finally:
            conn.close()

        wal_path = Path(f"{bus.db_path}-wal")
        if wal_path.exists():
            assert stat.S_IMODE(os.lstat(wal_path).st_mode) == 0o600

    def test_symlink_rejection_dir_parent_db_and_wal(self, tmp_path: Path) -> None:
        real_dir = tmp_path / "real"
        real_dir.mkdir()

        # 1. Symlink bus_dir rejected
        sym_dir = tmp_path / "sym_bus"
        sym_dir.symlink_to(real_dir)
        with pytest.raises(ValueError, match="symlink_forbidden"):
            WorkspaceBus(workspace_id="test/ws", bus_dir=sym_dir)

        # 2. Symlink parent of bus_dir rejected
        with pytest.raises(ValueError, match="symlink_forbidden"):
            WorkspaceBus(workspace_id="test/ws", bus_dir=sym_dir / "child")

        # 3. Pre-existing symlink DB file rejected
        bus_dir = tmp_path / "safe_bus"
        bus_dir.mkdir(mode=0o700)
        victim = tmp_path / "victim.sqlite3"
        victim.write_text("do not touch", encoding="utf-8")
        db_file = bus_dir / db_filename_for_workspace("test/ws")
        db_file.symlink_to(victim)
        with pytest.raises(ValueError, match="symlink_forbidden"):
            WorkspaceBus(workspace_id="test/ws", bus_dir=bus_dir)

        # 4. Post-init symlink swap on DB file rejected
        bus_dir2 = tmp_path / "safe_bus2"
        bus = WorkspaceBus(workspace_id="test/ws", bus_dir=bus_dir2)
        bus.db_path.unlink()
        bus.db_path.symlink_to(victim)
        with pytest.raises(ValueError, match="symlink_forbidden"):
            bus.post("codex", "status", "should fail")

        # 5. Symlink WAL sidecar rejected
        bus_dir3 = tmp_path / "safe_bus3"
        bus3 = WorkspaceBus(workspace_id="test/ws", bus_dir=bus_dir3)
        wal = Path(f"{bus3.db_path}-wal")
        if wal.exists():
            wal.unlink()
        wal.symlink_to(victim)
        with pytest.raises(ValueError, match="symlink_forbidden"):
            bus3.read()

    def test_concurrent_posts_and_claims(self, tmp_path: Path) -> None:
        bus = WorkspaceBus(workspace_id="test/concurrent", bus_dir=tmp_path / "bus")
        errors: list[Exception] = []

        def worker(idx: int) -> None:
            try:
                bus.post(f"agent-{idx}", "status", f"msg {idx}", dedupe_key=f"k-{idx}")
            except Exception as exc:  # pragma: no cover - failure capture
                errors.append(exc)

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(12)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        assert not errors
        res = bus.read(limit=50)
        assert res["count"] == 12


# ---------------------------------------------------------------------------
# 3. Credential redaction
# ---------------------------------------------------------------------------


class TestRedaction:
    def test_redact_all_secret_categories(self) -> None:
        pem = (
            "-----BEGIN RSA PRIVATE KEY-----\n"
            "MIIEpAIBAAKCAQEAnFakeKeyBody1234567890abcdef\n"
            "-----END RSA PRIVATE KEY-----"
        )
        sample = (
            "key1=sk-proj-1234567890abcdefXYZ\n"
            "google=AIzaSyA1234567890abcdefghijkLMN\n"
            "gh1=ghp_1234567890abcdef1234567890\n"
            "gh2=github_pat_11ABCDEF1234567890_abcdef\n"
            "aws=AKIAIOSFODNN7EXAMPLE\n"
            "slack=xoxb-1234567890-abcdef123456\n"
            "Authorization: Bearer super_secret_token_999\n"
            "Bearer eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.signaturevalue123\n"
            "db=postgres://admin:hunter2@db.local:5432/app?api_key=myapikey123&ssl=true\n"
            'json={"password": "my secret pass", "token": "tok_987654", "secret": "s3cr3t"}\n'
            f"{pem}\n"
            "prose: the bearer of good news uses git@github.com:org/repo and use_token=true"
        )
        redacted = redact_text(sample)

        for secret in (
            "sk-proj-1234567890abcdefXYZ",
            "AIzaSyA1234567890abcdefghijkLMN",
            "ghp_1234567890abcdef1234567890",
            "github_pat_11ABCDEF1234567890_abcdef",
            "AKIAIOSFODNN7EXAMPLE",
            "xoxb-1234567890-abcdef123456",
            "super_secret_token_999",
            "eyJhbGciOiJIUzI1NiJ9",
            "admin:hunter2",
            "myapikey123",
            "my secret pass",
            "tok_987654",
            "s3cr3t",
            "MIIEpAIBAAKCAQEAnFakeKeyBody1234567890abcdef",
        ):
            assert secret not in redacted

        assert REDACTED in redacted
        assert REDACTED_PRIVATE_KEY in redacted
        assert "&ssl=true" in redacted
        assert "the bearer of good news" in redacted
        assert "git@github.com:org/repo" in redacted
        assert "use_token=true" in redacted
        assert redact_text(redacted) == redacted

    def test_redact_indented_and_short_tail_truncated_pem(self) -> None:
        indented_pem = (
            "  -----BEGIN RSA PRIVATE KEY-----\n"
            "  MIIEpAIBAAKCAQEAnFakeKeyBody1234567890abcdef\n"
            "  ABCD==\n"
            "Keep this normal prose line"
        )
        redacted = redact_text(indented_pem)
        assert "MIIEpAIBAAKCAQEAnFakeKeyBody1234567890abcdef" not in redacted
        assert "ABCD==" not in redacted
        assert REDACTED_PRIVATE_KEY in redacted
        assert "Keep this normal prose line" in redacted
        assert redact_text(redacted) == redacted

        underscored_label = (
            "-----BEGIN EC_RSA-PRIVATE KEY-----\n"
            "  Proc-Type: 4,ENCRYPTED\n"
            "  b3BlbnNzaC1rZXktdjEAAAAABG5vbmU=\n"
            "  XY12"
        )
        redacted2 = redact_text(underscored_label)
        assert "b3BlbnNzaC1rZXktdjEAAAAABG5vbmU=" not in redacted2
        assert "XY12" not in redacted2
        assert REDACTED_PRIVATE_KEY in redacted2

    def test_store_redacts_before_persisting_to_sqlite(self, tmp_path: Path) -> None:
        bus = WorkspaceBus(workspace_id="test/redact", bus_dir=tmp_path / "bus")
        s1 = "sk-live-secret1234567890abcd"
        s2 = "ghp_secretToken9876543210abcd"
        s3 = "hunter2pass"

        post_res = bus.post(
            "antigravity",
            "note",
            f"Summary leaking {s1}",
            body=f"URL https://alice:{s3}@git.example.com/r and {s2}",
        )
        assert s1 not in post_res["message"]["summary"]
        assert s2 not in post_res["message"]["body"]
        assert s3 not in post_res["message"]["body"]

        claim_res = bus.claim(
            "codex",
            ["src/"],
            intent=f"Auth check with Bearer {s1} password={s3}",
        )
        assert claim_res["claimed"] is True
        assert s1 not in claim_res["lease"]["intent"]
        assert s3 not in claim_res["lease"]["intent"]

        raw_bytes = bus.db_path.read_bytes()
        wal = Path(f"{bus.db_path}-wal")
        if wal.exists():
            raw_bytes += wal.read_bytes()
        for secret in (s1, s2, s3):
            assert secret.encode("utf-8") not in raw_bytes


# ---------------------------------------------------------------------------
# 4. Messages, dedupe idempotency, bounds, brief, promote, prune
# ---------------------------------------------------------------------------


class TestMessagesAndBrief:
    def test_post_dedupe_read_promote_and_brief(self, tmp_path: Path) -> None:
        bus = WorkspaceBus(workspace_id="test/messages", bus_dir=tmp_path / "bus")

        r1 = bus.post(
            "antigravity",
            "decision",
            "Use SQLite WAL on RAM disk",
            body="Fast local multi-harness bus",
            files=["clients/workspace_bus/store.py"],
            tags=["v1", "architecture"],
            dedupe_key="dec-wal-1",
            now=1000.0,
        )
        assert r1["posted"] is True
        assert r1["duplicate"] is False
        msg1 = r1["message"]

        # Idempotent duplicate
        r1_dup = bus.post(
            "antigravity",
            "decision",
            "Different summary ignored on dup",
            dedupe_key="dec-wal-1",
            now=1001.0,
        )
        assert r1_dup["posted"] is False
        assert r1_dup["duplicate"] is True
        assert r1_dup["message"]["id"] == msg1["id"]
        assert r1_dup["message"]["seq"] == msg1["seq"]

        r2 = bus.post("codex", "note", "Scratch note", now=1002.0)
        r3 = bus.post("claude", "handoff", "Ready for review", now=1003.0)
        bus.post("codex", "question", "Any schema edits?", now=1004.0)

        all_msgs = bus.read(since=0, limit=2)
        assert all_msgs["count"] == 2
        assert all_msgs["has_more"] is True
        assert all_msgs["cursor"] == 4
        next_page = bus.read(since=all_msgs["messages"][-1]["seq"], limit=10)
        assert next_page["count"] == 2
        assert next_page["has_more"] is False

        codex_only = bus.read(harness="codex")
        assert [m["kind"] for m in codex_only["messages"]] == ["note", "question"]

        handoffs = bus.read(kind="handoff")
        assert len(handoffs["messages"]) == 1
        assert handoffs["messages"][0]["id"] == r3["message"]["id"]

        bus.claim("codex", ["clients/workspace_bus/"], intent="Building V1", now=1005.0)
        brief = bus.brief(limit=12, now=1006.0)
        assert brief["storage_mode"] == "explicit_dir"
        assert isinstance(brief["ramdisk_available"], bool)
        assert brief["cursor"] == 4
        assert brief["counts"]["total_messages"] == 4
        assert brief["unpromoted_count"] == 4
        assert brief["counts"]["active_leases"] == 1
        assert [c["kind"] for c in brief["cards"]] == ["handoff", "decision"]

        promo = bus.mark_promoted([msg1["id"], r2["message"]["id"]], promoted_at=1010.0)
        assert promo["updated"] == 2
        promo_again = bus.mark_promoted([msg1["id"]], promoted_at=1020.0)
        assert promo_again["updated"] == 0

        unpromoted = bus.read(unpromoted_only=True)
        assert unpromoted["count"] == 2
        brief2 = bus.brief(now=1025.0)
        assert brief2["unpromoted_count"] == 2

    def test_payload_bounds_and_validation(self, tmp_path: Path) -> None:
        bus = WorkspaceBus(workspace_id="test/bounds", bus_dir=tmp_path / "bus")
        with pytest.raises(ValueError):
            bus.post("codex", "invalid_kind", "hi")
        with pytest.raises(ValueError):
            bus.post("codex", "status", "   ")
        with pytest.raises(ValueError):
            bus.post("codex", "status", "x" * 501)
        with pytest.raises(ValueError):
            bus.post("codex", "status", "ok", body="y" * 65537)
        with pytest.raises(ValueError):
            bus.post("", "status", "ok")
        for bad_float in (float("nan"), float("inf"), float("-inf")):
            with pytest.raises(ValueError):
                bus.claim("codex", ["src/"], ttl=bad_float)
            with pytest.raises(ValueError):
                bus.prune(max_age_days=bad_float)
            with pytest.raises(ValueError):
                bus.post("codex", "status", "ok", now=bad_float)
        c = bus.claim("codex", ["src/"], ttl=60)
        assert c["claimed"] is True
        for bad_float in (float("nan"), float("inf"), float("-inf")):
            with pytest.raises(ValueError):
                bus.renew(c["lease"]["lease_id"], ttl=bad_float, lease_token=c["lease_token"])
        with pytest.raises(ValueError):
            bus.claim("codex", ["other/"], owner_pid=0)
        with pytest.raises(ValueError):
            bus.claim("codex", ["other/"], owner_pid=True)

    def test_prune_keeps_recent_and_active_leases(self, tmp_path: Path) -> None:
        bus = WorkspaceBus(workspace_id="test/prune", bus_dir=tmp_path / "bus")
        day = 86400.0
        now = 20 * day

        bus.post("codex", "status", "old 1", now=now - 10 * day)
        bus.post("codex", "status", "old 2", now=now - 8 * day)
        for i in range(4):
            bus.post("codex", "status", f"recent {i}", now=now - (3 - i) * 60)

        bus.claim("codex", ["old/"], ttl=60, now=now - 9 * day)
        active = bus.claim("antigravity", ["active/"], ttl=1800, now=now - 10)
        assert active["claimed"] is True

        pruned = bus.prune(max_messages=2, max_age_days=7, now=now)
        assert pruned["deleted_messages"] == 4
        assert pruned["remaining_messages"] == 2
        assert pruned["deleted_leases"] == 1
        assert pruned["remaining_leases"] == 1

        remaining = bus.read()
        assert [m["summary"] for m in remaining["messages"]] == ["recent 2", "recent 3"]
        active_leases = bus.leases(now=now)
        assert len(active_leases) == 1
        assert active_leases[0]["lease_id"] == active["lease"]["lease_id"]


# ---------------------------------------------------------------------------
# 5. Lease conflict matrix, instance_id, lease_token, crash recovery, migration
# ---------------------------------------------------------------------------


class TestLeaseConflictMatrix:
    @pytest.mark.parametrize(
        ("p1", "p2", "expected"),
        [
            ("src/", "src/a.py", True),
            ("src/a.py", "src/", True),
            ("src", "src/a/b.py", True),
            ("src", "src2", False),
            ("src/", "src2/a.py", False),
            ("src/a.py", "src/b.py", False),
            ("src/a.py", "src/a.py.bak", False),
            ("./src/a.py", "src/a.py", True),
            ("src\\a.py", "src/a.py", True),
            (".", "src/a.py", True),
            ("src/a.py", ".", True),
            ("*", "docs/readme.md", True),
            ("docs/readme.md", "*", True),
            (".", "*", True),
            ("src/*", "src/a.py", True),
            ("src/**", "src/sub/a.py", True),
            ("src/*", "src2/a.py", False),
        ],
    )
    def test_paths_overlap_matrix(self, p1: str, p2: str, expected: bool) -> None:
        assert paths_overlap(p1, p2) is expected

    @pytest.mark.parametrize("bad", ["", "   ", "../evil", "src/..", "src/../../x", "/"])
    def test_normalize_scope_path_rejects_invalid(self, bad: str) -> None:
        with pytest.raises(ValueError):
            normalize_scope_path(bad)

    def test_lease_tokens_multi_instance_and_lifecycle(self, tmp_path: Path) -> None:
        bus = WorkspaceBus(workspace_id="test/leases", bus_dir=tmp_path / "bus")
        t0 = 5000.0

        # Codex instance 1 claims src/
        c1 = bus.claim(
            "codex",
            ["src/"],
            ttl=600,
            worktree="/wt/codex",
            branch="feat/bus",
            intent="Editing store",
            instance_id="codex-inst-1",
            now=t0,
        )
        assert c1["claimed"] is True
        assert c1["conflicts"] == []
        assert c1["lease"]["paths"] == ["src"]
        assert c1["lease"]["instance_id"] == "codex-inst-1"
        tok1 = c1["lease_token"]
        assert isinstance(tok1, str) and len(tok1) >= 32

        # lease_token and token_hash NEVER appear in leases(), brief(), or raw SQLite bytes
        assert "lease_token" not in c1["lease"]
        assert "token_hash" not in c1["lease"]
        for item in bus.leases(now=t0 + 1):
            assert "lease_token" not in item and "token_hash" not in item
        br = bus.brief(now=t0 + 1)
        assert tok1 not in json.dumps(br)
        raw_db = bus.db_path.read_bytes()
        wal = Path(f"{bus.db_path}-wal")
        if wal.exists():
            raw_db += wal.read_bytes()
        assert tok1.encode("utf-8") not in raw_db

        # Same harness ("codex"), DIFFERENT instance_id conflicts on overlapping child path!
        c_same_harness_other_inst = bus.claim(
            "codex",
            ["src/a.py"],
            ttl=600,
            instance_id="codex-inst-2",
            now=t0 + 1,
        )
        assert c_same_harness_other_inst["claimed"] is False
        assert c_same_harness_other_inst["lease_token"] is None
        assert len(c_same_harness_other_inst["conflicts"]) == 1
        assert c_same_harness_other_inst["conflicts"][0]["instance_id"] == "codex-inst-1"

        # Same harness with omitted instance_id gets auto-generated unique ID -> also conflicts!
        c_auto = bus.claim("codex", ["src/b.py"], ttl=600, now=t0 + 1)
        assert c_auto["claimed"] is False

        # Sibling path src2/a.py by another harness succeeds
        c_sib = bus.claim("antigravity", ["src2/a.py"], ttl=600, now=t0 + 1)
        assert c_sib["claimed"] is True

        # Wildcard "." and "*" rejected against active leases
        assert bus.claim("claude", ["."], now=t0 + 3)["claimed"] is False
        assert bus.claim("claude", ["*"], now=t0 + 3)["claimed"] is False

        # Same instance_id re-claiming identical lease WITHOUT token rejected
        c1_re_no_tok = bus.claim(
            "codex",
            ["./src/"],
            ttl=900,
            worktree="/wt/codex",
            instance_id="codex-inst-1",
            now=t0 + 10,
        )
        assert c1_re_no_tok["claimed"] is False
        assert c1_re_no_tok["error"] == "invalid_lease_token"

        # Same instance_id re-claiming identical lease WITH matching token refreshes in-place
        c1_re = bus.claim(
            "codex",
            ["./src/"],
            ttl=900,
            worktree="/wt/codex",
            branch="feat/bus",
            intent="Updated intent",
            instance_id="codex-inst-1",
            lease_token=tok1,
            now=t0 + 10,
        )
        assert c1_re["claimed"] is True
        assert c1_re["forced"] is False
        assert c1_re["lease"]["lease_id"] == c1["lease"]["lease_id"]
        assert c1_re["lease"]["expires_at"] == t0 + 910
        assert c1_re["lease_token"] == tok1

        # Same instance_id claiming a DIFFERENT path set does not collide with itself
        c1_nested = bus.claim(
            "codex",
            ["src/a.py"],
            ttl=600,
            instance_id="codex-inst-1",
            now=t0 + 11,
        )
        assert c1_nested["claimed"] is True
        assert c1_nested["lease"]["lease_id"] != c1["lease"]["lease_id"]
        assert c1_nested["lease_token"] != tok1

        # Force=True overrides conflict while surfacing conflicts
        c_forced = bus.claim("claude", ["src/a.py"], ttl=300, force=True, now=t0 + 12)
        assert c_forced["claimed"] is True
        assert c_forced["forced"] is True
        assert len(c_forced["conflicts"]) >= 1
        tok_forced = c_forced["lease_token"]

        # Renew requires valid lease_token (unless force=True)
        rn_bad = bus.renew(c_forced["lease"]["lease_id"], ttl=500, lease_token="wrong", now=t0 + 20)
        assert rn_bad["renewed"] is False
        assert rn_bad["error"] == "invalid_lease_token"

        rn_ok = bus.renew(
            c_forced["lease"]["lease_id"], ttl=500, lease_token=tok_forced, now=t0 + 20
        )
        assert rn_ok["renewed"] is True
        assert rn_ok["lease"]["expires_at"] == t0 + 520

        # Release rejects missing/wrong token unless force=True
        rel_bad = bus.release(
            lease_id=c_forced["lease"]["lease_id"], lease_token="wrong", now=t0 + 25
        )
        assert rel_bad["released"] == 0
        assert rel_bad["error"] == "invalid_lease_token"

        # Mismatching harness selector releases nothing
        wrong_rel = bus.release(
            lease_id=c_forced["lease"]["lease_id"],
            harness="codex",
            lease_token=tok_forced,
            now=t0 + 25,
        )
        assert wrong_rel["released"] == 0

        # Releasing by lease_token releases only that token's lease
        rel_one = bus.release(harness="codex", lease_token=tok1, now=t0 + 26)
        assert rel_one["released"] == 1
        assert rel_one["lease_ids"] == [c1["lease"]["lease_id"]]

        # Force release frees remaining codex lease(s)
        rel_codex = bus.release(harness="codex", force=True, now=t0 + 30)
        assert rel_codex["released"] == 1

        # Renewing released lease fails cleanly
        rn_rel = bus.renew(c1["lease"]["lease_id"], ttl=300, lease_token=tok1, now=t0 + 31)
        assert rn_rel["renewed"] is False
        assert rn_rel["error"] == "lease_released"

        # After TTL expiry, claim reclaims expired leases and succeeds
        t_after = t0 + 1000
        assert bus.leases(include_expired=False, now=t_after) == []
        all_leases = bus.leases(include_expired=True, now=t_after)
        assert len(all_leases) >= 4
        assert any(item["expired"] for item in all_leases)

        rn_exp = bus.renew(
            c_forced["lease"]["lease_id"], ttl=300, lease_token=tok_forced, now=t_after
        )
        assert rn_exp["renewed"] is False
        assert rn_exp["error"] == "lease_expired"

        c_fresh = bus.claim("antigravity", ["src/a.py"], ttl=600, now=t_after)
        assert c_fresh["claimed"] is True
        assert c_fresh["conflicts"] == []

    def test_dead_pid_crash_recovery_safety(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        bus_dir = tmp_path / "pid_bus"
        bus_host_a = WorkspaceBus(workspace_id="test/pids", bus_dir=bus_dir, host_id="mac-a")
        bus_host_b = WorkspaceBus(workspace_id="test/pids", bus_dir=bus_dir, host_id="mac-b")
        t0 = 9000.0

        # PID 41001: dead (ESRCH), PID 41002: alive-but-EPERM, PID 41003: alive
        def fake_kill(pid: int, sig: int) -> None:
            if pid == 41001:
                raise ProcessLookupError(3, "No such process")
            if pid == 41002:
                raise PermissionError(1, "Operation not permitted")
            return None

        monkeypatch.setattr(os, "kill", fake_kill)

        c_dead = bus_host_a.claim("codex", ["dead/"], owner_pid=41001, ttl=1800, now=t0)
        c_eperm = bus_host_a.claim("codex", ["eperm/"], owner_pid=41002, ttl=1800, now=t0)
        c_remote = bus_host_b.claim("codex", ["remote/"], owner_pid=41001, ttl=1800, now=t0)
        assert c_dead["claimed"] and c_eperm["claimed"] and c_remote["claimed"]

        # From mac-a: dead same-host PID is reclaimed, EPERM & different-host leases survive!
        active = bus_host_a.leases(now=t0 + 5)
        active_ids = {item["lease_id"] for item in active}
        assert c_dead["lease"]["lease_id"] not in active_ids
        assert c_eperm["lease"]["lease_id"] in active_ids
        assert c_remote["lease"]["lease_id"] in active_ids

        # Another harness can now claim dead/ without conflict, while eperm/ and remote/ still block
        assert bus_host_a.claim("antigravity", ["dead/file.py"], now=t0 + 6)["claimed"] is True
        assert bus_host_a.claim("antigravity", ["eperm/file.py"], now=t0 + 6)["claimed"] is False
        assert bus_host_a.claim("antigravity", ["remote/file.py"], now=t0 + 6)["claimed"] is False

    def test_legacy_lease_schema_migration(self, tmp_path: Path) -> None:
        bus_dir = tmp_path / "legacy_bus"
        bus_dir.mkdir(mode=0o700)
        ws_id = "test/legacy-migration"
        db_path = bus_dir / db_filename_for_workspace(ws_id)

        # Create pre-Phase-2 leases table without instance_id/owner_pid/host_id/token_hash
        conn = sqlite3.connect(str(db_path))
        try:
            conn.execute(
                """
                CREATE TABLE leases (
                    lease_id TEXT PRIMARY KEY,
                    harness TEXT NOT NULL,
                    scope_paths_json TEXT NOT NULL,
                    worktree_path TEXT NOT NULL DEFAULT '',
                    branch TEXT NOT NULL DEFAULT '',
                    intent TEXT NOT NULL DEFAULT '',
                    claimed_at REAL NOT NULL,
                    expires_at REAL NOT NULL,
                    released_at REAL
                )
                """
            )
            conn.execute(
                """
                INSERT INTO leases VALUES (
                    'lease_old', 'codex', '["legacy/"]', '', 'main',
                    'old work', 100.0, 9999999999.0, NULL
                )
                """
            )
            conn.commit()
        finally:
            conn.close()
        os.chmod(db_path, 0o600)

        bus = WorkspaceBus(workspace_id=ws_id, bus_dir=bus_dir)
        active = bus.leases(now=200.0)
        assert len(active) == 1
        assert active[0]["lease_id"] == "lease_old"
        assert active[0]["instance_id"] == "lease_old"
        assert bus.claim("antigravity", ["legacy/a.py"], now=201.0)["claimed"] is False
        assert bus.release(lease_id="lease_old", force=True, now=202.0)["released"] == 1


# ---------------------------------------------------------------------------
# 6. Aligned V2 HTTP Bridge + CLI promote / pull against local mock HTTP server
# ---------------------------------------------------------------------------


class TestV2BridgeAndPromotePull:
    def test_v2_bridge_fixed_routes_and_cli_promote_pull(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        received: list[dict[str, Any]] = []

        class MockV2Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return None

            def _record_and_send(self, method: str) -> None:
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(length).decode("utf-8") if length else ""
                body = json.loads(raw) if raw else None
                parsed = urlsplit(self.path)
                received.append(
                    {
                        "method": method,
                        "path": parsed.path,
                        "query": parse_qs(parsed.query),
                        "workspace_header": self.headers.get(WORKSPACE_HEADER),
                        "authorization": self.headers.get("Authorization"),
                        "body": body,
                    }
                )
                if parsed.path == "/v1/workspaces/entries" and method == "POST":
                    resp: dict[str, Any] = {"recorded": True, "duplicate": False}
                elif parsed.path == "/v1/workspaces/entries" and method == "GET":
                    resp = {
                        "workspace_id": self.headers.get(WORKSPACE_HEADER),
                        "items": [{"seq": 1}],
                    }
                elif parsed.path == "/v1/workspaces/brief" and method == "GET":
                    resp = {
                        "workspace_id": self.headers.get(WORKSPACE_HEADER),
                        "active_decisions": [{"summary": "Use fixed V2 paths"}],
                    }
                elif parsed.path == "/v1/workspaces/recall" and method == "POST":
                    resp = {
                        "workspace_id": self.headers.get(WORKSPACE_HEADER),
                        "items": [{"summary": "Recalled hit"}],
                    }
                elif parsed.path.endswith("/supersede") and method == "POST":
                    resp = {"superseded": True}
                else:
                    self.send_response(404)
                    self.end_headers()
                    return

                encoded = json.dumps(resp).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(encoded)))
                self.end_headers()
                self.wfile.write(encoded)

            def do_GET(self) -> None:
                self._record_and_send("GET")

            def do_POST(self) -> None:
                self._record_and_send("POST")

        server = ThreadingHTTPServer(("127.0.0.1", 0), MockV2Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        base_url = f"http://127.0.0.1:{server.server_address[1]}"

        try:
            token_file = tmp_path / "ws.token"
            token_file.write_text("v2_secret_token_abc\n", encoding="utf-8")
            assert load_token_from_file(token_file) == "v2_secret_token_abc"

            sym_tok = tmp_path / "sym.token"
            sym_tok.symlink_to(token_file)
            with pytest.raises(V2BridgeError):
                load_token_from_file(sym_tok)

            bad_cfg = V2BridgeConfig(base_url="file:///etc/passwd", token="tok")
            with pytest.raises(V2BridgeError):
                bad_cfg.normalized_base_url()

            cfg = V2BridgeConfig.from_env(base_url=base_url, token_file=token_file)
            assert "v2_secret_token_abc" not in repr(cfg)

            ws_id = "gitlab.example.com/Team/Repo"
            bus_dir = tmp_path / "bus"
            bus = WorkspaceBus(workspace_id=ws_id, bus_dir=bus_dir)
            bus.post("codex", "decision", "Ship V1+V2 contract", dedupe_key="d1")
            bus.post("codex", "note", "Skip low-signal note")

            # CLI promote --dry-run (no HTTP call, no mark_promoted)
            out_dry = io.StringIO()
            rc_dry = run_cli(
                [
                    "promote",
                    "--bus-dir",
                    str(bus_dir),
                    "--workspace-id",
                    ws_id,
                    "--dry-run",
                    "--json",
                ],
                stdout=out_dry,
            )
            assert rc_dry == 0
            dry_data = json.loads(out_dry.getvalue())
            assert dry_data["dry_run"] is True
            assert dry_data["candidate_count"] == 1
            assert len(received) == 0

            # CLI promote (real mock HTTP)
            out_prom = io.StringIO()
            rc_prom = run_cli(
                [
                    "promote",
                    "--bus-dir",
                    str(bus_dir),
                    "--workspace-id",
                    ws_id,
                    "--url",
                    base_url,
                    "--token-file",
                    str(token_file),
                    "--json",
                ],
                stdout=out_prom,
            )
            assert rc_prom == 0
            prom_data = json.loads(out_prom.getvalue())
            assert prom_data["promoted_count"] == 1
            assert bus.read(unpromoted_only=True)["count"] == 1  # only note left unpromoted

            # CLI pull --dry-run (brief)
            out_pull_dry = io.StringIO()
            assert (
                run_cli(
                    [
                        "pull",
                        "--workspace-id",
                        ws_id,
                        "--url",
                        base_url,
                        "--dry-run",
                        "--json",
                    ],
                    stdout=out_pull_dry,
                )
                == 0
            )
            pull_dry = json.loads(out_pull_dry.getvalue())
            assert pull_dry["url"] == f"{base_url}/v1/workspaces/brief"
            assert pull_dry["headers"][WORKSPACE_HEADER] == ws_id
            assert "v2_secret_token_abc" not in out_pull_dry.getvalue()

            # CLI pull brief, entries, recall
            for extra in (
                [],
                ["--entries", "--after-seq", "0", "--limit", "10"],
                ["--query", "fixed paths", "--limit", "5"],
            ):
                buf = io.StringIO()
                rc = run_cli(
                    [
                        "pull",
                        "--workspace-id",
                        ws_id,
                        "--url",
                        base_url,
                        "--token-file",
                        str(token_file),
                        *extra,
                        "--json",
                    ],
                    stdout=buf,
                )
                assert rc == 0

            # supersede_entry + path traversal / colon rejection aligned with V2
            bridge = V2WorkspaceBridge(cfg)
            sup = bridge.supersede_entry(
                ws_id, "wse_1234", superseded_by="wse_5678", harness="codex"
            )
            assert sup["superseded"] is True
            for bad_entry_id in ("../evil", "..", "a..b", "a:b", "a/b"):
                with pytest.raises(ValueError):
                    bridge.supersede_entry(ws_id, bad_entry_id, superseded_by="wse_2")

            # Verify fixed paths & X-Hakimi-Workspace header (never workspace in URL/query)
            assert [r["path"] for r in received] == [
                "/v1/workspaces/entries",
                "/v1/workspaces/brief",
                "/v1/workspaces/entries",
                "/v1/workspaces/recall",
                "/v1/workspaces/entries/wse_1234/supersede",
            ]
            for req in received:
                assert req["workspace_header"] == ws_id
                assert req["authorization"] == "Bearer v2_secret_token_abc"
                assert ws_id not in req["path"]
                assert "workspace_id" not in req["query"]
                assert "workspace" not in req["query"]
        finally:
            server.shutdown()
            server.server_close()


# ---------------------------------------------------------------------------
# 7. CLI subprocess smoke tests
# ---------------------------------------------------------------------------


class TestCliSubprocess:
    def _run_cli(
        self, *args: str, env_extra: dict[str, str] | None = None
    ) -> subprocess.CompletedProcess[str]:
        env = os.environ.copy()
        env.pop("HAKIMI_WORKSPACE_ID", None)
        env.pop("HAKIMI_BUS_DIR", None)
        env.pop("HAKIMI_BUS_ALLOW_DISK_FALLBACK", None)
        if env_extra:
            env.update(env_extra)
        return subprocess.run(
            [sys.executable, "-m", "clients.workspace_bus", *args],
            cwd=str(REPO_ROOT),
            env=env,
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )

    def test_cli_full_roundtrip(self, tmp_path: Path) -> None:
        bus_dir = str(tmp_path / "cli_bus")
        ws = "github.com/fireopalus/bus-smoke"
        common = ["--bus-dir", bus_dir, "--workspace-id", ws]

        # workspace-id & status
        p_ws = self._run_cli("workspace-id", *common, "--json")
        assert p_ws.returncode == 0, p_ws.stderr
        ws_data = json.loads(p_ws.stdout)
        assert ws_data["workspace_id"] == ws
        assert ws_data["storage_mode"] == "explicit_dir"

        p_st = self._run_cli("status", *common, "--json")
        assert p_st.returncode == 0, p_st.stderr
        assert json.loads(p_st.stdout)["storage_mode"] == "explicit_dir"

        # post
        p_post = self._run_cli(
            "post",
            *common,
            "--harness",
            "codex",
            "--kind",
            "decision",
            "--summary",
            "CLI smoke test decision",
            "--file",
            "clients/workspace_bus/cli.py",
            "--dedupe-key",
            "cli-1",
            "--json",
        )
        assert p_post.returncode == 0, p_post.stderr
        assert json.loads(p_post.stdout)["posted"] is True

        # read
        p_read = self._run_cli("read", *common, "--since", "0", "--json")
        assert p_read.returncode == 0, p_read.stderr
        assert json.loads(p_read.stdout)["count"] == 1

        # claim (success -> returns lease_token once)
        p_claim = self._run_cli(
            "claim",
            *common,
            "--harness",
            "codex",
            "--instance-id",
            "codex-cli-1",
            "--path",
            "src/",
            "--intent",
            "Refactor",
            "--json",
        )
        assert p_claim.returncode == 0, p_claim.stderr
        claim_data = json.loads(p_claim.stdout)
        lease_id = claim_data["lease"]["lease_id"]
        lease_token = claim_data["lease_token"]
        assert lease_token

        # claim conflict (same harness, different instance -> exit code 2 + structured JSON)
        p_conf = self._run_cli(
            "claim",
            *common,
            "--harness",
            "codex",
            "--instance-id",
            "codex-cli-2",
            "src/a.py",
            "--json",
        )
        assert p_conf.returncode == 2
        conf_data = json.loads(p_conf.stdout)
        assert conf_data["claimed"] is False
        assert len(conf_data["conflicts"]) == 1

        # renew without token -> exit 1; with token -> exit 0
        p_renew_bad = self._run_cli("renew", *common, lease_id, "--ttl", "3600", "--json")
        assert p_renew_bad.returncode == 1
        assert json.loads(p_renew_bad.stdout)["error"] == "invalid_lease_token"

        p_renew = self._run_cli(
            "renew", *common, lease_id, "--lease-token", lease_token, "--ttl", "3600", "--json"
        )
        assert p_renew.returncode == 0, p_renew.stderr
        assert json.loads(p_renew.stdout)["renewed"] is True

        # leases (never leaks lease_token)
        p_leases = self._run_cli("leases", *common, "--json")
        assert p_leases.returncode == 0
        assert lease_token not in p_leases.stdout
        assert json.loads(p_leases.stdout)["count"] == 1

        # brief (markdown default, never leaks lease_token)
        p_brief_md = self._run_cli("brief", *common)
        assert p_brief_md.returncode == 0
        assert "## Workspace Bus:" in p_brief_md.stdout
        assert "CLI smoke test decision" in p_brief_md.stdout
        assert lease_token not in p_brief_md.stdout

        # release wrong token -> exit 1; right token -> exit 0
        p_rel_bad = self._run_cli(
            "release", *common, "--lease-id", lease_id, "--lease-token", "wrong", "--json"
        )
        assert p_rel_bad.returncode == 1
        assert json.loads(p_rel_bad.stdout)["error"] == "invalid_lease_token"

        p_rel = self._run_cli(
            "release", *common, "--lease-id", lease_id, "--lease-token", lease_token, "--json"
        )
        assert p_rel.returncode == 0
        assert json.loads(p_rel.stdout)["released"] == 1

        # prune
        p_prune = self._run_cli("prune", *common, "--max-messages", "10", "--json")
        assert p_prune.returncode == 0
        assert json.loads(p_prune.stdout)["remaining_messages"] == 1

        # NaN TTL rejected cleanly as JSON
        p_nan = self._run_cli(
            "claim", *common, "--harness", "codex", "--path", "src/", "--ttl", "nan", "--json"
        )
        assert p_nan.returncode == 1
        assert "error" in json.loads(p_nan.stdout)

        # Corrupt SQLite DB handled cleanly in CLI --json mode
        corrupt_dir = tmp_path / "corrupt_cli_bus"
        corrupt_dir.mkdir(mode=0o700)
        corrupt_db = corrupt_dir / db_filename_for_workspace(ws)
        corrupt_db.write_bytes(b"not a valid sqlite database")
        os.chmod(corrupt_db, 0o600)
        p_corrupt = self._run_cli(
            "brief", "--bus-dir", str(corrupt_dir), "--workspace-id", ws, "--json"
        )
        assert p_corrupt.returncode == 1
        assert "error" in json.loads(p_corrupt.stdout)

    def test_cli_ramdisk_unavailable_error_code(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        monkeypatch.delenv("HAKIMI_BUS_DIR", raising=False)
        monkeypatch.delenv("HAKIMI_BUS_ALLOW_DISK_FALLBACK", raising=False)
        monkeypatch.setattr(bus_store, "DEFAULT_RAMDISK_MNT", tmp_path / "no_ramdisk")
        out = io.StringIO()
        rc = run_cli(
            [
                "post",
                "--workspace-id",
                "github.com/org/repo",
                "--harness",
                "codex",
                "--kind",
                "status",
                "--summary",
                "should fail closed",
                "--json",
            ],
            stdout=out,
        )
        assert rc == 1
        data = json.loads(out.getvalue())
        assert data["code"] == "ramdisk_unavailable"


# ---------------------------------------------------------------------------
# 8. MCP JSON-RPC stdio dispatch tests
# ---------------------------------------------------------------------------


class TestMcpServer:
    def test_mcp_dispatch_and_stdio_loop(self, tmp_path: Path) -> None:
        bus = WorkspaceBus(workspace_id="test/mcp", bus_dir=tmp_path / "mcp_bus")
        server = WorkspaceBusMcpServer(bus)

        init = server.handle_message(
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}
        )
        assert init is not None
        assert init["result"]["serverInfo"]["name"] == "hakimi-workspace-bus"

        # JSON-RPC 2.0 notifications lacking `id` -> no response
        assert (
            server.handle_message({"jsonrpc": "2.0", "method": "notifications/initialized"}) is None
        )
        assert (
            server.handle_message(
                {"jsonrpc": "2.0", "method": "$/cancelRequest", "params": {"id": 1}}
            )
            is None
        )
        assert server.handle_message({"jsonrpc": "2.0", "method": "initialized"}) is None

        assert server.handle_message({"jsonrpc": "2.0", "id": 2, "method": "ping"}) == {
            "jsonrpc": "2.0",
            "id": 2,
            "result": {},
        }

        # tools/list exposes all 6 tools
        listed = server.handle_message({"jsonrpc": "2.0", "id": 3, "method": "tools/list"})
        assert listed is not None
        tool_names = [t["name"] for t in listed["result"]["tools"]]
        assert tool_names == [
            "bus_brief",
            "bus_post",
            "bus_read",
            "bus_claim",
            "bus_renew",
            "bus_release",
        ]

        # bus_post
        post_resp = server.handle_message(
            {
                "jsonrpc": "2.0",
                "id": 4,
                "method": "tools/call",
                "params": {
                    "name": "bus_post",
                    "arguments": {
                        "harness": "antigravity",
                        "kind": "handoff",
                        "summary": "MCP handoff sk-1234567890abcdef",
                        "dedupe_key": "mcp-1",
                    },
                },
            }
        )
        assert post_resp is not None and post_resp["result"]["isError"] is False
        post_payload = json.loads(post_resp["result"]["content"][0]["text"])
        assert post_payload["posted"] is True
        assert "sk-1234567890abcdef" not in post_payload["message"]["summary"]

        # bus_claim -> returns opaque lease_token
        claim1 = server.handle_message(
            {
                "jsonrpc": "2.0",
                "id": 5,
                "method": "tools/call",
                "params": {
                    "name": "bus_claim",
                    "arguments": {
                        "harness": "codex",
                        "instance_id": "mcp-codex-1",
                        "paths": ["src/"],
                        "intent": "MCP edit",
                    },
                },
            }
        )
        assert claim1 is not None and claim1["result"]["isError"] is False
        claim1_payload = json.loads(claim1["result"]["content"][0]["text"])
        lease_id = claim1_payload["lease"]["lease_id"]
        lease_token = claim1_payload["lease_token"]
        assert lease_token

        # bus_claim conflict
        claim_conflict = server.handle_message(
            {
                "jsonrpc": "2.0",
                "id": 6,
                "method": "tools/call",
                "params": {
                    "name": "bus_claim",
                    "arguments": {"harness": "codex", "paths": ["src/app.py"]},
                },
            }
        )
        assert claim_conflict is not None and claim_conflict["result"]["isError"] is True
        conflict_payload = json.loads(claim_conflict["result"]["content"][0]["text"])
        assert conflict_payload["claimed"] is False
        assert len(conflict_payload["conflicts"]) == 1

        # bus_renew verifies lease_token
        renew_bad = server.handle_message(
            {
                "jsonrpc": "2.0",
                "id": 61,
                "method": "tools/call",
                "params": {
                    "name": "bus_renew",
                    "arguments": {"lease_id": lease_id, "lease_token": "wrong", "ttl": 900},
                },
            }
        )
        assert renew_bad is not None and renew_bad["result"]["isError"] is True

        renew_ok = server.handle_message(
            {
                "jsonrpc": "2.0",
                "id": 62,
                "method": "tools/call",
                "params": {
                    "name": "bus_renew",
                    "arguments": {"lease_id": lease_id, "lease_token": lease_token, "ttl": 900},
                },
            }
        )
        assert renew_ok is not None and renew_ok["result"]["isError"] is False

        # bus_brief & bus_read (never expose lease_token)
        brief_resp = server.handle_message(
            {
                "jsonrpc": "2.0",
                "id": 7,
                "method": "tools/call",
                "params": {"name": "bus_brief", "arguments": {"limit": 5}},
            }
        )
        assert brief_resp is not None and brief_resp["result"]["isError"] is False
        brief_text = brief_resp["result"]["content"][0]["text"]
        assert lease_token not in brief_text
        brief_payload = json.loads(brief_text)
        assert len(brief_payload["active_leases"]) == 1
        assert len(brief_payload["cards"]) == 1

        read_resp = server.handle_message(
            {
                "jsonrpc": "2.0",
                "id": 8,
                "method": "tools/call",
                "params": {"name": "bus_read", "arguments": {"since": 0, "limit": 10}},
            }
        )
        assert read_resp is not None and read_resp["result"]["isError"] is False
        assert json.loads(read_resp["result"]["content"][0]["text"])["count"] == 1

        # bus_release verifies lease_token
        rel_bad = server.handle_message(
            {
                "jsonrpc": "2.0",
                "id": 89,
                "method": "tools/call",
                "params": {"name": "bus_release", "arguments": {"lease_id": lease_id}},
            }
        )
        assert rel_bad is not None and rel_bad["result"]["isError"] is True

        rel_resp = server.handle_message(
            {
                "jsonrpc": "2.0",
                "id": 9,
                "method": "tools/call",
                "params": {
                    "name": "bus_release",
                    "arguments": {"lease_id": lease_id, "lease_token": lease_token},
                },
            }
        )
        assert rel_resp is not None and rel_resp["result"]["isError"] is False
        assert json.loads(rel_resp["result"]["content"][0]["text"])["released"] == 1

        # Validation error + unknown tool + unknown method
        bad_arg = server.handle_message(
            {
                "jsonrpc": "2.0",
                "id": 10,
                "method": "tools/call",
                "params": {"name": "bus_read", "arguments": {"limit": True}},
            }
        )
        assert bad_arg is not None and bad_arg["result"]["isError"] is True

        unknown_tool = server.handle_message(
            {
                "jsonrpc": "2.0",
                "id": 11,
                "method": "tools/call",
                "params": {"name": "bus_nope", "arguments": {}},
            }
        )
        assert unknown_tool is not None and unknown_tool["result"]["isError"] is True

        unknown_method = server.handle_message({"jsonrpc": "2.0", "id": 12, "method": "nope"})
        assert unknown_method is not None and unknown_method["error"]["code"] == -32601

        # serve_forever stdio stream test
        stdin_buf = io.StringIO(
            "\n".join(
                [
                    "{not-json",
                    "[1, 2, 3]",
                    json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}),
                    json.dumps(
                        {"jsonrpc": "2.0", "method": "$/cancelRequest", "params": {"id": 1}}
                    ),
                    json.dumps({"jsonrpc": "2.0", "method": "initialized"}),
                    json.dumps({"jsonrpc": "2.0", "id": 99, "method": "ping"}),
                ]
            )
            + "\n"
        )
        stdout_buf = io.StringIO()
        assert server.serve_forever(stdin=stdin_buf, stdout=stdout_buf) == 0
        lines = [json.loads(line) for line in stdout_buf.getvalue().splitlines() if line.strip()]
        assert len(lines) == 3
        assert lines[0]["error"]["code"] == -32700
        assert lines[1]["error"]["code"] == -32600
        assert lines[2] == {"jsonrpc": "2.0", "id": 99, "result": {}}

    def test_mcp_handles_ramdisk_sqlite_and_unexpected_errors(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # RamdiskUnavailableError returns structured ramdisk_unavailable code
        monkeypatch.delenv("HAKIMI_BUS_DIR", raising=False)
        monkeypatch.delenv("HAKIMI_BUS_ALLOW_DISK_FALLBACK", raising=False)
        missing_ramdisk = tmp_path / "missing_ramdisk"
        fallback_dir = tmp_path / "mcp_fallback"
        monkeypatch.setattr(bus_store, "DEFAULT_RAMDISK_MNT", missing_ramdisk)
        monkeypatch.setattr(bus_store, "FALLBACK_BUS_DIR", fallback_dir)

        ram_server = WorkspaceBusMcpServer()
        ram_resp = ram_server.handle_message(
            {
                "jsonrpc": "2.0",
                "id": 20,
                "method": "tools/call",
                "params": {
                    "name": "bus_post",
                    "arguments": {
                        "workspace_id": "test/ram-err",
                        "harness": "codex",
                        "kind": "status",
                        "summary": "blocked",
                    },
                },
            }
        )
        assert ram_resp is not None and ram_resp["result"]["isError"] is True
        assert json.loads(ram_resp["result"]["content"][0]["text"])["code"] == "ramdisk_unavailable"
        assert not missing_ramdisk.exists()

        # Wrapping a default RAM-disk bus MUST still fail closed on workspace_id/cwd overrides
        wrapped_ram_bus = WorkspaceBus(workspace_id="test/ram-wrapped")
        wrapped_server = WorkspaceBusMcpServer(wrapped_ram_bus)
        override_resp = wrapped_server.handle_message(
            {
                "jsonrpc": "2.0",
                "id": 201,
                "method": "tools/call",
                "params": {
                    "name": "bus_post",
                    "arguments": {
                        "workspace_id": "test/ram-override",
                        "harness": "codex",
                        "kind": "status",
                        "summary": "must fail closed too",
                    },
                },
            }
        )
        assert override_resp is not None and override_resp["result"]["isError"] is True
        assert (
            json.loads(override_resp["result"]["content"][0]["text"])["code"]
            == "ramdisk_unavailable"
        )
        assert not missing_ramdisk.exists()

        # Wrapping a disk_fallback bus inherits disk_fallback on workspace_id overrides
        fb_bus = WorkspaceBus(workspace_id="test/fb-base", allow_disk_fallback=True)
        fb_server = WorkspaceBusMcpServer(fb_bus)
        fb_resp = fb_server.handle_message(
            {
                "jsonrpc": "2.0",
                "id": 202,
                "method": "tools/call",
                "params": {
                    "name": "bus_post",
                    "arguments": {
                        "workspace_id": "test/fb-other",
                        "harness": "codex",
                        "kind": "status",
                        "summary": "uses inherited disk fallback",
                    },
                },
            }
        )
        assert fb_resp is not None and fb_resp["result"]["isError"] is False
        assert not missing_ramdisk.exists()
        assert (fallback_dir / db_filename_for_workspace("test/fb-other")).exists()

        # Corrupt DB returns tool isError=True rather than crashing MCP stdio server
        corrupt_dir = tmp_path / "corrupt_mcp_bus"
        corrupt_dir.mkdir(mode=0o700)
        corrupt_ws = "test/corrupt-mcp"
        corrupt_db = corrupt_dir / db_filename_for_workspace(corrupt_ws)
        corrupt_db.write_bytes(b"corrupt sqlite bytes")
        os.chmod(corrupt_db, 0o600)

        server = WorkspaceBusMcpServer(bus_dir=corrupt_dir)
        resp = server.handle_message(
            {
                "jsonrpc": "2.0",
                "id": 21,
                "method": "tools/call",
                "params": {"name": "bus_brief", "arguments": {"workspace_id": corrupt_ws}},
            }
        )
        assert resp is not None
        assert resp["result"]["isError"] is True
        assert "error" in json.loads(resp["result"]["content"][0]["text"])

        # NaN ttl rejected cleanly via MCP
        clean_bus = WorkspaceBus(workspace_id="test/mcp-nan", bus_dir=tmp_path / "clean_bus")
        clean_server = WorkspaceBusMcpServer(clean_bus)
        nan_resp = clean_server.handle_message(
            {
                "jsonrpc": "2.0",
                "id": 22,
                "method": "tools/call",
                "params": {
                    "name": "bus_claim",
                    "arguments": {"harness": "codex", "paths": ["src/"], "ttl": float("nan")},
                },
            }
        )
        assert nan_resp is not None and nan_resp["result"]["isError"] is True

        # Unexpected exception in handle_message yields -32603 (silent on notifications)
        def boom(msg: dict[str, Any]) -> dict[str, Any] | None:
            raise RuntimeError("boom")

        monkeypatch.setattr(clean_server, "handle_message", boom)
        stdin_buf = io.StringIO(
            "\n".join(
                [
                    json.dumps({"jsonrpc": "2.0", "method": "$/cancelRequest"}),
                    json.dumps({"jsonrpc": "2.0", "id": 33, "method": "ping"}),
                ]
            )
            + "\n"
        )
        stdout_buf = io.StringIO()
        assert clean_server.serve_forever(stdin=stdin_buf, stdout=stdout_buf) == 0
        lines = [json.loads(line) for line in stdout_buf.getvalue().splitlines() if line.strip()]
        assert lines == [
            {
                "jsonrpc": "2.0",
                "id": 33,
                "error": {"code": -32603, "message": "Internal error"},
            }
        ]


def test_dialogue_subcommand_tail_and_64k_body_parity(tmp_path: Path) -> None:
    bus_dir = tmp_path / "bus"
    ws = "github.com/fireopalus/hakimi-memory"
    bus = WorkspaceBus(workspace_id=ws, bus_dir=bus_dir)

    # 65536-char body accepted (V2 parity); 65537 rejected
    big_body = "x" * 65536
    res = bus.post(
        harness="antigravity",
        kind="dialogue",
        summary="Big turn",
        body=big_body,
        dedupe_key="big:1",
    )
    assert len(res["message"]["body"]) == 65536
    with pytest.raises(ValueError, match="body exceeds"):
        bus.post(harness="antigravity", kind="dialogue", summary="Too big", body="x" * 65537)

    # Post 5 dialogue turns + 1 status card; tail=True returns latest N chronologically
    for i in range(1, 6):
        bus.post(
            harness="codex" if i % 2 == 0 else "antigravity",
            kind="dialogue",
            summary=f"Turn {i}",
            body=f"User:\nQ{i}\n\nAssistant:\nA{i}",
            conversation_id=f"conv-{i}",
            dedupe_key=f"dlg:{i}",
        )
    bus.post(harness="codex", kind="status", summary="Not dialogue")

    # Verbose dialogue entries stay excluded from brief so brief remains compact.
    brief_cards = bus.brief(limit=10)["cards"]
    assert all(c["kind"] != "dialogue" for c in brief_cards)
    assert [c["summary"] for c in brief_cards] == ["Not dialogue"]

    tail = bus.read(since=0, limit=2, kind="dialogue", tail=True)
    assert [m["summary"] for m in tail["messages"]] == ["Turn 4", "Turn 5"]
    assert tail["cursor"] == 7

    # CLI dialogue local JSON & markdown + harness filter
    out = io.StringIO()
    err = io.StringIO()
    rc = run_cli(
        ["dialogue", "--bus-dir", str(bus_dir), "--workspace-id", ws, "--limit", "2", "--json"],
        stdout=out,
        stderr=err,
    )
    assert rc == 0, err.getvalue()
    data = json.loads(out.getvalue())
    assert data["cursor"] == 7
    assert [item["summary"] for item in data["items"]] == ["Turn 4", "Turn 5"]

    out_codex = io.StringIO()
    rc2 = run_cli(
        [
            "dialogue",
            "--bus-dir",
            str(bus_dir),
            "--workspace-id",
            ws,
            "--harness",
            "codex",
            "--limit",
            "5",
        ],
        stdout=out_codex,
        stderr=io.StringIO(),
    )
    assert rc2 == 0
    md = out_codex.getvalue()
    assert "### #" in md and "Q2" in md and "Q4" in md and "Q5" not in md

    # CLI dialogue --remote against local mock V2 server
    received: list[tuple[str, str | None]] = []

    class _Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            received.append((self.path, self.headers.get(WORKSPACE_HEADER)))
            body = json.dumps(
                {
                    "workspace_id": ws,
                    "cursor": 12,
                    "items": [
                        {
                            "id": "wse_1",
                            "seq": 12,
                            "kind": "dialogue",
                            "harness": "codex",
                            "summary": "Remote turn",
                            "body": "User:\nHi\n\nAssistant:\nHello",
                            "conversation_id": "c-remote",
                            "created_at": 1700000000.0,
                        }
                    ],
                }
            ).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        tok_file = tmp_path / "ws.tok"
        tok_file.write_text("secret-ws-tok\n", encoding="utf-8")
        out_rem = io.StringIO()
        rc3 = run_cli(
            [
                "dialogue",
                "--workspace-id",
                ws,
                "--remote",
                "--url",
                f"http://127.0.0.1:{server.server_address[1]}",
                "--token-file",
                str(tok_file),
                "--json",
            ],
            stdout=out_rem,
            stderr=io.StringIO(),
        )
        assert rc3 == 0
        rem_data = json.loads(out_rem.getvalue())
        assert rem_data["source"] == "remote_v2"
        assert rem_data["cursor"] == 12
        assert rem_data["items"][0]["summary"] == "Remote turn"
        assert received and received[0][1] == ws and "kind=dialogue" in received[0][0]
    finally:
        server.shutdown()
        server.server_close()
