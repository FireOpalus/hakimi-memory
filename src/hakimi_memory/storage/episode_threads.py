"""Session identities shared by the Zone 2 archive planner and read-only star map."""

from __future__ import annotations

import sqlite3
from collections import defaultdict
from itertools import groupby
from typing import Any

from ..config import source_badge_for
from .conversations import TURN_QUERY, Conversation, Turn, ordered_turns
from .owner_store import OwnerStore


class EpisodeThreads:
    """Project evidence onto session paths, never onto a clique of mixed summaries."""

    def __init__(
        self, db: sqlite3.Connection, owner: OwnerStore, until: float, *, episodes: bool = True
    ) -> None:
        self.owner = owner
        self.until = until
        # One event in two imported summaries cannot establish a transition by itself.
        self.episodes = {}
        if episodes:
            self.episodes = dict(
                db.execute(
                    "SELECT event_id, MIN(episode_id) FROM episode_evidence "
                    "GROUP BY event_id HAVING COUNT(*)=1"
                )
            )
        self.origins = dict(db.execute("SELECT event_id, position_blob FROM agy_origins"))
        self.groups: dict[tuple[str, str], list[Turn]] = defaultdict(list)

    def add(self, event: dict) -> None:
        if event["timestamp_epoch"] > self.until:
            return
        turn = Turn.resolve(self.owner, event, self.origins.get(event["id"]))
        if turn.key:
            self.groups[turn.key].append(turn)

    def complete_window(self, db: sqlite3.Connection, nodes: dict) -> None:
        for row in db.execute(TURN_QUERY + "WHERE e.timestamp_utc<=?", (self.until,)):
            if f"event:{row['id']}" not in nodes:
                turn = Turn.from_row(self.owner, row)
                if turn.key:
                    self.groups[turn.key].append(turn)

    def conversations(self, nodes: dict) -> list[dict]:
        """Return only visible members. A missing middle is a break, never a new link."""
        result = []
        for key, turns in self.groups.items():
            convo = Conversation.build(self.owner, turns)
            members = []
            visible_prior = False
            for i, turn in enumerate(convo.turns):
                visible = [t for t in convo.members(i) if f"event:{t.id}" in nodes]
                if not visible:
                    visible_prior = False
                    continue
                current = visible[-1]
                complete = current.id == turn.id
                member = {
                    "id": current.id,
                    "created_at": current.timestamp,
                    "linked": complete and visible_prior and convo.linked[i],
                    **({"step": current.position.step} if convo.by_step else {}),
                }
                if not complete:
                    member["partial"] = True
                if current.archive_only:
                    member["archive_only"] = True
                if i and visible_prior:
                    prev = convo.turns[i - 1].position
                    if (prev and prev.segment) != (turn.position and turn.position.segment):
                        member["segment_start"] = True
                if len(visible) > 1:
                    member["earlier_replies"] = [
                        {"id": t.id, "created_at": t.timestamp, "reply_step": t.position.reply}
                        for t in visible[:-1]
                    ]
                members.append(member)
                visible_prior = complete
            if members:
                result.append(
                    {
                        "id": convo.id,
                        "source_badge": source_badge_for(key[0]),
                        "order": "steps" if convo.by_step else "time",
                        "turns": members,
                    }
                )
        return result

    def project(self, visible: set[str]) -> tuple[list[dict], list[dict]]:
        threads = []
        links: dict[tuple[str, str, bool], dict[str, float]] = defaultdict(dict)
        for key, turns in self.groups.items():
            # Legacy paths describe summaries only. New raw-only turns never
            # acquire artificial episode membership.
            ordered, by_step = ordered_turns([t for t in turns if t.id in self.episodes])
            runs = [
                (episode, list(group))
                for episode, group in groupby(ordered, key=lambda t: self.episodes[t.id])
            ]
            # A → B → A cannot establish a single order of A and B.
            reliable = by_step and len({eid for eid, _ in runs}) == len(runs)
            thread_id = self.owner.vault.digest("owner:episode-thread:v1", *key)[:24]
            segments: list[dict[str, Any]] = []
            for i, (episode, group) in enumerate(runs):
                if episode not in visible:
                    continue
                relation = None
                if i > 0:
                    prior, previous = runs[i - 1]
                    if prior not in visible:
                        relation = "outside"
                    else:
                        strong = reliable and group[0].follows(previous[-1])
                        relation = "ordered" if strong else "shared"
                        a, b = (prior, episode) if strong else sorted((prior, episode))
                        since = max(previous[-1].timestamp, group[0].timestamp)
                        times = links[a, b, strong]
                        times[thread_id] = min(since, times.get(thread_id, since))
                segments.append(
                    {
                        "episode_id": episode,
                        "relation": relation,
                        "turns": [
                            {
                                "id": t.id,
                                "created_at": t.timestamp,
                                **({"step": t.position.step} if by_step else {}),
                            }
                            for t in group
                        ],
                    }
                )
            if segments:
                threads.append(
                    {
                        "id": thread_id,
                        "source_badge": source_badge_for(key[0]),
                        "order": "steps" if by_step else "time",
                        "segments": segments,
                    }
                )
        edges = [
            {
                "src": f"episode:{a}",
                "dst": f"episode:{b}",
                "kind": "episode_thread",
                "relation": "会话顺序" if strong else "同一会话",
                "weight": 0.82 if strong else 0.45,
                "directed": strong,
                "meta": {"threads": times},
            }
            for (a, b, strong), times in links.items()
        ]
        return threads, edges
