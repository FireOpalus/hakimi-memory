"""Read-only Memory Checkup Engine, Explorer Queries, and Safe Bi-temporal Dedup Action."""

from __future__ import annotations

import hashlib
import inspect
import math
import os
import re
import sqlite3
import stat
import threading
import time
import unicodedata
from collections import Counter, OrderedDict
from collections.abc import Iterable, Iterator, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

import numpy as np

from . import topic_layout
from .auth import ApiError, clean_text
from .config import (
    LEGACY_FROZEN_DRIVE_FOLDER_ID,
    LEGACY_FROZEN_DRIVE_FOLDER_NAME,
    source_badge_for,
)
from .entities import EntityResolver, _mentioned
from .pipeline.embedder import doc_doc_cos_threshold
from .storage.archive_plan import _active_turn_ids
from .storage.episode_threads import EpisodeThreads
from .storage.owner_events import _bump_cursor
from .storage.session_store import RECENT_SLICE_WINDOW_DAYS, RECENT_SLICE_WINDOW_SECONDS
from .storage.sqlite_util import db_fingerprint, open_sqlite
from .topic_layout import FittedTopicModel, build_topic_map, fit_topic_model
from .vault import (
    is_semantic_blob,
    semantic_blob_to_numpy,
    tokenize_cjk_terms,
    try_open_vector_blob,
)

_PUNCT_SPACE_RE = re.compile(r"[\s\W_]+", re.UNICODE)
_SEMVER_RE = re.compile(r"\bv?(\d+\.\d+(?:\.\d+)+)\b", re.IGNORECASE)
_ISSUE_PR_RE = re.compile(r"(?:(?:\bpr|\bissue)\s*#?|#)(\d{2,})\b", re.IGNORECASE)
_RELEASE_IMAGE_TAG_RE = re.compile(
    r"\b[a-z][a-z0-9_-]*:(?:[a-z0-9]+-[a-z0-9._-]*20\d{6}[a-z0-9._-]*|rev-[0-9a-f]{7,12}|v\d+\.\d+[a-z0-9._-]*)\b",
    re.IGNORECASE,
)
_EXPLICIT_DATE_YMD_RE = re.compile(
    r"(?<![\d.vV])(20\d{2})\s*[-年/.]\s*(\d{1,2})\s*[-月/.]\s*(\d{1,2})(?:日|号)?"
    r"(?:\s*[–—~至-]\s*(\d{1,2})(?:日|号)?(?!\d|[:：点时分秒年月]|[-/.]\d))?(?!\d)"
)
_EXPLICIT_DATE_MD_RE = re.compile(
    r"(?<!\d)(\d{1,2})\s*月\s*(\d{1,2})(?:\s*(?:日|号)?\s*[–—~至-]\s*(\d{1,2}))?\s*(?:日|号)"
)
_FACET_EXEMPT_CATEGORIES = frozenset({"open_question", "preference"})
_STANDING_RULE_CATEGORIES = frozenset({"consensus", "rule", "constraint"})
_EPISODIC_STORY_CATEGORIES = frozenset({"event"})
_ARTIFACT_ATTR_PREFIX_RE = re.compile(
    r"(?:镜像|容器|标签|分支|提交|\bimage|\btag|\bcommit)[\s`\"'‘“(\[（【]*$",
    re.IGNORECASE,
)
_URL_SPAN_RE = re.compile(r"\b(?:https?|wss?|ftp|file)://[^\s<>\"'）)】\]，。；;]+", re.IGNORECASE)
_INLINE_URL_SPAN_RE = re.compile(
    r"(?<![A-Za-z0-9_])(?:https?|wss?|ftp|file)://"
    r"[^\s<>\"'（）)【】\]「」『』《》，。；;、：！？\u4e00-\u9fff]+",
    re.IGNORECASE,
)
_REPO_SLUG_RE = re.compile(
    r"(?<![A-Za-z0-9_./~:\\-])"
    r"([A-Za-z0-9][A-Za-z0-9_-]{1,38})/([A-Za-z0-9][A-Za-z0-9._-]{0,62}[A-Za-z0-9_-])"
    r"(?![A-Za-z0-9_/\\-])"
    r"(?!\.[A-Za-z0-9_])"
)
_REPO_SLUG_EXCLUDED_PREFIXES = frozenset(
    {
        # MIME types
        "text",
        "image",
        "audio",
        "video",
        "application",
        "multipart",
        "font",
        # Git remotes / refs
        "origin",
        "upstream",
        "remotes",
        "refs",
        "heads",
        "tags",
        # Generic directory / protocol prefixes
        "src",
        "tests",
        "docs",
        "app",
        "api",
        "v1",
        "v2",
        "run",
        "var",
        "etc",
        "usr",
        "tmp",
        "opt",
        "bin",
        "lib",
        "dev",
        "home",
        "users",
        "volume1",
        "volume2",
        "scripts",
        "clients",
        "data",
        "config",
        "dist",
        "build",
        "static",
        "node_modules",
        # Protocols & HTTP verbs
        "http",
        "https",
        "ws",
        "wss",
        "ftp",
        "ssh",
        "tcp",
        "udp",
        "get",
        "post",
        "put",
        "patch",
        "delete",
    }
)
_REPO_SLUG_EXCLUDED_PAIRS = frozenset(
    {
        "yes/no",
        "true/false",
        "on/off",
        "and/or",
        "read/write",
        "input/output",
        "client/server",
        "local/remote",
        "sync/async",
        "push/pull",
        "start/stop",
        "allow/deny",
        "enable/disable",
        "pass/fail",
        "ok/fail",
        "ci/cd",
        "ui/ux",
        "cpu/gpu",
        "qq/tg",
        "tg/qq",
        "owner/admin",
        "admin/owner",
        "mac/linux",
        "macos/linux",
        "hot/cold",
        "warm/cold",
        "fe/be",
        "pr/issue",
        "issue/pr",
    }
)
_REPO_SLUG_EXCLUDED_FILE_EXTS = (
    ".py",
    ".js",
    ".mjs",
    ".cjs",
    ".ts",
    ".tsx",
    ".jsx",
    ".css",
    ".html",
    ".htm",
    ".md",
    ".txt",
    ".json",
    ".jsonl",
    ".yaml",
    ".yml",
    ".toml",
    ".ini",
    ".cfg",
    ".conf",
    ".sql",
    ".sqlite",
    ".sqlite3",
    ".db",
    ".sh",
    ".zsh",
    ".bash",
    ".log",
    ".xml",
    ".csv",
    ".pdf",
    ".png",
    ".jpg",
    ".jpeg",
    ".webp",
    ".gif",
    ".svg",
    ".go",
    ".rs",
    ".java",
    ".rb",
    ".php",
    ".lock",
    ".env",
)
_CONVO_DATE_PREFIX_RE = re.compile(
    r"^(?:20\d{2}\s*[年/-]\s*\d{1,2}\s*[月/-]\s*\d{1,2}\s*日?|\d{1,2}月\d{1,2}日)[，,：:\s]*"
)
_CONVO_BOILERPLATE_PREFIX_RE = re.compile(
    r"^(?:(?:经|应|由|针对)?用户(?:明确|主动|确认|要求|决定|提出|同意|表示|反映|核查)?[，,：:\s]*|已完成\s*|已确认\s*)"
)
_CONVO_SLASH_CMD_RE = re.compile(
    r"^(?:(?:/(?:swarm|notes|plan|browser|compact|goal|grill-me|boost|teamwork|learn|schedule)\b|@Notes\b)\s*)+",
    re.IGNORECASE,
)
_CONVO_OPENING_FILLER_RE = re.compile(
    r"^(?:\d+\s*[.)、]\s*)?(?:(?:可以[啊呀吧]?|好的|行|嗯)[，,\s]+)?(?:请问|麻烦|帮我看看|帮我查一下|帮我查下|帮我|帮忙|你觉得|那你觉得|你说我们|你说|那我们现在有哪些|顺便把|顺便|可以把|可以帮我|如何评价|为什么会有|为什么|我才看到有|我刚看到|那就给|那就)\s*"
)
_CONVO_TRAILING_MODAL_RE = re.compile(
    r"(?:会不会效果更好|有必要存到记忆系统里吗|要不要也存到记忆里|有没有必要|怎么样|行不行|好不好|可以吗|吗喵|呀喵|吧喵|喵|呗|呢|吗|吧|呀|啦|啊)[？?！!）)\s~～]*$"
)
_CONVO_LOW_SIGNAL_RE = re.compile(
    r"^(?:继续|继续吧|好|好的|可以|行|收到|明白|推送|推送一下|推送上线|可以[，,]?推送上线|上线到正式版本|先试试|先试试看|先测一下|先代理看一眼|前者|后者|1\s*2\s*都是|早呀|早安|晚安|在吗|干嘛呢|怎么了|没事|谢谢|辛苦了|ok|yes|no|continue)$",
    re.IGNORECASE,
)
_CONVO_TECH_TOKEN_RE = re.compile(r"[A-Za-z][A-Za-z0-9._-]{2,}")
_CONVO_CLAUSE_BREAK_RE = re.compile(r"[，,；;。：:]|(?:\s*(?:且|并|以及)\s*)")
_CONVO_CORE_ENTITIES = frozenset({"boiser", "哈基米", "hakimi", "geminy", "owner", "主人", "助手"})
_CONVO_GENERIC_TAGS = frozenset({"", "dialogue", "日常交流", "general", "chat", "default"})


def _sql_var_chunk_size(conn: sqlite3.Connection, default: int = 500) -> int:
    """Return a safe `IN (...)` batch size bounded by SQLite's variable limit."""
    fallback = max(1, int(default))
    try:
        limit = int(conn.getlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER))
    except Exception:
        return fallback
    if limit <= 0:
        return fallback
    return max(1, min(fallback, limit))


def _trim_unmatched_parens(s: str) -> str:
    # Strip trailing unmatched closing parens (e.g. "xxx）") while keeping balanced "(High)".
    while s.endswith((")", "）")):
        if s.endswith(")") and s.count("(") < s.count(")"):
            s = s[:-1].rstrip()
        elif s.endswith("）") and s.count("（") < s.count("）"):
            s = s[:-1].rstrip()
        else:
            break
    # Drop an incomplete trailing "(..." fragment created by truncation.
    for opener, closer in (("(", ")"), ("（", "）")):
        if s.count(opener) > s.count(closer):
            idx = s.rfind(opener)
            if idx >= 6:
                s = s[:idx].rstrip("。；，,;：:、 ")
    return s


def _condense_session_title(raw: str, *, max_len: int = 22) -> str:
    s = clean_text(str(raw or ""))
    if not s:
        return ""
    s = _CONVO_DATE_PREFIX_RE.sub("", s).strip()
    s = _CONVO_BOILERPLATE_PREFIX_RE.sub("", s).strip()
    s = s.rstrip("。；，,;：:？?！!~～ ")
    s = _trim_unmatched_parens(s)
    if not s or len(s) <= max_len:
        return s
    # Prefer cutting cleanly at a natural clause boundary inside [8, max_len].
    best_cut = -1
    for m in _CONVO_CLAUSE_BREAK_RE.finditer(s):
        pos = m.start()
        if 8 <= pos <= max_len:
            best_cut = pos
        elif pos > max_len:
            break
    if best_cut >= 8:
        return _trim_unmatched_parens(s[:best_cut].rstrip("。；，,;：:、 "))
    cut = max_len - 1
    # Avoid slicing mid-ASCII token only when a nearby space exists.
    if cut < len(s) and s[cut - 1].isascii() and s[cut - 1].isalnum() and s[cut].isalnum():
        sp = s.rfind(" ", max(8, cut - 7), cut)
        if sp >= max(8, cut - 7):
            cut = sp
    trimmed = _trim_unmatched_parens(s[:cut].rstrip("。；，,;：:、 "))
    return (trimmed or s[:cut]) + "…"


def _extract_turn_user_text(ev_node: dict[str, Any]) -> str:
    text = str(ev_node.get("text") or "").strip()
    if text:
        return text
    preview = str(ev_node.get("preview") or "").strip()
    if preview:
        first_line = preview.splitlines()[0].strip()
        for prefix in ("BOISER:", "BOISER：", "用户:", "用户："):
            if first_line.startswith(prefix):
                return first_line[len(prefix) :].strip()
        return first_line
    return str(ev_node.get("label") or "").strip()


def _clean_turn_headline(raw: str) -> tuple[str, float]:
    lines = [ln.strip() for ln in str(raw or "").splitlines() if ln.strip()]
    if not lines:
        return ("", 0.0)
    head = lines[0]
    if len(lines) > 1 and _CONVO_SLASH_CMD_RE.fullmatch(head + " "):
        head = f"{head} {lines[1]}"
    s = clean_text(head)
    s = _CONVO_SLASH_CMD_RE.sub("", s).strip()
    s = _CONVO_OPENING_FILLER_RE.sub("", s).strip()
    s = _CONVO_TRAILING_MODAL_RE.sub("", s).strip()
    s = s.strip("？?！!。，,；;：:[]~～ ")
    s = _trim_unmatched_parens(s)
    if not s:
        return ("", 0.0)
    if _CONVO_LOW_SIGNAL_RE.match(s) or len(s) <= 2:
        return (_condense_session_title(s, max_len=22), 0.2)
    score = float(min(24, len(s)))
    if _CONVO_TECH_TOKEN_RE.search(s):
        score += 8.0
    if 8 <= len(s) <= 28:
        score += 4.0
    return (_condense_session_title(s, max_len=22), score)


def synthesize_conversation_title(
    members: Sequence[dict[str, Any]],
    nodes_map: dict[str, dict[str, Any]],
    event_to_facts: dict[str, list[dict[str, Any]]],
    *,
    fallback_label: str = "",
    fact_convo_fanout: dict[str, int] | None = None,
) -> str:
    """Derive a concise whole-conversation title from visible cited facts or multi-turn prompts."""
    convo_eids: set[str] = set()
    seen_fids: set[str] = set()
    cited_facts: list[dict[str, Any]] = []
    for m in members:
        for t in (m, *(m.get("earlier_replies") or ())):
            eid = str(t.get("id") or "")
            if eid:
                convo_eids.add(eid)
            for fact_node in event_to_facts.get(eid) or ():
                fid = str(fact_node.get("id") or "")
                if fid and fid not in seen_fids:
                    seen_fids.add(fid)
                    cited_facts.append(fact_node)
    non_recap = [f for f in cited_facts if str(f.get("category") or "") != "turn_recap"]
    fact_pool = non_recap or cited_facts

    def _fact_spread(f: dict[str, Any]) -> tuple[int, int]:
        fid = str(f.get("id") or "")
        fanout = max(1, int(fact_convo_fanout.get(fid, 1))) if fact_convo_fanout is not None else 1
        ev_ids = [str(eid) for eid in (f.get("evidence_event_ids") or ()) if str(eid)]
        external_ev = sum(1 for eid in ev_ids if eid not in convo_eids)
        return fanout, external_ev

    def _pick_fact_title(pool: list[dict[str, Any]]) -> tuple[str, int, int]:
        cat_rank = {"milestone": 4, "decision": 3, "preference": 2, "fact": 2, "event": 1}

        def _sort_key(f: dict[str, Any]) -> tuple[bool, bool, int, int, int, float, float]:
            fanout, external_ev = _fact_spread(f)
            spread = max(fanout, 1 + external_ev)
            is_exclusive = fanout == 1 and external_ev == 0
            is_active = bool(f.get("is_active", True) and not f.get("superseded_by"))
            eff_heat = float(int(f.get("heat") or 1)) / float(spread * spread)
            return (
                is_exclusive,
                is_active,
                -fanout,
                -external_ev,
                cat_rank.get(str(f.get("category") or "fact"), 1),
                eff_heat,
                -float(f.get("created_at") or 0.0),
            )

        pool.sort(key=_sort_key, reverse=True)
        top = pool[0]
        top_fanout, top_ext = _fact_spread(top)
        primary = _condense_session_title(str(top.get("label") or ""), max_len=22)
        if primary:
            if len(primary) <= 11:
                ent_counts: Counter[str] = Counter()
                for f in pool:
                    for raw_ent in f.get("entities") or ():
                        ent = str(raw_ent or "").strip().lstrip("@")
                        if ent and ent.casefold() not in _CONVO_CORE_ENTITIES and len(ent) <= 16:
                            ent_counts[ent] += 1
                if ent_counts:
                    top_ent = ent_counts.most_common(1)[0][0]
                    if top_ent.casefold() not in primary.casefold():
                        combined = f"{top_ent}：{primary}"
                        if len(combined) <= 22:
                            return combined, top_fanout, top_ext
            return primary, top_fanout, top_ext
        return "", top_fanout, top_ext

    fact_title = ""
    fact_is_global = False
    if fact_pool:
        fact_title, top_fanout, top_ext = _pick_fact_title(fact_pool)
        fact_is_global = top_fanout >= 3 or top_ext >= 3
        if fact_title and not fact_is_global:
            return fact_title

    # Strategy B: Cross-turn substantive user prompt extraction (skips /swarm & bare confirmations).
    best_phrase = ""
    best_score = -1.0
    domain_tags: Counter[str] = Counter()
    for idx, m in enumerate(members):
        ev_node = nodes_map.get(f"event:{m['id']}")
        if not ev_node:
            continue
        for tg in ev_node.get("tags") or ():
            clean_tg = str(tg or "").strip().lstrip("#")
            if clean_tg and clean_tg.casefold() not in _CONVO_GENERIC_TAGS and len(clean_tg) <= 18:
                domain_tags[clean_tg] += 1
        phrase, sc = _clean_turn_headline(_extract_turn_user_text(ev_node))
        # Slight tie-break favoring earlier substantive turns over late wrap-up messages.
        ranked_sc = sc - idx * 0.05
        if phrase and ranked_sc > best_score:
            best_score = ranked_sc
            best_phrase = phrase

    if best_phrase and best_score >= 4.0:
        if len(best_phrase) <= 10 and domain_tags:
            top_tag = domain_tags.most_common(1)[0][0]
            if top_tag.casefold() not in best_phrase.casefold():
                combined = f"{top_tag}：{best_phrase}"
                if len(combined) <= 22:
                    return combined
        return best_phrase

    if fact_title:
        return fact_title
    if best_phrase:
        return best_phrase
    return _condense_session_title(fallback_label, max_len=22) or str(fallback_label or "")


_LOW_VALUE_TEXTS = frozenset(
    {
        "ok",
        "okay",
        "yes",
        "no",
        "none",
        "null",
        "n/a",
        "test",
        "todo",
        "好的",
        "嗯",
        "嗯嗯",
        "是的",
        "收到",
        "了解",
        "无",
        "暂无",
    }
)
_OWNER_LEAK_MARKERS = ("owner_private", "owner:event:", "owner-memory:e:", "owner:notebook:")
_FERNET_PREFIX = b"gAAAAA"

_ULTRA_GENERIC_ENTITIES = frozenset({"boiser", "哈基米", "hakimi", "主人", "owner", "user"})
_TOPIC_META_SUFFIX_RE = re.compile(
    r"(?:配置|状态|开关|策略|设置|参数|设定|方案|选型|选择|规范|说明|详情|情况|模式)+$"
)
_CONDITIONAL_QUALIFIER_RE = re.compile(
    r"(?:备用|回退|降级|兜底|离线时|断网时|故障时|超时时|超时后|旧版|历史版本|兼容模式"
    r"|\bfallback\b|\bwhen\s+offline\b|\blegacy\b)",
    re.IGNORECASE,
)
_TIER_MARKER_RE = re.compile(
    r"(?:\btier\s*[-#]?\s*(\d+(?:\.\d+)?)\b|第\s*([一二三四五1-5])\s*(?:层|级|梯队))",
    re.IGNORECASE,
)
_ZONE_MARKER_RE = re.compile(r"\b(?:zone|z)\s*[-_]?\s*(v?\d+)\b", re.IGNORECASE)
_LAYER_MARKER_RE = re.compile(r"\b(?:layer|l)\s*[-_]?\s*([012])\b", re.IGNORECASE)
_SUBCOMPONENT_ROLES: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("inspector", re.compile(r"(?:\binspector\b|体检控制台|星图控制台)", re.IGNORECASE)),
    (
        "client_api",
        re.compile(r"(?:\bclient\s+api\b|客户端\s*api|客户端监听|客户端端口)", re.IGNORECASE),
    ),
    ("mcp", re.compile(r"(?:\bmcp\b|stdio\s*bridge)", re.IGNORECASE)),
    ("telegram", re.compile(r"(?:\btelegram\b|\bsurf_tg\b|\btg\b)", re.IGNORECASE)),
    ("qq_onebot", re.compile(r"(?:\bonebot\b|\bsurf_qq\b|\bqq\b)", re.IGNORECASE)),
    ("voice", re.compile(r"(?:\bsurf_voice\b|语音端)", re.IGNORECASE)),
    ("backup", re.compile(r"(?:冷备|\bbackup\b)", re.IGNORECASE)),
    ("export", re.compile(r"(?:可读导出|markdown\s*导出|\bexport\b)", re.IGNORECASE)),
)

_NEG_PREFIX_RE = re.compile(
    r"(?:未|不|非|勿|禁止|严禁|不再|尚未|没有|never\s+|not\s+)$",
    re.IGNORECASE,
)
_POS_STATUS_RE = re.compile(
    r"(?:已启用|已开启|默认开启|默认启用|保持开启|保持启用|全面启用|正式启用|重新启用|开启了|启用了"
    r"|\benabled\b|\bdefault\s+on\b|\bturned\s+on\b)",
    re.IGNORECASE,
)
_NEG_STATUS_RE = re.compile(
    r"(?:已停用|已关闭|已禁用|默认关闭|默认禁用|默认停用|保持关闭|已弃用|彻底停用|全面停用|全面关闭"
    r"|不再启用|不再开启|停止使用|不再使用|已废弃|弃用了|停用了|禁用了|关闭了"
    r"|\bdisabled\b|\bdeprecated\b|\bdefault\s+off\b|\bturned\s+off\b)",
    re.IGNORECASE,
)
_POS_TARGET_RE = re.compile(
    r"(?:已启用|默认开启|默认启用|保持开启|保持启用|正式启用|改用|切换为|采用|使用"
    r"|\benabled\b|\buses?\b)\s*([A-Za-z][A-Za-z0-9_.-]{1,31}|[\u4e00-\u9fff]{2,10})",
    re.IGNORECASE,
)
_NEG_TARGET_RE = re.compile(
    r"(?:已停用|默认关闭|默认禁用|已禁用|已弃用|弃用|停用|禁用|关闭|废弃|不再使用|停止使用"
    r"|\bdisabled\b|\bdeprecated\b)\s*([A-Za-z][A-Za-z0-9_.-]{1,31}|[\u4e00-\u9fff]{2,10})",
    re.IGNORECASE,
)
_GENERIC_TARGET_STOPWORDS = frozenset(
    {"功能", "模式", "机制", "策略", "开关", "配置", "服务", "系统", "状态", "该", "此", "了"}
)

_EXCLUSIVE_ATTR_SPECS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "默认大小",
        re.compile(
            r"(默认大小|盘大小|缓存大小|内存上限|容量上限|\bdefault\s+size\b)"
            r"\s*(?:=|为|是|设为|设置为|配置为|定为|调整为|改为|:|：)\s*"
            r"([A-Za-z0-9_./:-]+(?:\s*(?:KB|MB|GB|TB|B))?)",
            re.IGNORECASE,
        ),
    ),
    (
        "端口",
        re.compile(
            r"(监听端口|服务端口|默认端口|端口|\bport\b)"
            r"\s*(?:=|为|是|设为|设置为|配置为|监听|绑定|定为|改为|:|：)\s*"
            r"(\d{2,5})\b",
            re.IGNORECASE,
        ),
    ),
    (
        "阈值",
        re.compile(
            r"(归档阈值|触发阈值|告警阈值|阈值|\bthreshold\b)"
            r"\s*(?:=|为|是|设为|设置为|配置为|定为|调整为|改为|:|：)\s*"
            r"(\d+(?:\.\d+)?(?:\s*(?:%|ms|s|秒|分钟|小时|天|条|次|个))?)",
            re.IGNORECASE,
        ),
    ),
    (
        "批大小",
        re.compile(
            r"(批次大小|批大小|\bbatch[_\s-]?size\b)"
            r"\s*(?:=|为|是|设为|设置为|配置为|定为|调整为|改为|:|：)\s*"
            r"(\d+(?:\s*(?:条|个))?)",
            re.IGNORECASE,
        ),
    ),
    (
        "超时",
        re.compile(
            r"(超时时间|探测超时|默认超时|超时|\btimeout\b)"
            r"\s*(?:=|为|是|设为|设置为|配置为|定为|调整为|改为|:|：)\s*"
            r"(\d+(?:\.\d+)?(?:\s*(?:ms|s|秒|分钟))?)",
            re.IGNORECASE,
        ),
    ),
    (
        "唯一主场",
        re.compile(
            r"(唯一主场|部署宿主机|唯一宿主机|唯一入口)"
            r"\s*(?:=|为|是|设为|定为|位于|部署在|迁至|切换为|改为|:|：)\s*"
            r"([A-Za-z0-9][A-Za-z0-9_.-]{1,39}|[\u4e00-\u9fff][A-Za-z0-9_\u4e00-\u9fff.-]{1,18})",
            re.IGNORECASE,
        ),
    ),
    (
        "主力终端",
        re.compile(
            r"(默认主力终端|主力终端(?:软件)?|默认终端)"
            r"(?:[\u4e00-\u9fff]{0,4})?\s*"
            r"(?:=|为|是|使用|采用|设为|已全面切换为|已切换为|切换为|改用|改为|:|：)\s*"
            r"([A-Za-z0-9][A-Za-z0-9_.-]{1,31})",
            re.IGNORECASE,
        ),
    ),
    (
        "主力编辑器",
        re.compile(
            r"(主力代码编辑器|主力编辑器|默认编辑器)"
            r"(?:[\u4e00-\u9fff]{0,4})?\s*"
            r"(?:=|为|是|使用|采用|设为|已全面切换为|已切换为|切换为|改用|改为|:|：)\s*"
            r"([A-Za-z0-9][A-Za-z0-9_.-]{1,31})",
            re.IGNORECASE,
        ),
    ),
    (
        "默认模型",
        re.compile(
            r"(默认主力模型|主力推理模型|主力模型|默认模型)"
            r"(?:[\u4e00-\u9fff]{0,4})?\s*"
            r"(?:=|为|是|使用|采用|设为|已切换为|切换为|改用|改为|:|：)\s*"
            r"([A-Za-z0-9][A-Za-z0-9_./:-]{1,47})",
            re.IGNORECASE,
        ),
    ),
)
_MULTI_VALUE_JOIN_RE = re.compile(r"^\s*(?:与|和|及|或|/|、|,|\band\b|\bor\b)\s*[A-Za-z0-9]", re.I)


def _normalize_subject_key(topic: str) -> str:
    cleaned = unicodedata.normalize("NFKC", str(topic or "")).strip().casefold()
    cleaned = _PUNCT_SPACE_RE.sub("", cleaned)
    stripped = _TOPIC_META_SUFFIX_RE.sub("", cleaned)
    return stripped or cleaned


def _normalize_exclusive_value(raw_val: str) -> str:
    v = unicodedata.normalize("NFKC", str(raw_val or "")).strip().casefold()
    v = re.sub(r"\s+", "", v).rstrip("。，、；.,;!！")
    m_mem = re.fullmatch(r"(\d+(?:\.\d+)?)(tb|gb|mb|kb|b)", v)
    if m_mem:
        num = float(m_mem.group(1))
        unit = m_mem.group(2)
        mult = {
            "b": 1.0,
            "kb": 1024.0,
            "mb": 1024.0**2,
            "gb": 1024.0**3,
            "tb": 1024.0**4,
        }[unit]
        return f"bytes:{int(round(num * mult))}"
    m_cnt = re.fullmatch(r"(\d+(?:\.\d+)?)(?:条|个|次)", v)
    if m_cnt:
        return m_cnt.group(1)
    m_sec = re.fullmatch(r"(\d+(?:\.\d+)?)(?:s|秒)", v)
    if m_sec:
        return f"sec:{float(m_sec.group(1)):g}"
    return v


def _iso_utc(ts: float | None = None) -> str:
    val = time.time() if ts is None else float(ts)
    return datetime.fromtimestamp(val, UTC).isoformat().replace("+00:00", "Z")


def _normalize_dedupe_text(topic: str, text: str) -> str:
    raw = unicodedata.normalize("NFKC", f"{topic} {text}").casefold()
    return _PUNCT_SPACE_RE.sub("", raw)


def _is_log_or_recap_fact(fact: dict[str, Any]) -> bool:
    """Return True for chronological event logs / raw chat or voice recaps, not distilled facts."""
    category = str(fact.get("category") or "").strip().casefold()
    source = str(fact.get("source") or "").strip().casefold()
    topic = str(fact.get("topic") or "").strip()
    return (
        category == "turn_recap"
        or source in {"minecraft", "voice_companion"}
        or source.startswith("chat:")
        or topic.startswith(("语音伴随:", "语音伴随："))
    )


def _is_explicit_experience_fact(fact: dict[str, Any]) -> bool:
    """Return True for explicitly recorded cross-client experiences not distilled from Layer 0."""
    category = str(fact.get("category") or "").strip().casefold()
    source = str(fact.get("source") or "").strip().casefold()
    return category == "experience" and not source.startswith(("episode:", "events:"))


def _is_valid_superseded_ref(
    sup: str,
    facts_by_id: dict[str, Any],
    self_fact_ids: set[str] | None = None,
) -> bool:
    """Return True when ``sup`` points to a live Zone 2 fact or a verified Zone Self fact."""
    if sup in facts_by_id:
        return True
    if sup.startswith("self:") and self_fact_ids:
        target_id = sup[5:]
        return bool(target_id) and target_id in self_fact_ids
    return False


def _extract_explicit_dates(text: str) -> set[tuple[int | None, int, int]]:
    """Extract explicit calendar dates, expanding short same-month day ranges."""
    raw = str(text or "")
    dates: set[tuple[int | None, int, int]] = set()
    if not raw:
        return dates

    def _add_day_span(year: int | None, month: int, d1: int, d2_raw: str | None) -> None:
        if not (1 <= month <= 12 and 1 <= d1 <= 31):
            return
        dates.add((year, month, d1))
        if d2_raw is not None:
            d2 = int(d2_raw)
            if d1 <= d2 <= 31 and (d2 - d1) <= 14:
                for day in range(d1 + 1, d2 + 1):
                    dates.add((year, month, day))

    masked = list(raw)
    for m in _EXPLICIT_DATE_YMD_RE.finditer(raw):
        _add_day_span(int(m.group(1)), int(m.group(2)), int(m.group(3)), m.group(4))
        for idx in range(m.start(), m.end()):
            masked[idx] = " "

    remainder = "".join(masked)
    for m in _EXPLICIT_DATE_MD_RE.finditer(remainder):
        _add_day_span(None, int(m.group(1)), int(m.group(2)), m.group(3))

    return dates


def _dates_are_disjoint(
    dates1: set[tuple[int | None, int, int]],
    dates2: set[tuple[int | None, int, int]],
) -> bool:
    """Return True when two non-empty explicit date sets share no compatible calendar day."""
    if not dates1 or not dates2:
        return False
    for y1, m1, d1 in dates1:
        for y2, m2, d2 in dates2:
            if m1 == m2 and d1 == d2 and (y1 is None or y2 is None or y1 == y2):
                return False
    return True


def _extract_repo_slugs(text: str) -> set[str]:
    """Extract case-folded `owner/repo` identifiers while filtering URL/path/MIME noise."""
    raw = str(text or "")
    if "/" not in raw:
        return set()
    cleaned = _INLINE_URL_SPAN_RE.sub(" ", raw)
    slugs: set[str] = set()
    for m in _REPO_SLUG_RE.finditer(cleaned):
        owner_cf = m.group(1).casefold()
        repo_cf = m.group(2).casefold()
        if owner_cf in _REPO_SLUG_EXCLUDED_PREFIXES:
            continue
        if len(owner_cf) < 2 or len(repo_cf) < 2:
            continue
        if not any("a" <= ch <= "z" for ch in owner_cf):
            continue
        if not any("a" <= ch <= "z" for ch in repo_cf):
            continue
        if repo_cf.endswith(".git") and len(repo_cf) > 4:
            repo_cf = repo_cf[:-4]
            if len(repo_cf) < 2 or not any("a" <= ch <= "z" for ch in repo_cf):
                continue
        if repo_cf.endswith(_REPO_SLUG_EXCLUDED_FILE_EXTS):
            continue
        slug = f"{owner_cf}/{repo_cf}"
        if slug in _REPO_SLUG_EXCLUDED_PAIRS:
            continue
        slugs.add(slug)
    return slugs


def _load_dismissed_duplicate_pairs(conn: sqlite3.Connection) -> set[tuple[str, str]]:
    """Load canonical `(fact_a, fact_b)` dismissed duplicate pairs from `duplicate_dismissals`."""
    try:
        rows = conn.execute("SELECT fact_a, fact_b FROM duplicate_dismissals").fetchall()
    except sqlite3.OperationalError:
        return set()
    pairs: set[tuple[str, str]] = set()
    for r in rows:
        a = str(r[0] or "").strip()
        b = str(r[1] or "").strip()
        if a and b and a != b:
            pairs.add((a, b) if a < b else (b, a))
    return pairs


def _file_size(path: Path) -> int:
    try:
        return int(path.stat().st_size) if path.exists() and not path.is_symlink() else 0
    except OSError:
        return 0


def _db_file_sizes(db_path: Path) -> dict[str, Any]:
    exists = db_path.exists() and not db_path.is_symlink()
    wal = Path(f"{db_path}-wal")
    shm = Path(f"{db_path}-shm")
    return {
        "path": db_path.name,
        "exists": exists,
        "db_bytes": _file_size(db_path),
        "wal_bytes": _file_size(wal),
        "shm_bytes": _file_size(shm),
    }


def _quick_check_sqlite(db_path: Path, *, root: Path, durable: bool) -> tuple[bool, str]:
    if not db_path.exists():
        return True, "not_created"
    conn: sqlite3.Connection | None = None
    try:
        conn = open_sqlite(db_path, readonly=True, durable=durable, root=root)
        rows = conn.execute("PRAGMA quick_check").fetchall()
        vals = [str(r[0]) for r in rows]
        ok = len(vals) == 1 and vals[0].lower() == "ok"
        return ok, "; ".join(vals) if vals else "empty"
    except Exception as exc:
        return False, f"error:{type(exc).__name__}"
    finally:
        if conn is not None:
            conn.close()


def _parse_zone1_session_scope(
    scope: str, *, archived_owner_legacy: bool = False
) -> dict[str, Any]:
    """Parse canonical Zone 1 scope (`ns:platform:bot_id:kind:conv_id`) into display metadata."""
    raw = str(scope or "").strip()
    parts = raw.split(":")
    raw_platform = ""
    raw_kind = ""
    conv_id = raw
    if len(parts) >= 5:
        raw_platform = parts[1].strip()
        raw_kind = parts[3].strip().lower()
        conv_id = ":".join(parts[4:]).strip() or parts[-1].strip()
    elif len(parts) >= 3 and parts[0].strip().lower() in {"group", "private"}:
        raw_kind = parts[0].strip().lower()
        raw_platform = parts[1].strip()
        conv_id = ":".join(parts[2:]).strip()
    elif len(parts) >= 2:
        raw_platform = parts[1].strip()
        lowered = [p.strip().lower() for p in parts]
        raw_kind = "private" if "private" in lowered else "group"
        conv_id = parts[-1].strip()
    else:
        raw_platform = "session"
        raw_kind = "group"

    plat_low = raw_platform.lower()
    if plat_low in {"onebot", "qq"}:
        platform_label = "QQ"
    elif plat_low in {"telegram", "tg"}:
        platform_label = "Telegram"
    else:
        platform_label = raw_platform or "Session"

    session_kind: Literal["group", "private"] = "private" if raw_kind == "private" else "group"
    kind_label = "私聊" if session_kind == "private" else "群"
    label = f"{platform_label} {kind_label} {conv_id}".strip()
    if archived_owner_legacy:
        label = f"{label} · 归档"
    return {
        "platform": raw_platform or "session",
        "platform_label": platform_label,
        "session_kind": session_kind,
        "kind_label": kind_label,
        "conv_id": conv_id,
        "label": label,
        "archived_owner_legacy": bool(archived_owner_legacy),
        "tags": ["archived_owner_legacy"] if archived_owner_legacy else [],
    }


def _call_store_method(fn: Any, **kwargs: Any) -> Any:
    """Invoke a store method passing only the keyword arguments it declares (or **kwargs)."""
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return fn(**kwargs)
    accepts_varkw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values())
    if accepts_varkw:
        return fn(**kwargs)
    filtered = {k: v for k, v in kwargs.items() if k in sig.parameters}
    return fn(**filtered)


def _extract_lineage_id(item: dict[str, Any]) -> str:
    lid = str(item.get("lineage_id") or "").strip()
    if lid:
        return lid
    meta = item.get("meta")
    if isinstance(meta, dict):
        lid = str(meta.get("lineage_id") or "").strip()
        if lid:
            return lid
    for tg in item.get("tags") or ():
        s = str(tg or "").strip()
        s_low = s.lower()
        for prefix in ("lineage:", "lin:"):
            if s_low.startswith(prefix) and len(s) > len(prefix):
                val = s[len(prefix) :].strip()
                if val:
                    return val
    return ""


_SELF_HOMING_CORE_ENTITIES = frozenset(
    {
        "boiser",
        "哈基米",
        "hakimi",
        "geminy",
        "吉米奈",
        "咕咕噜",
        "咕咕噜·吉米尼·吉米奈",
        "owner",
        "主人",
        "user",
        "用户",
        "助手",
        "assistant",
    }
)


def _compute_self_homing(
    *,
    sf: dict[str, Any],
    lid: str,
    vtier: str,
    nodes_map: dict[str, dict[str, Any]],
    fact_by_lineage: dict[str, list[str]],
    entity_name_to_node: dict[str, str],
    resolver_names: Any,
    topic_by_node: dict[str, list[int]],
    topic_coords: list[list[float]],
    group_count: int,
    topic_centroids: np.ndarray | None,
    fact_mean_vec: np.ndarray | None,
    centroid_dim: int | None,
    basis_2d: np.ndarray | None,
    centroid_mean_vec: np.ndarray | None,
    basis_proj_scale: float,
) -> dict[str, Any]:
    """Read-only Plan A hybrid topic homing projection for a single `self_fact` node.

    Never mutates Zone-2 clustering or persists any links.
    """
    homing_mode = "independent"
    homing_source = "none"
    primary_topic_id: int | None = None
    secondary_topic_id: int | None = None
    topic_affinity_score: float | None = None
    topic_affinity_angle: float | None = None
    semantic_coord: list[float] | None = None

    if group_count <= 0:
        return {
            "homing_mode": homing_mode,
            "homing_source": homing_source,
            "primary_topic_id": primary_topic_id,
            "secondary_topic_id": secondary_topic_id,
            "topic_affinity_score": topic_affinity_score,
            "topic_affinity_angle": topic_affinity_angle,
            "semantic_coord": semantic_coord,
        }

    # Prepare normalized vector & Zone-2-centered unit direction when available
    v_unit: np.ndarray | None = None
    u_s: np.ndarray | None = None
    raw_vec_np = sf.get("vector_np")
    if (
        centroid_dim is not None
        and isinstance(raw_vec_np, np.ndarray)
        and raw_vec_np.ndim == 1
        and len(raw_vec_np) == centroid_dim
    ):
        v64 = np.asarray(raw_vec_np, dtype=np.float64)
        if bool(np.all(np.isfinite(v64))):
            vn = float(np.linalg.norm(v64))
            if math.isfinite(vn) and vn > 1e-8:
                v_unit = v64 / vn
                if fact_mean_vec is not None:
                    shifted_s = v_unit - fact_mean_vec
                    sn_s = float(np.linalg.norm(shifted_s))
                    if math.isfinite(sn_s) and sn_s > 1e-8:
                        u_s = shifted_s / sn_s

    # Signal 1: lineage_id cross-zone projection to active Zone-2 facts
    if lid and topic_by_node:
        lin_votes: Counter[int] = Counter()
        for fnid in fact_by_lineage.get(lid, ()):
            fnode = nodes_map.get(fnid)
            if (
                fnode is None
                or not bool(fnode.get("is_active"))
                or fnode.get("superseded_by") is not None
            ):
                continue
            for rank, gid in enumerate(topic_by_node.get(fnid, ())):
                igid = int(gid)
                if 0 <= igid < group_count:
                    lin_votes[igid] += 2 if rank == 0 else 1
        if lin_votes:
            ranked_lin = sorted(lin_votes, key=lambda g: (-lin_votes[g], g))
            primary_topic_id = ranked_lin[0]
            if len(ranked_lin) > 1:
                secondary_topic_id = ranked_lin[1]
            homing_mode = "homed"
            homing_source = "lineage"
            if (
                topic_centroids is not None
                and u_s is not None
                and 0 <= primary_topic_id < len(topic_centroids)
            ):
                cos_val = float(u_s @ topic_centroids[primary_topic_id])
                topic_affinity_score = (
                    round(max(0.0, min(1.0, cos_val)), 4) if math.isfinite(cos_val) else 1.0
                )
            elif group_count == 1 and v_unit is not None and fact_mean_vec is not None:
                mean_nrm = float(np.linalg.norm(fact_mean_vec))
                if math.isfinite(mean_nrm) and mean_nrm > 1e-8:
                    cos_val = float(v_unit @ (fact_mean_vec / mean_nrm))
                    topic_affinity_score = (
                        round(max(0.0, min(1.0, cos_val)), 4) if math.isfinite(cos_val) else 1.0
                    )
                else:
                    topic_affinity_score = 1.0
            else:
                topic_affinity_score = 1.0

    # Signal 2: Read-only semantic projection onto Zone-2 topic centroids
    if homing_mode != "homed":
        if topic_centroids is not None and u_s is not None and len(topic_centroids) > 0:
            scores = u_s @ topic_centroids.T
            order = sorted(range(len(scores)), key=lambda idx: (-float(scores[idx]), idx))
            best_tid = int(order[0])
            best_sim = float(scores[best_tid])
            if math.isfinite(best_sim):
                threshold = 0.34 if vtier == "self_social" else 0.22
                sec_cand: int | None = None
                if len(order) > 1:
                    s_tid = int(order[1])
                    s_sim = float(scores[s_tid])
                    if math.isfinite(s_sim) and s_sim > 0.0 and s_sim >= 0.55 * best_sim:
                        sec_cand = s_tid
                if best_sim >= threshold:
                    primary_topic_id = best_tid
                    secondary_topic_id = sec_cand
                    topic_affinity_score = round(min(1.0, best_sim), 4)
                    homing_mode = "homed"
                    homing_source = "semantic"
                elif best_sim > 0.05:
                    # Retain weak sector orientation hint for independent Self companion clouds
                    primary_topic_id = best_tid
                    secondary_topic_id = sec_cand
                    topic_affinity_score = round(min(1.0, best_sim), 4)
                elif best_sim > 0.0:
                    topic_affinity_score = round(min(1.0, best_sim), 4)
        elif (
            group_count == 1
            and topic_centroids is None
            and v_unit is not None
            and fact_mean_vec is not None
        ):
            mean_nrm = float(np.linalg.norm(fact_mean_vec))
            if math.isfinite(mean_nrm) and mean_nrm > 1e-8:
                raw_cos = float(v_unit @ (fact_mean_vec / mean_nrm))
                if math.isfinite(raw_cos):
                    if raw_cos >= 0.45 and vtier != "self_social":
                        primary_topic_id = 0
                        topic_affinity_score = round(min(1.0, raw_cos), 4)
                        homing_mode = "homed"
                        homing_source = "semantic"
                    elif raw_cos > 0.05:
                        primary_topic_id = 0
                        topic_affinity_score = round(min(1.0, raw_cos), 4)

    # Signal 3: Non-core Zone-2 entity topic vote fallback
    if homing_mode != "homed" and topic_by_node:
        matched_enids: list[str] = []
        seen_enids: set[str] = set()
        for raw_ent in sf.get("entities") or ():
            ecf = str(raw_ent or "").strip().casefold()
            if not ecf or ecf in _SELF_HOMING_CORE_ENTITIES:
                continue
            canon_cf = ecf
            if isinstance(resolver_names, dict):
                canon = resolver_names.get(ecf)
                if isinstance(canon, str) and canon.strip():
                    canon_cf = canon.strip().casefold()
            if canon_cf in _SELF_HOMING_CORE_ENTITIES:
                continue
            enid = entity_name_to_node.get(ecf) or entity_name_to_node.get(canon_cf)
            if enid is None or enid in seen_enids or enid not in topic_by_node:
                continue
            enode = nodes_map.get(enid)
            if enode is None:
                continue
            emeta = enode.get("meta") if isinstance(enode.get("meta"), dict) else {}
            ename_cf = str(emeta.get("entity_name") or "").strip().casefold()
            if ename_cf in _SELF_HOMING_CORE_ENTITIES:
                continue
            seen_enids.add(enid)
            matched_enids.append(enid)

        if matched_enids:
            ent_votes: Counter[int] = Counter()
            for enid in matched_enids:
                for rank, gid in enumerate(topic_by_node.get(enid, ())):
                    igid = int(gid)
                    if 0 <= igid < group_count:
                        ent_votes[igid] += 2 if rank == 0 else 1
            total_weight = sum(ent_votes.values())
            if total_weight > 0:
                ranked_ent = sorted(ent_votes, key=lambda g: (-ent_votes[g], g))
                top_gid = ranked_ent[0]
                top_weight = ent_votes[top_gid]
                if top_weight / total_weight >= 0.60:
                    primary_topic_id = top_gid
                    secondary_topic_id = ranked_ent[1] if len(ranked_ent) > 1 else None
                    homing_mode = "homed"
                    homing_source = "entity"
                    topic_affinity_score = round(top_weight / total_weight, 4)

    # Sector affinity angle & 2D semantic coordinate in [-1, 1]^2
    if primary_topic_id is not None and 0 <= primary_topic_id < len(topic_coords):
        tx = float(topic_coords[primary_topic_id][0])
        ty = float(topic_coords[primary_topic_id][1])
        if math.hypot(tx, ty) > 1e-6:
            topic_affinity_angle = round(math.atan2(ty, tx), 4)

    if v_unit is not None and topic_coords:
        t_groups: list[int] = []
        if primary_topic_id is not None and 0 <= primary_topic_id < len(topic_coords):
            t_groups.append(primary_topic_id)
        if (
            secondary_topic_id is not None
            and secondary_topic_id != primary_topic_id
            and 0 <= secondary_topic_id < len(topic_coords)
        ):
            t_groups.append(secondary_topic_id)

        topic_part: np.ndarray | None = None
        if t_groups:
            t_weights = np.array(
                [2.0 if rank == 0 else 1.0 for rank in range(len(t_groups))],
                dtype=np.float64,
            )
            t_pts = np.asarray([topic_coords[g] for g in t_groups], dtype=np.float64)
            topic_part = (t_weights[:, None] * t_pts).sum(axis=0) / t_weights.sum()

        global_2d: np.ndarray | None = None
        if basis_2d is not None and u_s is not None and centroid_mean_vec is not None:
            raw_2d = (u_s - centroid_mean_vec) @ basis_2d.T
            if basis_proj_scale > 1e-9:
                global_2d = np.clip((raw_2d / basis_proj_scale) * 0.92, -1.0, 1.0)
            else:
                global_2d = np.zeros(2, dtype=np.float64)

        blended: np.ndarray | None = None
        if topic_part is not None and global_2d is not None:
            blended = 0.64 * topic_part + 0.36 * global_2d
        elif topic_part is not None:
            blended = topic_part
        elif global_2d is not None:
            blended = 0.36 * global_2d

        if blended is not None:
            sx = max(-1.0, min(1.0, float(blended[0])))
            sy = max(-1.0, min(1.0, float(blended[1])))
            if math.isfinite(sx) and math.isfinite(sy):
                semantic_coord = [round(sx, 4) + 0.0, round(sy, 4) + 0.0]

    return {
        "homing_mode": homing_mode,
        "homing_source": homing_source,
        "primary_topic_id": primary_topic_id,
        "secondary_topic_id": secondary_topic_id,
        "topic_affinity_score": topic_affinity_score,
        "topic_affinity_angle": topic_affinity_angle,
        "semantic_coord": semantic_coord,
    }


_SELF_CHANNEL_PREFIX_RE = re.compile(
    r"^(?:\[?(?:B站看片|B站冲浪|B站视频|漫游日记|唱见工坊(?:创作)?|巡游日记|MC[^:：]{0,8})\]?)"
    r"\s*[:：]\s*",
    re.IGNORECASE,
)
_SELF_BRACKET_PREFIX_RE = re.compile(r"^【[^】]{1,12}】\s*")
_SELF_QUOTED_SPAN_RE = re.compile(r"[《「“\"]([^》」”\"\n]{2,18})[》」”\"]")
_SELF_ALNUM_TOKEN_RE = re.compile(
    r"(?<![A-Za-z0-9])(?:\d+[A-Za-z]{1,4}[\u4e00-\u9fff]{2}"
    r"|[A-Za-z][A-Za-z0-9]*(?:[._+-][A-Za-z0-9]+)*"
    r"|\d+[A-Za-z]{1,4})(?![A-Za-z0-9])"
)
_SELF_CJK_VER_RE = re.compile(
    r"([\u4e00-\u4e27\u4e29-\u9fff]{2,6}\d{1,2})"
    r"(?![A-Za-z0-9.%％年月日天周秒分时次个款种柜张层台套位名岁代号届元万亿倍公里米斤克度])"
)
_SELF_TAIL_AUTHOR_RE = re.compile(r"\s*[|｜]\s*[^|｜]{1,24}$")
_SELF_VER_BAD_PREFIX_CHARS = frozenset("一二三四五六七八九十每搞用错让给把被做打看吃去来买找拍")
_SELF_BVID_RE = re.compile(r"^bv[0-9a-z]{8,}$", re.IGNORECASE)
_SELF_OPAQUE_DIGITS_RE = re.compile(r"\d{6,}")

_SELF_CLUSTER_TERM_STOPWORDS = frozenset(
    {
        *_SELF_HOMING_CORE_ENTITIES,
        "bilibili",
        "bilibili_surf",
        "b站",
        "b站看片",
        "b站冲浪",
        "b站视频",
        "看片",
        "视频",
        "up主",
        "up",
        "self",
        "self_personal",
        "self_social",
        "experience",
        "personal",
        "social",
        "surf",
        "patrol",
        "patrol_diary",
        "song_studio",
        "diary",
        "note",
        "event",
        "fact",
        "记忆",
        "自身记忆",
        "个人经历",
        "场域社交",
        "公共经历",
        "公开经历",
        "日常",
        "分享",
        "见闻",
        "冲浪",
        "漫游日记",
        "唱见工坊",
        "巡游日记",
        "world",
        "public",
        "public_experience",
        "general",
        "default",
        "dialogue",
        "chat",
        "record",
        "log",
    }
)

_SELF_EN_STOPWORDS = frozenset(
    {
        "vs",
        "the",
        "and",
        "for",
        "with",
        "from",
        "this",
        "that",
        "what",
        "why",
        "how",
        "are",
        "was",
        "were",
        "has",
        "have",
        "not",
        "but",
        "can",
        "all",
        "its",
        "you",
        "your",
        "our",
        "out",
        "off",
        "into",
        "over",
        "about",
        "more",
        "most",
        "just",
        "only",
        "very",
        "also",
        "here",
        "there",
        "when",
        "where",
        "which",
        "who",
        "http",
        "https",
        "www",
        "com",
        "net",
        "org",
        "html",
        "video",
        "part",
        "vol",
        "ep",
        "bv",
        "av",
        "up",
        "pv",
        "mv",
        "op",
        "ed",
        "hd",
        "uhd",
        "live",
        "new",
        "top",
        "one",
        "two",
        "none",
        "null",
        "true",
        "false",
        "ok",
    }
)

_SELF_CJK_STOPWORDS = frozenset(
    {
        "为什么",
        "为何",
        "怎么样",
        "怎么",
        "怎样",
        "如何",
        "如何评价",
        "什么",
        "如果",
        "假如",
        "到底",
        "我们",
        "你们",
        "他们",
        "它们",
        "大家",
        "自己",
        "一个",
        "这个",
        "那个",
        "这些",
        "那些",
        "真的",
        "居然",
        "竟然",
        "彻底",
        "一下",
        "全球",
        "世界",
        "人类",
        "中国",
        "今天",
        "今年",
        "最近",
        "现在",
        "发现",
        "解析",
        "盘点",
        "复盘",
        "揭秘",
        "真相",
        "体验",
        "版本",
        "第一",
        "第二",
        "第三",
        "小时",
        "分钟",
        "视频",
        "系列",
        "原来",
        "其实",
        "还是",
        "就是",
        "只是",
        "不是",
        "可以",
        "不会",
        "不能",
        "没有",
        "已经",
        "正在",
        "开始",
        "成为",
        "时候",
        "方式",
        "方法",
        "问题",
        "故事",
        "内容",
        "所有",
        "全部",
        "史上",
        "最强",
        "最新",
        "经典",
        "热门",
        "震撼",
        "震惊",
        "信息量",
        "爆炸",
        "夸张",
        "细节",
        "预告",
        "混剪",
        "汇总",
        "整理",
        "首曝",
        "实拍",
        "一口气",
        "看完",
        "带你",
        "聊聊",
        "评价",
        "挑战",
        "对比",
        "标准版",
        "定制",
        "特别篇",
        "深度",
        "硬核",
        "全网",
        "合集",
        "完整版",
        "全集",
        "教程",
        "攻略",
        "测评",
        "评测",
        "实测",
        "开箱",
        "试玩",
        "解读",
        "分析",
        "拆解",
        "讲解",
        "介绍",
        "推荐",
        "分享",
        "全程",
        "高能",
        "离谱",
        "恐怖",
        "吓人",
        "神奇",
        "好玩",
        "好吃",
        "好看",
        "终于",
        "完全",
        "非常",
        "特别",
        "超级",
        "这么",
        "那么",
        "因为",
        "所以",
        "虽然",
        "但是",
        "而且",
        "并且",
        "以及",
        "或者",
        "关于",
        "背后",
        "原因",
        "结果",
        "过程",
        "干货",
        "避坑",
        "指南",
        "总结",
        "回顾",
        "记录",
        "日记",
        "随想",
        "随笔",
        "片段",
        "探秘",
        "探店",
        "深度解析",
        "一口气看完",
    }
)

_SELF_CJK_EDGE_STOPCHARS = frozenset(
    "的了着过吗呢吧啊呀哇哦嘛和与及或跟被把将向从在于对给让是就也都还再又很太更最这那个之其以而但却么啥谁哪怎"
)

_SELF_CJK_SPLIT_RE = re.compile(
    "|".join(
        [
            *[re.escape(w) for w in sorted(_SELF_CJK_STOPWORDS, key=lambda x: (-len(x), x))],
            r"[的了着过吗呢吧啊呀哇哦嘛和与及或跟被把将向从在于对给让丨]+",
            r"[^\u4e00-\u9fff]+",
        ]
    )
)


def _circular_mean_angle(
    angles: Sequence[float],
    weights: Sequence[float] | None = None,
) -> float | None:
    sin_sum = 0.0
    cos_sum = 0.0
    for idx, ang in enumerate(angles):
        if not isinstance(ang, (int, float)) or not math.isfinite(ang):
            continue
        w = 1.0 if weights is None else float(weights[idx])
        if not math.isfinite(w) or w <= 0.0:
            continue
        sin_sum += w * math.sin(float(ang))
        cos_sum += w * math.cos(float(ang))
    if math.hypot(cos_sum, sin_sum) <= 1e-8:
        return None
    return round(math.atan2(sin_sum, cos_sum), 4) + 0.0


def _clean_self_title(raw: str) -> str:
    s = unicodedata.normalize("NFKC", str(raw or "")).strip()
    if not s:
        return ""
    for _ in range(2):
        nxt = _SELF_CHANNEL_PREFIX_RE.sub("", s).strip()
        if nxt == s:
            break
        s = nxt
    nxt = _SELF_BRACKET_PREFIX_RE.sub("", s).strip()
    if len(nxt) >= 2:
        s = nxt
    tail_stripped = _SELF_TAIL_AUTHOR_RE.sub("", s).strip()
    if len(tail_stripped) >= 6:
        s = tail_stripped
    return s


def _is_valid_cjk_phrase(term: str) -> bool:
    if len(term) < 2 or len(term) > 8:
        return False
    if term in _SELF_CJK_STOPWORDS or term in _SELF_CLUSTER_TERM_STOPWORDS:
        return False
    if term[0] in _SELF_CJK_EDGE_STOPCHARS or term[-1] in _SELF_CJK_EDGE_STOPCHARS:
        return False
    return True


def _extract_structured_self_keys(node: dict[str, Any]) -> dict[str, tuple[str, float]]:
    """Extract normalized non-core entities and tags from a `self_fact` node."""
    out: dict[str, tuple[str, float]] = {}
    for field, weight in (("entities", 1.6), ("tags", 1.4)):
        for raw in node.get(field) or ():
            clean = unicodedata.normalize("NFKC", str(raw or "")).strip().lstrip("@#").strip()
            if not clean or len(clean) < 2 or len(clean) > 20:
                continue
            if ":" in clean or "/" in clean or "\\" in clean:
                continue
            if _SELF_OPAQUE_DIGITS_RE.search(clean) or _SELF_BVID_RE.match(clean):
                continue
            key = clean.casefold()
            if (
                key in _SELF_CLUSTER_TERM_STOPWORDS
                or key in _SELF_CJK_STOPWORDS
                or key in _SELF_EN_STOPWORDS
            ):
                continue
            prev = out.get(key)
            if prev is None or weight > prev[1]:
                out[key] = (clean, weight)
    return out


def _extract_text_terms(
    raw_text: str,
    out: dict[str, tuple[str, float]],
    *,
    weight_scale: float = 1.0,
) -> None:
    cleaned = _URL_SPAN_RE.sub(" ", _clean_self_title(raw_text)).strip()
    if not cleaned:
        return

    def _add(term: str, weight: float) -> None:
        key = term.casefold()
        if (
            not key
            or key in _SELF_CLUSTER_TERM_STOPWORDS
            or key in _SELF_CJK_STOPWORDS
            or key in _SELF_EN_STOPWORDS
        ):
            return
        scaled = weight * weight_scale
        prev = out.get(key)
        if prev is None or scaled > prev[1]:
            out[key] = (term, scaled)

    # 1) Quoted spans like 《流浪地球3》 / 「终末地」
    for m in _SELF_QUOTED_SPAN_RE.finditer(cleaned):
        span = m.group(1).strip()
        for part in re.split(r"[:：/｜|·\s]+", span):
            part = part.strip()
            if 2 <= len(part) <= 10 and not _SELF_OPAQUE_DIGITS_RE.search(part):
                if re.fullmatch(r"[\u4e00-\u9fff]+", part) and not _is_valid_cjk_phrase(part):
                    continue
                _add(part, 1.5)

    # 2) Case-preserving English / alphanumeric / mixed proper tokens (GPT-6.3, LPL, 3D打印...)
    for m in _SELF_ALNUM_TOKEN_RE.finditer(cleaned):
        tok = m.group(0).strip("._+-")
        if len(tok) < 2 or len(tok) > 20:
            continue
        if tok.isdigit() or _SELF_OPAQUE_DIGITS_RE.search(tok) or _SELF_BVID_RE.match(tok):
            continue
        # If matched digit+ASCII+2CJK (e.g. 3D打印), drop trailing CJK if stopword/edge-stopchar
        m_mix = re.fullmatch(r"(\d+[A-Za-z]{1,4})([\u4e00-\u9fff]{2})", tok)
        if m_mix:
            cjk_tail = m_mix.group(2)
            if not _is_valid_cjk_phrase(cjk_tail):
                tok = m_mix.group(1)
        _add(tok, 1.35)

    # 3) CJK + short version number tokens (e.g. 流浪地球3, 小米18 — excluding quantifiers/counts)
    for m in _SELF_CJK_VER_RE.finditer(cleaned):
        full_tok = m.group(1)
        m_parts = re.fullmatch(r"([\u4e00-\u9fff]+)(\d{1,2})", full_tok)
        if m_parts:
            cjk_head, ver_num = m_parts.group(1), m_parts.group(2)
            if int(ver_num) <= 0 or int(ver_num) > 20:
                continue
            head_segs = [seg for seg in _SELF_CJK_SPLIT_RE.split(cjk_head) if seg]
            if head_segs:
                tail_seg = head_segs[-1]
                if (
                    2 <= len(tail_seg) <= 6
                    and tail_seg[0] not in _SELF_VER_BAD_PREFIX_CHARS
                    and _is_valid_cjk_phrase(tail_seg)
                ):
                    _add(f"{tail_seg}{ver_num}", 1.30)

    # 4) Meaningful CJK topic segments and 2-4 char phrases
    for seg in _SELF_CJK_SPLIT_RE.split(cleaned):
        seg_len = len(seg)
        if seg_len < 2:
            continue
        if seg_len <= 4:
            if _is_valid_cjk_phrase(seg):
                _add(seg, 1.15)
            for n in range(2, seg_len):
                for i in range(seg_len - n + 1):
                    sub = seg[i : i + n]
                    if _is_valid_cjk_phrase(sub):
                        _add(sub, 0.72)
        else:
            if seg_len <= 6 and _is_valid_cjk_phrase(seg):
                _add(seg, 0.85)
            for n in (2, 3, 4):
                for i in range(seg_len - n + 1):
                    sub = seg[i : i + n]
                    if _is_valid_cjk_phrase(sub):
                        w = 0.88 if (i == 0 or i + n == seg_len) else 0.72
                        _add(sub, w)


def _extract_self_node_terms(node: dict[str, Any]) -> dict[str, tuple[str, float]]:
    terms = _extract_structured_self_keys(node)
    _extract_text_terms(str(node.get("label") or ""), terms, weight_scale=1.0)
    if not terms:
        fallback_body = str(node.get("text") or node.get("preview") or "")[:120]
        _extract_text_terms(fallback_body, terms, weight_scale=0.7)
    return terms


def _name_self_cluster(
    members: Sequence[dict[str, Any]],
    all_ind_members: Sequence[dict[str, Any]],
    *,
    term_cache: dict[str, dict[str, tuple[str, float]]] | None = None,
    global_df: Counter[str] | None = None,
) -> tuple[str, list[str]]:
    """Derive a zero-hardcoding semantic label & top terms for an independent Self cluster."""
    if not members:
        return ("哈基米自身记忆", ["独立记忆"])

    def _get_terms(n: dict[str, Any]) -> dict[str, tuple[str, float]]:
        nid = str(n.get("id") or "")
        if term_cache is not None and nid in term_cache:
            return term_cache[nid]
        extracted = _extract_self_node_terms(n)
        if term_cache is not None and nid:
            term_cache[nid] = extracted
        return extracted

    total_docs = max(1, len(all_ind_members))
    if global_df is None:
        g_df: Counter[str] = Counter()
        for n in all_ind_members:
            for k in _get_terms(n):
                g_df[k] += 1
    else:
        g_df = global_df

    cluster_df: Counter[str] = Counter()
    weight_sums: dict[str, float] = {}
    spellings: dict[str, Counter[str]] = {}
    for n in members:
        for key, (disp, w) in _get_terms(n).items():
            cluster_df[key] += 1
            weight_sums[key] = weight_sums.get(key, 0.0) + w
            spellings.setdefault(key, Counter())[disp] += 1

    def _canonical_display(key: str) -> str:
        counts = spellings.get(key)
        if not counts:
            return key
        return sorted(
            counts.items(),
            key=lambda kv: (-kv[1], -sum(1 for ch in kv[0] if "A" <= ch <= "Z"), kv[0]),
        )[0][0]

    # Pre-ranking exact-coverage substring absorption: e.g. "流浪地球3" suppresses "浪地"/"地球".
    # First mark CJK n-grams whose 1-2 char edge bleeds out of a strictly higher-support CJK term
    # (e.g. "伟达显卡"/"达显卡" bleeding from adjacent "英伟达" into "显卡"), so broken splices
    # neither win nor suppress their clean neighbor word ("显卡").
    avg_weight = {k: weight_sums[k] / cluster_df[k] for k in cluster_df}
    all_keys = list(cluster_df)
    suppressed: set[str] = set()
    member_cleaned_titles = [_clean_self_title(str(n.get("label") or "")) for n in members]
    cjk_all = [k for k in all_keys if len(k) >= 2 and all("\u4e00" <= ch <= "\u9fff" for ch in k)]
    cjk_long = [k for k in cjk_all if len(k) >= 3]
    for k in cjk_long:
        df_k = cluster_df[k]
        head2, tail2 = k[:2], k[-2:]
        for k_hi in cjk_all:
            if k_hi == k or cluster_df[k_hi] <= df_k:
                continue
            if len(k_hi) >= 3 and (k_hi.endswith(head2) or k_hi.startswith(tail2)):
                suppressed.add(k)
                break
            if (
                k[0] == k_hi[-1]
                and cluster_df.get(k[1:], 0) >= df_k
                and any((k_hi + k[1:]) in t for t in member_cleaned_titles)
            ):
                suppressed.add(k)
                break
            if (
                k[-1] == k_hi[0]
                and cluster_df.get(k[:-1], 0) >= df_k
                and any((k[:-1] + k_hi) in t for t in member_cleaned_titles)
            ):
                suppressed.add(k)
                break

    for k_short in all_keys:
        if k_short in suppressed:
            continue
        df_s = cluster_df[k_short]
        w_s = avg_weight[k_short]
        for k_long in all_keys:
            if (
                k_long == k_short
                or k_long in suppressed
                or len(k_long) <= len(k_short)
                or len(k_long) > 8
            ):
                continue
            if k_short not in k_long:
                continue
            df_l = cluster_df[k_long]
            if df_s >= 2:
                if df_l >= df_s:
                    suppressed.add(k_short)
                    break
            elif df_l >= df_s and avg_weight[k_long] >= w_s - 0.15:
                suppressed.add(k_short)
                break

    scored: list[tuple[float, int, int, str, str]] = []
    has_other_docs = total_docs > len(members)
    for key in all_keys:
        if key in suppressed:
            continue
        df_c = cluster_df[key]
        df_g = max(df_c, g_df.get(key, df_c))
        disp = _canonical_display(key)
        idf = math.log(1.0 + total_docs / float(df_g))
        support_mult = 2.5 if df_c >= 2 else 1.0
        w = avg_weight[key]
        len_bonus = 1.08 if (3 <= len(disp) <= 5 and not disp.isascii()) else 1.0
        common_penalty = 0.45 if (has_other_docs and (df_g / float(total_docs)) > 0.65) else 1.0
        score = float(df_c) * support_mult * idf * w * len_bonus * common_penalty
        scored.append((score, df_c, len(disp), key, disp))

    scored.sort(key=lambda item: (-item[0], -item[1], -item[2], item[3]))

    def _shares_cjk_bigram(a: str, b: str) -> bool:
        if len(a) < 2 or len(b) < 2:
            return False
        for i in range(len(a) - 1):
            bg = a[i : i + 2]
            if "\u4e00" <= bg[0] <= "\u9fff" and "\u4e00" <= bg[1] <= "\u9fff" and bg in b:
                return True
        return False

    picked_keys: list[str] = []
    picked_terms: list[str] = []
    for _score, _df_c, _dlen, key, disp in scored:
        if any(key in pk or pk in key or _shares_cjk_bigram(key, pk) for pk in picked_keys):
            continue
        picked_keys.append(key)
        picked_terms.append(disp)
        if len(picked_terms) >= 3:
            break

    if len(picked_terms) >= 2:
        joined = f"{picked_terms[0]} · {picked_terms[1]}"
        label = joined if len(joined) <= 18 else picked_terms[0][:18]
        return (label, picked_terms)
    if len(picked_terms) == 1:
        return (picked_terms[0][:18], picked_terms)

    # Fallback: cleaned compact core of brightest member's title (NEVER hardcoded channel names)
    brightest = sorted(
        members,
        key=lambda n: (
            -int(n.get("heat") or 1),
            0 if n.get("has_public_lens") else 1,
            -float(n.get("created_at") or 0.0),
            str(n.get("raw_id") or n.get("id") or ""),
        ),
    )[0]
    cleaned_title = _clean_self_title(str(brightest.get("label") or ""))
    compact = _condense_session_title(cleaned_title, max_len=16)
    if not compact:
        cleaned_body = _clean_self_title(
            str(brightest.get("text") or brightest.get("preview") or "")
        )
        compact = _condense_session_title(cleaned_body, max_len=16)
    if compact:
        return (compact, [compact])
    return ("独立主题", [])


def _cluster_unit_centroid(
    mat_centered: np.ndarray,
    mat_raw: np.ndarray,
    idxs: Sequence[int],
) -> np.ndarray:
    v = mat_centered[list(idxs)].sum(axis=0)
    nrm = float(np.linalg.norm(v))
    if math.isfinite(nrm) and nrm > 1e-9:
        return v / nrm
    v_raw = mat_raw[list(idxs)].sum(axis=0)
    nrm_raw = float(np.linalg.norm(v_raw))
    if math.isfinite(nrm_raw) and nrm_raw > 1e-9:
        return v_raw / nrm_raw
    return np.zeros(mat_centered.shape[1], dtype=np.float64)


def _compute_self_cluster_angle(
    *,
    s_raw: np.ndarray,
    s_centered: np.ndarray | None = None,
    member_idxs: Sequence[int],
    ind_dim: int,
    topic_centroids: np.ndarray | None,
    fact_mean_vec: np.ndarray | None,
    centroid_dim: int | None,
    topic_coords: list[list[float]],
    basis_2d: np.ndarray | None,
) -> float | None:
    if not member_idxs:
        return None
    raw_mean = s_raw[list(member_idxs)].mean(axis=0)
    raw_nrm = float(np.linalg.norm(raw_mean))
    if not math.isfinite(raw_nrm) or raw_nrm <= 1e-9:
        return None
    c_raw = raw_mean / raw_nrm

    # Prefer domain-debiased cluster direction (relative to independent Self mean) so shared
    # channel style (e.g. Bilibili phrasing) never pulls every thematic cloud into one sector.
    c_theme: np.ndarray | None = None
    if s_centered is not None and len(s_centered) == len(s_raw):
        cent_sum = s_centered[list(member_idxs)].sum(axis=0)
        cent_nrm = float(np.linalg.norm(cent_sum))
        if math.isfinite(cent_nrm) and cent_nrm > 1e-8:
            c_theme = cent_sum / cent_nrm

    if (
        topic_centroids is not None
        and fact_mean_vec is not None
        and topic_coords
        and centroid_dim == ind_dim
        and len(topic_centroids) > 0
    ):
        u_c = c_theme
        if u_c is None:
            shifted = c_raw - fact_mean_vec
            sn = float(np.linalg.norm(shifted))
            if math.isfinite(sn) and sn > 1e-8:
                u_c = shifted / sn
        if u_c is not None:
            scores = u_c @ topic_centroids.T
            order = sorted(range(len(scores)), key=lambda idx: (-float(scores[idx]), idx))
            best_sc = float(scores[order[0]])
            if math.isfinite(best_sc) and best_sc > 0.02:
                cand_angles: list[float] = []
                cand_weights: list[float] = []
                for tid in order[:2]:
                    sc = float(scores[tid])
                    if not math.isfinite(sc) or sc <= 0.0:
                        continue
                    if 0 <= tid < len(topic_coords):
                        tx = float(topic_coords[tid][0])
                        ty = float(topic_coords[tid][1])
                        if math.hypot(tx, ty) > 1e-6:
                            cand_angles.append(math.atan2(ty, tx))
                            cand_weights.append(sc)
                if cand_angles:
                    ang = _circular_mean_angle(cand_angles, cand_weights)
                    if ang is not None:
                        return ang
                    return round(cand_angles[0], 4) + 0.0

    if basis_2d is not None and basis_2d.ndim == 2 and basis_2d.shape == (2, ind_dim):
        proj_vec = c_theme if c_theme is not None else c_raw
        proj = proj_vec @ basis_2d.T
        px, py = float(proj[0]), float(proj[1])
        if math.isfinite(px) and math.isfinite(py) and math.hypot(px, py) > 1e-8:
            return round(math.atan2(py, px), 4) + 0.0

    return None


def _cluster_independent_self_nodes(
    *,
    nodes_map: dict[str, dict[str, Any]],
    self_vec_by_node: dict[str, np.ndarray],
    topic_centroids: np.ndarray | None,
    fact_mean_vec: np.ndarray | None,
    centroid_dim: int | None,
    topic_coords: list[list[float]],
    basis_2d: np.ndarray | None,
) -> None:
    """Cluster independent `self_fact` nodes semantically and auto-name each thematic cloud.

    Strictly read-only w.r.t. Zone-2 `topic_map` and never leaks raw vectors.
    """
    ind_nids: list[str] = []
    for nid in sorted(nodes_map):
        node = nodes_map[nid]
        if node.get("kind") != "self_fact":
            continue
        meta = node.setdefault("meta", {})
        if meta.get("homing_mode") == "homed":
            meta["self_cluster_id"] = None
            meta["self_cluster_label"] = None
            meta["self_cluster_terms"] = []
            meta["self_cluster_angle"] = None
        else:
            ind_nids.append(nid)

    if not ind_nids:
        return

    def _assign_general_fallback(target_nids: Sequence[str]) -> None:
        if not target_nids:
            return
        angles = [
            float(ang)
            for nid in target_nids
            if isinstance((ang := nodes_map[nid]["meta"].get("topic_affinity_angle")), (int, float))
            and math.isfinite(ang)
        ]
        gen_angle = _circular_mean_angle(angles)
        for nid in target_nids:
            meta = nodes_map[nid]["meta"]
            meta["self_cluster_id"] = "self_general"
            meta["self_cluster_label"] = "哈基米自身记忆"
            meta["self_cluster_terms"] = ["独立记忆"]
            meta["self_cluster_angle"] = gen_angle

    valid_ind_vecs: list[tuple[str, np.ndarray]] = []
    dim_counts: Counter[int] = Counter()
    for nid in ind_nids:
        vec = self_vec_by_node.get(nid)
        if (
            isinstance(vec, np.ndarray)
            and vec.ndim == 1
            and len(vec) > 0
            and bool(np.all(np.isfinite(vec)))
        ):
            v64 = np.asarray(vec, dtype=np.float64)
            vn = float(np.linalg.norm(v64))
            if math.isfinite(vn) and vn > 1e-8:
                u = v64 / vn
                valid_ind_vecs.append((nid, u))
                dim_counts[len(u)] += 1

    if not dim_counts:
        _assign_general_fallback(ind_nids)
        return

    ind_dim = max(dim_counts.items(), key=lambda kv: (kv[1], kv[0]))[0]
    ind_vec_pairs = [(nid, u) for nid, u in valid_ind_vecs if len(u) == ind_dim]
    ind_vec_nids = [nid for nid, _ in ind_vec_pairs]
    if len(ind_vec_nids) < 6:
        _assign_general_fallback(ind_nids)
        return

    s_raw = np.stack([u for _, u in ind_vec_pairs], axis=0)
    s_mean = s_raw.mean(axis=0, keepdims=True)
    s_centered = topic_layout.unit(s_raw - s_mean)
    raw_labels, sub_centers = topic_layout._train(s_centered)
    if sub_centers is None or len(sub_centers) < 2:
        _assign_general_fallback(ind_nids)
        return

    cluster_row_idxs: dict[int, list[int]] = {}
    for row_i, cid in enumerate(raw_labels.tolist()):
        cluster_row_idxs.setdefault(int(cid), []).append(row_i)

    # Absorb singletons (min_cluster_size = 2) into highest-cosine sibling cluster
    while len(cluster_row_idxs) > 1:
        singletons = sorted(cid for cid, idxs in cluster_row_idxs.items() if len(idxs) < 2)
        if not singletons:
            break
        s_cid = singletons[0]
        s_cent = _cluster_unit_centroid(s_centered, s_raw, cluster_row_idxs[s_cid])
        best_target = -1
        best_key: tuple[float, int, int] = (-math.inf, -1, 0)
        for o_cid in sorted(cluster_row_idxs):
            if o_cid == s_cid:
                continue
            o_cent = _cluster_unit_centroid(s_centered, s_raw, cluster_row_idxs[o_cid])
            sim = float(s_cent @ o_cent)
            if not math.isfinite(sim):
                sim = -1.0
            cand_key = (sim, len(cluster_row_idxs[o_cid]), -o_cid)
            if best_target == -1 or cand_key > best_key:
                best_key = cand_key
                best_target = o_cid
        if best_target == -1:
            break
        cluster_row_idxs[best_target].extend(cluster_row_idxs.pop(s_cid))

    if len(cluster_row_idxs) < 2:
        _assign_general_fallback(ind_nids)
        return

    # Map semantic clusters -> member node IDs & structured entity/tag vote tables
    cluster_nids: dict[int, list[str]] = {
        cid: [ind_vec_nids[i] for i in idxs] for cid, idxs in cluster_row_idxs.items()
    }
    cluster_struct_counts: dict[int, Counter[str]] = {}
    for cid, c_nids in cluster_nids.items():
        cnt: Counter[str] = Counter()
        for nid in c_nids:
            for key in _extract_structured_self_keys(nodes_map[nid]):
                cnt[key] += 1
        cluster_struct_counts[cid] = cnt

    # Attach non-vector independent nodes sharing non-core entities/tags; rest -> self_general
    ind_vec_set = set(ind_vec_nids)
    general_nids: list[str] = []
    for nid in ind_nids:
        if nid in ind_vec_set:
            continue
        node_keys = _extract_structured_self_keys(nodes_map[nid])
        best_cid: int | None = None
        best_vote_key: tuple[int, int, str] = (0, 0, "")
        if node_keys:
            for cid, c_nids in cluster_nids.items():
                votes = sum(cluster_struct_counts[cid].get(k, 0) for k in node_keys)
                if votes <= 0:
                    continue
                min_raw = min(str(nodes_map[m].get("raw_id") or m) for m in c_nids)
                vkey = (votes, len(c_nids), min_raw)
                if (
                    best_cid is None
                    or vkey[0] > best_vote_key[0]
                    or (vkey[0] == best_vote_key[0] and vkey[1] > best_vote_key[1])
                    or (
                        vkey[0] == best_vote_key[0]
                        and vkey[1] == best_vote_key[1]
                        and vkey[2] < best_vote_key[2]
                    )
                ):
                    best_cid = cid
                    best_vote_key = vkey
        if best_cid is not None:
            cluster_nids[best_cid].append(nid)
        else:
            general_nids.append(nid)

    # Canonical stable ordering: (-len(members), min(raw_id for members))
    ordered_cids = sorted(
        cluster_nids,
        key=lambda cid: (
            -len(cluster_nids[cid]),
            min(str(nodes_map[m].get("raw_id") or m) for m in cluster_nids[cid]),
        ),
    )

    all_ind_nodes = [nodes_map[nid] for nid in ind_nids]
    term_cache: dict[str, dict[str, tuple[str, float]]] = {}
    global_df: Counter[str] = Counter()
    for n in all_ind_nodes:
        extracted = _extract_self_node_terms(n)
        term_cache[str(n.get("id") or "")] = extracted
        for key in extracted:
            global_df[key] += 1

    named_clusters: list[tuple[str, list[str], str, list[str], float | None]] = []
    for idx, cid in enumerate(ordered_cids):
        cluster_id = f"self_topic_{idx}"
        member_nids = cluster_nids[cid]
        member_nodes = [nodes_map[m] for m in member_nids]
        label, terms = _name_self_cluster(
            member_nodes,
            all_ind_nodes,
            term_cache=term_cache,
            global_df=global_df,
        )
        angle = _compute_self_cluster_angle(
            s_raw=s_raw,
            s_centered=s_centered,
            member_idxs=cluster_row_idxs[cid],
            ind_dim=ind_dim,
            topic_centroids=topic_centroids,
            fact_mean_vec=fact_mean_vec,
            centroid_dim=centroid_dim,
            topic_coords=topic_coords,
            basis_2d=basis_2d,
        )
        named_clusters.append((cluster_id, member_nids, label, terms, angle))

    # Disambiguate any accidental label collisions across distinct semantic clusters
    used_labels: set[str] = {item[2].casefold() for item in named_clusters}
    by_label: dict[str, list[int]] = {}
    for pos, item in enumerate(named_clusters):
        by_label.setdefault(item[2].casefold(), []).append(pos)
    for positions in by_label.values():
        if len(positions) < 2:
            continue
        for dup_idx, pos in enumerate(positions):
            cid_s, m_nids, lbl, terms, ang = named_clusters[pos]
            alt_lbl = ""
            for t in terms:
                if t.casefold() not in lbl.casefold():
                    cand = f"{lbl} · {t}"
                    if len(cand) <= 20 and cand.casefold() not in used_labels:
                        alt_lbl = cand
                        break
            if not alt_lbl:
                alt_lbl = f"{lbl} {dup_idx + 1}"
            used_labels.add(alt_lbl.casefold())
            named_clusters[pos] = (cid_s, m_nids, alt_lbl, terms, ang)

    for cluster_id, member_nids, label, terms, angle in named_clusters:
        for nid in member_nids:
            meta = nodes_map[nid]["meta"]
            meta["self_cluster_id"] = cluster_id
            meta["self_cluster_label"] = label
            meta["self_cluster_terms"] = list(terms)
            meta["self_cluster_angle"] = angle

    _assign_general_fallback(general_nids)


def _slice_galaxy_from_full(full_graph: dict[str, Any]) -> dict[str, Any]:
    """Derive a lightweight tier='galaxy' LOD payload from a full constellation graph.

    Never mutates ``full_graph`` or any nested node/edge/conversation/topic_map dict in place.
    """
    full_nodes = full_graph.get("nodes") or []
    full_edges = full_graph.get("edges") or []
    full_conversations = full_graph.get("conversations") or []

    event_by_id: dict[str, dict[str, Any]] = {}
    event_to_conv: dict[str, str] = {}
    conv_member_events: dict[str, list[str]] = {}
    conv_member_seen: dict[str, set[str]] = {}
    ev_idx_by_id: dict[str, int] = {}
    event_births: list[float] = []
    event_issue_indices: list[int] = []
    all_ev_keys: set[str] = set()
    qq_group_ev_keys: set[str] = set()
    full_event_count = 0

    def _register_conv_event(cnid: str, evnid: str) -> None:
        seen = conv_member_seen.setdefault(cnid, set())
        if evnid not in seen:
            seen.add(evnid)
            conv_member_events.setdefault(cnid, []).append(evnid)

    for node in full_nodes:
        if not isinstance(node, dict) or node.get("kind") != "event":
            continue
        ev_idx = full_event_count
        full_event_count += 1
        evnid = str(node.get("id") or "")
        raw_id = str(
            node.get("raw_id")
            or (evnid.removeprefix("event:") if evnid.startswith("event:") else "")
        )
        if raw_id:
            event_by_id[raw_id] = node
            all_ev_keys.add(raw_id)
        if not evnid and raw_id:
            evnid = f"event:{raw_id}"
        if evnid:
            ev_idx_by_id[evnid] = ev_idx
            all_ev_keys.add(evnid)
        if str(node.get("source") or "").strip().lower() == "qq_group":
            if evnid:
                qq_group_ev_keys.add(evnid)
            if raw_id:
                qq_group_ev_keys.add(raw_id)
        event_births.append(
            round(float(node.get("valid_from") or node.get("created_at") or 0.0), 3)
        )
        if node.get("issues"):
            event_issue_indices.append(ev_idx)
        meta = node.get("meta")
        if isinstance(meta, dict):
            ckey = str(meta.get("conversation_key") or "").strip()
            if ckey and evnid:
                cnid = f"conversation:{ckey}"
                event_to_conv[evnid] = cnid
                _register_conv_event(cnid, evnid)

    for convo in full_conversations:
        if not isinstance(convo, dict):
            continue
        cid = str(convo.get("id") or "").strip()
        if not cid:
            continue
        cnid = f"conversation:{cid}"
        for turn in convo.get("turns") or ():
            if not isinstance(turn, dict):
                continue
            for item in (turn, *(turn.get("earlier_replies") or ())):
                if not isinstance(item, dict):
                    continue
                eid = str(item.get("id") or "").strip()
                if eid:
                    evnid = f"event:{eid}"
                    event_to_conv.setdefault(evnid, cnid)
                    _register_conv_event(cnid, evnid)

    kept_ids: set[str] = {
        str(n["id"])
        for n in full_nodes
        if isinstance(n, dict) and n.get("kind") != "event" and "id" in n
    }

    kept_edges: list[dict[str, Any]] = []
    cited_facts_by_conv: dict[str, set[str]] = {}
    seen_projected: set[tuple[str, str]] = set()
    projected_edges: list[dict[str, Any]] = []
    event_only_edges: list[list[int]] = []
    kept_to_event_edges: list[list[Any]] = []

    for edge in full_edges:
        if not isinstance(edge, dict):
            continue
        src = str(edge.get("source") or "")
        dst = str(edge.get("target") or "")
        if src in kept_ids and dst in kept_ids:
            kept_edges.append(dict(edge))
            if (
                edge.get("kind") == "evidence"
                and src.startswith("fact:")
                and dst.startswith("conversation:")
            ):
                cited_facts_by_conv.setdefault(dst, set()).add(src)
                seen_projected.add((src, dst))
            continue
        edge_kind = str(edge.get("kind") or "")
        if edge_kind != "episode_thread":
            edge_meta = edge.get("meta") if isinstance(edge.get("meta"), dict) else {}
            flags = (
                (1 if edge_meta.get("conversation_key") else 0)
                | (
                    2
                    if edge_kind in ("knowledge_evidence", "knowledge_entity", "knowledge_memory")
                    else 0
                )
                | (4 if edge.get("xray_only") else 0)
            )
            if src in ev_idx_by_id and dst in ev_idx_by_id:
                event_only_edges.append([ev_idx_by_id[src], ev_idx_by_id[dst], flags])
            elif src in kept_ids and dst in ev_idx_by_id:
                kept_to_event_edges.append([src, ev_idx_by_id[dst], flags])
            elif dst in kept_ids and src in ev_idx_by_id:
                kept_to_event_edges.append([dst, ev_idx_by_id[src], flags])
        if edge_kind == "evidence" and src in kept_ids and src.startswith("fact:"):
            cnid = event_to_conv.get(dst)
            if cnid and cnid in kept_ids:
                cited_facts_by_conv.setdefault(cnid, set()).add(src)
                pair = (src, cnid)
                if pair not in seen_projected:
                    seen_projected.add(pair)
                    fid = src.removeprefix("fact:")
                    cid = cnid.removeprefix("conversation:")
                    projected_edges.append(
                        {
                            "id": f"proj_ev:{fid}:{cid}",
                            "source": src,
                            "target": cnid,
                            "kind": "evidence",
                            "relation": "evidenced_in",
                            "weight": 0.55,
                            "directed": True,
                            "xray_only": False,
                            "meta": {"projected_conversation": True},
                        }
                    )

    kept_edges.extend(projected_edges)

    degree_counts: dict[str, int] = {}
    for edge in kept_edges:
        if not edge.get("xray_only"):
            src = str(edge.get("source") or "")
            dst = str(edge.get("target") or "")
            degree_counts[src] = degree_counts.get(src, 0) + 1
            degree_counts[dst] = degree_counts.get(dst, 0) + 1

    kept_nodes: list[dict[str, Any]] = []
    by_kind: dict[str, int] = {}
    issue_nodes = 0
    for node in full_nodes:
        if not isinstance(node, dict) or node.get("kind") == "event":
            continue
        copied = dict(node)
        nid = str(copied.get("id") or "")
        if copied.get("kind") == "conversation":
            orig_meta = copied.get("meta") if isinstance(copied.get("meta"), dict) else {}
            copied["meta"] = {
                **orig_meta,
                "cited_fact_ids": sorted(cited_facts_by_conv.get(nid, ())),
            }
        elif copied.get("kind") == "fact":
            ev_ids = copied.get("evidence_event_ids") or ()
            if ev_ids:
                found_ev = 0
                all_qq = True
                for raw_eid in ev_ids:
                    ekey = str(raw_eid)
                    pref = ekey if ekey.startswith("event:") else f"event:{ekey}"
                    if ekey in all_ev_keys or pref in all_ev_keys:
                        found_ev += 1
                        if ekey not in qq_group_ev_keys and pref not in qq_group_ev_keys:
                            all_qq = False
                            break
                if found_ev > 0 and all_qq:
                    orig_meta = copied.get("meta") if isinstance(copied.get("meta"), dict) else {}
                    copied["meta"] = {**orig_meta, "all_qq_group_evidence": True}
        copied["degree"] = degree_counts.get(nid, 0)
        kept_nodes.append(copied)
        k = str(copied.get("kind") or "fact")
        by_kind[k] = by_kind.get(k, 0) + 1
        if copied.get("issues"):
            issue_nodes += 1

    def _enrich_turn(turn: dict[str, Any]) -> dict[str, Any]:
        out_turn = dict(turn)
        ev_node = event_by_id.get(str(turn.get("id") or ""))
        if ev_node is not None:
            if not out_turn.get("preview"):
                raw_preview = str(ev_node.get("preview") or "").strip()
                if raw_preview:
                    out_turn["preview"] = raw_preview[:140]
            if not out_turn.get("text"):
                raw_text = str(ev_node.get("text") or ev_node.get("label") or "").strip()
                if raw_text:
                    out_turn["text"] = raw_text[:100]
        raw_earlier = turn.get("earlier_replies")
        if isinstance(raw_earlier, list):
            out_turn["earlier_replies"] = [
                _enrich_turn(r) if isinstance(r, dict) else r for r in raw_earlier
            ]
        return out_turn

    enriched_conversations: list[dict[str, Any]] = []
    for convo in full_conversations:
        if not isinstance(convo, dict):
            continue
        out_convo = dict(convo)
        raw_turns = convo.get("turns")
        if isinstance(raw_turns, list):
            out_convo["turns"] = [_enrich_turn(t) if isinstance(t, dict) else t for t in raw_turns]
        enriched_conversations.append(out_convo)

    orig_counts = full_graph.get("counts") if isinstance(full_graph.get("counts"), dict) else {}
    counts = {
        **orig_counts,
        "nodes": len(kept_nodes),
        "edges": len(kept_edges),
        "by_kind": by_kind,
        "issue_nodes": issue_nodes,
        "deferred_events": full_event_count,
    }
    expected_node_count = (
        int(full_graph["expected_node_count"])
        if full_graph.get("expected_node_count") is not None
        else len(full_nodes)
    )

    out = dict(full_graph)
    out["tier"] = "galaxy"
    out["checkup_pending"] = bool(
        full_graph.get("checkup_pending", full_graph.get("health_score") is None)
    )
    out["expected_node_count"] = max(len(full_nodes), expected_node_count)
    if isinstance(full_graph.get("summary_counts"), dict):
        out["summary_counts"] = dict(full_graph["summary_counts"])
    if isinstance(full_graph.get("time_range"), dict):
        out["time_range"] = dict(full_graph["time_range"])
    if isinstance(full_graph.get("truncated"), dict):
        out["truncated"] = dict(full_graph["truncated"])
    if isinstance(full_graph.get("stats"), dict):
        out["stats"] = dict(full_graph["stats"])
    out["counts"] = counts
    out["nodes"] = kept_nodes
    out["edges"] = kept_edges
    out["conversations"] = enriched_conversations
    out["deferred_telemetry"] = {
        "event_births": event_births,
        "event_only_edges": event_only_edges,
        "kept_to_event_edges": kept_to_event_edges,
        "event_issue_indices": event_issue_indices,
    }

    raw_tm = full_graph.get("topic_map")
    if isinstance(raw_tm, dict):
        sliced_tm = dict(raw_tm)
        if isinstance(raw_tm.get("topic_affinity"), list):
            sliced_tm["topic_affinity"] = [
                list(row) if isinstance(row, list) else row for row in raw_tm["topic_affinity"]
            ]
        if isinstance(raw_tm.get("topic_coords"), list):
            sliced_tm["topic_coords"] = [
                list(pt) if isinstance(pt, list) else pt for pt in raw_tm["topic_coords"]
            ]
        if isinstance(raw_tm.get("topic_z"), list):
            sliced_tm["topic_z"] = list(raw_tm["topic_z"])
        raw_by_node = raw_tm.get("by_node")
        if isinstance(raw_by_node, dict):
            new_by_node: dict[str, list[int]] = {
                nid: list(groups)
                for nid, groups in raw_by_node.items()
                if nid in kept_ids and isinstance(groups, list)
            }
            for node in kept_nodes:
                if node.get("kind") != "conversation":
                    continue
                cnid = str(node.get("id") or "")
                if cnid in new_by_node and new_by_node[cnid]:
                    continue
                votes: Counter[int] = Counter()
                for evnid in conv_member_events.get(cnid, ()):
                    for rank, gid in enumerate(raw_by_node.get(evnid) or ()):
                        votes[int(gid)] += 2 if rank == 0 else 1
                if not votes:
                    for fnid in sorted(cited_facts_by_conv.get(cnid, ())):
                        for rank, gid in enumerate(raw_by_node.get(fnid) or ()):
                            votes[int(gid)] += 2 if rank == 0 else 1
                if votes:
                    new_by_node[cnid] = sorted(votes, key=lambda g: (-votes[g], g))[:2]
            sliced_tm["by_node"] = new_by_node
        raw_node_coords = raw_tm.get("node_coords")
        if isinstance(raw_node_coords, dict):
            sliced_tm["node_coords"] = {
                nid: list(coords) if isinstance(coords, list) else coords
                for nid, coords in raw_node_coords.items()
                if nid in kept_ids
            }
        raw_node_z = raw_tm.get("node_z")
        if isinstance(raw_node_z, dict):
            sliced_tm["node_z"] = {nid: zval for nid, zval in raw_node_z.items() if nid in kept_ids}
        out["topic_map"] = sliced_tm

    return out


class MemoryDiagnostics:
    """Comprehensive read-only diagnostics + single safe bi-temporal supersede action."""

    def __init__(self, service: Any) -> None:
        self.svc = service
        self.s = service.s
        self.owner = service.owner
        self.world = service.world
        self.sessions = service.sessions
        self.retriever = service.retriever
        self.self_store = getattr(service, "self_store", None)
        self._cache_lock = threading.RLock()
        self._constellation_cache: OrderedDict[tuple[Any, ...], dict[str, Any]] = OrderedDict()
        self._topic_model_cache: OrderedDict[tuple[Any, ...], FittedTopicModel] = OrderedDict()
        self._galaxy_companion_full: OrderedDict[int, tuple[dict[str, Any], dict[str, Any]]] = (
            OrderedDict()
        )
        self._store_sig_cache: dict[str, tuple[tuple[int, ...], Any]] = {}
        self._live_expiry_memo: tuple[int, tuple[int, ...], float, int, float | None] | None = None
        self._constellation_cache_max = 12
        self._topic_model_cache_max = 8

    def invalidate_caches(self) -> None:
        """Clear cached constellation payloads and fitted topic models."""
        with self._cache_lock:
            self._constellation_cache.clear()
            self._topic_model_cache.clear()
            self._galaxy_companion_full.clear()
            self._store_sig_cache.clear()
            self._live_expiry_memo = None

    def get_cached_companion_full(self, galaxy_graph: dict[str, Any]) -> dict[str, Any] | None:
        """Return the cached full constellation paired with ``galaxy_graph``, if present."""
        key = id(galaxy_graph)
        with self._cache_lock:
            entry = self._galaxy_companion_full.get(key)
            if entry is not None and entry[0] is galaxy_graph:
                self._galaxy_companion_full.move_to_end(key)
                return entry[1]
        return None

    @staticmethod
    def _safe_db_fp(path: Path | None) -> tuple[int, ...] | None:
        if path is None:
            return None
        try:
            fp = db_fingerprint(path)
        except (OSError, ValueError):
            return None
        # Opening a WAL-mode DB read-only can create/unlink an empty 0-byte -wal
        # file containing zero frames; treat 0-byte -wal identically to absent -wal
        # so the very first warm cache lookup never misses falsely.
        if fp is not None and len(fp) >= 8 and fp[6] <= 0:
            return (*fp[:5], -1, -1, -1)
        return fp

    # ------------------------------------------------------------------
    # Storage & Client Overview Helpers
    # ------------------------------------------------------------------

    def storage_summary(self) -> dict[str, Any]:
        owner_sz = {**_db_file_sizes(self.owner.db_path), "encrypted": True}
        world_sz = {**_db_file_sizes(self.world.db_path), "encrypted": True}
        knowledge_sz = {**_db_file_sizes(self.s.knowledge_db_path), "encrypted": True}
        self_db_path = getattr(self.s, "self_db_path", None) or (
            self.s.memory_data_dir / "self.sqlite3"
        )
        self_sz = {**_db_file_sizes(self_db_path), "encrypted": True}

        sess_count = 0
        sess_db = 0
        sess_wal = 0
        sess_shm = 0
        if self.sessions.sessions_dir.exists() and not self.sessions.sessions_dir.is_symlink():
            for p in self.sessions.sessions_dir.glob("*.sqlite3"):
                if p.is_symlink():
                    continue
                sess_count += 1
                sz = _db_file_sizes(p)
                sess_db += sz["db_bytes"]
                sess_wal += sz["wal_bytes"]
                sess_shm += sz["shm_bytes"]

        ws_count = 0
        ws_db = 0
        ws_wal = 0
        ws_shm = 0
        ws_dir = self.s.workspaces_dir
        if ws_dir.exists() and not ws_dir.is_symlink():
            for p in ws_dir.glob("*.sqlite3"):
                if p.is_symlink():
                    continue
                ws_count += 1
                sz = _db_file_sizes(p)
                ws_db += sz["db_bytes"]
                ws_wal += sz["wal_bytes"]
                ws_shm += sz["shm_bytes"]

        total_bytes = (
            owner_sz["db_bytes"]
            + owner_sz["wal_bytes"]
            + owner_sz["shm_bytes"]
            + world_sz["db_bytes"]
            + world_sz["wal_bytes"]
            + world_sz["shm_bytes"]
            + knowledge_sz["db_bytes"]
            + knowledge_sz["wal_bytes"]
            + knowledge_sz["shm_bytes"]
            + self_sz["db_bytes"]
            + self_sz["wal_bytes"]
            + self_sz["shm_bytes"]
            + sess_db
            + sess_wal
            + sess_shm
            + ws_db
            + ws_wal
            + ws_shm
        )
        return {
            "data_dir": str(self.s.memory_data_dir),
            "owner": owner_sz,
            "self": self_sz,
            "world": world_sz,
            "knowledge": knowledge_sz,
            "sessions": {
                "count": sess_count,
                "db_bytes": sess_db,
                "wal_bytes": sess_wal,
                "shm_bytes": sess_shm,
            },
            "workspaces": {
                "count": ws_count,
                "db_bytes": ws_db,
                "wal_bytes": ws_wal,
                "shm_bytes": ws_shm,
            },
            "total_bytes": total_bytes,
        }

    def client_activity_detailed(self) -> dict[str, dict[str, Any]]:
        self.owner.initialize()
        base = self.owner.client_activity()
        conn = self.owner._connect(readonly=True)
        try:
            rows = conn.execute(
                "SELECT source_client, COUNT(*) AS total, "
                "COALESCE(SUM(CASE WHEN archive_state='active' THEN 1 ELSE 0 END), 0) AS active "
                "FROM events GROUP BY source_client ORDER BY total DESC"
            ).fetchall()
        finally:
            conn.close()

        out: dict[str, dict[str, Any]] = {}
        for r in rows:
            src = str(r["source_client"])
            act = base.get(src, {})
            out[src] = {
                "badge": source_badge_for(src),
                "count": int(r["total"] or 0),
                "active_count": int(r["active"] or 0),
                "latest_timestamp": act.get("latest_timestamp"),
                "latest_iso": act.get("latest_iso"),
                "latest_tag": act.get("latest_tag", "dialogue"),
            }
        return out

    # ------------------------------------------------------------------
    # Full 8-Category Memory Checkup Engine (100% Read-Only)
    # ------------------------------------------------------------------

    def _preload_self_fact_ids(self) -> set[str]:
        """Read-only preload of Zone Self `self_facts` IDs (never creates `self.sqlite3`)."""
        store = self.self_store
        if store is None:
            return set()
        db_path = getattr(store, "db_path", None)
        if db_path is None:
            return set()
        path = Path(db_path)
        if not path.exists() or path.is_symlink():
            return set()
        conn: sqlite3.Connection | None = None
        try:
            if hasattr(store, "_connect"):
                conn = store._connect(readonly=True)
            else:
                conn = open_sqlite(
                    path,
                    readonly=True,
                    durable=self.s.sqlite_durable,
                    root=self.s.memory_data_dir,
                )
            rows = conn.execute("SELECT id FROM self_facts").fetchall()
            return {str(r[0]) for r in rows if r[0]}
        except (sqlite3.Error, OSError, ValueError):
            return set()
        finally:
            if conn is not None:
                conn.close()

    def run_checkup(self, *, now: float | None = None) -> dict[str, Any]:
        ts = float(self.owner._now() if now is None else now)
        self.owner.initialize()
        self.world.initialize()
        self_fact_ids = self._preload_self_fact_ids()

        conn = self.owner._connect(readonly=True)
        try:
            preloaded_ev = self.owner._preload_fact_evidence(conn)
            facts_raw: list[tuple[dict[str, Any], bytes | None, str]] = []
            for row in conn.execute(
                "SELECT * FROM semantic_facts ORDER BY updated_at DESC"
            ).fetchall():
                item, vec = self.owner._decode_fact_row(
                    conn, row, ts=ts, preloaded_evidence=preloaded_ev
                )
                facts_raw.append((item, vec, str(row["topic_digest"])))

            facts_by_id = {f["id"]: f for f, _, _ in facts_raw}
            active_facts = [(f, v, td) for f, v, td in facts_raw if f["is_active"]]

            dup_check, all_dup_pairs = self._check_duplicate_facts_with_pairs(
                active_facts,
                owner_conn=conn,
                now=ts,
            )
            contradictions = self._detect_contradictions_from_active(
                active_facts,
                duplicate_pairs=all_dup_pairs,
                limit=30,
            )
            dup_check["metrics"]["contradiction_candidates"] = len(contradictions)
            bt_check = self._check_bitemporal_hygiene(
                facts_raw,
                facts_by_id,
                contradictions=contradictions,
                self_fact_ids=self_fact_ids,
            )

            checks = [
                dup_check,
                self._check_fragmented_facts(active_facts),
                self._check_orphan_evidence(conn, facts_by_id),
                self._check_graph_hygiene(conn, facts_by_id, self_fact_ids=self_fact_ids),
                bt_check,
                self._check_embedding_coverage(conn),
                self._check_archive_backlog(ts, owner_conn=conn),
                self._check_storage_security(conn),
            ]
        finally:
            conn.close()

        total_penalty = sum(int(c["score_penalty"]) for c in checks)
        health_score = max(0, min(100, 100 - total_penalty))
        n_ok = sum(1 for c in checks if c["status"] == "ok")
        n_warn = sum(1 for c in checks if c["status"] == "warn")
        n_crit = sum(1 for c in checks if c["status"] == "critical")
        total_issues = sum(int(c["count"]) for c in checks)

        if n_crit > 0 or health_score < 60:
            overall = "critical"
        elif n_warn > 0 or health_score < 85:
            overall = "warn"
        else:
            overall = "healthy"

        return {
            "generated_at": _iso_utc(ts),
            "health_score": health_score,
            "status": overall,
            "summary_counts": {
                "total_checks": len(checks),
                "ok": n_ok,
                "warn": n_warn,
                "critical": n_crit,
                "total_issues": total_issues,
            },
            "metrics": {
                "contradiction_candidates": len(contradictions),
            },
            "contradictions": contradictions,
            "checks": checks,
        }

    @staticmethod
    def _canonical_rank_key(fact: dict[str, Any]) -> tuple[int, int, int, int, float, str]:
        return (
            len(fact.get("evidence_event_ids") or ()),
            int(fact.get("heat") or 0),
            1 if fact.get("vector_kind") == "semantic" else 0,
            len(str(fact.get("text") or "")),
            float(fact.get("updated_at") or 0.0),
            str(fact.get("id") or ""),
        )

    @classmethod
    def _orient_duplicate_pair(
        cls, f1: dict[str, Any], f2: dict[str, Any]
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        n1 = _normalize_dedupe_text(str(f1.get("topic") or ""), str(f1.get("text") or ""))
        n2 = _normalize_dedupe_text(str(f2.get("topic") or ""), str(f2.get("text") or ""))
        if n1 != n2:
            vf1 = float(f1.get("valid_from") or f1.get("updated_at") or 0.0)
            vf2 = float(f2.get("valid_from") or f2.get("updated_at") or 0.0)
            if abs(vf1 - vf2) >= 300.0:
                return (f1, f2) if vf1 > vf2 else (f2, f1)
        if cls._canonical_rank_key(f1) >= cls._canonical_rank_key(f2):
            return (f1, f2)
        return (f2, f1)

    @staticmethod
    def _has_distinct_facet_conflict(f1: dict[str, Any], f2: dict[str, Any], sim: float) -> bool:
        if sim >= 0.96:
            return False
        t1 = str(f1.get("topic") or "").strip().casefold()
        t2 = str(f2.get("topic") or "").strip().casefold()
        if t1 and t1 == t2:
            return False

        full1 = f"{f1.get('topic') or ''} {f1.get('text') or ''}"
        full2 = f"{f2.get('topic') or ''} {f2.get('text') or ''}"

        vers1 = {m.lower() for m in _SEMVER_RE.findall(full1)}
        vers2 = {m.lower() for m in _SEMVER_RE.findall(full2)}
        if (vers1 - vers2) and (vers2 - vers1):
            return True

        prs1 = set(_ISSUE_PR_RE.findall(full1))
        prs2 = set(_ISSUE_PR_RE.findall(full2))
        if (prs1 - prs2) and (prs2 - prs1):
            return True

        repos1 = _extract_repo_slugs(full1)
        repos2 = _extract_repo_slugs(full2)
        if repos1 and repos2 and repos1.isdisjoint(repos2):
            return True

        src1 = str(f1.get("source") or "").strip()
        src2 = str(f2.get("source") or "").strip()
        if src1 and src1 == src2 and src1.startswith("events:raw_") and sim < 0.945:
            return True

        tags1 = {m.lower() for m in _RELEASE_IMAGE_TAG_RE.findall(full1)}
        tags2 = {m.lower() for m in _RELEASE_IMAGE_TAG_RE.findall(full2)}
        if tags1 and tags2 and tags1.isdisjoint(tags2) and sim < 0.95:
            return True

        cat1 = str(f1.get("category") or "").strip().casefold()
        cat2 = str(f2.get("category") or "").strip().casefold()
        exempt_pair = cat1 in _FACET_EXEMPT_CATEGORIES or cat2 in _FACET_EXEMPT_CATEGORIES

        if not exempt_pair and sim < 0.945:
            dates1 = _extract_explicit_dates(full1)
            dates2 = _extract_explicit_dates(full2)
            if _dates_are_disjoint(dates1, dates2):
                return True

        if not exempt_pair and sim < 0.905 and t1 and t2:
            norm_t1 = _PUNCT_SPACE_RE.sub("", unicodedata.normalize("NFKC", t1))
            norm_t2 = _PUNCT_SPACE_RE.sub("", unicodedata.normalize("NFKC", t2))
            subj1 = _normalize_subject_key(t1)
            subj2 = _normalize_subject_key(t2)
            is_substring_or_variant = bool(
                (norm_t1 and norm_t2 and (norm_t1 in norm_t2 or norm_t2 in norm_t1))
                or (
                    subj1
                    and subj2
                    and (
                        subj1 == subj2
                        or (
                            (subj1 in subj2 or subj2 in subj1) and abs(len(subj1) - len(subj2)) <= 3
                        )
                    )
                )
            )
            if not is_substring_or_variant:
                if sim < 0.90 and (
                    (cat1 in _STANDING_RULE_CATEGORIES and cat2 in _EPISODIC_STORY_CATEGORIES)
                    or (cat2 in _STANDING_RULE_CATEGORIES and cat1 in _EPISODIC_STORY_CATEGORIES)
                ):
                    return True
                toks1 = tokenize_cjk_terms(t1)
                toks2 = tokenize_cjk_terms(t2)
                if toks1 and toks2:
                    union_sz = len(toks1 | toks2)
                    topic_jaccard = len(toks1 & toks2) / union_sz if union_sz else 0.0
                    if topic_jaccard < 0.45:
                        return True

        return False

    @staticmethod
    def _has_distinct_subcomponents(full1: str, full2: str) -> bool:
        tiers1 = {m[0] or m[1] for m in _TIER_MARKER_RE.findall(full1)}
        tiers2 = {m[0] or m[1] for m in _TIER_MARKER_RE.findall(full2)}
        if tiers1 and tiers2 and tiers1.isdisjoint(tiers2):
            return True

        zones1 = {z.lower() for z in _ZONE_MARKER_RE.findall(full1)}
        zones2 = {z.lower() for z in _ZONE_MARKER_RE.findall(full2)}
        if zones1 and zones2 and zones1.isdisjoint(zones2):
            return True

        layers1 = set(_LAYER_MARKER_RE.findall(full1))
        layers2 = set(_LAYER_MARKER_RE.findall(full2))
        if layers1 and layers2 and layers1.isdisjoint(layers2):
            return True

        roles1 = {name for name, rx in _SUBCOMPONENT_ROLES if rx.search(full1)}
        roles2 = {name for name, rx in _SUBCOMPONENT_ROLES if rx.search(full2)}
        if roles1 and roles2 and roles1.isdisjoint(roles2):
            return True
        return False

    @staticmethod
    def _extract_polarity_features(
        topic: str, text: str
    ) -> tuple[bool, bool, set[str], set[str], set[str], str, str]:
        full = f"{topic} {text}".strip()
        pos_cues: list[str] = []
        neg_cues: list[str] = []
        cue_clauses: list[str] = []

        for m in _NEG_STATUS_RE.finditer(full):
            neg_cues.append(m.group(0))
            start = max(0, full.rfind("。", 0, m.start()) + 1, full.rfind("，", 0, m.start()) + 1)
            end_cands = [
                idx for idx in (full.find("。", m.end()), full.find("，", m.end())) if idx != -1
            ]
            end = min(end_cands) if end_cands else len(full)
            clause = (full[start : m.start()] + " " + full[m.end() : end]).strip()
            cue_clauses.append(clause)

        for m in _POS_STATUS_RE.finditer(full):
            prefix = full[max(0, m.start() - 8) : m.start()]
            start = max(0, full.rfind("。", 0, m.start()) + 1, full.rfind("，", 0, m.start()) + 1)
            end_cands = [
                idx for idx in (full.find("。", m.end()), full.find("，", m.end())) if idx != -1
            ]
            end = min(end_cands) if end_cands else len(full)
            clause = (full[start : m.start()] + " " + full[m.end() : end]).strip()
            if _NEG_PREFIX_RE.search(prefix):
                neg_cues.append(prefix.strip()[-2:] + m.group(0))
                cue_clauses.append(clause)
            else:
                pos_cues.append(m.group(0))
                cue_clauses.append(clause)

        pos_targets: set[str] = set()
        neg_targets: set[str] = set()
        for m in _NEG_TARGET_RE.finditer(full):
            tgt = m.group(1).strip().casefold()
            if len(tgt) >= 2 and tgt not in _GENERIC_TARGET_STOPWORDS:
                neg_targets.add(tgt)
        for m in _POS_TARGET_RE.finditer(full):
            prefix = full[max(0, m.start() - 6) : m.start()]
            tgt = m.group(1).strip().casefold()
            if len(tgt) < 2 or tgt in _GENERIC_TARGET_STOPWORDS:
                continue
            if _NEG_PREFIX_RE.search(prefix):
                neg_targets.add(tgt)
            else:
                pos_targets.add(tgt)

        clause_tokens = tokenize_cjk_terms(" ".join(cue_clauses)) if cue_clauses else set()
        return (
            bool(pos_cues) and not bool(neg_cues),
            bool(neg_cues) and not bool(pos_cues),
            pos_targets - neg_targets,
            neg_targets - pos_targets,
            clause_tokens,
            pos_cues[0] if pos_cues else "",
            neg_cues[0] if neg_cues else "",
        )

    @staticmethod
    def _extract_exclusive_assignments(topic: str, text: str) -> dict[str, tuple[str, str]]:
        full = f"{topic} ： {text}"
        full_url_spans = [(um.start(), um.end()) for um in _URL_SPAN_RE.finditer(full)]
        out: dict[str, tuple[str, str]] = {}
        for attr_key, rx in _EXCLUSIVE_ATTR_SPECS:
            for m in rx.finditer(full):
                if any(us <= m.start() < ue for us, ue in full_url_spans):
                    continue
                tail = full[m.end() : m.end() + 24]
                if _MULTI_VALUE_JOIN_RE.match(tail):
                    continue
                raw_val = m.group(2).strip().rstrip("。，、；.,;!！")
                norm_val = _normalize_exclusive_value(raw_val)
                if norm_val and len(norm_val) >= 1:
                    out.setdefault(attr_key, (norm_val, raw_val))

        generic_eq_re = re.compile(
            r"(?<![A-Za-z0-9_./:?&-])"
            r"(?P<attr>(?:默认|唯一|最大|最小|主|当前)?"
            r"[\u4e00-\u9fffA-Za-z][A-Za-z0-9_\u4e00-\u9fff-]{1,18})"
            r"(?:\s*(?:=|：|设为|设置为|配置为|定为)\s*|\s*:\s+)"
            r"(?P<val>[A-Za-z0-9][A-Za-z0-9_./:-]{0,39}"
            r"|[\u4e00-\u9fff][A-Za-z0-9_\u4e00-\u9fff.-]{0,18})",
            re.IGNORECASE,
        )
        skip_generic_attrs = {
            "时间",
            "日期",
            "见闻",
            "序号",
            "编号",
            "来源",
            "标签",
            "镜像",
            "容器",
            "分支",
            "提交",
            "主题",
            "摘要",
            "备注",
            "id",
            "seq",
            "batch",
            "step",
            "image",
            "tag",
            "commit",
            "boiser",
            "哈基米",
        }
        text_url_spans = [(um.start(), um.end()) for um in _URL_SPAN_RE.finditer(text)]
        for m in generic_eq_re.finditer(text):
            if any(us <= m.start() < ue for us, ue in text_url_spans):
                continue
            tail = text[m.end() : m.end() + 24]
            if _MULTI_VALUE_JOIN_RE.match(tail):
                continue
            prefix = text[max(0, m.start() - 24) : m.start()]
            if _ARTIFACT_ATTR_PREFIX_RE.search(prefix):
                continue
            raw_attr = unicodedata.normalize("NFKC", m.group("attr")).strip()
            attr_norm = _PUNCT_SPACE_RE.sub("", raw_attr.casefold())
            if len(attr_norm) < 2 or attr_norm in skip_generic_attrs:
                continue
            if any(attr_norm.endswith(_PUNCT_SPACE_RE.sub("", k.casefold())) for k in out):
                continue
            raw_val = m.group("val").strip().rstrip("。，、；.,;!！")
            norm_val = _normalize_exclusive_value(raw_val)
            if norm_val:
                out.setdefault(raw_attr, (norm_val, raw_val))
        return out

    @classmethod
    def _extract_contradiction_signal(
        cls,
        older: dict[str, Any],
        newer: dict[str, Any],
        *,
        shared_entities: Sequence[str] = (),
    ) -> tuple[str, str] | None:
        t1 = str(older.get("topic") or "").strip()
        x1 = str(older.get("text") or "").strip()
        t2 = str(newer.get("topic") or "").strip()
        x2 = str(newer.get("text") or "").strip()
        full1 = f"{t1} {x1}"
        full2 = f"{t2} {x2}"

        if cls._has_distinct_subcomponents(full1, full2):
            return None

        has_cond1 = bool(_CONDITIONAL_QUALIFIER_RE.search(full1))
        has_cond2 = bool(_CONDITIONAL_QUALIFIER_RE.search(full2))

        cat1 = str(older.get("category") or "").strip().casefold()
        cat2 = str(newer.get("category") or "").strip().casefold()
        distinct_milestones = (
            cat1 == "milestone"
            and cat2 == "milestone"
            and _normalize_subject_key(t1) != _normalize_subject_key(t2)
        )

        # (b) Mutually exclusive single-valued assignment on identical subject+attribute cue
        if not (has_cond1 ^ has_cond2) and not distinct_milestones:
            assigns1 = cls._extract_exclusive_assignments(t1, x1)
            assigns2 = cls._extract_exclusive_assignments(t2, x2)
            full1_fold = unicodedata.normalize("NFKC", full1).casefold()
            full2_fold = unicodedata.normalize("NFKC", full2).casefold()
            for attr_key in assigns1:
                if attr_key not in assigns2:
                    continue
                nval1, rval1 = assigns1[attr_key]
                nval2, rval2 = assigns2[attr_key]
                if nval1 == nval2:
                    continue
                r1_fold = unicodedata.normalize("NFKC", rval1).strip().casefold()
                r2_fold = unicodedata.normalize("NFKC", rval2).strip().casefold()
                # Neither fact may list both A and B
                if (r2_fold and r2_fold in full1_fold) or (r1_fold and r1_fold in full2_fold):
                    continue
                return (
                    "exclusive_value",
                    f"单值属性冲突 [{attr_key}]: 旧值 '{rval1}' → 新值 '{rval2}'",
                )

        # (a) Opposing status/polarity without conditional/fallback qualifiers
        if not has_cond1 and not has_cond2:
            p1, n1, pt1, nt1, ct1, pcue1, ncue1 = cls._extract_polarity_features(t1, x1)
            p2, n2, pt2, nt2, ct2, pcue2, ncue2 = cls._extract_polarity_features(t2, x2)

            # Target-bound opposing polarity (e.g. "使用 X" vs "弃用/停用 X")
            pos_to_neg = sorted(pt1 & nt2)
            neg_to_pos = sorted(nt1 & pt2)
            if pos_to_neg and not (pt1 & pt2):
                tgt = pos_to_neg[0]
                return (
                    "polarity",
                    f"状态极性冲突 [{tgt}]: 旧事实启用/使用 '{tgt}' vs 新事实停用/弃用 '{tgt}'",
                )
            if neg_to_pos and not (pt1 & pt2):
                tgt = neg_to_pos[0]
                return (
                    "polarity",
                    f"状态极性冲突 [{tgt}]: 旧事实停用/弃用 '{tgt}' vs 新事实重新启用/使用 '{tgt}'",
                )

            # Clause/subject-level opposing status (e.g. "已启用 / 默认开启" vs "已停用 / 默认关闭")
            if (p1 and n2) or (n1 and p2):
                ent_tokens = {tok for ent in shared_entities for tok in tokenize_cjk_terms(ent)}
                core1 = ct1 - ent_tokens
                core2 = ct2 - ent_tokens
                same_norm_subj = bool(
                    _normalize_subject_key(t1)
                    and _normalize_subject_key(t1) == _normalize_subject_key(t2)
                )
                if core1 and core2:
                    overlap = len(core1 & core2) / max(1, min(len(core1), len(core2)))
                    target_aligned = overlap >= 0.30
                else:
                    target_aligned = same_norm_subj
                if target_aligned:
                    old_cue = pcue1 if p1 else ncue1
                    new_cue = ncue2 if n2 else pcue2
                    subj_lbl = t2 or t1 or (shared_entities[0] if shared_entities else "同主题")
                    return (
                        "polarity",
                        f"状态极性冲突 [{subj_lbl}]: '{old_cue}' → '{new_cue}'",
                    )

        return None

    def _resolve_fact_entity_map(
        self, fact: dict[str, Any], resolver: EntityResolver
    ) -> dict[str, str]:
        """Return {canonical_casefold: canonical_display} for a fact's entities."""
        out: dict[str, str] = {}
        raw_ents = list(fact.get("entities") or ())
        for raw in raw_ents:
            clean = str(raw or "").strip()
            if not clean:
                continue
            canon = resolver._names.get(clean.casefold(), clean)
            out.setdefault(canon.casefold(), canon)
        if not out:
            doc = f"{fact.get('topic') or ''}\n{fact.get('text') or ''}"
            for canon, spellings in resolver._spellings.items():
                if any(_mentioned(sp, doc) for sp in spellings):
                    out.setdefault(canon.casefold(), canon)
        return out

    @staticmethod
    def _orient_chronological_pair(
        f1: dict[str, Any], f2: dict[str, Any]
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        k1 = (
            float(f1.get("valid_from") or 0.0),
            float(f1.get("updated_at") or 0.0),
            float(f1.get("created_at") or 0.0),
            str(f1.get("id") or ""),
        )
        k2 = (
            float(f2.get("valid_from") or 0.0),
            float(f2.get("updated_at") or 0.0),
            float(f2.get("created_at") or 0.0),
            str(f2.get("id") or ""),
        )
        if k2 >= k1:
            return (f1, f2)
        return (f2, f1)

    def detect_fact_contradictions(
        self, *, limit: int = 30, now: float | None = None
    ) -> list[dict[str, Any]]:
        """Detect active, non-duplicate bi-temporal distilled fact contradictions."""
        ts = float(self.owner._now() if now is None else now)
        self.owner.initialize()
        conn = self.owner._connect(readonly=True)
        try:
            preloaded_ev = self.owner._preload_fact_evidence(conn)
            active_facts: list[tuple[dict[str, Any], bytes | None, str]] = []
            for row in conn.execute(
                "SELECT * FROM semantic_facts WHERE superseded_by IS NULL ORDER BY updated_at DESC"
            ).fetchall():
                item, vec = self.owner._decode_fact_row(
                    conn, row, ts=ts, preloaded_evidence=preloaded_ev
                )
                if item["is_active"]:
                    active_facts.append((item, vec, str(row["topic_digest"])))
            _, all_dup_pairs = self._check_duplicate_facts_with_pairs(
                active_facts,
                owner_conn=conn,
                now=ts,
            )
        finally:
            conn.close()

        return self._detect_contradictions_from_active(
            active_facts,
            duplicate_pairs=all_dup_pairs,
            limit=limit,
        )

    def _detect_contradictions_from_active(
        self,
        active_facts: list[tuple[dict[str, Any], bytes | None, str]],
        *,
        duplicate_pairs: set[tuple[str, str]] | None = None,
        limit: int = 30,
    ) -> list[dict[str, Any]]:
        bounded = max(1, int(limit))
        dup_set = duplicate_pairs or set()
        candidates = [
            (fact, vec)
            for fact, vec, _ in active_facts
            if fact.get("is_active") and not _is_log_or_recap_fact(fact)
        ]
        n = len(candidates)
        if n < 2:
            return []

        resolver = EntityResolver(self.s)
        ent_maps: list[dict[str, str]] = [
            self._resolve_fact_entity_map(f, resolver) for f, _ in candidates
        ]
        subj_keys: list[str] = [
            _normalize_subject_key(str(f.get("topic") or "")) for f, _ in candidates
        ]
        topic_tokens: list[frozenset[str]] = [
            frozenset(tokenize_cjk_terms(str(f.get("topic") or ""))) for f, _ in candidates
        ]
        doc_tokens: list[frozenset[str]] = [
            frozenset(tokenize_cjk_terms(f"{f.get('topic') or ''} {f.get('text') or ''}"))
            for f, _ in candidates
        ]
        norm_texts: list[str] = [
            _normalize_dedupe_text(str(f.get("topic") or ""), str(f.get("text") or ""))
            for f, _ in candidates
        ]

        vecs: list[np.ndarray | None] = []
        for _, vec in candidates:
            arr = semantic_blob_to_numpy(vec) if is_semantic_blob(vec) else None
            vecs.append(arr)

        results: list[dict[str, Any]] = []
        for i in range(n):
            fi = candidates[i][0]
            emi = ent_maps[i]
            if not emi:
                continue
            for j in range(i + 1, n):
                fj = candidates[j][0]
                pair_key = (fi["id"], fj["id"]) if fi["id"] <= fj["id"] else (fj["id"], fi["id"])
                if pair_key in dup_set:
                    continue
                if norm_texts[i] and norm_texts[i] == norm_texts[j]:
                    continue

                emj = ent_maps[j]
                shared_keys = sorted(set(emi) & set(emj))
                if not shared_keys:
                    continue
                shared_entities = [emi[k] for k in shared_keys]
                has_specific_entity = any(k not in _ULTRA_GENERIC_ENTITIES for k in shared_keys)

                t_i, t_j = topic_tokens[i], topic_tokens[j]
                t_union = len(t_i | t_j)
                topic_jaccard = (len(t_i & t_j) / t_union) if t_union else 0.0
                same_subj = bool(subj_keys[i] and subj_keys[i] == subj_keys[j])
                topic_sim = 1.0 if same_subj else topic_jaccard

                if not has_specific_entity and topic_sim < 0.50:
                    continue

                d_i, d_j = doc_tokens[i], doc_tokens[j]
                d_union = len(d_i | d_j)
                d_min = min(len(d_i), len(d_j))
                lex_jaccard = (len(d_i & d_j) / d_union) if d_union else 0.0
                lex_overlap = max(
                    lex_jaccard,
                    (len(d_i & d_j) / d_min) if d_min else 0.0,
                )

                vi, vj = vecs[i], vecs[j]
                if vi is not None and vj is not None and vi.shape == vj.shape:
                    vec_sim = max(0.0, min(1.0, float(np.dot(vi, vj))))
                else:
                    vec_sim = 0.0

                older, newer = self._orient_chronological_pair(fi, fj)
                assigns_old = self._extract_exclusive_assignments(
                    str(older.get("topic") or ""), str(older.get("text") or "")
                )
                assigns_new = self._extract_exclusive_assignments(
                    str(newer.get("topic") or ""), str(newer.get("text") or "")
                )
                same_attr = bool(set(assigns_old) & set(assigns_new)) and (
                    same_subj or topic_sim >= 0.35 or lex_overlap >= 0.35
                )

                if not (
                    same_subj
                    or same_attr
                    or (vec_sim >= 0.72 and lex_overlap >= 0.35)
                    or (topic_sim >= 0.50 and lex_overlap >= 0.35)
                ):
                    continue

                signal = self._extract_contradiction_signal(
                    older, newer, shared_entities=shared_entities
                )
                if signal is None:
                    continue

                conflict_kind, conflict_detail = signal
                combined_sim = round(
                    float(min(1.0, max(vec_sim, lex_jaccard, topic_sim * 0.85))), 4
                )
                results.append(
                    {
                        "older_fact": older,
                        "newer_fact": newer,
                        "canonical_fact": newer,
                        "duplicate_fact": older,
                        "shared_entities": shared_entities,
                        "conflict_kind": conflict_kind,
                        "conflict_detail": conflict_detail,
                        "similarity": combined_sim,
                    }
                )

        results.sort(
            key=lambda item: (
                -float(item["similarity"]),
                -float(item["newer_fact"].get("valid_from") or 0.0),
                str(item["newer_fact"].get("id") or ""),
                str(item["older_fact"].get("id") or ""),
            )
        )
        return results[:bounded]

    def _load_dismissed_pairs_readonly(
        self, owner_conn: sqlite3.Connection | None = None
    ) -> set[tuple[str, str]]:
        if owner_conn is not None:
            return _load_dismissed_duplicate_pairs(owner_conn)
        db_path = getattr(self.owner, "db_path", None)
        if db_path is not None and (not Path(db_path).exists() or Path(db_path).is_symlink()):
            return set()
        conn: sqlite3.Connection | None = None
        try:
            conn = self.owner._connect(readonly=True)
            return _load_dismissed_duplicate_pairs(conn)
        except (sqlite3.Error, OSError, ValueError):
            return set()
        finally:
            if conn is not None:
                conn.close()

    def _check_duplicate_facts(
        self,
        active_facts: list[tuple[dict[str, Any], bytes | None, str]],
        *,
        dismissed_pairs: set[tuple[str, str]] | None = None,
        owner_conn: sqlite3.Connection | None = None,
        now: float | None = None,
    ) -> dict[str, Any]:
        report, _ = self._check_duplicate_facts_with_pairs(
            active_facts,
            dismissed_pairs=dismissed_pairs,
            owner_conn=owner_conn,
            now=now,
        )
        return report

    def _check_duplicate_facts_with_pairs(
        self,
        active_facts: list[tuple[dict[str, Any], bytes | None, str]],
        *,
        dismissed_pairs: set[tuple[str, str]] | None = None,
        owner_conn: sqlite3.Connection | None = None,
        now: float | None = None,
    ) -> tuple[dict[str, Any], set[tuple[str, str]]]:
        eff_dismissed = (
            self._load_dismissed_pairs_readonly(owner_conn=owner_conn)
            if dismissed_pairs is None
            else {(a, b) if a < b else (b, a) for a, b in dismissed_pairs if a and b and a != b}
        )
        candidate_facts = [entry for entry in active_facts if not _is_log_or_recap_fact(entry[0])]
        skipped_log_recap = len(active_facts) - len(candidate_facts)
        n = len(candidate_facts)
        # Track best duplicate match per duplicate_fact_id so each dup appears at most once
        best_match: dict[str, tuple[float, str, dict[str, Any], dict[str, Any]]] = {}
        all_dup_pairs: set[tuple[str, str]] = set()
        skipped_dismissed: set[tuple[str, str]] = set()

        def _record_pair(
            f1: dict[str, Any], f2: dict[str, Any], sim: float, match_type: str
        ) -> None:
            pair_key = (f1["id"], f2["id"]) if f1["id"] <= f2["id"] else (f2["id"], f1["id"])
            if pair_key in eff_dismissed:
                skipped_dismissed.add(pair_key)
                return
            all_dup_pairs.add(pair_key)
            canon, dup = self._orient_duplicate_pair(f1, f2)
            prev = best_match.get(dup["id"])
            if prev is None or sim > prev[0]:
                best_match[dup["id"]] = (sim, match_type, canon, dup)

        def _is_contradicting_pair(f1: dict[str, Any], f2: dict[str, Any]) -> bool:
            older, newer = self._orient_chronological_pair(f1, f2)
            return self._extract_contradiction_signal(older, newer) is not None

        # 1. Exact normalized duplicates (O(N))
        by_norm: dict[str, list[dict[str, Any]]] = {}
        for fact, _, _ in candidate_facts:
            norm = _normalize_dedupe_text(fact["topic"], fact["text"])
            if norm:
                by_norm.setdefault(norm, []).append(fact)
        for group in by_norm.values():
            if len(group) > 1:
                ordered = sorted(group, key=self._canonical_rank_key, reverse=True)
                canon = ordered[0]
                for dup in ordered[1:]:
                    _record_pair(canon, dup, 1.0, "exact")

        # 2. Semantic vector cosine similarity (vectorized NumPy dot product)
        sem_entries: list[tuple[dict[str, Any], np.ndarray]] = []
        for fact, vec, _ in candidate_facts:
            if is_semantic_blob(vec):
                arr = semantic_blob_to_numpy(vec)
                if arr is not None:
                    sem_entries.append((fact, arr))
        if len(sem_entries) >= 2:
            dim = int(sem_entries[0][1].shape[0])
            aligned = [(f, a) for f, a in sem_entries if a.shape[0] == dim]
            if len(aligned) >= 2:
                dup_same_topic_cos = doc_doc_cos_threshold(0.86, self.s.embedding_model)
                dup_any_topic_cos = doc_doc_cos_threshold(0.90, self.s.embedding_model)
                mat = np.vstack([a for _, a in aligned]).astype(np.float32, copy=False)
                sim_mat = mat @ mat.T
                m = len(aligned)
                for i in range(m):
                    fi = aligned[i][0]
                    ti = fi["topic"].strip().casefold()
                    for j in range(i + 1, m):
                        sim = float(sim_mat[i, j])
                        if sim < dup_same_topic_cos:
                            continue
                        fj = aligned[j][0]
                        same_topic = bool(ti and ti == fj["topic"].strip().casefold())
                        if sim >= dup_any_topic_cos or (same_topic and sim >= dup_same_topic_cos):
                            if self._has_distinct_facet_conflict(fi, fj, sim):
                                continue
                            if _is_contradicting_pair(fi, fj):
                                continue
                            _record_pair(fi, fj, min(1.0, sim), "semantic")

        # 3. Lexical Jaccard overlap using inverted index for speed
        term_sets: list[frozenset[str]] = []
        inv_idx: dict[str, list[int]] = {}
        for idx, (fact, _, _) in enumerate(candidate_facts):
            ts_set = frozenset(tokenize_cjk_terms(f"{fact['topic']} {fact['text']}"))
            term_sets.append(ts_set)
            if len(ts_set) >= 4:
                for tok in ts_set:
                    bucket = inv_idx.setdefault(tok, [])
                    if len(bucket) < 120:
                        bucket.append(idx)

        seen_pairs: set[tuple[int, int]] = set()
        for idx in range(n):
            t_i = term_sets[idx]
            if len(t_i) < 4:
                continue
            cand_counts: dict[int, int] = {}
            for tok in t_i:
                for j in inv_idx.get(tok, ()):
                    if j > idx:
                        cand_counts[j] = cand_counts.get(j, 0) + 1
            for j, shared in cand_counts.items():
                if shared < 3 or (idx, j) in seen_pairs:
                    continue
                seen_pairs.add((idx, j))
                t_j = term_sets[j]
                if len(t_j) < 4:
                    continue
                union_sz = len(t_i | t_j)
                jaccard = shared / union_sz if union_sz else 0.0
                if jaccard >= 0.78:
                    fi_lex = candidate_facts[idx][0]
                    fj_lex = candidate_facts[j][0]
                    if self._has_distinct_facet_conflict(fi_lex, fj_lex, jaccard):
                        continue
                    if _is_contradicting_pair(fi_lex, fj_lex):
                        continue
                    _record_pair(fi_lex, fj_lex, jaccard, "lexical")

        items = [
            {
                "duplicate_fact_id": dup["id"],
                "canonical_fact_id": canon["id"],
                "similarity": round(float(sim), 4),
                "match_type": mtype,
                "duplicate_topic": dup["topic"],
                "duplicate_text": dup["text"],
                "canonical_topic": canon["topic"],
                "canonical_text": canon["text"],
                "duplicate_heat": dup["heat"],
                "canonical_heat": canon["heat"],
                "duplicate_evidence_count": len(dup["evidence_event_ids"]),
                "canonical_evidence_count": len(canon["evidence_event_ids"]),
            }
            for sim, mtype, canon, dup in sorted(
                best_match.values(), key=lambda x: x[0], reverse=True
            )
        ]

        dismissed_items = self.list_dismissed_duplicates(limit=100, owner_conn=owner_conn, now=now)
        cnt = len(items)
        status = "ok" if cnt == 0 else "warn"
        penalty = min(15, cnt * 3)
        skipped_note = (
            f"（已跳过 {skipped_log_recap} 条日志/会话流水记录，不参与去重合并）"
            if skipped_log_recap > 0
            else ""
        )
        dismissed_note = (
            f"（已忽略 {len(skipped_dismissed)} 对人工确认双有效的事实）"
            if skipped_dismissed
            else ""
        )
        return {
            "id": "duplicate_facts",
            "title": "重复语义事实检测",
            "category": "quality",
            "status": status,
            "severity": "info" if cnt == 0 else "warn",
            "count": cnt,
            "score_penalty": penalty,
            "summary": (
                f"未发现重复活跃语义事实。{skipped_note}{dismissed_note}"
                if cnt == 0
                else (
                    f"发现 {cnt} 条高度相似或完全重复的活跃语义事实，"
                    f"可安全执行合并标记过时（不触碰 Layer 0 原话）。"
                    f"{skipped_note}{dismissed_note}"
                )
            ),
            "metrics": {
                "active_facts_scanned": n,
                "skipped_log_recap_facts": skipped_log_recap,
                "duplicate_pairs": cnt,
                "dismissed_pairs": len(dismissed_items),
                "dismissed_pairs_skipped": len(skipped_dismissed),
            },
            "items": items[:100],
            "dismissed_items": dismissed_items,
            "can_autofix": cnt > 0,
        }, all_dup_pairs

    def _check_fragmented_facts(
        self, active_facts: list[tuple[dict[str, Any], bytes | None, str]]
    ) -> dict[str, Any]:
        items: list[dict[str, Any]] = []
        for fact, _, _ in active_facts:
            txt = str(fact.get("text") or "").strip()
            topic = str(fact.get("topic") or "").strip()
            reasons: list[str] = []
            if len(txt) < 12:
                reasons.append("too_short")
            if not topic:
                reasons.append("empty_topic")
            if txt.casefold() in _LOW_VALUE_TEXTS or len(tokenize_cjk_terms(txt)) < 2:
                reasons.append("low_value")
            if reasons:
                items.append(
                    {
                        "fact_id": fact["id"],
                        "topic": topic,
                        "text": txt,
                        "category": fact["category"],
                        "text_length": len(txt),
                        "reasons": reasons,
                        "updated_at": fact["updated_at"],
                    }
                )
        cnt = len(items)
        status = "ok" if cnt == 0 else "warn"
        penalty = min(10, cnt * 2)
        return {
            "id": "fragmented_facts",
            "title": "碎片化 / 低价值事实",
            "category": "quality",
            "status": status,
            "severity": "info" if cnt == 0 else "warn",
            "count": cnt,
            "score_penalty": penalty,
            "summary": (
                "所有活跃语义事实内容完整、信息量充足。"
                if cnt == 0
                else f"发现 {cnt} 条过短（<12字）、缺少主题或低信息量的活跃事实。"
            ),
            "metrics": {"active_facts_scanned": len(active_facts), "fragmented_count": cnt},
            "items": items[:100],
            "can_autofix": False,
        }

    def _check_orphan_evidence(
        self, conn: sqlite3.Connection, facts_by_id: dict[str, dict[str, Any]]
    ) -> dict[str, Any]:
        event_ids = {str(r[0]) for r in conn.execute("SELECT id FROM events").fetchall()}
        items: list[dict[str, Any]] = []
        missing_fact_refs = 0
        missing_ep_refs = 0
        empty_ev_facts = 0
        exempt_empty_ev_facts = 0
        exempt_experience_empty_ev_facts = 0

        for r in conn.execute("SELECT fact_id, event_id FROM fact_evidence").fetchall():
            fid = str(r["fact_id"])
            ev_id = str(r["event_id"])
            if ev_id not in event_ids:
                missing_fact_refs += 1
                fact = facts_by_id.get(fid)
                items.append(
                    {
                        "kind": "missing_event_ref_fact",
                        "fact_id": fid,
                        "event_id": ev_id,
                        "topic": fact["topic"] if fact else "",
                        "detail": f"fact_evidence 引用了不存在的 Layer 0 event '{ev_id}'",
                    }
                )

        for r in conn.execute("SELECT episode_id, event_id FROM episode_evidence").fetchall():
            ep_id = str(r["episode_id"])
            ev_id = str(r["event_id"])
            if ev_id not in event_ids:
                missing_ep_refs += 1
                items.append(
                    {
                        "kind": "missing_event_ref_episode",
                        "episode_id": ep_id,
                        "event_id": ev_id,
                        "detail": f"episode_evidence 引用了不存在的 Layer 0 event '{ev_id}'",
                    }
                )

        for fact in facts_by_id.values():
            if fact["is_active"] and not fact["evidence_event_ids"]:
                if _is_log_or_recap_fact(fact):
                    exempt_empty_ev_facts += 1
                    continue
                if _is_explicit_experience_fact(fact):
                    exempt_experience_empty_ev_facts += 1
                    continue
                empty_ev_facts += 1
                items.append(
                    {
                        "kind": "fact_empty_evidence",
                        "fact_id": fact["id"],
                        "topic": fact["topic"],
                        "detail": "活跃语义事实缺少 Layer 0 原话证据溯源 (evidence_event_ids 为空)",
                    }
                )

        broken_total = missing_fact_refs + missing_ep_refs
        cnt = len(items)
        if broken_total >= 5:
            status = "critical"
            severity = "critical"
        elif cnt > 0:
            status = "warn"
            severity = "warn"
        else:
            status = "ok"
            severity = "info"

        penalty = min(15, broken_total * 4 + min(6, empty_ev_facts))
        exempt_parts: list[str] = []
        if exempt_empty_ev_facts > 0:
            exempt_parts.append(f"{exempt_empty_ev_facts} 条日志/会话流水记录")
        if exempt_experience_empty_ev_facts > 0:
            exempt_parts.append(f"{exempt_experience_empty_ev_facts} 条主动写入经验记录")
        exempt_note = (
            f"（另有 {'、'.join(exempt_parts)}已豁免原话证据校验）" if exempt_parts else ""
        )
        return {
            "id": "orphan_evidence",
            "title": "证据链溯源完整性",
            "category": "integrity",
            "status": status,
            "severity": severity,
            "count": cnt,
            "score_penalty": penalty,
            "summary": (
                f"所有提炼语义事实与情景均具备完整的 Layer 0 证据链引用。{exempt_note}"
                if cnt == 0
                else (
                    f"发现 {broken_total} 处断链事件引用"
                    f"（事实 {missing_fact_refs} / 情景 {missing_ep_refs}），"
                    f"另有 {empty_ev_facts} 条提炼语义事实未绑定原话证据。{exempt_note}"
                )
            ),
            "metrics": {
                "missing_fact_evidence_refs": missing_fact_refs,
                "missing_episode_evidence_refs": missing_ep_refs,
                "active_facts_without_evidence": empty_ev_facts,
                "exempt_log_recap_facts_without_evidence": exempt_empty_ev_facts,
                "exempt_experience_facts_without_evidence": exempt_experience_empty_ev_facts,
            },
            "items": items[:100],
            "can_autofix": False,
        }

    def _check_graph_hygiene(
        self,
        conn: sqlite3.Connection,
        facts_by_id: dict[str, dict[str, Any]],
        *,
        self_fact_ids: set[str] | None = None,
    ) -> dict[str, Any]:
        eff_self_ids = self._preload_self_fact_ids() if self_fact_ids is None else self_fact_ids
        items: list[dict[str, Any]] = []
        orphan_entities = 0
        inactive_entities = 0
        historical_superseded_entities = 0
        broken_links = 0
        self_loops = 0
        stale_links = 0

        for r in conn.execute("SELECT fact_id, entity_norm FROM fact_entities").fetchall():
            fid = str(r["fact_id"])
            enorm = str(r["entity_norm"])
            fact = facts_by_id.get(fid)
            if fact is None:
                orphan_entities += 1
                items.append(
                    {
                        "kind": "orphan_entity_missing_fact",
                        "fact_id": fid,
                        "entity_norm": enorm[:16],
                        "detail": f"fact_entities 指向不存在的事实 '{fid}'",
                    }
                )
            elif not fact["is_active"]:
                sup = fact.get("superseded_by")
                if (
                    sup is not None
                    and sup != fid
                    and _is_valid_superseded_ref(str(sup), facts_by_id, eff_self_ids)
                ):
                    historical_superseded_entities += 1
                else:
                    inactive_entities += 1
                    items.append(
                        {
                            "kind": "inactive_fact_entity",
                            "fact_id": fid,
                            "entity_norm": enorm[:16],
                            "topic": fact["topic"],
                            "detail": f"fact_entities 关联到已过时/非活跃事实 '{fid}'",
                        }
                    )

        for r in conn.execute("SELECT src_id, dst_id, relation, weight FROM fact_links").fetchall():
            src = str(r["src_id"])
            dst = str(r["dst_id"])
            rel = str(r["relation"])
            src_f = facts_by_id.get(src)
            dst_f = facts_by_id.get(dst)
            if src == dst:
                self_loops += 1
                items.append(
                    {
                        "kind": "self_loop_link",
                        "src_id": src,
                        "dst_id": dst,
                        "relation": rel,
                        "detail": f"fact_links 存在自环边 '{src}' -> '{dst}'",
                    }
                )
            elif src_f is None or dst_f is None:
                broken_links += 1
                items.append(
                    {
                        "kind": "broken_link_missing_fact",
                        "src_id": src,
                        "dst_id": dst,
                        "relation": rel,
                        "detail": f"fact_links 边 ({src} -[{rel}]-> {dst}) 存在缺失节点",
                    }
                )
            elif rel != "supersedes" and (not src_f["is_active"] or not dst_f["is_active"]):
                stale_links += 1
                items.append(
                    {
                        "kind": "stale_link_inactive_fact",
                        "src_id": src,
                        "dst_id": dst,
                        "relation": rel,
                        "detail": f"非 supersedes 关联边 ({src} -[{rel}]-> {dst}) 连接了非活跃事实",
                    }
                )

        severe = orphan_entities + broken_links + self_loops
        cnt = len(items)
        status = "ok" if cnt == 0 else "warn"
        penalty = min(10, severe * 3 + min(4, inactive_entities + stale_links))
        hist_note = (
            f"（另有 {historical_superseded_entities} 条已取代事实的历史实体索引，"
            "保留用于双时态 as_of 图谱回溯）"
            if historical_superseded_entities > 0
            else ""
        )
        return {
            "id": "graph_hygiene",
            "title": "1-Hop 实体与图谱健康度",
            "category": "graph",
            "status": status,
            "severity": "info" if cnt == 0 else "warn",
            "count": cnt,
            "score_penalty": penalty,
            "summary": (
                f"实体索引与显式图谱边全部健康有效。{hist_note}"
                if cnt == 0
                else (
                    f"发现 {severe} 处孤立/断链图谱记录"
                    f"（孤立实体 {orphan_entities}、断链边 {broken_links}、自环 {self_loops}），"
                    f"另有 {inactive_entities + stale_links} 处关联非活跃节点。{hist_note}"
                )
            ),
            "metrics": {
                "orphan_entities": orphan_entities,
                "inactive_fact_entities": inactive_entities,
                "historical_superseded_fact_entities": historical_superseded_entities,
                "broken_links": broken_links,
                "self_loops": self_loops,
                "stale_links": stale_links,
            },
            "items": items[:100],
            "can_autofix": False,
        }

    def _check_bitemporal_hygiene(
        self,
        facts_raw: list[tuple[dict[str, Any], bytes | None, str]],
        facts_by_id: dict[str, dict[str, Any]],
        *,
        contradictions: Sequence[dict[str, Any]] = (),
        self_fact_ids: set[str] | None = None,
    ) -> dict[str, Any]:
        eff_self_ids = self._preload_self_fact_ids() if self_fact_ids is None else self_fact_ids
        items: list[dict[str, Any]] = []
        broken_refs = 0
        cross_zone_self_supersedes = 0
        cycles = 0
        inverted_windows = 0
        missing_valid_until = 0
        conflicting_topics = 0
        skipped_log_recap = 0

        reported_cycle_nodes: set[str] = set()
        active_by_topic: dict[str, list[dict[str, Any]]] = {}

        for fact, _, _ in facts_raw:
            fid = fact["id"]
            sup = fact["superseded_by"]
            v_from = float(fact["valid_from"])
            v_until = fact["valid_until"]

            if v_until is not None and float(v_until) < v_from:
                inverted_windows += 1
                items.append(
                    {
                        "kind": "inverted_validity_window",
                        "fact_id": fid,
                        "topic": fact["topic"],
                        "detail": f"valid_until ({v_until}) 早于 valid_from ({v_from})",
                    }
                )

            if sup is not None:
                if v_until is None:
                    missing_valid_until += 1
                    items.append(
                        {
                            "kind": "superseded_missing_valid_until",
                            "fact_id": fid,
                            "related_fact_ids": [sup],
                            "topic": fact["topic"],
                            "detail": f"事实已被 '{sup}' 取代但缺少 valid_until 截止时间戳",
                        }
                    )
                if not _is_valid_superseded_ref(str(sup), facts_by_id, eff_self_ids):
                    broken_refs += 1
                    items.append(
                        {
                            "kind": "broken_superseded_ref",
                            "fact_id": fid,
                            "related_fact_ids": [sup],
                            "topic": fact["topic"],
                            "detail": f"superseded_by 指向不存在的事实 '{sup}'",
                        }
                    )
                elif str(sup).startswith("self:") and str(sup) not in facts_by_id:
                    cross_zone_self_supersedes += 1
                else:
                    # Cycle detection along superseded_by chain
                    visited: list[str] = [fid]
                    seen: set[str] = {fid}
                    cur: str | None = sup
                    while cur is not None and cur in facts_by_id:
                        if cur in seen:
                            if fid not in reported_cycle_nodes:
                                cycles += 1
                                reported_cycle_nodes.update(visited)
                                items.append(
                                    {
                                        "kind": "supersede_cycle",
                                        "fact_id": fid,
                                        "related_fact_ids": visited + [cur],
                                        "topic": fact["topic"],
                                        "detail": (
                                            "superseded_by 链存在环路: "
                                            + " -> ".join(visited + [cur])
                                        ),
                                    }
                                )
                            break
                        seen.add(cur)
                        visited.append(cur)
                        cur = facts_by_id[cur]["superseded_by"]

            if fact["is_active"]:
                if _is_log_or_recap_fact(fact):
                    skipped_log_recap += 1
                else:
                    tkey = fact["topic"].strip().casefold()
                    if tkey:
                        active_by_topic.setdefault(tkey, []).append(fact)

        for _tkey, grp in active_by_topic.items():
            if len(grp) <= 1:
                continue
            distinct_norms = {_normalize_dedupe_text(f["topic"], f["text"]) for f in grp}
            if len(distinct_norms) > 1:
                conflicting_topics += 1
                items.append(
                    {
                        "kind": "conflicting_active_topic",
                        "fact_id": grp[0]["id"],
                        "related_fact_ids": [f["id"] for f in grp],
                        "topic": grp[0]["topic"],
                        "detail": (
                            f"同一主题 '{grp[0]['topic']}' 下存在 {len(grp)} 条内容不同的活跃事实，"
                            "可能存在未取代的历史冲突"
                        ),
                    }
                )

        cross_topic_contradictions = 0
        for c_item in contradictions:
            older_f = c_item.get("older_fact") or {}
            newer_f = c_item.get("newer_fact") or {}
            t_old = str(older_f.get("topic") or "").strip().casefold()
            t_new = str(newer_f.get("topic") or "").strip().casefold()
            if t_old and t_old == t_new:
                continue
            cross_topic_contradictions += 1
            items.append(
                {
                    "kind": "fact_contradiction",
                    "fact_id": str(older_f.get("id") or ""),
                    "related_fact_ids": [str(newer_f.get("id") or "")],
                    "topic": str(newer_f.get("topic") or older_f.get("topic") or ""),
                    "detail": str(c_item.get("conflict_detail") or "检测到双时态事实冲突"),
                }
            )

        cnt = len(items)
        if cycles > 0 or broken_refs > 0 or inverted_windows > 0:
            status = "critical" if (cycles > 0 or broken_refs >= 3) else "warn"
            severity = status
        elif cnt > 0:
            status = "warn"
            severity = "warn"
        else:
            status = "ok"
            severity = "info"

        penalty = min(
            20,
            cycles * 10
            + broken_refs * 5
            + inverted_windows * 4
            + missing_valid_until * 2
            + conflicting_topics * 2
            + min(6, cross_topic_contradictions * 2),
        )
        skipped_note = (
            f"（已忽略 {skipped_log_recap} 条日志/会话流水记录的同主题冲突分组）"
            if skipped_log_recap > 0
            else ""
        )
        cross_zone_note = (
            f"（含 {cross_zone_self_supersedes} 条跨区迁移至 Zone Self 的有效取代记录）"
            if cross_zone_self_supersedes > 0
            else ""
        )
        return {
            "id": "bitemporal_hygiene",
            "title": "双时态版本链与冲突检查",
            "category": "temporal",
            "status": status,
            "severity": severity,
            "count": cnt,
            "score_penalty": penalty,
            "summary": (
                f"双时态有效窗口与 superseded_by 演化链完整无冲突。{cross_zone_note}{skipped_note}"
                if cnt == 0
                else (
                    f"发现 {cnt} 项双时态异常（环路 {cycles}、断链引用 {broken_refs}、"
                    f"窗口倒置 {inverted_windows}、同主题潜在冲突 {conflicting_topics}、"
                    f"跨主题事实冲突 {cross_topic_contradictions}）。"
                    f"{cross_zone_note}{skipped_note}"
                )
            ),
            "metrics": {
                "broken_superseded_refs": broken_refs,
                "cross_zone_self_supersedes": cross_zone_self_supersedes,
                "supersede_cycles": cycles,
                "inverted_windows": inverted_windows,
                "superseded_missing_valid_until": missing_valid_until,
                "conflicting_active_topics": conflicting_topics,
                "contradiction_candidates": len(contradictions),
                "skipped_log_recap_facts": skipped_log_recap,
            },
            "items": items[:100],
            "can_autofix": False,
        }

    def _check_embedding_coverage(self, conn: sqlite3.Connection) -> dict[str, Any]:
        layers_info: dict[str, dict[str, Any]] = {}
        queries = (
            (
                "facts",
                "SELECT vector_kind, COUNT(*) AS c FROM semantic_facts "
                "WHERE superseded_by IS NULL GROUP BY vector_kind",
            ),
            ("episodes", "SELECT vector_kind, COUNT(*) AS c FROM episodes GROUP BY vector_kind"),
            ("events", "SELECT vector_kind, COUNT(*) AS c FROM events GROUP BY vector_kind"),
            (
                "notebook",
                "SELECT vector_kind, COUNT(*) AS c FROM notebook_entries GROUP BY vector_kind",
            ),
            ("notes", "SELECT vector_kind, COUNT(*) AS c FROM notes_docs GROUP BY vector_kind"),
        )
        total_all = 0
        sem_all = 0
        missing_all = 0
        for layer, sql in queries:
            counts = {"semantic": 0, "legacy_hash": 0, "none": 0}
            for r in conn.execute(sql).fetchall():
                vk = str(r["vector_kind"] or "none")
                c = int(r["c"] or 0)
                if vk in counts:
                    counts[vk] += c
                else:
                    counts["none"] += c
            ltotal = sum(counts.values())
            lsem = counts["semantic"]
            lmiss = ltotal - lsem
            total_all += ltotal
            sem_all += lsem
            missing_all += lmiss
            layers_info[layer] = {
                "total": ltotal,
                "semantic": lsem,
                "legacy_hash": counts["legacy_hash"],
                "none": counts["none"],
                "coverage": round(lsem / ltotal, 4) if ltotal else 1.0,
            }

        ws_counts = {"semantic": 0, "legacy_hash": 0, "none": 0}
        ws_dir = self.s.workspaces_dir
        if ws_dir.exists() and not ws_dir.is_symlink():
            for p in sorted(
                (cand for cand in ws_dir.iterdir() if cand.name.endswith(".sqlite3")),
                key=lambda x: x.name,
            ):
                if p.is_symlink():
                    continue
                w_conn: sqlite3.Connection | None = None
                try:
                    w_conn = open_sqlite(
                        p,
                        readonly=True,
                        durable=self.s.sqlite_durable,
                        root=self.s.memory_data_dir,
                    )
                    has_entries = (
                        w_conn.execute(
                            "SELECT 1 FROM sqlite_master "
                            "WHERE type='table' AND name='workspace_entries'"
                        ).fetchone()
                        is not None
                    )
                    if has_entries:
                        for wr in w_conn.execute(
                            "SELECT vector_kind, COUNT(*) AS c FROM workspace_entries "
                            "WHERE superseded_by IS NULL GROUP BY vector_kind"
                        ).fetchall():
                            vk = str(wr["vector_kind"] or "none")
                            c = int(wr["c"] or 0)
                            if vk in ws_counts:
                                ws_counts[vk] += c
                            else:
                                ws_counts["none"] += c
                except Exception:
                    continue
                finally:
                    if w_conn is not None:
                        w_conn.close()

        ws_total = sum(ws_counts.values())
        ws_sem = ws_counts["semantic"]
        ws_non_sem = ws_total - ws_sem
        ws_cov = round(ws_sem / ws_total, 4) if ws_total else 1.0
        layers_info["workspaces"] = {
            "total": ws_total,
            "semantic": ws_sem,
            "legacy_hash": ws_counts["legacy_hash"],
            "none": ws_counts["none"],
            "coverage": ws_cov,
        }

        k_counts = {"semantic": 0, "legacy_hash": 0, "none": 0}
        k_db_path = self.s.knowledge_db_path
        if self.s.knowledge_enabled and k_db_path.exists() and not k_db_path.is_symlink():
            k_conn: sqlite3.Connection | None = None
            try:
                k_conn = open_sqlite(
                    k_db_path,
                    readonly=True,
                    durable=self.s.sqlite_durable,
                    root=self.s.memory_data_dir,
                )
                has_k_chunks = (
                    k_conn.execute(
                        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='knowledge_chunks'"
                    ).fetchone()
                    is not None
                )
                if has_k_chunks:
                    for kr in k_conn.execute(
                        "SELECT c.vector_kind, COUNT(*) AS c "
                        "FROM knowledge_chunks c "
                        "JOIN knowledge_docs d ON d.id = c.doc_id "
                        "WHERE d.archived = 0 GROUP BY c.vector_kind"
                    ).fetchall():
                        vk = str(kr["vector_kind"] or "none")
                        c = int(kr["c"] or 0)
                        if vk in k_counts:
                            k_counts[vk] += c
                        else:
                            k_counts["none"] += c
            except Exception:
                pass
            finally:
                if k_conn is not None:
                    k_conn.close()

        k_total = sum(k_counts.values())
        k_sem = k_counts["semantic"]
        k_non_sem = k_total - k_sem
        k_cov = round(k_sem / k_total, 4) if k_total else 1.0
        layers_info["knowledge"] = {
            "total": k_total,
            "semantic": k_sem,
            "legacy_hash": k_counts["legacy_hash"],
            "none": k_counts["none"],
            "coverage": k_cov,
        }

        overall_cov = round(sem_all / total_all, 4) if total_all else 1.0
        total_missing = missing_all + k_non_sem
        combined_total = total_all + k_total
        combined_sem = sem_all + k_sem
        combined_cov = round(combined_sem / combined_total, 4) if combined_total else 1.0
        sample_candidates = self.owner.select_backfill_candidates(limit=20)
        note_ids = [item_id for layer, item_id, _ in sample_candidates if layer == "notes"]
        note_slug_by_id: dict[str, str] = {}
        if note_ids:
            ph = ",".join("?" for _ in note_ids)
            for nr in conn.execute(
                f"SELECT id, slug FROM notes_docs WHERE id IN ({ph})",
                tuple(note_ids),
            ).fetchall():
                slug_val = str(nr["slug"] or "").strip()
                if slug_val:
                    note_slug_by_id[str(nr["id"])] = slug_val
        items: list[dict[str, Any]] = []
        for layer, item_id, txt in sample_candidates:
            entry: dict[str, Any] = {
                "layer": layer,
                "item_id": item_id,
                "preview": txt[:120],
                "detail": f"{layer}:{item_id} 尚未升级为 E1 语义向量",
            }
            if layer == "notes":
                slug_val = note_slug_by_id.get(item_id)
                if slug_val:
                    entry["node_id"] = f"note:{slug_val}"
            items.append(entry)
        if ws_non_sem > 0:
            items.append(
                {
                    "layer": "workspaces",
                    "item_id": "workspaces_v2",
                    "severity": "info",
                    "preview": (
                        f"Workspace V2 共有 {ws_non_sem}/{ws_total} 条活跃卡片"
                        "使用离线 legacy_hash 向量"
                    ),
                    "detail": (
                        f"Workspace V2 活跃条目语义向量覆盖率 {ws_cov * 100:.1f}% "
                        f"({ws_sem}/{ws_total})，离线 legacy_hash 卡片不计入健康扣分"
                    ),
                }
            )
        if k_non_sem > 0:
            items.append(
                {
                    "layer": "knowledge",
                    "item_id": "zone_k_knowledge",
                    "severity": "warn",
                    "preview": (
                        f"Zone K 知识舱共有 {k_non_sem}/{k_total} 个切片尚未补齐 E1 语义向量"
                    ),
                    "detail": (
                        f"Zone K 活跃切片语义向量覆盖率 {k_cov * 100:.1f}% "
                        f"({k_sem}/{k_total})，可运行 Backfill 补齐"
                    ),
                }
            )

        if total_missing == 0:
            status = "ok"
            severity = "info"
            penalty = 0
        else:
            status = "warn"
            severity = "warn"
            penalty = min(10, max(2, int(round((1.0 - combined_cov) * 10))))

        ws_note = (
            f"（Workspace V2 活跃条目: {ws_sem}/{ws_total} E1 语义向量）" if ws_total > 0 else ""
        )
        k_note = (
            f"（Zone K 知识舱活跃切片: {k_sem}/{k_total} E1 语义向量）"
            if (self.s.knowledge_enabled and k_total > 0)
            else ""
        )
        if total_missing == 0:
            summary_txt = (
                f"全部 {total_all} 条可向量化记忆均已覆盖 E1 语义向量 (100%)。{k_note}{ws_note}"
            )
        elif missing_all == 0 and k_non_sem > 0:
            summary_txt = (
                f"Zone 2 记忆已覆盖 E1 语义向量，但 Zone K 知识舱尚有 {k_non_sem}/{k_total} 个切片"
                f"处于 legacy_hash 或缺失状态，可运行 Backfill 补齐。{ws_note}"
            )
        else:
            k_missing_part = f"及 {k_non_sem} 个 Zone K 切片" if k_non_sem > 0 else ""
            summary_txt = (
                f"语义向量总覆盖率 {overall_cov * 100:.1f}%（{sem_all}/{total_all}），"
                f"尚有 {missing_all} 条 Zone 2 记忆{k_missing_part}处于 legacy_hash 或缺失状态，"
                f"可运行 Backfill 补齐。{ws_note}"
            )
        return {
            "id": "embedding_coverage",
            "title": "E1 语义向量覆盖率",
            "category": "vectors",
            "status": status,
            "severity": severity,
            "count": total_missing,
            "score_penalty": penalty,
            "summary": summary_txt,
            "metrics": {
                "total_docs": total_all,
                "semantic_docs": sem_all,
                "missing_or_legacy": total_missing,
                "overall_coverage": overall_cov,
                "workspaces_entries_total": ws_total,
                "workspaces_semantic_entries": ws_sem,
                "workspaces_coverage": ws_cov,
                "knowledge_chunks_total": k_total,
                "knowledge_semantic_chunks": k_sem,
                "knowledge_coverage": k_cov,
                "layers": layers_info,
            },
            "items": items,
            "can_autofix": False,
        }

    def _check_archive_backlog(
        self, ts: float, *, owner_conn: sqlite3.Connection | None = None
    ) -> dict[str, Any]:
        ostats = self.owner.stats(now=ts)
        sessions = self.sessions.list_sessions(
            now=ts, recent_window_seconds=RECENT_SLICE_WINDOW_SECONDS
        )
        active_events = int(ostats["events_active"])
        threshold = int(self.s.archive_threshold)
        batch_sz = max(1, int(self.s.archive_batch_size))
        logical_active_turns = active_events
        if not self.s.episodes_enabled and active_events > 0:
            own_conn = owner_conn is None
            db = self.owner._connect(readonly=True) if own_conn else owner_conn
            assert db is not None
            try:
                logical_active_turns = len(_active_turn_ids(self.owner, db))
            finally:
                if own_conn:
                    db.close()

        effective_active = active_events if self.s.episodes_enabled else logical_active_turns
        if self.s.episodes_enabled:
            pending_batches = int(ostats["archive_pending_count"])
        elif effective_active < threshold:
            pending_batches = 0
        else:
            reserve = max(0, threshold - batch_sz)
            pending_batches = max(1, (effective_active - reserve + batch_sz - 1) // batch_sz)

        items: list[dict[str, Any]] = []
        if effective_active >= threshold:
            items.append(
                {
                    "kind": "owner_archive_backlog",
                    "count": effective_active,
                    "events_active": active_events,
                    "threshold": threshold,
                    "pending_batches": pending_batches,
                    "detail": (
                        f"Zone 2 活跃事件数 ({active_events}) 已达到归档阈值 ({threshold})，"
                        f"待归档批次: {pending_batches}"
                        if self.s.episodes_enabled
                        else (
                            f"Zone 2 活跃逻辑轮次 ({logical_active_turns}，"
                            f"原始事件 {active_events}) 已达到归档阈值 ({threshold})，"
                            f"待归档批次: {pending_batches}"
                        )
                    ),
                }
            )

        failed_total = 0
        unconfirmed_total = 0
        recent_failed_total = 0
        legacy_failed_total = 0
        recent_unconfirmed_total = 0
        legacy_unconfirmed_total = 0
        for sess in sessions:
            f_cnt = int(sess.get("archive_failed_slices") or 0)
            u_cnt = int(sess.get("archive_unconfirmed_slices") or 0)
            rf_cnt = int(sess["recent_failed_slices"] if "recent_failed_slices" in sess else f_cnt)
            lf_cnt = int(
                sess["legacy_failed_slices"]
                if "legacy_failed_slices" in sess
                else max(0, f_cnt - rf_cnt)
            )
            ru_cnt = int(
                sess["recent_unconfirmed_slices"] if "recent_unconfirmed_slices" in sess else u_cnt
            )
            lu_cnt = int(
                sess["legacy_unconfirmed_slices"]
                if "legacy_unconfirmed_slices" in sess
                else max(0, u_cnt - ru_cnt)
            )
            failed_total += f_cnt
            unconfirmed_total += u_cnt
            recent_failed_total += rf_cnt
            legacy_failed_total += lf_cnt
            recent_unconfirmed_total += ru_cnt
            legacy_unconfirmed_total += lu_cnt
            if rf_cnt > 0:
                items.append(
                    {
                        "kind": "session_failed_slices",
                        "scope": sess["scope"],
                        "count": rf_cnt,
                        "legacy_count": lf_cnt,
                        "detail": (
                            f"Zone 1 会话近 {RECENT_SLICE_WINDOW_DAYS} 天存在 "
                            f"{rf_cnt} 个归档失败切片 (failed)"
                            + (f"（另有 {lf_cnt} 个历史切片仅作留存）" if lf_cnt > 0 else "")
                        ),
                    }
                )
            if ru_cnt > 0:
                items.append(
                    {
                        "kind": "session_unconfirmed_slices",
                        "scope": sess["scope"],
                        "count": ru_cnt,
                        "legacy_count": lu_cnt,
                        "detail": (
                            f"Zone 1 会话近 {RECENT_SLICE_WINDOW_DAYS} 天存在 "
                            f"{ru_cnt} 个未确认切片 (unconfirmed)"
                            + (f"（另有 {lu_cnt} 个历史切片仅作留存）" if lu_cnt > 0 else "")
                        ),
                    }
                )

        known_hashes = {
            str(sess.get("scope_hash") or "") for sess in sessions if sess.get("scope_hash")
        }
        zone1_pending_slices = 0
        recent_cutoff = ts - RECENT_SLICE_WINDOW_SECONDS
        sess_dir = self.sessions.sessions_dir
        if sess_dir.exists() and not sess_dir.is_symlink():
            for p in sorted(
                (cand for cand in sess_dir.iterdir() if cand.name.endswith(".sqlite3")),
                key=lambda x: x.name,
            ):
                if p.is_symlink():
                    continue
                s_conn: sqlite3.Connection | None = None
                try:
                    s_conn = open_sqlite(
                        p,
                        readonly=True,
                        durable=self.s.sqlite_durable,
                        root=self.s.memory_data_dir,
                    )
                    s_tables = {
                        str(r[0])
                        for r in s_conn.execute(
                            "SELECT name FROM sqlite_master WHERE type='table'"
                        ).fetchall()
                    }
                    if "memory_slice_jobs" not in s_tables:
                        continue
                    job_cols = {
                        str(r["name"])
                        for r in s_conn.execute("PRAGMA table_info(memory_slice_jobs)").fetchall()
                    }
                    if "status" not in job_cols:
                        continue

                    cur_epoch: int | None = None
                    if "rolling_state" in s_tables and "cold_history_slices" in s_tables:
                        rrow = s_conn.execute(
                            "SELECT epoch FROM rolling_state WHERE singleton=1"
                        ).fetchone()
                        if rrow is not None:
                            cur_epoch = int(rrow["epoch"])

                    retry_cond = (
                        "(j.retry_at IS NULL OR j.retry_at <= 0 OR j.retry_at <= ?)"
                        if "retry_at" in job_cols
                        else "1=1"
                    )
                    retry_params: tuple[Any, ...] = (int(ts),) if "retry_at" in job_cols else ()
                    if cur_epoch is not None and "id" in job_cols:
                        p_row = s_conn.execute(
                            f"SELECT COUNT(*) AS cnt FROM memory_slice_jobs j "
                            f"LEFT JOIN cold_history_slices c ON c.id = j.id "
                            f"WHERE j.status='pending' AND (c.epoch IS NULL OR c.epoch=?) "
                            f"AND {retry_cond}",
                            (cur_epoch, *retry_params),
                        ).fetchone()
                    else:
                        p_row = s_conn.execute(
                            f"SELECT COUNT(*) AS cnt FROM memory_slice_jobs j "
                            f"WHERE j.status='pending' AND {retry_cond}",
                            retry_params,
                        ).fetchone()
                    zone1_pending_slices += int(p_row["cnt"] or 0) if p_row is not None else 0

                    if p.stem not in known_hashes:
                        if (
                            "attempted_at" in job_cols
                            and "cold_history_slices" in s_tables
                            and "id" in job_cols
                        ):
                            f_rows = s_conn.execute(
                                "SELECT "
                                "CASE WHEN COALESCE(NULLIF(j.attempted_at, 0), c.created) IS NULL "
                                "OR COALESCE(NULLIF(j.attempted_at, 0), c.created)>=? "
                                "THEN 1 ELSE 0 END AS is_recent, "
                                "COUNT(*) AS cnt "
                                "FROM memory_slice_jobs j "
                                "LEFT JOIN cold_history_slices c ON c.id = j.id "
                                "WHERE j.status='failed' "
                                "GROUP BY is_recent",
                                (recent_cutoff,),
                            ).fetchall()
                            db_rf = sum(int(r["cnt"] or 0) for r in f_rows if bool(r["is_recent"]))
                            db_lf = sum(
                                int(r["cnt"] or 0) for r in f_rows if not bool(r["is_recent"])
                            )
                        elif "attempted_at" in job_cols:
                            f_rows = s_conn.execute(
                                "SELECT "
                                "CASE WHEN j.attempted_at IS NULL OR j.attempted_at<=0 "
                                "OR j.attempted_at>=? "
                                "THEN 1 ELSE 0 END AS is_recent, "
                                "COUNT(*) AS cnt "
                                "FROM memory_slice_jobs j "
                                "WHERE j.status='failed' "
                                "GROUP BY is_recent",
                                (recent_cutoff,),
                            ).fetchall()
                            db_rf = sum(int(r["cnt"] or 0) for r in f_rows if bool(r["is_recent"]))
                            db_lf = sum(
                                int(r["cnt"] or 0) for r in f_rows if not bool(r["is_recent"])
                            )
                        else:
                            f_row = s_conn.execute(
                                "SELECT COUNT(*) AS cnt FROM memory_slice_jobs "
                                "WHERE status='failed'"
                            ).fetchone()
                            db_rf = int(f_row["cnt"] or 0) if f_row is not None else 0
                            db_lf = 0
                        failed_total += db_rf + db_lf
                        recent_failed_total += db_rf
                        legacy_failed_total += db_lf
                        if db_rf > 0:
                            items.append(
                                {
                                    "kind": "session_failed_slices",
                                    "scope": f"sessions/{p.name}",
                                    "count": db_rf,
                                    "legacy_count": db_lf,
                                    "detail": (
                                        f"Zone 1 会话库 ({p.name}) 近 {RECENT_SLICE_WINDOW_DAYS} 天"
                                        f"存在 {db_rf} 个归档失败切片 (failed)"
                                        + (
                                            f"（另有 {db_lf} 个历史切片仅作留存）"
                                            if db_lf > 0
                                            else ""
                                        )
                                    ),
                                }
                            )
                except Exception:
                    continue
                finally:
                    if s_conn is not None:
                        s_conn.close()

        zone1_failed_slices = recent_failed_total
        heavy_zone1_pending = zone1_pending_slices >= 20
        if heavy_zone1_pending:
            items.append(
                {
                    "kind": "zone1_pending_slices_backlog",
                    "count": zone1_pending_slices,
                    "threshold": 20,
                    "detail": (
                        f"Zone 1 待压缩到期切片积压过多 ({zone1_pending_slices} >= 20)，"
                        "请检查会话压缩后台队列或隔离模型路由"
                    ),
                }
            )

        issue_count = (
            (1 if effective_active >= threshold else 0)
            + recent_failed_total
            + recent_unconfirmed_total
            + (1 if heavy_zone1_pending else 0)
        )
        if recent_failed_total >= 10 or effective_active >= threshold * 3:
            status = "critical"
            severity = "critical"
        elif issue_count > 0:
            status = "warn"
            severity = "warn"
        else:
            status = "ok"
            severity = "info"

        penalty = min(
            15,
            (5 if effective_active >= threshold else 0)
            + min(6, recent_failed_total * 2)
            + min(4, recent_unconfirmed_total)
            + (4 if heavy_zone1_pending else 0),
        )
        legacy_total = legacy_failed_total + legacy_unconfirmed_total
        legacy_note = (
            f"（另有 {legacy_total} 个超过 {RECENT_SLICE_WINDOW_DAYS} 天的历史迁移/旧失败切片："
            f"failed={legacy_failed_total} / unconfirmed={legacy_unconfirmed_total}，仅作信息留存）"
            if legacy_total > 0
            else ""
        )
        pending_note = f" / pending_due={zone1_pending_slices}" if heavy_zone1_pending else ""
        zone2_label = (
            f"Zone 2 活跃事件 {active_events}/{threshold}"
            if self.s.episodes_enabled
            else (
                f"Zone 2 活跃逻辑轮次 {logical_active_turns}/{threshold}"
                + (f"（原始事件 {active_events}）" if active_events != logical_active_turns else "")
            )
        )
        return {
            "id": "archive_backlog",
            "title": "归档积压与会话切片队列",
            "category": "pipeline",
            "status": status,
            "severity": severity,
            "count": issue_count,
            "score_penalty": penalty,
            "summary": (
                f"归档管线通畅：{zone2_label}，"
                f"Zone 1 近 {RECENT_SLICE_WINDOW_DAYS} 天无异常切片。{legacy_note}"
                if issue_count == 0
                else (
                    f"检测到归档积压或近期异常切片：{zone2_label}，"
                    f"Zone 1 近 {RECENT_SLICE_WINDOW_DAYS} 天 failed={recent_failed_total} / "
                    f"unconfirmed={recent_unconfirmed_total}{pending_note}。{legacy_note}"
                )
            ),
            "metrics": {
                "events_active": active_events,
                "logical_active_turns": logical_active_turns,
                "archive_threshold": threshold,
                "archive_pending_batches": pending_batches,
                "sessions_count": len(sessions),
                "session_failed_slices": failed_total,
                "session_unconfirmed_slices": unconfirmed_total,
                "recent_failed_slices": recent_failed_total,
                "legacy_failed_slices": legacy_failed_total,
                "recent_unconfirmed_slices": recent_unconfirmed_total,
                "legacy_unconfirmed_slices": legacy_unconfirmed_total,
                "zone1_failed_slices": zone1_failed_slices,
                "zone1_pending_slices": zone1_pending_slices,
                "recent_window_days": RECENT_SLICE_WINDOW_DAYS,
            },
            "items": items[:100],
            "can_autofix": False,
        }

    def _check_storage_security(self, owner_conn: sqlite3.Connection) -> dict[str, Any]:
        items: list[dict[str, Any]] = []
        storage = self.storage_summary()

        # 1. SQLite PRAGMA quick_check across Owner, World, and Session DBs
        db_checks: dict[str, dict[str, Any]] = {}
        ok_owner, msg_owner = _quick_check_sqlite(
            self.owner.db_path, root=self.s.memory_data_dir, durable=self.s.sqlite_durable
        )
        db_checks["owner"] = {"ok": ok_owner, "result": msg_owner}
        if not ok_owner:
            items.append(
                {
                    "kind": "sqlite_integrity_failed",
                    "target": "owner.sqlite3",
                    "detail": f"owner.sqlite3 PRAGMA quick_check 失败: {msg_owner}",
                }
            )

        ok_world, msg_world = _quick_check_sqlite(
            self.world.db_path, root=self.s.memory_data_dir, durable=self.s.sqlite_durable
        )
        db_checks["world"] = {"ok": ok_world, "result": msg_world}
        if not ok_world:
            items.append(
                {
                    "kind": "sqlite_integrity_failed",
                    "target": "world.sqlite3",
                    "detail": f"world.sqlite3 PRAGMA quick_check 失败: {msg_world}",
                }
            )

        blobs_verified = 0
        unencrypted_blobs = 0
        zone_leaks = 0
        session_dbs_checked = 0
        session_dbs_failed = 0
        sess_dir = self.sessions.sessions_dir
        if sess_dir.is_symlink():
            session_dbs_failed += 1
            items.append(
                {
                    "kind": "session_symlink_detected",
                    "target": "sessions",
                    "detail": "sessions 目录检测到非法符号链接 (symlink)",
                }
            )
        elif sess_dir.exists():
            if os.name == "posix":
                try:
                    s_dir_mode = stat.S_IMODE(sess_dir.lstat().st_mode) & 0o777
                except OSError:
                    s_dir_mode = -1
                if s_dir_mode != 0o700:
                    items.append(
                        {
                            "kind": "session_permission_violation",
                            "target": "sessions",
                            "detail": (
                                "sessions 目录权限异常 "
                                f"({oct(s_dir_mode) if s_dir_mode >= 0 else 'unknown'})，"
                                "必须为 0o700"
                            ),
                        }
                    )
            for p in sorted(
                (cand for cand in sess_dir.iterdir() if cand.name.endswith(".sqlite3")),
                key=lambda x: x.name,
            ):
                session_dbs_checked += 1
                if p.is_symlink() or Path(f"{p}-wal").is_symlink() or Path(f"{p}-shm").is_symlink():
                    session_dbs_failed += 1
                    items.append(
                        {
                            "kind": "session_symlink_detected",
                            "target": f"sessions/{p.name}",
                            "detail": f"Zone 1 会话库检测到非法符号链接: sessions/{p.name}",
                        }
                    )
                    continue
                if os.name == "posix":
                    try:
                        s_file_mode = stat.S_IMODE(p.lstat().st_mode) & 0o777
                    except OSError:
                        s_file_mode = -1
                    if s_file_mode != 0o600:
                        items.append(
                            {
                                "kind": "session_permission_violation",
                                "target": f"sessions/{p.name}",
                                "detail": (
                                    "Zone 1 会话库文件权限异常 "
                                    f"({oct(s_file_mode) if s_file_mode >= 0 else 'unknown'})，"
                                    "必须为 0o600"
                                ),
                            }
                        )
                ok_s, msg_s = _quick_check_sqlite(
                    p, root=self.s.memory_data_dir, durable=self.s.sqlite_durable
                )
                if not ok_s:
                    session_dbs_failed += 1
                    items.append(
                        {
                            "kind": "sqlite_integrity_failed",
                            "target": f"sessions/{p.name}",
                            "detail": f"Zone 1 会话库 PRAGMA quick_check 失败: {msg_s}",
                        }
                    )
                    continue
                s_conn: sqlite3.Connection | None = None
                try:
                    s_conn = open_sqlite(
                        p,
                        readonly=True,
                        durable=self.s.sqlite_durable,
                        root=self.s.memory_data_dir,
                    )
                    s_tables = {
                        str(r[0])
                        for r in s_conn.execute(
                            "SELECT name FROM sqlite_master WHERE type='table'"
                        ).fetchall()
                    }
                    for tbl, col in (
                        ("session_meta", "identity"),
                        ("rolling_state", "summary"),
                        ("member_profiles", "payload"),
                        ("chronicle_events", "payload"),
                        ("chronicle_events", "vector"),
                        ("cold_history_slices", "payload"),
                    ):
                        if tbl not in s_tables:
                            continue
                        for sr in s_conn.execute(
                            f"SELECT {col} FROM {tbl} WHERE {col} IS NOT NULL LIMIT 200"
                        ).fetchall():
                            blobs_verified += 1
                            if not bytes(sr[0]).startswith(_FERNET_PREFIX):
                                unencrypted_blobs += 1
                                items.append(
                                    {
                                        "kind": "non_fernet_blob",
                                        "target": f"sessions/{p.name}.{tbl}.{col}",
                                        "detail": (
                                            "检测到非 Fernet 密文前缀的 payload "
                                            f"(sessions/{p.name}.{tbl}.{col})"
                                        ),
                                    }
                                )
                    for tbl, cols in (
                        ("member_profiles", ("member_id", "slot", "source_id")),
                        ("chronicle_events", ("id", "source_id")),
                        ("cold_history_slices", ("id", "kind")),
                    ):
                        if tbl not in s_tables:
                            continue
                        col_sql = ", ".join(cols)
                        s_meta_rows = s_conn.execute(
                            f"SELECT {col_sql} FROM {tbl} LIMIT 200"
                        ).fetchall()
                        for lr in s_meta_rows:
                            leaked_cols = [
                                c
                                for c in cols
                                if str(lr[c] or "").casefold()
                                and any(
                                    m in str(lr[c] or "").casefold() for m in _OWNER_LEAK_MARKERS
                                )
                            ]
                            if leaked_cols:
                                zone_leaks += len(leaked_cols)
                                items.append(
                                    {
                                        "kind": "session_owner_marker_leak",
                                        "target": f"sessions/{p.name}.{tbl}",
                                        "columns": leaked_cols,
                                        "detail": (
                                            f"Zone 1 会话库明文列 ({', '.join(leaked_cols)}) "
                                            "检测到 Owner 私有标记越界泄漏"
                                        ),
                                    }
                                )
                except Exception as exc:
                    session_dbs_failed += 1
                    items.append(
                        {
                            "kind": "sqlite_integrity_failed",
                            "target": f"sessions/{p.name}",
                            "detail": f"Zone 1 会话库审计读取失败: error:{type(exc).__name__}",
                        }
                    )
                finally:
                    if s_conn is not None:
                        s_conn.close()
        db_checks["sessions"] = {
            "ok": session_dbs_failed == 0,
            "checked": session_dbs_checked,
            "failed": session_dbs_failed,
        }

        # 2. Fernet ciphertext verification (gAAAAA prefix) on Owner & World DBs
        owner_blob_tables = [
            ("events", "payload_blob"),
            ("semantic_facts", "payload_blob"),
            ("episodes", "payload_blob"),
            ("notebook_entries", "payload_blob"),
            ("notes_docs", "payload_blob"),
            ("owner_ledger", "body_blob"),
            ("agy_origins", "position_blob"),
            ("embedding_cache", "vector_blob"),
        ]
        if (
            owner_conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='conversation_titles'"
            ).fetchone()
            is not None
        ):
            owner_blob_tables.append(("conversation_titles", "payload_blob"))
        for tbl, col in owner_blob_tables:
            for r in owner_conn.execute(
                f"SELECT {col} FROM {tbl} WHERE {col} IS NOT NULL LIMIT 200"
            ).fetchall():
                blobs_verified += 1
                raw = bytes(r[0])
                if not raw.startswith(_FERNET_PREFIX):
                    unencrypted_blobs += 1
                    items.append(
                        {
                            "kind": "non_fernet_blob",
                            "target": f"owner.{tbl}.{col}",
                            "detail": f"检测到非 Fernet 密文前缀的 payload ({tbl}.{col})",
                        }
                    )

        # 3. Zone 0 isolation verification on world.sqlite3
        world_conn = self.world._connect(readonly=True)
        try:
            world_blob_tables = (
                ("event_ledger", "body_blob"),
                ("public_interactions", "payload"),
                ("pending_shares", "payload_blob"),
                ("world_events", "payload_blob"),
            )
            for tbl, col in world_blob_tables:
                for r in world_conn.execute(
                    f"SELECT {col} FROM {tbl} WHERE {col} IS NOT NULL LIMIT 200"
                ).fetchall():
                    blobs_verified += 1
                    raw = bytes(r[0])
                    if not raw.startswith(_FERNET_PREFIX):
                        unencrypted_blobs += 1
                        items.append(
                            {
                                "kind": "non_fernet_blob",
                                "target": f"world.{tbl}.{col}",
                                "detail": f"检测到非 Fernet 密文前缀的 payload (world.{tbl}.{col})",
                            }
                        )

            bad_vis = int(
                world_conn.execute(
                    "SELECT COUNT(*) FROM event_ledger WHERE visibility != 'public'"
                ).fetchone()[0]
            )
            bad_owner_sh = int(
                world_conn.execute(
                    "SELECT COUNT(*) FROM pending_shares WHERE is_owner != 0"
                ).fetchone()[0]
            )
            if bad_vis > 0 or bad_owner_sh > 0:
                zone_leaks += bad_vis + bad_owner_sh
                items.append(
                    {
                        "kind": "zone_isolation_violation",
                        "target": "world.sqlite3",
                        "detail": (
                            f"world.sqlite3 发现非法跨区记录: non_public_ledger={bad_vis}, "
                            f"is_owner_shares={bad_owner_sh}"
                        ),
                    }
                )

            # Check decrypted world texts for owner markers or secrets
            secrets = [s for s in self.s.configured_secrets() if len(s) >= 8]
            for tbl, ctx_prefix, col in (
                ("event_ledger", "event-ledger:", "body_blob"),
                ("world_events", "world:event:", "payload_blob"),
            ):
                for r in world_conn.execute(f"SELECT id, {col} FROM {tbl} LIMIT 200").fetchall():
                    try:
                        opened = self.world.vault.open(f"{ctx_prefix}{r['id']}", r[col])
                        blob_str = str(opened)
                    except Exception:
                        continue
                    if any(m in blob_str for m in _OWNER_LEAK_MARKERS) or any(
                        sec in blob_str for sec in secrets
                    ):
                        zone_leaks += 1
                        items.append(
                            {
                                "kind": "world_owner_marker_leak",
                                "target": f"world.{tbl}:{r['id']}",
                                "detail": "world.sqlite3 载荷中检测到 Owner 私有标记或敏感凭证特征",
                            }
                        )
        finally:
            world_conn.close()

        # 4. Workspace V2 (workspaces/*.sqlite3) symlink, permission, quick_check & leak audit
        workspace_dbs_checked = 0
        workspace_dbs_failed = 0
        ws_dir = self.s.workspaces_dir
        if ws_dir.is_symlink():
            workspace_dbs_failed += 1
            items.append(
                {
                    "kind": "workspace_symlink_detected",
                    "target": "workspaces",
                    "detail": "workspaces 目录检测到非法符号链接 (symlink)",
                }
            )
        elif ws_dir.exists():
            if os.name == "posix":
                try:
                    dir_mode = stat.S_IMODE(ws_dir.lstat().st_mode) & 0o777
                except OSError:
                    dir_mode = -1
                if dir_mode != 0o700:
                    items.append(
                        {
                            "kind": "workspace_permission_violation",
                            "target": "workspaces",
                            "detail": (
                                "workspaces 目录权限异常 "
                                f"({oct(dir_mode) if dir_mode >= 0 else 'unknown'})，必须为 0o700"
                            ),
                        }
                    )
            for p in sorted(
                (cand for cand in ws_dir.iterdir() if cand.name.endswith(".sqlite3")),
                key=lambda x: x.name,
            ):
                workspace_dbs_checked += 1
                if p.is_symlink() or Path(f"{p}-wal").is_symlink() or Path(f"{p}-shm").is_symlink():
                    workspace_dbs_failed += 1
                    items.append(
                        {
                            "kind": "workspace_symlink_detected",
                            "target": f"workspaces/{p.name}",
                            "detail": (
                                f"Workspace V2 数据库检测到非法符号链接: workspaces/{p.name}"
                            ),
                        }
                    )
                    continue
                if os.name == "posix":
                    try:
                        f_mode = stat.S_IMODE(p.lstat().st_mode) & 0o777
                    except OSError:
                        f_mode = -1
                    if f_mode != 0o600:
                        items.append(
                            {
                                "kind": "workspace_permission_violation",
                                "target": f"workspaces/{p.name}",
                                "detail": (
                                    "Workspace V2 数据库文件权限异常 "
                                    f"({oct(f_mode) if f_mode >= 0 else 'unknown'})，必须为 0o600"
                                ),
                            }
                        )
                ok_w, msg_w = _quick_check_sqlite(
                    p, root=self.s.memory_data_dir, durable=self.s.sqlite_durable
                )
                if not ok_w:
                    workspace_dbs_failed += 1
                    items.append(
                        {
                            "kind": "sqlite_integrity_failed",
                            "target": f"workspaces/{p.name}",
                            "detail": f"Workspace V2 数据库 PRAGMA quick_check 失败: {msg_w}",
                        }
                    )
                    continue

                w_conn: sqlite3.Connection | None = None
                try:
                    w_conn = open_sqlite(
                        p,
                        readonly=True,
                        durable=self.s.sqlite_durable,
                        root=self.s.memory_data_dir,
                    )
                    ws_tables = {
                        str(r[0])
                        for r in w_conn.execute(
                            "SELECT name FROM sqlite_master WHERE type='table'"
                        ).fetchall()
                    }
                    if "workspace_meta" in ws_tables:
                        for mr in w_conn.execute(
                            "SELECT workspace_id_blob FROM workspace_meta "
                            "WHERE workspace_id_blob IS NOT NULL LIMIT 10"
                        ).fetchall():
                            blobs_verified += 1
                            if not bytes(mr[0]).startswith(_FERNET_PREFIX):
                                unencrypted_blobs += 1
                                items.append(
                                    {
                                        "kind": "non_fernet_blob",
                                        "target": (
                                            f"workspaces/{p.name}.workspace_meta.workspace_id_blob"
                                        ),
                                        "detail": (
                                            "检测到非 Fernet 密文前缀的 payload "
                                            f"(workspaces/{p.name}.workspace_meta)"
                                        ),
                                    }
                                )
                    if "workspace_entries" in ws_tables:
                        for br in w_conn.execute(
                            "SELECT payload_blob, vector_blob FROM workspace_entries LIMIT 200"
                        ).fetchall():
                            for col_name in ("payload_blob", "vector_blob"):
                                val_b = br[col_name]
                                if val_b is None:
                                    continue
                                blobs_verified += 1
                                if not bytes(val_b).startswith(_FERNET_PREFIX):
                                    unencrypted_blobs += 1
                                    items.append(
                                        {
                                            "kind": "non_fernet_blob",
                                            "target": (
                                                f"workspaces/{p.name}.workspace_entries.{col_name}"
                                            ),
                                            "detail": (
                                                "检测到非 Fernet 密文前缀的 payload "
                                                f"(workspaces/{p.name}.workspace_entries.{col_name})"
                                            ),
                                        }
                                    )
                        for wr in w_conn.execute(
                            "SELECT id, dedupe_key, kind, harness, content_sha256, vector_kind "
                            "FROM workspace_entries"
                        ).fetchall():
                            leaked_cols: list[str] = []
                            for col_name in (
                                "id",
                                "dedupe_key",
                                "kind",
                                "harness",
                                "content_sha256",
                                "vector_kind",
                            ):
                                raw_val = str(wr[col_name] or "").casefold()
                                if raw_val and any(m in raw_val for m in _OWNER_LEAK_MARKERS):
                                    leaked_cols.append(col_name)
                            if leaked_cols:
                                zone_leaks += len(leaked_cols)
                                items.append(
                                    {
                                        "kind": "workspace_owner_marker_leak",
                                        "target": f"workspaces/{p.name}:{wr['id']}",
                                        "columns": leaked_cols,
                                        "detail": (
                                            f"Workspace V2 明文列 ({', '.join(leaked_cols)}) "
                                            "检测到 Owner 私有标记越界泄漏"
                                        ),
                                    }
                                )
                except Exception as exc:
                    workspace_dbs_failed += 1
                    items.append(
                        {
                            "kind": "sqlite_integrity_failed",
                            "target": f"workspaces/{p.name}",
                            "detail": (
                                f"Workspace V2 数据库审计读取失败: error:{type(exc).__name__}"
                            ),
                        }
                    )
                finally:
                    if w_conn is not None:
                        w_conn.close()
        db_checks["workspaces"] = {
            "ok": workspace_dbs_failed == 0,
            "checked": workspace_dbs_checked,
            "failed": workspace_dbs_failed,
        }

        # 4b. Zone K (knowledge.sqlite3) symlink, permission, quick_check & Fernet audit
        k_db_path = self.s.knowledge_db_path
        if k_db_path.is_symlink():
            db_checks["knowledge"] = {"ok": False, "result": "symlink_detected"}
            items.append(
                {
                    "kind": "knowledge_symlink_detected",
                    "target": "knowledge.sqlite3",
                    "detail": "Zone K knowledge.sqlite3 检测到非法符号链接 (symlink)",
                }
            )
        elif k_db_path.exists():
            if os.name == "posix":
                try:
                    k_mode = stat.S_IMODE(k_db_path.lstat().st_mode) & 0o777
                except OSError:
                    k_mode = -1
                if k_mode != 0o600:
                    items.append(
                        {
                            "kind": "knowledge_permission_violation",
                            "target": "knowledge.sqlite3",
                            "detail": (
                                "Zone K knowledge.sqlite3 文件权限异常 "
                                f"({oct(k_mode) if k_mode >= 0 else 'unknown'})，必须为 0o600"
                            ),
                        }
                    )
            ok_k, msg_k = _quick_check_sqlite(
                k_db_path, root=self.s.memory_data_dir, durable=self.s.sqlite_durable
            )
            db_checks["knowledge"] = {"ok": ok_k, "result": msg_k}
            if not ok_k:
                items.append(
                    {
                        "kind": "sqlite_integrity_failed",
                        "target": "knowledge.sqlite3",
                        "detail": f"knowledge.sqlite3 PRAGMA quick_check 失败: {msg_k}",
                    }
                )
            else:
                k_conn_sec: sqlite3.Connection | None = None
                try:
                    k_conn_sec = open_sqlite(
                        k_db_path,
                        readonly=True,
                        durable=self.s.sqlite_durable,
                        root=self.s.memory_data_dir,
                    )
                    # Keep the row IDs and their incremental BLOB reads in one snapshot.
                    k_conn_sec.execute("BEGIN")
                    k_tables = {
                        str(r[0])
                        for r in k_conn_sec.execute(
                            "SELECT name FROM sqlite_master WHERE type='table'"
                        ).fetchall()
                    }
                    for tbl, col in (
                        ("knowledge_docs", "payload_blob"),
                        ("knowledge_chunks", "payload_blob"),
                        ("knowledge_chunks", "vector_blob"),
                        ("knowledge_assets", "asset_blob"),
                    ):
                        if tbl not in k_tables:
                            continue
                        # Read only the Fernet prefix, even for multi-megabyte attachments.
                        for (rowid,) in k_conn_sec.execute(
                            f"SELECT rowid FROM {tbl} WHERE {col} IS NOT NULL LIMIT 200"
                        ):
                            with k_conn_sec.blobopen(tbl, col, rowid, readonly=True) as blob:
                                prefix = blob.read(len(_FERNET_PREFIX))
                            blobs_verified += 1
                            if prefix != _FERNET_PREFIX:
                                unencrypted_blobs += 1
                                items.append(
                                    {
                                        "kind": "non_fernet_blob",
                                        "target": f"knowledge.{tbl}.{col}",
                                        "detail": (
                                            "检测到非 Fernet 密文前缀的 payload "
                                            f"(knowledge.{tbl}.{col})"
                                        ),
                                    }
                                )
                except Exception as exc:
                    db_checks["knowledge"] = {"ok": False, "result": f"error:{type(exc).__name__}"}
                    items.append(
                        {
                            "kind": "sqlite_integrity_failed",
                            "target": "knowledge.sqlite3",
                            "detail": f"Zone K 数据库审计读取失败: error:{type(exc).__name__}",
                        }
                    )
                finally:
                    if k_conn_sec is not None:
                        k_conn_sec.close()
        else:
            db_checks["knowledge"] = {"ok": True, "result": "not_created"}

        # 5. Legacy frozen Drive folder safety check
        legacy_violation = False
        for fid in (self.s.gdrive_export_folder_id, self.s.gdrive_backup_folder_id):
            if fid.strip() == LEGACY_FROZEN_DRIVE_FOLDER_ID:
                legacy_violation = True
        for fname in (self.s.gdrive_export_folder_name, self.s.gdrive_backup_folder_name):
            if fname.strip().casefold() == LEGACY_FROZEN_DRIVE_FOLDER_NAME.casefold():
                legacy_violation = True
        for ldir in (self.s.memory_data_dir, self.s.local_export_dir, self.s.local_backup_dir):
            if ldir is not None and LEGACY_FROZEN_DRIVE_FOLDER_NAME in ldir.resolve().parts:
                legacy_violation = True
        if legacy_violation:
            items.append(
                {
                    "kind": "legacy_drive_guard_violation",
                    "target": "config",
                    "detail": "配置路径或目录 ID 命中冻结只读的旧版 Antigravity_Memory！",
                }
            )

        cnt = len(items)
        status = "ok" if cnt == 0 else "critical"
        severity = "info" if cnt == 0 else "critical"
        penalty = 0 if cnt == 0 else min(40, cnt * 20)
        return {
            "id": "storage_security",
            "title": "SQLite 完整性与 Fernet 加密隔离",
            "category": "security",
            "status": status,
            "severity": severity,
            "count": cnt,
            "score_penalty": penalty,
            "summary": (
                f"所有数据库 quick_check 通过，已抽检 {blobs_verified} 条 "
                "Fernet 密文载荷且 Zone 0/2/V2 零越界。"
                if cnt == 0
                else f"发现 {cnt} 项严重存储完整性或加密隔离异常，请立即排查！"
            ),
            "metrics": {
                "sqlite_checks": db_checks,
                "session_dbs_checked": session_dbs_checked,
                "session_dbs_failed": session_dbs_failed,
                "workspace_dbs_checked": workspace_dbs_checked,
                "workspace_dbs_failed": workspace_dbs_failed,
                "fernet_blobs_verified": blobs_verified,
                "non_fernet_blobs": unencrypted_blobs,
                "zone_isolation_violations": zone_leaks,
                "legacy_drive_safe": not legacy_violation,
                "storage": storage,
            },
            "items": items[:100],
            "can_autofix": False,
        }

    # ------------------------------------------------------------------
    # Safe Write Hygiene Action: Supersede Duplicate Fact (Zero Layer 0 touch!)
    # ------------------------------------------------------------------

    def supersede_fact(
        self,
        *,
        duplicate_fact_id: str,
        canonical_fact_id: str,
        dry_run: bool = True,
        now: float | None = None,
    ) -> dict[str, Any]:
        dup_id = str(duplicate_fact_id or "").strip()
        canon_id = str(canonical_fact_id or "").strip()
        if not dup_id or not canon_id:
            raise ApiError(
                422,
                "validation_error",
                "Both duplicate_fact_id and canonical_fact_id are required.",
            )
        if dup_id == canon_id:
            raise ApiError(
                422,
                "validation_error",
                "duplicate_fact_id and canonical_fact_id must be different.",
            )

        ts = float(self.owner._now() if now is None else now)
        self.owner.initialize()

        dup_fact = self.owner.get_fact(dup_id)
        if dup_fact is None:
            raise ApiError(404, "fact_not_found", f"Duplicate fact '{dup_id}' not found.")
        canon_fact = self.owner.get_fact(canon_id)
        if canon_fact is None:
            raise ApiError(404, "fact_not_found", f"Canonical fact '{canon_id}' not found.")

        if dup_fact["superseded_by"] is not None:
            raise ApiError(
                409,
                "already_superseded",
                f"Fact '{dup_id}' is already superseded by '{dup_fact['superseded_by']}'.",
            )
        if canon_fact["superseded_by"] is not None:
            raise ApiError(
                409,
                "canonical_not_active",
                f"Canonical fact '{canon_id}' is already superseded and cannot be canonical.",
            )

        dup_ev = set(dup_fact.get("evidence_event_ids") or ())
        canon_ev = set(canon_fact.get("evidence_event_ids") or ())
        merged_ev = sorted(dup_ev - canon_ev)

        actions = [
            f"Mark semantic_facts[{dup_id}].superseded_by = '{canon_id}'",
            f"Set semantic_facts[{dup_id}].valid_until = {ts:.2f}",
            f"Add fact_links edge '{canon_id}' -[supersedes]-> '{dup_id}'",
            (
                f"Copy {len(merged_ev)} evidence_event_ids to '{canon_id}' "
                "(Layer 0 events untouched)"
                if merged_ev
                else "No additional evidence_event_ids to copy (Layer 0 events untouched)"
            ),
        ]

        if dry_run:
            return {
                "dry_run": True,
                "applied": False,
                "duplicate_fact_id": dup_id,
                "canonical_fact_id": canon_id,
                "duplicate_fact": dup_fact,
                "canonical_fact": canon_fact,
                "merged_evidence_ids": merged_ev,
                "valid_until": ts,
                "actions": actions,
                "layer0_untouched": True,
            }

        with self.owner._lock:
            conn = self.owner._connect(readonly=False)
            try:
                conn.execute("BEGIN IMMEDIATE")
                row_dup = conn.execute(
                    "SELECT id, superseded_by FROM semantic_facts WHERE id=?", (dup_id,)
                ).fetchone()
                row_canon = conn.execute(
                    "SELECT id, superseded_by FROM semantic_facts WHERE id=?", (canon_id,)
                ).fetchone()
                if row_dup is None or row_canon is None:
                    raise ApiError(404, "fact_not_found", "Target fact no longer exists.")
                if row_dup["superseded_by"] is not None:
                    raise ApiError(
                        409,
                        "already_superseded",
                        f"Fact '{dup_id}' is already superseded.",
                    )
                if row_canon["superseded_by"] is not None:
                    raise ApiError(
                        409,
                        "canonical_not_active",
                        f"Canonical fact '{canon_id}' is no longer active.",
                    )

                conn.execute(
                    "UPDATE semantic_facts SET superseded_by=?, "
                    "valid_until=CASE WHEN valid_until IS NULL OR valid_until>? "
                    "THEN ? ELSE valid_until END, "
                    "updated_at=? WHERE id=? AND superseded_by IS NULL",
                    (canon_id, ts, ts, ts, dup_id),
                )
                conn.execute(
                    "INSERT OR REPLACE INTO fact_links("
                    "src_id, dst_id, relation, weight, created_at) "
                    "VALUES (?,?,?,?,?)",
                    (canon_id, dup_id, "supersedes", 1.0, ts),
                )
                for ev_id in merged_ev:
                    conn.execute(
                        "INSERT OR IGNORE INTO fact_evidence(fact_id, event_id) VALUES (?,?)",
                        (canon_id, ev_id),
                    )
                _bump_cursor(conn)
                conn.execute("COMMIT")
            except BaseException:
                conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()

        self.retriever.invalidate()
        self.invalidate_caches()
        updated_dup = self.owner.get_fact(dup_id)
        updated_canon = self.owner.get_fact(canon_id)
        return {
            "dry_run": False,
            "applied": True,
            "duplicate_fact_id": dup_id,
            "canonical_fact_id": canon_id,
            "duplicate_fact": updated_dup,
            "canonical_fact": updated_canon,
            "merged_evidence_ids": merged_ev,
            "valid_until": ts,
            "actions": actions,
            "layer0_untouched": True,
        }

    def dismiss_duplicate_pair(
        self,
        *,
        fact_id_a: str,
        fact_id_b: str,
        reason: str = "",
        now: float | None = None,
    ) -> dict[str, Any]:
        """Persist a canonical non-duplicate ("Keep Both") pair without mutating any facts."""
        a = str(fact_id_a or "").strip()
        b = str(fact_id_b or "").strip()
        if not a or not b:
            raise ApiError(
                422,
                "validation_error",
                "Both fact_id_a and fact_id_b are required.",
            )
        if a == b:
            raise ApiError(
                422,
                "validation_error",
                "fact_id_a and fact_id_b must be different.",
            )

        fa, fb = (a, b) if a < b else (b, a)
        clean_reason = clean_text(reason or "")[:200]
        ts = float(self.owner._now() if now is None else now)
        self.owner.initialize()

        already_dismissed = False
        saved_reason = clean_reason
        saved_ts = ts
        with self.owner._lock:
            conn = self.owner._connect(readonly=False)
            try:
                conn.execute("BEGIN IMMEDIATE")
                row_a = conn.execute(
                    "SELECT id, superseded_by FROM semantic_facts WHERE id=?", (fa,)
                ).fetchone()
                row_b = conn.execute(
                    "SELECT id, superseded_by FROM semantic_facts WHERE id=?", (fb,)
                ).fetchone()
                if row_a is None:
                    raise ApiError(404, "fact_not_found", f"Fact '{fa}' not found.")
                if row_b is None:
                    raise ApiError(404, "fact_not_found", f"Fact '{fb}' not found.")
                if row_a["superseded_by"] is not None:
                    raise ApiError(
                        409,
                        "fact_not_active",
                        f"Fact '{fa}' is already superseded and not active.",
                    )
                if row_b["superseded_by"] is not None:
                    raise ApiError(
                        409,
                        "fact_not_active",
                        f"Fact '{fb}' is already superseded and not active.",
                    )

                existing = conn.execute(
                    "SELECT reason, created_at FROM duplicate_dismissals "
                    "WHERE fact_a=? AND fact_b=?",
                    (fa, fb),
                ).fetchone()
                if existing is not None:
                    already_dismissed = True
                    saved_reason = str(existing["reason"] or "")
                    saved_ts = float(existing["created_at"])
                    conn.execute("ROLLBACK")
                else:
                    conn.execute(
                        "INSERT INTO duplicate_dismissals("
                        "fact_a, fact_b, reason, created_at) VALUES (?,?,?,?)",
                        (fa, fb, clean_reason, ts),
                    )
                    _bump_cursor(conn)
                    conn.execute("COMMIT")
            except BaseException:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()

        if not already_dismissed:
            self.invalidate_caches()

        return {
            "dismissed": True,
            "already_dismissed": already_dismissed,
            "fact_a_id": fa,
            "fact_b_id": fb,
            "reason": saved_reason,
            "created_at": float(saved_ts),
            "layer0_untouched": True,
            "both_facts_active": True,
        }

    def undismiss_duplicate_pair(
        self,
        *,
        fact_id_a: str,
        fact_id_b: str,
    ) -> dict[str, Any]:
        """Remove a persisted duplicate-fact dismissal so future checkups re-evaluate the pair."""
        a = str(fact_id_a or "").strip()
        b = str(fact_id_b or "").strip()
        if not a or not b:
            raise ApiError(
                422,
                "validation_error",
                "Both fact_id_a and fact_id_b are required.",
            )
        if a == b:
            raise ApiError(
                422,
                "validation_error",
                "fact_id_a and fact_id_b must be different.",
            )

        fa, fb = (a, b) if a < b else (b, a)
        self.owner.initialize()

        was_dismissed = False
        with self.owner._lock:
            conn = self.owner._connect(readonly=False)
            try:
                conn.execute("BEGIN IMMEDIATE")
                cur = conn.execute(
                    "DELETE FROM duplicate_dismissals WHERE fact_a=? AND fact_b=?",
                    (fa, fb),
                )
                was_dismissed = cur.rowcount > 0
                if was_dismissed:
                    _bump_cursor(conn)
                    conn.execute("COMMIT")
                else:
                    conn.execute("ROLLBACK")
            except BaseException:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()

        if was_dismissed:
            self.invalidate_caches()

        return {
            "undismissed": True,
            "was_dismissed": was_dismissed,
            "fact_a_id": fa,
            "fact_b_id": fb,
            "layer0_untouched": True,
        }

    def list_dismissed_duplicates(
        self,
        *,
        limit: int = 100,
        owner_conn: sqlite3.Connection | None = None,
        now: float | None = None,
    ) -> list[dict[str, Any]]:
        """List persisted non-duplicate pairs enriched with current fact topics and active flags."""
        eff_limit = max(1, int(limit))
        ts = float(self.owner._now() if now is None else now)
        own_conn = owner_conn is None
        conn = owner_conn
        if conn is None:
            db_path = getattr(self.owner, "db_path", None)
            if db_path is not None and (not Path(db_path).exists() or Path(db_path).is_symlink()):
                return []
            try:
                conn = self.owner._connect(readonly=True)
            except (sqlite3.Error, OSError, ValueError):
                return []

        try:
            try:
                rows = conn.execute(
                    "SELECT fact_a, fact_b, reason, created_at "
                    "FROM duplicate_dismissals "
                    "ORDER BY created_at DESC, fact_a ASC, fact_b ASC LIMIT ?",
                    (eff_limit,),
                ).fetchall()
            except sqlite3.OperationalError:
                return []
            if not rows:
                return []

            fact_ids = sorted(
                {
                    fid
                    for r in rows
                    for fid in (str(r["fact_a"] or "").strip(), str(r["fact_b"] or "").strip())
                    if fid
                }
            )
            fact_meta: dict[str, tuple[str, bool]] = {}
            chunk_sz = _sql_var_chunk_size(conn)
            for idx in range(0, len(fact_ids), chunk_sz):
                chunk = fact_ids[idx : idx + chunk_sz]
                placeholders = ",".join("?" for _ in chunk)
                try:
                    frows = conn.execute(
                        f"SELECT * FROM semantic_facts WHERE id IN ({placeholders})",
                        tuple(chunk),
                    ).fetchall()
                except sqlite3.OperationalError:
                    frows = []
                for fr in frows:
                    fid = str(fr["id"])
                    try:
                        decoded, _ = self.owner._decode_fact_row(
                            conn, fr, ts=ts, preloaded_evidence={}
                        )
                        fact_meta[fid] = (
                            str(decoded.get("topic") or ""),
                            bool(decoded.get("is_active")),
                        )
                    except Exception:
                        fact_meta[fid] = ("", False)

            items: list[dict[str, Any]] = []
            for r in rows:
                fa = str(r["fact_a"] or "").strip()
                fb = str(r["fact_b"] or "").strip()
                topic_a, active_a = fact_meta.get(fa, ("", False))
                topic_b, active_b = fact_meta.get(fb, ("", False))
                items.append(
                    {
                        "fact_a_id": fa,
                        "fact_b_id": fb,
                        "fact_a_topic": topic_a,
                        "fact_b_topic": topic_b,
                        "fact_a_active": active_a,
                        "fact_b_active": active_b,
                        "reason": str(r["reason"] or ""),
                        "created_at": float(r["created_at"]),
                    }
                )
            return items
        finally:
            if own_conn and conn is not None:
                conn.close()

    # ------------------------------------------------------------------
    # Explorer Read-Only Queries (Events + Reverse Links, Facts + Ego Graph, etc.)
    # ------------------------------------------------------------------

    def explore_events(
        self,
        *,
        source: str | None = None,
        archive_state: str = "all",
        tag: str | None = None,
        q: str | None = None,
        limit: int = 30,
        offset: int = 0,
        order: str = "desc",
    ) -> dict[str, Any]:
        self.owner.initialize()
        bounded = max(1, min(int(limit), 200))
        off = max(0, int(offset))
        direction = "ASC" if str(order).lower() == "asc" else "DESC"

        clauses: list[str] = []
        params: list[Any] = []
        if archive_state and archive_state != "all":
            clauses.append("archive_state=?")
            params.append(archive_state)
        if source:
            clauses.append("source_client=?")
            params.append(source)
        where = ("WHERE " + " AND ".join(clauses)) if clauses else ""

        conn = self.owner._connect(readonly=True)
        try:
            sources = [
                str(r[0])
                for r in conn.execute(
                    "SELECT DISTINCT source_client FROM events ORDER BY source_client ASC"
                ).fetchall()
            ]
            tag_needle = tag.strip().lstrip("#").casefold() if tag else ""
            q_needle = q.strip().casefold() if q else ""

            all_tags: set[str] = set()
            if not tag_needle and not q_needle:
                total = int(
                    conn.execute(f"SELECT COUNT(*) FROM events {where}", params).fetchone()[0]
                )
                rows = conn.execute(
                    f"SELECT * FROM events {where} "
                    f"ORDER BY timestamp_utc {direction}, seq {direction} LIMIT ? OFFSET ?",
                    (*params, bounded, off),
                ).fetchall()
                page_items = [
                    self.owner._decode_event_row(conn, r, include_amendments=False) for r in rows
                ]
                for ev in page_items:
                    if ev["tag"]:
                        all_tags.add(ev["tag"])
            else:
                rows = conn.execute(
                    f"SELECT * FROM events {where} "
                    f"ORDER BY timestamp_utc {direction}, seq {direction}",
                    params,
                ).fetchall()
                matched: list[dict[str, Any]] = []
                for r in rows:
                    ev = self.owner._decode_event_row(conn, r, include_amendments=False)
                    if ev["tag"]:
                        all_tags.add(ev["tag"])
                    if tag_needle and tag_needle not in ev["tag"].casefold():
                        continue
                    if q_needle:
                        hay = (
                            f"{ev['id']} {ev['source_client']} {ev['tag']} "
                            f"{ev['dialogue'].get('user', '')} "
                            f"{ev['dialogue'].get('assistant', '')}"
                        ).casefold()
                        if q_needle not in hay:
                            continue
                    matched.append(ev)
                total = len(matched)
                page_items = matched[off : off + bounded]

            # Batch-preload amendments for the returned page only (eliminates N+1 queries).
            page_ids = [ev["id"] for ev in page_items]
            amd_by_ev: dict[str, list[dict[str, Any]]] = {}
            amd_chunk_size = _sql_var_chunk_size(conn)
            for start_i in range(0, len(page_ids), amd_chunk_size):
                chunk = page_ids[start_i : start_i + amd_chunk_size]
                ph = ",".join("?" for _ in chunk)
                arows = conn.execute(
                    f"SELECT id, event_id, kind, author, content_blob, created_at "
                    f"FROM event_amendments WHERE event_id IN ({ph}) ORDER BY created_at ASC",
                    tuple(chunk),
                ).fetchall()
                for ar in arows:
                    ev_id = str(ar["event_id"])
                    content = self.owner.vault.open(
                        f"owner:amendment:{ar['id']}", ar["content_blob"]
                    )
                    amd_by_ev.setdefault(ev_id, []).append(
                        {
                            "id": str(ar["id"]),
                            "event_id": ev_id,
                            "kind": str(ar["kind"]),
                            "author": str(ar["author"]),
                            "content": str(content),
                            "created_at": float(ar["created_at"]),
                        }
                    )

            final_items: list[dict[str, Any]] = []
            for ev in page_items:
                amds = amd_by_ev.get(ev["id"], [])
                ev["amendments"] = amds
                ev["amendments_count"] = len(amds)
                if self.svc.agy is not None:
                    ev = self.svc.agy.view.annotate(ev)
                final_items.append(ev)
        finally:
            conn.close()

        return {
            "items": final_items,
            "total": total,
            "limit": bounded,
            "offset": off,
            "sources": sources,
            "tags": sorted(all_tags),
        }

    def get_event_with_reverse_links(self, event_id: str) -> dict[str, Any] | None:
        self.owner.initialize()
        ts = self.owner._now()
        conn = self.owner._connect(readonly=True)
        try:
            row = conn.execute("SELECT * FROM events WHERE id=?", (event_id,)).fetchone()
            if row is None:
                return None
            ev = self.owner._decode_event_row(conn, row, include_amendments=True)

            # Reverse-linked semantic facts citing this event
            frows = conn.execute(
                "SELECT sf.* FROM semantic_facts sf "
                "JOIN fact_evidence fe ON fe.fact_id = sf.id "
                "WHERE fe.event_id=? ORDER BY sf.updated_at DESC",
                (event_id,),
            ).fetchall()
            preloaded_ev = self.owner._preload_fact_evidence(conn) if frows else {}
            reverse_facts: list[dict[str, Any]] = []
            for fr in frows:
                fact, _ = self.owner._decode_fact_row(
                    conn, fr, ts=ts, preloaded_evidence=preloaded_ev
                )
                reverse_facts.append(
                    {
                        "id": fact["id"],
                        "topic": fact["topic"],
                        "text": fact["text"],
                        "category": fact["category"],
                        "is_active": fact["is_active"],
                        "valid_from": fact["valid_from"],
                        "valid_until": fact["valid_until"],
                        "superseded_by": fact["superseded_by"],
                        "updated_at": fact["updated_at"],
                    }
                )

            # Reverse-linked episodes citing this event
            erows = conn.execute(
                "SELECT ep.* FROM episodes ep "
                "JOIN episode_evidence ee ON ee.episode_id = ep.id "
                "WHERE ee.event_id=? ORDER BY ep.end_ts DESC",
                (event_id,),
            ).fetchall()
            reverse_episodes: list[dict[str, Any]] = []
            for er in erows:
                ep = self.owner._decode_episode_row(conn, er, include_events=False)
                reverse_episodes.append(
                    {
                        "id": ep["id"],
                        "batch_id": ep["batch_id"],
                        "period": ep["period"],
                        "month": ep["month"],
                        "overview": ep["overview"],
                        "tags": ep["tags"],
                    }
                )
        finally:
            conn.close()

        if self.svc.agy is not None:
            ev = self.svc.agy.view.annotate(ev)
        ev["reverse_facts"] = reverse_facts
        ev["reverse_episodes"] = reverse_episodes
        return ev

    def explore_facts(
        self,
        *,
        status: str = "active",
        category: str | None = None,
        tag: str | None = None,
        entity: str | None = None,
        q: str | None = None,
        limit: int = 30,
        offset: int = 0,
    ) -> dict[str, Any]:
        self.owner.initialize()
        ts = self.owner._now()
        bounded = max(1, min(int(limit), 200))
        off = max(0, int(offset))

        conn = self.owner._connect(readonly=True)
        try:
            rows = conn.execute("SELECT * FROM semantic_facts ORDER BY updated_at DESC").fetchall()
            preloaded_ev = self.owner._preload_fact_evidence(conn)
            link_counts: dict[str, int] = {}
            for lr in conn.execute("SELECT src_id, dst_id FROM fact_links").fetchall():
                s_id = str(lr["src_id"])
                d_id = str(lr["dst_id"])
                link_counts[s_id] = link_counts.get(s_id, 0) + 1
                link_counts[d_id] = link_counts.get(d_id, 0) + 1

            categories: set[str] = set()
            cnt_active = 0
            cnt_sup = 0
            cnt_all = 0
            matched: list[dict[str, Any]] = []

            tag_needle = tag.strip().lstrip("#").casefold() if tag else ""
            ent_needle = entity.strip().casefold() if entity else ""
            q_needle = q.strip().casefold() if q else ""

            for r in rows:
                fact, _ = self.owner._decode_fact_row(
                    conn, r, ts=ts, preloaded_evidence=preloaded_ev
                )
                cnt_all += 1
                is_superseded = fact["superseded_by"] is not None
                if fact["is_active"]:
                    cnt_active += 1
                if is_superseded:
                    cnt_sup += 1
                if fact["category"]:
                    categories.add(fact["category"])

                if status == "active" and not fact["is_active"]:
                    continue
                if status == "superseded" and not is_superseded:
                    continue
                if category and fact["category"] != category:
                    continue
                if tag_needle and not any(tag_needle in t.casefold() for t in fact["tags"]):
                    continue
                if ent_needle and not any(ent_needle in e.casefold() for e in fact["entities"]):
                    continue
                if q_needle:
                    hay = (
                        f"{fact['id']} {fact['topic']} {fact['text']} "
                        f"{' '.join(fact['tags'])} {' '.join(fact['entities'])}"
                    ).casefold()
                    if q_needle not in hay:
                        continue
                fact["links_count"] = link_counts.get(fact["id"], 0)
                fact["evidence_count"] = len(fact["evidence_event_ids"])
                matched.append(fact)
        finally:
            conn.close()

        return {
            "items": matched[off : off + bounded],
            "total": len(matched),
            "limit": bounded,
            "offset": off,
            "categories": sorted(categories),
            "counts": {"active": cnt_active, "superseded": cnt_sup, "all": cnt_all},
        }

    def get_fact_ego_graph(self, fact_id: str) -> dict[str, Any] | None:
        self.owner.initialize()
        ts = self.owner._now()
        center = self.owner.get_fact(fact_id)
        if center is None:
            return None

        conn = self.owner._connect(readonly=True)
        try:
            # Build entity norms for center fact
            ent_rows = conn.execute(
                "SELECT entity_norm, entity_label FROM fact_entities WHERE fact_id=?",
                (fact_id,),
            ).fetchall()
            nodes_map: dict[str, dict[str, Any]] = {
                fact_id: {
                    "id": fact_id,
                    "kind": "fact",
                    "label": center["topic"] or fact_id,
                    "topic": center["topic"],
                    "text": center["text"],
                    "category": center["category"],
                    "is_center": True,
                    "is_active": center["is_active"],
                    "heat": center["heat"],
                }
            }
            edges: list[dict[str, Any]] = []
            seen_edges: set[tuple[str, str, str]] = set()
            neighbor_fact_ids: set[str] = set()

            def _add_edge(src: str, dst: str, kind: str, relation: str, weight: float) -> None:
                key = (src, dst, f"{kind}:{relation}")
                if key not in seen_edges:
                    seen_edges.add(key)
                    edges.append(
                        {
                            "source": src,
                            "target": dst,
                            "kind": kind,
                            "relation": relation,
                            "weight": round(float(weight), 3),
                        }
                    )

            for er in ent_rows:
                enorm = str(er["entity_norm"])
                try:
                    elabel = str(
                        self.owner.vault.open(
                            f"owner-memory:ent:{fact_id}:{enorm}", er["entity_label"]
                        )
                    )
                except Exception:
                    elabel = enorm[:12]
                ent_node_id = f"ent:{enorm[:16]}"
                peer_rows = conn.execute(
                    "SELECT fact_id FROM fact_entities WHERE entity_norm=?", (enorm,)
                ).fetchall()
                peer_ids = [str(pr["fact_id"]) for pr in peer_rows]
                nodes_map[ent_node_id] = {
                    "id": ent_node_id,
                    "kind": "entity",
                    "label": elabel,
                    "fact_count": len(peer_ids),
                }
                _add_edge(fact_id, ent_node_id, "has_entity", "mentions", 1.0)
                for pid in peer_ids:
                    if pid != fact_id:
                        neighbor_fact_ids.add(pid)
                        _add_edge(ent_node_id, pid, "shared_entity", "shared_entity", 0.72)

            # Direct explicit fact_links
            for lk in center.get("links") or ():
                src = str(lk["src_id"])
                dst = str(lk["dst_id"])
                rel = str(lk["relation"])
                w = float(lk["weight"])
                other = dst if src == fact_id else src
                if other != fact_id:
                    neighbor_fact_ids.add(other)
                _add_edge(src, dst, "fact_link", rel, w)

            # Decode all neighbor facts
            if neighbor_fact_ids:
                neighbor_list = list(neighbor_fact_ids)
                neighbor_chunk_size = _sql_var_chunk_size(conn)
                nrows: list[sqlite3.Row] = []
                for start_i in range(0, len(neighbor_list), neighbor_chunk_size):
                    chunk = neighbor_list[start_i : start_i + neighbor_chunk_size]
                    ph = ",".join("?" for _ in chunk)
                    nrows.extend(
                        conn.execute(
                            f"SELECT * FROM semantic_facts WHERE id IN ({ph})",
                            tuple(chunk),
                        ).fetchall()
                    )
                found_neighbors: set[str] = set()
                for nr in nrows:
                    nf, _ = self.owner._decode_fact_row(conn, nr, ts=ts)
                    found_neighbors.add(nf["id"])
                    nodes_map[nf["id"]] = {
                        "id": nf["id"],
                        "kind": "fact",
                        "label": nf["topic"] or nf["id"],
                        "topic": nf["topic"],
                        "text": nf["text"],
                        "category": nf["category"],
                        "is_center": False,
                        "is_active": nf["is_active"],
                        "heat": nf["heat"],
                    }
                # Prune edges pointing to missing facts
                valid_node_ids = set(nodes_map)
                edges = [
                    e
                    for e in edges
                    if e["source"] in valid_node_ids and e["target"] in valid_node_ids
                ]
        finally:
            conn.close()

        return {
            "center_id": fact_id,
            "center_fact": center,
            "nodes": list(nodes_map.values()),
            "edges": edges,
        }

    def explore_episodes(
        self,
        *,
        month: str | None = None,
        tag: str | None = None,
        q: str | None = None,
        limit: int = 30,
        offset: int = 0,
    ) -> dict[str, Any]:
        self.owner.initialize()
        bounded = max(1, min(int(limit), 200))
        off = max(0, int(offset))
        conn = self.owner._connect(readonly=True)
        try:
            months = [
                str(r[0])
                for r in conn.execute(
                    "SELECT DISTINCT month FROM episodes ORDER BY month DESC"
                ).fetchall()
            ]
        finally:
            conn.close()

        all_eps: list[dict[str, Any]] = []
        ep_off = 0
        while True:
            page = self.owner.list_episodes(month=month, tag=tag, limit=200, offset=ep_off)
            batch = page["items"]
            if not batch:
                break
            all_eps.extend(batch)
            ep_off += len(batch)
            if ep_off >= int(page["total"]):
                break
        if q and q.strip():
            needle = q.strip().casefold()
            all_eps = [
                ep
                for ep in all_eps
                if needle
                in (
                    f"{ep['id']} {ep['period']} {' '.join(ep['tags'])} "
                    f"{ep['overview']} {' '.join(ep['bullets'])}"
                ).casefold()
            ]
        return {
            "items": all_eps[off : off + bounded],
            "total": len(all_eps),
            "limit": bounded,
            "offset": off,
            "months": months,
        }

    def explore_notebook(
        self,
        *,
        section: str | None = None,
        tag: str | None = None,
        q: str | None = None,
        include_revisions: bool = True,
    ) -> dict[str, Any]:
        self.owner.initialize()
        entries = self.owner.list_notebook_entries(section=section, tag=tag)
        if q and q.strip():
            needle = q.strip().casefold()
            entries = [
                e
                for e in entries
                if needle
                in (
                    f"{e['id']} {e['section']} {e['title']} {e['content']} {' '.join(e['tags'])}"
                ).casefold()
            ]
        enriched: list[dict[str, Any]] = []
        for e in entries:
            item = dict(e)
            if include_revisions:
                item["revisions"] = self.owner.list_notebook_revisions(e["id"])
            else:
                item["revisions"] = []
            enriched.append(item)
        evergreen_md = self.owner.render_notebook_markdown(include_index=False)
        return {
            "entries": enriched,
            "total": len(enriched),
            "evergreen_markdown": evergreen_md,
            "pinned_chars": len(evergreen_md),
        }

    def explore_notes(
        self,
        *,
        category: str | None = None,
        tag: str | None = None,
        q: str | None = None,
    ) -> dict[str, Any]:
        self.owner.initialize()
        all_docs = self.owner.list_note_docs()
        categories = sorted({d["category"] for d in all_docs if d["category"]})
        docs = self.owner.list_note_docs(category=category, tag=tag)
        if q and q.strip():
            needle = q.strip().casefold()
            docs = [
                d
                for d in docs
                if needle
                in (
                    f"{d['slug']} {d['title']} {d['category']} {' '.join(d['tags'])} {d['content']}"
                ).casefold()
            ]
        items = [{**d, "chars": len(d["content"])} for d in docs]
        return {"items": items, "total": len(items), "categories": categories}

    def _public_experiences_by_lineage(self) -> dict[str, dict[str, Any]]:
        """Return latest Zone 0 public_experience per non-empty lineage_id."""
        if not hasattr(self.world, "list_public_experiences"):
            return {}
        try:
            pub_items = _call_store_method(self.world.list_public_experiences, limit=500) or ()
        except Exception:
            return {}
        by_lid: dict[str, dict[str, Any]] = {}
        for pitem in pub_items:
            if not isinstance(pitem, dict) or not pitem.get("id"):
                continue
            lid = str(pitem.get("lineage_id") or "").strip()
            if not lid:
                continue
            prev = by_lid.get(lid)
            cur_ts = float(pitem.get("updated_at") or pitem.get("created_at") or 0.0)
            prev_ts = (
                float(prev.get("updated_at") or prev.get("created_at") or 0.0)
                if prev is not None
                else -1.0
            )
            if prev is None or cur_ts >= prev_ts:
                by_lid[lid] = pitem
        return by_lid

    def self_stats(self, *, now: float | None = None) -> dict[str, Any]:
        default = {
            "available": False,
            "self_events_count": 0,
            "self_facts_count": 0,
            "self_personal_count": 0,
            "self_social_count": 0,
            "self_with_public_lens": 0,
        }
        self_store = getattr(self.svc, "self_store", None)
        if self_store is None or not hasattr(self_store, "stats"):
            return default
        try:
            raw = _call_store_method(self_store.stats, now=now)
        except Exception:
            return default
        if not isinstance(raw, dict):
            return default
        ev_cnt = int(raw.get("self_events_count", raw.get("events_count", 0)) or 0)
        fact_cnt = int(
            raw.get(
                "self_facts_count",
                raw.get("facts_count", raw.get("active_facts_count", 0)),
            )
            or 0
        )
        pers_cnt = int(raw.get("self_personal_count", raw.get("personal_count", 0)) or 0)
        soc_cnt = int(raw.get("self_social_count", raw.get("social_count", 0)) or 0)
        pub_lens_cnt = 0
        if fact_cnt > 0 and hasattr(self_store, "list_facts"):
            pub_by_lid = self._public_experiences_by_lineage()
            if pub_by_lid:
                try:
                    raw_self = _call_store_method(
                        self_store.list_facts,
                        include_all_domains=True,
                        include_superseded=False,
                        limit=500,
                        now=now,
                    )
                    self_rows = (
                        raw_self.get("items", ())
                        if isinstance(raw_self, dict)
                        else (raw_self or ())
                    )
                    for sf in self_rows or ():
                        if isinstance(sf, dict):
                            lid = str(sf.get("lineage_id") or "").strip()
                            if lid and lid in pub_by_lid:
                                pub_lens_cnt += 1
                except Exception:
                    pub_lens_cnt = 0
        return {
            **raw,
            "available": True,
            "self_events_count": ev_cnt,
            "self_facts_count": fact_cnt,
            "self_personal_count": pers_cnt,
            "self_social_count": soc_cnt,
            "self_with_public_lens": pub_lens_cnt,
        }

    def world_stats(self, *, now: float | None = None) -> dict[str, Any]:
        self.world.initialize()
        raw = dict(_call_store_method(self.world.stats, now=now) or {})
        if "public_experiences_count" not in raw:
            if hasattr(self.world, "list_public_experiences"):
                try:
                    raw["public_experiences_count"] = len(
                        _call_store_method(self.world.list_public_experiences, limit=500) or ()
                    )
                except Exception:
                    raw["public_experiences_count"] = 0
            else:
                raw["public_experiences_count"] = 0
        else:
            raw["public_experiences_count"] = int(raw.get("public_experiences_count") or 0)
        return raw

    def overview(self, *, now: float | None = None) -> dict[str, Any]:
        ts = time.time() if now is None else float(now)
        sessions = self.sessions.list_sessions()
        return {
            "owner": self.owner.stats(now=ts),
            "self": self.self_stats(now=ts),
            "client_activity": self.client_activity_detailed(),
            "sessions": {
                "count": len(sessions),
                "total_dual_entries": sum(int(s["dual_entries_count"]) for s in sessions),
                "total_dual_chars": sum(int(s["dual_chars"]) for s in sessions),
                "total_failed_slices": sum(int(s["archive_failed_slices"]) for s in sessions),
                "total_unconfirmed_slices": sum(
                    int(s["archive_unconfirmed_slices"]) for s in sessions
                ),
            },
            "world": self.world_stats(now=ts),
            "knowledge": (
                self.svc.knowledge.stats()
                if (self.s.knowledge_enabled and getattr(self.svc, "knowledge", None) is not None)
                else {}
            ),
            "storage": self.storage_summary(),
        }

    def explore_self_facts(
        self,
        *,
        tier: str | None = None,
        domain_scope: str | None = None,
        source: str | None = None,
        include_superseded: bool = False,
        limit: int = 100,
    ) -> dict[str, Any]:
        bounded = max(1, min(int(limit), 500))
        stats = self.self_stats()
        self_store = getattr(self.svc, "self_store", None)
        if self_store is None or not hasattr(self_store, "list_facts"):
            return {"available": False, "stats": stats, "items": [], "total": 0}
        clean_tier = str(tier or "").strip() or None
        clean_domain = str(domain_scope or "").strip() or None
        clean_source = str(source or "").strip() or None
        has_filter = bool(clean_tier or clean_domain or clean_source)
        try:
            raw_res = _call_store_method(
                self_store.list_facts,
                include_all_domains=True,
                caller_domain=clean_domain or "",
                domain_scope=clean_domain,
                visibility_tier=clean_tier,
                tier=clean_tier,
                source=clean_source,
                sources=[clean_source] if clean_source else None,
                include_superseded=include_superseded,
                limit=max(bounded, 500) if has_filter else bounded,
            )
        except Exception:
            return {"available": False, "stats": stats, "items": [], "total": 0}
        pub_by_lid = self._public_experiences_by_lineage()
        raw_items = raw_res.get("items", ()) if isinstance(raw_res, dict) else (raw_res or ())
        items: list[dict[str, Any]] = []
        for row in raw_items or ():
            if not isinstance(row, dict):
                continue
            row_tier = str(row.get("visibility_tier") or "self_personal")
            row_domain = str(row.get("domain_scope") or "")
            row_source = str(row.get("source") or "")
            if clean_tier and row_tier != clean_tier:
                continue
            if clean_domain and row_domain != clean_domain:
                continue
            if clean_source and row_source.casefold() != clean_source.casefold():
                continue
            lid = str(row.get("lineage_id") or "").strip()
            matched_pub = pub_by_lid.get(lid) if lid else None
            enriched = dict(row)
            if matched_pub is not None:
                enriched["has_public_lens"] = True
                enriched["public_summary"] = str(
                    matched_pub.get("summary") or matched_pub.get("text") or ""
                )
                enriched["public_experience_id"] = str(matched_pub["id"])
            else:
                enriched["has_public_lens"] = False
                enriched["public_summary"] = ""
                enriched["public_experience_id"] = None
            items.append(enriched)
            if len(items) >= bounded:
                break
        return {"available": True, "stats": stats, "items": items, "total": len(items)}

    def explore_world_experiences(
        self,
        *,
        source: str | None = None,
        limit: int = 100,
    ) -> dict[str, Any]:
        self.world.initialize()
        bounded = max(1, min(int(limit), 500))
        stats = self.world_stats()
        if not hasattr(self.world, "list_public_experiences"):
            return {"available": False, "stats": stats, "items": [], "total": 0}
        clean_source = str(source or "").strip() or None
        try:
            raw_items = _call_store_method(
                self.world.list_public_experiences,
                limit=bounded,
                source=clean_source,
            )
        except Exception:
            return {"available": False, "stats": stats, "items": [], "total": 0}
        items: list[dict[str, Any]] = []
        for row in raw_items or ():
            if not isinstance(row, dict):
                continue
            if clean_source and str(row.get("source") or "").casefold() != clean_source.casefold():
                continue
            items.append(dict(row))
            if len(items) >= bounded:
                break
        return {"available": True, "stats": stats, "items": items, "total": len(items)}

    def explore_sessions(self, *, q: str | None = None) -> dict[str, Any]:
        all_sessions = self.sessions.list_sessions()
        enriched: list[dict[str, Any]] = []
        for s in all_sessions:
            parsed = _parse_zone1_session_scope(
                str(s.get("scope") or ""),
                archived_owner_legacy=bool(s.get("archived_owner_legacy")),
            )
            enriched.append(
                {
                    **s,
                    "display_label": parsed["label"],
                    "platform": parsed["platform"],
                    "platform_label": parsed["platform_label"],
                    "session_kind": parsed["session_kind"],
                    "archived_owner_legacy": parsed["archived_owner_legacy"],
                }
            )
        summary = {
            "count": len(enriched),
            "total_dual_entries": sum(int(s["dual_entries_count"]) for s in enriched),
            "total_dual_chars": sum(int(s["dual_chars"]) for s in enriched),
            "total_failed_slices": sum(int(s["archive_failed_slices"]) for s in enriched),
            "total_unconfirmed_slices": sum(int(s["archive_unconfirmed_slices"]) for s in enriched),
        }
        items = enriched
        if q and q.strip():
            needle = q.strip().casefold()
            items = [
                s
                for s in enriched
                if needle in str(s["scope"]).casefold()
                or needle in str(s.get("display_label") or "").casefold()
            ]
        return {"items": items, "total": len(items), "summary": summary}

    def explore_world(self, *, include_settled: bool = True, limit: int = 50) -> dict[str, Any]:
        self.world.initialize()
        now = self.world._now()
        bounded = max(1, min(int(limit), 100))
        interaction_max_age = max(now, 43200.0) if include_settled else 43200.0
        pub_exps = (
            list(_call_store_method(self.world.list_public_experiences, limit=bounded) or ())
            if hasattr(self.world, "list_public_experiences")
            else []
        )
        return {
            "stats": self.world_stats(now=now),
            "public_experiences": pub_exps,
            "ledger": self.world.read_ledger(
                include_settled=include_settled, limit=bounded, now=now
            ),
            "interactions": self.world.list_public_interactions(
                limit=bounded, max_age_seconds=interaction_max_age, now=now
            ),
            "shares": self.world.list_group_shares(status="all", limit=bounded, now=now),
            "world_events": self.world.list_world_events(limit=bounded, now=now),
        }

    def explore_workspaces(
        self,
        *,
        workspace_id: str | None = None,
        kind: str | None = None,
        harness: str | None = None,
        q: str | None = None,
        include_superseded: bool = False,
        limit: int = 50,
        offset: int = 0,
    ) -> dict[str, Any]:
        ws_mgr = getattr(self.svc, "workspaces", None)
        if ws_mgr is None:
            return {"workspaces": [], "entries": [], "total_entries": 0}
        if hasattr(ws_mgr, "explore_workspaces"):
            return ws_mgr.explore_workspaces(
                workspace_id=workspace_id,
                kind=kind,
                harness=harness,
                q=q,
                include_superseded=include_superseded,
                limit=limit,
                offset=offset,
            )

        bounded = max(1, min(int(limit), 200))
        off = max(0, int(offset))
        clean_ws = str(workspace_id).strip() if workspace_id else ""
        if clean_ws:
            clean_ws, _, _ = ws_mgr.db_path(clean_ws)
        clean_kind = str(kind).strip().lower() if kind else ""
        clean_harness = str(harness).strip() if harness else ""
        q_needle = str(q).strip().casefold() if q else ""

        raw_workspaces = ws_mgr.list_workspaces()
        workspaces_out: list[dict[str, Any]] = []
        matched_entries: list[dict[str, Any]] = []

        for ws in raw_workspaces:
            ws_id = str(ws["workspace_id"])
            whash = str(ws.get("workspace_hash") or "")
            db_file = ws_mgr.workspaces_dir / f"{whash}.sqlite3"
            db_bytes = _file_size(db_file)

            all_entries = ws_mgr.list_entries(ws_id, include_superseded=True, limit=200).get(
                "items", []
            )
            active_entries = [e for e in all_entries if e.get("superseded_by") is None]
            sem_cnt = sum(1 for e in active_entries if e.get("vector_kind") == "semantic")
            kinds_breakdown: dict[str, int] = {}
            for e in active_entries:
                ek = str(e.get("kind") or "note")
                kinds_breakdown[ek] = kinds_breakdown.get(ek, 0) + 1

            workspaces_out.append(
                {
                    "workspace_id": ws_id,
                    "workspace_hash": whash,
                    "entries_count": int(
                        ws.get("entries_count", ws.get("entry_count", len(all_entries)))
                    ),
                    "active_count": int(
                        ws.get("active_count", ws.get("active_entry_count", len(active_entries)))
                    ),
                    "semantic_vector_count": sem_cnt,
                    "cursor": int(ws.get("cursor", 0)),
                    "updated_at": float(ws.get("updated_at", 0.0)),
                    "db_bytes": db_bytes,
                    "kinds_breakdown": kinds_breakdown,
                }
            )

            if clean_ws and ws_id != clean_ws:
                continue

            for entry in all_entries:
                if not include_superseded and entry.get("superseded_by") is not None:
                    continue
                if clean_kind and str(entry.get("kind") or "").lower() != clean_kind:
                    continue
                if clean_harness and str(entry.get("harness") or "") != clean_harness:
                    continue
                if q_needle:
                    hay = " ".join(
                        [
                            ws_id,
                            str(entry.get("summary") or ""),
                            str(entry.get("body") or ""),
                            " ".join(str(f) for f in (entry.get("files") or ())),
                            " ".join(str(t) for t in (entry.get("tags") or ())),
                            str(entry.get("commit_sha") or ""),
                            str(entry.get("harness") or ""),
                            str(entry.get("kind") or ""),
                        ]
                    ).casefold()
                    if q_needle not in hay:
                        continue
                matched_entries.append(entry)

        matched_entries.sort(
            key=lambda e: (-float(e.get("updated_at") or 0.0), -int(e.get("seq") or 0))
        )
        return {
            "workspaces": workspaces_out,
            "entries": matched_entries[off : off + bounded],
            "total_entries": len(matched_entries),
        }

    def explore_entity_timeline(
        self,
        entity: str,
        *,
        include_evidence: bool = True,
        limit: int = 100,
    ) -> dict[str, Any]:
        raw_entity = str(entity or "").strip()
        if not raw_entity:
            raise ApiError(422, "validation_error", "Entity query must be non-empty.")

        self.owner.initialize()
        if hasattr(self.owner, "get_entity_timeline"):
            return self.owner.get_entity_timeline(
                raw_entity,
                include_evidence=include_evidence,
                limit=limit,
            )

        bounded = max(1, min(int(limit), 300))
        resolver = EntityResolver(self.s)
        canonical_label = resolver._names.get(raw_entity.casefold(), raw_entity)
        spellings = list(
            dict.fromkeys(
                s
                for s in (
                    canonical_label,
                    raw_entity,
                    *resolver._spellings.get(canonical_label, ()),
                )
                if str(s).strip()
            )
        )
        alias_folds = {s.casefold() for s in spellings}

        all_facts: list[dict[str, Any]] = []
        off = 0
        while True:
            page = self.owner.list_facts(include_superseded=True, limit=200, offset=off)
            batch = list(page.get("items") or ())
            if not batch:
                break
            all_facts.extend(batch)
            off += len(batch)
            if off >= int(page.get("total") or 0):
                break

        facts_by_id = {str(f["id"]): dict(f) for f in all_facts}
        # Predecessors & successors along superseded_by and fact_links(relation='supersedes')
        preds_by_id: dict[str, set[str]] = {fid: set() for fid in facts_by_id}
        succs_by_id: dict[str, set[str]] = {fid: set() for fid in facts_by_id}
        for fid, f in facts_by_id.items():
            sup = f.get("superseded_by")
            if sup and str(sup) in facts_by_id and str(sup) != fid:
                succs_by_id[fid].add(str(sup))
                preds_by_id[str(sup)].add(fid)

        conn = self.owner._connect(readonly=True)
        try:
            for lr in conn.execute(
                "SELECT src_id, dst_id FROM fact_links WHERE relation='supersedes'"
            ).fetchall():
                newer_id = str(lr["src_id"])
                older_id = str(lr["dst_id"])
                if newer_id in facts_by_id and older_id in facts_by_id and newer_id != older_id:
                    preds_by_id[newer_id].add(older_id)
                    succs_by_id[older_id].add(newer_id)
        finally:
            conn.close()

        seed_ids: set[str] = set()
        matched_aliases_set: set[str] = set()
        for fid, f in facts_by_id.items():
            for ent in f.get("entities") or ():
                ent_clean = str(ent or "").strip()
                if ent_clean and ent_clean.casefold() in alias_folds:
                    seed_ids.add(fid)
                    matched_aliases_set.add(ent_clean)

        # Traverse lineage both backward and forward from seed facts
        included_ids: set[str] = set(seed_ids)
        queue: list[str] = list(seed_ids)
        while queue:
            cur = queue.pop()
            for nb in (*preds_by_id.get(cur, ()), *succs_by_id.get(cur, ())):
                if nb not in included_ids:
                    included_ids.add(nb)
                    queue.append(nb)

        ordered_all = sorted(
            (facts_by_id[fid] for fid in included_ids),
            key=lambda f: (
                float(f.get("valid_from") or 0.0),
                float(f.get("created_at") or 0.0),
                str(f.get("id") or ""),
            ),
        )
        total_matched = len(ordered_all)
        capped_facts = ordered_all[-bounded:] if len(ordered_all) > bounded else ordered_all
        capped_id_set = {str(f["id"]) for f in capped_facts}

        ev_cache: dict[str, dict[str, Any] | None] = {}
        timeline_items: list[dict[str, Any]] = []
        for f in capped_facts:
            fid = str(f["id"])
            item = dict(f)
            item["supersedes_ids"] = sorted(
                pid for pid in preds_by_id.get(fid, ()) if pid in facts_by_id
            )
            if include_evidence:
                ev_list: list[dict[str, Any]] = []
                for eid in item.get("evidence_event_ids") or ():
                    eid_str = str(eid).strip()
                    if not eid_str:
                        continue
                    if eid_str not in ev_cache:
                        ev_cache[eid_str] = self.owner.get_event(eid_str)
                    ev_obj = ev_cache[eid_str]
                    if ev_obj is not None:
                        ev_list.append(ev_obj)
                item["evidence_events"] = ev_list
            timeline_items.append(item)

        # Group connected lineages into chains
        visited_chain: set[str] = set()
        chains: list[dict[str, Any]] = []
        items_by_id = {str(it["id"]): it for it in timeline_items}
        for it in timeline_items:
            start_id = str(it["id"])
            if start_id in visited_chain:
                continue
            comp: set[str] = {start_id}
            c_queue = [start_id]
            while c_queue:
                cid = c_queue.pop()
                neighbors = (
                    preds_by_id.get(cid, set()) | succs_by_id.get(cid, set())
                ) & capped_id_set
                for nb in neighbors:
                    if nb not in comp:
                        comp.add(nb)
                        c_queue.append(nb)
            visited_chain.update(comp)
            comp_steps = [
                items_by_id[fid] for fid in [str(x["id"]) for x in timeline_items] if fid in comp
            ]
            active_heads = [s for s in comp_steps if s.get("is_active")]
            head = active_heads[-1] if active_heads else comp_steps[-1]
            chains.append(
                {
                    "chain_id": f"chain_{len(chains) + 1}",
                    "head_fact_id": str(head["id"]),
                    "is_active": bool(active_heads),
                    "step_count": len(comp_steps),
                    "fact_ids": [str(s["id"]) for s in comp_steps],
                }
            )

        active_count = sum(1 for it in timeline_items if it.get("is_active"))
        historical_count = len(timeline_items) - active_count
        return {
            "entity": canonical_label,
            "matched_aliases": sorted(matched_aliases_set),
            "active_count": active_count,
            "historical_count": historical_count,
            "total": total_matched,
            "chains": chains,
            "items": timeline_items,
        }

    # ------------------------------------------------------------------
    # Full Multi-Layer Constellation Graph (Graph-First Interactive UI)
    # ------------------------------------------------------------------

    def build_constellation_graph(
        self,
        *,
        include_superseded: bool = True,
        max_facts: int | None = None,
        max_events: int | None = None,
        max_episodes: int | None = None,
        max_notebook: int | None = None,
        max_notes: int | None = None,
        max_sessions: int | None = None,
        compact_events: bool = False,
        include_topics: bool = False,
        include_knowledge: bool = True,
        tier: Literal["core", "galaxy", "full"] = "full",
        include_checkup: bool = True,
        refresh: bool = False,
        now: float | None = None,
    ) -> dict[str, Any]:
        """Load every eligible node by default. Explicit limits apply only to that layer."""
        if tier not in ("core", "galaxy", "full"):
            raise ValueError(f"Unsupported constellation tier: {tier!r}")
        limits = {
            "facts": max_facts,
            "events": max_events,
            "episodes": max_episodes,
            "notebook": max_notebook,
            "notes": max_notes,
            "sessions": max_sessions,
        }
        if any(n is not None and (type(n) is not int or n < 1) for n in limits.values()):
            raise ValueError("Graph limits must be positive integers or None")
        truncated = dict.fromkeys(limits, False)

        def window[T](layer: str, rows: Iterable[T]) -> Iterator[T]:
            limit = limits[layer]
            for i, row in enumerate(rows):
                if limit is not None and i >= limit:
                    truncated[layer] = True
                    break
                yield row

        self.owner.initialize()
        self.world.initialize()
        ts = float(self.owner._now() if now is None else now)

        owner_cursor = self.owner.cursor()
        owner_fp = self._safe_db_fp(getattr(self.owner, "db_path", None))
        if now is not None:
            time_sig: tuple[str, float | int] = ("exact", float(now))
        else:
            expired_until_count: int | None = None
            if not refresh and owner_fp is not None:
                with self._cache_lock:
                    memo = self._live_expiry_memo
                    if (
                        memo is not None
                        and memo[0] == owner_cursor
                        and memo[1] == owner_fp
                        and memo[2] <= ts
                        and (memo[4] is None or ts < memo[4])
                    ):
                        expired_until_count = memo[3]
            if expired_until_count is None:
                expired_until_count = 0
                next_expiry: float | None = None
                _ts_conn = self.owner._connect(readonly=True)
                try:
                    row = _ts_conn.execute(
                        "SELECT "
                        "COALESCE(SUM(CASE WHEN valid_until <= ? THEN 1 ELSE 0 END), 0), "
                        "MIN(CASE WHEN valid_until > ? THEN valid_until ELSE NULL END) "
                        "FROM semantic_facts WHERE valid_until IS NOT NULL",
                        (ts, ts),
                    ).fetchone()
                    if row is not None:
                        expired_until_count = int(row[0] or 0)
                        next_expiry = float(row[1]) if row[1] is not None else None
                except sqlite3.OperationalError:
                    expired_until_count = 0
                    next_expiry = None
                finally:
                    _ts_conn.close()
                if owner_fp is not None:
                    with self._cache_lock:
                        self._live_expiry_memo = (
                            owner_cursor,
                            owner_fp,
                            ts,
                            expired_until_count,
                            next_expiry,
                        )
            time_sig = ("live", expired_until_count)
        agy_gen = self.svc.agy.view.generation if self.svc.agy is not None else 0
        k_sig: Any = None
        if (
            (include_knowledge or include_checkup)
            and self.s.knowledge_enabled
            and getattr(self.svc, "knowledge", None) is not None
        ):
            k_fp = self._safe_db_fp(self.s.knowledge_db_path)
            if k_fp is None:
                k_sig = (None, 0)
            else:
                k_cached: Any = None
                if not refresh:
                    with self._cache_lock:
                        slot = self._store_sig_cache.get("knowledge")
                        if slot is not None and slot[0] == k_fp:
                            k_cached = slot[1]
                if k_cached is not None:
                    k_sig = k_cached
                else:
                    k_cursor = int(self.svc.knowledge.stats().get("cursor", 0))
                    k_sig = (k_fp, k_cursor)
                    with self._cache_lock:
                        self._store_sig_cache["knowledge"] = (k_fp, k_sig)
        self_sig: Any = None
        self_store_ref = getattr(self.svc, "self_store", None)
        if self_store_ref is not None:
            self_db_p = getattr(self_store_ref, "db_path", None) or getattr(
                self.s, "self_db_path", None
            )
            self_fp = self._safe_db_fp(self_db_p)
            self_cached: Any = None
            if not refresh and self_fp is not None:
                with self._cache_lock:
                    slot = self._store_sig_cache.get("self")
                    if slot is not None and slot[0] == self_fp:
                        self_cached = slot[1]
            if self_cached is not None:
                self_sig = self_cached
            else:
                ev_cnt = 0
                fact_cnt = 0
                if hasattr(self_store_ref, "stats"):
                    try:
                        raw_self_st = _call_store_method(self_store_ref.stats, now=ts)
                    except Exception:
                        raw_self_st = None
                    if isinstance(raw_self_st, dict):
                        ev_cnt = int(
                            raw_self_st.get("self_events_count", raw_self_st.get("events_count", 0))
                            or 0
                        )
                        fact_cnt = int(
                            raw_self_st.get(
                                "self_facts_count",
                                raw_self_st.get(
                                    "facts_count", raw_self_st.get("active_facts_count", 0)
                                ),
                            )
                            or 0
                        )
                self_sig = (self_fp, ev_cnt, fact_cnt)
                if self_fp is not None:
                    with self._cache_lock:
                        self._store_sig_cache["self"] = (self_fp, self_sig)
        world_fp = self._safe_db_fp(getattr(self.world, "db_path", None))
        world_cached: Any = None
        if not refresh and world_fp is not None:
            with self._cache_lock:
                slot = self._store_sig_cache.get("world")
                if slot is not None and slot[0] == world_fp:
                    world_cached = slot[1]
        if world_cached is not None:
            world_sig = world_cached
        else:
            pub_exp_cnt = (
                self.world_stats(now=ts).get("public_experiences_count", 0)
                if hasattr(self.world, "list_public_experiences")
                else 0
            )
            world_sig = (world_fp, pub_exp_cnt)
            if world_fp is not None:
                with self._cache_lock:
                    self._store_sig_cache["world"] = (world_fp, world_sig)
        sessions_sig: Any = None
        if tier in ("full", "galaxy") or include_checkup:
            s_dir = self.sessions.sessions_dir
            if s_dir.exists() and not s_dir.is_symlink():
                sessions_sig = tuple(
                    (p.name, self._safe_db_fp(p))
                    for p in sorted(s_dir.iterdir(), key=lambda x: x.name)
                    if p.name.endswith(".sqlite3") and not p.is_symlink()
                )
        checkup_sig: Any = None
        if include_checkup:
            w_fp = world_fp
            ws_sig: tuple[Any, ...] = ()
            ws_dir = self.s.workspaces_dir
            if ws_dir.exists() and not ws_dir.is_symlink():
                ws_sig = tuple(
                    (p.name, self._safe_db_fp(p))
                    for p in sorted(ws_dir.iterdir(), key=lambda x: x.name)
                    if p.name.endswith(".sqlite3") and not p.is_symlink()
                )
            checkup_sig = (w_fp, ws_sig)

        topic_cache_key = (
            owner_cursor,
            owner_fp,
            include_superseded,
            max_facts,
            max_notebook,
            max_notes,
            time_sig,
        )

        def _make_constellation_key(tier_name: str) -> tuple[Any, ...]:
            return (
                owner_cursor,
                owner_fp,
                include_superseded,
                max_facts,
                max_events,
                max_episodes,
                max_notebook,
                max_notes,
                max_sessions,
                compact_events,
                include_topics,
                include_knowledge,
                tier_name,
                include_checkup,
                time_sig,
                agy_gen,
                bool(self.s.episodes_enabled),
                bool(self.s.knowledge_enabled),
                k_sig,
                self_sig,
                world_sig,
                sessions_sig,
                checkup_sig,
            )

        constellation_key = _make_constellation_key(tier)
        if refresh:
            self.invalidate_caches()
        else:
            with self._cache_lock:
                cached_graph = self._constellation_cache.get(constellation_key)
                if cached_graph is not None:
                    self._constellation_cache.move_to_end(constellation_key)
                    return cached_graph

        if tier == "galaxy":
            full_key = _make_constellation_key("full")
            full_graph: dict[str, Any] | None = None
            if not refresh:
                with self._cache_lock:
                    full_graph = self._constellation_cache.get(full_key)
                    if full_graph is not None:
                        self._constellation_cache.move_to_end(full_key)
            if full_graph is None:
                full_graph = self.build_constellation_graph(
                    include_superseded=include_superseded,
                    max_facts=max_facts,
                    max_events=max_events,
                    max_episodes=max_episodes,
                    max_notebook=max_notebook,
                    max_notes=max_notes,
                    max_sessions=max_sessions,
                    compact_events=compact_events,
                    include_topics=include_topics,
                    include_knowledge=include_knowledge,
                    tier="full",
                    include_checkup=include_checkup,
                    refresh=False,
                    now=now,
                )
            galaxy_graph = _slice_galaxy_from_full(full_graph)
            g_id = id(galaxy_graph)
            with self._cache_lock:
                self._constellation_cache[constellation_key] = galaxy_graph
                self._constellation_cache.move_to_end(constellation_key)
                while len(self._constellation_cache) > self._constellation_cache_max:
                    self._constellation_cache.popitem(last=False)
                self._galaxy_companion_full[g_id] = (galaxy_graph, full_graph)
                self._galaxy_companion_full.move_to_end(g_id)
                while len(self._galaxy_companion_full) > self._constellation_cache_max:
                    self._galaxy_companion_full.popitem(last=False)
            return galaxy_graph

        checkup: dict[str, Any] | None = self.run_checkup(now=ts) if include_checkup else None
        issues_by_node: dict[str, list[dict[str, Any]]] = {}
        duplicate_pairs: list[dict[str, Any]] = []

        def _push_issue(node_id: str, issue: dict[str, Any]) -> None:
            bucket = issues_by_node.setdefault(node_id, [])
            if len(bucket) < 8:
                bucket.append(issue)

        for chk in (checkup.get("checks") or ()) if checkup is not None else ():
            cid = str(chk.get("id") or "")
            sev = str(chk.get("severity") or "warn")
            items = chk.get("items") or ()
            if cid == "duplicate_facts":
                for it in items:
                    dup_id = str(it.get("duplicate_fact_id") or "")
                    canon_id = str(it.get("canonical_fact_id") or "")
                    sim = float(it.get("similarity") or 0.0)
                    mtype = str(it.get("match_type") or "semantic")
                    if dup_id and canon_id:
                        duplicate_pairs.append(dict(it))
                        _push_issue(
                            f"fact:{dup_id}",
                            {
                                "check": cid,
                                "severity": "warn",
                                "label": f"重复事实 ({round(sim * 100)}%)",
                                "detail": f"与主事实 {canon_id} 高度重复 ({mtype})",
                                "partner_id": f"fact:{canon_id}",
                                "duplicate_fact_id": dup_id,
                                "canonical_fact_id": canon_id,
                                "similarity": sim,
                                "match_type": mtype,
                            },
                        )
            elif cid == "fragmented_facts":
                for it in items:
                    fid = str(it.get("fact_id") or "")
                    if fid:
                        _push_issue(
                            f"fact:{fid}",
                            {
                                "check": cid,
                                "severity": sev,
                                "label": "碎片/低信息量",
                                "detail": ", ".join(it.get("reasons") or ()),
                            },
                        )
            elif cid == "orphan_evidence":
                for it in items:
                    fid = str(it.get("fact_id") or "")
                    ep_id = str(it.get("episode_id") or "")
                    if fid:
                        _push_issue(
                            f"fact:{fid}",
                            {
                                "check": cid,
                                "severity": sev,
                                "label": "断链/缺失证据",
                                "detail": str(it.get("detail") or ""),
                            },
                        )
                    elif ep_id:
                        _push_issue(
                            f"episode:{ep_id}",
                            {
                                "check": cid,
                                "severity": sev,
                                "label": "情景证据断链",
                                "detail": str(it.get("detail") or ""),
                            },
                        )
            elif cid in {"graph_hygiene", "bitemporal_hygiene"}:
                for it in items:
                    fid = str(it.get("fact_id") or it.get("src_id") or "")
                    if fid:
                        _push_issue(
                            f"fact:{fid}",
                            {
                                "check": cid,
                                "severity": sev,
                                "label": "图谱异常" if cid == "graph_hygiene" else "双时态异常",
                                "detail": str(it.get("detail") or ""),
                            },
                        )
            elif cid == "embedding_coverage":
                for it in items:
                    layer = str(it.get("layer") or "")
                    iid = str(it.get("item_id") or "")
                    prefix = {
                        "facts": "fact",
                        "episodes": "episode",
                        "events": "event",
                        "notebook": "notebook",
                        "notes": "note",
                    }.get(layer)
                    node_key = str(it.get("node_id") or "").strip() or (
                        f"{prefix}:{iid}" if prefix and iid else ""
                    )
                    if node_key:
                        _push_issue(
                            node_key,
                            {
                                "check": cid,
                                "severity": "warn",
                                "label": "待补齐语义向量",
                                "detail": str(it.get("detail") or ""),
                            },
                        )

        nodes_map: dict[str, dict[str, Any]] = {}
        topic_vectors: dict[str, bytes] = {}
        edges: list[dict[str, Any]] = []
        seen_edges: set[tuple[str, str, str]] = set()
        timestamps: list[float] = []

        def _track_ts(val: Any) -> None:
            try:
                f = float(val)
            except (TypeError, ValueError):
                return
            if f > 0:
                timestamps.append(f)

        def _add_edge(
            src: str,
            dst: str,
            kind: str,
            relation: str,
            weight: float = 1.0,
            *,
            directed: bool = False,
            xray_only: bool = False,
            meta: dict[str, Any] | None = None,
        ) -> None:
            if src == dst:
                return
            key = (src, dst, f"{kind}:{relation}")
            if key in seen_edges:
                return
            seen_edges.add(key)
            edges.append(
                {
                    "id": f"e:{len(edges)}",
                    "source": src,
                    "target": dst,
                    "kind": kind,
                    "relation": relation,
                    "weight": round(float(weight), 3),
                    "directed": directed,
                    "xray_only": xray_only,
                    "meta": meta or {},
                }
            )

        entity_label_by_norm: dict[str, str] = {}
        entity_fact_ids: dict[str, list[str]] = {}
        fact_tag_index: dict[str, list[tuple[int, str]]] = {}
        entity_name_to_node: dict[str, str] = {}
        fact_by_lineage: dict[str, list[str]] = {}
        referenced_event_ids: set[str] = set()
        episode_threads: list[dict[str, Any]] = []
        conversations: list[dict[str, Any]] = []
        pending_events = 0
        pending_episodes = 0
        pending_sessions = 0

        conn = self.owner._connect(readonly=True)
        try:
            conn.execute("BEGIN")
            preloaded_ev = self.owner._preload_fact_evidence(conn)
            # 1. Layer 2 Semantic Facts
            fact_rows = conn.execute(
                "SELECT * FROM semantic_facts WHERE ? OR superseded_by IS NULL "
                "ORDER BY heat DESC, updated_at DESC",
                (include_superseded,),
            )
            kept_facts: list[dict[str, Any]] = []
            for row in window("facts", fact_rows):
                fact, vector = self.owner._decode_fact_row(
                    conn, row, ts=ts, preloaded_evidence=preloaded_ev
                )
                if include_topics and vector:
                    topic_vectors[f"fact:{fact['id']}"] = vector
                kept_facts.append(fact)

            kept_fact_ids = {f["id"] for f in kept_facts}
            for fact in kept_facts:
                fid = fact["id"]
                nid = f"fact:{fid}"
                _track_ts(fact["valid_from"])
                _track_ts(fact["created_at"])
                _track_ts(fact["updated_at"])
                if fact["valid_until"] is not None:
                    _track_ts(fact["valid_until"])
                ev_ids = list(fact.get("evidence_event_ids") or ())
                referenced_event_ids.update(ev_ids)
                for tg in fact.get("tags") or ():
                    tkey = str(tg).strip().casefold()
                    if tkey:
                        fact_tag_index.setdefault(tkey, []).append((int(fact["heat"]), nid))
                fact_lineage = _extract_lineage_id(fact)
                if fact_lineage:
                    fact_by_lineage.setdefault(fact_lineage, []).append(nid)
                nodes_map[nid] = {
                    "id": nid,
                    "raw_id": fid,
                    "kind": "fact",
                    "zone": 2,
                    "label": fact["topic"] or fid,
                    "subtitle": f"{fact['category']} · {source_badge_for(fact['source'])}",
                    "preview": fact["text"][:260],
                    "text": fact["text"],
                    "category": fact["category"],
                    "source": fact["source"],
                    "source_badge": source_badge_for(fact["source"]),
                    "tags": list(fact.get("tags") or ()),
                    "entities": list(fact.get("entities") or ()),
                    "heat": int(fact.get("heat") or 1),
                    "pinned": False,
                    "vector_kind": str(fact.get("vector_kind") or "none"),
                    "created_at": fact["created_at"],
                    "updated_at": fact["updated_at"],
                    "valid_from": fact["valid_from"],
                    "valid_until": fact["valid_until"],
                    "superseded_by": fact["superseded_by"],
                    "is_active": bool(fact["is_active"]),
                    "evidence_event_ids": ev_ids,
                    "issues": issues_by_node.get(nid, []),
                    **({"lineage_id": fact_lineage} if fact_lineage else {}),
                    "meta": {"lineage_id": fact_lineage} if fact_lineage else {},
                }

            # 2. Entities connected to kept facts
            if kept_fact_ids:
                # A placeholder per ID (twice for links) exceeds SQLite's variable limit
                # on large graphs. Stream the indices and filter before decryption.
                ent_rows = conn.execute(
                    "SELECT fact_id, entity_norm, entity_label FROM fact_entities"
                )
                for er in ent_rows:
                    fid = str(er["fact_id"])
                    if fid not in kept_fact_ids:
                        continue
                    enorm = str(er["entity_norm"])
                    enid = f"entity:{enorm[:16]}"
                    if enorm not in entity_label_by_norm:
                        try:
                            elabel = str(
                                self.owner.vault.open(
                                    f"owner-memory:ent:{fid}:{enorm}", er["entity_label"]
                                )
                            )
                        except Exception:
                            elabel = enorm[:12]
                        entity_label_by_norm[enorm] = elabel
                    entity_fact_ids.setdefault(enorm, []).append(fid)
                    _add_edge(f"fact:{fid}", enid, "has_entity", "mentions", 0.85)

                for enorm, fids in entity_fact_ids.items():
                    enid = f"entity:{enorm[:16]}"
                    elabel = entity_label_by_norm.get(enorm, enorm[:12])
                    uniq_fids = sorted(set(fids))
                    # Derive entity birth time from earliest linked fact
                    e_times = [
                        float(nodes_map[f"fact:{fid}"]["valid_from"])
                        for fid in uniq_fids
                        if f"fact:{fid}" in nodes_map
                    ]
                    e_birth = min(e_times) if e_times else ts
                    entity_name_to_node[elabel.strip().casefold()] = enid
                    nodes_map[enid] = {
                        "id": enid,
                        "raw_id": enorm[:16],
                        "kind": "entity",
                        "zone": 2,
                        "label": f"@{elabel}",
                        "subtitle": f"实体枢纽 · 关联 {len(uniq_fids)} 条事实",
                        "preview": f"共享实体 @{elabel}，连接 {len(uniq_fids)} 条语义事实。",
                        "text": elabel,
                        "category": "entity",
                        "source": "graph",
                        "source_badge": "[Entity]",
                        "tags": [],
                        "entities": [elabel],
                        "heat": min(10, 2 + len(uniq_fids)),
                        "pinned": False,
                        "vector_kind": "none",
                        "created_at": e_birth,
                        "updated_at": ts,
                        "valid_from": e_birth,
                        "valid_until": None,
                        "superseded_by": None,
                        "is_active": True,
                        "evidence_event_ids": [],
                        "issues": [],
                        "meta": {
                            "entity_name": elabel,
                            "fact_count": len(uniq_fids),
                            "fact_ids": uniq_fids,
                        },
                    }

                # Explicit fact_links between kept facts
                link_rows = conn.execute("SELECT src_id, dst_id, relation, weight FROM fact_links")
                for lr in link_rows:
                    if lr["src_id"] not in kept_fact_ids or lr["dst_id"] not in kept_fact_ids:
                        continue
                    src_f = f"fact:{lr['src_id']}"
                    dst_f = f"fact:{lr['dst_id']}"
                    rel = str(lr["relation"] or "relates")
                    ekind = "supersedes" if rel == "supersedes" else "fact_link"
                    _add_edge(
                        src_f,
                        dst_f,
                        ekind,
                        rel,
                        float(lr["weight"] or 1.0),
                        directed=True,
                    )

            # Ensure superseded_by links appear even if fact_links missed one
            for fact in kept_facts:
                sup = fact.get("superseded_by")
                if sup and sup in kept_fact_ids:
                    _add_edge(
                        f"fact:{sup}",
                        f"fact:{fact['id']}",
                        "supersedes",
                        "supersedes",
                        1.0,
                        directed=True,
                    )

            if tier == "core":
                pending_events = int(conn.execute("SELECT COUNT(*) FROM events").fetchone()[0])
                if max_events is not None:
                    pending_events = min(pending_events, max_events)
                if self.s.episodes_enabled:
                    pending_episodes = int(
                        conn.execute("SELECT COUNT(*) FROM episodes").fetchone()[0]
                    )
                    if max_episodes is not None:
                        pending_episodes = min(pending_episodes, max_episodes)
            else:
                # 3. Layer 2 Episodes
                paths = EpisodeThreads(conn, self.owner, ts, episodes=self.s.episodes_enabled)
                visible_episodes: set[str] = set()
                ep_rows = (
                    conn.execute("SELECT * FROM episodes ORDER BY end_ts DESC")
                    if self.s.episodes_enabled
                    else ()
                )
                for er in window("episodes", ep_rows):
                    ep = self.owner._decode_episode_row(conn, er, include_events=False)
                    visible_episodes.add(ep["id"])
                    eid = f"episode:{ep['id']}"
                    _track_ts(ep["start_ts"])
                    _track_ts(ep["end_ts"])
                    ev_ids = list(ep.get("evidence_event_ids") or ())
                    referenced_event_ids.update(ev_ids)
                    nodes_map[eid] = {
                        "id": eid,
                        "raw_id": ep["id"],
                        "kind": "episode",
                        "zone": 2,
                        "label": ep["period"] or ep["id"],
                        "subtitle": f"情景归档 · {len(ev_ids)} 条原话",
                        "preview": ep["overview"][:260],
                        "text": ep["overview"],
                        "category": ep["month"],
                        "source": "episode_archive",
                        "source_badge": "[Episode]",
                        "tags": list(ep.get("tags") or ()),
                        "entities": [],
                        "heat": 5,
                        "pinned": False,
                        "vector_kind": str(ep.get("vector_kind") or "none"),
                        "created_at": ep["created_at"],
                        "updated_at": ep["end_ts"],
                        "valid_from": ep["start_ts"],
                        "valid_until": None,
                        "superseded_by": None,
                        "is_active": True,
                        "evidence_event_ids": ev_ids,
                        "issues": issues_by_node.get(eid, []),
                        "meta": {
                            "batch_id": ep["batch_id"],
                            "period": ep["period"],
                            "month": ep["month"],
                            "bullets": list(ep.get("bullets") or ()),
                        },
                    }

                # 4. Stream full history. A finite window prefers referenced, then recent turns.
                def event_rows() -> Iterator[sqlite3.Row]:
                    if max_events is None:
                        yield from conn.execute(
                            "SELECT * FROM events ORDER BY timestamp_utc DESC, seq DESC"
                        )
                        return
                    ids = [
                        r[0]
                        for r in conn.execute(
                            "SELECT id FROM events ORDER BY timestamp_utc DESC, seq DESC"
                        )
                    ]
                    ids.sort(key=lambda eid: eid not in referenced_event_ids)
                    selected_ids = list(window("events", ids))
                    ev_chunk_size = _sql_var_chunk_size(conn)
                    for start_i in range(0, len(selected_ids), ev_chunk_size):
                        chunk = selected_ids[start_i : start_i + ev_chunk_size]
                        ph = ",".join("?" for _ in chunk)
                        row_map = {
                            str(row["id"]): row
                            for row in conn.execute(
                                f"SELECT * FROM events WHERE id IN ({ph})",
                                tuple(chunk),
                            ).fetchall()
                        }
                        for eid in chunk:
                            row = row_map.get(eid)
                            if row is not None:
                                yield row

                amendments = dict(
                    conn.execute(
                        "SELECT event_id, COUNT(*) FROM event_amendments GROUP BY event_id"
                    )
                )
                for r in event_rows():
                    ev = self.owner._decode_event_row(conn, r, include_amendments=False)
                    paths.add(ev)
                    evid = f"event:{ev['id']}"
                    if include_topics and r["vector_blob"]:
                        vector = try_open_vector_blob(
                            self.owner.vault, f"owner:event_vec:{ev['id']}", r["vector_blob"]
                        )
                        if vector:
                            topic_vectors[evid] = vector
                    _track_ts(ev["timestamp_epoch"])
                    user_txt = str(ev["dialogue"].get("user") or "").strip()
                    asst_txt = str(ev["dialogue"].get("assistant") or "").strip()
                    short_lbl = (user_txt[:22] + ("…" if len(user_txt) > 22 else "")) or ev["tag"]
                    nodes_map[evid] = {
                        "id": evid,
                        "raw_id": ev["id"],
                        "kind": "event",
                        "zone": 2,
                        "label": short_lbl,
                        "subtitle": f"{ev['source_badge']} · #{ev['seq']} · {ev['archive_state']}",
                        "preview": f"BOISER: {user_txt[:140]}\n哈基米: {asst_txt[:140]}",
                        "text": user_txt[:140] if compact_events else user_txt,
                        "category": ev["archive_state"],
                        "source": ev["source_client"],
                        "source_badge": ev["source_badge"],
                        "tags": [ev["tag"]] if ev["tag"] else [],
                        "entities": [],
                        "heat": 3 if ev["archive_state"] == "active" else 2,
                        "pinned": False,
                        "vector_kind": str(ev.get("vector_kind") or "none"),
                        "created_at": ev["timestamp_epoch"],
                        "updated_at": ev["timestamp_epoch"],
                        "valid_from": ev["timestamp_epoch"],
                        "valid_until": None,
                        "superseded_by": None,
                        "is_active": True,
                        "evidence_event_ids": [ev["id"]],
                        "issues": issues_by_node.get(evid, []),
                        "meta": {
                            "seq": ev["seq"],
                            "timestamp_iso": ev.get("timestamp") or _iso_utc(ev["timestamp_epoch"]),
                            "archive_state": ev["archive_state"],
                            "amendments_count": amendments.get(ev["id"], 0),
                            **(
                                {"compact": True}
                                if compact_events
                                else {"dialogue": ev["dialogue"]}
                            ),
                        },
                    }

                # A window only changes rendered nodes. Resolve the remaining archive evidence
                # in this same snapshot, so a hidden middle segment never becomes a shortcut.
                if truncated["events"]:
                    paths.complete_window(conn, nodes_map)
                episode_threads, thread_edges = (
                    paths.project(visible_episodes) if visible_episodes else ([], [])
                )
                for edge in thread_edges:
                    _add_edge(**edge)

                # Each private conversation anchors its contiguous runs. The remaining
                # links go from one original turn to the next, never through a summary.
                conversations = paths.conversations(nodes_map)
                stored_convo_titles: dict[str, str] = {}
                has_titles_tbl = (
                    conn.execute(
                        "SELECT 1 FROM sqlite_master "
                        "WHERE type='table' AND name='conversation_titles'"
                    ).fetchone()
                    is not None
                )
                if has_titles_tbl:
                    if now is not None:
                        title_rows = conn.execute(
                            "SELECT conversation_key, payload_blob FROM conversation_titles "
                            "WHERE updated_at <= ?",
                            (ts,),
                        ).fetchall()
                    else:
                        title_rows = conn.execute(
                            "SELECT conversation_key, payload_blob FROM conversation_titles"
                        ).fetchall()
                    for tr in title_rows:
                        ckey = str(tr["conversation_key"] or "").strip()
                        if not ckey:
                            continue
                        try:
                            tdata = self.owner.vault.open(
                                f"owner:conversation_title:{ckey}", tr["payload_blob"]
                            )
                        except Exception:
                            continue
                        if isinstance(tdata, dict):
                            t_val = clean_text(str(tdata.get("title") or ""))[:36]
                            if t_val:
                                stored_convo_titles[ckey] = t_val
                event_to_facts: dict[str, list[dict[str, Any]]] = {}
                for node in nodes_map.values():
                    if node.get("kind") != "fact":
                        continue
                    for eid in node.get("evidence_event_ids") or ():
                        event_to_facts.setdefault(str(eid), []).append(node)
                fact_convos: dict[str, set[str]] = {}
                for convo in conversations:
                    cid = str(convo["id"])
                    for m in convo["turns"]:
                        for t in (m, *(m.get("earlier_replies") or ())):
                            eid = str(t.get("id") or "")
                            for fnode in event_to_facts.get(eid) or ():
                                fid = str(fnode.get("id") or "")
                                if fid:
                                    fact_convos.setdefault(fid, set()).add(cid)
                fact_convo_fanout = {fid: len(cids) for fid, cids in fact_convos.items()}
                for convo in conversations:
                    members = convo["turns"]
                    hub = f"conversation:{convo['id']}"
                    # A time slider can stop between the first saved response and
                    # its revision. Only versions inside the current window count.
                    first = min(
                        (t for m in members for t in (m, *m.get("earlier_replies", ()))),
                        key=lambda t: t["created_at"],
                    )
                    root = nodes_map[f"event:{first['id']}"]
                    stored_title = stored_convo_titles.get(convo["id"], "")
                    convo_title = stored_title or synthesize_conversation_title(
                        members,
                        nodes_map,
                        event_to_facts,
                        fallback_label=str(root.get("label") or ""),
                        fact_convo_fanout=fact_convo_fanout,
                    )
                    convo["title"] = convo_title
                    nodes_map[hub] = {
                        "id": hub,
                        "raw_id": convo["id"],
                        "kind": "conversation",
                        "zone": 2,
                        "label": convo_title,
                        "subtitle": f"{convo['source_badge']} · {len(members)} 轮会话",
                        "preview": root["preview"],
                        "text": root["text"],
                        "category": "conversation",
                        "source": root["source"],
                        "source_badge": convo["source_badge"],
                        "tags": [],
                        "entities": [],
                        "heat": 4,
                        "pinned": False,
                        "vector_kind": "none",
                        "created_at": first["created_at"],
                        "valid_from": first["created_at"],
                        "updated_at": max(m["created_at"] for m in members),
                        "valid_until": None,
                        "superseded_by": None,
                        "is_active": True,
                        "evidence_event_ids": [],
                        "issues": [],
                        "meta": {
                            "order": convo["order"],
                            "turn_count": len(members),
                            "title_origin": "llm" if stored_title else "synthesized",
                        },
                    }
                    for i, member in enumerate(members):
                        target = f"event:{member['id']}"
                        nodes_map[target]["meta"].update(
                            conversation_key=convo["id"],
                            conversation_index=i,
                        )
                        # Keep original evidence nodes and citations intact. Earlier
                        # Stop replies are siblings within a turn, never its neighbors.
                        for version_index, reply in enumerate(member.get("earlier_replies", [])):
                            earlier = f"event:{reply['id']}"
                            nodes_map[earlier]["meta"].update(
                                conversation_key=convo["id"],
                                conversation_index=i,
                                reply_index=version_index,
                                reply_to=member["id"],
                            )
                            _add_edge(
                                target,
                                earlier,
                                "reply_version",
                                "同轮较早回复",
                                0.42,
                                meta={"conversation_key": convo["id"]},
                            )
                        if member["linked"]:
                            meta = {"conversation_key": convo["id"]}
                            relation = "下一轮" if convo["order"] == "steps" else "时间相邻"
                            if member.get("archive_only"):
                                meta["archived"] = True
                                relation = "后续存档"
                            _add_edge(
                                f"event:{members[i - 1]['id']}",
                                target,
                                "next_turn",
                                relation,
                                0.66,
                                directed=True,
                                meta=meta,
                            )
                        else:
                            _add_edge(
                                hub,
                                target,
                                "conversation_start",
                                "会话片段",
                                0.76,
                                meta={"conversation_key": convo["id"]},
                            )

                # Link facts & episodes -> kept Layer 0 events
                for fact in kept_facts:
                    fnid = f"fact:{fact['id']}"
                    for ev_id in fact.get("evidence_event_ids") or ():
                        evnid = f"event:{ev_id}"
                        if evnid in nodes_map:
                            _add_edge(fnid, evnid, "evidence", "evidenced_by", 0.58, directed=True)

                for nid, node in list(nodes_map.items()):
                    if node["kind"] == "episode":
                        for ev_id in node.get("evidence_event_ids") or ():
                            evnid = f"event:{ev_id}"
                            if evnid in nodes_map:
                                _add_edge(nid, evnid, "evidence", "summarizes", 0.68, directed=True)

            # 5. Layer 1 Notebook entries & Notes docs (read inside the single BEGIN snapshot conn)
            def _bridge_by_tags(node_id: str, tags: list[str]) -> None:
                linked = 0
                for tg in tags:
                    tkey = str(tg).strip().casefold()
                    if not tkey:
                        continue
                    if tkey in entity_name_to_node:
                        _add_edge(
                            node_id,
                            entity_name_to_node[tkey],
                            "tag_affinity",
                            f"#{tkey}",
                            0.42,
                        )
                        linked += 1
                    elif tkey in fact_tag_index:
                        best_fnid = sorted(fact_tag_index[tkey], reverse=True)[0][1]
                        _add_edge(node_id, best_fnid, "tag_affinity", f"#{tkey}", 0.35)
                        linked += 1
                    if linked >= 2:
                        break

            nb_revs_by_entry: dict[str, list[dict[str, Any]]] = {}
            for rr in conn.execute(
                "SELECT id, entry_id, payload_blob, created_at FROM notebook_revisions "
                "ORDER BY created_at DESC"
            ).fetchall():
                entry_id = str(rr["entry_id"])
                rdata = self.owner.vault.open(f"owner:notebook_rev:{rr['id']}", rr["payload_blob"])
                nb_revs_by_entry.setdefault(entry_id, []).append(
                    {
                        "id": str(rr["id"]),
                        "entry_id": entry_id,
                        "title": str(rdata.get("title") or ""),
                        "content": str(rdata.get("content") or ""),
                        "section": str(rdata.get("section") or ""),
                        "tags": list(rdata.get("tags") or []),
                        "reason": str(rdata.get("reason") or ""),
                        "created_at": float(rr["created_at"]),
                    }
                )

            nb_rows = conn.execute(
                "SELECT * FROM notebook_entries ORDER BY sort_order ASC, created_at ASC"
            )
            for nb_row in window("notebook", nb_rows):
                nb = self.owner._decode_notebook_row(nb_row)
                nbid = f"notebook:{nb['id']}"
                _track_ts(nb["created_at"])
                _track_ts(nb["updated_at"])
                nb_raw_vec = (
                    try_open_vector_blob(
                        self.owner.vault, f"owner:notebook_vec:{nb['id']}", nb_row["vector_blob"]
                    )
                    if nb_row["vector_blob"] is not None
                    else None
                )
                if is_semantic_blob(nb_raw_vec):
                    nb_vkind = "semantic"
                    if include_topics and nb_raw_vec is not None:
                        topic_vectors[nbid] = nb_raw_vec
                elif nb.get("vector_kind") in {"legacy_hash", "none"}:
                    nb_vkind = str(nb["vector_kind"])
                elif nb_raw_vec is not None:
                    nb_vkind = "legacy_hash"
                else:
                    nb_vkind = "none"
                revs = nb_revs_by_entry.get(nb["id"], [])
                nodes_map[nbid] = {
                    "id": nbid,
                    "raw_id": nb["id"],
                    "kind": "notebook",
                    "zone": 2,
                    "label": nb["title"] or nb["section"],
                    "subtitle": f"小本本 · {nb['section']}" + (" · 置顶" if nb["pinned"] else ""),
                    "preview": nb["content"][:260],
                    "text": nb["content"],
                    "category": nb["section"],
                    "source": nb["source_client"] or "notebook",
                    "source_badge": source_badge_for(nb["source_client"] or "notebook"),
                    "tags": list(nb.get("tags") or ()),
                    "entities": [],
                    "heat": 9 if nb["pinned"] else 4,
                    "pinned": bool(nb["pinned"]),
                    "vector_kind": nb_vkind,
                    "created_at": nb["created_at"],
                    "updated_at": nb["updated_at"],
                    "valid_from": nb["created_at"],
                    "valid_until": None,
                    "superseded_by": None,
                    "is_active": True,
                    "evidence_event_ids": [],
                    "issues": issues_by_node.get(nbid, []),
                    "meta": {
                        "section": nb["section"],
                        "revisions_count": len(revs),
                        "revisions": revs,
                    },
                }
                _bridge_by_tags(nbid, list(nb.get("tags") or ()))

            note_rows = conn.execute("SELECT * FROM notes_docs ORDER BY updated_at DESC")
            for note_row in window("notes", note_rows):
                doc = self.owner._decode_note_row(note_row)
                docid = f"note:{doc['slug']}"
                _track_ts(doc["created_at"])
                _track_ts(doc["updated_at"])
                note_raw_vec = (
                    try_open_vector_blob(
                        self.owner.vault, f"owner:note_vec:{doc['id']}", note_row["vector_blob"]
                    )
                    if note_row["vector_blob"] is not None
                    else None
                )
                if is_semantic_blob(note_raw_vec):
                    note_vkind = "semantic"
                    if include_topics and note_raw_vec is not None:
                        topic_vectors[docid] = note_raw_vec
                elif doc.get("vector_kind") in {"legacy_hash", "none"}:
                    note_vkind = str(doc["vector_kind"])
                elif note_raw_vec is not None:
                    note_vkind = "legacy_hash"
                else:
                    note_vkind = "none"
                note_issues = list(issues_by_node.get(docid, ()))
                alt_note_key = f"note:{doc['id']}"
                if alt_note_key != docid and alt_note_key in issues_by_node:
                    for iss in issues_by_node[alt_note_key]:
                        if len(note_issues) < 8:
                            note_issues.append(iss)
                nodes_map[docid] = {
                    "id": docid,
                    "raw_id": doc["slug"],
                    "kind": "note",
                    "zone": 2,
                    "label": doc["title"] or doc["slug"],
                    "subtitle": f"笔记 · {doc['category']}",
                    "preview": doc["content"][:260],
                    "text": doc["content"],
                    "category": doc["category"],
                    "source": doc["source_client"] or "notes",
                    "source_badge": source_badge_for(doc["source_client"] or "notes"),
                    "tags": list(doc.get("tags") or ()),
                    "entities": [],
                    "heat": 5,
                    "pinned": False,
                    "vector_kind": note_vkind,
                    "created_at": doc["created_at"],
                    "updated_at": doc["updated_at"],
                    "valid_from": doc["created_at"],
                    "valid_until": None,
                    "superseded_by": None,
                    "is_active": True,
                    "evidence_event_ids": [],
                    "issues": note_issues,
                    "meta": {"slug": doc["slug"], "chars": len(doc["content"])},
                }
                _bridge_by_tags(docid, list(doc.get("tags") or ()))

        finally:
            conn.close()

        # Only connect nodes already in the graph window. The inspector uses the compact
        # turn list to follow a conversation across the window without adding every event.
        dialogue: list[dict[str, Any]] = []
        if tier == "full":
            dialogue = self.svc.agy.graph_turns(ts) if self.svc.agy is not None else []
            for turn in dialogue:
                if "previous_id" not in turn:
                    continue
                src, dst = f"event:{turn['previous_id']}", f"event:{turn['id']}"
                if src in nodes_map and dst in nodes_map:
                    _add_edge(
                        src,
                        dst,
                        "followup",
                        "存档跟进" if turn["archived"] else "后续对话",
                        0.75,
                        directed=True,
                        meta={"archived": turn["archived"]},
                    )

        # 6. Zone 1 Isolated Sessions (outer-orbit isolated nodes)
        if tier == "core":
            if self.sessions.sessions_dir.exists() and not self.sessions.sessions_dir.is_symlink():
                pending_sessions = sum(
                    1 for p in self.sessions.sessions_dir.glob("*.sqlite3") if not p.is_symlink()
                )
            if max_sessions is not None:
                pending_sessions = min(pending_sessions, max_sessions)
        else:
            sessions = self.sessions.list_sessions(
                now=ts, recent_window_seconds=RECENT_SLICE_WINDOW_SECONDS
            )
            for sess in window("sessions", sessions):
                scope = str(sess["scope"])
                shash = str(sess.get("scope_hash") or scope)
                sid = f"session:{shash[:16]}"
                archived_legacy = bool(sess.get("archived_owner_legacy"))
                parsed_scope = _parse_zone1_session_scope(
                    scope, archived_owner_legacy=archived_legacy
                )
                s_issues: list[dict[str, Any]] = []
                f_cnt = int(sess.get("archive_failed_slices") or 0)
                u_cnt = int(sess.get("archive_unconfirmed_slices") or 0)
                rf_cnt = int(
                    sess["recent_failed_slices"] if "recent_failed_slices" in sess else f_cnt
                )
                ru_cnt = int(
                    sess["recent_unconfirmed_slices"]
                    if "recent_unconfirmed_slices" in sess
                    else u_cnt
                )
                if rf_cnt > 0:
                    s_issues.append(
                        {
                            "check": "archive_backlog",
                            "severity": "warn",
                            "label": f"近期失败切片 {rf_cnt}",
                            "detail": (
                                f"Zone 1 会话近 {RECENT_SLICE_WINDOW_DAYS} 天存在 "
                                f"{rf_cnt} 个归档失败切片"
                            ),
                        }
                    )
                if ru_cnt > 0:
                    s_issues.append(
                        {
                            "check": "archive_backlog",
                            "severity": "warn",
                            "label": f"近期待确认切片 {ru_cnt}",
                            "detail": (
                                f"Zone 1 会话近 {RECENT_SLICE_WINDOW_DAYS} 天存在 "
                                f"{ru_cnt} 个未确认切片"
                            ),
                        }
                    )
                subtitle_suffix = " · 归档" if archived_legacy else ""
                nodes_map[sid] = {
                    "id": sid,
                    "raw_id": scope,
                    "kind": "session",
                    "zone": 1,
                    "label": parsed_scope["label"],
                    "subtitle": (
                        f"Zone 1 {parsed_scope['platform_label']}{parsed_scope['kind_label']}会话"
                        f" · {sess['dual_entries_count']} 条 DualMemory{subtitle_suffix}"
                    ),
                    "preview": (
                        f"物理隔离会话库 {scope} (E{sess['epoch']}/V{sess['version']}，"
                        f"failed={f_cnt}，unconfirmed={u_cnt})"
                    ),
                    "text": scope,
                    "category": "zone1_session",
                    "source": parsed_scope["platform"],
                    "source_badge": "[Z1]",
                    "session_kind": parsed_scope["session_kind"],
                    "platform": parsed_scope["platform"],
                    "archived_owner_legacy": archived_legacy,
                    "tags": list(parsed_scope["tags"]),
                    "entities": [],
                    "heat": 4,
                    "pinned": False,
                    "vector_kind": "none",
                    "created_at": ts,
                    "updated_at": ts,
                    "valid_from": min(timestamps) if timestamps else ts,
                    "valid_until": None,
                    "superseded_by": None,
                    "is_active": True,
                    "evidence_event_ids": [],
                    "issues": s_issues,
                    "meta": {
                        **dict(sess),
                        "display_label": parsed_scope["label"],
                        "session_kind": parsed_scope["session_kind"],
                        "platform": parsed_scope["platform"],
                        "platform_label": parsed_scope["platform_label"],
                        "archived_owner_legacy": archived_legacy,
                    },
                }

        # 7. Checkup X-Ray Duplicate Arcs
        for dp in duplicate_pairs:
            d_nid = f"fact:{dp['duplicate_fact_id']}"
            c_nid = f"fact:{dp['canonical_fact_id']}"
            if d_nid in nodes_map and c_nid in nodes_map:
                pct = int(round(float(dp["similarity"]) * 100))
                _add_edge(
                    d_nid,
                    c_nid,
                    "duplicate",
                    f"重复 {pct}%",
                    float(dp["similarity"]),
                    directed=True,
                    xray_only=True,
                    meta=dp,
                )

        # Build inner-galaxy topic_map BEFORE appending Self / Zone K nodes.
        # INVARIANT: Self & Zone K nodes NEVER enter topic_layout.py Spherical K-means!
        topic_map_out: dict[str, Any] | None = None
        cached_fitted: FittedTopicModel | None = None
        if include_topics:
            if not refresh:
                with self._cache_lock:
                    cached_fitted = self._topic_model_cache.get(topic_cache_key)
                    if cached_fitted is not None:
                        self._topic_model_cache.move_to_end(topic_cache_key)
            if cached_fitted is None:
                cached_fitted = fit_topic_model(nodes_map, topic_vectors)
                with self._cache_lock:
                    self._topic_model_cache[topic_cache_key] = cached_fitted
                    self._topic_model_cache.move_to_end(topic_cache_key)
                    while len(self._topic_model_cache) > self._topic_model_cache_max:
                        self._topic_model_cache.popitem(last=False)
            topic_map_out = build_topic_map(nodes_map, edges, topic_vectors, fitted=cached_fitted)

        # Shared read-only Zone-2 topic centroid & 2D basis projection context.
        # Reused by BOTH section 7b (Self Memory Hybrid Homing) and section 8 (Zone K).
        topic_centroids: np.ndarray | None = None
        fact_mean_vec: np.ndarray | None = None
        centroid_dim: int | None = None
        topic_by_node: dict[str, list[int]] = (
            dict(topic_map_out.get("by_node") or {}) if topic_map_out is not None else {}
        )
        topic_coords: list[list[float]] = (
            list(topic_map_out.get("topic_coords") or []) if topic_map_out is not None else []
        )
        group_count = int(topic_map_out.get("group_count") or 0) if topic_map_out else 0
        basis_2d: np.ndarray | None = None
        centroid_mean_vec: np.ndarray | None = None
        basis_proj_scale: float = 1.0
        resolver_names = getattr(getattr(self.owner, "entity_resolver", None), "_names", {})

        if (
            group_count > 0
            and cached_fitted is not None
            and cached_fitted.dim > 0
            and cached_fitted.mean is not None
            and cached_fitted.group_count == group_count
        ):
            centroid_dim = int(cached_fitted.dim)
            fact_mean_vec = np.asarray(cached_fitted.mean, dtype=np.float64).reshape(-1)
            if cached_fitted.centers is not None and len(cached_fitted.centers) == group_count:
                topic_centroids = np.asarray(cached_fitted.centers, dtype=np.float64)
        elif group_count > 0 and topic_vectors:
            fact_vecs_by_key: dict[str, np.ndarray] = {}
            dim_counts: Counter[int] = Counter()
            for fk, fblob in topic_vectors.items():
                fnode = nodes_map.get(fk)
                if not fnode or fnode["kind"] != "fact" or not fnode["is_active"]:
                    continue
                if fk not in topic_by_node:
                    continue
                arr = semantic_blob_to_numpy(fblob)
                if arr is not None and bool(np.any(arr)):
                    nrm = float(np.linalg.norm(arr))
                    if math.isfinite(nrm) and nrm > 1e-8:
                        u = (arr / nrm).astype(np.float64)
                        fact_vecs_by_key[fk] = u
                        dim_counts[len(u)] += 1
            if dim_counts:
                centroid_dim = dim_counts.most_common(1)[0][0]
                aligned_facts = [
                    (fk, u) for fk, u in fact_vecs_by_key.items() if len(u) == centroid_dim
                ]
                if aligned_facts:
                    mat = np.stack([u for _, u in aligned_facts], axis=0)
                    fact_mean_vec = mat.mean(axis=0)
                    if group_count >= 2:
                        c_rows = np.zeros((group_count, centroid_dim), dtype=np.float64)
                        for fk, u in aligned_facts:
                            gid = int(topic_by_node[fk][0])
                            if 0 <= gid < group_count:
                                shifted = u - fact_mean_vec
                                sn = float(np.linalg.norm(shifted))
                                if sn > 1e-8:
                                    c_rows[gid] += shifted / sn
                        c_norms = np.linalg.norm(c_rows, axis=1, keepdims=True)
                        valid_c = c_norms.squeeze(axis=1) > 1e-8
                        if bool(np.any(valid_c)):
                            topic_centroids = np.where(
                                c_norms > 1e-8, c_rows / np.maximum(1e-8, c_norms), 0.0
                            )

        if centroid_dim is not None and fact_mean_vec is not None:
            centroid_mean_vec = (
                topic_centroids.mean(axis=0)
                if topic_centroids is not None and len(topic_centroids) > 0
                else np.zeros(centroid_dim, dtype=np.float64)
            )
            basis_list: list[np.ndarray] = []
            if cached_fitted is not None and cached_fitted.initial_basis:
                for b in cached_fitted.initial_basis[:2]:
                    b_arr = np.asarray(b, dtype=np.float64).reshape(-1)
                    if len(b_arr) == centroid_dim and bool(np.all(np.isfinite(b_arr))):
                        bn = float(np.linalg.norm(b_arr))
                        if bn > 1e-9:
                            basis_list.append(b_arr / bn)
            elif topic_centroids is not None and len(topic_centroids) >= 2:
                c_centered = topic_centroids - centroid_mean_vec[None, :]
                _u_c, s_c, vt_c = np.linalg.svd(c_centered, full_matrices=False)
                for j in range(min(2, len(s_c))):
                    if float(s_c[j]) > 1e-9:
                        vec = vt_c[j].copy()
                        idx = int(np.argmax(np.abs(vec)))
                        if vec[idx] < 0:
                            vec = -vec
                        basis_list.append(vec)

            if len(basis_list) == 1 and topic_vectors:
                sample_centered: list[np.ndarray] = []
                cand_keys = (
                    cached_fitted.fact_keys[:256]
                    if cached_fitted is not None and cached_fitted.fact_keys
                    else sorted(topic_vectors)[:256]
                )
                for fk in cand_keys:
                    fblob = topic_vectors.get(fk)
                    if not fblob:
                        continue
                    fnode = nodes_map.get(fk)
                    if not fnode or fnode["kind"] != "fact" or not fnode["is_active"]:
                        continue
                    arr = semantic_blob_to_numpy(fblob)
                    if arr is None or len(arr) != centroid_dim or not bool(np.any(arr)):
                        continue
                    arr64 = np.asarray(arr, dtype=np.float64)
                    nrm = float(np.linalg.norm(arr64))
                    if not math.isfinite(nrm) or nrm <= 1e-8:
                        continue
                    shifted = (arr64 / nrm) - fact_mean_vec
                    sn = float(np.linalg.norm(shifted))
                    if sn > 1e-8:
                        sample_centered.append((shifted / sn) - centroid_mean_vec)
                if sample_centered:
                    res_mat = np.stack(sample_centered, axis=0)
                    b0 = basis_list[0]
                    res_mat = res_mat - np.outer(res_mat @ b0, b0)
                    _u_r, s_r, vt_r = np.linalg.svd(res_mat, full_matrices=False)
                    if len(s_r) > 0 and float(s_r[0]) > 1e-9:
                        vec = vt_r[0].copy()
                        vec -= float(vec @ b0) * b0
                        vn = float(np.linalg.norm(vec))
                        if vn > 1e-9:
                            vec = vec / vn
                            idx = int(np.argmax(np.abs(vec)))
                            if vec[idx] < 0:
                                vec = -vec
                            basis_list.append(vec)

            if basis_list:
                while len(basis_list) < 2:
                    basis_list.append(np.zeros(centroid_dim, dtype=np.float64))
                basis_2d = np.stack(basis_list[:2], axis=0)
                if topic_centroids is not None and len(topic_centroids) > 0:
                    c_proj = (topic_centroids - centroid_mean_vec[None, :]) @ basis_2d.T
                    c_scale = float(np.linalg.norm(c_proj, axis=1).max())
                    if math.isfinite(c_scale) and c_scale > 1e-6:
                        basis_proj_scale = c_scale

        # 7b. Self Memory Zone (`self.sqlite3`) & Zone 0 Public Experiences (`world.sqlite3`)
        # Appended strictly post-topic_layout so Zone 2 Spherical K-means stays isolated.
        # Single-Star Dual-Lens Folding: public_experiences matching a self_fact lineage_id fold
        # directly onto self:<id> (`has_public_lens`, `public_summary`, `public_experience_id`)
        # instead of emitting a duplicate pubexp:<id> node + self->pubexp edge.
        self_by_lineage: dict[str, list[str]] = {}
        self_vec_by_node: dict[str, np.ndarray] = {}
        valid_pub_items: list[dict[str, Any]] = []
        pub_item_by_lineage: dict[str, dict[str, Any]] = {}
        pub_ids_by_lineage: dict[str, list[str]] = {}

        if hasattr(self.world, "list_public_experiences"):
            try:
                raw_pub_items = (
                    _call_store_method(self.world.list_public_experiences, limit=500) or ()
                )
            except Exception:
                raw_pub_items = ()
            for pitem in raw_pub_items:
                if not isinstance(pitem, dict) or not pitem.get("id"):
                    continue
                p_created = float(pitem.get("created_at") or ts)
                if now is not None and p_created > ts:
                    continue
                valid_pub_items.append(pitem)
                p_id = str(pitem["id"])
                p_lid = str(pitem.get("lineage_id") or "").strip()
                if p_lid:
                    pub_ids_by_lineage.setdefault(p_lid, []).append(p_id)
                    prev_p = pub_item_by_lineage.get(p_lid)
                    cur_upd = float(pitem.get("updated_at") or p_created)
                    prev_upd = (
                        float(prev_p.get("updated_at") or prev_p.get("created_at") or 0.0)
                        if prev_p is not None
                        else -1.0
                    )
                    if prev_p is None or cur_upd >= prev_upd:
                        pub_item_by_lineage[p_lid] = pitem

        folded_pub_ids: set[str] = set()
        self_with_public_lens = 0

        if self_store_ref is not None and (
            hasattr(self_store_ref, "load_graph_facts") or hasattr(self_store_ref, "list_facts")
        ):
            try:
                if hasattr(self_store_ref, "load_graph_facts"):
                    raw_self = _call_store_method(
                        self_store_ref.load_graph_facts,
                        include_superseded=include_superseded,
                        limit=2000,
                        now=ts,
                    )
                else:
                    raw_self = _call_store_method(
                        self_store_ref.list_facts,
                        include_all_domains=True,
                        include_superseded=include_superseded,
                        limit=500,
                        now=ts,
                    )
                self_facts = (
                    raw_self.get("items", ()) if isinstance(raw_self, dict) else (raw_self or ())
                )
            except Exception:
                self_facts = ()
            for sf in self_facts:
                if not isinstance(sf, dict) or not sf.get("id"):
                    continue
                sf_created = float(sf.get("created_at") or ts)
                if now is not None and sf_created > ts:
                    continue
                sf_id = str(sf["id"])
                sf_nid = f"self:{sf_id}"
                sf_updated = float(sf.get("updated_at") or sf_created)
                sf_vfrom = float(sf.get("valid_from") or sf_created)
                sf_vuntil = float(sf["valid_until"]) if sf.get("valid_until") is not None else None
                _track_ts(sf_created)
                if now is None or sf_updated <= ts:
                    _track_ts(sf_updated)
                _track_ts(sf_vfrom)
                vtier = str(sf.get("visibility_tier") or "self_personal")
                dscope = str(sf.get("domain_scope") or "")
                lid = str(sf.get("lineage_id") or "").strip()
                tier_label = "场域社交" if vtier == "self_social" else "个人经历"
                sub_parts = ["自身记忆", tier_label]
                if dscope:
                    sub_parts.append(dscope)
                sf_text = str(sf.get("text") or "")
                sf_topic = str(sf.get("topic") or sf_id)
                sf_sup = str(sf["superseded_by"]) if sf.get("superseded_by") is not None else None
                sf_active = bool(sf.get("is_active", sf_sup is None))

                if sf_active and sf_sup is None:
                    raw_sf_vec = sf.get("vector_np")
                    if isinstance(raw_sf_vec, np.ndarray) and raw_sf_vec.ndim == 1:
                        sf_v64 = np.asarray(raw_sf_vec, dtype=np.float64)
                        if bool(np.all(np.isfinite(sf_v64))):
                            sf_vn = float(np.linalg.norm(sf_v64))
                            if math.isfinite(sf_vn) and sf_vn > 1e-8:
                                self_vec_by_node[sf_nid] = sf_v64 / sf_vn

                homing_meta = _compute_self_homing(
                    sf=sf,
                    lid=lid,
                    vtier=vtier,
                    nodes_map=nodes_map,
                    fact_by_lineage=fact_by_lineage,
                    entity_name_to_node=entity_name_to_node,
                    resolver_names=resolver_names,
                    topic_by_node=topic_by_node,
                    topic_coords=topic_coords,
                    group_count=group_count,
                    topic_centroids=topic_centroids,
                    fact_mean_vec=fact_mean_vec,
                    centroid_dim=centroid_dim,
                    basis_2d=basis_2d,
                    centroid_mean_vec=centroid_mean_vec,
                    basis_proj_scale=basis_proj_scale,
                )

                matched_pub = pub_item_by_lineage.get(lid) if lid else None
                if matched_pub is not None:
                    has_public_lens = True
                    public_summary = str(
                        matched_pub.get("summary") or matched_pub.get("text") or ""
                    )
                    public_experience_id: str | None = str(matched_pub["id"])
                    folded_pub_ids.update(pub_ids_by_lineage.get(lid, ()))
                    p_cr = float(matched_pub.get("created_at") or sf_created)
                    p_up = float(matched_pub.get("updated_at") or p_cr)
                    _track_ts(p_cr)
                    if now is None or p_up <= ts:
                        _track_ts(p_up)
                    self_with_public_lens += 1
                else:
                    has_public_lens = False
                    public_summary = ""
                    public_experience_id = None

                nodes_map[sf_nid] = {
                    "id": sf_nid,
                    "raw_id": sf_id,
                    "kind": "self_fact",
                    "zone": "self",
                    "label": sf_topic,
                    "subtitle": " · ".join(sub_parts),
                    "preview": sf_text[:260],
                    "text": sf_text,
                    "category": str(sf.get("category") or "experience"),
                    "source": str(sf.get("source") or "self"),
                    "source_badge": "[Self]",
                    "visibility_tier": vtier,
                    "domain_scope": dscope,
                    "lineage_id": lid,
                    "has_public_lens": has_public_lens,
                    "public_summary": public_summary,
                    "public_experience_id": public_experience_id,
                    "tags": list(sf.get("tags") or ()),
                    "entities": list(sf.get("entities") or ()),
                    "heat": int(sf.get("heat") or 1),
                    "pinned": False,
                    "vector_kind": str(sf.get("vector_kind") or "none"),
                    "created_at": sf_created,
                    "updated_at": sf_updated,
                    "valid_from": sf_vfrom,
                    "valid_until": sf_vuntil,
                    "superseded_by": sf_sup,
                    "is_active": sf_active,
                    "evidence_event_ids": list(sf.get("evidence_event_ids") or ()),
                    "issues": [],
                    "meta": {
                        "visibility_tier": vtier,
                        "domain_scope": dscope,
                        "lineage_id": lid,
                        "has_public_lens": has_public_lens,
                        "public_summary": public_summary,
                        "public_experience_id": public_experience_id,
                        "tainted_by_owner": bool(sf.get("tainted_by_owner")),
                        "participants": list(sf.get("participants") or ()),
                        "chat_highlights": list(sf.get("chat_highlights") or ()),
                        "raw_summary": str(sf.get("raw_summary") or ""),
                        **homing_meta,
                    },
                }
                if lid:
                    self_by_lineage.setdefault(lid, []).append(sf_nid)

        _cluster_independent_self_nodes(
            nodes_map=nodes_map,
            self_vec_by_node=self_vec_by_node,
            topic_centroids=topic_centroids,
            fact_mean_vec=fact_mean_vec,
            centroid_dim=centroid_dim,
            topic_coords=topic_coords,
            basis_2d=basis_2d,
        )

        for pitem in valid_pub_items:
            p_id = str(pitem["id"])
            if p_id in folded_pub_ids:
                continue
            p_created = float(pitem.get("created_at") or ts)
            p_nid = f"pubexp:{p_id}"
            p_updated = float(pitem.get("updated_at") or p_created)
            _track_ts(p_created)
            if now is None or p_updated <= ts:
                _track_ts(p_updated)
            p_source = str(pitem.get("source") or "world")
            p_lid = str(pitem.get("lineage_id") or "").strip()
            p_text = str(pitem.get("summary") or pitem.get("text") or "")
            p_topic = str(pitem.get("topic") or p_id)
            nodes_map[p_nid] = {
                "id": p_nid,
                "raw_id": p_id,
                "kind": "public_experience",
                "zone": 0,
                "label": p_topic,
                "subtitle": f"Zone 0 公共经历 · {p_source}",
                "preview": p_text[:260],
                "text": p_text,
                "category": "public_experience",
                "source": p_source,
                "source_badge": "[Z0]",
                "lineage_id": p_lid,
                "tags": list(pitem.get("tags") or ()),
                "entities": [],
                "heat": int(pitem.get("heat") or 1),
                "pinned": False,
                "vector_kind": str(pitem.get("vector_kind") or "none"),
                "created_at": p_created,
                "updated_at": p_updated,
                "valid_from": p_created,
                "valid_until": None,
                "superseded_by": None,
                "is_active": True,
                "evidence_event_ids": [],
                "issues": [],
                "meta": {
                    "lineage_id": p_lid,
                    "source": p_source,
                },
            }

        for lid, self_nids in self_by_lineage.items():
            for snid in self_nids:
                snode = nodes_map.get(snid)
                if snode is None or not bool(snode.get("is_active")):
                    continue
                for fnid in fact_by_lineage.get(lid, ()):
                    fnode = nodes_map.get(fnid)
                    if (
                        fnode is None
                        or not bool(fnode.get("is_active"))
                        or fnode.get("superseded_by") is not None
                    ):
                        continue
                    _add_edge(
                        fnid,
                        snid,
                        "projection",
                        "跨区投影",
                        0.78,
                        directed=True,
                        meta={"lineage_id": lid},
                    )

        # 8. Zone K Outer Knowledge Ring (zone=4, strictly post-topic_layout projection)
        if (
            include_knowledge
            and self.s.knowledge_enabled
            and getattr(self.svc, "knowledge", None) is not None
        ):
            k_items = self.svc.knowledge.load_graph_items()
            if k_items:
                category_angles: dict[str, float] = {
                    "thesis": 0.0,
                    "research": math.pi / 3.0,
                    "architecture": 2.0 * math.pi / 3.0,
                    "engineering_pitfall": math.pi,
                    "concept": -2.0 * math.pi / 3.0,
                    "idea": -math.pi / 3.0,
                }

                # Prepare auto entity mention candidates (prefer longer/more specific spellings)
                auto_entity_candidates: list[tuple[str, str, str]] = []
                seen_cand_pairs: set[tuple[str, str]] = set()

                def _register_entity_cand(spelling: str, enid_val: str) -> None:
                    clean_sp = str(spelling or "").strip()
                    if len(clean_sp) < 2 or enid_val not in nodes_map:
                        return
                    sp_cf = clean_sp.casefold()
                    pair = (sp_cf, enid_val)
                    if pair in seen_cand_pairs:
                        return
                    seen_cand_pairs.add(pair)
                    auto_entity_candidates.append((clean_sp, sp_cf, enid_val))

                for ecf_k, enid_v in entity_name_to_node.items():
                    enode_v = nodes_map.get(enid_v)
                    emeta_v = (
                        enode_v.get("meta")
                        if isinstance(enode_v, dict) and isinstance(enode_v.get("meta"), dict)
                        else {}
                    )
                    disp_name = str(emeta_v.get("entity_name") or ecf_k).strip()
                    _register_entity_cand(disp_name, enid_v)

                if isinstance(resolver_names, dict):
                    for alias_cf, canon_name in resolver_names.items():
                        if not isinstance(alias_cf, str) or not isinstance(canon_name, str):
                            continue
                        enid_v = entity_name_to_node.get(canon_name.strip().casefold())
                        if enid_v is not None:
                            _register_entity_cand(alias_cf, enid_v)

                if "哈基米" in entity_name_to_node:
                    h_enid = entity_name_to_node["哈基米"]
                    for h_alias in ("Hakimi", "吉米奈", "Geminy"):
                        if h_alias.casefold() not in entity_name_to_node:
                            _register_entity_cand(h_alias, h_enid)
                elif "hakimi" in entity_name_to_node:
                    h_enid = entity_name_to_node["hakimi"]
                    for h_alias in ("哈基米", "吉米奈", "Geminy"):
                        if h_alias.casefold() not in entity_name_to_node:
                            _register_entity_cand(h_alias, h_enid)

                auto_entity_candidates.sort(key=lambda item: (-len(item[0]), item[1], item[2]))

                def _resolve_k_entity_node(raw_ent: Any) -> str | None:
                    ecf = str(raw_ent or "").strip().casefold()
                    if not ecf:
                        return None
                    enid_res = entity_name_to_node.get(ecf)
                    if enid_res is None and isinstance(resolver_names, dict):
                        canon = resolver_names.get(ecf)
                        if isinstance(canon, str):
                            enid_res = entity_name_to_node.get(canon.strip().casefold())
                    if enid_res is None and ecf in ("hakimi", "哈基米", "吉米奈", "geminy"):
                        enid_res = entity_name_to_node.get("哈基米") or entity_name_to_node.get(
                            "hakimi"
                        )
                    return enid_res if enid_res is not None and enid_res in nodes_map else None

                # Collect raw unit float64 semantic vectors for inner candidate memory nodes
                # (notebook, note, active fact, active self_fact) for unified multimodal cosine.
                k_cand_buckets: dict[int, tuple[list[str], list[np.ndarray]]] = {}
                for cand_nid, cand_blob in topic_vectors.items():
                    cnode = nodes_map.get(cand_nid)
                    if cnode is None:
                        continue
                    ckind = str(cnode.get("kind") or "")
                    if ckind == "fact":
                        if (
                            not bool(cnode.get("is_active"))
                            or cnode.get("superseded_by") is not None
                        ):
                            continue
                    elif ckind not in ("notebook", "note"):
                        continue
                    arr = semantic_blob_to_numpy(cand_blob)
                    if arr is None or not bool(np.any(arr)):
                        continue
                    arr64 = np.asarray(arr, dtype=np.float64)
                    if not bool(np.all(np.isfinite(arr64))):
                        continue
                    nrm = float(np.linalg.norm(arr64))
                    if math.isfinite(nrm) and nrm > 1e-8:
                        u_cand = arr64 / nrm
                        bucket = k_cand_buckets.setdefault(len(u_cand), ([], []))
                        bucket[0].append(cand_nid)
                        bucket[1].append(u_cand)

                for cand_nid, u_self in self_vec_by_node.items():
                    if cand_nid not in nodes_map:
                        continue
                    bucket = k_cand_buckets.setdefault(len(u_self), ([], []))
                    bucket[0].append(cand_nid)
                    bucket[1].append(u_self)

                k_cand_by_dim: dict[int, tuple[list[str], np.ndarray]] = {
                    dim_k: (c_ids, np.stack(c_vecs, axis=0))
                    for dim_k, (c_ids, c_vecs) in k_cand_buckets.items()
                    if c_vecs
                }

                # Resolve fallback alias `notebook:main` -> primary pinned (or first) notebook node
                primary_notebook_nid: str | None = None
                for cand_nid, cand_node in nodes_map.items():
                    if cand_node.get("kind") != "notebook":
                        continue
                    if bool(cand_node.get("pinned")):
                        primary_notebook_nid = cand_nid
                        break
                    if primary_notebook_nid is None:
                        primary_notebook_nid = cand_nid

                for kdoc in k_items:
                    if now is not None and float(kdoc.get("created_at") or 0.0) > ts:
                        continue
                    _track_ts(kdoc.get("created_at"))
                    if now is None or float(kdoc.get("updated_at") or 0.0) <= ts:
                        _track_ts(kdoc.get("updated_at"))
                    doc_id = str(kdoc["id"])
                    nid = f"knowledge:{doc_id}"
                    origin = str(kdoc["origin"])
                    kind = "knowledge_doc" if origin == "imported_file" else "knowledge_card"
                    k_eids = list(kdoc.get("evidence_event_ids") or ())
                    k_ents = list(kdoc.get("entities") or ())

                    # Sanitize/deduplicate manual related_memory_ids while preserving order
                    k_rel_ids: list[str] = []
                    seen_rel_ids: set[str] = set()
                    for raw_rid in kdoc.get("related_memory_ids") or ():
                        rid_clean = str(raw_rid or "").strip()
                        if rid_clean and rid_clean not in seen_rel_ids:
                            seen_rel_ids.add(rid_clean)
                            k_rel_ids.append(rid_clean)

                    for eid in k_eids:
                        evnid = f"event:{eid}"
                        if evnid in nodes_map:
                            _add_edge(
                                nid,
                                evnid,
                                "knowledge_evidence",
                                "distilled_from",
                                0.72,
                                directed=True,
                            )

                    # 1. Manual related_memory_ids (highest priority for entity & memory bridges)
                    linked_enids: set[str] = set()
                    matched_enids: list[str] = []
                    manual_mem_ids: set[str] = set()
                    linked_mem_ids: list[str] = []

                    for raw_target_id in k_rel_ids:
                        target_id = raw_target_id
                        if (
                            target_id == "notebook:main"
                            and target_id not in nodes_map
                            and primary_notebook_nid is not None
                        ):
                            target_id = primary_notebook_nid
                        if target_id == nid or target_id not in nodes_map:
                            continue
                        target_node = nodes_map[target_id]
                        tkind = str(target_node.get("kind") or "")
                        if target_id.startswith("entity:") or tkind == "entity":
                            if target_id not in linked_enids:
                                linked_enids.add(target_id)
                                matched_enids.append(target_id)
                                _add_edge(
                                    nid,
                                    target_id,
                                    "knowledge_entity",
                                    "references_entity",
                                    0.85,
                                    meta={"link_source": "manual"},
                                )
                        elif tkind in ("notebook", "note", "fact", "self_fact"):
                            if target_id not in manual_mem_ids:
                                manual_mem_ids.add(target_id)
                                linked_mem_ids.append(target_id)
                                _add_edge(
                                    nid,
                                    target_id,
                                    "knowledge_memory",
                                    "手动关联",
                                    0.88,
                                    directed=True,
                                    meta={
                                        "link_source": "manual",
                                        "target_kind": tkind,
                                    },
                                )

                    # 2. Explicit kdoc["entities"] -> knowledge_entity (weight=0.70)
                    for raw_ent in k_ents:
                        enid = _resolve_k_entity_node(raw_ent)
                        if enid is not None and enid not in linked_enids:
                            linked_enids.add(enid)
                            matched_enids.append(enid)
                            _add_edge(
                                nid,
                                enid,
                                "knowledge_entity",
                                "references_entity",
                                0.70,
                                meta={"link_source": "explicit"},
                            )

                    # 3. Auto entity mention discovery from title + summary + tags (cap at 6)
                    if auto_entity_candidates:
                        k_tags_txt = " ".join(str(t) for t in (kdoc.get("tags") or ()))
                        scan_parts = (
                            kdoc.get("title") or "",
                            kdoc.get("summary") or "",
                            k_tags_txt,
                        )
                        scan_text = " ".join(part for part in scan_parts if part).strip()
                        if scan_text:
                            scan_low = scan_text.casefold()
                            auto_added = 0
                            for spelling, sp_cf, enid in auto_entity_candidates:
                                if auto_added >= 6:
                                    break
                                if enid in linked_enids or sp_cf not in scan_low:
                                    continue
                                if _mentioned(spelling, scan_text):
                                    linked_enids.add(enid)
                                    matched_enids.append(enid)
                                    auto_added += 1
                                    _add_edge(
                                        nid,
                                        enid,
                                        "knowledge_entity",
                                        "references_entity",
                                        0.58,
                                        meta={"link_source": "auto_mention"},
                                    )

                    # 4. Cross-modal / semantic unit-cosine memory linking (Top 3, NO mean shift)
                    vec_np = kdoc.get("vector_np")
                    u_k: np.ndarray | None = None
                    if isinstance(vec_np, np.ndarray) and vec_np.ndim == 1:
                        k64 = np.asarray(vec_np, dtype=np.float64)
                        if bool(np.all(np.isfinite(k64))):
                            kn = float(np.linalg.norm(k64))
                            if math.isfinite(kn) and kn > 1e-8:
                                u_k = k64 / kn

                    if u_k is not None:
                        cand_entry = k_cand_by_dim.get(len(u_k))
                        if cand_entry is not None:
                            cand_ids, cand_mat = cand_entry
                            sims = cand_mat @ u_k
                            k_mod = str(kdoc.get("modality") or "").strip().lower()
                            is_cross_modal = k_mod in ("image", "audio", "video", "pdf")
                            sim_threshold = 0.52 if is_cross_modal else 0.62
                            link_src = "cross_modal" if is_cross_modal else "semantic"
                            scored_mems: list[tuple[float, str]] = []
                            for idx_c, raw_sim in enumerate(sims):
                                sv = float(raw_sim)
                                if not math.isfinite(sv) or sv < sim_threshold:
                                    continue
                                cid = cand_ids[idx_c]
                                if cid in manual_mem_ids or cid == nid:
                                    continue
                                scored_mems.append((min(1.0, sv), cid))
                            scored_mems.sort(key=lambda pair: (-pair[0], pair[1]))
                            for sim_val, cid in scored_mems[:3]:
                                target_node = nodes_map.get(cid)
                                if target_node is None:
                                    continue
                                pct = int(round(sim_val * 100))
                                rel_prefix = "跨模态关联" if is_cross_modal else "语义关联"
                                rel_lbl = f"{rel_prefix} {pct}%"
                                edge_w = round(min(0.95, max(0.45, sim_val)), 4)
                                _add_edge(
                                    nid,
                                    cid,
                                    "knowledge_memory",
                                    rel_lbl,
                                    edge_w,
                                    directed=True,
                                    meta={
                                        "link_source": link_src,
                                        "similarity": round(sim_val, 4),
                                        "target_kind": str(target_node["kind"]),
                                    },
                                )
                                linked_mem_ids.append(cid)

                    # Compute primary_topic_id via vector cosine or evidence/entity/memory votes
                    primary_topic_id: int | None = None
                    if (
                        topic_centroids is not None
                        and fact_mean_vec is not None
                        and centroid_dim is not None
                        and u_k is not None
                        and len(u_k) == centroid_dim
                    ):
                        shifted_k = u_k - fact_mean_vec
                        sn_k = float(np.linalg.norm(shifted_k))
                        if math.isfinite(sn_k) and sn_k > 1e-8:
                            scores_k = (shifted_k / sn_k) @ topic_centroids.T
                            best_tid = int(np.argmax(scores_k))
                            if float(scores_k[best_tid]) > 0.0:
                                primary_topic_id = best_tid
                    elif (
                        group_count == 1
                        and fact_mean_vec is not None
                        and centroid_dim is not None
                        and u_k is not None
                        and len(u_k) == centroid_dim
                    ):
                        mean_nrm = float(np.linalg.norm(fact_mean_vec))
                        if math.isfinite(mean_nrm) and mean_nrm > 1e-8:
                            if float(u_k @ (fact_mean_vec / mean_nrm)) > 0.0:
                                primary_topic_id = 0

                    if primary_topic_id is None and (topic_by_node or linked_mem_ids):
                        votes: Counter[int] = Counter()
                        for eid in k_eids:
                            for rank, gid in enumerate(topic_by_node.get(f"event:{eid}", ())):
                                votes[int(gid)] += 2 if rank == 0 else 1
                        for enid in matched_enids:
                            for rank, gid in enumerate(topic_by_node.get(enid, ())):
                                votes[int(gid)] += 2 if rank == 0 else 1
                        for mnid in linked_mem_ids:
                            tids = topic_by_node.get(mnid)
                            if tids:
                                for rank, gid in enumerate(tids):
                                    votes[int(gid)] += 2 if rank == 0 else 1
                            else:
                                mnode = nodes_map.get(mnid)
                                mmeta = (
                                    mnode.get("meta")
                                    if isinstance(mnode, dict)
                                    and isinstance(mnode.get("meta"), dict)
                                    else None
                                )
                                if mmeta and mmeta.get("homing_mode") == "homed":
                                    ptid = mmeta.get("primary_topic_id")
                                    if isinstance(ptid, int) and 0 <= ptid < group_count:
                                        votes[ptid] += 2
                                    stid = mmeta.get("secondary_topic_id")
                                    if (
                                        isinstance(stid, int)
                                        and stid != ptid
                                        and 0 <= stid < group_count
                                    ):
                                        votes[stid] += 1
                        if votes:
                            primary_topic_id = sorted(votes, key=lambda g: (-votes[g], g))[0]

                    topic_affinity_angle: float | None = None
                    if primary_topic_id is not None and 0 <= primary_topic_id < len(topic_coords):
                        tx, ty = (
                            float(topic_coords[primary_topic_id][0]),
                            float(topic_coords[primary_topic_id][1]),
                        )
                        if math.hypot(tx, ty) > 1e-6:
                            topic_affinity_angle = round(math.atan2(ty, tx), 4)
                    if topic_affinity_angle is None:
                        base_ang = category_angles.get(str(kdoc["category"]), 0.0)
                        jitter_h = int(
                            hashlib.blake2s(doc_id.encode("utf-8"), digest_size=2).hexdigest(), 16
                        )
                        jitter = ((jitter_h / 65535.0) - 0.5) * 0.45
                        topic_affinity_angle = round(base_ang + jitter, 4)

                    nodes_map[nid] = {
                        "id": nid,
                        "raw_id": doc_id,
                        "kind": kind,
                        "zone": 4,
                        "label": kdoc["title"],
                        "subtitle": f"Zone K · {kdoc['category']} · {kdoc['modality']}",
                        "preview": kdoc["summary"][:260],
                        "text": kdoc["summary"],
                        "category": kdoc["category"],
                        "source": origin,
                        "source_badge": "[ZK]",
                        "tags": list(kdoc.get("tags") or ()),
                        "entities": k_ents,
                        "heat": int(kdoc.get("heat") or 1),
                        "pinned": bool(kdoc.get("pinned")),
                        "vector_kind": str(kdoc.get("vector_kind") or "none"),
                        "created_at": kdoc["created_at"],
                        "updated_at": kdoc["updated_at"],
                        "valid_from": kdoc["created_at"],
                        "valid_until": None,
                        "superseded_by": None,
                        "is_active": True,
                        "evidence_event_ids": k_eids,
                        "issues": [],
                        "meta": {
                            "doc_id": doc_id,
                            "origin": origin,
                            "category": kdoc["category"],
                            "modality": kdoc["modality"],
                            "chunk_count": int(kdoc.get("chunk_count") or 0),
                            "source_uri": str(kdoc.get("source_uri") or ""),
                            "pinned": bool(kdoc.get("pinned")),
                            "has_asset": bool(kdoc.get("has_asset")),
                            "preview_data_url": str(kdoc.get("preview_data_url") or ""),
                            "evidence_event_ids": k_eids,
                            "related_memory_ids": k_rel_ids,
                            "primary_topic_id": primary_topic_id,
                            "topic_affinity_angle": topic_affinity_angle,
                            "formula_latex": str(kdoc.get("formula_latex") or ""),
                        },
                    }

        # Compute degree (normal edges only) & summary stats
        degree_counts: dict[str, int] = {}
        for e in edges:
            if not e["xray_only"]:
                degree_counts[e["source"]] = degree_counts.get(e["source"], 0) + 1
                degree_counts[e["target"]] = degree_counts.get(e["target"], 0) + 1

        by_kind: dict[str, int] = {}
        issue_nodes = 0
        for nid, node in nodes_map.items():
            node["degree"] = degree_counts.get(nid, 0)
            k = str(node["kind"])
            by_kind[k] = by_kind.get(k, 0) + 1
            if node["issues"]:
                issue_nodes += 1

        # The oldest linked task can predate every star in the loaded window.
        for turn in dialogue:
            _track_ts(turn["created_at"])
        min_ts = min(timestamps) if timestamps else ts - 86400.0
        max_ts = max(max(timestamps), ts) if timestamps else ts

        expected_node_count = (
            len(nodes_map) + pending_events + pending_episodes + pending_sessions
            if tier == "core"
            else len(nodes_map)
        )

        result = {
            "generated_at": _iso_utc(ts),
            "tier": tier,
            "checkup_pending": not include_checkup,
            "expected_node_count": expected_node_count,
            "health_score": checkup["health_score"] if checkup is not None else None,
            "health_status": checkup["status"] if checkup is not None else "pending",
            "summary_counts": checkup["summary_counts"] if checkup is not None else {},
            "time_range": {
                "min_ts": round(min_ts, 3),
                "max_ts": round(max_ts, 3),
                "now_ts": round(ts, 3),
            },
            "counts": {
                "nodes": len(nodes_map),
                "edges": len(edges),
                "by_kind": by_kind,
                "issue_nodes": issue_nodes,
                "duplicate_pairs": len(duplicate_pairs),
                "self_with_public_lens": self_with_public_lens,
            },
            "stats": {
                "self_with_public_lens": self_with_public_lens,
                "self_facts": by_kind.get("self_fact", 0),
                "standalone_public_experiences": by_kind.get("public_experience", 0),
            },
            "nodes": list(nodes_map.values()),
            "edges": edges,
            "dialogue_turns": dialogue,
            "episode_threads": episode_threads,
            "conversations": conversations,
            "duplicate_pairs": duplicate_pairs,
            "truncated": truncated,
            **({"topic_map": topic_map_out} if topic_map_out is not None else {}),
        }
        with self._cache_lock:
            self._constellation_cache[constellation_key] = result
            self._constellation_cache.move_to_end(constellation_key)
            while len(self._constellation_cache) > self._constellation_cache_max:
                self._constellation_cache.popitem(last=False)
        return result
