"""Private conversation identity, ordering and contiguous runs shared by all readers."""

from __future__ import annotations

import sqlite3
from collections import Counter, defaultdict
from collections.abc import Callable, Iterator
from contextlib import closing
from dataclasses import dataclass, replace

from ..agy_context import LEGACY_CONVERSATIONS, Position, ReplyVersion, reply_order
from ..auth import ApiError
from ..passages import AGY_SOURCES
from .agy_index import _stored_position
from .owner_store import OwnerStore

# Bound positions supply steps. Explicit reply references live in the original
# encrypted event, even when a later import has also verified its position.
TURN_QUERY = (
    "SELECT e.id,e.source_client,e.conversation_id,e.timestamp_utc,e.seq,e.archive_state,"
    "e.verbatim_sha256,a.position_blob,"
    "e.payload_blob AS native_blob "
    "FROM events e LEFT JOIN agy_origins a ON a.event_id=e.id "
)


@dataclass(frozen=True, slots=True)
class Turn:
    id: str
    source: str
    conversation: str
    timestamp: float
    seq: int
    position: Position | None
    has_hints: bool
    version: ReplyVersion | None = None

    @property
    def key(self) -> tuple[str, str] | None:
        if not self.source.strip() or not self.conversation.strip():
            return None
        if self.conversation.strip() in LEGACY_CONVERSATIONS:
            return None
        return self.source, self.conversation

    @property
    def archive_only(self) -> bool:
        """A source key establishes the order of saved inputs, not consecutive replies."""
        return self.position is not None and self.position.reply is None

    @classmethod
    def resolve(cls, owner: OwnerStore, ev: dict, blob: bytes | None) -> Turn:
        source = ev["source_client"]
        position = _stored_position(owner, ev, blob) if source in AGY_SOURCES else None
        return cls(
            ev["id"],
            source,
            position.conversation if position else ev["conversation_id"],
            ev["timestamp_epoch"],
            ev["seq"],
            position,
            bool(
                position
                or blob is not None
                or any(
                    key in ev["metadata"]
                    for key in (
                        "user_step",
                        "assistant_step",
                        "previous_user_step",
                        "earlier_reply",
                        "previous_event_id",
                        "archive_only",
                    )
                )
            ),
            ReplyVersion.from_event(ev, position) if position else None,
        )

    @classmethod
    def from_row(
        cls, owner: OwnerStore, row: sqlite3.Row, *, for_key: tuple[str, str] | None = None
    ) -> Turn:
        data = {}
        if row["source_client"] in AGY_SOURCES and row["position_blob"] is None:
            data = owner.vault.open(f"owner:event:{row['id']}", row["native_blob"])
        event = {
            "id": row["id"],
            "source_client": row["source_client"],
            "conversation_id": row["conversation_id"],
            "timestamp_epoch": float(row["timestamp_utc"]),
            "seq": row["seq"],
            "metadata": data.get("metadata") or {},
            "dialogue": data.get("dialogue"),
            "verbatim_sha256": row["verbatim_sha256"],
        }
        turn = cls.resolve(owner, event, row["position_blob"])
        if (
            row["position_blob"] is not None
            and turn.position
            and turn.position.reply is not None
            and (for_key is None or turn.key == for_key)
            and "native_blob" in row.keys()
        ):
            data = owner.vault.open(f"owner:event:{turn.id}", row["native_blob"])
            version = ReplyVersion.from_event(
                {**data, "id": turn.id, "timestamp_epoch": turn.timestamp}, turn.position
            )
            return replace(turn, version=version)
        return turn

    def follows(self, prior: Turn) -> bool:
        """An explicit break, revision or ambiguous reply must not supply context."""
        a, b = prior.position, self.position
        return bool(
            self.key
            and self.key == prior.key
            and a
            and b
            and a.segment == b.segment
            and not a.earlier_reply
            and not b.earlier_reply
            and self.timestamp >= prior.timestamp
            and (a.reply is None) == (b.reply is None)
            and (a.reply if a.reply is not None else a.step + 1) < b.step
            and (b.previous is None or b.previous == a.step)
        )


