"""Pydantic request schemas matching docs/API_CONTRACT.md v1.0.1."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field


class DialoguePayload(BaseModel):
    model_config = ConfigDict(extra="forbid")
    user: str = Field(min_length=1)
    assistant: str = Field(min_length=1)


class EventIngestItem(BaseModel):
    model_config = ConfigDict(extra="ignore")
    id: str | None = Field(default=None, max_length=128)
    dedupe_key: str | None = Field(default=None, max_length=256)
    source: str | None = Field(default=None, max_length=256)
    source_client: str = Field(default="antigravity_mac", max_length=64)
    conversation_id: str = Field(default="", max_length=128)
    timestamp_utc: float | int | str | None = None
    timestamp: float | int | str | None = None
    local_date: str | None = Field(default=None, max_length=32)
    tag: str | None = Field(default=None, max_length=128)
    dialogue: DialoguePayload | None = None
    user: str | None = None
    assistant: str | None = None
    user_text: str | None = None
    assistant_text: str | None = None
    verbatim: str | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)

    def resolved_dialogue(self) -> tuple[str, str]:
        if self.dialogue is not None:
            u, a = self.dialogue.user, self.dialogue.assistant
        else:
            u = self.user if self.user is not None else self.user_text
            a = self.assistant if self.assistant is not None else self.assistant_text
        if not u or not u.strip() or not a or not a.strip():
            raise ValueError("Both user and assistant dialogue texts are required.")
        return u, a


class EventBatchRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    events: list[EventIngestItem] = Field(min_length=1, max_length=100)


class AmendmentCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    kind: Literal["note", "correction", "tag_override", "retraction_note"] = "note"
    content: str = Field(min_length=1, max_length=4000)
    author: str = Field(default="", max_length=64)


class NotebookCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    section: Literal["pinned_contract", "manual_memo", "preference", "legacy_index"] = "manual_memo"
    title: str = Field(default="", max_length=200)
    content: str = Field(min_length=1, max_length=50000)
    tags: list[str] = Field(default_factory=list, max_length=16)
    pinned: bool = True
    sort_order: int = 1000
    dedupe_key: str | None = Field(default=None, max_length=128)
    source_client: str = Field(default="", max_length=64)


class NotebookUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    title: str | None = Field(default=None, max_length=200)
    content: str | None = Field(default=None, min_length=1, max_length=50000)
    section: Literal["pinned_contract", "manual_memo", "preference", "legacy_index"] | None = None
    tags: list[str] | None = Field(default=None, max_length=16)
    pinned: bool | None = None
    reason: str = Field(default="updated", max_length=200)


class NotebookRollbackRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    revision_id: str = Field(min_length=1, max_length=64)


class NoteUpsertRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    slug: str = Field(min_length=1, max_length=128)
    title: str = Field(default="", max_length=200)
    category: str = Field(default="general", max_length=64)
    tags: list[str] = Field(default_factory=list, max_length=16)
    content: str = Field(min_length=1, max_length=200000)
    mode: Literal["append", "replace"] = "append"
    source_client: str = Field(default="", max_length=64)


class FactLinkInput(BaseModel):
    model_config = ConfigDict(extra="ignore")
    dst_id: str = Field(min_length=1, max_length=64)
    relation: str = Field(default="related", max_length=32)
    weight: float = Field(default=1.0, ge=0.05, le=5.0)


class FactRecordRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")
    source: str = Field(min_length=1, max_length=64)
    topic: str = Field(min_length=1, max_length=80)
    text: str = Field(min_length=1, max_length=600)
    category: str = Field(default="event", max_length=32)
    tags: list[str] = Field(default_factory=list, max_length=8)
    entities: list[str] = Field(default_factory=list, max_length=16)
    links: list[FactLinkInput] = Field(default_factory=list, max_length=16)
    evidence_event_ids: list[str] = Field(default_factory=list, max_length=64)
    valid_from: float | None = None
    valid_until: float | None = None
    supersedes_topic: str | None = Field(default=None, max_length=80)
    supersede_id: str | None = Field(default=None, max_length=64)
    dedupe_key: str | None = Field(default=None, max_length=128)
    now: float | None = None


class CandidateFactImportItem(BaseModel):
    model_config = ConfigDict(extra="allow")
    id: str | None = Field(default=None, max_length=128)
    source: str = Field(default="triage_import", min_length=1, max_length=64)
    topic: str = Field(min_length=1, max_length=200)
    text: str = Field(min_length=1, max_length=2000)
    category: str = Field(default="fact", max_length=32)
    tags: list[str] = Field(default_factory=list, max_length=16)
    entities: list[str] = Field(default_factory=list, max_length=32)
    entity_origins: dict[str, Any] | None = None
    links: list[FactLinkInput] = Field(default_factory=list, max_length=16)
    evidence_event_ids: list[str] = Field(default_factory=list, max_length=64)
    valid_from: float | None = None
    valid_until: float | None = None
    supersedes_topic: str | None = Field(default=None, max_length=200)
    supersede_id: str | None = Field(default=None, max_length=64)
    dedupe_key: str | None = Field(default=None, max_length=256)
    embedding_b64: str | None = None


class CandidateFactImportRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")
    items: list[CandidateFactImportItem] = Field(min_length=1, max_length=500)
    batch_id: str | None = Field(default=None, max_length=128)


class CandidateFactDecideRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    action: Literal["approve", "skip", "reset"]
    supersede_id: str | None = Field(default=None, max_length=64)


class CandidateFactBatchDecideRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    candidate_ids: list[str] = Field(min_length=1, max_length=200)
    action: Literal["approve", "skip", "reset"]


class TimeRangeFilter(BaseModel):
    model_config = ConfigDict(extra="forbid")
    start: float | None = None
    end: float | None = None


class RecallRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")
    query: str = Field(default="", max_length=2000)
    limit: int | None = Field(default=None, ge=1, le=50)
    top_k: int | None = Field(default=None, ge=1, le=50)
    layers: list[str] | None = None
    source_clients: list[str] | None = None
    time_range: TimeRangeFilter | None = None
    include_superseded: bool = False
    expand_hops: int = Field(default=1, ge=0, le=1)
    include_raw_evidence: bool = False
    adaptive_events_fallback: bool = False
    query_vector_b64: str | None = None
    now: float | None = None


class ResonanceProbeRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")
    query_text: str = Field(default="", max_length=2000)
    query_vector_b64: str | None = None
    limit: int = Field(default=3, ge=1, le=10)
    min_score: float = Field(default=0.35, ge=0.0, le=1.0)
    now: float | None = None


class ArchiveNowRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    force: bool = False


# ---- Zone 1 Session Schemas ----


class SessionPrefetchRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")
    query: str = Field(default="", max_length=1000)
    user_id: str = Field(min_length=1, max_length=64)
    bot_id: str = Field(default="", max_length=64)
    related_user_ids: list[str] = Field(default_factory=list, max_length=32)
    recall: bool = False
    allow_dual_profile: bool = True
    query_vector_b64: str | None = None
    limit: int = Field(default=3, ge=1, le=10)
    raw_limit: int | None = Field(default=None, ge=0, le=4)


class SessionChronicleRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")
    topic: str = Field(min_length=1, max_length=80)
    text: str = Field(min_length=1, max_length=500)
    category: Literal["event", "milestone", "slang", "habit", "consensus", "open_question"] = (
        "event"
    )
    tags: list[str] = Field(default_factory=list, max_length=8)
    source_id: str = Field(default="", max_length=80)
    created_at: float | None = None
    embedding_b64: str | None = None


class SessionSliceRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")
    id: str | None = Field(default=None, max_length=80)
    epoch: int = Field(default=0, ge=0)
    first_seq: int = Field(default=1, ge=0)
    last_seq: int = Field(default=1, ge=0)
    kind: str = Field(default="fold", max_length=32)
    messages: list[dict[str, Any]] = Field(min_length=1, max_length=500)
    created_at: float | None = None


class SessionCompressRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")
    force: bool = False
    retry_failed: bool = False
    include_unconfirmed: bool = False
    max_batches: int = Field(default=1, ge=1, le=20)
    epoch: int | None = None
    messages: list[dict[str, Any]] | None = None


class SessionEditItem(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: str = Field(min_length=1, max_length=80)
    action: Literal["edit", "delete", "unlock", "archive", "unarchive"]
    text: str = Field(default="", max_length=500)
    expires: float = Field(default=0.0, ge=0.0)


class SessionEntriesEditRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    version: int = Field(ge=0)
    edits: list[SessionEditItem] = Field(min_length=1, max_length=64)


class SessionEnableRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    enabled: bool


class SessionClearRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    epoch: int | None = Field(default=None, ge=0)


class SessionPruneRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    cold_slice_days: int | None = Field(default=None, ge=0, le=3650)
    soft_delete_days: int = Field(default=30, ge=1, le=3650)
    locked_tombstone_days: int = Field(default=90, ge=1, le=3650)
    now: float | None = None


# ---- Zone 0 World Schemas ----


class LedgerPostRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")
    source_module: str = Field(min_length=1, max_length=64)
    target_module: str = Field(default="", max_length=64)
    event_type: str = Field(min_length=1, max_length=64)
    summary: str = Field(min_length=1, max_length=400)
    payload: dict[str, Any] = Field(default_factory=dict)
    dedupe_key: str | None = Field(default=None, max_length=128)
    due_at: float | None = None
    ttl_seconds: float = Field(default=3 * 86400.0)
    visibility: Literal["public", "owner_private"] = Field(
        default_factory=lambda: "public",
        description="Required for owner and admin. World-only callers default to public.",
    )
    now: float | None = None


class LedgerConsumeRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")
    consumer: str = Field(default="", max_length=64)
    allow_owner_private: bool = False
    allowed_sources: list[str] | None = None
    now: float | None = None


class PublicInteractionRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")
    reply_id: str = Field(min_length=1, max_length=128)
    scope: str = Field(min_length=1, max_length=256)
    expected_epoch: int = Field(ge=0)
    group_name: str = Field(default="", max_length=120)
    platform: str = Field(min_length=1, max_length=48)
    bot_id: str = Field(min_length=1, max_length=64)
    speakers: list[dict[str, Any]] = Field(default_factory=list, max_length=16)
    bot_reply: str = Field(default="", max_length=800)
    message: dict[str, Any] = Field(default_factory=dict)
    created_at: float | None = None


class PendingShareCreateRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")
    id: str | None = Field(default=None, max_length=64)
    dedupe_key: str | None = Field(default=None, max_length=128)
    target_scope: str = Field(min_length=1, max_length=256)
    is_owner: bool = False
    source: str = Field(default="", max_length=64)
    event_type: str = Field(default="", max_length=64)
    source_event_id: str = Field(default="", max_length=128)
    topic_key: str = Field(default="", max_length=128)
    title: str = Field(default="", max_length=200)
    summary: str = Field(default="", max_length=600)
    score: float = Field(default=0.0, ge=0.0, le=1.0)
    novelty: float = Field(default=0.5, ge=0.0, le=1.0)
    matched_memories: list[dict[str, Any]] = Field(default_factory=list, max_length=8)
    payload: dict[str, Any] = Field(default_factory=dict)
    expires_at: float
    created_at: float | None = None


class PendingSharePatchRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    status: Literal["delivered", "dismissed", "expired"]
    delivered_at: float | None = None
    is_owner: bool = False


class EngagementUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    action: Literal["shared", "engaged", "ignored"]
    is_owner: bool = False
    boost_step: float | None = None
    now: float | None = None


class WorldEventCreateRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")
    source: str = Field(min_length=1, max_length=64)
    event_type: str = Field(min_length=1, max_length=64)
    topic: str = Field(default="", max_length=120)
    summary: str = Field(min_length=1, max_length=600)
    tags: list[str] = Field(default_factory=list, max_length=8)
    entities: list[str] = Field(default_factory=list, max_length=16)
    metadata: dict[str, Any] = Field(default_factory=dict)
    dedupe_key: str | None = Field(default=None, max_length=128)
    ttl_seconds: float = Field(default=7 * 86400.0)
    now: float | None = None


class PublicExperienceRecallRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")
    query: str = Field(default="", max_length=2000)
    sources: list[str] | None = None
    limit: int = Field(default=4, ge=1, le=50)
    query_vector_b64: str | None = None
    now: float | None = None


# ---- Zone S Independent Self Schemas ----


class SelfExperienceRecordRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")
    source: str = Field(min_length=1, max_length=64)
    event_type: str = Field(default="experience", min_length=1, max_length=64)
    domain_scope: str = Field(default="", max_length=128)
    visibility_tier: Literal["self_personal", "self_social"] = "self_personal"
    topic: str = Field(min_length=1, max_length=120)
    text: str = Field(min_length=1, max_length=2000)
    raw_summary: str = Field(default="", max_length=1000)
    category: str = Field(default="experience", max_length=32)
    tags: list[str] = Field(default_factory=list, max_length=16)
    entities: list[str] = Field(default_factory=list, max_length=24)
    participants: list[str] = Field(default_factory=list, max_length=32)
    chat_highlights: list[str] = Field(default_factory=list, max_length=32)
    public_summary: str | None = Field(default=None, max_length=600)
    project_to_public: bool = True
    tainted_by_owner: bool = False
    lineage_id: str | None = Field(default=None, max_length=128)
    dedupe_key: str | None = Field(default=None, max_length=256)
    supersedes_topic: str | None = Field(default=None, max_length=120)
    valid_from: float | None = None
    valid_until: float | None = None
    embedding_b64: str | None = None
    public_embedding_b64: str | None = None
    now: float | None = None


class SelfRecallRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")
    query: str = Field(default="", max_length=2000)
    caller_domain: str = Field(default="", max_length=128)
    include_all_domains: bool = False
    categories: list[str] | None = None
    sources: list[str] | None = None
    limit: int = Field(default=6, ge=1, le=50)
    query_vector_b64: str | None = None
    include_superseded: bool = False
    now: float | None = None


class BackfillRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    zone: Literal["owner", "sessions", "workspaces", "knowledge", "self", "world", "all"] = "owner"
    limit: int = Field(default=50, ge=1, le=500)


# ---- Zone V2 Workspace Schemas ----

WorkspaceEntryKind = Literal[
    "dialogue",
    "decision",
    "handoff",
    "review",
    "architecture",
    "pitfall",
    "status",
    "note",
]


class WorkspaceEntryCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    kind: WorkspaceEntryKind
    harness: str = Field(min_length=1, max_length=64)
    summary: str = Field(min_length=1, max_length=4000)
    body: str = Field(default="", max_length=65536)
    files: list[str] = Field(default_factory=list, max_length=128)
    commit_sha: str = Field(default="", max_length=64)
    tags: list[str] = Field(default_factory=list, max_length=32)
    conversation_id: str = Field(default="", max_length=128)
    refs: list[str] = Field(default_factory=list, max_length=64)
    dedupe_key: str | None = Field(default=None, max_length=256)
    embedding_b64: str | None = None
    meta: dict[str, Any] | None = None
    now: float | None = Field(default=None, allow_inf_nan=False)


class WorkspaceRecallRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    query: str = Field(default="", max_length=2000)
    query_vector_b64: str | None = None
    kinds: list[WorkspaceEntryKind] | None = None
    harness: str | None = Field(default=None, max_length=64)
    include_superseded: bool = False
    limit: int = Field(default=10, ge=1, le=50)
    now: float | None = Field(default=None, allow_inf_nan=False)


class WorkspaceSupersedeRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    superseded_by: str = Field(min_length=1, max_length=128)
    harness: str = Field(default="", max_length=64)
    now: float | None = Field(default=None, allow_inf_nan=False)


# ---- Zone K Isolated Knowledge Vault Schemas ----

KnowledgeOrigin = Literal["auto_distilled", "imported_file", "manual_note"]
KnowledgeCategory = Literal[
    "thesis",
    "research",
    "engineering_pitfall",
    "architecture",
    "concept",
    "idea",
]
KnowledgeModality = Literal["markdown", "pdf", "latex", "image", "code"]


class KnowledgeSearchRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")
    query: str = Field(default="", max_length=2000)
    top_k: int = Field(default=10, ge=1, le=50)
    origin: str | None = Field(default=None, max_length=32)
    category: str | None = Field(default=None, max_length=32)
    modality: str | None = Field(default=None, max_length=32)
    tag: str | None = Field(default=None, max_length=64)
    include_archived: bool = False


class KnowledgeUploadRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")
    filename: str = Field(min_length=1, max_length=255)
    content_b64: str = Field(min_length=1)
    mime_type: str | None = Field(default=None, max_length=128)
    title: str | None = Field(default=None, max_length=200)
    category: KnowledgeCategory = "research"
    tags: list[str] = Field(default_factory=list, max_length=16)
    entities: list[str] = Field(default_factory=list, max_length=24)
    caption: str = Field(default="", max_length=2000)
    source_uri: str = Field(default="", max_length=500)
    preview_data_url: str = Field(default="", max_length=96000)
    pinned: bool = False


class KnowledgeIngestTextRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")
    title: str = Field(min_length=1, max_length=200)
    content: str = Field(min_length=1, max_length=500000)
    summary: str = Field(default="", max_length=800)
    origin: KnowledgeOrigin = "manual_note"
    category: KnowledgeCategory = "concept"
    modality: KnowledgeModality = "markdown"
    tags: list[str] = Field(default_factory=list, max_length=16)
    entities: list[str] = Field(default_factory=list, max_length=24)
    evidence_event_ids: list[str] = Field(default_factory=list, max_length=64)
    source_uri: str = Field(default="", max_length=500)
    formula_latex: str = Field(default="", max_length=4000)
    pinned: bool = False


class KnowledgeDistillRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")
    event_ids: list[str] | None = Field(default=None, max_length=100)
    limit: int = Field(default=30, ge=1, le=100)
    dry_run: bool = False


class KnowledgeUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")
    pinned: bool | None = None
    archived: bool | None = None
    category: KnowledgeCategory | None = None
    tags: list[str] | None = Field(default=None, max_length=16)
    title: str | None = Field(default=None, max_length=200)
    summary: str | None = Field(default=None, max_length=800)
