"""Private, ephemeral topic assignments for the inspector. Never write graph links."""

from __future__ import annotations

import math
import re
from collections import Counter, defaultdict
from collections.abc import Iterable
from typing import Any

import numpy as np

from .vault import semantic_blob_to_numpy

SECOND_RATIO = 0.55
_BLOCK_SIZE = 512


def unit(rows):
    return rows / np.maximum(1e-9, np.linalg.norm(rows, axis=1, keepdims=True))


def fit(x, k, seed):
    """Seeded spherical k-means. Citation edges never enter fitting or assignment."""
    rng = np.random.default_rng(seed)
    seeds = [rng.integers(len(x))]
    for _ in range(k - 1):
        distances = np.maximum(0, 1 - (x @ x[seeds].T).max(1))
        distances[seeds] = 0
        if distances.sum() <= 1e-9:
            raise ValueError("too_few_distinct_vectors")
        seeds.append(rng.choice(len(x), p=distances / distances.sum()))
    centers = x[seeds].copy()
    previous = None
    for _ in range(40):
        labels = (x @ centers.T).argmax(1)
        if previous is not None and np.array_equal(labels, previous):
            break
        previous = labels
        centers = unit(np.stack([x[labels == i].sum(0) for i in range(k)]))
    return (x @ centers.T).max(1).sum(), labels, centers


def rank_turns(scores: np.ndarray, pairs: Iterable[tuple[int, int]], ratio: float):
    """One-hop context from verified adjacent turns only. Never propagate a smoothed score."""
    local = scores.copy()
    for a, b in pairs:
        local[a] += 0.3 * scores[b]
        local[b] += 0.3 * scores[a]
    primary, second = (-local).argsort(1)[:, :2].T
    best = local.max(1)
    allow = (best > 0) & (local[np.arange(len(local)), second] >= ratio * best)
    return primary, second, allow


def _train(x: np.ndarray):
    # About ten groups for a few hundred facts. Bound the number of labels,
    # never the number of facts or turns. Duplicated points may yield fewer.
    k = min(10, max(2, round(math.sqrt(len(x) / 3.5))))
    while k >= 2:
        try:
            _, labels, centers = max((fit(x, k, s) for s in range(12)), key=lambda r: r[0])
        except ValueError as err:
            if str(err) != "too_few_distinct_vectors":
                raise
            k -= 1
            continue
        if len(set(labels)) == k:
            return labels, centers
        k -= 1
    return np.zeros(len(x), dtype=int), None


def _votes(sources, membership, *, limit=None):
    weights = Counter()
    for key in sources:
        for rank, group in enumerate(membership.get(key, ())):
            weights[group] += 2 if rank == 0 else 1
    return sorted(weights, key=lambda g: (-weights[g], g))[:limit]


def _event_scores(events, rows, centers, fact_mean):
    """Center across the whole window while bounding temporary dense matrices."""

    def blocks():
        for start in range(0, len(events), _BLOCK_SIZE):
            yield start, rows(events[start : start + _BLOCK_SIZE])

    # Identical rows (including a singleton) have no variation of their own.
    # In this case the fact mean still gives a usable projection.
    mean = np.zeros_like(fact_mean)
    for _, block in blocks():
        mean += block.sum(axis=0)
    mean /= len(events)
    scores = np.empty((len(events), len(centers)))
    varies = False
    for start, block in blocks():
        block -= mean
        varies = varies or bool(np.any(np.abs(block) > 1e-9))
        scores[start : start + len(block)] = unit(block) @ centers.T
    if not varies:
        scores[:] = unit(rows(events[:1]) - fact_mean) @ centers.T
    return scores


def _named_references(nodes, membership):
    """Use whole project tokens, never substring guesses or matches against group chats."""
    names = defaultdict(set)
    for key, node in nodes.items():
        if node["kind"] != "fact" or not node["is_active"] or key not in membership:
            continue
        for term in node["entities"]:
            term = str(term).strip().casefold()
            if re.fullmatch(r"[a-z][a-z0-9._-]{3,35}", term):
                names[term].add(key)
    # A repeated, topic-specific name is useful. A hub shared across much of
    # the map should not drag unrelated notes into its largest topic.
    specific = {}
    for name, keys in names.items():
        counts = Counter(membership[key][0] for key in keys)
        if len(keys) >= 2 and max(counts.values()) >= 0.7 * len(keys):
            specific[name] = keys
    return specific


