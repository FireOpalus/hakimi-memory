"""Evaluate private topic placement on an encrypted backup. Only aggregates leave the process."""

from __future__ import annotations

import argparse
import io
import json
import tarfile
import tempfile
from collections import Counter, defaultdict
from contextlib import closing
from pathlib import Path

import numpy as np

from hakimi_memory.config import Settings
from hakimi_memory.storage.conversations import TURN_QUERY, Conversation, Turn
from hakimi_memory.storage.owner_store import OwnerStore
from hakimi_memory.topic_layout import fit, rank_turns, unit
from hakimi_memory.vault import Vault, semantic_blob_to_numpy


def centered(rows):
    vectors = [semantic_blob_to_numpy(blob) for _, blob in rows]
    if any(v is None for v in vectors) or len({v.shape for v in vectors}) != 1:
        raise ValueError("need_complete_compatible_semantic_vectors")
    x = np.stack(vectors).astype("float64")
    if not np.isfinite(x).all():
        raise ValueError("non_finite_vectors")
    x = unit(x)
    return unit(x - x.mean(0, keepdims=True))


def analyze(owner, k: int, ratio: float, *, at=None):
    facts, entities, _ = owner.load_fact_graph_snapshot(ts=at)
    current = sorted(fid for fid, (f, _, _) in facts.items() if f["is_active"])
    events = sorted(owner.load_all_event_vectors(), key=lambda row: row[0]["id"])
    if not 2 <= k <= min(len(current), 128) or not 0 <= ratio <= 1:
        raise ValueError("invalid_topic_parameters")
    fact_vectors = centered([facts[fid][:2] for fid in current])
    event_vectors = centered(events)
    by_id = {ev["id"]: i for i, (ev, _) in enumerate(events)}
    groups = defaultdict(list)
    with closing(owner._connect(readonly=True)) as db:
        for row in db.execute(TURN_QUERY):
            turn = Turn.from_row(owner, row)
            if turn.key:
                groups[turn.key].append(turn)
    sessions = [Conversation.build(owner, rows) for rows in groups.values()]
    _, label, centers = max((fit(fact_vectors, k, s) for s in range(12)), key=lambda r: r[0])
    sizes = np.bincount(label, minlength=k)
    scores = event_vectors @ centers.T
    whole = scores.copy()
    pairs = []
    for session in sessions:
        seq = [by_id[t.id] for t in session.turns]
        whole[seq] = scores[seq].mean(0)
        for i, linked in enumerate(session.linked):
            if linked:
                pairs.append((seq[i - 1], seq[i]))
    primary, second, allow = rank_turns(scores, pairs, ratio)

    # Evaluate after placement. Every citation has one vote, including multiple
    # facts citing the same event. Treat unassigned or earlier replies singly.
    links = [
        (i, by_id[eid])
        for i, fid in enumerate(current)
        for eid in facts[fid][0]["evidence_event_ids"]
        if eid in by_id
    ]
    if not links:
        raise ValueError("no_citations")
    a, b = np.array(links).T
    valid = set(current)
    linked_entities = [ids & valid for ids in entities.values() if not ids.isdisjoint(valid)]
    report = {
        "facts": len(current),
        "events": len(events),
        "sessions": len(sessions),
        "sizes": sizes.tolist(),
        "entities": len(linked_entities),
        "single_fact_entities": sum(len(ids) == 1 for ids in linked_entities),
        "citations": len(links),
        "missing_citations": sum(len(facts[f][0]["evidence_event_ids"]) for f in current)
        - len(links),
        "cited_events": len(set(b)),
        "facts_with_citations": len(set(a)),
        "second_ratio": ratio,
        "modes": {},
    }
    no = np.zeros(len(events), dtype=bool)
    for name, first, extra in [
        ("session", whole.argmax(1), no),
        ("local", primary, no),
        ("adaptive", primary, allow),
        ("two", primary, ~no),
    ]:
        hit = (label[a] == first[b]) | (extra[b] & (label[a] == second[b]))
        volume = sizes[first[b]] + extra[b] * sizes[second[b]]
        cross = Counter(
            (int(label[i]), int(first[j])) for (i, j), ok in zip(links, hit, strict=True) if not ok
        )
        report["modes"][name] = {
            "same": int(hit.sum()),
            "average_facts": round(float(volume.mean()), 1),
            "two_topic_events": int(extra.sum()),
            "cross": [[src, dst, n] for (src, dst), n in sorted(cross.items())],
        }
    return report


def from_backup(archive: Path, s: Settings, k: int, ratio: float, at: float | None):
    vault = Vault(s.effective_encryption_key)
    raw = vault.decrypt_bytes(archive.read_bytes())
    with tempfile.TemporaryDirectory() as temp:
        offline = s.model_copy(
            update={
                "memory_data_dir": Path(temp),
                "vertex_enabled": False,
                "background_workers_enabled": False,
                "gdrive_enabled": False,
            }
        )
        with tarfile.open(fileobj=io.BytesIO(raw), mode="r:gz") as tar:
            files = [m for m in tar if m.name == "owner.sqlite3" and m.isfile()]
            if len(files) != 1:
                raise ValueError("owner_snapshot_required")
            offline.owner_db_path.write_bytes(tar.extractfile(files[0]).read())
        return analyze(OwnerStore(offline, vault), k, ratio, at=at)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("snapshot", type=Path)
    parser.add_argument("--topics", type=int, default=10)
    parser.add_argument("--ratio", type=float, default=0.55)
    parser.add_argument("--at", type=float, help="Unix time for active-fact validity")
    args = parser.parse_args()
    print(json.dumps(from_backup(args.snapshot, Settings(), args.topics, args.ratio, args.at)))
