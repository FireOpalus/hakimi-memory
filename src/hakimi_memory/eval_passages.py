"""Read-only AGY passage experiment. Only the built-in synthetic fixture may call Vertex."""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import re
import sqlite3
import time
from collections import Counter
from collections.abc import Iterator, Sequence
from contextlib import closing, contextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

from .config import Settings
from .passages import AGY_SOURCES, PASSAGE_BYTES, PassageIndex, event_body, split_passages
from .pipeline.embedder import EmbeddingService
from .retrieval import HybridRetriever
from .storage.owner_events import _format_verbatim
from .storage.owner_store import OwnerStore, sample_head_tail_text
from .storage.sqlite_util import open_sqlite
from .vault import Vault, is_semantic_blob


@contextmanager
def trial_owner(settings: Settings, source: Path | None) -> Iterator[OwnerStore]:
    """Only the encrypted backup is opened by OwnerStore, which may migrate on initialization."""
    with TemporaryDirectory(prefix="agy-passages-") as directory:
        trial = settings.model_copy(update={"memory_data_dir": Path(directory)})
        if source is not None:
            with closing(open_sqlite(source, readonly=True)) as original:
                original.execute("PRAGMA query_only=ON")
                with closing(sqlite3.connect(trial.owner_db_path)) as copy:
                    original.backup(copy)
            vault = Vault(settings.effective_encryption_key)
        else:
            vault = Vault(Vault.generate_key())
        owner = OwnerStore(trial, vault)
        owner.initialize()
        yield owner


@dataclass(frozen=True)
class Probe:
    targets: frozenset[str]
    query: str
    evidence: str | None
    vector: bytes | None = None
    occurrences: int | None = None


_TERM = re.compile(r"[\u3400-\u9fff]{4,}|\b[A-Za-z][A-Za-z0-9_]{5,48}\b")