def _project_links(nodes, edges, membership):
    """Attach non-vector nodes to their own references. Nothing here changes the fitted model."""
    sources = defaultdict(list)
    for edge in edges:
        a, b = edge["source"], edge["target"]
        if edge["kind"] == "has_entity":
            sources[b].append(a)
        elif edge["kind"] == "tag_affinity":
            sources[a].append(b)
        elif edge["kind"] == "evidence":
            if nodes[a]["kind"] == "episode":
                sources[a].append(b)
            else:
                sources[b].append(a)
    conversations = defaultdict(list)
    for key, node in nodes.items():
        if node["zone"] != 2:
            continue
        if node["kind"] in {"entity", "event"} and key not in membership:
            groups = _votes(
                sources.get(key, ()), membership, limit=2 if node["kind"] == "event" else None
            )
            if groups:
                membership[key] = groups
        if node["kind"] == "event" and (cid := node["meta"].get("conversation_key")):
            # Saved variants are independent evidence, not additional turns.
            if "reply_to" not in node["meta"]:
                conversations[f"conversation:{cid}"].append(key)
    names = _named_references(nodes, membership)
    for key, node in nodes.items():
        if node["zone"] != 2 or node["kind"] not in {"conversation", "episode", "notebook", "note"}:
            continue
        groups = _votes(conversations.get(key, sources.get(key, ())), membership, limit=2)
        if not groups and node["kind"] in {"notebook", "note"}:
            text = (node["label"] + " " + node["text"]).casefold()
            words = set(re.findall(r"(?<![a-z0-9_])[a-z][a-z0-9]*(?:[._-][a-z0-9]+)*", text))
            matches = {fid for w in words for fid in names.get(w, ())}
            groups = _votes(matches, membership, limit=1)
        if groups:
            membership[key] = groups


def build_topic_map(
    nodes: dict[str, dict[str, Any]],
    edges: list[dict[str, Any]],
    vectors: dict[str, bytes],
) -> dict[str, Any]:
    """Use only the owner data in this graph window. Never serialize vectors or per-turn text."""
    membership: dict[str, list[int]] = {}
    output = {
        "version": 1,
        "group_count": 0,
        "secondary_ratio": SECOND_RATIO,
        "by_node": membership,
    }
    valid = {}
    dims = Counter()
    for key in sorted(vectors):
        node = nodes.get(key)
        if not node or node["zone"] != 2 or node["kind"] not in ("fact", "event"):
            continue
        v = semantic_blob_to_numpy(vectors[key])
        if v is None or not np.any(v):
            continue
        valid[key] = v
        if node["kind"] == "fact" and node["is_active"]:
            dims[len(v)] += 1
    if not dims:
        return output
    dim = dims.most_common(1)[0][0]
    facts, old, events = [], [], []
    for key, v in valid.items():
        if len(v) != dim:
            continue
        n = nodes[key]
        if n["kind"] == "event":
            events.append(key)
        elif n["is_active"]:
            facts.append(key)
        else:
            old.append(key)

    def rows(ids):
        return unit(np.stack([valid[key] for key in ids]).astype("float64"))

    x = rows(facts)
    mean = x.mean(0, keepdims=True)
    labels, centers = _train(unit(x - mean))
    output["group_count"] = 1 if centers is None else len(centers)
    for key, group in zip(facts, labels, strict=True):
        membership[key] = [int(group)]
    if centers is not None and old:
        scores = unit(rows(old) - mean) @ centers.T
        for key, row in zip(old, scores, strict=True):
            if row.max() > 0:
                membership[key] = [int(row.argmax())]
    if centers is not None and events:
        scores = _event_scores(events, rows, centers, mean)
        index = {key: i for i, key in enumerate(events)}
        pairs = (
            (index[edge["source"]], index[edge["target"]])
            for edge in edges
            if edge["kind"] == "next_turn" and edge["source"] in index and edge["target"] in index
        )
        first, second, both = rank_turns(scores, pairs, SECOND_RATIO)
        for i, key in enumerate(events):
            if scores[i].max() > 0:
                membership[key] = [int(first[i])]
                if both[i]:
                    membership[key].append(int(second[i]))
    _project_links(nodes, edges, membership)
    return output
