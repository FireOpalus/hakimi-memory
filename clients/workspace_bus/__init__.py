"""Zero-dependency RAM-disk Workspace Bus for multi-harness collaboration (V1)."""

from __future__ import annotations

from .redact import REDACTED, REDACTED_PRIVATE_KEY, redact_text
from .store import (
    DEFAULT_RAMDISK_MNT,
    ENV_ALLOW_DISK_FALLBACK,
    ENV_BUS_DIR,
    FALLBACK_BUS_DIR,
    HIGH_SIGNAL_KINDS,
    VALID_KINDS,
    RamdiskUnavailableError,
    WorkspaceBus,
    db_filename_for_workspace,
    default_host_id,
    is_ramdisk_available,
    normalize_scope_path,
    paths_overlap,
    resolve_bus_dir,
    resolve_bus_storage,
)
from .v2_bridge import (
    ENV_WORKSPACE_TIMEOUT,
    ENV_WORKSPACE_TOKEN,
    ENV_WORKSPACE_URL,
    WORKSPACE_HEADER,
    V2BridgeConfig,
    V2BridgeError,
    V2WorkspaceBridge,
    load_token_from_file,
)
from .workspace_id import (
    CASE_INSENSITIVE_GIT_HOSTS,
    ENV_WORKSPACE_ID,
    build_local_workspace_id,
    normalize_git_remote,
    resolve_workspace_id,
    validate_workspace_id,
)

BUS_VERSION = "0.2.0"

__all__ = [
    "BUS_VERSION",
    "CASE_INSENSITIVE_GIT_HOSTS",
    "DEFAULT_RAMDISK_MNT",
    "ENV_ALLOW_DISK_FALLBACK",
    "ENV_BUS_DIR",
    "ENV_WORKSPACE_ID",
    "ENV_WORKSPACE_TIMEOUT",
    "ENV_WORKSPACE_TOKEN",
    "ENV_WORKSPACE_URL",
    "FALLBACK_BUS_DIR",
    "HIGH_SIGNAL_KINDS",
    "REDACTED",
    "REDACTED_PRIVATE_KEY",
    "RamdiskUnavailableError",
    "VALID_KINDS",
    "V2BridgeConfig",
    "V2BridgeError",
    "V2WorkspaceBridge",
    "WORKSPACE_HEADER",
    "WorkspaceBus",
    "build_local_workspace_id",
    "db_filename_for_workspace",
    "default_host_id",
    "is_ramdisk_available",
    "load_token_from_file",
    "normalize_git_remote",
    "normalize_scope_path",
    "paths_overlap",
    "redact_text",
    "resolve_bus_dir",
    "resolve_bus_storage",
    "resolve_workspace_id",
    "validate_workspace_id",
]
