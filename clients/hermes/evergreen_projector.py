#!/usr/bin/env python3
"""One-way read-only evergreen digest projector for DX4600 Hermes workspace.

Projects selected evergreen entries from hakimi-memory (/v1/notebook + optional
/v1/session-context recent highlights) into a single read-only Markdown file:
  /volume2/docker/hermes/workspace/HAKIMI_EVERGREEN_DIGEST.md

Gives Hermes fast local read-only visibility into BOISER's preferences,
contracts, and ongoing work without maintaining a divergent second memory file.

Pure Python 3.9+ standard library only. Bypasses ambient HTTP_PROXY/HTTPS_PROXY
for private/Docker-internal hakimi-memory addresses.
"""

from __future__ import annotations

import argparse
import hashlib
import ipaddress
import json
import os
import ssl
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

DEFAULT_API_URL = "http://hakimi-memory:12150"
DEFAULT_OUTPUT = Path("/volume2/docker/hermes/workspace/HAKIMI_EVERGREEN_DIGEST.md")
DEFAULT_SECTIONS = ("pinned_contract", "preference", "manual_memo")
DEFAULT_EXCLUDE_TAGS = ("private_only", "no_hermes", "secret")
DEFAULT_TIMEZONE = "Asia/Shanghai"
_CGNAT_NET = ipaddress.ip_network("100.64.0.0/10")


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: ANN001, ANN201
        return None


def _is_local_or_docker(url: str) -> bool:
    try:
        host = (urllib.parse.urlsplit(url).hostname or "").strip().lower()
    except ValueError:
        return False
    if host in ("localhost", "hakimi-memory") or host.endswith((".local", ".internal")):
        return True
    try:
        ip = ipaddress.ip_address(host)
        return bool(ip.is_private or ip.is_loopback or ip.is_link_local or ip in _CGNAT_NET)
    except ValueError:
        return False


def _http_get_json(url: str, token: str, timeout_s: float = 5.0) -> dict[str, Any]:
    handlers: list[Any] = [_NoRedirect()]
    if _is_local_or_docker(url):
        handlers.append(urllib.request.ProxyHandler({}))
    if url.lower().startswith("https://"):
        handlers.append(urllib.request.HTTPSHandler(context=ssl.create_default_context()))
    opener = urllib.request.build_opener(*handlers)
    req = urllib.request.Request(
        url,
        method="GET",
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/json",
            "User-Agent": "hakimi-hermes-projector/2.0.0",
        },
    )
    with opener.open(req, timeout=timeout_s) as resp:
        raw = resp.read(4 * 1024 * 1024)
    data = json.loads(raw.decode("utf-8"))
    if not isinstance(data, dict):
        raise ValueError("Expected JSON object from hakimi-memory")
    return data


def _select_active_digest_facts(
    facts_payload: dict[str, Any] | list[dict[str, Any]] | None,
    *,
    excluded_tags: set[str],
    limit: int = 15,
) -> list[dict[str, Any]]:
    if isinstance(facts_payload, list):
        raw_items = facts_payload
    elif isinstance(facts_payload, dict):
        raw_items = (
            facts_payload.get("items")
            if isinstance(facts_payload.get("items"), list)
            else (
                facts_payload.get("facts") if isinstance(facts_payload.get("facts"), list) else []
            )
        )
    else:
        return []

    filtered: list[dict[str, Any]] = []
    for fact in raw_items:
        if not isinstance(fact, dict):
            continue
        if fact.get("is_active") is False or fact.get("superseded_by"):
            continue
        status = str(fact.get("status") or "active").strip().lower()
        if status and status != "active":
            continue
        category = str(fact.get("category") or "").strip().lower()
        if category not in ("preference", "decision"):
            continue
        tags = [str(t).strip().lower() for t in (fact.get("tags") or []) if isinstance(t, str)]
        if any(t in excluded_tags for t in tags):
            continue
        text = str(fact.get("text") or "").strip()
        if not text:
            continue
        filtered.append(fact)

    def _sort_key(f: dict[str, Any]) -> tuple[int, float, str]:
        try:
            heat = int(f.get("heat") or 1)
        except (TypeError, ValueError):
            heat = 1
        try:
            upd = float(f.get("updated_at") or f.get("created_at") or 0.0)
        except (TypeError, ValueError):
            upd = 0.0
        return (-heat, -upd, str(f.get("id") or ""))

    filtered.sort(key=_sort_key)
    return filtered[: max(0, int(limit))]


