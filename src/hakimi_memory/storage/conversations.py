"""Private conversation identity, ordering and contiguous runs shared by all readers."""

from __future__ import annotations

import sqlite3
from collections import Counter
from collections.abc import Callable, Iterator
from contextlib import closing
from dataclasses import dataclass

from ..agy_context import LEGACY_CONVERSATIONS, Position
from ..auth import ApiError
from ..passages import AGY_SOURCES
from .agy_index import _stored_position
from .owner_store import OwnerStore

# Native AGY step data lives in the encrypted event. A bound origin is sufficient
# to resolve an imported turn, even if its original dialogue is very large.
TURN_QUERY = (
    "SELECT e.id,e.source_client,e.conversation_id,e.timestamp_utc,e.seq,e.archive_state,"
    "e.verbatim_sha256,a.position_blob,"
    "CASE WHEN a.position_blob IS NULL THEN e.payload_blob END AS native_blob "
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

    @property
    def key(self) -> tuple[str, str] | None:
        if not self.source.strip() or not self.conversation.strip():
            return None
        if self.conversation.strip() in LEGACY_CONVERSATIONS:
            return None
        return self.source, self.conversation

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
        )

    @classmethod
    def from_row(cls, owner: OwnerStore, row: sqlite3.Row) -> Turn:
        metadata = {}
        if row["source_client"] in AGY_SOURCES and row["position_blob"] is None:
            data = owner.vault.open(f"owner:event:{row['id']}", row["native_blob"])
            metadata = data.get("metadata") or {}
        return cls.resolve(
            owner,
            {
                "id": row["id"],
                "source_client": row["source_client"],
                "conversation_id": row["conversation_id"],
                "timestamp_epoch": float(row["timestamp_utc"]),
                "seq": row["seq"],
                "metadata": metadata,
                "verbatim_sha256": row["verbatim_sha256"],
            },
            row["position_blob"],
        )

    def follows(self, prior: Turn) -> bool:
        """An explicit break, revision or ambiguous reply must not supply context."""
        a, b = prior.position, self.position
        return bool(
            self.key
            and self.key == prior.key
            and a
            and b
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
    if len(steps) == len(turns):
        return sorted(turns, key=lambda t: t.position.step), True
    return sorted(turns, key=lambda t: (t.timestamp, t.seq)), False


@dataclass(frozen=True, slots=True)
class Conversation:
    id: str
    turns: list[Turn]
    by_step: bool
    # linked[i] means the immediately preceding turn can provide context for turn i.
    linked: list[bool]

    @classmethod
    def build(cls, owner: OwnerStore, turns: list[Turn]) -> Conversation:
        key = turns[0].key
        if key is None or any(t.key != key for t in turns):
            raise ValueError("mixed_or_unknown_conversation")
        # Keep unambiguous runs on both sides of a revision. One old reply in a
        # long conversation must not turn every unrelated step into a gap.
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
            owner.vault.digest("owner:episode-thread:v1", *key)[:24], ordered, by_step, linked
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
        turn = Turn.from_row(owner, row)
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
        if anchor.key:
            chain = Conversation.build(owner, [t for t, _ in session_rows(owner, db, anchor)])
            pos = next(i for i, t in enumerate(chain.turns) if t.id == event_id)
            prev, following = chain.window(pos, eligible, max(before, after) + 1)
            key, order = chain.id, "steps" if chain.by_step else "time"
        earlier = prev[-before:] if before else []
        ids = [*earlier, event_id, *following[:after]]
        return {
            "conversation_key": key,
            "order": order,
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
