"""One-way Google Drive readable Markdown exporter & encrypted SQLite VACUUM INTO backup.

HARD SAFETY REDLINE:
- Google Drive `Antigravity_Memory` (Folder ID: `1WctDT2BK3osejwowFcoEuMy6cBD_PhEx`) and local
  `~/Documents/Antigravity/` are STRICTLY FROZEN READ-ONLY.
- This module physically refuses to write to any path or folder ID matching the legacy directory.
- Writes ONLY to NEW destinations: `Antigravity_Memory_Export/` and `Hakimi_Memory_Backup/`.
- Honors outbound proxy (`HAKIMI_MEMORY_PROXY_URL` / `HTTPS_PROXY`) for Google Drive API.
"""

from __future__ import annotations

import asyncio
import hashlib
import html
import io
import json
import logging
import os
import re
import shutil
import sqlite3
import tarfile
import tempfile
import uuid
from collections import defaultdict
from datetime import datetime
from pathlib import Path
from typing import Any

import httpx

from .auth import redact_secrets
from .config import (
    LEGACY_FROZEN_DRIVE_FOLDER_ID,
    LEGACY_FROZEN_DRIVE_FOLDER_NAME,
    Settings,
)
from .storage.owner_store import OwnerStore
from .storage.self_store import SelfStore
from .storage.sqlite_util import check_not_symlink, open_sqlite
from .storage.world_store import WorldStore
from .vault import Vault

log = logging.getLogger("hakimi_memory.exporter")

DRIVE_FILES_API = "https://www.googleapis.com/drive/v3/files"
DRIVE_UPLOAD_API = "https://www.googleapis.com/upload/drive/v3/files"
OAUTH_TOKEN_URL = "https://oauth2.googleapis.com/token"
_BACKUP_MEMBER_RE = re.compile(
    r"^(?:owner\.sqlite3|self\.sqlite3|world\.sqlite3|knowledge\.sqlite3|(?:sessions|workspaces)/[A-Za-z0-9._-]+\.sqlite3)\Z"
)
_FACT_CATEGORY_ORDER: tuple[str, ...] = (
    "preference",
    "decision",
    "milestone",
    "fact",
    "event",
)
_FACT_CATEGORY_LABELS: dict[str, str] = {
    "preference": "偏好设定 (preference)",
    "decision": "关键决策 (decision)",
    "milestone": "里程碑 (milestone)",
    "fact": "客观事实 (fact)",
    "event": "事件记录 (event)",
}


def _format_fact_ts(ts: float, tz: Any) -> str:
    try:
        dt = datetime.fromtimestamp(float(ts), tz)
    except (OverflowError, OSError, TypeError, ValueError):
        dt = datetime.fromtimestamp(0.0, tz)
    return dt.strftime("%Y-%m-%d %H:%M:%S")


def _format_fact_month(ts: float, tz: Any) -> str:
    try:
        dt = datetime.fromtimestamp(float(ts), tz)
    except (OverflowError, OSError, TypeError, ValueError):
        dt = datetime.fromtimestamp(0.0, tz)
    return dt.strftime("%Y-%m")


def assert_not_legacy_target(
    *,
    folder_id: str = "",
    folder_name: str = "",
    local_dir: Path | None = None,
) -> None:
    """Hard safety gate: physically refuse any write targeting frozen legacy Antigravity_Memory."""
    if folder_id.strip() == LEGACY_FROZEN_DRIVE_FOLDER_ID:
        raise PermissionError("legacy_antigravity_memory_frozen:refused_folder_id")
    if folder_name.strip().casefold() == LEGACY_FROZEN_DRIVE_FOLDER_NAME.casefold():
        raise PermissionError("legacy_antigravity_memory_frozen:refused_folder_name")
    if local_dir is not None:
        resolved = local_dir.expanduser().resolve()
        for part in resolved.parts:
            if part == LEGACY_FROZEN_DRIVE_FOLDER_NAME:
                raise PermissionError("legacy_antigravity_memory_frozen:refused_local_path")
        home_antigravity = (Path.home() / "Documents" / "Antigravity").resolve()
        if resolved == home_antigravity or home_antigravity in resolved.parents:
            raise PermissionError("legacy_antigravity_memory_frozen:refused_mac_documents")