def render_evergreen_digest(
    notebook_payload: dict[str, Any],
    *,
    session_context: dict[str, Any] | None = None,
    facts_payload: dict[str, Any] | list[dict[str, Any]] | None = None,
    allowed_sections: tuple[str, ...] = DEFAULT_SECTIONS,
    exclude_tags: tuple[str, ...] = DEFAULT_EXCLUDE_TAGS,
    max_chars: int = 12000,
    timezone_name: str = DEFAULT_TIMEZONE,
) -> tuple[str, str]:
    """Render deterministic read-only Markdown digest and return (markdown, content_sha256).

    The SHA-256 is computed over the semantic body (excluding wall-clock projection
    timestamp) so unchanged content avoids unnecessary disk writes.
    """
    excluded = {t.strip().lower() for t in exclude_tags if t.strip()}
    allowed_set = {s.strip() for s in allowed_sections if s.strip()}

    entries = notebook_payload.get("entries")
    has_entries_list = isinstance(entries, list)
    filtered: list[dict[str, Any]] = []
    if has_entries_list:
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            sec = str(entry.get("section") or "").strip()
            if allowed_set and sec not in allowed_set:
                continue
            tags = [str(t).strip().lower() for t in (entry.get("tags") or []) if isinstance(t, str)]
            if any(t in excluded for t in tags):
                continue
            filtered.append(entry)
        filtered.sort(key=lambda e: (int(e.get("sort_order") or 100), str(e.get("id") or "")))

    section_titles = {
        "pinned_contract": "核心契约与红线",
        "preference": "长期偏好与工作流约定",
        "manual_memo": "手工常青备忘",
    }

    body_lines: list[str] = [
        "# 哈基米统一记忆 · 常青只读投影（Hermes）",
        "",
        (
            "> **只读提示**：本文件由 `hakimi-memory` 单向自动投影，"
            "**严禁手工编辑**，避免在工作区产生分叉记忆副本。"
        ),
        (
            "> 如需写入长期偏好、调研结论或任务汇报，请直接调用 MCP 工具 "
            "`memory_add_note` 或 `memory_record_experience`；"
            "如需语义检索，请调用 `memory_recall`。"
        ),
        "",
    ]

    if filtered:
        for sec in allowed_sections:
            sec_items = [e for e in filtered if str(e.get("section") or "") == sec]
            if not sec_items:
                continue
            body_lines.append(f"## {section_titles.get(sec, sec)}")
            body_lines.append("")
            for item in sec_items:
                title = str(item.get("title") or "").strip()
                content = str(item.get("content") or "").strip()
                if title:
                    body_lines.append(f"### {title}")
                    body_lines.append("")
                if content:
                    body_lines.append(content)
                    body_lines.append("")
    elif not has_entries_list:
        # Only fall back to pre-rendered markdown when structured entries are absent.
        # Never fail open when structured entries were all filtered out by privacy rules.
        fallback_md = str(notebook_payload.get("evergreen_markdown") or "").strip()
        if fallback_md:
            body_lines.append(fallback_md)
            body_lines.append("")
    else:
        body_lines.append("*(当前无符合 Hermes 投影条件的常青条目)*")
        body_lines.append("")

    selected_facts = _select_active_digest_facts(
        facts_payload,
        excluded_tags=excluded,
        limit=15,
    )
    if selected_facts:
        body_lines.append("## 活跃偏好与关键决策（双时态事实）")
        body_lines.append("")
        for fact in selected_facts:
            cat = str(fact.get("category") or "").strip().lower()
            cat_badge = "[偏好]" if cat == "preference" else "[决策]"
            topic = str(fact.get("topic") or "").replace("\n", " ").strip()
            text = str(fact.get("text") or "").replace("\n", " ").strip()[:260]
            if topic:
                body_lines.append(f"- {cat_badge} **{topic}**：{text}")
            else:
                body_lines.append(f"- {cat_badge} {text}")
        body_lines.append("")

    if isinstance(session_context, dict):
        recent = session_context.get("recent") or []
        if isinstance(recent, list) and recent:
            body_lines.append("## 跨端近期脉络摘要")
            body_lines.append("")
            for item in recent[-5:]:
                if not isinstance(item, dict):
                    continue
                badge = str(item.get("source_badge") or "[AGY]")
                ts = str(item.get("timestamp") or item.get("local_date") or "")
                tag = str(item.get("tag") or "")
                dlg = item.get("dialogue") if isinstance(item.get("dialogue"), dict) else {}
                user_snip = str(dlg.get("user") or "").replace("\n", " ").strip()[:140]
                body_lines.append(f"- `{ts}` {badge} #{tag}：{user_snip}")
            body_lines.append("")

    semantic_body = "\n".join(body_lines).strip() + "\n"
    if len(semantic_body) > max_chars:
        semantic_body = (
            semantic_body[: max(512, max_chars - 80)].rstrip()
            + "\n\n*(已按预算截断；完整内容请通过 MCP `memory_recall` 查询)*\n"
        )

    content_hash = hashlib.sha256(semantic_body.encode("utf-8")).hexdigest()[:16]

    try:
        tz = ZoneInfo(timezone_name)
    except (ZoneInfoNotFoundError, ValueError):
        tz = timezone.utc  # noqa: UP017
    stamp = datetime.now(tz).strftime("%Y-%m-%d %H:%M:%S %Z")
    header = (
        f"<!-- DO NOT EDIT: Auto-projected read-only from hakimi-memory | "
        f"sha256={content_hash} | updated={stamp} -->\n\n"
    )
    return header + semantic_body, content_hash


