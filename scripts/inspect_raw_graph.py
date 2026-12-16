"""Check actual Inspector edges and emit anonymous two-hop neighborhoods for known entities."""

from __future__ import annotations

import argparse
import json
import logging
import os
import tempfile
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any

from hakimi_memory.config import Settings
from hakimi_memory.diagnostics import MemoryDiagnostics
from hakimi_memory.entities import _DEFAULT_NAMES, OWNER_LABEL, _mentioned
from scripts.assess_entity_rebuild import AUTO, LABELS
from scripts.benchmark_raw_history import checked_variant, rank
from scripts.compare_raw_history import VARIANTS, copy_service, target_dir
from scripts.rebuild_owner_entities import atomic_file, emit
from scripts.replay_raw_history import History, open_history

JSON = dict[str, Any]
Mentions = dict[str, tuple[set[str], set[str]]]


def literal_mentions(h: History) -> Mentions:
    """Fix denominators before reading any graph. Exclude inferred owner identity and paths."""
    result = {}
    for name in LABELS:
        if name == OWNER_LABEL:
            continue
        forms = (name, *_DEFAULT_NAMES[name])
        users, either = set(), set()
        for eid, evidence in h.evidence.items():
            if any(_mentioned(form, evidence.user) for form in forms):
                users.add(eid)
                either.add(eid)
            elif any(_mentioned(form, evidence.assistant) for form in forms):
                either.add(eid)
        result[name] = users, either
    return result


def local_graph(data: JSON, h: History, mentions: Mentions | None = None) -> JSON:
    if any(data["truncated"].values()):
        raise ValueError("truncated_graph")
    nodes = {n["id"]: n for n in data["nodes"]}
    if len(nodes) != len(data["nodes"]):
        raise ValueError("duplicate_node")
    keys = {s.casefold(): s for s in LABELS}
    facts = defaultdict(set)
    refs = defaultdict(set)
    for e in data["edges"]:
        a, b = nodes[e["source"]], nodes[e["target"]]
        if e["kind"] == "has_entity":
            if a["kind"] != "fact" or b["kind"] != "entity":
                raise ValueError("bad_entity_edge")
            facts[b["id"]].add(a["id"])
        if e["kind"] == "evidence" and a["kind"] == "fact":
            if b["kind"] != "event":
                raise ValueError("bad_event_edge")
            refs[a["id"]].add(b["raw_id"])
    result = {k: [] for k in LABELS}
    connected = defaultdict(set)
    owner = Counter()
    for key, n in nodes.items():
        if n["kind"] == "fact" and set(n["evidence_event_ids"]) != refs[key]:
            raise ValueError("missing_graph_evidence")
        if n["kind"] != "entity":
            continue
        if set(n["meta"]["fact_ids"]) != {nodes[i]["raw_id"] for i in facts[key]}:
            raise ValueError("missing_graph_entity")
        safe_name = keys.get(n["meta"]["entity_name"].casefold())
        if not safe_name:
            continue

        def kind(fid):
            source = nodes[fid]["source"]
            return 2 if source.startswith("events:raw_") else int(source.startswith(AUTO))

        # Temporary numeric IDs are scoped to a single panel. Evidence from
        # multiple facts is a single star. No event ID or timestamp is emitted.
        mapping = {}
        ordered = sorted(facts[key], key=lambda fid: (kind(fid), rank(fid)))
        for fid in ordered:
            ids = sorted(refs[fid], key=rank)
            connected[safe_name].update(ids)
            links = [mapping.setdefault(i, len(mapping)) for i in ids]
            result[safe_name].append([kind(fid), links])
            if safe_name == OWNER_LABEL:
                if not ids:
                    owner["no_raw_reference"] += 1
                elif any(_mentioned(OWNER_LABEL, h.evidence[eid].user) for eid in ids):
                    owner["user_mention"] += 1
                elif any(_mentioned(OWNER_LABEL, h.evidence[eid].assistant) for eid in ids):
                    owner["assistant_only"] += 1
                else:
                    owner["no_literal_mention"] += 1
    # A path to a named turn need not imply the fact is about that mention.
    # Count a (name, turn) pair only once even if several facts share a source.
    coverage = {}
    for name, (users, either) in (
        mentions if mentions is not None else literal_mentions(h)
    ).items():
        reached = connected[name]
        coverage[name] = dict(
            user=len(users),
            reached_user=len(reached & users),
            either=len(either),
            reached_either=len(reached & either),
        )
    return {"views": result, "owner": dict(owner), "mentions": coverage}


def main() -> None:
    logging.disable(logging.CRITICAL)
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--target", default="final")
    parser.add_argument("--root", type=Path, default=Path("/trial"))
    args = parser.parse_args()
    root = args.root.resolve()
    path = target_dir(root, args.target)
    h, digest = open_history(root, Settings())
    metrics = json.loads((path / "metrics.json").read_text())
    if metrics["snapshot_sha256"] != digest:
        raise ValueError("unexpected_snapshot")
    mentions = literal_mentions(h)
    results = {}
    for name in VARIANTS:
        db = checked_variant(path, name)
        expected = metrics["variants"][name]
        with tempfile.TemporaryDirectory() as work:
            service = copy_service(db, Path(work) / name, h.s)
            service.agy.refresh()
            graph = MemoryDiagnostics(service).build_constellation_graph(compact_events=True)
            if (
                len(graph["nodes"]) != expected["graph"]["nodes"]
                or len(graph["edges"]) != expected["graph"]["edges"]
            ):
                raise ValueError("graph_drift")
            local = local_graph(graph, h, mentions)
            for label, rows in local["views"].items():
                if len(rows) != expected["selected_entities"][label]:
                    raise ValueError("neighborhood_disagreement")
            results[name] = local
            emit(event="graph_ok", variant=name, owner=local["owner"])
            del service, graph
    atomic_file(path / "neighborhoods.json", json.dumps(results, separators=(",", ":")).encode())


if __name__ == "__main__":
    main()
