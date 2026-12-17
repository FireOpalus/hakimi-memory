"""Derive short-reply context exclusively from ordered, same-source AGY turns."""

from __future__ import annotations

import hashlib
import re
from collections import defaultdict
from dataclasses import dataclass
from typing import Any

from .auth import CREDENTIAL_RE
from .passages import AGY_SOURCES

LEGACY_CONVERSATIONS = frozenset(("legacy_antigravity", "legacy_short_term"))
# Protect the entire turn BEFORE splitting. The character offsets must still address the
# immutable source text, even for a credential spanning a passage boundary.
_PRIVATE = re.compile(
    r"-----BEGIN [^-]*PRIVATE KEY-----[\s\S]*?(?:-----END [^-]*PRIVATE KEY-----|\Z)"
    r"|\b(?:gh[pousr]_|github_pat_|AKIA|xox[baprs]-)[\w-]{12,}"
    r"|\beyJ[\w-]+\.[\w-]+\.[\w-]+"
    r"|(?:https?|socks5)://[^/\s]+:[^/\s]+@",
    re.I,
)
_FOLLOW_UP = re.compile(
    r"(?:好的?|行|可以|没问题|嗯+|对的?|是的?|好吧|收到|明白了?|同意|没错|确认|就这么做|那就这样)"
    r"|(?:好的?|行|可以|那|你|请|帮我|再|先|接下来|然后|就|麻烦你)*"
    r"(?:继续|接着|往下|开始|试试|试一下|再来|执行|做吧|下一步|下一条|下一张|下一段|接下来呢)"
    r"(?:吧|呢|啊|下去|来|做|弄|试试|试一下|看看|改|优化|跑|处理|执行|一个|一步|一下|干|说|完善|完成|推进|下一步|往下|进行|帮我|这个|任务|工作|刚才的|之前的|上次的|接下来)*"
    r"|(?:就|可以|好的?|那|先|请|我觉得|我选|选择?|用|按|采用|还是)*"
    r"(?:这个|那个|刚才的|上面(?:的)?|你说的|你的建议|你的方案|你说的方案|"
    r"(?:第|方案)?[一二三四五六七八九两1-9abc](?:个|种|项|条|号|套|个方案|种方案)?)"
    r"(?:吧|来|做|就行|就好|试试|可以|执行|继续|方案|的)*"
    r"|(?:为什么|然后呢|还有呢|怎么样了|进度呢|进展如何|结果呢|那怎么办|下一步呢|怎么回事|"
    r"你觉得呢|你认为呢|你怎么看|现在呢|还有吗|怎么样|什么意思|怎么说|怎么做|怎么改|弄好了吗|"
    r"好了没|完成了吗|再试试|再试一次|再来一次|重新试试|再检查一下|你试试|试试看|可以试试|还不行|"
    r"还是不行|还是一样|还是没用|没效果|失败了|成功了|这样可以吗|我觉得可以|就这么办|按照你说的来)"
    r"|(?:ok(?:ay)?|yes|sure|continue|goahead|goon|proceed|dothat|doit|next|keepgoing|tryit|option[1-9abc])"
)
_REFERENTIAL = re.compile(
    r"^(?:那|所以|那就|你|请|我觉得|就|你觉得|你说的)?"
    r"(?:这个|那个|刚才那个|之前那个|这个方案|你说的这个|这一步|上面那个|刚才的|这两个|这几个|它)"
    r"(?:呢|怎么样|是什么|什么意思|怎么办|有用吗|怎么用|能用吗|可以吗|行吗|怎么做|可以|不行|"
    r"能不能|怎么|为什么|是不是|能|会不会|还需要|有没|需要|也要|和|跟|还有|效果|方案|改成|改为|换成)"
)
_PUNCT = re.compile(r"[\s。？！、，,.;；!?~～…]+")
_OPTION = re.compile(r"(?:第|方案|选|按|用)([一二三四五六七八九两1-9a-c])", re.I)


def is_follow_up(text: str) -> bool:
    if len(text) > 100:
        return False
    normalized = _PUNCT.sub("", text.strip()).casefold()
    if not normalized or len(normalized) > 40:
        return False
    if len(normalized) == 1 and normalized in "abc123456789一二三四五六七八九两":
        return False
    if _FOLLOW_UP.fullmatch(normalized):
        return True
    if re.search("换个|换话题|另外|另一个|新问题|新任务|先不|不用|别继续|其他问题", normalized):
        return False
    return len(normalized) <= 18 and bool(_REFERENTIAL.match(normalized))