def _existing_digest_hash(path: Path) -> str:
    try:
        first_line = path.read_text(encoding="utf-8").splitlines()[0]
    except (OSError, IndexError, UnicodeError):
        return ""
    marker = "sha256="
    idx = first_line.find(marker)
    if idx < 0:
        return ""
    return first_line[idx + len(marker) :].split()[0].strip()


def write_digest_atomic(path: Path, markdown: str, *, readonly: bool = True) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".digest-", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(markdown)
            handle.flush()
            os.fsync(handle.fileno())
        if os.name == "posix":
            os.chmod(tmp_name, 0o400 if readonly else 0o600)
        if path.exists() and os.name == "posix":
            try:
                os.chmod(str(path), 0o600)
            except OSError:
                pass
        os.replace(tmp_name, str(path))
    finally:
        if os.path.exists(tmp_name):
            try:
                os.unlink(tmp_name)
            except OSError:
                pass


def project_once(
    *,
    api_url: str,
    token: str,
    output_path: Path,
    allowed_sections: tuple[str, ...] = DEFAULT_SECTIONS,
    exclude_tags: tuple[str, ...] = DEFAULT_EXCLUDE_TAGS,
    include_recent: bool = True,
    include_facts: bool = True,
    max_chars: int = 12000,
    readonly: bool = True,
    dry_run: bool = False,
    timeout_s: float = 5.0,
) -> dict[str, Any]:
    base = api_url.rstrip("/")
    nb_payload = _http_get_json(f"{base}/v1/notebook", token, timeout_s=timeout_s)
    facts_payload = None
    if include_facts:
        try:
            facts_payload = _http_get_json(
                f"{base}/v1/facts?status=active&limit=60",
                token,
                timeout_s=timeout_s,
            )
        except (urllib.error.URLError, OSError, ValueError):
            facts_payload = None
    ctx_payload = None
    if include_recent:
        try:
            ctx_payload = _http_get_json(
                f"{base}/v1/session-context?client=hermes&recent_limit=5&include_resonance=true",
                token,
                timeout_s=timeout_s,
            )
        except (urllib.error.URLError, OSError, ValueError):
            ctx_payload = None

    markdown, content_hash = render_evergreen_digest(
        nb_payload,
        session_context=ctx_payload,
        facts_payload=facts_payload,
        allowed_sections=allowed_sections,
        exclude_tags=exclude_tags,
        max_chars=max_chars,
    )
    prev_hash = _existing_digest_hash(output_path)
    changed = prev_hash != content_hash
    if changed and not dry_run:
        write_digest_atomic(output_path, markdown, readonly=readonly)
    return {
        "output": str(output_path),
        "changed": changed,
        "written": changed and not dry_run,
        "dry_run": dry_run,
        "readonly": readonly,
        "sha256": content_hash,
        "chars": len(markdown),
        "entries_total": len(nb_payload.get("entries") or []),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--api-url", default=os.environ.get("HAKIMI_MEMORY_URL") or DEFAULT_API_URL)
    parser.add_argument("--token-env", default="HAKIMI_TOKEN_HERMES_OWNER")
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT)
    parser.add_argument("--sections", default=",".join(DEFAULT_SECTIONS))
    parser.add_argument("--exclude-tags", default=",".join(DEFAULT_EXCLUDE_TAGS))
    parser.add_argument("--max-chars", type=int, default=12000)
    parser.add_argument("--no-recent", action="store_true")
    parser.add_argument("--no-facts", action="store_true")
    parser.add_argument(
        "--writable", action="store_true", help="Write with 0600 instead of read-only 0400"
    )
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--once", action="store_true", default=True)
    parser.add_argument("--interval", type=int, default=0, help="Loop every N seconds when > 0")
    args = parser.parse_args(argv)

    token = (os.environ.get(args.token_env) or os.environ.get("HAKIMI_MEMORY_TOKEN") or "").strip()
    if not token:
        print(
            json.dumps({"error": f"Missing token in env {args.token_env}"}, ensure_ascii=False),
            file=sys.stderr,
        )
        return 1

    sections = tuple(s.strip() for s in args.sections.split(",") if s.strip())
    exclude = tuple(t.strip() for t in args.exclude_tags.split(",") if t.strip())

    try:
        while True:
            res = project_once(
                api_url=args.api_url,
                token=token,
                output_path=args.output.expanduser().resolve(),
                allowed_sections=sections,
                exclude_tags=exclude,
                include_recent=not args.no_recent,
                include_facts=not args.no_facts,
                max_chars=args.max_chars,
                readonly=not args.writable,
                dry_run=bool(args.dry_run),
            )
            print(json.dumps(res, ensure_ascii=False))
            if args.interval <= 0:
                return 0
            time.sleep(max(30, args.interval))
    except (urllib.error.URLError, OSError, ValueError) as exc:
        print(
            json.dumps({"error": type(exc).__name__, "detail": str(exc)}, ensure_ascii=False),
            file=sys.stderr,
        )
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