def ordered_turns(turns: list[Turn]) -> tuple[list[Turn], bool]:
    """Use steps only if they define an unambiguous ordering for this session."""
    steps = {t.position.step for t in turns if t.position and not t.position.earlier_reply}
    if len(steps) == len(turns) and len({t.position.segment for t in turns}) <= 1:
        return sorted(turns, key=lambda t: t.position.step), True
    return sorted(turns, key=lambda t: (t.timestamp, t.seq)), False


@dataclass(frozen=True, slots=True)
class Conversation:
    id: str
    turns: list[Turn]
    by_step: bool
    # linked[i] means the immediately preceding turn can provide context for turn i.
    linked: list[bool]
    # Earlier replies stay addressable as evidence, but do not consume a turn.
    earlier: dict[str, tuple[Turn, ...]]

    @classmethod
    def build(
        cls, owner: OwnerStore, turns: list[Turn], *, group_replies: bool = True
    ) -> Conversation:
        key = turns[0].key
        if key is None or any(t.key != key for t in turns):
            raise ValueError("mixed_or_unknown_conversation")
        streams = defaultdict(list)
        for t in turns:
            streams[t.position.segment if t.position else None].append(t)
        if len(streams) > 1:
            # A backup is part of the same conversation, but it can overlap a
            # resumed branch. Interleaving the steps would invent predecessors.
            parts = [
                cls.build(owner, group, group_replies=group_replies) for group in streams.values()
            ]
            parts.sort(key=lambda p: (p.turns[0].timestamp, p.turns[0].seq))
            return cls(
                parts[0].id,
                [t for part in parts for t in part.turns],
                all(part.by_step for part in parts),
                [link for part in parts for link in part.linked],
                {eid: old for part in parts for eid, old in part.earlier.items()},
            )
        earlier: dict[str, tuple[Turn, ...]] = {}
        if group_replies:
            versions = defaultdict(list)
            for t in turns:
                if t.position:
                    versions[t.position.step].append(t)
            hidden = set()
            for group in versions.values():
                if len(group) < 2:
                    continue
                order = reply_order([t.version for t in group])
                if order:
                    by_id = {t.id: t for t in group}
                    earlier[order[-1]] = tuple(by_id[eid] for eid in order[:-1])
                    hidden.update(order[:-1])
            if hidden:
                turns = [t for t in turns if t.id not in hidden]
        # A fork, missing reference or unrelated repeat stays a local break.
        steps = Counter(t.position.step for t in turns if t.position)
        by_step = sum(steps.values()) == len(turns)
        if by_step:
            ordered = sorted(turns, key=lambda t: (t.position.step, t.timestamp, t.seq))
        else:
            ordered = sorted(turns, key=lambda t: (t.timestamp, t.seq))
        times = Counter(t.timestamp for t in turns)
        linked = [False]
        for a, b in zip(ordered, ordered[1:], strict=False):
            # seq resolves display ties only. No inferred predecessor enters or
            # leaves a repeated step, ambiguous time, or an earlier reply.
            linked.append(
                steps[a.position.step] == steps[b.position.step] == 1 and b.follows(a)
                if by_step
                else (
                    not a.has_hints
                    and not b.has_hints
                    and times[a.timestamp] == times[b.timestamp] == 1
                    and a.timestamp < b.timestamp
                )
            )
        return cls(
            owner.vault.digest("owner:episode-thread:v1", *key)[:24],
            ordered,
            by_step,
            linked,
            earlier,
        )

    def members(self, index: int) -> tuple[Turn, ...]:
        turn = self.turns[index]
        return (*self.earlier.get(turn.id, ()), turn)

    def index_of(self, event_id: str) -> int | None:
        return next(
            (i for i in range(len(self.turns)) if any(t.id == event_id for t in self.members(i))),
            None,
        )

    def window(
        self, index: int, eligible: Callable[[Turn], bool], radius: int = 2
    ) -> tuple[list[str], list[str]]:
        """Walk the unfiltered chain, stopping at the first excluded neighbor."""
        before, after = [], []
        for direction, found in ((-1, before), (1, after)):
            i = index
            for _ in range(radius):
                j = i + direction
                if j < 0 or j >= len(self.turns) or not self.linked[max(i, j)]:
                    break
                eid = self.turns[j].id
                if not eligible(self.turns[j]):
                    break
                found.append(eid)
                i = j
        return before[::-1], after