def masked(text: str, secrets: list[str]) -> str:
    for secret in secrets:
        if len(secret) >= 8:
            text = text.replace(secret, "*" * len(secret))
    for pattern in (_PRIVATE, CREDENTIAL_RE):
        text = pattern.sub(lambda m: "*" * len(m[0]), text)
    return text


@dataclass(frozen=True, slots=True)
class Position:
    conversation: str
    step: int
    # An exact archive source key identifies the user step, never the assistant step.
    reply: int | None
    # -1 is the start or a known interruption. None means older capture data without a hint.
    previous: int | None = None
    earlier_reply: bool = False
    # AGY backup segments can reuse step numbers from the parent trajectory.
    # Only a verified, encrypted import can supply this physical segment ID.
    segment: str | None = None

    @classmethod
    def parse(
        cls, conversation: str, data: dict[str, Any], *, allow_archive: bool = False
    ) -> Position | None:
        step, reply = data.get("user_step"), data.get("assistant_step")
        previous = data.get("previous_user_step")
        archive = data.get("archive_only") is True
        if (
            not isinstance(conversation, str)
            or not conversation.strip()
            or conversation in LEGACY_CONVERSATIONS
            or type(step) is not int
            or step < 0
            or (previous is not None and (type(previous) is not int or not -1 <= previous < step))
        ):
            return None
        if archive:
            if (
                not allow_archive
                or reply is not None
                or previous is None
                or data.get("earlier_reply")
            ):
                return None
        elif type(reply) is not int or reply <= step:
            return None
        return cls(conversation, step, reply, previous, bool(data.get("earlier_reply")))


@dataclass(frozen=True, slots=True)
class ReplyVersion:
    """Small, in-memory proof for a reply to one user step. Never a preceding turn."""

    id: str
    previous_id: str | None
    user_digest: bytes
    timestamp: float
    position: Position

    @classmethod
    def from_event(cls, event: dict, position: Position) -> ReplyVersion | None:
        user = (event.get("dialogue") or {}).get("user")
        previous = (event.get("metadata") or {}).get("previous_event_id")
        if not isinstance(user, str) or not user.strip() or position.reply is None:
            return None
        if previous is not None and (not isinstance(previous, str) or not previous):
            return None
        return cls(
            event["id"],
            previous,
            hashlib.sha256(user.encode()).digest(),
            event["timestamp_epoch"],
            position,
        )


def reply_order(versions: list[ReplyVersion | None]) -> list[str]:
    """Order one source/session/step only if every revision belongs to a single path.

    AGY Stop can save progress, then continue without a new user input. Do not
    elect a winner by insertion order, reply length or the largest step number.
    """
    rows = {v.id: v for v in versions if v is not None}
    if len(rows) != len(versions) or len(rows) < 2:
        return []
    if len({(v.position.conversation, v.position.step, v.user_digest) for v in rows.values()}) != 1:
        return []
    tails = rows.keys() - {v.previous_id for v in rows.values()}
    if len(tails) != 1:
        return []
    current = rows[tails.pop()]
    if current.position.earlier_reply:
        return []
    reverse = []
    while True:
        reverse.append(current.id)
        del rows[current.id]
        if current.previous_id is None:
            return [] if rows else reverse[::-1]
        prior = rows.get(current.previous_id)
        if (
            prior is None
            or prior.timestamp > current.timestamp
            or prior.position.reply > current.position.reply
        ):
            return []
        current = prior


@dataclass(frozen=True, slots=True)
class TurnContext:
    event_ids: tuple[str, ...]  # earliest task to immediate previous turn
    excerpt: str
    document: str
    outcome: str
    archived: bool = False


def _sample(text: str, size: int) -> str:
    text = text.strip()
    if len(text) <= size:
        return text
    n = size // 2
    return text[:n] + "…" + text[-(size - n - 1) :]


def _proposal(answer: str, question: str) -> str:
    """Prefer the referenced numbered option, otherwise the previous conclusion."""
    selected = _OPTION.search(question)
    if selected:
        marker = selected[1].lower().replace("两", "二")
        cn = "一二三四五六七八九"
        if marker in cn:
            marker = str(cn.index(marker) + 1)
        alt = cn[int(marker) - 1] if marker.isdigit() else marker
        match = re.search(
            rf"(?im)^[-*# \t]*(?:方案[ \t]*|第[ \t]*)?[{marker}{alt}](?:[)）.、：: ]|种|项|个|\*)",
            answer,
        )
        if match:
            section = answer[match.start() :].strip()[:144]
            return re.split(
                r"\n[-*# \t]*(?:方案|第)?[一二三四五六七八九1-9a-cA-C][)）.、：: 种项个*]",
                section,
                maxsplit=1,
            )[0]
    return answer.strip()[-144:]


