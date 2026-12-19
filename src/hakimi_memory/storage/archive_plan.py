"""Choose one session segment from a single snapshot of the private event store."""

from __future__ import annotations

import sqlite3
from collections import defaultdict
from contextlib import closing
from dataclasses import dataclass
from typing import Any

from ..agy_context import LEGACY_CONVERSATIONS
from ..passages import AGY_SOURCES
from .conversations import TURN_QUERY, Conversation, Turn, session_rows
from .owner_events import _bump_cursor
from .owner_store import OwnerStore


@dataclass(frozen=True, slots=True)
class ArchivePlan:
    total: int
    events: list[dict[str, Any]]
    grouping: str = "unassigned"
    previous_episode: str | None = None
    previous_turns: tuple[dict, ...] = ()
    # Superseded replies are consumed atomically without prompting the model
    # a second time or changing the original evidence and its citations.
    earlier_reply_ids: tuple[str, ...] = ()


def _active_turn_ids(owner: OwnerStore, db: sqlite3.Connection) -> list[str]:
    """Count and reserve logical turns, even when AGY wrote many replies at once."""
    active = {}
    groups = defaultdict(list)
    for row in db.execute(
        TURN_QUERY + "WHERE e.archive_state='active' ORDER BY e.timestamp_utc,e.seq"
    ):
        t = Turn.from_row(owner, row)
        active[t.id] = t
        if t.key and t.position:
            groups[t.key].append(t)
    old = set()
    for group in groups.values():
        if not any(t.version and t.version.previous_id for t in group):
            continue
        if any(
            t.version and t.version.previous_id and t.version.previous_id not in active
            for t in group
        ):
            # A revised answer can refer to a version already processed by a prior pass.
            group = [t for t, _ in session_rows(owner, db, group[0])]
        conversation = Conversation.build(owner, group)
        old.update(t.id for versions in conversation.earlier.values() for t in versions)
    return [eid for eid in active if eid not in old]


def _delayed_replies(
    owner: OwnerStore, db: sqlite3.Connection, total: int, size: int
) -> ArchivePlan | None:
    """Retire earlier versions whose verified successor was already consumed.

    Such versions are invisible to the logical turn threshold. Restrict checks
    to active AGY sessions with an archived event at or after the candidate.
    Recheck the complete revision path, including migrated positions, before
    proposing a metadata-only batch. commit_raw_batch checks it again.
    """
    seen = set()
    rows = db.execute(
        TURN_QUERY + "WHERE e.archive_state='active' AND e.source_client IN (?,?) "
        "AND EXISTS (SELECT 1 FROM events d WHERE d.source_client=e.source_client "
        "AND d.archive_state='archived' AND d.timestamp_utc >= e.timestamp_utc "
        "AND (d.conversation_id=e.conversation_id OR a.position_blob IS NOT NULL "
        "OR d.conversation_id IN (?,?))) ORDER BY e.timestamp_utc,e.seq",
        (*AGY_SOURCES, *sorted(LEGACY_CONVERSATIONS)),
    )
    for row in rows:
        turn = Turn.from_row(owner, row)
        if not turn.key or not turn.version or turn.key in seen:
            continue
        seen.add(turn.key)
        members = list(session_rows(owner, db, turn))
        states = {t.id: state for t, state in members}
        chain = Conversation.build(owner, [t for t, _ in members])
        old = tuple(
            t.id
            for eid, group in chain.earlier.items()
            if states[eid] == "archived"
            for t in group
            if states[t.id] == "active"
        )
        if old:
            return ArchivePlan(
                total, [], "steps" if chain.by_step else "time", earlier_reply_ids=old[:size]
            )
    return None