def session_rows(
    owner: OwnerStore, db: sqlite3.Connection, anchor: Turn
) -> Iterator[tuple[Turn, str]]:
    """Load positions for one conversation, including authenticated migration bindings."""
    if not anchor.key:
        return
    rows = db.execute(
        TURN_QUERY + "WHERE e.source_client=? AND (e.conversation_id=? OR "
        "(a.position_blob IS NOT NULL AND e.conversation_id IN (?,?)))",
        (*anchor.key, *sorted(LEGACY_CONVERSATIONS)),
    )
    for row in rows:
        turn = Turn.from_row(owner, row, for_key=anchor.key)
        if turn.key == anchor.key:
            yield turn, row["archive_state"]


def read_conversation(owner: OwnerStore, event_id: str) -> tuple[Conversation, list[dict]] | None:
    """A complete review by explicit owner request. Never guess a missing identifier."""
    owner.initialize()
    with closing(owner._connect(readonly=True)) as db:
        db.execute("BEGIN")
        row = db.execute(TURN_QUERY + "WHERE e.id=?", (event_id,)).fetchone()
        if not row:
            return None
        anchor = Turn.from_row(owner, row)
        if not anchor.key:
            return None
        conversation = Conversation.build(owner, [t for t, _ in session_rows(owner, db, anchor)])
        events = [
            owner._decode_event_row(
                db,
                db.execute("SELECT * FROM events WHERE id=?", (t.id,)).fetchone(),
                include_amendments=False,
            )
            for t in conversation.turns
        ]
        return conversation, events


def read_turn_window(
    owner: OwnerStore,
    event_id: str,
    *,
    before: int = 2,
    after: int = 2,
    time_start: float | None = None,
    time_end: float | None = None,
) -> dict:
    """Return original turns in both directions, with cursors that cannot jump a gap."""
    if not all(type(n) is int and 0 <= n <= 10 for n in (before, after)):
        raise ApiError(422, "invalid_window", "before and after must be integers between 0 and 10.")

    def eligible(t: Turn) -> bool:
        return (time_start is None or t.timestamp >= time_start) and (
            time_end is None or t.timestamp <= time_end
        )

    owner.initialize()
    with closing(owner._connect(readonly=True)) as db:
        db.execute("BEGIN")
        row = db.execute(TURN_QUERY + "WHERE e.id=?", (event_id,)).fetchone()
        if not row or not eligible(anchor := Turn.from_row(owner, row)):
            raise ApiError(404, "event_not_found", "No matching turn in this time range.")
        key, order = None, "unassigned"
        prev, following = [], []
        replies = {}
        if anchor.key:
            chain = Conversation.build(owner, [t for t, _ in session_rows(owner, db, anchor)])
            pos = chain.index_of(event_id)
            if pos is not None and eligible(chain.turns[pos]):
                prev, following = chain.window(pos, eligible, max(before, after) + 1)
                current = chain.turns[pos]
                old = [t.id for t in chain.earlier.get(current.id, ()) if eligible(t)]
                if old:
                    replies = {"latest_reply_id": current.id, "earlier_reply_ids": old}
            key, order = chain.id, "steps" if chain.by_step else "time"
        earlier = prev[-before:] if before else []
        ids = [*earlier, event_id, *following[:after]]
        return {
            "conversation_key": key,
            "order": order,
            **({"archive_only": True} if anchor.archive_only else {}),
            **replies,
            "anchor_index": len(earlier),
            "previous_event_id": prev[-before - 1] if len(prev) > before else None,
            "next_event_id": following[after] if len(following) > after else None,
            "items": [
                owner._decode_event_row(
                    db, db.execute("SELECT * FROM events WHERE id=?", (eid,)).fetchone()
                )
                for eid in ids
            ],
        }
