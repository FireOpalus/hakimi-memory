"""Opt-in AGY event passages. Inputs, offsets and vectors live only in memory."""

from __future__ import annotations

import re
from bisect import bisect_left, bisect_right
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass
from typing import Any

import numpy as np

from .storage.owner_events import _format_verbatim
from .vault import semantic_blob_to_numpy, weighted_lexical_overlap_norm

AGY_SOURCES = ("antigravity_mac", "antigravity_cloud")
# A conservative UTF-8 budget, not a tokenizer. The provider must also reject truncation.
PASSAGE_BYTES = 1800
_BREAKS = (
    re.compile(r"\n\n|\n(?=#{1,6} |\x60\x60\x60|~~~)"),
    re.compile(r"\n|[。！？!?]|\.(?=\s)"),
    re.compile(r"\s|[，,；;]"),
)


@dataclass(frozen=True, slots=True)
class Span:
    start: int
    end: int

    def extract(self, body: str) -> str:
        return body[self.start : self.end]


def event_body(event: dict[str, Any]) -> str:
    """Keep both sources when a historical transcript differs from the structured turn."""
    dialogue = event["dialogue"]
    user = str(dialogue.get("user") or "")
    assistant = str(dialogue.get("assistant") or "")
    canonical = _format_verbatim(user, assistant)
    raw = str(event.get("verbatim") or "")
    if raw and raw != canonical:
        return canonical + "\n\n" + raw
    return canonical


def split_passages(body: str, *, byte_limit: int = PASSAGE_BYTES) -> list[Span]:
    """Prefer Markdown blocks, lines and sentences. Never skip or strip a character."""
    if byte_limit < 32:
        raise ValueError("byte_limit must fit a Unicode character and overlap")
    offsets = [0]
    for char in body:
        offsets.append(offsets[-1] + len(char.encode("utf-8")))
    spans: list[Span] = []
    start = 0
    while start < len(body):
        end = bisect_right(offsets, offsets[start] + byte_limit) - 1
        if end < len(body):
            floor = bisect_left(offsets, offsets[start] + byte_limit * 2 // 3)
            for pattern in _BREAKS:
                last = max((m.end() for m in pattern.finditer(body, floor, end)), default=0)
                if last:
                    end = last
                    break
        spans.append(Span(start, end))
        if end == len(body):
            break
        # Rewind by about 10% of the actual span, without splitting a code point.
        overlap = (offsets[end] - offsets[start]) // 10
        start = max(start + 1, bisect_right(offsets, offsets[end] - overlap) - 1)
    return spans


class PassageIndex:
    """A fixed, in-memory set of child vectors. An empty set enables just full-text search."""

    def __init__(self, model: str, dim: int) -> None:
        self.model = model
        self.dim = dim
        self._rows: dict[str, tuple[str, list[tuple[Span, np.ndarray]]]] = {}

    @classmethod
    async def build(
        cls,
        events: Iterable[dict[str, Any]],
        *,
        model: str,
        dim: int,
        embed: Callable[[str], Awaitable[bytes | None]],
        max_inputs: int,
    ) -> PassageIndex:
        """Preflight the request cap. Never return an index with missing or invalid rows."""
        index = cls(model, dim)
        plan = {}
        unique: dict[str, np.ndarray] = {}
        for ev in events:
            if ev["source_client"] not in AGY_SOURCES:
                continue
            body = event_body(ev)
            plan[ev["id"]] = (body, split_passages(body))
        inputs = dict.fromkeys(
            span.extract(body) for body, spans in plan.values() for span in spans
        )
        if len(inputs) > max_inputs:
            raise ValueError("passage request budget exceeded")
        for text in inputs:
            vector = semantic_blob_to_numpy(await embed(text))
            if vector is None or vector.size != dim or not np.any(vector):
                raise ValueError("missing or invalid passage vector")
            unique[text] = vector
        for key, (body, spans) in plan.items():
            index._rows[key] = (body, [(span, unique[span.extract(body)]) for span in spans])
        return index

    def rows(self, event_id: str, body: str) -> list[tuple[Span, np.ndarray]]:
        record = self._rows.get(event_id)
        return record[1] if record is not None and record[0] == body else []


def match_span(
    body: str, query: str, semantic: Span | None, terms: set[str] | None = None
) -> tuple[Span, str] | None:
    """Find a quote in body coordinates after ranking, without changing the parent score."""
    if query:
        match = re.search(re.escape(query), body, re.IGNORECASE)
        if match:
            start = max(0, match.start() - 140)
            return Span(start, min(len(body), max(match.end() + 140, start + 360))), "literal"
    if semantic is not None:
        return semantic, "semantic"
    # A natural-language question rarely appears verbatim. When only FTS found the turn,
    # select a passage containing its most informative words rather than showing the opening.
    anchors = {t for t in terms or () if len(t) >= 2}
    if not anchors:
        return None
    winner, best = None, 0.0
    for span in split_passages(body):
        text = span.extract(body).lower()
        score = weighted_lexical_overlap_norm(anchors, {t for t in anchors if t in text})
        if score > best:
            winner, best = span, score
    return (winner, "keywords") if winner is not None else None