def plan_archive(
    owner: OwnerStore, *, threshold: int, size: int, force: bool, raw: bool = False
) -> ArchivePlan:
    """Keep the recent tail active. Never fill a short session with unrelated turns."""
    owner.initialize()
    with closing(owner._connect(readonly=True)) as db:
        db.execute("BEGIN")
        total = db.execute("SELECT COUNT(*) FROM events WHERE archive_state='active'").fetchone()[0]
        if raw and total and (delayed := _delayed_replies(owner, db, total, size)):
            return delayed
        if not total or (not force and total < threshold):
            return ArchivePlan(total, [])

        reserve = 0 if force else max(0, threshold - size)
        query = (
            "SELECT e.*,a.position_blob FROM events e LEFT JOIN agy_origins a ON a.event_id=e.id "
        )
        protected = set()
        if raw and not force:
            active = _active_turn_ids(owner, db)
            if len(active) < threshold or not active:
                return ArchivePlan(total, [])
            if reserve:
                protected.update(active[-reserve:])
            head = db.execute(query + "WHERE e.id=?", (active[0],)).fetchone()
        else:
            if reserve:
                protected.update(
                    r[0]
                    for r in db.execute(
                        "SELECT id FROM events WHERE archive_state='active' "
                        "ORDER BY timestamp_utc DESC,seq DESC LIMIT ?",
                        (reserve,),
                    )
                )
            oldest = db.execute(
                query + "WHERE e.archive_state='active' ORDER BY e.timestamp_utc,e.seq LIMIT ?",
                (size,),
            )
            head = next(oldest)
        first = owner._decode_event_row(db, head, include_amendments=False)
        anchor = Turn.resolve(owner, first, head["position_blob"])
        if not anchor.key:
            # Unidentified clients historically submitted adjacent blank-ID batches.
            # Preserve that fallback without ever giving them a synthetic session ID.
            batch = [first]
            if not raw and not anchor.conversation.strip():
                for r in oldest:
                    if r["id"] in protected:
                        break
                    if (
                        r["source_client"] != anchor.source
                        or r["conversation_id"].strip()
                        or r["position_blob"]
                    ):
                        break
                    batch.append(owner._decode_event_row(db, r, include_amendments=False))
            return ArchivePlan(total, batch)

        states = {}
        turns = []
        for turn, state in session_rows(owner, db, anchor):
            states[turn.id] = state
            turns.append(turn)

        def load(turn: Turn) -> dict:
            if turn.id == anchor.id:
                return first
            row = db.execute("SELECT * FROM events WHERE id=?", (turn.id,)).fetchone()
            return owner._decode_event_row(db, row, include_amendments=False)

        chain = Conversation.build(owner, turns, group_replies=raw)
        ordered, by_step = chain.turns, chain.by_step

        def eligible(turn: Turn) -> bool:
            return states[turn.id] == "active" and turn.id not in protected

        start = next((i for i, t in enumerate(ordered) if eligible(t)), None)
        grouping = "steps" if by_step else "time"
        if start is None:
            return ArchivePlan(total, [], grouping)
        batch = []
        for i, turn in enumerate(ordered[start : start + size], start):
            if not eligible(turn) or (raw and i > start and not chain.linked[i]):
                break
            batch.append(load(turn))

        prior_episode = None
        context = []
        for i in range(start - 1, max(-1, start - 3), -1):
            prior = ordered[i]
            if not chain.linked[i + 1]:
                break
            if states[prior.id] != "archived":
                break
            if raw:
                context.append(load(prior))
                continue
            ids = db.execute(
                "SELECT episode_id FROM episode_evidence WHERE event_id=?", (prior.id,)
            ).fetchall()
            if len(ids) != 1 or (prior_episode and prior_episode != ids[0][0]):
                break
            prior_episode = ids[0][0]
            context.append(load(prior))
        old = tuple(t.id for ev in batch for t in chain.earlier.get(ev["id"], ()) if eligible(t))
        return ArchivePlan(total, batch, grouping, prior_episode, tuple(reversed(context)), old)


