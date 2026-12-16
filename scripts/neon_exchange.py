"""Encrypted handoff for the offline history trial and a stateless Vertex worker."""

from __future__ import annotations

import json
import os
import uuid
from pathlib import Path
from typing import Any

from hakimi_memory.auth import contains_secret
from hakimi_memory.vault import Vault

JSON = dict[str, Any]
MODEL, LEVEL = "gemini-4-neon", "XHIGH"
ROUTE = "vertex:global:" + MODEL + ":" + LEVEL + ":v1"
STAGES = ("replay", "final-facts", "final-answers")


def task(stage: str, batch: int, part: int, system: str, prompt: str, schema: JSON) -> JSON:
    if stage not in STAGES or not (0 <= batch <= 99999 and 0 <= part <= 999):
        raise ValueError("invalid_vertex_job")
    return dict(stage=stage, batch=batch, part=part, system=system, prompt=prompt, schema=schema)


def filename(item: JSON) -> str:
    return f"{item['batch']:05d}.{item['part']:03d}.enc"


def seal_once(path: Path, blob: bytes) -> None:
    """Publish only a complete cipher. A competing writer can never replace a result."""
    if not path.parent.is_dir() or path.parent.is_symlink():
        raise ValueError("unsafe_handoff")
    tmp = path.with_name(".writing-" + uuid.uuid4().hex)
    try:
        with tmp.open("xb") as stream:
            os.fchmod(stream.fileno(), 0o640)
            stream.write(blob)
            stream.flush()
            os.fsync(stream.fileno())
        os.link(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def write_tasks(
    root: Path, vault: Vault, digest: str, stage: str, items: list[JSON], secrets: list[str]
) -> None:
    folder = root / "vertex" / stage
    if stage not in STAGES or (root / "vertex").is_symlink() or folder.is_symlink():
        raise ValueError("unsafe_handoff")
    if not items or len({filename(item) for item in items}) != len(items):
        raise ValueError("empty_or_duplicate_queue")
    if any(
        item["stage"] != stage or contains_secret(json.dumps(item, ensure_ascii=False), secrets)
        for item in items
    ):
        raise ValueError("unsafe_vertex_request")
    path = folder / "requests.enc"
    payload = dict(snapshot=digest, tasks=items)
    ctx = ROUTE + ":queue:" + stage
    if path.exists():
        if path.is_symlink() or vault.open(ctx, path.read_bytes()) != payload:
            raise ValueError("changed_vertex_queue")
    else:
        seal_once(path, vault.seal(ctx, payload))


def read_reply(folder: Path, vault: Vault, digest: str, item: JSON) -> JSON | None:
    path = folder / filename(item)
    if path.is_symlink() or folder.is_symlink():
        raise ValueError("unsafe_vertex_checkpoint")
    if not path.exists():
        return None
    data = vault.open(vault.digest(ROUTE, digest, item), path.read_bytes())
    if data["model"] != MODEL or data["level"] != LEVEL or data["backend"] != "vertex":
        raise ValueError("unexpected_vertex_backend")
    return data["result"]


def save_reply(
    folder: Path, vault: Vault, digest: str, item: JSON, result: JSON, usage: JSON
) -> None:
    data = dict(backend="vertex", model=MODEL, level=LEVEL, result=result, usage=usage)
    seal_once(folder / filename(item), vault.seal(vault.digest(ROUTE, digest, item), data))
