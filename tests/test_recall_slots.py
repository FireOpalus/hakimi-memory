"""Mixed recall must match the offline slot experiment using one filtered query."""

from __future__ import annotations

from itertools import permutations

import pytest
from pydantic import ValidationError

from hakimi_memory.config import Settings
from hakimi_memory.retrieval import HybridRetriever, _reserve_events
from hakimi_memory.storage.owner_store import OwnerStore
from hakimi_memory.vault import Vault, pack_semantic_vector
from scripts.compare_raw_history import variant_config
from scripts.probe_raw_slots import merge

NOW = 1_801_100_000.0


def vector(similarity: float, axis: int) -> bytes:
    row = [0.0] * 64
    row[0] = similarity
    row[axis] = (1.0 - similarity**2) ** 0.5
    return pack_semantic_vector(row)


class QueryEmbedder:
    def __init__(self, *, fails=False):
        self.calls = 0
        self.fails = fails

    async def embed_one(self, query, *, task_type):
        assert query and task_type == "RETRIEVAL_QUERY"
        self.calls += 1
        if self.fails:
            raise RuntimeError("no vector")
        return vector(1.0, 1)


@pytest.fixture
def search(tmp_path):
    v = Vault.generate_key()
    s = Settings(
        memory_data_dir=tmp_path,
        memory_encryption_key=v,
        embedding_dim=64,
        background_workers_enabled=False,
        sqlite_durable=False,
        recall_event_slots=2,
    )
    owner = OwnerStore(s, Vault(v), clock=lambda: NOW)
    owner.initialize()
    for i in range(8):
        owner.record_fact(
            source="antigravity_mac",
            topic="AsterLab",
            text=f"AsterLab experiment {i}",
            tags=["plant"],
            fact_id=f"item_{i}",
            embedding=vector(0.95 - i * 0.01, i + 2),
            now=NOW - 50 - i,
        )
    for n, (src, age, tag) in enumerate(
        (
            ("hermes", 80, "off"),
            ("antigravity_mac", 250, "other"),
            ("antigravity_mac", 100, "plant"),
            ("antigravity_mac", 110, "plant"),
            ("antigravity_mac", -10, "future"),
        )
    ):
        owner.ingest_event(
            source_client=src,
            event_id=f"item_{n}",
            conversation_id="original",
            dedupe_key=f"ingest_{n}",
            user_text=f"measure petal length {n}",
            assistant_text="ok",
            tag=tag,
            timestamp_utc=NOW - age,
            embedding=vector(0.68 - 0.04 * n, n + 24),
        )
    return HybridRetriever(s, owner, embedder=QueryEmbedder())


def identify(items):
    return [(r["layer"], r["id"]) for r in items]


def test_event_slot_bounds():
    assert Settings(_env_file=None, recall_event_slots=0).recall_event_slots == 0
    for n in (-1, 3):
        with pytest.raises(ValidationError):
            Settings(recall_event_slots=n)


def test_frozen_trial_does_not_inherit_production_slots(tmp_path, settings):
    settings.recall_event_slots = 1
    assert variant_config(settings, tmp_path).recall_event_slots == 0
    assert variant_config(settings, tmp_path).episodes_enabled
    assert settings.recall_event_slots == 1


def test_reservation_matches_trial_for_partial_overlap_and_id_collisions():
    keys = ["events:x", "events:y", "facts:x", "facts:y", "episodes:x", "notes:z"]

    def rows(order):
        return [dict(zip(("layer", "id"), k.split(":"), strict=True)) for k in order]

    def entries(order):
        return [(key, 1.0 - i / 10, 0, {}) for i, key in enumerate(order)]

    for order in permutations(keys, 5):
        for reserve in (1, 2):
            expected = merge(rows(order), rows(keys[:2]), reserve)
            hits = _reserve_events(entries(order), entries(keys[:reserve]), limit=5)
            assert [tuple(hit[0].split(":")) for hit in hits] == identify(expected)
            assert hits[0] == entries(order)[0]
            assert [hit[1] for hit in hits] == sorted((hit[1] for hit in hits), reverse=True)


