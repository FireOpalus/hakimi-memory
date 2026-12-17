"""Import candidate facts from JSON, JSONL, or sealed plan.enc into Zone 2 fact_candidates.

Supports ``--dry-run`` (default) and ``--apply`` without printing raw claim text to stdout.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import sys
from collections import Counter
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from hakimi_memory.auth import sanitize_text
from hakimi_memory.config import Settings
from hakimi_memory.storage.owner_store import OwnerStore
from hakimi_memory.vault import Vault, VaultError, is_semantic_blob, open_vector_blob

REVIEWED_PLAN_CONTEXT = "owner:reviewed-raw-supplement:v1"
TRIAGE_BUNDLE_CONTEXT = "owner:triage-candidates:v1"
_FERNET_PREFIX = b"gAAAAAB"


def _unpack_plan_row(row: Sequence[Any]) -> tuple[Any, ...]:
    return tuple(
        base64.b64decode(cell["blob"], validate=True)
        if isinstance(cell, Mapping) and "blob" in cell
        else cell
        for cell in row
    )


def _extract_reviewed_plan_items(plan: Mapping[str, Any], vault: Vault) -> list[dict[str, Any]]:
    batches = plan.get("batches")
    if not isinstance(batches, list):
        raise ValueError("invalid_reviewed_plan_batches")
    items: list[dict[str, Any]] = []
    for batch in batches:
        if not isinstance(batch, Mapping):
            raise ValueError("invalid_reviewed_plan_batch")
        ev_by_fid: dict[str, list[str]] = {}
        for ev_row in batch.get("fact_evidence") or ():
            unpacked_ev = _unpack_plan_row(ev_row)
            if len(unpacked_ev) >= 2:
                ev_by_fid.setdefault(str(unpacked_ev[0]), []).append(str(unpacked_ev[1]))

        for raw_row in batch.get("semantic_facts") or ():
            unpacked = _unpack_plan_row(raw_row)
            if len(unpacked) != 14:
                raise ValueError("invalid_reviewed_plan_fact_row")
            (
                fid,
                dk_digest,
                source,
                category,
                _topic_hash,
                body_blob,
                enc_vector,
                _vkind,
                _heat,
                created,
                _updated,
                valid_from,
                valid_until,
                _superseded,
            ) = unpacked
            fid_str = str(fid)
            doc = vault.open(f"owner-memory:e:{fid_str}", body_blob)
            if not isinstance(doc, Mapping):
                raise ValueError("invalid_reviewed_plan_payload")
            raw_vec = (
                open_vector_blob(vault, f"owner-memory:v:{fid_str}", enc_vector)
                if enc_vector is not None
                else None
            )
            items.append(
                {
                    "source": str(doc.get("source") or source),
                    "category": str(doc.get("category") or category),
                    "topic": str(doc.get("topic") or ""),
                    "text": str(doc.get("text") or ""),
                    "tags": list(doc.get("tags") or []),
                    "entities": list(doc.get("entities") or []),
                    "entity_origins": dict(doc.get("entity_origins") or {}),
                    "evidence_event_ids": ev_by_fid.get(fid_str, []),
                    "valid_from": valid_from if valid_from is not None else created,
                    "valid_until": valid_until,
                    "dedupe_key": str(dk_digest) if dk_digest else None,
                    "dedupe_key_is_digest": bool(dk_digest),
                    "embedding": raw_vec if is_semantic_blob(raw_vec) else None,
                }
            )
    return items


def _normalize_parsed_container(parsed: Any) -> tuple[list[dict[str, Any]], str | None]:
    if isinstance(parsed, list):
        return [dict(x) for x in parsed if isinstance(x, Mapping)], None
    if isinstance(parsed, Mapping):
        raw_list = parsed.get("items")
        if raw_list is None:
            raw_list = parsed.get("candidates")
        if not isinstance(raw_list, list):
            raise ValueError("expected_items_list_in_json_object")
        file_batch = str(parsed["batch_id"]).strip() if parsed.get("batch_id") else None
        return [dict(x) for x in raw_list if isinstance(x, Mapping)], file_batch
    raise ValueError("unsupported_candidate_container")


def load_candidate_items(
    raw_bytes: bytes,
    *,
    input_name: str,
    vault: Vault,
) -> tuple[list[dict[str, Any]], str | None, str]:
    """Parse candidate items from ``.json``, ``.jsonl``, or encrypted ``plan.enc`` bytes."""
    lower_name = input_name.lower()
    stripped = raw_bytes.strip()
    if lower_name.endswith(".enc") or stripped.startswith(_FERNET_PREFIX):
        try:
            plan_obj = vault.open(REVIEWED_PLAN_CONTEXT, stripped)
            if isinstance(plan_obj, Mapping) and "batches" in plan_obj:
                return _extract_reviewed_plan_items(plan_obj, vault), None, "plan.enc"
        except VaultError:
            pass
        bundle = vault.open(TRIAGE_BUNDLE_CONTEXT, stripped)
        items, file_batch = _normalize_parsed_container(bundle)
        return items, file_batch, "plan.enc"

    text = raw_bytes.decode("utf-8")
    if lower_name.endswith(".jsonl"):
        items = [
            dict(obj)
            for line in text.splitlines()
            if line.strip() and isinstance((obj := json.loads(line)), Mapping)
        ]
        return items, None, "jsonl"

    try:
        parsed = json.loads(text)
        items, file_batch = _normalize_parsed_container(parsed)
        return items, file_batch, "json"
    except json.JSONDecodeError:
        items = [
            dict(obj)
            for line in text.splitlines()
            if line.strip() and isinstance((obj := json.loads(line)), Mapping)
        ]
        return items, None, "jsonl"


def preview_candidates(
    owner: OwnerStore,
    items: Sequence[Mapping[str, Any]],
    *,
    batch_id: str,
) -> dict[str, Any]:
    """Simulate import against read-only OwnerStore without mutating SQLite."""
    owner.initialize()
    secrets = owner.s.configured_secrets()
    ts = time_now = owner._now()
    _ = time_now

    conn = owner._connect(readonly=True)
    try:
        existing_cand_dks = {
            str(r["dedupe_key"])
            for r in conn.execute(
                "SELECT dedupe_key FROM fact_candidates WHERE dedupe_key IS NOT NULL"
            ).fetchall()
        }
        active_fact_dks: set[str] = set()
        active_topic_texts: set[tuple[str, str]] = set()
        for fr in conn.execute(
            "SELECT id, dedupe_key, payload_blob, valid_from, valid_until "
            "FROM semantic_facts WHERE superseded_by IS NULL"
        ).fetchall():
            vf = float(fr["valid_from"])
            vu = float(fr["valid_until"]) if fr["valid_until"] is not None else None
            if not (vf <= ts and (vu is None or vu > ts)):
                continue
            if fr["dedupe_key"] is not None:
                active_fact_dks.add(str(fr["dedupe_key"]))
            fdata = owner.vault.open(f"owner-memory:e:{fr['id']}", fr["payload_blob"])
            if isinstance(fdata, Mapping):
                ft = str(fdata.get("topic") or "").strip().casefold()
                fx = str(fdata.get("text") or "").strip().casefold()
                if ft and fx:
                    active_topic_texts.add((ft, fx))
    finally:
        conn.close()

    seen_in_batch: set[str] = set()
    would_import = 0
    duplicates = 0
    active_fact_duplicates = 0
    skipped = 0
    categories: Counter[str] = Counter()

    for raw_item in items:
        clean_topic = sanitize_text(
            raw_item.get("topic") or "", secrets, max_chars=80, reject_on_secret=False
        )
        clean_text = sanitize_text(
            raw_item.get("text") or "", secrets, max_chars=600, reject_on_secret=False
        )
        if not clean_topic or not clean_text:
            skipped += 1
            continue
        clean_cat = (
            sanitize_text(
                raw_item.get("category") or "fact", secrets, max_chars=32, reject_on_secret=False
            )
            or "fact"
        ).lower()
        dk_is_digest = bool(raw_item.get("dedupe_key_is_digest"))
        provided_dk = str(raw_item.get("dedupe_key") or "").strip()
        if dk_is_digest and provided_dk:
            dk_digest = provided_dk[:128]
        else:
            if provided_dk:
                raw_dk = sanitize_text(provided_dk, secrets, max_chars=128)
            else:
                basis = f"{clean_topic.casefold()}\n{clean_text.casefold()}"
                raw_dk = f"cand:{hashlib.sha256(basis.encode('utf-8')).hexdigest()[:40]}"
            dk_digest = owner.vault.digest("owner-memory-dedupe", raw_dk[:128])

        if dk_digest in existing_cand_dks or dk_digest in seen_in_batch:
            duplicates += 1
            continue
        seen_in_batch.add(dk_digest)
        would_import += 1
        categories[clean_cat] += 1
        if (
            dk_digest in active_fact_dks
            or (clean_topic.casefold(), clean_text.casefold()) in active_topic_texts
        ):
            active_fact_duplicates += 1

    return {
        "mode": "dry_run",
        "batch_id": batch_id,
        "total_input": len(items),
        "would_import": would_import,
        "duplicates": duplicates,
        "active_fact_duplicates": active_fact_duplicates,
        "skipped": skipped,
        "categories": dict(categories),
    }


def run_import(
    owner: OwnerStore,
    *,
    input_path: Path | str,
    batch_id: str | None = None,
    apply: bool = False,
    stdin_bytes: bytes | None = None,
) -> dict[str, Any]:
    """Load candidate file/stdin and either dry-run preview or apply to ``fact_candidates``."""
    if str(input_path) == "-":
        raw_bytes = stdin_bytes if stdin_bytes is not None else sys.stdin.buffer.read()
        input_name = "stdin"
        stem = "stdin"
    else:
        path = Path(input_path)
        if path.is_symlink() or not path.is_file():
            raise ValueError(f"Invalid or missing input file: {path}")
        raw_bytes = path.read_bytes()
        input_name = path.name
        stem = path.stem or "import"

    sha_short = hashlib.sha256(raw_bytes).hexdigest()[:10]
    items, file_batch, detected_format = load_candidate_items(
        raw_bytes, input_name=input_name, vault=owner.vault
    )
    eff_batch_id = (batch_id or "").strip() or file_batch or f"triage_{stem}_{sha_short}"

    if not apply:
        preview = preview_candidates(owner, items, batch_id=eff_batch_id)
        preview["format"] = detected_format
        return preview

    result = owner.import_fact_candidates(items, batch_id=eff_batch_id)
    return {
        "mode": "apply",
        "format": detected_format,
        "total_input": len(items),
        **result,
    }


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--input",
        required=True,
        help="Path to .json, .jsonl, or encrypted plan.enc file (or '-' for stdin).",
    )
    parser.add_argument(
        "--batch-id",
        default=None,
        help="Explicit batch identifier for imported fact candidates.",
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--dry-run",
        action="store_true",
        help="Validate and preview import counts without writing to owner.sqlite3 (default).",
    )
    mode.add_argument(
        "--apply",
        action="store_true",
        help="Commit imported candidates into encrypted fact_candidates table.",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    os.umask(0o077)
    args = build_arg_parser().parse_args(argv)
    settings = Settings()
    enc_key = settings.effective_encryption_key
    if not enc_key:
        raise ValueError("HAKIMI_MEMORY_ENCRYPTION_KEY must be configured.")
    owner = OwnerStore(settings, Vault(enc_key))
    report = run_import(
        owner,
        input_path=args.input,
        batch_id=args.batch_id,
        apply=bool(args.apply),
    )
    print(json.dumps(report, ensure_ascii=False, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