def _context(
    chain: list[dict], current: dict, secrets: list[str], *, archived: bool
) -> TurnContext:
    anchor = masked(chain[0]["dialogue"]["user"], secrets)
    prior = masked(chain[-1]["dialogue"]["assistant"], secrets)
    user = masked(current["dialogue"]["user"], secrets)
    answer = masked(current["dialogue"]["assistant"], secrets)
    prior_label = "同会话前次存档" if archived else "上轮"
    excerpt = f"前文用户：{_sample(anchor, 120)}\n{prior_label}助手：{_proposal(prior, user)}"
    if len(chain) > 1:
        last = masked(chain[-1]["dialogue"]["user"], secrets)
        excerpt += f"\n{prior_label}用户：{_sample(last, 40)}"
    # 4 UTF-8 bytes per code point at worst. Full answers remain independently indexed.
    document = f"{excerpt}\n本轮用户：{_sample(user, 48)}\n本轮助手：{_sample(answer, 130)}"
    return TurnContext(
        tuple(ev["id"] for ev in chain),
        excerpt,
        document.encode()[:1800].decode(errors="ignore"),
        ("后续存档 · " if archived else "")
        + f"用户：{_sample(user, 48)}\n助手：{_sample(answer, 180)}",
        archived,
    )


def link_turns(
    events: list[dict], positions: dict[str, Position], secrets: list[str]
) -> dict[str, TurnContext]:
    """Do not infer chronology from ingestion order, revision links or migration buckets."""
    groups: dict[tuple[str, str, str | None], dict[int, list[dict]]] = defaultdict(
        lambda: defaultdict(list)
    )
    for ev in events:
        pos = positions.get(ev["id"])
        if pos and ev["source_client"] in AGY_SOURCES:
            groups[ev["source_client"], pos.conversation, pos.segment][pos.step].append(ev)

    contexts = {}
    for steps in groups.values():
        chain: list[dict] = []
        for _, versions in sorted(steps.items()):
            ev = versions[0]
            if len(versions) > 1:
                order = reply_order(
                    [ReplyVersion.from_event(e, positions[e["id"]]) for e in versions]
                )
                if not order:
                    chain = []
                    continue
                ev = next(e for e in versions if e["id"] == order[-1])
            pos = positions[ev["id"]]
            if pos.earlier_reply:
                chain = []
                continue
            if chain:
                prev = chain[-1]
                predecessor = positions[prev["id"]]
                if (
                    (predecessor.reply is None) != (pos.reply is None)
                    or (predecessor.reply is not None and predecessor.reply >= pos.step)
                    or (predecessor.reply is None and predecessor.step + 1 >= pos.step)
                    or prev["timestamp_epoch"] > ev["timestamp_epoch"]
                    or (pos.previous is not None and pos.previous != predecessor.step)
                ):
                    chain = []
            if not is_follow_up(ev["dialogue"]["user"]):
                chain = [ev]
            elif chain:
                contexts[ev["id"]] = _context(chain, ev, secrets, archived=pos.reply is None)
                # Preserve the last independent request, even through a string of confirmations.
                chain = [chain[0], *(chain[1:] + [ev])[-3:]]
    return contexts


def dialogue_turns(
    events: list[dict], contexts: dict[str, TurnContext], secrets: list[str], *, until: float
) -> list[dict[str, Any]]:
    """Project direct links only. Keep earlier evidence and the chosen proposal distinct."""
    needed = set(contexts) | {ctx.event_ids[-1] for ctx in contexts.values()}
    rows = {ev["id"]: ev for ev in events if ev["id"] in needed and ev["timestamp_epoch"] <= until}
    turns: dict[str, dict[str, Any]] = {}

    def add(ev: dict) -> dict:
        key = ev["id"]
        if key not in turns:
            dlg = ev["dialogue"]
            turns[key] = {
                "id": key,
                "created_at": ev["timestamp_epoch"],
                "source": ev["source_client"],
                "user": _sample(masked(dlg["user"], secrets), 140),
                "assistant": _sample(masked(dlg["assistant"], secrets), 180),
            }
        return turns[key]

    for key, ctx in contexts.items():
        # event_ids can contain the original task plus several intermediate confirmations.
        # Only the last one is a direct predecessor. This also recovers long chains.
        prior = rows.get(ctx.event_ids[-1])
        current = rows.get(key)
        if prior is None or current is None:
            continue
        add(prior)
        turn = add(current)
        turn.update(
            previous_id=prior["id"],
            archived=ctx.archived,
            proposal=_proposal(masked(prior["dialogue"]["assistant"], secrets), turn["user"]),
        )
    return list(turns.values())
