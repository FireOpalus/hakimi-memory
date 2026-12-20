"""Typed environment configuration for hakimi-memory."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

ZoneType = Literal["owner", "self", "session", "world", "workspace", "admin"]

LEGACY_FROZEN_DRIVE_FOLDER_ID = "1WctDT2BK3osejwowFcoEuMy6cBD_PhEx"
LEGACY_FROZEN_DRIVE_FOLDER_NAME = "Antigravity_Memory"

SOURCE_BADGES: dict[str, str] = {
    "antigravity_mac": "[AGY]",
    "antigravity_cloud": "[AGY-Cloud]",
    "qq_private": "[QQ]",
    "tg_private": "[TG]",
    "voice": "[Voice]",
    "hermes": "[Hermes]",
    "hakimi_surf": "[Surf]",
    "migration": "[AGY]",
}


def source_badge_for(source_client: str) -> str:
    key = str(source_client or "").strip().lower()
    if key in SOURCE_BADGES:
        return SOURCE_BADGES[key]
    if key.startswith("qq"):
        return "[QQ]"
    if key.startswith("tg") or key.startswith("telegram"):
        return "[TG]"
    if key.startswith("voice"):
        return "[Voice]"
    if key.startswith("hermes"):
        return "[Hermes]"
    if key.startswith("openclaw"):
        return "[OpenClaw]"
    if key.startswith("antigravity_cloud") or key.startswith("cloud"):
        return "[AGY-Cloud]"
    if key.startswith("antigravity"):
        return "[AGY]"
    return f"[{source_client or 'Mem'}]"


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="HAKIMI_",
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # Server
    memory_host: str = Field(default="0.0.0.0")
    memory_port: int = Field(default=12150, ge=1, le=65535)
    memory_data_dir: Path = Field(default=Path("./data"))
    memory_timezone: str = Field(default="Asia/Shanghai")
    memory_max_body_bytes: int = Field(default=4 * 1024 * 1024, ge=65536)
    memory_docs_enabled: bool = Field(default=False)

    # Standalone Memory Inspector & Diagnostics Hub (dedicated port, NEVER merged into client port)
    inspector_enabled: bool = Field(default=False)
    inspector_host: str = Field(default="127.0.0.1")
    inspector_port: int = Field(default=12151, ge=1, le=65535)
    inspector_token: SecretStr = Field(default=SecretStr(""))

    # Outbound SOCKS5/HTTP proxy for Google Vertex & Drive (local Hermes ALWAYS bypasses proxy)
    memory_proxy_url: str = Field(default="")

    # Fernet key (base64 URL-safe 32-byte; compatible with hakimi-surf HAKIMI_ENCRYPTION_KEY)
    memory_encryption_key: SecretStr = Field(default=SecretStr(""))
    encryption_key: SecretStr = Field(default=SecretStr(""))

    # Scoped Bearer tokens
    token_antigravity_mac: SecretStr = Field(default=SecretStr(""))
    token_antigravity_cloud: SecretStr = Field(default=SecretStr(""))
    token_hermes_owner: SecretStr = Field(default=SecretStr(""))
    # Legacy alias accepted during rolling upgrade from OpenClaw -> Hermes
    token_openclaw_owner: SecretStr = Field(default=SecretStr(""))
    token_surf_owner: SecretStr = Field(default=SecretStr(""))
    token_surf_self: SecretStr = Field(default=SecretStr(""))
    token_surf_world: SecretStr = Field(default=SecretStr(""))
    token_surf_session: SecretStr = Field(default=SecretStr(""))
    token_workspace: SecretStr = Field(default=SecretStr(""))
    workspace_allowed_ids: str = Field(default="")
    token_admin: SecretStr = Field(default=SecretStr(""))
    memory_tokens_json: SecretStr = Field(default=SecretStr(""))

    # Priority 1 LLM: Local DX4600 Hermes API Server (OpenAI-compatible /v1/chat/completions)
    # Recommended: point at the dedicated tool-less, zero-MCP, zero-memory isolated profile
    # (e.g. http://hermes-agent:8642/p/memory-isolated) with a profile-scoped API_SERVER_KEY.
    hermes_base_url: str = Field(default="")
    hermes_api_key: SecretStr = Field(default=SecretStr(""))
    hermes_provider: str = Field(default="")
    hermes_model: str = Field(default="hermes-agent")
    hermes_reasoning_effort: str = Field(default="")
    hermes_timeout_seconds: float = Field(default=180.0, ge=2.0, le=600.0)
    # Dedicated strictly tool-less, zero-owner-context Hermes route for Zone 1 group compression;
    # empty hermes_isolated_model keeps Zone 1 strictly on Vertex (NEVER calling Owner Hermes).
    hermes_isolated_base_url: str = Field(default="")
    hermes_isolated_api_key: SecretStr = Field(default=SecretStr(""))
    hermes_isolated_provider: str = Field(default="")
    hermes_isolated_model: str = Field(default="")
    hermes_isolated_reasoning_effort: str = Field(default="")
    hermes_isolated_timeout_seconds: float = Field(default=35.0, ge=2.0, le=600.0)
    # Best-effort DELETE {base_url}/api/sessions/{X-Hermes-Session-Id} after each background job
    hermes_cleanup_sessions: bool = Field(default=True)

    # On-demand Mac AGY CLI relay (strictly tool-less, zero-memory sandboxed worker).
    owner_llm_fallback: Literal["vertex", "agy_cli"] = Field(default="vertex")
    session_llm_fallback: Literal["vertex", "agy_cli", "vertex_then_agy", "agy_then_vertex"] = (
        Field(default="vertex")
    )
    agy_cli_timeout_seconds: float = Field(default=300.0, ge=15, le=1200)
    agy_cli_host: str = Field(default="172.27.0.1")
    agy_cli_port: int = Field(default=12152, ge=1, le=65535)
    agy_cli_tls_dir: Path = Field(default=Path("/run/secrets/agy-mac"))
    # Vertex AI + Developer API fallback for embeddings and configured generation paths
    vertex_enabled: bool = Field(default=True)
    vertex_project: str = Field(default="")
    vertex_location: str = Field(default="global")
    vertex_embedding_location: str = Field(default="global")
    vertex_service_account_file: str = Field(default="")
    vertex_api_key: SecretStr = Field(default=SecretStr(""))
    gemini_api_key: SecretStr = Field(default=SecretStr(""))
    llm_fallback_model: str = Field(default="gemini-4-hydrogen")
    llm_fallback_thinking_level: Literal["MINIMAL", "LOW", "MEDIUM", "HIGH", "XHIGH"] = Field(
        default="LOW"
    )
    llm_fallback_timeout_seconds: float = Field(default=180.0, ge=15.0, le=600.0)

    @field_validator("llm_fallback_thinking_level", mode="before")
    @classmethod
    def _normalize_thinking_level(cls, v: object) -> object:
        if isinstance(v, str):
            return v.strip().upper() or "LOW"
        return v

    embedding_model: str = Field(default="gemini-embedding-2")
    embedding_dim: int = Field(default=768, ge=64, le=3072)
    embedding_query_task: str = Field(default="question answering")
    session_context_embed_timeout_ms: int = Field(default=850, ge=50, le=5000)
    agy_index_enabled: bool = Field(default=False)
    # Reserve matching conversation turns in mixed results. Zero keeps ordinary MMR.
    recall_event_slots: int = Field(default=0, ge=0, le=2)
    # Zone 2 only. Explicit names and their approved alternate spellings.
    owner_entity_aliases: dict[str, list[str]] = Field(default_factory=dict)

    # Archival & background workers
    background_workers_enabled: bool = Field(default=True)
    archive_threshold: int = Field(default=40, ge=4, le=500)
    archive_batch_size: int = Field(default=20, ge=2, le=200)
    conversation_summary_turns: int = Field(default=0, ge=0, le=1000)
    embed_poll_seconds: float = Field(default=15.0, ge=1.0, le=3600.0)
    archive_poll_seconds: float = Field(default=30.0, ge=2.0, le=3600.0)

    # Zone 1 isolated session memory alignment
    session_raw_recall_slots: int = Field(default=2, ge=0, le=4)
    session_cold_slice_retention_days: int = Field(default=0, ge=0, le=3650)
    session_compress_max_retries: int = Field(default=3, ge=0, le=10)
    session_compress_retry_base_seconds: float = Field(default=120.0, ge=10.0, le=3600.0)
    session_compress_poll_seconds: float = Field(default=60.0, ge=5.0, le=3600.0)

    # Zone K isolated multimodal knowledge vault (knowledge.sqlite3; never in Zone 0/1/SessionStart)
    knowledge_enabled: bool = Field(default=True)
    knowledge_auto_distill_enabled: bool = Field(default=True)
    knowledge_max_upload_bytes: int = Field(default=15 * 1024 * 1024, ge=65536, le=50 * 1024 * 1024)

    # SQLite durability (production MUST stay True; tests can toggle for fast runs)
    sqlite_durable: bool = Field(default=True)

    # One-way Google Drive Exporter & Encrypted Cold Backup (NEVER touches legacy folder!)
    gdrive_export_enabled: bool = Field(default=False)
    gdrive_oauth_file: str = Field(default="")
    gdrive_export_folder_name: str = Field(default="Antigravity_Memory_Export")
    gdrive_export_folder_id: str = Field(default="")
    gdrive_backup_folder_name: str = Field(default="Hakimi_Memory_Backup")
    gdrive_backup_folder_id: str = Field(default="")
    gdrive_export_interval_seconds: float = Field(default=3600.0, ge=60.0)
    gdrive_backup_interval_seconds: float = Field(default=86400.0, ge=300.0)
    local_export_dir: Path | None = Field(default=None)
    local_backup_dir: Path | None = Field(default=None)

    @property
    def episodes_enabled(self) -> bool:
        """Compatibility for installations that explicitly retain saved summaries."""
        return self.conversation_summary_turns > 0

    @property
    def tz(self) -> ZoneInfo:
        try:
            return ZoneInfo(self.memory_timezone)
        except ZoneInfoNotFoundError:
            return ZoneInfo("UTC")

    @property
    def owner_db_path(self) -> Path:
        return self.memory_data_dir / "owner.sqlite3"

    @property
    def self_db_path(self) -> Path:
        return self.memory_data_dir / "self.sqlite3"

    @property
    def world_db_path(self) -> Path:
        return self.memory_data_dir / "world.sqlite3"

    @property
    def sessions_dir(self) -> Path:
        return self.memory_data_dir / "sessions"

    @property
    def workspaces_dir(self) -> Path:
        return self.memory_data_dir / "workspaces"

    @property
    def knowledge_db_path(self) -> Path:
        return self.memory_data_dir / "knowledge.sqlite3"

    @property
    def effective_encryption_key(self) -> str:
        return (
            self.memory_encryption_key.get_secret_value().strip()
            or self.encryption_key.get_secret_value().strip()
        )

    @property
    def effective_inspector_token(self) -> str:
        return (
            self.inspector_token.get_secret_value().strip()
            or self.token_admin.get_secret_value().strip()
        )

    @property
    def effective_proxy_url(self) -> str | None:
        import os

        raw = (
            self.memory_proxy_url.strip()
            or os.environ.get("HTTPS_PROXY", "").strip()
            or os.environ.get("https_proxy", "").strip()
            or os.environ.get("ALL_PROXY", "").strip()
            or os.environ.get("all_proxy", "").strip()
        )
        return raw or None

    def configured_secrets(self) -> list[str]:
        candidates = [
            self.memory_encryption_key.get_secret_value(),
            self.encryption_key.get_secret_value(),
            self.token_antigravity_mac.get_secret_value(),
            self.token_antigravity_cloud.get_secret_value(),
            self.token_hermes_owner.get_secret_value(),
            self.token_openclaw_owner.get_secret_value(),
            self.token_surf_owner.get_secret_value(),
            self.token_surf_self.get_secret_value(),
            self.token_surf_world.get_secret_value(),
            self.token_surf_session.get_secret_value(),
            self.token_workspace.get_secret_value(),
            self.token_admin.get_secret_value(),
            self.inspector_token.get_secret_value(),
            self.hermes_api_key.get_secret_value(),
            self.hermes_isolated_api_key.get_secret_value(),
            self.vertex_api_key.get_secret_value(),
            self.gemini_api_key.get_secret_value(),
        ]
        raw_json = self.memory_tokens_json.get_secret_value().strip()
        if raw_json:
            try:
                parsed = json.loads(raw_json)
                if isinstance(parsed, list):
                    for item in parsed:
                        if isinstance(item, dict) and isinstance(item.get("token"), str):
                            candidates.append(item["token"])
            except ValueError:
                pass
        return [s for s in dict.fromkeys(c.strip() for c in candidates if c and c.strip())]