class _DriveUploader:
    """Minimal Drive API v3 one-way uploader honoring SOCKS5/HTTP proxy."""

    def __init__(self, oauth_file: Path, proxy_url: str | None) -> None:
        self.oauth_file = oauth_file
        self.proxy_url = proxy_url

    async def _access_token(self, client: httpx.AsyncClient) -> str:
        raw = json.loads(self.oauth_file.read_text(encoding="utf-8"))
        client_id = str(raw.get("client_id") or "")
        client_secret = str(raw.get("client_secret") or "")
        refresh_token = str(raw.get("refresh_token") or "")
        token_uri = str(raw.get("token_uri") or OAUTH_TOKEN_URL)
        if not (client_id and client_secret and refresh_token):
            raise RuntimeError("incomplete_drive_oauth_credentials")
        resp = await client.post(
            token_uri,
            data={
                "client_id": client_id,
                "client_secret": client_secret,
                "refresh_token": refresh_token,
                "grant_type": "refresh_token",
            },
        )
        resp.raise_for_status()
        tok = str(resp.json().get("access_token") or "")
        if not tok:
            raise RuntimeError("empty_drive_access_token")
        return tok

    @staticmethod
    def _escape_drive_q(value: str) -> str:
        return value.replace("\\", "\\\\").replace("'", "\\'")

    async def _ensure_folder(
        self, client: httpx.AsyncClient, token: str, *, name: str, parent_id: str | None = None
    ) -> str:
        assert_not_legacy_target(folder_id=parent_id or "", folder_name=name)
        safe_name = self._escape_drive_q(name)
        q = (
            f"name='{safe_name}' and mimeType='application/vnd.google-apps.folder' "
            "and trashed=false"
        )
        if parent_id:
            q += f" and '{parent_id}' in parents"
        resp = await client.get(
            DRIVE_FILES_API,
            headers={"Authorization": f"Bearer {token}"},
            params={"q": q, "fields": "files(id,name)", "pageSize": 5},
        )
        resp.raise_for_status()
        files = resp.json().get("files") or []
        if files:
            fid = str(files[0]["id"])
            assert_not_legacy_target(folder_id=fid, folder_name=name)
            return fid
        meta: dict[str, Any] = {"name": name, "mimeType": "application/vnd.google-apps.folder"}
        if parent_id:
            meta["parents"] = [parent_id]
        created = await client.post(
            DRIVE_FILES_API,
            headers={"Authorization": f"Bearer {token}"},
            json=meta,
            params={"fields": "id"},
        )
        created.raise_for_status()
        return str(created.json()["id"])

    async def upload_bytes(
        self,
        client: httpx.AsyncClient,
        token: str,
        *,
        folder_id: str,
        filename: str,
        data: bytes,
        mime_type: str = "application/octet-stream",
    ) -> str:
        assert_not_legacy_target(folder_id=folder_id)
        safe_name = self._escape_drive_q(filename)
        q = f"name='{safe_name}' and '{folder_id}' in parents and trashed=false"
        found = await client.get(
            DRIVE_FILES_API,
            headers={"Authorization": f"Bearer {token}"},
            params={"q": q, "fields": "files(id)", "pageSize": 2},
        )
        found.raise_for_status()
        files = found.json().get("files") or []
        existing_id = str(files[0]["id"]) if files else None
        headers = {"Authorization": f"Bearer {token}"}

        # Use Drive API v3 Resumable Upload for payloads > 4 MiB (multipart cap is 5 MiB)
        if len(data) > 4 * 1024 * 1024:
            return await self._upload_resumable(
                client,
                token,
                folder_id=folder_id,
                filename=filename,
                data=data,
                mime_type=mime_type,
                existing_id=existing_id,
            )

        if existing_id:
            upd = await client.patch(
                f"{DRIVE_UPLOAD_API}/{existing_id}",
                headers={**headers, "Content-Type": mime_type},
                params={"uploadType": "media"},
                content=data,
            )
            upd.raise_for_status()
            return existing_id
        boundary = f"hakimi_mem_{uuid.uuid4().hex}"
        meta_part = json.dumps(
            {"name": filename, "parents": [folder_id]}, ensure_ascii=False
        ).encode("utf-8")
        body = (
            f"--{boundary}\r\nContent-Type: application/json; charset=UTF-8\r\n\r\n".encode()
            + meta_part
            + f"\r\n--{boundary}\r\nContent-Type: {mime_type}\r\n\r\n".encode()
            + data
            + f"\r\n--{boundary}--\r\n".encode()
        )
        crt = await client.post(
            DRIVE_UPLOAD_API,
            headers={**headers, "Content-Type": f"multipart/related; boundary={boundary}"},
            params={"uploadType": "multipart", "fields": "id"},
            content=body,
        )
        crt.raise_for_status()
        return str(crt.json()["id"])

    async def _upload_resumable(
        self,
        client: httpx.AsyncClient,
        token: str,
        *,
        folder_id: str,
        filename: str,
        data: bytes,
        mime_type: str,
        existing_id: str | None = None,
        chunk_size: int = 4 * 1024 * 1024,
    ) -> str:
        assert_not_legacy_target(folder_id=folder_id)
        total = len(data)
        init_headers = {
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json; charset=UTF-8",
            "X-Upload-Content-Type": mime_type,
            "X-Upload-Content-Length": str(total),
        }
        if existing_id:
            init_resp = await client.patch(
                f"{DRIVE_UPLOAD_API}/{existing_id}",
                headers=init_headers,
                params={"uploadType": "resumable", "fields": "id"},
                json={"name": filename},
            )
        else:
            init_resp = await client.post(
                DRIVE_UPLOAD_API,
                headers=init_headers,
                params={"uploadType": "resumable", "fields": "id"},
                json={"name": filename, "parents": [folder_id]},
            )
        init_resp.raise_for_status()
        upload_url = init_resp.headers.get("location") or init_resp.headers.get("Location")
        if not upload_url:
            raise RuntimeError("missing_drive_resumable_location")

        # Chunk size must be a multiple of 256 KiB per Google Drive resumable upload spec
        step = max(256 * 1024, (chunk_size // (256 * 1024)) * (256 * 1024))
        offset = 0
        while offset < total:
            end = min(offset + step, total)
            chunk = data[offset:end]
            put_resp = await client.put(
                upload_url,
                headers={
                    "Content-Length": str(len(chunk)),
                    "Content-Range": f"bytes {offset}-{end - 1}/{total}",
                    "Content-Type": mime_type,
                },
                content=chunk,
            )
            if put_resp.status_code in {200, 201}:
                return str(put_resp.json()["id"])
            if put_resp.status_code != 308:
                put_resp.raise_for_status()
            offset = end
        raise RuntimeError("incomplete_drive_resumable_upload")


class MemoryExporter:
    """One-way readable Markdown exporter and encrypted SQLite VACUUM INTO backup manager."""

    def __init__(
        self,
        settings: Settings,
        vault: Vault,
        owner_store: OwnerStore,
        world_store: WorldStore,
        *,
        self_store: SelfStore | None = None,
    ) -> None:
        self.s = settings
        self.vault = vault
        self.owner = owner_store
        self.world = world_store
        self.self_store = self_store

    def _load_all_facts(self) -> list[dict[str, Any]]:
        facts: list[dict[str, Any]] = []
        seen_ids: set[str] = set()
        offset = 0
        while True:
            page = self.owner.list_facts(include_superseded=True, limit=200, offset=offset)
            batch = page["items"]
            if not batch:
                break
            for item in batch:
                fid = str(item["id"])
                if fid not in seen_ids:
                    seen_ids.add(fid)
                    facts.append(item)
            offset += len(batch)
            if offset >= int(page["total"]):
                break
        return facts

    def _render_fact_files(self, facts: list[dict[str, Any]]) -> dict[str, str]:
        if not facts:
            return {}
        out: dict[str, str] = {}
        tz = self.s.tz
        tz_name = getattr(tz, "key", None) or self.s.memory_timezone or "UTC"
        secrets = self.s.configured_secrets()

        def _clean(val: Any) -> str:
            return redact_secrets(str(val or ""), secrets, neutralize_role_tags=False)

        def _heading_topic(item: dict[str, Any]) -> str:
            return " ".join(_clean(item.get("topic") or "").split()) or str(item["id"])

        active_facts = [f for f in facts if bool(f.get("is_active"))]
        active_lines = [
            "# 长期语义事实 · 当前生效 (Active Semantic Facts)",
            "",
            (
                f"导出时区：`{tz_name}` · 当前生效：{len(active_facts)} 条"
                f"（历史总计：{len(facts)} 条）"
            ),
            "",
        ]
        if not active_facts:
            active_lines.extend(["_当前暂无生效中的语义事实。_", ""])
        else:
            by_cat: dict[str, list[dict[str, Any]]] = defaultdict(list)
            for f in active_facts:
                cat = _clean(f.get("category") or "fact").strip() or "fact"
                by_cat[cat].append(f)
            ordered_cats = [c for c in _FACT_CATEGORY_ORDER if c in by_cat] + sorted(
                c for c in by_cat if c not in _FACT_CATEGORY_ORDER
            )
            for cat in ordered_cats:
                label = _FACT_CATEGORY_LABELS.get(cat, f"自定义分类 ({cat})")
                active_lines.append(f"## {label}")
                active_lines.append("")
                cat_items = sorted(
                    by_cat[cat],
                    key=lambda x: (
                        float(x.get("valid_from", 0.0)),
                        float(x.get("created_at", 0.0)),
                        str(x["id"]),
                    ),
                )
                for f in cat_items:
                    fid = str(f["id"])
                    anchor = html.escape(fid, quote=True)
                    topic = _heading_topic(f)
                    text = _clean(f.get("text") or "").strip()
                    v_from_str = _format_fact_ts(float(f.get("valid_from", 0.0)), tz)
                    v_until = f.get("valid_until")
                    entities = [
                        _clean(e).strip() for e in (f.get("entities") or []) if _clean(e).strip()
                    ]
                    tags = [
                        _clean(t).strip().lstrip("#")
                        for t in (f.get("tags") or [])
                        if _clean(t).strip().lstrip("#")
                    ]
                    heat = int(f.get("heat", 1))
                    ev_ids = [
                        str(eid).strip()
                        for eid in (f.get("evidence_event_ids") or [])
                        if str(eid).strip()
                    ]

                    active_lines.append(f'<a id="{anchor}"></a>')
                    active_lines.append(f"### {topic}")
                    active_lines.append("")
                    if text:
                        active_lines.append(text)
                        active_lines.append("")
                    active_lines.append(f"- ID: `{fid}`")
                    active_lines.append(f"- 生效时间 (valid_from): {v_from_str}")
                    if v_until is not None:
                        active_lines.append(
                            f"- 失效时间 (valid_until): {_format_fact_ts(float(v_until), tz)}"
                        )
                    active_lines.append(f"- 热度 (heat): {heat}")
                    active_lines.append(
                        "- 实体 (entities): " + (", ".join(entities) if entities else "—")
                    )
                    active_lines.append(
                        "- 标签 (tags): " + (" ".join(f"#{t}" for t in tags) if tags else "—")
                    )
                    active_lines.append(
                        "- 证据事件 (evidence_event_ids): "
                        + (", ".join(f"`{eid}`" for eid in ev_ids) if ev_ids else "—")
                    )
                    active_lines.append("")
        out["facts/active_facts.md"] = "\n".join(active_lines).rstrip() + "\n"

        facts_by_month: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for f in facts:
            month = _format_fact_month(float(f.get("valid_from", 0.0)), tz)
            facts_by_month[month].append(f)

        for month, month_facts in sorted(facts_by_month.items()):
            ordered = sorted(
                month_facts,
                key=lambda x: (
                    float(x.get("valid_from", 0.0)),
                    float(x.get("created_at", 0.0)),
                    1 if bool(x.get("is_active")) else 0,
                    str(x["id"]),
                ),
            )
            active_cnt = sum(1 for x in ordered if bool(x.get("is_active")))
            sup_cnt = len(ordered) - active_cnt
            mlines = [
                f"# 长期语义事实 · {month}",
                "",
                (
                    f"导出时区：`{tz_name}` · 本月总计：{len(ordered)} 条"
                    f"（当前生效：{active_cnt} · 历史更替/失效：{sup_cnt}）"
                ),
                "",
            ]
            for f in ordered:
                fid = str(f["id"])
                anchor = html.escape(fid, quote=True)
                is_active = bool(f.get("is_active"))
                sup_by = str(f["superseded_by"]).strip() if f.get("superseded_by") else None
                v_from_str = _format_fact_ts(float(f.get("valid_from", 0.0)), tz)
                v_until = f.get("valid_until")
                v_until_str = _format_fact_ts(float(v_until), tz) if v_until is not None else None
                cat = _clean(f.get("category") or "fact").strip() or "fact"
                topic = _heading_topic(f)
                text = _clean(f.get("text") or "").strip()
                entities = [
                    _clean(e).strip() for e in (f.get("entities") or []) if _clean(e).strip()
                ]
                tags = [
                    _clean(t).strip().lstrip("#")
                    for t in (f.get("tags") or [])
                    if _clean(t).strip().lstrip("#")
                ]
                heat = int(f.get("heat", 1))
                ev_ids = [
                    str(eid).strip()
                    for eid in (f.get("evidence_event_ids") or [])
                    if str(eid).strip()
                ]

                if is_active:
                    badge = "[ACTIVE]"
                    status_desc = "active (当前生效)"
                elif sup_by:
                    badge = "[SUPERSEDED]"
                    status_desc = f"superseded (已更替 -> `{sup_by}`)"
                elif v_until_str:
                    badge = "[SUPERSEDED]"
                    status_desc = f"superseded / expired (已于 {v_until_str} 失效)"
                else:
                    badge = "[INACTIVE]"
                    status_desc = "inactive (未生效)"

                mlines.append(f'<a id="{anchor}"></a>')
                mlines.append(f"## {badge} {topic}")
                mlines.append("")
                if text:
                    mlines.append(text)
                    mlines.append("")
                mlines.append(f"- ID: `{fid}`")
                mlines.append(f"- 状态 (status): {status_desc}")
                mlines.append(f"- 分类 (category): `{cat}`")
                mlines.append(f"- 生效时间 (valid_from): {v_from_str}")
                if v_until_str is not None:
                    mlines.append(f"- 失效时间 (valid_until): {v_until_str}")
                if sup_by is not None:
                    mlines.append(f"- 更替为 (superseded_by): `{sup_by}`")
                mlines.append(f"- 热度 (heat): {heat}")
                mlines.append("- 实体 (entities): " + (", ".join(entities) if entities else "—"))
                mlines.append(
                    "- 标签 (tags): " + (" ".join(f"#{t}" for t in tags) if tags else "—")
                )
                mlines.append(
                    "- 证据事件 (evidence_event_ids): "
                    + (", ".join(f"`{eid}`" for eid in ev_ids) if ev_ids else "—")
                )
                mlines.append("")
            out[f"facts/{month}.md"] = "\n".join(mlines).rstrip() + "\n"
        return out

    def render_export_files(self) -> dict[str, str]:
        """Render one-way Markdown tree (notebook.md, facts/*.md, long_term/*.md, notes/*.md)."""
        files: dict[str, str] = {}
        files["notebook.md"] = self.owner.render_notebook_markdown(include_index=True)

        episodes: list[dict[str, Any]] = []
        offset = 0
        while self.s.episodes_enabled:
            page = self.owner.list_episodes(limit=200, offset=offset)
            batch = page["items"]
            if not batch:
                break
            episodes.extend(batch)
            offset += len(batch)
            if offset >= page["total"]:
                break
        by_month: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for ep in episodes:
            by_month[ep["month"]].append(ep)
        for month, eps in sorted(by_month.items()):
            lines = [f"# 长期记忆 · {month}", ""]
            for ep in sorted(eps, key=lambda x: (x["start_ts"], x["id"])):
                lines.append(f'<a id="{ep["id"]}"></a>')
                lines.append(f"## {ep['period']}")
                lines.append("")
                if ep["tags"]:
                    lines.append("主题：" + " ".join(f"#{t}" for t in ep["tags"]))
                    lines.append("")
                lines.append(f"摘要方式：{ep['mode']}")
                lines.append("")
                if ep["overview"]:
                    lines.append(f"> 总览：{ep['overview']}")
                    lines.append("")
                for b in ep["bullets"]:
                    lines.append(f"- {b}")
                lines.append("")
            files[f"long_term/{month}.md"] = "\n".join(lines).rstrip() + "\n"

        files.update(self._render_fact_files(self._load_all_facts()))

        for doc in self.owner.list_note_docs():
            slug = doc["slug"]
            fname = slug if slug.endswith(".md") else f"{slug}.md"
            files[f"notes/{fname}"] = doc["content"]
        return files

    async def run_markdown_export(self, *, local_dir: Path | None = None) -> dict[str, Any]:
        assert_not_legacy_target(
            folder_id=self.s.gdrive_export_folder_id,
            folder_name=self.s.gdrive_export_folder_name,
            local_dir=local_dir or self.s.local_export_dir,
        )
        rendered = await asyncio.to_thread(self.render_export_files)
        out_dir = (
            local_dir
            or self.s.local_export_dir
            or (self.s.memory_data_dir / "exports" / "Antigravity_Memory_Export")
        )
        assert_not_legacy_target(local_dir=out_dir)

        def _write_local() -> None:
            for rel, content in rendered.items():
                dest = (out_dir / rel).resolve()
                if out_dir.resolve() not in dest.parents:
                    raise PermissionError("export_path_escape")
                dest.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
                dest.write_text(content, encoding="utf-8")

        await asyncio.to_thread(_write_local)

        uploaded = 0
        oauth_path = Path(self.s.gdrive_oauth_file) if self.s.gdrive_oauth_file.strip() else None
        if self.s.gdrive_export_enabled and oauth_path and oauth_path.is_file():
            uploader = _DriveUploader(oauth_path, self.s.effective_proxy_url)
            async with httpx.AsyncClient(
                timeout=30.0, proxy=self.s.effective_proxy_url, trust_env=False
            ) as client:
                token = await uploader._access_token(client)
                root_id = self.s.gdrive_export_folder_id.strip() or await uploader._ensure_folder(
                    client, token, name=self.s.gdrive_export_folder_name
                )
                sub_cache: dict[str, str] = {"": root_id}
                for rel, content in rendered.items():
                    parts = rel.split("/")
                    parent = root_id
                    if len(parts) > 1:
                        sub = parts[0]
                        if sub not in sub_cache:
                            sub_cache[sub] = await uploader._ensure_folder(
                                client, token, name=sub, parent_id=root_id
                            )
                        parent = sub_cache[sub]
                    await uploader.upload_bytes(
                        client,
                        token,
                        folder_id=parent,
                        filename=parts[-1],
                        data=content.encode("utf-8"),
                        mime_type="text/markdown; charset=utf-8",
                    )
                    uploaded += 1
        return {
            "files_rendered": len(rendered),
            "local_dir": str(out_dir),
            "drive_uploaded": uploaded,
        }

    def _vacuum_snapshot_and_encrypt(self, backup_dir: Path) -> tuple[Path, int]:
        assert_not_legacy_target(local_dir=backup_dir)
        backup_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        now = datetime.now(self.s.tz)
        stamp = now.strftime("%Y%m%d_%H%M%S_%f")
        is_weekly = now.weekday() == 6  # Sunday weekly retention bucket

        with tempfile.TemporaryDirectory(prefix="hakimi-vacuum-") as tmp:
            tmp_path = Path(tmp)
            db_count = 0
            sources: list[tuple[Path, str]] = []
            if self.owner.db_path.exists():
                sources.append((self.owner.db_path, "owner.sqlite3"))
            self_db = (
                self.self_store.db_path if self.self_store is not None else self.s.self_db_path
            )
            if self_db.exists() and not self_db.is_symlink():
                check_not_symlink(self_db, root=self.s.memory_data_dir)
                sources.append((self_db, "self.sqlite3"))
            if self.world.db_path.exists():
                sources.append((self.world.db_path, "world.sqlite3"))
            if self.s.knowledge_db_path.exists() and not self.s.knowledge_db_path.is_symlink():
                check_not_symlink(self.s.knowledge_db_path, root=self.s.memory_data_dir)
                sources.append((self.s.knowledge_db_path, "knowledge.sqlite3"))
            if self.s.sessions_dir.exists() or self.s.sessions_dir.is_symlink():
                check_not_symlink(self.s.sessions_dir, root=self.s.memory_data_dir)
                for sp in sorted(self.s.sessions_dir.glob("*.sqlite3")):
                    sources.append((sp, f"sessions/{sp.name}"))
            if self.s.workspaces_dir.exists() or self.s.workspaces_dir.is_symlink():
                check_not_symlink(self.s.workspaces_dir, root=self.s.memory_data_dir)
                for wp in sorted(self.s.workspaces_dir.glob("*.sqlite3")):
                    sources.append((wp, f"workspaces/{wp.name}"))

            for src_path, arcname in sources:
                dst = tmp_path / arcname
                dst.parent.mkdir(parents=True, exist_ok=True)
                conn = open_sqlite(
                    src_path,
                    readonly=True,
                    durable=self.s.sqlite_durable,
                    root=self.s.memory_data_dir,
                )
                try:
                    escaped = str(dst).replace("'", "''")
                    conn.execute(f"VACUUM INTO '{escaped}'")
                finally:
                    conn.close()
                # Verify integrity of each snapshot
                vconn = sqlite3.connect(dst)
                try:
                    check = vconn.execute("PRAGMA integrity_check").fetchone()[0]
                    if check != "ok":
                        raise RuntimeError(f"backup_integrity_failed:{arcname}:{check}")
                finally:
                    vconn.close()
                db_count += 1

            tar_buf = io.BytesIO()
            with tarfile.open(fileobj=tar_buf, mode="w:gz") as tf:
                for _, arcname in sources:
                    tf.add(tmp_path / arcname, arcname=arcname)
            encrypted = self.vault.encrypt_bytes(tar_buf.getvalue())

        prefix = "weekly" if is_weekly else "daily"
        out_file = backup_dir / f"hakimi_memory_{prefix}_{stamp}.tar.gz.vault"
        out_file.write_bytes(encrypted)
        try:
            out_file.chmod(0o600)
        except OSError:
            pass

        # Retention: 7 daily + 4 weekly
        dailies = sorted(backup_dir.glob("hakimi_memory_daily_*.tar.gz.vault"), reverse=True)
        for stale in dailies[7:]:
            stale.unlink(missing_ok=True)
        weeklies = sorted(backup_dir.glob("hakimi_memory_weekly_*.tar.gz.vault"), reverse=True)
        for stale in weeklies[4:]:
            stale.unlink(missing_ok=True)

        return out_file, db_count

    @staticmethod
    def verify_encrypted_backup(backup_file: Path, vault: Vault) -> dict[str, Any]:
        """Decrypt and run PRAGMA integrity_check on every SQLite file inside a backup archive."""
        ciphertext = backup_file.read_bytes()
        digest = hashlib.sha256(ciphertext).hexdigest()
        raw_tar = vault.decrypt_bytes(ciphertext)
        del ciphertext
        checked: list[str] = []
        with tempfile.TemporaryDirectory(prefix="hakimi-verify-") as tmp:
            tmp_path = Path(tmp)
            with tarfile.open(fileobj=io.BytesIO(raw_tar), mode="r:gz") as tf:
                for member in tf.getmembers():
                    if not member.isfile() or ".." in member.name or member.name.startswith("/"):
                        continue
                    extracted = tf.extractfile(member)
                    if extracted is None:
                        continue
                    dest = tmp_path / member.name
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    with dest.open("wb") as out:
                        shutil.copyfileobj(extracted, out)
                    if dest.suffix == ".sqlite3":
                        conn = sqlite3.connect(dest)
                        try:
                            res = conn.execute("PRAGMA integrity_check").fetchone()[0]
                            if res != "ok":
                                raise RuntimeError(f"corrupt_backup_db:{member.name}:{res}")
                        finally:
                            conn.close()
                        checked.append(member.name)
        if not checked:
            raise RuntimeError("empty_backup")
        return {
            "verified": True,
            "databases": checked,
            "bytes": backup_file.stat().st_size,
            "sha256": digest,
        }

    @staticmethod
    def restore_encrypted_backup(
        backup_file: Path,
        vault: Vault,
        target_data_dir: Path,
        *,
        overwrite: bool = False,
    ) -> dict[str, Any]:
        """Decrypt, verify, and restore SQLite DBs (owner, world, sessions, optional workspaces).

        Fully compatible with legacy pre-V2 backups that contain no `workspaces/` directory.
        Enforces `0o700` dirs, `0o600` DB files, and refuses symlinks or frozen legacy paths.
        """
        assert_not_legacy_target(local_dir=target_data_dir)
        check_not_symlink(backup_file)
        check_not_symlink(target_data_dir)

        ciphertext = backup_file.read_bytes()
        digest = hashlib.sha256(ciphertext).hexdigest()
        raw_tar = vault.decrypt_bytes(ciphertext)
        del ciphertext

        with tempfile.TemporaryDirectory(prefix="hakimi-restore-") as tmp:
            tmp_path = Path(tmp)
            staged: list[tuple[str, Path]] = []
            with tarfile.open(fileobj=io.BytesIO(raw_tar), mode="r:gz") as tf:
                for member in tf.getmembers():
                    clean_name = member.name.removeprefix("./")
                    if (
                        not member.isfile()
                        or ".." in clean_name
                        or clean_name.startswith("/")
                        or not _BACKUP_MEMBER_RE.fullmatch(clean_name)
                    ):
                        continue
                    extracted = tf.extractfile(member)
                    if extracted is None:
                        continue
                    staged_dest = tmp_path / clean_name
                    staged_dest.parent.mkdir(parents=True, exist_ok=True)
                    with staged_dest.open("wb") as out:
                        shutil.copyfileobj(extracted, out)
                    conn = sqlite3.connect(staged_dest)
                    try:
                        res = conn.execute("PRAGMA integrity_check").fetchone()[0]
                        if res != "ok":
                            raise RuntimeError(f"corrupt_backup_db:{clean_name}:{res}")
                    finally:
                        conn.close()
                    staged.append((clean_name, staged_dest))

            if not staged:
                raise RuntimeError("empty_backup")

            target_root = target_data_dir.expanduser()
            target_root.mkdir(parents=True, exist_ok=True, mode=0o700)
            try:
                target_root.chmod(0o700)
            except OSError:
                pass
            resolved_root = target_root.resolve()

            # Pre-validate destination paths before mutating target_data_dir
            planned: list[tuple[str, Path, Path]] = []
            for rel_name, staged_path in staged:
                dest = target_root / rel_name
                check_not_symlink(dest, root=target_root)
                if dest.parent != target_root:
                    check_not_symlink(dest.parent, root=target_root)
                if dest.exists() and not overwrite:
                    raise FileExistsError(f"restore_target_exists:{rel_name}")
                planned.append((rel_name, staged_path, dest))

            restored: list[str] = []
            restored_workspaces: list[str] = []
            for rel_name, staged_path, dest in planned:
                dest.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
                try:
                    dest.parent.chmod(0o700)
                except OSError:
                    pass
                check_not_symlink(dest, root=target_root)
                if not dest.parent.resolve().is_relative_to(resolved_root):
                    raise PermissionError("restore_path_escape")

                tmp_target = dest.parent / f".{dest.name}.restore-{uuid.uuid4().hex[:12]}"
                fd = os.open(
                    tmp_target, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600
                )
                try:
                    with os.fdopen(fd, "wb") as out_f, staged_path.open("rb") as in_f:
                        shutil.copyfileobj(in_f, out_f)
                    try:
                        tmp_target.chmod(0o600)
                    except OSError:
                        pass
                    os.replace(tmp_target, dest)
                except BaseException:
                    tmp_target.unlink(missing_ok=True)
                    raise
                try:
                    dest.chmod(0o600)
                except OSError:
                    pass
                for suffix in ("-wal", "-shm"):
                    sidecar = Path(f"{dest}{suffix}")
                    if sidecar.exists() and not sidecar.is_symlink():
                        sidecar.unlink(missing_ok=True)
                restored.append(rel_name)
                if rel_name.startswith("workspaces/"):
                    restored_workspaces.append(rel_name)

        return {
            "restored": True,
            "databases": restored,
            "workspaces_restored": restored_workspaces,
            "target_data_dir": str(target_data_dir),
            "sha256": digest,
        }

    async def run_encrypted_backup(self, *, local_dir: Path | None = None) -> dict[str, Any]:
        assert_not_legacy_target(
            folder_id=self.s.gdrive_backup_folder_id,
            folder_name=self.s.gdrive_backup_folder_name,
            local_dir=local_dir or self.s.local_backup_dir,
        )
        bdir = local_dir or self.s.local_backup_dir or (self.s.memory_data_dir / "backups")
        backup_file, db_count = await asyncio.to_thread(self._vacuum_snapshot_and_encrypt, bdir)
        verify = await asyncio.to_thread(self.verify_encrypted_backup, backup_file, self.vault)

        if not verify["verified"] or len(verify["databases"]) != db_count:
            raise RuntimeError("backup_verification_failed")
        return {
            "backup_file": str(backup_file),
            "databases_backed_up": db_count,
            "verified": True,
            "bytes": verify["bytes"],
            "sha256": verify["sha256"],
            **await self.upload_backup(backup_file, verify["sha256"]),
        }

    async def upload_backup(self, backup_file: Path, digest: str) -> dict[str, Any]:
        """Report Drive delivery separately from verification of the local snapshot."""
        if not self.s.gdrive_export_enabled:
            return {"drive_status": "disabled", "drive_file_id": None}
        oauth_path = Path(self.s.gdrive_oauth_file)
        if not await asyncio.to_thread(oauth_path.is_file):
            return {"drive_status": "missing_oauth", "drive_file_id": None}
        assert_not_legacy_target(
            folder_id=self.s.gdrive_backup_folder_id,
            folder_name=self.s.gdrive_backup_folder_name,
            local_dir=backup_file.parent,
        )
        try:
            uploader = _DriveUploader(oauth_path, self.s.effective_proxy_url)
            async with httpx.AsyncClient(
                timeout=180.0, proxy=self.s.effective_proxy_url, trust_env=False
            ) as client:
                token = await uploader._access_token(client)
                folder_id = self.s.gdrive_backup_folder_id.strip() or await uploader._ensure_folder(
                    client, token, name=self.s.gdrive_backup_folder_name
                )
                data = await asyncio.to_thread(backup_file.read_bytes)
                if hashlib.sha256(data).hexdigest() != digest:
                    raise ValueError("backup_changed_after_verification")
                drive_file_id = await uploader.upload_bytes(
                    client,
                    token,
                    folder_id=folder_id,
                    filename=backup_file.name,
                    data=data,
                )
                if not drive_file_id:
                    raise RuntimeError("empty_drive_file_id")
            return {"drive_status": "uploaded", "drive_file_id": drive_file_id}
        except Exception as exc:
            log.warning("event=backup_upload_error exc=%s", type(exc).__name__)
            return {
                "drive_status": "failed",
                "drive_file_id": None,
                "drive_error": type(exc).__name__,
            }