@pytest.mark.parametrize("slots", [0, 1, 2])
async def test_shared_channels_match_mixed_and_raw_oracle(search, slots):
    kw = {"limit": 5, "now": NOW}
    query = "AsterLab"
    search.s.recall_event_slots = 0
    mixed = (await search.recall(query, **kw))["items"]
    raw = (await search.recall(query, layers=["events"], **kw))["items"]
    assert len(mixed) == 5 and all(r["layer"] == "facts" for r in mixed)
    assert len(raw) == 4
    expected = merge(mixed, raw, slots)
    search.s.recall_event_slots = slots
    hits = (await search.recall(query, **kw))["items"]
    assert identify(hits) == identify(expected)
    assert len(set(identify(hits))) == 5
    assert search.embedder.calls == 3
    debug = await search.debug_search(query, **kw)
    assert identify(debug["results"]) == identify(hits)
    assert search.embedder.calls == 4
    assert debug["query_analysis"]["candidate_counts"]["events_added_by_reservation"] == slots
    assert (
        sum(bool(i["score_breakdown"].get("event_reservation")) for i in debug["results"]) == slots
    )
    for r in hits:
        assert r["id"] != "item_4" or r["layer"] != "events"
    if slots:
        assert hits[-1]["layer"] == "events"
    # Supplying the existing vector cannot incur a second query embedding.
    extended = await search.recall(query, limit=8, now=NOW, query_vector=vector(1.0, 1))
    assert len(extended["items"]) == 8
    assert set(identify(raw[:slots])) <= set(identify(extended["items"]))
    assert search.embedder.calls == 4


async def test_slots_honor_current_time_source_and_debug_filters(search):
    req = dict(source_clients=["antigravity_mac"], time_start=NOW - 105, time_end=NOW, now=NOW)
    rows = (await search.recall("AsterLab", limit=5, **req))["items"]
    assert [r["id"] for r in rows if r["layer"] == "events"] == ["item_2"]
    assert len(rows) == 5
    result = await search.debug_search(
        "AsterLab", top_k=5, source_filter="antigravity_mac", tag_filter="plant", now=NOW, as_of=NOW
    )
    assert [r["id"] for r in result["results"] if r["layer"] == "events"] == ["item_2", "item_3"]
    result = await search.debug_search("AsterLab", top_k=5, as_of=NOW - 120, now=NOW)
    assert {r["id"] for r in result["results"] if r["layer"] == "events"} == {"item_1"}


async def test_no_raw_padding_or_duplicate_request_when_embedding_fails(search):
    search.embedder = QueryEmbedder(fails=True)
    rows = (await search.recall("AsterLab", limit=5, now=NOW))["items"]
    assert [r["layer"] for r in rows] == ["facts"] * 5
    assert search.embedder.calls == 1
    assert (await search.recall("nonexistentzz", limit=5, now=NOW))["items"] == []
    assert search.embedder.calls == 2


async def test_short_single_layer_and_browse_are_unchanged(search):
    for query, kw in [
        ("AsterLab", dict(limit=1)),
        ("AsterLab", dict(limit=4)),
        ("AsterLab", dict(layers=["facts"])),
        ("AsterLab", dict(layers=["events"])),
        ("", dict(limit=5)),
        ("AsterLab", dict(layers=["facts", "notes"])),
    ]:
        search.s.recall_event_slots = 0
        before = (await search.recall(query, now=NOW, **kw))["items"]
        search.s.recall_event_slots = 2
        assert (await search.recall(query, now=NOW, **kw))["items"] == before


def test_lower_scoring_raw_hit_cannot_force_out_a_pure_graph_neighbor():
    direct = [(f"facts:{i}", 0.95 - i / 100, 0, {}) for i in range(3)]
    hop = ("facts:linked", 0.77, 1, {})
    first = ("events:one", 0.79, 0, {})
    weak = ("events:two", 0.41, 0, {})
    pool = direct + [first, hop]
    assert _reserve_events(pool, [first, weak], limit=5) == pool
    assert _reserve_events(pool, [weak], limit=5) == pool
    strong = ("events:exact", 0.82, 0, {})
    better = _reserve_events(pool, [strong], limit=5)
    assert better[-1][0] == "events:exact"
    assert better[-1][1] == first[1]
    assert better[-1][3]["event_only_score"] == 0.82


async def test_events_use_their_own_parent_vector_window(search):
    # Here no eligible event is in the mixed top 120. The two views must still
    # share a single semantic query, including with an empty text and a prebuilt vector.
    owner = search.owner
    for i in range(123):
        owner.record_fact(
            source="antigravity_mac",
            topic="background",
            text=f"row {i}",
            fact_id=f"bulk_{i}",
            embedding=vector(0.84, i % 32 + 1),
            now=NOW - 5 - i,
        )
    kw = dict(now=NOW, query_vector=vector(1, 1), limit=5)
    expected = (await search.recall("", layers=["events"], **kw))["items"]
    mixed = (await search.recall("", **kw))["items"]
    assert identify(mixed[-2:]) == identify(expected[:2])
    assert search.embedder.calls == 0


def test_lexical_rank_credit_fades_smoothly_at_the_shared_boundary():
    from hakimi_memory.retrieval import CHANNEL_LIMIT, _fts_rrf

    values = [_fts_rrf(rank) for rank in range(CHANNEL_LIMIT + 1)]
    assert values[0] == 1 / 60
    assert values[-1] == _fts_rrf(CHANNEL_LIMIT + 1) == 0
    assert all(a > b for a, b in zip(values[:-1], values[1:], strict=True))
    assert 2.7 * values[-2] < 0.0001
