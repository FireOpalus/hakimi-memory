"""Build private comparison copies from raw checkpoints. Never connect to the live DB.

queue writes only sanitized, encrypted fact embedding inputs. build requires complete
checkpoints and semantic vectors unless an explicit subset is selected for a pilot.
No model calls or externally visible listeners are started by this module.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import logging
import os
import re
import shutil
import sqlite3
import uuid
from collections import Counter, defaultdict
from contextlib import closing
from pathlib import Path
from typing import Any

from hakimi_memory.app import MemoryService
from hakimi_memory.auth import sanitize_text
from hakimi_memory.config import Settings
from hakimi_memory.diagnostics import MemoryDiagnostics
from hakimi_memory.vault import Vault, open_vector_blob
from scripts.assess_entity_rebuild import (
    AUTO,
    ContextIndex,
    Proposed,
    _keep_direct_facts,
    _verify_integrity,
    choose,
    conversations,
    matching_pairs,
    metrics,
    quality,
    read_facts,
)
from scripts.embed_trial_facts import CONTEXT, document, key, load_vectors
from scripts.rebuild_owner_entities import Batch, atomic_file, emit, read_snapshot, snapshot
from scripts.replay_raw_history import History, Journal, MissingPart, open_history, shield

JSON = dict[str, Any]
VARIANTS = ("baseline", "rebuilt", "dedup", "supplement")


def target_dir(root: Path, target: str) -> Path:
    if not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,39}", target):
        raise ValueError("unsafe_result_name")
    parent = root / "results"
    if parent.is_symlink() or not parent.is_dir():
        raise ValueError("unsafe_result_root")
    return parent / target


def variant_config(s: Settings, folder: Path) -> Settings:
    return s.model_copy(
        update={
            "memory_data_dir": folder,
            "agy_index_enabled": True,
            # Reproduce the frozen trial's unreserved mixed ranking, even if
            # the live service now retains a turn. The slot probe merges once.
            "recall_event_slots": 0,
            # The frozen comparison included the old summary corpus and its BM25 curve.
            "conversation_summary_turns": 60,
            "background_workers_enabled": False,
            "gdrive_export_enabled": False,
            "inspector_enabled": False,
            "vertex_enabled": False,
            "local_backup_dir": None,
            "local_export_dir": None,
            "hermes_base_url": "",
            "hermes_isolated_base_url": "",
        }
    )


def groups_of_origin(db: sqlite3.Connection, h: History) -> list[Batch]:
    """For historical coverage metrics only. These groups never reach the extractor."""
    ids = defaultdict(list)
    modes = {
        r["id"]: h.vault.open("owner:episode:" + r["id"], r["payload_blob"]).get("mode", "")
        for r in db.execute("SELECT id,payload_blob FROM episodes")
    }
    covered = set()
    for ep, eid in db.execute("SELECT episode_id,event_id FROM episode_evidence"):
        ids[ep].append(h.safe[eid])
        covered.add(eid)
    result = [Batch(i, k, modes[k], rows) for i, (k, rows) in enumerate(ids.items())]
    result.append(
        Batch(len(result), "", "other", [e for k, e in h.safe.items() if k not in covered])
    )
    return result


def inputs(h: History, ids: tuple[str, ...]) -> list[JSON]:
    return [
        dict(
            id=i,
            timestamp=h.safe[i]["timestamp_utc"],
            source_client=h.safe[i]["source_client"],
            **h.safe[i]["dialogue"],
        )
        for i in ids
    ]


async def collect(
    h: History, root: Path, digest: str, *, only: list[int] | None = None, partial: bool = False
) -> tuple[list[Proposed], JSON]:
    journal = Journal(root, digest, h)
    result = []
    ignored = 0
    for seg in h.segments:
        if only is not None and seg.number not in only:
            continue
        try:
            rows = await journal.extract(seg)
        except MissingPart:
            if not partial:
                raise ValueError("incomplete_replay") from None
            ignored += 1
            continue
        source = inputs(h, seg.context + seg.ids)
        for i, row in enumerate(rows):
            refs = row["evidence_event_ids"]
            mode = (
                "active"
                if any(h.safe[e]["archive_state"] != "archived" for e in refs)
                else "archived"
            )
            b = Batch(seg.number, seg.batch_id, mode, source)
            result.append(Proposed(b, row, i))
    if only and {b.number for b in h.segments if b.number in only} != set(only):
        raise ValueError("unknown_segment")
    if len({p.key for p in result}) != len(result):
        raise ValueError("nonunique_trial_id")
    return result, dict(journal.stats, missing_batches=ignored)


def embedding_input(p: Proposed, h: History) -> str:
    return shield(document(p.item), h.s.configured_secrets())


def queue(root: Path, proposals: list[Proposed], h: History, limit: int | None) -> dict[str, int]:
    path = root / "embeddings"
    if path.is_symlink() or not path.is_dir() or limit is not None and limit <= 0:
        raise ValueError("unsafe_queue")
    v = h.vault
    cache = load_vectors(path / "vectors.enc", v)
    docs = {key(v, doc): doc for p in proposals if (doc := embedding_input(p, h))}
    if any(not d.strip() or len(d) > 2000 for d in docs.values()):
        raise ValueError("unsafe_document")
    needed = {k: doc for k, doc in docs.items() if k not in cache}
    selected = dict(list(needed.items())[:limit])
    atomic_file(path / "requests.enc", v.seal(CONTEXT, selected))
    return dict(
        proposals=len(proposals),
        distinct=len(docs),
        cached=len(docs) - len(needed),
        pending=len(needed),
        selected=len(selected),
    )


def selections(
    rows: list[Proposed],
    old: list[JSON],
    near: dict[int, set[int]],
    h: History,
    contexts: ContextIndex,
) -> tuple[dict[str, list[Proposed]], dict[str, JSON]]:
    """Keep the exact parser result, then measure overlap and conservative gates separately."""
    dedup, held = choose(old, rows, near, contexts, conservative=False)
    # An unassigned turn can support its own statement in a full replay. Do not
    # promote it automatically into a conservative supplement.
    unknown = {p.key for p in rows if p.evidence & contexts.unresolved}
    masked = {
        p.key for p in rows if re.search(r"\*{4,}|\[已遮盖\]|\[凭证已隐去\]", document(p.item))
    }
    reserved = unknown | masked
    safe = [p for p in rows if p.key not in reserved]
    # matching_pairs uses indices into (old + proposals), so remap after filtering.
    order = [*range(len(old)), *(i for i, p in enumerate(rows, len(old)) if p.key not in reserved)]
    remap = {prev: i for i, prev in enumerate(order)}
    filtered = {
        remap[i]: {remap[j] for j in js if j in remap} for i, js in near.items() if i in remap
    }
    extra, rejected = choose(old, safe, filtered, contexts, conservative=True)
    rejected.update({k: "unassigned" if k in unknown else "masked_content" for k in reserved})
    for p in rows:
        if len({h.runs[i] for i in p.evidence}) != 1:
            raise ValueError("crossed_boundary")
    if len(dedup) + len(held) != len(rows) or len(extra) + len(rejected) != len(rows):
        raise ValueError("selection_accounting")
    return (
        dict(baseline=[], rebuilt=rows, dedup=dedup, supplement=extra),
        dict(dedup=held, supplement=rejected),
    )


def relation(refs: set[str], h: History) -> str:
    if not refs:
        return "no_evidence"
    if len({h.sessions[e] for e in refs if e in h.sessions}) > 1:
        return "cross_session"
    if not refs <= h.sessions.keys():
        return "unconfirmed"
    return "one_run" if len({h.runs[e] for e in refs}) == 1 else "disconnected_runs"


def graph_summary(service: MemoryService) -> JSON:
    service.agy.refresh()
    index = service.agy.view.stats()
    graph = MemoryDiagnostics(service).build_constellation_graph(compact_events=True)
    ids = {n["id"] for n in graph["nodes"]}
    if len(ids) != len(graph["nodes"]) or any(graph["truncated"].values()):
        raise ValueError("incomplete_graph")
    if any(e["source"] not in ids or e["target"] not in ids for e in graph["edges"]):
        raise ValueError("dangling_graph_edge")
    edges = Counter(e["kind"] for e in graph["edges"])
    covered = [t for c in graph["conversations"] for t in c["turns"]]
    if (
        len(covered) != len({t["id"] for t in covered})
        or len(covered) != (edges["next_turn"] + edges["conversation_start"])
        or sum(bool(t["linked"]) for t in covered) != edges["next_turn"]
    ):
        raise ValueError("malformed_graph")
    return dict(
        nodes=len(ids),
        edges=len(graph["edges"]),
        kinds=graph["counts"]["by_kind"],
        edge_kinds=dict(edges),
        assigned=len(covered),
        index=index,
    )


def copy_service(src: Path, folder: Path, s: Settings) -> MemoryService:
    folder.mkdir(mode=0o700, exist_ok=False)
    clone = folder / "owner.sqlite3"
    with src.open("rb") as original, clone.open("xb") as out:
        os.fchmod(out.fileno(), 0o600)
        shutil.copyfileobj(original, out)
    cfg = variant_config(s, folder)
    if (
        cfg.owner_db_path.resolve() != clone.resolve()
        or src.samefile(clone)
        or (clone.resolve() == s.owner_db_path.resolve())
    ):
        raise ValueError("unsafe_clone")
    svc = MemoryService(cfg, embedder=object(), llm_router=object())
    svc.initialize()
    return svc


def assert_retained(
    db: sqlite3.Connection, src: sqlite3.Connection, v: Vault, rows: list[JSON], fresh: bool
) -> None:
    _verify_integrity(db, src, v, rows, fresh=fresh)
    prior = {r["id"]: tuple(r) for r in src.execute("SELECT * FROM semantic_facts")}
    kept = {
        r["id"]: tuple(r) for r in db.execute("SELECT * FROM semantic_facts") if r["id"] in prior
    }
    if fresh:
        moved = {r["id"]: tuple(r) for r in db.execute("SELECT * FROM trial_prior_facts")}
        if kept.keys() & moved.keys():
            raise ValueError("old_fact_duplicated")
        direct = {
            r["id"]
            for r in src.execute("SELECT id,source FROM semantic_facts")
            if not r["source"].startswith(AUTO)
        }
        if kept.keys() != direct:
            raise ValueError("direct_fact_moved")
        kept.update(moved)
    if kept != prior:
        raise ValueError("old_ciphertext_changed")
    for table in ("fact_entities", "fact_evidence", "fact_links"):
        original = set(map(tuple, src.execute(f"SELECT * FROM {table}")))
        current = {tuple(r) for r in db.execute(f"SELECT * FROM {table}") if r[0] in prior}
        if fresh:
            current.update(map(tuple, db.execute(f"SELECT * FROM trial_prior_{table}")))
        if current != original:
            raise ValueError("old_edge_changed")


def project(
    root: Path,
    out: Path,
    name: str,
    h: History,
    old: list[JSON],
    contexts: ContextIndex,
    groups: list[Batch],
    selected: list[Proposed],
    vectors: dict[str, bytes],
) -> JSON:
    if (
        name not in VARIANTS
        or out.parent.resolve() != root.resolve() / "results"
        or out.is_symlink()
    ):
        raise ValueError("invalid_variant")
    src, _ = snapshot(root)
    service = copy_service(src, out / name, h.s)
    owner = service.owner
    fresh = name in ("rebuilt", "dedup")
    if fresh:
        _keep_direct_facts(owner)
    secrets = h.s.configured_secrets()
    # The source dialogue can predate the experiment by years. Do not give
    # it today's recency or supersede any immutable, manually recorded history.
    with closing(owner._connect()) as db, db:
        db.execute("BEGIN IMMEDIATE")
        for p in selected:
            row = p.item
            vector = vectors[key(h.vault, embedding_input(p, h))]
            when = max(h.safe[e]["timestamp_epoch"] for e in p.evidence)
            saved = owner.record_fact(
                **{**row, "supersedes_topic": None, "embedding": vector},
                fact_id=p.key,
                now=when,
                valid_from=when,
                _transaction=db,
            )
            if not saved["created"] or saved["id"] != p.key or saved["vector_kind"] != "semantic":
                raise ValueError("proposal_collision")
        if selected:
            from hakimi_memory.storage.owner_events import _bump_cursor

            _bump_cursor(db)
    with closing(owner._connect(readonly=True)) as db, closing(read_snapshot(src)) as original:
        rows = read_facts(db, h.vault)
        assert_retained(db, original, h.vault, rows, fresh)
        by_id = {r["id"]: r for r in rows}
        blobs = dict(db.execute("SELECT id,vector_blob FROM semantic_facts"))
        if len(rows) != len(old) - sum(fresh and f["source"].startswith(AUTO) for f in old) + len(
            selected
        ):
            raise ValueError("count_mismatch")
        for p in selected:
            saved = by_id[p.key]
            if (
                set(saved["evidence_event_ids"]) != p.evidence
                or saved["source"] != p.item["source"]
                or saved["entities"] != p.item["entities"]
                or saved.get("entity_origins", {}) != p.item["entity_origins"]
                or any(
                    saved[k] != sanitize_text(p.item[k], secrets, max_chars=limit)
                    for k, limit in (("topic", 80), ("text", 600), ("category", 32))
                )
                or open_vector_blob(h.vault, "owner-memory:v:" + p.key, blobs[p.key])
                != vectors[key(h.vault, embedding_input(p, h))]
            ):
                raise ValueError("saved_proposal_mismatch")
    info = metrics(rows, groups, old, contexts)
    info.update(
        new_facts=len(selected),
        new_quality=quality(selected, contexts),
        relationships=dict(Counter(relation(set(f["evidence_event_ids"]), h) for f in rows)),
        raw_sources=sum(f["source"].startswith("events:raw_") for f in rows),
        active_cited=len(
            {
                e
                for f in rows
                for e in f["evidence_event_ids"]
                if h.safe[e]["archive_state"] == "active"
            }
        ),
        previous_context_cited=sum(
            bool(p.evidence - {*h.segments[p.batch.number].ids}) for p in selected
        ),
        graph=graph_summary(service),
    )
    graph = info["graph"]
    if graph["kinds"].get("fact", 0) != len(rows) or graph["kinds"].get("event", 0) != len(h.safe):
        raise ValueError("graph_count_mismatch")
    service.retriever.invalidate()
    with closing(owner._connect()) as db:
        if db.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0] != 0:
            raise ValueError("busy_clone")
    return info


def build(root: Path, target: str, h: History, new: list[Proposed], trial: JSON) -> None:
    dest = target_dir(root, target)
    if dest.exists():
        raise FileExistsError("result_exists")
    path, digest = snapshot(root)
    with closing(read_snapshot(path)) as src:
        old = read_facts(src, h.vault)
        stored = {
            fid: open_vector_blob(h.vault, "owner-memory:v:" + fid, b)
            for fid, b in src.execute("SELECT id,vector_blob FROM semantic_facts")
        }
        groups = groups_of_origin(src, h)
        contexts = conversations(src, h.s, h.vault)
    cache = load_vectors(root / "embeddings/vectors.enc", h.vault)
    docs = [key(h.vault, embedding_input(p, h)) for p in new]
    vectors = [stored[r["id"]] for r in old] + [cache[k] for k in docs]
    near = matching_pairs(old + [p.item for p in new], vectors)
    selections_by_name, held = selections(new, old, near, h, contexts)
    out = dest.with_name(".pending-" + uuid.uuid4().hex)
    out.mkdir(mode=0o700)
    report = dict(
        snapshot_sha256=digest,
        history=h.stats,
        extraction=trial,
        context=contexts.stats,
        direct=sum(not f["source"].startswith(AUTO) for f in old),
        vector_count=len(docs),
        distinct_documents=len(set(docs)),
        held={n: dict(Counter(reasons.values())) for n, reasons in held.items()},
        variants={},
    )
    for name in VARIANTS:
        item = project(root, out, name, h, old, contexts, groups, selections_by_name[name], cache)
        report["variants"][name] = item
        emit(
            event="built",
            variant=name,
            facts=item["facts"],
            edges=item["entity_edges"],
            turns=item["cited_events"],
            entities=item["distinct_entities"],
        )
    graphs = [v["graph"] for v in report["variants"].values()]
    for g in graphs[1:]:
        if g["index"] != graphs[0]["index"] or any(
            g["edge_kinds"].get(k) != graphs[0]["edge_kinds"].get(k)
            for k in ("next_turn", "conversation_start", "episode_thread", "followup")
        ):
            raise ValueError("original_index_or_paths_changed")
    if digest != snapshot(root)[1]:
        raise ValueError("snapshot_has_changed")
    atomic_file(
        out / "selection.enc",
        h.vault.seal(
            "raw-selection:" + digest,
            dict(
                accepted={n: [p.key for p in ps] for n, ps in selections_by_name.items()}, held=held
            ),
        ),
    )
    atomic_file(out / "metrics.json", json.dumps(report, sort_keys=True, indent=2).encode())
    hashes = []
    for n in VARIANTS:
        with (out / n / "owner.sqlite3").open("rb") as f:
            hashes.append(f"{hashlib.file_digest(f, 'sha256').hexdigest()}  {n}/owner.sqlite3")
    atomic_file(out / "SHA256SUMS", ("\n".join(hashes) + "\n").encode())
    out.rename(dest)


async def main() -> None:
    os.umask(0o077)
    logging.disable(logging.CRITICAL)
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("action", choices=("queue", "build"))
    p.add_argument("--root", type=Path, default=Path("/trial"))
    p.add_argument("--target", default="final")
    p.add_argument("--limit", type=int)
    p.add_argument("--only", type=int, nargs="+")
    args = p.parse_args()
    if args.only and args.action == "build" and args.target == "final":
        raise ValueError("cannot_publish_partial")
    root = args.root.resolve()
    h, digest = open_history(root, Settings())
    rows, stats = await collect(h, root, digest, only=args.only, partial=args.action == "queue")
    if args.action == "queue":
        emit(event="queue", **queue(root, rows, h, args.limit))
    else:
        if not rows:
            raise ValueError("empty_replay")
        build(root, args.target, h, rows, dict(stats, partial=bool(args.only)))


if __name__ == "__main__":
    asyncio.run(main())
