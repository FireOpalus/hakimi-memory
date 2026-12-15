"""Offline, owner-only maintenance for the AGY index. No network unless --backfill is set."""

from __future__ import annotations

import argparse
import asyncio
import json
import sys

from .config import Settings
from .pipeline.embedder import EmbeddingService
from .storage.agy_index import AgyIndex, import_origins
from .storage.owner_store import OwnerStore
from .vault import Vault


async def run(settings: Settings, manifest: list[dict] | None, limit: int) -> dict:
    if not settings.owner_db_path.is_file():
        raise ValueError("existing owner database required")
    owner = OwnerStore(settings, Vault(settings.effective_encryption_key))
    owner.initialize()
    result = {}
    if manifest is not None:
        result["origins"] = import_origins(owner, manifest)
    index = AgyIndex(owner)
    result["before"] = index.refresh().stats()
    if limit > 0 and result["before"]["pending"]:
        embedder = EmbeddingService(settings)
        try:
            while limit and index.view.stats()["pending"]:
                batch = min(limit, 24, index.view.stats()["pending"])
                completed = await index.backfill(embedder, limit=batch)
                limit -= batch
                if completed == 0:
                    break
        finally:
            await embedder.close()
    result["after"] = index.view.stats()
    result["failed_attempts"] = index.failures
    return result


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--origins-stdin", action="store_true", help="import verified AGY positions"
    )
    parser.add_argument("--backfill", type=int, default=0, help="maximum paid Vertex inputs")
    args = parser.parse_args()
    if args.backfill < 0:
        parser.error("negative request limit")
    manifest = json.load(sys.stdin) if args.origins_stdin else None
    result = asyncio.run(run(Settings(), manifest, args.backfill))
    print(json.dumps(result, sort_keys=True))
    if result["failed_attempts"]:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