def commit_raw_batch(
    owner: OwnerStore,
    plan: ArchivePlan,
    batch_id: str,
    proposals: list[dict],
    *,
    conversation_title: str | None = None,
) -> list[str] | None:
    """Publish raw facts, entity edges and the queue transition in one commit.

    Model and embedding work is complete. A restart can only see all or none of this
    batch, including heat and supersession changes. No new schema or plaintext queue.
    """
    ids = [e["id"] for e in plan.events]
    consumed = ids + list(plan.earlier_reply_ids)
    if (
        not consumed
        or len(consumed) != len(set(consumed))
        or not batch_id.startswith("raw_")
        or (plan.earlier_reply_ids and plan.grouping == "unassigned")
    ):
        raise ValueError("invalid_raw_batch")
    with owner._lock, closing(owner._connect()) as db, db:
        db.execute("BEGIN IMMEDIATE")
        for eid in consumed:
            row = db.execute("SELECT archive_state FROM events WHERE id=?", (eid,)).fetchone()
            if not row or row[0] != "active":
                return None
        # A delayed import might have filled a gap while the model was running.
        # Reject that context, but allow normal appends elsewhere and at the tail.
        anchor = Turn.from_row(
            owner, db.execute(TURN_QUERY + "WHERE e.id=?", (consumed[0],)).fetchone()
        )
        convo: Conversation | None = None
        if plan.grouping == "unassigned":
            if anchor.key or len(consumed) != 1:
                return None
        else:
            if not anchor.key:
                return None
            members = list(session_rows(owner, db, anchor))
            states = {t.id: state for t, state in members}
            convo = Conversation.build(owner, [t for t, _ in members])
            hidden = {
                t.id
                for eid, group in convo.earlier.items()
                if eid in ids or (not ids and states[eid] == "archived")
                for t in group
            }
            if not hidden.issuperset(plan.earlier_reply_ids):
                return None
            i = convo.index_of(anchor.id)
            if i is None:
                return None
            if ids:
                before, _ = convo.window(i, lambda t: states[t.id] == "archived")
                if before != [e["id"] for e in plan.previous_turns]:
                    return None
            start = i - len(plan.previous_turns)
            end = i + len(ids)
            expected = [e["id"] for e in plan.previous_turns] + ids
            if (
                start < 0
                or [t.id for t in convo.turns[start:end]] != expected
                or not all(convo.linked[start + 1 : end])
            ):
                return None
        allowed = set(ids) | {e["id"] for e in plan.previous_turns}
        result = []
        for proposal in proposals:
            evidence = set(proposal["evidence_event_ids"])
            if not (evidence <= allowed and evidence.intersection(ids)):
                raise ValueError("invalid_raw_batch_evidence")
            result.append(owner.record_fact(**proposal, _transaction=db)["id"])
        db.executemany(
            "UPDATE events SET archive_state='archived', batch_id=? WHERE id=?",
            ((batch_id if eid in ids else "reply_" + batch_id[4:], eid) for eid in consumed),
        )
        if convo is not None and conversation_title:
            owner.set_conversation_title(
                convo.id,
                conversation_title,
                source="llm",
                overwrite=False,
                _transaction=db,
            )
        _bump_cursor(db)
    owner._on_mutation("events", batch_id)
    return result


def plan_long_summary(owner: OwnerStore, size: int) -> ArchivePlan | None:
    """Only summarize disjoint runs of newly processed turns. Keep old archives intact."""
    if size <= 0:
        return None
    owner.initialize()
    with closing(owner._connect(readonly=True)) as db:
        db.execute("BEGIN")
        # Resolve only lightweight metadata here, not the payload of every unsummarized
        # short conversation on every worker poll. An imported origin is authenticated
        # against its event before it can contribute to any session.
        candidates: dict[tuple[str, str], list[str]] = {}
        rows = db.execute(
            "SELECT e.id,e.source_client,e.conversation_id,e.verbatim_sha256,"
            "e.timestamp_utc,e.seq,a.position_blob FROM events e "
            "LEFT JOIN agy_origins a ON a.event_id=e.id WHERE e.archive_state='archived' "
            "AND e.batch_id GLOB 'raw_*' AND NOT EXISTS "
            "(SELECT 1 FROM episode_evidence x WHERE x.event_id=e.id) "
            "ORDER BY e.timestamp_utc,e.seq"
        )
        for row in rows:
            source, cid = row["source_client"], row["conversation_id"]
            if row["position_blob"] is not None:
                key = Turn.from_row(owner, row).key
            elif source.strip() and cid.strip() and cid.strip() not in LEGACY_CONVERSATIONS:
                key = (source, cid)
            else:
                continue
            if key:
                candidates.setdefault(key, []).append(row["id"])
        for group in candidates.values():
            if len(group) < size:
                continue
            pending = set(group)
            row = db.execute(TURN_QUERY + "WHERE e.id=?", (group[0],)).fetchone()
            anchor = Turn.from_row(owner, row)
            chain = Conversation.build(owner, [t for t, _ in session_rows(owner, db, anchor)])
            run = []
            for i, t in enumerate(chain.turns):
                if not chain.linked[i] or t.id not in pending:
                    run.clear()
                if t.id in pending:
                    run.append(t)
                if len(run) == size:
                    events = [
                        owner._decode_event_row(
                            db,
                            db.execute("SELECT * FROM events WHERE id=?", (m.id,)).fetchone(),
                            include_amendments=False,
                        )
                        for m in run
                    ]
                    return ArchivePlan(len(pending), events, "steps" if chain.by_step else "time")
    return None