def _phrase(text: str) -> str:
    """Take a phrase nearest the midpoint, without looking at search results or uniqueness."""
    match = min(
        _TERM.finditer(text), key=lambda m: abs(m.start() + m.end() - len(text)), default=None
    )
    if match is None:
        return ""
    word = match.group()
    if word.isascii():
        return word
    start = max(0, (len(word) - 9) // 2)
    return word[start : start + 9]


def audit(
    events: Sequence[dict[str, Any]], *, limit: int = 0
) -> tuple[dict[str, Any], dict[str, list[Probe]]]:
    """Prove coverage by reconstructing every body. Do not log IDs, excerpts, or queries."""
    counts: Counter[str] = Counter()
    unique: set[bytes] = set()
    bodies = []
    tests: dict[str, list[Probe]] = {"middle": [], "head": [], "tail": []}
    for event in events:
        if event["source_client"] not in AGY_SOURCES:
            continue
        counts["events"] += 1
        dlg = event["dialogue"]
        user, assistant = dlg["user"], dlg["assistant"]
        counts["dialogue_chars"] += len(user) + len(assistant)
        counts["omitted_chars"] += max(0, len(user) - 1500) + max(0, len(assistant) - 1500)
        counts["alternate_transcripts"] += int(
            bool(event.get("verbatim")) and event["verbatim"] != _format_verbatim(user, assistant)
        )
        body = event_body(event)
        bodies.append(body.lower())
        spans = split_passages(body)
        counts["passages"] += len(spans)
        counts["single_passage_events"] += int(len(spans) == 1)
        counts["max_passages_per_event"] = max(counts["max_passages_per_event"], len(spans))
        previous = 0
        parts = []
        for span in spans:
            text = span.extract(body)
            raw = text.encode()
            if (
                not (0 <= span.start <= previous < span.end <= len(body))
                or len(raw) > PASSAGE_BYTES
            ):
                raise ValueError("invalid passage coverage")
            unique.add(hashlib.sha256(raw).digest())
            counts["passage_input_bytes"] += len(raw)
            parts.append(text[previous - span.start :])
            previous = span.end
        if "".join(parts) != body or not all(
            value in body for value in (user, assistant, event.get("verbatim") or "")
        ):
            raise ValueError("lossy reconstruction")
        counts["reconstructed_events"] += 1
        longest = max((user, assistant), key=len)
        if len(longest) <= 1500:
            continue
        counts["long_events"] += 1
        for area, segment in (
            ("middle", longest[1000:-500]),
            ("head", longest[:500]),
            ("tail", longest[-500:]),
        ):
            query = _phrase(segment)
            if query and (not limit or len(tests[area]) < limit):
                tests[area].append(Probe(frozenset([event["id"]]), query, query))
    # Keep ambiguous phrases in the main score. Count parents, not repeats in a single event.
    frequencies = {}
    for area, probes in tests.items():
        for probe in probes:
            phrase = probe.query.lower()
            if phrase not in frequencies:
                frequencies[phrase] = sum(phrase in body for body in bodies)
        tests[area] = [replace(p, occurrences=frequencies[p.query.lower()]) for p in probes]
    return {**counts, "unique_passages": len(unique)}, tests


async def measure(
    retriever: HybridRetriever, probes: Sequence[Probe], *, now: float, fts: bool = True
) -> dict[str, Any]:
    top1 = top5 = visible = any_visible = narrow = narrow_hits = 0
    latencies = []
    for probe in probes:
        result = await retriever.debug_search(
            probe.query,
            top_k=5,
            layers=["events"],
            source_filter=AGY_SOURCES,
            enable_graph=False,
            enable_fts=fts,
            enable_vector=probe.vector is not None,
            query_vector=probe.vector,
            now=now,
        )
        hits = result["results"]
        if len({item["id"] for item in hits}) != len(hits):
            raise ValueError("duplicate parent")
        latencies.append(result["query_analysis"]["timing_ms"]["total"])
        matched = [item for item in hits if item["id"] in probe.targets]
        top1 += int(bool(matched) and matched[0]["rank"] == 1)
        top5 += int(bool(matched))
        if probe.evidence:
            needle = probe.evidence.casefold()
            visible += int(any(needle in item["text"].casefold() for item in matched))
            any_visible += int(any(needle in item["text"].casefold() for item in hits))
        if probe.occurrences is not None and probe.occurrences <= 5:
            narrow += 1
            narrow_hits += int(bool(matched))
    latencies.sort()
    result = {
        "n": len(probes),
        "top1": top1,
        "top5": top5,
        "p50_ms": latencies[len(probes) // 2] if probes else None,
        "p95_ms": latencies[int(len(probes) * 0.95)] if probes else None,
    }
    if probes and probes[0].evidence:
        result.update(visible_top5=visible, any_visible_top5=any_visible)
    if narrow:
        result.update(at_most_five=narrow, at_most_five_top5=narrow_hits)
    return result


async def compare(
    owner: OwnerStore, index: PassageIndex, tests: dict[str, list[Probe]]
) -> dict[str, Any]:
    now = time.time()
    results = {}
    for name, passages in (("current", None), ("trial", index)):
        retriever = HybridRetriever(owner.s, owner, passages=passages)
        start = time.perf_counter()
        stats = retriever.snapshot_stats(now=now)
        row = {
            "snapshot_ms": round((time.perf_counter() - start) * 1000),
            "events": stats["by_layer"]["events"],
            "child_vectors": stats.get("passage_vectors", 0),
        }
        for label, probes in tests.items():
            row[label] = await measure(retriever, probes, now=now, fts=label != "vector_only")
        results[name] = row
        retriever.invalidate()
    return results


# Hand-written paraphrases, never sampled from the private database. Include confusable pairs.
_CASES = (
    ("茶室", "城际列车的自行车托运处在北广场地下一层。", "坐火车从哪儿寄单车？"),
    ("书房", "坐轮渡带宠物要先在东码头领取透气的航空箱。", "带猫过江的笼子去哪里拿？"),
    ("长廊", "夜间天文观测预约点改到了西山顶的白色圆顶小屋。", "看星星到哪登记？"),
    ("院子", "蜜蜂授粉期间暂停温室通风扇，避免昆虫被气流卷走。", "花房里为什么要停风机？"),
    ("客厅", "油画颜料干透之前，画框背板不能密封。", "装裱时何时可以封住背面？"),
    ("前厅", "给幼猫办理寄养手续，要出示兽医签发的接种证明。", "小猫住宠物旅馆要交什么证件？"),
    ("阁楼", "海边灯塔的旧钟每天日落时由值班员手动上弦。", "谁负责给航标上的计时器补动力？"),
    (
        "凉亭",
        "小提琴琴弓的马尾毛受潮后要先自然晾干再放进琴盒。",
        "弓弦乐器的配件淋雨后能直接收吗？",
    ),
    ("大厅", "共享单车还车必须停在图书馆南侧的蓝色标线内。", "租来的两轮车骑完往哪儿放？"),
    ("阳台", "老式相机的底片冲洗完成后用无酸纸袋分卷收藏。", "胶片显影之后用什么包装保管？"),
    (
        "展厅",
        "程序导出透明图层前应关闭白色背景，并保留像素的阿尔法通道。",
        "怎么让图片抠图后底色不见？",
    ),
    (
        "走廊",
        "火车站南口有直达植物园的接驳巴士，每隔四十分钟一班。",
        "下了高铁去看花的专线车多久发一趟？",
    ),
)


def synthetic_events() -> list[dict[str, Any]]:
    intro = "先按月份归类笔记，保留原先的编号。核对完页数以后，我把剩余的空白页也单独列入清单。"
    end = "最后复核目录，完成后把整理好的本子放回桌上。后面还有空白页可以补充。"
    events = []
    for i, (place, detail, _) in enumerate(_CASES):
        answer = (
            "\n".join(f"第{n}项。{intro}" for n in range(26))
            + f"\n\n## 当日补记\n{detail}\n\n"
            + "\n".join(f"第{n}项。{end}" for n in range(27, 47))
        )
        if detail not in answer[1000:-500]:
            raise ValueError("synthetic detail is not hidden")
        events.append(
            {
                "id": f"passage_demo_{i}",
                "source_client": AGY_SOURCES[i % 2],
                "dialogue": {"user": f"整理一下在{place}写的笔记。", "assistant": answer},
            }
        )
    return events


async def synthetic_trial(owner: OwnerStore) -> dict[str, Any]:
    """Use real parent vectors as distractors. Network requests use only fixture strings."""
    events = synthetic_events()
    service = EmbeddingService(owner.s)
    calls = 0

    async def encode(text: str, *, task_type: str = "RETRIEVAL_DOCUMENT") -> bytes:
        nonlocal calls
        calls += 1
        return await service.embed_strict(text, task_type=task_type)

    try:
        index = await PassageIndex.build(
            events,
            model=owner.s.embedding_model,
            dim=owner.s.embedding_dim,
            embed=encode,
            max_inputs=80,
        )
        probes, rows = [], []
        for event, (_, detail, query) in zip(events, _CASES, strict=True):
            user, answer = event["dialogue"]["user"], event["dialogue"]["assistant"]
            parent = f"dialogue {user} {sample_head_tail_text(answer)}"
            rows.append(
                {
                    "event_id": event["id"],
                    "source_client": event["source_client"],
                    "user_text": user,
                    "assistant_text": answer,
                    "tag": "dialogue",
                    "embedding": await encode(parent),
                }
            )
            vector = await encode(query, task_type="RETRIEVAL_QUERY")
            probes.append(Probe(frozenset([event["id"]]), query, detail, vector))
    finally:
        await service.close()
    if not all(r["recorded"] for r in owner.ingest_events(rows)):
        raise ValueError("fixture ID collision")
    results = await compare(owner, index, {"vector_only": probes, "hybrid": probes})
    return {
        "model": owner.s.embedding_model,
        "dim": owner.s.embedding_dim,
        "inputs": calls,
        **results,
    }


async def run(source: Path | None, *, synthetic_vertex: bool, limit: int) -> dict[str, Any]:
    settings = Settings()
    report = {}
    with trial_owner(settings, source) as owner:
        if source is not None:
            events = [
                ev for ev, _ in owner.load_all_event_vectors() if ev["source_client"] in AGY_SOURCES
            ]
            counts, probes = audit(events, limit=limit)
            report["coverage"] = counts
            # Replay cached fact document vectors as proxy queries. This control does not
            # compute new embeddings for private text and cannot measure new child embeddings.
            facts, _, _ = owner.load_fact_graph_snapshot(ts=time.time())
            ids = {ev["id"] for ev in events}
            references = []
            for fact, vector, _ in facts.values():
                targets = frozenset(fact["evidence_event_ids"]) & ids
                if targets and is_semantic_blob(vector):
                    references.append(Probe(targets, fact["text"], None, vector))
            probes["fact_replay"] = references[: limit or None]
            index = PassageIndex(settings.embedding_model, settings.embedding_dim)
            report["real"] = await compare(owner, index, probes)
        if synthetic_vertex:
            report["synthetic_vertex"] = await synthetic_trial(owner)
    return report


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--owner-db", type=Path, help="read-only encrypted source")
    parser.add_argument("--limit", type=int, default=0, help="probes per area (0 = all)")
    parser.add_argument(
        "--synthetic-vertex", action="store_true", help="paid synthetic inputs only"
    )
    args = parser.parse_args()
    if args.limit < 0 or (not args.owner_db and not args.synthetic_vertex):
        parser.error("choose --owner-db or --synthetic-vertex and a non-negative limit")
    report = asyncio.run(
        run(args.owner_db, synthetic_vertex=args.synthetic_vertex, limit=args.limit)
    )
    print(json.dumps(report, sort_keys=True, indent=2))


if __name__ == "__main__":
    main()
