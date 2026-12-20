"""Reversible P3 historical MC + Owner private Zone 1 -> Self / Zone 0 / Zone 2 migration engine.

Strictly obeys 【记忆原貌准则】:
- Default mode is `--dry-run` (ZERO mutations, ZERO files created or modified).
- NEVER deletes or alters historical timestamps or verbatim rows in Zone 1 or Zone 2.
- Legacy Owner private Zone 1 DBs are marked archived (`enabled=0, archived_owner_legacy=1`)
  ONLY after 100% recall verification passes across `SelfStore`, `WorldStore`, and `OwnerStore`.
- Takes consistent pre-apply SQLite `VACUUM INTO` snapshots (0600) so `--rollback <manifest>`
  restores exact pre-migration state cleanly without ever weakening SQLite immutability triggers.
"""

from __future__ import annotations

import argparse
import asyncio
import concurrent.futures
import hashlib
import json
import os
import re
import shutil
import sqlite3
import sys
import time
import uuid
from collections.abc import Coroutine, Sequence
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from pydantic import SecretStr

from .auth import validate_session_scope
from .config import Settings
from .retrieval import HybridRetriever
from .storage.mc_distiller import (
    DEFAULT_MC_DOMAIN_SCOPE,
    DistilledSelfProposition,
    RawMCRecord,
    distill_mc_records,
    distill_world_event_to_self,
    extract_mc_actors_and_monologues,
    is_autonomous_mc_record,
    strip_mc_social_spans,
)
from .storage.owner_store import OwnerStore
from .storage.self_store import SelfStore
from .storage.session_store import SessionStoreManager
from .storage.sqlite_util import check_not_symlink, open_sqlite
from .storage.world_store import WorldStore
from .vault import (
    Vault,
    is_semantic_blob,
    tokenize_cjk_terms,
    try_open_vector_blob,
)

_NORM_STRIP_RE = re.compile(r"[\s\W_]+", re.UNICODE)


def _run_coro_sync[T](coro: Coroutine[Any, Any, T]) -> T:
    """Run an async coroutine cleanly whether or not an event loop is already active."""
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coro)
    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(asyncio.run, coro).result()


