"""Local Zone 2 entity resolution. No lookups across facts, users or security zones."""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass
from typing import TypedDict

from .auth import clean_text, contains_secret, redact_secrets, sanitize_text
from .config import Settings

OWNER_LABEL = "BOISER"

# Only unambiguous, project-specific spellings. Keep the assistant, its clients,
# deployed models and the projects they work on as distinct graph nodes.
_DEFAULT_NAMES = {
    OWNER_LABEL: (),
    "哈基米": (),
    "Antigravity": ("AGY",),
    "hakimi-memory": ("Hakimi Memory",),
    "hakimi-surf": ("Hakimi Surf",),
    "DX4600": (),
    "Gemini": (),
    "Codex": (),
    "Hermes": (),
    "OpenClaw": (),
    "Vertex AI": (),
    "Blender": (),
}
_GENERIC = frozenset(
    "我 你 他 她 它 我们 你们 他们 她们 大家 本人 对方 用户 主人 助手 人类 模型 项目 系统 任务 "
    "设备 文件 记忆 服务 平台 聊天 对话 继续 继续吧 未知 无 "
    "i me you we they user owner assistant system human project null none unknown".split()
)
_INTERNAL = re.compile(r"(?i)^(?:mem|om|archive|batch|episode|fact)[_:]|^[0-9a-f]{16,}$")
# Reject path components, identifier fragments, URLs, email addresses and file stems.
_TOKEN = r"\-a-zA-Z0-9_@/\\=+%&"
_STATEMENT = re.compile(
    r"^(我|用户|主人|BOISER)\s*(?:更|最|一直|通常)?"
    r"(不喜欢|喜欢|偏好|习惯|决定|选择|希望|不想|想要|打算)\s*"
    r"([^，,。！？?!：:；;「」“”\"'\n]{2,80})[。！! ]*$",
    re.IGNORECASE,
)


def _mentioned(name: str, text: str, *, project_path: bool = False) -> bool:
    # Python \b cannot separate e.g. "在DX4600上" because Han is alphanumeric.
    left = rf"(?<![{_TOKEN}.])" if name[0].isascii() else r"(?<![/\\@])"
    right = rf"(?![{_TOKEN}]|\.[a-zA-Z0-9])" if name[-1].isascii() else r"(?![/\\@])"
    if re.search(left + re.escape(name) + right, text, re.IGNORECASE):
        return True
    if project_path and name in {"hakimi-memory", "hakimi-surf"}:
        # An exact repository directory can corroborate a named project, never a person.
        return bool(re.search(r"[/\\]" + re.escape(name) + r"(?=[/\\]|\b\.git\b|$)", text, re.I))
    return False


@dataclass(frozen=True, slots=True)
class EntityEvidence:
    source: str
    user: str
    assistant: str


class EntityOrigin(TypedDict):
    kind: str
    evidence_event_ids: list[str]


def embedding_labels(labels: Sequence[str], origins: dict[str, EntityOrigin]) -> list[str]:
    """Only include names from the caller or model, never local identity expansions."""
    return [s for s in labels if s not in origins or origins[s]["kind"] == "model"]


def _owner_statement(text: str, ev: EntityEvidence) -> bool:
    """Require a matching subject, predicate and object in the actual AGY user field."""
    if ev.source not in {"antigravity_mac", "antigravity_cloud"}:
        return False
    fact = _STATEMENT.fullmatch(text)
    original = _STATEMENT.fullmatch(ev.user)
    return bool(
        fact
        and original
        and fact[1] != "我"
        and original[1] == "我"
        and original[2] == fact[2]
        and original[3].strip().casefold() == fact[3].strip().casefold()
    )


