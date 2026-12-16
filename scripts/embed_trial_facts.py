"""Create an encrypted work queue and embed only the new, sanitized fact descriptions."""

from __future__ import annotations

import argparse
import asyncio
import logging
import math
import os
import sys
from pathlib import Path

from hakimi_memory.auth import clean_text, contains_secret
from hakimi_memory.config import Settings
from hakimi_memory.entities import embedding_labels
from hakimi_memory.pipeline.embedder import EmbeddingService
from hakimi_memory.vault import (
    Vault,
    seal_vector_blob,
    try_open_vector_blob,
    unpack_semantic_vector,
)

MODEL = "gemini-embedding-001"
DIM = 768
TASK = "RETRIEVAL_DOCUMENT"
QUERY = "RETRIEVAL_QUERY"
CONTEXT = "owner-entity-trial:requests:v1"
QUERY_CONTEXT = CONTEXT + ":queries"


def document(item: dict) -> str:
    labels = embedding_labels(item["entities"], item["entity_origins"])
    return " ".join(
        p for p in (item["topic"], item["text"], " ".join(item["tags"]), " ".join(labels)) if p
    ).strip()


def key(v: Vault, doc: str, task: str = TASK) -> str:
    return v.digest(CONTEXT, MODEL, DIM, task, doc)


def valid(blob: bytes | None) -> bool:
    packed = unpack_semantic_vector(blob)
    if not packed or packed[0] != "semantic":
        return False
    values = packed[1]
    return len(values) == DIM and all(map(math.isfinite, values)) and any(values)


def load_vectors(path: Path, v: Vault) -> dict[str, bytes]:
    vectors = {}
    if path.is_file():
        with path.open("rb") as f:
            for line in f:
                k, encrypted = line.strip().split(b" ", 1)
                label = k.decode("ascii")
                value = try_open_vector_blob(v, CONTEXT + ":" + label, encrypted)
                if not valid(value):
                    raise ValueError("corrupt_vector")
                vectors[label] = value
    return vectors


async def embed_queue(s: Settings, v: Vault, task: str = TASK) -> None:
    # In this role there is no database or conversation mount, only an encrypted stdin.
    if not s.vertex_enabled or s.embedding_model != MODEL or s.embedding_dim != DIM:
        raise ValueError("unexpected_model_config")
    if s.gemini_api_key.get_secret_value() or s.background_workers_enabled:
        raise ValueError("unexpected_fallback_or_background_workers")
    if task not in (QUERY, TASK):
        raise ValueError("unsupported_trial_task")
    jobs = v.open(QUERY_CONTEXT if task == QUERY else CONTEXT, sys.stdin.buffer.read())
    client = EmbeddingService(s, timeout=45)
    sem = asyncio.Semaphore(3)
    secrets = s.configured_secrets()

    async def one(k: str, doc: str) -> bool:
        if key(v, doc, task) != k or len(doc) > 2000 or contains_secret(clean_text(doc), secrets):
            raise ValueError("unexpected_trial_input")
        async with sem:
            for i in range(3):
                try:
                    vector = await client.embed_strict(doc, task_type=task)
                    if not valid(vector):
                        raise ValueError("invalid_vector")
                    encrypted = seal_vector_blob(v, CONTEXT + ":" + k, vector)
                    sys.stdout.buffer.write(k.encode() + b" " + encrypted + b"\n")
                    sys.stdout.buffer.flush()
                    return True
                except Exception as exc:
                    print("embedding_attempt", i + 1, type(exc).__name__, file=sys.stderr)
                    if i < 2:
                        await asyncio.sleep(4 * (2**i))
        return False

    try:
        for start in range(0, len(jobs), 12):
            part = list(jobs.items())[start : start + 12]
            ok = await asyncio.gather(*(one(k, d) for k, d in part))
            if not all(ok):
                raise RuntimeError("retry_remaining_from_encrypted_cache")
    finally:
        await client.close()


async def prepare(root: Path, s: Settings, v: Vault, limit: int | None) -> None:
    from contextlib import closing

    from scripts.assess_entity_rebuild import collect
    from scripts.rebuild_owner_entities import (
        Checkpoints,
        atomic_file,
        batches,
        read_snapshot,
        snapshot,
    )

    path, digest = snapshot(root)
    with closing(read_snapshot(path)) as conn:
        groups = batches(conn, v, s)
    rows, _ = await collect(groups, Checkpoints(root, digest, v), s, partial=True)
    cached = load_vectors(root / "vectors.enc", v)
    docs = {key(v, doc): doc for item in rows if (doc := document(item.item))}
    jobs = {k: d for k, d in docs.items() if k not in cached}
    selection = dict(list(jobs.items())[:limit])
    atomic_file(root / "requests.enc", v.seal(CONTEXT, selection))
    print(
        {
            "facts": len(rows),
            "distinct": len(docs),
            "cached": len(cached),
            "pending": len(jobs),
            "selected": len(selection),
        }
    )


def main() -> None:
    os.umask(0o077)
    logging.disable(logging.CRITICAL)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--embed", action="store_true")
    parser.add_argument("--queries", action="store_true", help="Accept an encrypted query queue")
    parser.add_argument("--root", type=Path, default=Path("/trial"))
    parser.add_argument("--limit", type=int)
    args = parser.parse_args()
    settings = Settings()
    vault = Vault(settings.effective_encryption_key)
    if args.embed:
        asyncio.run(embed_queue(settings, vault, QUERY if args.queries else TASK))
    else:
        if args.queries:
            parser.error("--queries requires --embed")
        asyncio.run(prepare(args.root, settings, vault, args.limit))


if __name__ == "__main__":
    main()