def _open_ro_zero_touch(path: Path, *, root: Path | None = None) -> sqlite3.Connection:
    """Open SQLite read-only without creating -shm/-wal sidecars when no WAL exists."""
    check_not_symlink(path, root=root)
    wal_exists = Path(f"{path}-wal").exists()
    uri = (
        f"{path.absolute().as_uri()}?mode=ro"
        if wal_exists
        else f"{path.absolute().as_uri()}?mode=ro&immutable=1"
    )
    conn = sqlite3.connect(uri, uri=True, isolation_level=None, timeout=10.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=5000")
    return conn


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _write_private_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    raw = (json.dumps(payload, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    tmp = path.parent / f".{path.name}.tmp.{os.getpid()}"
    fd = os.open(tmp, os.O_CREAT | os.O_WRONLY | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
    try:
        os.write(fd, raw)
        os.fsync(fd)
    finally:
        os.close(fd)
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)
    os.chmod(path, 0o600)


def _norm_text(text: str) -> str:
    return _NORM_STRIP_RE.sub("", str(text or "").casefold())


def _token_jaccard(a: set[str], b: set[str]) -> float:
    if not a or not b:
        return 0.0
    inter = len(a & b)
    if inter == 0:
        return 0.0
    return inter / float(len(a | b))


def _scope_source_client(scope: str) -> str:
    parts = scope.split(":")
    platform = parts[1].lower() if len(parts) > 1 else "session"
    kind = parts[3].lower() if len(parts) > 3 else "private"
    if platform in {"telegram", "tg"}:
        return "tg_private" if kind == "private" else "tg_group"
    if platform in {"onebot", "qq"}:
        return "qq_private" if kind == "private" else "qq_group"
    return f"{platform}_{kind}"[:64]


def extract_mc_social_signals(text: str) -> tuple[list[str], list[str]]:
    """Extract external MC co-op players and peer chats (excluding self monologues)."""
    sig = extract_mc_actors_and_monologues(text)
    return sig.participants, sig.peer_chats


def build_sanitized_mc_public_candidate(text: str) -> str:
    """Deterministically strip `同服:...` and `聊了「...」` segments for Zone 0 projection."""
    return strip_mc_social_spans(text)


_RawMCRecord = RawMCRecord
_CanonicalMCRecord = DistilledSelfProposition


@dataclass(slots=True)
class _BackfillTurn:
    scope: str
    scope_hash: str
    source_client: str
    anchor_seq: int
    covered_seqs: list[int]
    timestamp_utc: float
    user_text: str
    assistant_text: str
    dedupe_key: str
    matched_event_id: str | None = None


@dataclass(slots=True)
class _PromotedOwnerFact:
    scope: str
    scope_hash: str
    source_client: str
    kind: str  # "chronicle" | "profile"
    origin_id: str
    topic: str
    text: str
    category: str
    tags: list[str]
    evidence_seqs: list[int]
    created_at: float
    updated_at: float
    valid_from: float
    valid_until: float | None
    heat: int
    dedupe_key: str
    sem_vec: bytes | None


class SelfV2Migrator:
    """Reversible historical MC + Owner private Zone 1 reconciler."""

    def __init__(
        self,
        settings: Settings,
        *,
        owner_scopes: Sequence[str] = (),
        mc_domain_scope: str = DEFAULT_MC_DOMAIN_SCOPE,
        vault: Vault | None = None,
    ) -> None:
        self.s = settings
        self.vault = vault if vault is not None else Vault(settings.effective_encryption_key)
        self.owner_scopes = list(
            dict.fromkeys(
                validate_session_scope(sc) for sc in owner_scopes if str(sc or "").strip()
            )
        )
        self.mc_domain_scope = str(mc_domain_scope or DEFAULT_MC_DOMAIN_SCOPE).strip()
        if not self.mc_domain_scope:
            self.mc_domain_scope = DEFAULT_MC_DOMAIN_SCOPE

        self.owner_store = OwnerStore(self.s, self.vault)
        self.self_store = SelfStore(self.s, self.vault)
        self.world_store = WorldStore(self.s, self.vault)
        self.session_store = SessionStoreManager(self.s, self.vault)

    # ------------------------------------------------------------------
    # Read-Only Inspection (Zero Mutations for --dry-run)
    # ------------------------------------------------------------------

    def _read_owner_state_ro(
        self,
    ) -> tuple[
        list[dict[str, Any]],
        list[dict[str, Any]],
        list[_RawMCRecord],
    ]:
        """Read existing owner.sqlite3 events, non-MC active facts, and MC active facts RO."""
        owner_path = self.owner_store.db_path
        if not owner_path.exists():
            return [], [], []
        conn = _open_ro_zero_touch(owner_path, root=self.s.memory_data_dir)
        try:
            events: list[dict[str, Any]] = []
            for r in conn.execute(
                "SELECT id, dedupe_key, source_client, timestamp_utc, verbatim_sha256, "
                "payload_blob FROM events ORDER BY timestamp_utc ASC, seq ASC"
            ).fetchall():
                eid = str(r["id"])
                try:
                    payload = self.vault.open(f"owner:event:{eid}", r["payload_blob"])
                except Exception:
                    continue
                dlg = payload.get("dialogue") if isinstance(payload, dict) else {}
                events.append(
                    {
                        "id": eid,
                        "dedupe_key": str(r["dedupe_key"]),
                        "source_client": str(r["source_client"]),
                        "timestamp_utc": float(r["timestamp_utc"]),
                        "verbatim_sha256": str(r["verbatim_sha256"]),
                        "user": str((dlg or {}).get("user") or ""),
                        "assistant": str((dlg or {}).get("assistant") or ""),
                    }
                )

            fact_ev_counts: dict[str, int] = {}
            if (
                conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' AND name='fact_evidence'"
                ).fetchone()
                is not None
            ):
                for er in conn.execute(
                    "SELECT fact_id, COUNT(*) AS cnt FROM fact_evidence GROUP BY fact_id"
                ).fetchall():
                    fact_ev_counts[str(er["fact_id"])] = int(er["cnt"] or 0)

            non_mc_facts: list[dict[str, Any]] = []
            mc_records: list[_RawMCRecord] = []
            for r in conn.execute(
                "SELECT id, source, category, payload_blob, vector_blob, heat, "
                "created_at, updated_at, valid_from, valid_until, superseded_by "
                "FROM semantic_facts WHERE superseded_by IS NULL"
            ).fetchall():
                fid = str(r["id"])
                try:
                    data = self.vault.open(f"owner-memory:e:{fid}", r["payload_blob"])
                except Exception:
                    continue
                if not isinstance(data, dict):
                    continue
                raw_vec = try_open_vector_blob(
                    self.vault, f"owner-memory:v:{fid}", r["vector_blob"]
                )
                sem_vec = raw_vec if is_semantic_blob(raw_vec) else None
                src = str(r["source"] or "").strip()
                topic = str(data.get("topic") or "").strip()
                text = str(data.get("text") or "").strip()
                tags = [str(t).strip() for t in (data.get("tags") or []) if str(t).strip()]
                entities = [str(e).strip() for e in (data.get("entities") or []) if str(e).strip()]
                has_dialogue_ev = fact_ev_counts.get(fid, 0) > 0
                if is_autonomous_mc_record(
                    source=src,
                    source_id=src,
                    topic=topic,
                    text=text,
                    tags=tags,
                    evidence_seqs=[1] if has_dialogue_ev else (),
                ):
                    mc_records.append(
                        RawMCRecord(
                            origin_kind="zone2",
                            origin_scope="owner",
                            origin_id=fid,
                            topic=topic,
                            text=text,
                            category=str(r["category"] or "event"),
                            tags=tags,
                            entities=entities,
                            created_at=float(r["created_at"]),
                            updated_at=float(r["updated_at"]),
                            valid_from=float(r["valid_from"]),
                            valid_until=(
                                float(r["valid_until"]) if r["valid_until"] is not None else None
                            ),
                            heat=int(r["heat"]),
                            source_id=src,
                            sem_vec=sem_vec,
                        )
                    )
                else:
                    non_mc_facts.append(
                        {
                            "id": fid,
                            "source": src,
                            "topic": topic,
                            "text": text,
                            "norm_topic": _norm_text(topic),
                            "norm_text": _norm_text(text),
                            "terms": set(tokenize_cjk_terms(f"{topic} {text}")),
                        }
                    )
            return events, non_mc_facts, mc_records
        finally:
            conn.close()

    def _read_zone1_scope_ro(self, scope: str) -> dict[str, Any] | None:
        clean, shash, path = self.session_store.db_path(scope)
        if not path.exists():
            return None
        conn = _open_ro_zero_touch(path, root=self.s.memory_data_dir)
        try:
            has_meta_arch = SessionStoreManager._has_column(
                conn, "session_meta", "archived_owner_legacy"
            )
            meta_sel = (
                "enabled, archived_owner_legacy"
                if has_meta_arch
                else "enabled, 0 AS archived_owner_legacy"
            )
            meta = conn.execute(f"SELECT {meta_sel} FROM session_meta WHERE singleton=1").fetchone()
            orig_enabled = bool(meta["enabled"]) if meta else True
            orig_archived = bool(meta["archived_owner_legacy"]) if meta else False

            chronicles: list[dict[str, Any]] = []
            for r in conn.execute(
                "SELECT id, payload, vector, heat, created, updated, source_id "
                "FROM chronicle_events WHERE deleted=0 ORDER BY created ASC, id ASC"
            ).fetchall():
                cid = str(r["id"])
                try:
                    data = self.vault.open(f"session:{shash}:e:{cid}", r["payload"])
                except Exception:
                    continue
                if not isinstance(data, dict):
                    continue
                vec = try_open_vector_blob(self.vault, f"session:{shash}:v:{cid}", r["vector"])
                chronicles.append(
                    {
                        "id": cid,
                        "topic": str(data.get("topic") or "").strip(),
                        "category": str(data.get("category") or "event").strip(),
                        "text": str(data.get("text") or "").strip(),
                        "tags": [
                            str(t).strip() for t in (data.get("tags") or []) if str(t).strip()
                        ],
                        "evidence_seqs": [int(s) for s in (data.get("evidence_seqs") or [])],
                        "heat": int(r["heat"]),
                        "created": float(r["created"]),
                        "updated": float(r["updated"]),
                        "source_id": str(r["source_id"] or ""),
                        "sem_vec": vec if is_semantic_blob(vec) else None,
                    }
                )

            profiles: list[dict[str, Any]] = []
            for r in conn.execute(
                "SELECT member_id, slot, payload, expires, updated, source_id "
                "FROM member_profiles WHERE deleted=0 ORDER BY updated ASC"
            ).fetchall():
                mid = str(r["member_id"])
                slot = str(r["slot"])
                try:
                    data = self.vault.open(f"session:{shash}:p:{mid}:{slot}", r["payload"])
                except Exception:
                    continue
                if not isinstance(data, dict):
                    continue
                txt = str(data.get("text") or "").strip()
                if not txt:
                    continue
                src_seq = data.get("source_seq")
                profiles.append(
                    {
                        "member_id": mid,
                        "slot": slot,
                        "text": txt,
                        "source_seq": int(src_seq) if src_seq is not None else None,
                        "expires": float(r["expires"]),
                        "updated": float(r["updated"]),
                        "source_id": str(r["source_id"] or ""),
                    }
                )

            messages_by_key: dict[tuple[int, int], dict[str, Any]] = {}
            for sr in conn.execute(
                "SELECT id, payload, epoch, created FROM cold_history_slices "
                "ORDER BY epoch ASC, first_seq ASC, created ASC, id ASC"
            ).fetchall():
                sid = str(sr["id"])
                epoch = int(sr["epoch"])
                slice_ts = float(sr["created"] or 0.0)
                try:
                    msgs = self.vault.open(f"session:{shash}:cold:{sid}", sr["payload"])
                except Exception:
                    continue
                if not isinstance(msgs, list):
                    continue
                for idx, m in enumerate(msgs):
                    if not isinstance(m, dict):
                        continue
                    txt = str(m.get("text") or "").strip()
                    if not txt or txt.startswith("[协议事件"):
                        continue
                    seq = int(m.get("seq", idx + 1))
                    key = (epoch, seq)
                    if key in messages_by_key:
                        continue
                    raw_ts = m.get("memory_created_at") or m.get("created_at") or slice_ts
                    try:
                        msg_ts = float(raw_ts)
                    except (TypeError, ValueError):
                        msg_ts = slice_ts
                    messages_by_key[key] = {
                        "epoch": epoch,
                        "seq": seq,
                        "role": str(m.get("role") or "user").strip().lower(),
                        "text": txt,
                        "user_id": str(m.get("user_id") or "").strip(),
                        "speaker": str(m.get("speaker") or m.get("sender_nickname") or "").strip(),
                        "created_at": msg_ts,
                    }

            ordered_msgs = [messages_by_key[k] for k in sorted(messages_by_key)]
            return {
                "scope": clean,
                "scope_hash": shash,
                "db_path": str(path),
                "source_client": _scope_source_client(clean),
                "orig_enabled": orig_enabled,
                "orig_archived_owner_legacy": orig_archived,
                "chronicles": chronicles,
                "profiles": profiles,
                "messages": ordered_msgs,
            }
        finally:
            conn.close()

    def _read_world_events_ro(self) -> list[dict[str, Any]]:
        """Read autonomous `world_events` from `world.sqlite3` read-only (0 bytes mutated)."""
        world_path = self.world_store.db_path
        if not world_path.exists():
            return []
        conn = _open_ro_zero_touch(world_path, root=self.s.memory_data_dir)
        try:
            tbl = conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name='world_events'"
            ).fetchone()
            if tbl is None:
                return []
            events: list[dict[str, Any]] = []
            for r in conn.execute(
                "SELECT id, dedupe_key, source, event_type, created_at, expires_at, payload_blob "
                "FROM world_events ORDER BY created_at ASC, id ASC"
            ).fetchall():
                eid = str(r["id"])
                try:
                    data = self.vault.open(f"world:event:{eid}", r["payload_blob"])
                except Exception:
                    continue
                if not isinstance(data, dict):
                    continue
                events.append(
                    {
                        "id": eid,
                        "dedupe_key": str(r["dedupe_key"] or ""),
                        "source": str(r["source"] or ""),
                        "event_type": str(r["event_type"] or ""),
                        "created_at": float(r["created_at"]),
                        "expires_at": float(r["expires_at"]),
                        "topic": str(data.get("topic") or "").strip(),
                        "summary": str(data.get("summary") or "").strip(),
                        "tags": [
                            str(t).strip() for t in (data.get("tags") or ()) if str(t).strip()
                        ],
                        "entities": [
                            str(e).strip() for e in (data.get("entities") or ()) if str(e).strip()
                        ],
                        "metadata": dict(data.get("metadata") or {}),
                    }
                )
            return events
        finally:
            conn.close()

    # ------------------------------------------------------------------
    # Step A: MC Proposition Distillation & World Events Promotion
    # ------------------------------------------------------------------

    def _canonicalize_mc_records(
        self, raw_records: list[RawMCRecord]
    ) -> list[DistilledSelfProposition]:
        return distill_mc_records(
            raw_records,
            mc_domain_scope=self.mc_domain_scope,
            secrets=self.s.configured_secrets(),
        )

    def _plan_world_events_promotion(
        self, raw_world_events: Sequence[dict[str, Any]]
    ) -> list[DistilledSelfProposition]:
        secrets = self.s.configured_secrets()
        promoted: list[DistilledSelfProposition] = []
        seen_keys: set[str] = set()
        seen_norms: set[tuple[str, str]] = set()
        for ev in raw_world_events:
            prop = distill_world_event_to_self(ev, secrets=secrets)
            if prop is None:
                continue
            norm_pair = (prop.source.lower(), _norm_text(f"{prop.topic} {prop.text}"))
            if prop.dedupe_key in seen_keys or (norm_pair[1] and norm_pair in seen_norms):
                continue
            seen_keys.add(prop.dedupe_key)
            if norm_pair[1]:
                seen_norms.add(norm_pair)
            promoted.append(prop)
        return promoted

    # ------------------------------------------------------------------
    # Step B: Pre-Cutoff Dialogue Pairing & Non-MC Promotion Planning
    # ------------------------------------------------------------------

    @staticmethod
    def _pair_slice_messages(scope_info: dict[str, Any]) -> list[_BackfillTurn]:
        scope = str(scope_info["scope"])
        shash = str(scope_info["scope_hash"])
        src_client = str(scope_info["source_client"])
        msgs: list[dict[str, Any]] = list(scope_info["messages"])
        if not msgs:
            return []

        turns: list[_BackfillTurn] = []
        pending_users: list[dict[str, Any]] = []

        def _flush_pending(asst_msg: dict[str, Any] | None) -> None:
            nonlocal pending_users
            if not pending_users and asst_msg is None:
                return
            if pending_users:
                u_text = "\n".join(m["text"] for m in pending_users)
                anchor_seq = int(pending_users[0]["seq"])
                ts = float(pending_users[0]["created_at"])
                seqs = [int(m["seq"]) for m in pending_users]
                if asst_msg is not None:
                    a_text = str(asst_msg["text"])
                    seqs.append(int(asst_msg["seq"]))
                else:
                    a_text = "（历史记录无回复）"
                pending_users = []
            else:
                assert asst_msg is not None
                u_text = "（历史记录）"
                a_text = str(asst_msg["text"])
                anchor_seq = int(asst_msg["seq"])
                ts = float(asst_msg["created_at"])
                seqs = [anchor_seq]
            turns.append(
                _BackfillTurn(
                    scope=scope,
                    scope_hash=shash,
                    source_client=src_client,
                    anchor_seq=anchor_seq,
                    covered_seqs=seqs,
                    timestamp_utc=ts,
                    user_text=u_text,
                    assistant_text=a_text,
                    dedupe_key=f"z1-backfill:{shash[:12]}:{anchor_seq}",
                )
            )

        for msg in msgs:
            role = str(msg.get("role") or "user")
            if role == "assistant":
                _flush_pending(msg)
            else:
                pending_users.append(msg)
        if pending_users:
            _flush_pending(None)
        return turns

    def _plan_migration(self, *, now: float | None = None) -> dict[str, Any]:
        ref_now = float(time.time() if now is None else now)
        existing_events, existing_non_mc_facts, zone2_mc_records = self._read_owner_state_ro()

        ev_by_dk = {e["dedupe_key"]: e["id"] for e in existing_events}
        ev_by_sha = {e["verbatim_sha256"]: e["id"] for e in existing_events}
        ev_by_norm_pair: list[tuple[float, str, str, str]] = [
            (float(e["timestamp_utc"]), _norm_text(e["user"]), _norm_text(e["assistant"]), e["id"])
            for e in existing_events
        ]

        scope_infos: list[dict[str, Any]] = []
        raw_mc_records: list[_RawMCRecord] = list(zone2_mc_records)
        all_backfill_turns: list[_BackfillTurn] = []
        promoted_facts: list[_PromotedOwnerFact] = []
        scope_seq_existing_event: dict[str, dict[int, str]] = {}

        for scope in self.owner_scopes:
            info = self._read_zone1_scope_ro(scope)
            if info is None:
                continue
            scope_infos.append(info)
            shash = info["scope_hash"]
            src_client = info["source_client"]
            seq_map = scope_seq_existing_event.setdefault(scope, {})

            # Pair cold_history_slices messages & match against existing owner.sqlite3 events
            turns = self._pair_slice_messages(info)
            for turn in turns:
                matched_id: str | None = ev_by_dk.get(turn.dedupe_key)
                if matched_id is None:
                    verbatim = f'BOISER: "{turn.user_text}"\n哈基米: "{turn.assistant_text}"'
                    vsha = hashlib.sha256(verbatim.encode("utf-8")).hexdigest()
                    matched_id = ev_by_sha.get(vsha)
                if matched_id is None:
                    nu = _norm_text(turn.user_text)
                    na = _norm_text(turn.assistant_text)
                    for e_ts, e_nu, e_na, e_id in ev_by_norm_pair:
                        if nu and na and nu == e_nu and na == e_na:
                            matched_id = e_id
                            break
                        if (
                            nu
                            and len(nu) >= 8
                            and nu == e_nu
                            and abs(turn.timestamp_utc - e_ts) <= 600.0
                        ):
                            matched_id = e_id
                            break
                turn.matched_event_id = matched_id
                if matched_id is not None:
                    for seq in turn.covered_seqs:
                        seq_map[seq] = matched_id
                all_backfill_turns.append(turn)

            # Classify chronicles into autonomous MC vs Owner-private non-MC
            for ch in info["chronicles"]:
                if is_autonomous_mc_record(
                    source="",
                    source_id=ch["source_id"],
                    topic=ch["topic"],
                    text=ch["text"],
                    tags=ch["tags"],
                    evidence_seqs=ch["evidence_seqs"],
                ):
                    raw_mc_records.append(
                        RawMCRecord(
                            origin_kind="zone1",
                            origin_scope=scope,
                            origin_id=ch["id"],
                            topic=ch["topic"],
                            text=ch["text"],
                            category=ch["category"],
                            tags=ch["tags"],
                            entities=[],
                            created_at=ch["created"],
                            updated_at=ch["updated"],
                            valid_from=ch["created"],
                            valid_until=None,
                            heat=ch["heat"],
                            source_id=ch["source_id"],
                            sem_vec=ch["sem_vec"],
                        )
                    )
                    continue

                if not ch["topic"] or not ch["text"]:
                    continue
                if self._is_fact_covered(ch["topic"], ch["text"], existing_non_mc_facts):
                    continue
                promoted_facts.append(
                    _PromotedOwnerFact(
                        scope=scope,
                        scope_hash=shash,
                        source_client=src_client,
                        kind="chronicle",
                        origin_id=ch["id"],
                        topic=ch["topic"][:80],
                        text=ch["text"][:600],
                        category=ch["category"][:32] or "event",
                        tags=list(dict.fromkeys([*ch["tags"], "z1_migrated"]))[:8],
                        evidence_seqs=list(ch["evidence_seqs"]),
                        created_at=ch["created"],
                        updated_at=ch["updated"],
                        valid_from=ch["created"],
                        valid_until=None,
                        heat=max(1, int(ch["heat"])),
                        dedupe_key=f"z1-chronicle:{shash[:12]}:{ch['id']}",
                        sem_vec=ch["sem_vec"],
                    )
                )

            # Non-expired non-deleted member_profiles -> Owner preferences/facts
            for prof in info["profiles"]:
                if prof["expires"] > 0 and prof["expires"] <= ref_now:
                    continue
                slot = prof["slot"]
                text = prof["text"]
                topic = f"历史画像:{slot}:{text[:24]}"[:80]
                if self._is_fact_covered(topic, text, existing_non_mc_facts):
                    continue
                ev_seqs = [prof["source_seq"]] if prof["source_seq"] is not None else []
                cat = "preference" if slot in {"preferences", "boundaries"} else "fact"
                promoted_facts.append(
                    _PromotedOwnerFact(
                        scope=scope,
                        scope_hash=shash,
                        source_client=src_client,
                        kind="profile",
                        origin_id=f"{prof['member_id']}:{slot}",
                        topic=topic,
                        text=text[:600],
                        category=cat,
                        tags=[slot, "z1_profile_migrated"],
                        evidence_seqs=ev_seqs,
                        created_at=prof["updated"],
                        updated_at=prof["updated"],
                        valid_from=prof["updated"],
                        valid_until=prof["expires"] if prof["expires"] > 0 else None,
                        heat=1,
                        dedupe_key=f"z1-profile:{shash[:12]}:{prof['member_id']}:{slot}",
                        sem_vec=None,
                    )
                )

        canonical_mc = self._canonicalize_mc_records(raw_mc_records)
        raw_world_events = self._read_world_events_ro()
        promoted_world_events = self._plan_world_events_promotion(raw_world_events)
        missing_turns = [t for t in all_backfill_turns if t.matched_event_id is None]
        return {
            "ref_now": ref_now,
            "scope_infos": scope_infos,
            "raw_mc_count": len(raw_mc_records),
            "zone1_mc_count": sum(1 for r in raw_mc_records if r.origin_kind == "zone1"),
            "zone2_mc_count": len(zone2_mc_records),
            "canonical_mc": canonical_mc,
            "raw_world_events_scanned": len(raw_world_events),
            "promoted_world_events": promoted_world_events,
            "all_turns": all_backfill_turns,
            "missing_turns": missing_turns,
            "promoted_facts": promoted_facts,
            "scope_seq_existing_event": scope_seq_existing_event,
        }

    @staticmethod
    def _is_fact_covered(topic: str, text: str, existing_facts: list[dict[str, Any]]) -> bool:
        nt = _norm_text(topic)
        nb = _norm_text(text)
        terms = set(tokenize_cjk_terms(f"{topic} {text}"))
        for ef in existing_facts:
            if nb and ef["norm_text"] and nb == ef["norm_text"]:
                return True
            if (
                nt
                and ef["norm_topic"]
                and nt == ef["norm_topic"]
                and _token_jaccard(terms, ef["terms"]) >= 0.70
            ):
                return True
            if _token_jaccard(terms, ef["terms"]) >= 0.88:
                return True
        return False

    # ------------------------------------------------------------------
    # Public Modes: dry_run / apply / rollback
    # ------------------------------------------------------------------

    def dry_run(self, *, now: float | None = None) -> dict[str, Any]:
        """Inspect all sources read-only and return an exact migration plan (0 bytes mutated)."""
        plan = self._plan_migration(now=now)
        canon: list[DistilledSelfProposition] = plan["canonical_mc"]
        we_props: list[DistilledSelfProposition] = plan["promoted_world_events"]
        we_by_source: dict[str, int] = {}
        for wp in we_props:
            we_by_source[wp.source] = we_by_source.get(wp.source, 0) + 1
        return {
            "mode": "dry_run",
            "mutated": False,
            "data_dir": str(self.s.memory_data_dir),
            "mc_domain_scope": self.mc_domain_scope,
            "owner_scopes_inspected": [s["scope"] for s in plan["scope_infos"]],
            "step_a_mc": {
                "raw_mc_total": plan["raw_mc_count"],
                "zone1_mc_records": plan["zone1_mc_count"],
                "zone2_mc_facts": plan["zone2_mc_count"],
                "canonical_self_entries": len(canon),
                "highlight_entries": sum(1 for c in canon if not c.is_consolidated),
                "consolidated_lesson_entries": sum(1 for c in canon if c.is_consolidated),
                "routine_records_consolidated": sum(
                    len(c.raw_records) for c in canon if c.is_consolidated
                ),
                "self_personal_entries": sum(
                    1 for c in canon if c.visibility_tier == "self_personal"
                ),
                "self_social_entries": sum(1 for c in canon if c.visibility_tier == "self_social"),
                "public_projections_eligible": sum(
                    1 for c in canon if c.public_summary is not None
                ),
                "public_projections_rejected": sum(1 for c in canon if c.public_summary is None),
            },
            "step_a_world_events": {
                "world_events_scanned": plan["raw_world_events_scanned"],
                "promotable_self_entries": len(we_props),
                "by_source": we_by_source,
                "public_projections_eligible": sum(
                    1 for w in we_props if w.public_summary is not None
                ),
            },
            "step_b_reconciliation": {
                "total_slice_turns_scanned": len(plan["all_turns"]),
                "already_covered_turns": len(plan["all_turns"]) - len(plan["missing_turns"]),
                "missing_turns_to_backfill": len(plan["missing_turns"]),
                "non_mc_facts_to_promote": len(plan["promoted_facts"]),
                "non_mc_chronicles_to_promote": sum(
                    1 for f in plan["promoted_facts"] if f.kind == "chronicle"
                ),
                "non_mc_profiles_to_promote": sum(
                    1 for f in plan["promoted_facts"] if f.kind == "profile"
                ),
            },
        }

    def _take_pre_apply_snapshots(self, manifest_path: Path) -> dict[str, Any]:
        snap_dir = manifest_path.parent / f".{manifest_path.stem}.snapshots"
        snap_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.chmod(snap_dir, 0o700)

        targets = {
            "owner": self.owner_store.db_path,
            "world": self.world_store.db_path,
            "self": self.self_store.db_path,
        }
        info: dict[str, Any] = {}
        for label, db_path in targets.items():
            check_not_symlink(db_path, root=self.s.memory_data_dir)
            if not db_path.exists():
                info[label] = {
                    "target_path": str(db_path),
                    "existed": False,
                    "snapshot_path": None,
                    "sha256": None,
                }
                continue
            snap_path = snap_dir / f"{label}.pre_apply.sqlite3"
            if snap_path.exists():
                snap_path.unlink()
            conn = open_sqlite(
                db_path, readonly=False, durable=self.s.sqlite_durable, root=self.s.memory_data_dir
            )
            try:
                conn.execute("VACUUM INTO ?", (str(snap_path),))
            finally:
                conn.close()
            os.chmod(snap_path, 0o600)
            info[label] = {
                "target_path": str(db_path),
                "existed": True,
                "snapshot_path": str(snap_path),
                "sha256": _sha256_file(snap_path),
            }
        return {"snapshot_dir": str(snap_dir), "dbs": info}

    def _supersede_migrated_owner_mc_facts(
        self,
        fact_to_self: dict[str, str],
        *,
        ts: float,
    ) -> list[dict[str, Any]]:
        """Mark migrated Zone 2 MC semantic_facts superseded without touching Layer 0 events."""
        if not fact_to_self or not self.owner_store.db_path.exists():
            return []
        self.owner_store.initialize()
        records: list[dict[str, Any]] = []
        with self.owner_store._lock:
            conn = self.owner_store._connect(readonly=False)
            try:
                conn.execute("BEGIN IMMEDIATE")
                for fid, self_fid in fact_to_self.items():
                    row = conn.execute(
                        "SELECT id, superseded_by, valid_until, updated_at "
                        "FROM semantic_facts WHERE id=?",
                        (fid,),
                    ).fetchone()
                    if row is None or row["superseded_by"] is not None:
                        continue
                    records.append(
                        {
                            "fact_id": fid,
                            "migrated_to_self_fact_id": self_fid,
                            "prev_superseded_by": row["superseded_by"],
                            "prev_valid_until": row["valid_until"],
                            "prev_updated_at": float(row["updated_at"]),
                        }
                    )
                    conn.execute(
                        "UPDATE semantic_facts SET superseded_by=?, "
                        "valid_until=COALESCE(valid_until, ?), updated_at=? WHERE id=?",
                        (f"self:{self_fid}", ts, ts, fid),
                    )
                if records:
                    cur_row = conn.execute(
                        "SELECT value FROM meta_state WHERE key='cursor'"
                    ).fetchone()
                    next_cur = (int(cur_row["value"]) + 1) if cur_row else 1
                    conn.execute(
                        "INSERT OR REPLACE INTO meta_state(key, value) VALUES ('cursor', ?)",
                        (str(next_cur),),
                    )
                conn.execute("COMMIT")
            except BaseException:
                conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()
        return records

    def _record_raw_provenance_events(
        self,
        *,
        fact_id: str,
        lineage_id: str,
        prop: DistilledSelfProposition,
    ) -> list[str]:
        """Preserve every raw historical record as an immutable `self_event` linked to `fact_id`."""
        if not prop.raw_records or (len(prop.raw_records) == 1 and not prop.is_consolidated):
            return []
        self.self_store.initialize()
        recorded_ids: list[str] = []
        with self.self_store._lock:
            conn = self.self_store._connect(readonly=False)
            try:
                conn.execute("BEGIN IMMEDIATE")
                for idx, raw in enumerate(prop.raw_records):
                    dk_seed = (
                        f"migrate-self-v2:raw:{raw.origin_kind}:{raw.origin_scope}:"
                        f"{raw.origin_id or f'row{idx}'}:{int(raw.created_at)}"
                    )
                    dk_digest = self.vault.digest("self-dedupe", dk_seed)
                    ex = conn.execute(
                        "SELECT id FROM self_events WHERE dedupe_key=?",
                        (dk_digest,),
                    ).fetchone()
                    if ex is not None:
                        ev_id = str(ex["id"])
                    else:
                        ev_id = f"se_{uuid.uuid4().hex[:20]}"
                        payload = {
                            "source": prop.source,
                            "event_type": "raw_provenance",
                            "domain_scope": prop.domain_scope,
                            "visibility_tier": prop.visibility_tier,
                            "origin_kind": raw.origin_kind,
                            "origin_scope": raw.origin_scope,
                            "origin_id": raw.origin_id,
                            "source_id": raw.source_id,
                            "topic": raw.topic,
                            "text": raw.text,
                            "tags": list(raw.tags),
                            "tainted_by_owner": False,
                        }
                        ev_blob = self.vault.seal(self.self_store._event_aad(ev_id), payload)
                        conn.execute(
                            "INSERT INTO self_events("
                            "id, dedupe_key, lineage_id, source, event_type, domain_scope, "
                            "visibility_tier, tainted_by_owner, payload_blob, created_at"
                            ") VALUES (?,?,?,?,?,?,?,?,?,?)",
                            (
                                ev_id,
                                dk_digest,
                                lineage_id,
                                prop.source,
                                "raw_provenance",
                                prop.domain_scope,
                                prop.visibility_tier,
                                0,
                                ev_blob,
                                float(raw.created_at or prop.created_at),
                            ),
                        )
                    conn.execute(
                        "INSERT OR IGNORE INTO self_fact_evidence(fact_id, event_id) VALUES (?,?)",
                        (fact_id, ev_id),
                    )
                    recorded_ids.append(ev_id)
                conn.execute("COMMIT")
            except BaseException:
                conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()
            self.self_store.invalidate_cache()
        return recorded_ids

    async def _verify_recall_gate(
        self,
        *,
        self_checks: list[dict[str, Any]],
        public_checks: list[dict[str, Any]],
        owner_fact_checks: list[dict[str, Any]],
        backfilled_event_ids: list[str],
        now: float,
    ) -> dict[str, Any]:
        missing_self: list[str] = []
        leaked_self_domain: list[str] = []
        for chk in self_checks:
            q_topic = str(chk["topic"] or "").strip()
            q_combo = f"{q_topic} {str(chk['text'])[:50]}".strip()
            found = False
            for q in dict.fromkeys(p for p in (q_topic, q_combo) if p):
                hits = self.self_store.recall(
                    query=q,
                    include_all_domains=True,
                    limit=50,
                    now=now,
                )
                if any(h["id"] == chk["fact_id"] for h in hits):
                    found = True
                    break
            if not found:
                missing_self.append(chk["fact_id"])
            if chk["visibility_tier"] == "self_social":
                foreign_hits = self.self_store.recall(
                    query=q_topic or q_combo,
                    caller_domain="forbidden:other:domain",
                    include_all_domains=False,
                    limit=50,
                    now=now,
                )
                if any(h["id"] == chk["fact_id"] for h in foreign_hits):
                    leaked_self_domain.append(chk["fact_id"])

        missing_public: list[str] = []
        leaked_public: list[str] = []
        for pchk in public_checks:
            q_topic = str(pchk["topic"] or "").strip()
            q_combo = f"{q_topic} {str(pchk['summary'])[:50]}".strip()
            hit: dict[str, Any] | None = None
            for q in dict.fromkeys(p for p in (q_topic, q_combo) if p):
                hits = self.world_store.recall_public_experiences(query=q, limit=50, now=now)
                hit = next((h for h in hits if h["id"] == pchk["public_id"]), None)
                if hit is not None:
                    break
            if hit is None:
                missing_public.append(pchk["public_id"])
                continue
            joined = f"{hit.get('topic', '')} {hit.get('summary', '')}".casefold()
            if "同服:" in joined or "聊了「" in joined:
                leaked_public.append(pchk["public_id"])
            for pname in pchk["forbidden_names"]:
                if len(pname) >= 2 and pname.casefold() in joined:
                    leaked_public.append(pchk["public_id"])
                    break

        missing_owner_facts: list[str] = []
        if owner_fact_checks:
            retriever = HybridRetriever(self.s, self.owner_store, self.world_store)
            for fchk in owner_fact_checks:
                q_topic = str(fchk["topic"] or "").strip()
                q_combo = f"{q_topic} {str(fchk['text'])[:50]}".strip()
                found = False
                for q in dict.fromkeys(p for p in (q_topic, q_combo) if p):
                    res = await retriever.recall(query=q, layers=["facts"], limit=30, now=now)
                    if any(it.get("id") == fchk["fact_id"] for it in res.get("items") or []):
                        found = True
                        break
                if not found:
                    missing_owner_facts.append(fchk["fact_id"])

        missing_events: list[str] = []
        for eid in backfilled_event_ids:
            if self.owner_store.get_event(eid) is None:
                missing_events.append(eid)

        passed = not (
            missing_self
            or leaked_self_domain
            or missing_public
            or leaked_public
            or missing_owner_facts
            or missing_events
        )
        return {
            "passed": passed,
            "self_checked": len(self_checks),
            "public_checked": len(public_checks),
            "owner_facts_checked": len(owner_fact_checks),
            "backfilled_events_checked": len(backfilled_event_ids),
            "missing_self_fact_ids": missing_self,
            "leaked_self_domain_ids": leaked_self_domain,
            "missing_public_experience_ids": missing_public,
            "leaked_public_experience_ids": leaked_public,
            "missing_owner_fact_ids": missing_owner_facts,
            "missing_event_ids": missing_events,
        }

    def apply(
        self,
        *,
        manifest_path: Path,
        now: float | None = None,
    ) -> dict[str, Any]:
        """Execute Steps A, B, and C atomically with recall gate and 0600 rollback manifest."""
        mpath = Path(manifest_path).expanduser().resolve()
        check_not_symlink(mpath)
        plan = self._plan_migration(now=now)
        ref_now = float(plan["ref_now"])

        # Take pre-apply VACUUM snapshots BEFORE any mutation so rollback is 100% exact.
        snapshots = self._take_pre_apply_snapshots(mpath)

        # ---- Step A1: Distill MC -> SelfStore + Curated Fail-Closed WorldStore ----
        self_created_facts: list[str] = []
        mc_self_fact_ids: list[str] = []
        self_created_events: list[str] = []
        public_created_ids: list[str] = []
        self_checks: list[dict[str, Any]] = []
        public_checks: list[dict[str, Any]] = []
        z2_mc_to_self: dict[str, str] = {}
        mc_provenance: list[dict[str, Any]] = []

        for canon in plan["canonical_mc"]:
            ev_type = (
                "milestone"
                if canon.category == "milestone"
                else ("skill" if canon.category == "skill" else "experience")
            )
            sres = self.self_store.record_experience(
                source="minecraft",
                event_type=ev_type,
                domain_scope=canon.domain_scope,
                visibility_tier=canon.visibility_tier,
                topic=canon.topic,
                text=canon.text,
                raw_summary=canon.raw_summary,
                category=canon.category,
                tags=canon.tags,
                entities=canon.entities,
                participants=canon.participants,
                chat_highlights=canon.peer_chats,
                tainted_by_owner=False,
                dedupe_key=canon.dedupe_key,
                valid_from=canon.valid_from,
                embedding=canon.sem_vec,
                created_at=canon.created_at,
                now=canon.updated_at,
            )
            self_fid = str(sres["fact_id"])
            self_eid = str(sres["event_id"])
            self_lid = str(sres["lineage_id"])
            self_created_facts.append(self_fid)
            mc_self_fact_ids.append(self_fid)
            self_created_events.append(self_eid)
            prov_eids = self._record_raw_provenance_events(
                fact_id=self_fid,
                lineage_id=self_lid,
                prop=canon,
            )
            self_created_events.extend(prov_eids)

            self_checks.append(
                {
                    "fact_id": self_fid,
                    "topic": canon.topic,
                    "text": canon.text,
                    "visibility_tier": str(sres["effective_tier"]),
                    "domain_scope": str(sres["domain_scope"]),
                }
            )
            for z2_fid in canon.zone2_fact_ids:
                z2_mc_to_self[z2_fid] = self_fid

            pub_id: str | None = None
            pub_rej = canon.public_reject_reason
            if canon.public_summary is not None and pub_rej is None:
                pres = self.world_store.upsert_public_experience(
                    source="minecraft",
                    topic=canon.topic,
                    summary=canon.public_summary,
                    tags=canon.public_tags,
                    lineage_id=self_lid,
                    dedupe_key=f"migrate-self-v2:pub:{canon.canonical_id}",
                    forbidden_names=canon.participants,
                    tainted_by_owner=False,
                    embedding=None,
                    created_at=canon.created_at,
                    now=canon.updated_at,
                )
                if pres.get("recorded") and pres.get("id"):
                    pub_id = str(pres["id"])
                    public_created_ids.append(pub_id)
                    public_checks.append(
                        {
                            "public_id": pub_id,
                            "topic": canon.topic,
                            "summary": canon.public_summary,
                            "forbidden_names": list(canon.participants),
                        }
                    )
                else:
                    pub_rej = str(pres.get("reject_reason") or "scrub_rejected")

            mc_provenance.append(
                {
                    "canonical_id": canon.canonical_id,
                    "self_fact_id": self_fid,
                    "self_event_id": self_eid,
                    "raw_provenance_event_ids": prov_eids,
                    "is_consolidated": canon.is_consolidated,
                    "lineage_id": self_lid,
                    "effective_tier": str(sres["effective_tier"]),
                    "domain_scope": str(sres["domain_scope"]),
                    "public_experience_id": pub_id,
                    "public_reject_reason": pub_rej,
                    "zone1_sources": canon.zone1_sources,
                    "zone2_fact_ids": canon.zone2_fact_ids,
                }
            )

        superseded_z2_records = self._supersede_migrated_owner_mc_facts(z2_mc_to_self, ts=ref_now)

        # ---- Step A2: Promote Autonomous `world_events` (Bilibili / Song / Diary) -> Self ----
        world_event_self_fact_ids: list[str] = []
        world_event_provenance: list[dict[str, Any]] = []
        for we_prop in plan["promoted_world_events"]:
            sres = self.self_store.record_experience(
                source=we_prop.source,
                event_type=we_prop.category,
                domain_scope=we_prop.domain_scope,
                visibility_tier=we_prop.visibility_tier,
                topic=we_prop.topic,
                text=we_prop.text,
                raw_summary=we_prop.raw_summary,
                category=we_prop.category,
                tags=we_prop.tags,
                entities=we_prop.entities,
                participants=[],
                chat_highlights=[],
                tainted_by_owner=False,
                dedupe_key=we_prop.dedupe_key,
                valid_from=we_prop.valid_from,
                embedding=None,
                created_at=we_prop.created_at,
                now=we_prop.updated_at,
            )
            we_fid = str(sres["fact_id"])
            we_eid = str(sres["event_id"])
            we_lid = str(sres["lineage_id"])
            self_created_facts.append(we_fid)
            world_event_self_fact_ids.append(we_fid)
            self_created_events.append(we_eid)
            self_checks.append(
                {
                    "fact_id": we_fid,
                    "topic": we_prop.topic,
                    "text": we_prop.text,
                    "visibility_tier": str(sres["effective_tier"]),
                    "domain_scope": str(sres["domain_scope"]),
                }
            )

            we_pub_id: str | None = None
            we_pub_rej = we_prop.public_reject_reason
            if we_prop.public_summary is not None and we_pub_rej is None:
                pres = self.world_store.upsert_public_experience(
                    source=we_prop.source,
                    topic=we_prop.topic,
                    summary=we_prop.public_summary,
                    tags=we_prop.public_tags,
                    lineage_id=we_lid,
                    dedupe_key=f"migrate-self-v2:we-pub:{we_prop.canonical_id}",
                    tainted_by_owner=False,
                    embedding=None,
                    created_at=we_prop.created_at,
                    now=we_prop.updated_at,
                )
                if pres.get("recorded") and pres.get("id"):
                    we_pub_id = str(pres["id"])
                    public_created_ids.append(we_pub_id)
                    public_checks.append(
                        {
                            "public_id": we_pub_id,
                            "topic": we_prop.topic,
                            "summary": we_prop.public_summary,
                            "forbidden_names": [],
                        }
                    )
                else:
                    we_pub_rej = str(pres.get("reject_reason") or "scrub_rejected")

            world_event_provenance.append(
                {
                    "canonical_id": we_prop.canonical_id,
                    "source": we_prop.source,
                    "world_event_id": (
                        we_prop.raw_records[0].origin_id if we_prop.raw_records else ""
                    ),
                    "self_fact_id": we_fid,
                    "self_event_id": we_eid,
                    "lineage_id": we_lid,
                    "public_experience_id": we_pub_id,
                    "public_reject_reason": we_pub_rej,
                }
            )

        # ---- Step B: Backfill missing Owner private turns & promote non-MC facts ----
        backfilled_event_ids: list[str] = []
        scope_seq_map: dict[str, dict[int, str]] = {
            sc: dict(mp) for sc, mp in plan["scope_seq_existing_event"].items()
        }
        scope_turn_events: dict[str, list[tuple[float, str]]] = {}

        if plan["missing_turns"]:
            self.owner_store.initialize()
        for turn in plan["missing_turns"]:
            ev_res = self.owner_store.ingest_event(
                user_text=turn.user_text,
                assistant_text=turn.assistant_text,
                source_client=turn.source_client,
                conversation_id=f"z1_legacy:{turn.scope_hash[:12]}",
                dedupe_key=turn.dedupe_key,
                timestamp_utc=turn.timestamp_utc,
                metadata={
                    "migrated_from": "zone1_cold_slice",
                    "source_scope": turn.scope,
                    "source_seqs": turn.covered_seqs,
                },
                archive_state="archived",
                batch_id=f"z1_backfill_{turn.scope_hash[:12]}",
            )
            eid = str(ev_res["id"])
            if ev_res.get("recorded"):
                backfilled_event_ids.append(eid)
            seq_map = scope_seq_map.setdefault(turn.scope, {})
            for seq in turn.covered_seqs:
                seq_map[seq] = eid
            scope_turn_events.setdefault(turn.scope, []).append((turn.timestamp_utc, eid))

        promoted_fact_ids: list[str] = []
        owner_fact_checks: list[dict[str, Any]] = []
        if plan["promoted_facts"]:
            self.owner_store.initialize()
        for pf in plan["promoted_facts"]:
            seq_map = scope_seq_map.get(pf.scope, {})
            ev_ids: list[str] = []
            for seq in pf.evidence_seqs:
                eid = seq_map.get(seq)
                if eid and eid not in ev_ids:
                    ev_ids.append(eid)
            if not ev_ids:
                # Best-effort temporal link within 600s if chronicle had no explicit evidence_seqs
                cands = scope_turn_events.get(pf.scope, [])
                if cands:
                    nearest_dt, nearest_eid = min(
                        ((abs(ts - pf.created_at), eid) for ts, eid in cands),
                        key=lambda x: x[0],
                    )
                    if nearest_dt <= 600.0:
                        ev_ids.append(nearest_eid)

            fres = self.owner_store.record_fact(
                source=pf.source_client,
                topic=pf.topic,
                text=pf.text,
                category=pf.category,
                tags=pf.tags,
                evidence_event_ids=ev_ids,
                valid_from=pf.valid_from,
                valid_until=pf.valid_until,
                dedupe_key=pf.dedupe_key,
                embedding=pf.sem_vec,
                now=pf.updated_at,
                heat_override=pf.heat,
                created_at_override=pf.created_at,
            )
            fid = str(fres["id"])
            promoted_fact_ids.append(fid)
            owner_fact_checks.append(
                {
                    "fact_id": fid,
                    "topic": pf.topic,
                    "text": pf.text,
                    "evidence_event_ids": ev_ids,
                }
            )

        # ---- Step C: Recall Verification Gate -> Archive legacy Zone 1 DBs ----
        max_vfrom = max(
            [
                ref_now,
                time.time(),
                *(c.valid_from for c in plan["canonical_mc"]),
                *(w.valid_from for w in plan["promoted_world_events"]),
                *(f.valid_from for f in plan["promoted_facts"]),
            ]
        )
        verify_ts = float(max_vfrom)
        verification = _run_coro_sync(
            self._verify_recall_gate(
                self_checks=self_checks,
                public_checks=public_checks,
                owner_fact_checks=owner_fact_checks,
                backfilled_event_ids=backfilled_event_ids,
                now=verify_ts,
            )
        )

        archived_scopes: list[dict[str, Any]] = []
        if verification["passed"]:
            for sinfo in plan["scope_infos"]:
                scope = str(sinfo["scope"])
                self.session_store.set_archived_owner_legacy(scope, True)
                archived_scopes.append(
                    {
                        "scope": scope,
                        "scope_hash": str(sinfo["scope_hash"]),
                        "db_path": str(sinfo["db_path"]),
                        "prev_enabled": bool(sinfo["orig_enabled"]),
                        "prev_archived_owner_legacy": bool(sinfo["orig_archived_owner_legacy"]),
                    }
                )

        manifest: dict[str, Any] = {
            "version": 2,
            "mode": "apply",
            "applied_at": ref_now,
            "data_dir": str(self.s.memory_data_dir),
            "mc_domain_scope": self.mc_domain_scope,
            "owner_scopes": list(self.owner_scopes),
            "verified": bool(verification["passed"]),
            "verification": verification,
            "snapshots": snapshots,
            "archived_scopes": archived_scopes,
            "step_a_mc": {
                "raw_mc_total": plan["raw_mc_count"],
                "zone1_mc_records": plan["zone1_mc_count"],
                "zone2_mc_facts": plan["zone2_mc_count"],
                "canonical_self_entries": len(mc_self_fact_ids),
                "self_fact_ids": self_created_facts,
                "mc_self_fact_ids": mc_self_fact_ids,
                "self_event_ids": self_created_events,
                "public_experience_ids": public_created_ids,
                "superseded_owner_mc_facts": superseded_z2_records,
                "provenance": mc_provenance,
            },
            "step_a_world_events": {
                "world_events_scanned": plan["raw_world_events_scanned"],
                "promoted_self_fact_ids": world_event_self_fact_ids,
                "provenance": world_event_provenance,
            },
            "step_b_reconciliation": {
                "backfilled_event_ids": backfilled_event_ids,
                "promoted_fact_ids": promoted_fact_ids,
            },
        }
        _write_private_json(mpath, manifest)

        return {
            "mode": "apply",
            "manifest_path": str(mpath),
            "verified": bool(verification["passed"]),
            "verification": verification,
            "archived_scopes": [a["scope"] for a in archived_scopes],
            "self_facts_written": len(self_created_facts),
            "mc_self_facts_written": len(mc_self_fact_ids),
            "world_events_promoted": len(world_event_self_fact_ids),
            "public_experiences_written": len(public_created_ids),
            "superseded_owner_mc_facts": len(superseded_z2_records),
            "backfilled_events": len(backfilled_event_ids),
            "promoted_owner_facts": len(promoted_fact_ids),
        }

    def rollback(self, manifest_path: Path) -> dict[str, Any]:
        """Losslessly restore pre-apply state from a 0600 migration manifest."""
        mpath = Path(manifest_path).expanduser().resolve()
        if not mpath.is_file():
            raise FileNotFoundError(f"Migration manifest not found: {mpath}")
        manifest = json.loads(mpath.read_text(encoding="utf-8"))

        # 1. Restore Zone 1 session_meta flags (enabled=1, archived_owner_legacy=0)
        restored_scopes: list[str] = []
        for entry in manifest.get("archived_scopes") or []:
            scope = str(entry["scope"])
            prev_enabled = bool(entry.get("prev_enabled", True))
            prev_archived = bool(entry.get("prev_archived_owner_legacy", False))
            self.session_store.set_archived_owner_legacy(scope, prev_archived, enabled=prev_enabled)
            restored_scopes.append(scope)

        # 2. Restore owner.sqlite3, world.sqlite3, self.sqlite3 from pre-apply VACUUM snapshots
        snap_info = (manifest.get("snapshots") or {}).get("dbs") or {}
        restored_dbs: list[str] = []
        fallback_needed = False

        for label in ("owner", "world", "self"):
            meta = snap_info.get(label)
            if not isinstance(meta, dict):
                fallback_needed = True
                continue
            target_path = Path(str(meta["target_path"]))
            check_not_symlink(target_path, root=self.s.memory_data_dir)
            existed = bool(meta.get("existed"))
            if not existed:
                for cand in (
                    target_path,
                    Path(f"{target_path}-wal"),
                    Path(f"{target_path}-shm"),
                ):
                    if cand.exists():
                        cand.unlink()
                restored_dbs.append(f"{label}:removed")
                continue

            snap_raw = meta.get("snapshot_path")
            snap_path = Path(str(snap_raw)) if snap_raw else None
            if snap_path is None or not snap_path.is_file():
                fallback_needed = True
                continue
            expected_sha = str(meta.get("sha256") or "")
            if expected_sha and _sha256_file(snap_path) != expected_sha:
                raise ValueError(f"Snapshot SHA-256 mismatch for {label}: {snap_path}")

            tmp = target_path.parent / f".{target_path.name}.rollback.{os.getpid()}"
            shutil.copy2(snap_path, tmp)
            os.chmod(tmp, 0o600)
            for sidecar in (Path(f"{target_path}-wal"), Path(f"{target_path}-shm")):
                if sidecar.exists():
                    sidecar.unlink()
            os.replace(tmp, target_path)
            os.chmod(target_path, 0o600)
            restored_dbs.append(f"{label}:restored")

        if fallback_needed:
            self._rollback_row_level_fallback(manifest)

        self.owner_store._initialized = False
        self.self_store._initialized = False
        self.self_store.invalidate_cache()
        self.world_store._initialized = False
        self.world_store._pubexp_index = None
        self.world_store._pubexp_index_fp = None

        return {
            "mode": "rollback",
            "manifest_path": str(mpath),
            "restored_scopes": restored_scopes,
            "restored_dbs": restored_dbs,
            "fallback_applied": fallback_needed,
        }

    def _rollback_row_level_fallback(self, manifest: dict[str, Any]) -> None:
        """Fallback row-level rollback respecting immutable triggers if snapshots were removed."""
        step_a = manifest.get("step_a_mc") or {}
        step_b = manifest.get("step_b_reconciliation") or {}

        # Revert Owner semantic_facts (promoted + superseded MC pointers)
        if self.owner_store.db_path.exists():
            conn = open_sqlite(
                self.owner_store.db_path,
                readonly=False,
                durable=self.s.sqlite_durable,
                root=self.s.memory_data_dir,
            )
            with closing(conn):
                conn.execute("BEGIN IMMEDIATE")
                for fid in step_b.get("promoted_fact_ids") or []:
                    conn.execute("DELETE FROM fact_evidence WHERE fact_id=?", (fid,))
                    conn.execute("DELETE FROM fact_entities WHERE fact_id=?", (fid,))
                    conn.execute("DELETE FROM fact_links WHERE src_id=? OR dst_id=?", (fid, fid))
                    conn.execute("DELETE FROM semantic_facts WHERE id=?", (fid,))
                for rec in step_a.get("superseded_owner_mc_facts") or []:
                    conn.execute(
                        "UPDATE semantic_facts SET superseded_by=?, valid_until=?, updated_at=? "
                        "WHERE id=?",
                        (
                            rec.get("prev_superseded_by"),
                            rec.get("prev_valid_until"),
                            rec.get("prev_updated_at"),
                            rec["fact_id"],
                        ),
                    )
                conn.execute("COMMIT")

        # Revert Self facts
        if self.self_store.db_path.exists():
            conn = open_sqlite(
                self.self_store.db_path,
                readonly=False,
                durable=self.s.sqlite_durable,
                root=self.s.memory_data_dir,
            )
            with closing(conn):
                conn.execute("BEGIN IMMEDIATE")
                for sfid in step_a.get("self_fact_ids") or []:
                    conn.execute("DELETE FROM self_fact_evidence WHERE fact_id=?", (sfid,))
                    conn.execute("DELETE FROM self_fact_entities WHERE fact_id=?", (sfid,))
                    conn.execute(
                        "DELETE FROM self_fact_links WHERE src_id=? OR dst_id=?", (sfid, sfid)
                    )
                    conn.execute("DELETE FROM self_facts WHERE id=?", (sfid,))
                conn.execute("COMMIT")

        # Revert World public_experiences
        if self.world_store.db_path.exists():
            conn = open_sqlite(
                self.world_store.db_path,
                readonly=False,
                durable=self.s.sqlite_durable,
                root=self.s.memory_data_dir,
            )
            with closing(conn):
                conn.execute("BEGIN IMMEDIATE")
                for pid in step_a.get("public_experience_ids") or []:
                    conn.execute("DELETE FROM public_experiences WHERE id=?", (pid,))
                conn.execute("COMMIT")


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="hakimi-memory migrate-self-v2",
        description=(
            "Reversible historical MC + Owner private Zone 1 migration engine "
            "(defaults to zero-mutation --dry-run)."
        ),
    )
    parser.add_argument(
        "--data-dir",
        type=Path,
        default=None,
        help="Path to hakimi-memory data directory (defaults to HAKIMI_MEMORY_DATA_DIR).",
    )
    parser.add_argument(
        "--owner-scope",
        action="append",
        default=[],
        help="Repeatable legacy Owner private Zone 1 scope (e.g. home:telegram:...:private:...).",
    )
    parser.add_argument(
        "--mc-domain-scope",
        default=DEFAULT_MC_DOMAIN_SCOPE,
        help=f"Domain scope for MC self_social entries (default: {DEFAULT_MC_DOMAIN_SCOPE}).",
    )
    parser.add_argument(
        "--encryption-key",
        default="",
        help="Optional encryption key override (otherwise uses Settings / env).",
    )

    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--dry-run",
        action="store_true",
        help="Read-only plan without modifying any bytes on disk (DEFAULT).",
    )
    mode.add_argument(
        "--apply",
        action="store_true",
        help="Apply migration, run recall verification gate, and archive legacy Zone 1 DBs.",
    )
    mode.add_argument(
        "--rollback",
        type=Path,
        default=None,
        metavar="MANIFEST_PATH",
        help="Losslessly roll back a previous --apply run using its 0600 manifest JSON.",
    )
    parser.add_argument(
        "--manifest",
        type=Path,
        default=None,
        help="Output path for the 0600 rollback manifest JSON (used with --apply).",
    )
    return parser


def run_cli(argv: Sequence[str] | None = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)

    updates: dict[str, Any] = {}
    if args.data_dir is not None:
        updates["memory_data_dir"] = args.data_dir
    if args.encryption_key:
        updates["memory_encryption_key"] = SecretStr(args.encryption_key)
    settings = Settings()
    if updates:
        settings = settings.model_copy(update=updates)

    migrator = SelfV2Migrator(
        settings,
        owner_scopes=args.owner_scope,
        mc_domain_scope=args.mc_domain_scope,
    )

    if args.rollback is not None:
        result = migrator.rollback(args.rollback)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0

    if args.apply:
        manifest_path = (
            args.manifest
            if args.manifest is not None
            else settings.memory_data_dir / "migrate_self_v2_manifest.json"
        )
        result = migrator.apply(manifest_path=manifest_path)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0 if result.get("verified") else 2

    result = migrator.dry_run()
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


def main() -> None:
    raise SystemExit(run_cli(sys.argv[1:]))


if __name__ == "__main__":
    main()
