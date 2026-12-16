"""Bounded, credential-masked inputs for direct extraction and optional reviews."""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass

from ..agy_context import _sample, masked
from ..auth import redact_secrets

# Bound individual calls, not the number or total length of turns in a conversation.
PART_CHARS = 32_000


@dataclass(frozen=True, slots=True)
class DialoguePart:
    events: list[dict]
    previous: list[dict]
    ids: dict[str, str]  # request-local aliases -> immutable event IDs

    def resolve(self, refs: list) -> list[str]:
        if (
            not isinstance(refs, list)
            or not refs
            or not all(isinstance(x, str) and x in self.ids for x in refs)
        ):
            raise ValueError("unknown_raw_evidence")
        if not any(event["id"] in refs for event in self.events):
            raise ValueError("context_only_evidence")
        return list(dict.fromkeys(self.ids[x] for x in refs))


def dialogue_parts(
    events: list[dict],
    secrets: list[str],
    *,
    previous: tuple[dict, ...] = (),
    max_chars: int = PART_CHARS,
    max_turns: int = 20,
) -> Iterator[DialoguePart]:
    """Preserve every character after masking. Never split an unmasked secret."""

    def safe(ev: dict) -> dict:
        return {
            role: redact_secrets(masked(str(ev["dialogue"].get(role) or ""), secrets), secrets)
            for role in ("user", "assistant")
        }

    def excerpt(eid: str, pair: dict) -> dict:
        return {
            "id": eid,
            "user": _sample(pair["user"], 240),
            "assistant": _sample(pair["assistant"], 480),
        }

    history = [excerpt(e["id"], safe(e)) for e in previous[-2:]]
    buffer: list[dict] = []
    context: list[dict] = []
    size = 0

    def part() -> DialoguePart:
        names = {e["id"]: f"T{i}" for i, e in enumerate(context + buffer, 1)}

        def name(e: dict) -> dict:
            return {**e, "id": names[e["id"]]}

        return DialoguePart(
            [name(e) for e in buffer],
            [name(e) for e in context],
            {alias: eid for eid, alias in names.items()},
        )

    for event in events:
        pair = safe(event)
        u, a = pair["user"], pair["assistant"]
        length = len(u) + len(a)
        n = max(1, (length + max_chars - 1) // max_chars)
        for j in range(n):
            start = j * max_chars
            end = start + max_chars
            row = {
                "id": event["id"],
                "timestamp": event["timestamp_utc"],
                "user": u[start:end],
                "assistant": a[max(0, start - len(u)) : max(0, end - len(u))],
                **({"part": j + 1, "parts": n} if n > 1 else {}),
            }
            if buffer and (size + length > max_chars or len(buffer) >= max_turns or n > 1):
                yield part()
                size, buffer = 0, []
            if not buffer:
                context = history[-2:]
            buffer.append(row)
            size += len(row["user"]) + len(row["assistant"])
        history = [*history[-1:], excerpt(event["id"], pair)]
    if buffer:
        yield part()