class EntityResolver:
    """Preserve explicit client labels and vet automatic labels against local evidence."""

    def __init__(self, settings: Settings) -> None:
        self._secrets = settings.configured_secrets()
        self._names: dict[str, str] = {}
        self._spellings: dict[str, list[str]] = {}
        for canonical, aliases in (*_DEFAULT_NAMES.items(), *settings.owner_entity_aliases.items()):
            name = self._candidate(canonical)
            if not name:
                raise ValueError("Invalid owner entity name")
            for raw in (name, *aliases):
                spelling = self._candidate(raw)
                if not spelling:
                    raise ValueError("Invalid owner entity alias")
                previous = self._names.setdefault(spelling.casefold(), name)
                if previous != name:
                    raise ValueError("Conflicting owner entity aliases")
                self._spellings.setdefault(name, []).append(spelling)

    def _candidate(self, raw: object) -> str:
        if not isinstance(raw, str):
            return ""
        name = clean_text(raw)
        if (
            not 2 <= len(name) <= 48
            or name.casefold() in _GENERIC
            or not any(c.isalpha() for c in name)
            or _INTERNAL.search(name)
            or re.search(r"[/\\@<>:={}\[\]\n\t]", name)
            or re.search(r"(?i)\.(?:py|js|ts|md|json|txt|log|ini|toml|yaml|yml|sql|env)$", name)
            or contains_secret(name, self._secrets)
        ):
            return ""
        return name

    def evidence(self, source: str, user: str, assistant: str) -> EntityEvidence:
        # Only the fields visible to the archiver. Never search the synthetic
        # 'BOISER: ... / 哈基米: ...' speaker prefixes in verbatim.
        def cleaned(value: str) -> str:
            return redact_secrets(clean_text(value[:3000]), self._secrets)

        return EntityEvidence(source, cleaned(user), cleaned(assistant))

    def additions(
        self,
        topic: str,
        text: str,
        *,
        existing: Sequence[str] = (),
        proposals: object = None,
        evidence: dict[str, EntityEvidence] | None = None,
    ) -> dict[str, EntityOrigin]:
        """Return append-only changes. None means direct client text, {} means missing evidence."""
        body = redact_secrets(clean_text(text), self._secrets)
        doc = redact_secrets(clean_text(topic), self._secrets) + "\n" + body
        seen = {self._names.get(s.casefold(), s).casefold() for s in existing}
        result: dict[str, EntityOrigin] = {}

        def add(name: str, kind: str) -> None:
            if name.casefold() in seen or len(existing) + len(result) >= 16:
                return
            ids: list[str] = []
            if evidence is not None:
                aliases = self._spellings.get(name, (name,))
                for eid, ev in evidence.items():
                    if kind == "owner_statement":
                        supported = _owner_statement(body, ev)
                    else:
                        supported = any(
                            _mentioned(alias, part, project_path=kind == "mention")
                            for part in (ev.user, ev.assistant)
                            for alias in aliases
                        )
                    if supported:
                        ids.append(eid)
                if not ids:
                    return
            seen.add(name.casefold())
            result[name] = {"kind": kind, "evidence_event_ids": ids}

        if evidence:
            add(OWNER_LABEL, "owner_statement")
        for name, spellings in self._spellings.items():
            if any(_mentioned(alias, doc) for alias in spellings):
                add(name, "mention")
        if evidence and isinstance(proposals, list):
            for raw in proposals[:64]:
                if label := self._candidate(raw):
                    name = self._names.get(label.casefold(), label)
                    # A name elsewhere in a cited dialogue is insufficient to identify its owner.
                    if name != OWNER_LABEL:
                        add(name, "model" if name == label else "alias")
        return result

    def direct(
        self, topic: str, text: str, labels: Sequence[str]
    ) -> tuple[list[str], dict[str, EntityOrigin]]:
        """Caller-supplied names retain their spelling and priority up to the storage cap."""
        topic = sanitize_text(topic, self._secrets, max_chars=80, reject_on_secret=True)
        text = sanitize_text(text, self._secrets, max_chars=600, reject_on_secret=True)
        existing: dict[str, str] = {}
        for raw in labels[:16]:
            if not isinstance(raw, str):
                continue
            name = clean_text(raw)
            if name and not contains_secret(name, self._secrets):
                name = name[:48].rstrip()
                existing.setdefault(name.lower(), name)
        names = list(existing.values())
        extra = self.additions(topic, text, existing=names)
        return [*names, *extra], extra
