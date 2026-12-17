"""Credential and secret redaction for the local Workspace Bus (stdlib only)."""

from __future__ import annotations

import re

REDACTED = "[REDACTED]"
REDACTED_PRIVATE_KEY = "[REDACTED_PRIVATE_KEY]"

# Complete PEM private key block (multiline).
_PEM_BLOCK_RE = re.compile(
    r"-----BEGIN [A-Z0-9 _-]*PRIVATE KEY-----[\s\S]*?-----END [A-Z0-9 _-]*PRIVATE KEY-----"
)
# Truncated or header-only PEM private key (including indented lines and short base64 tails).
_PEM_TRUNCATED_RE = re.compile(
    r"-----BEGIN [A-Z0-9 _-]*PRIVATE KEY-----"
    r"(?:"
    r"(?:\r?\n[ \t]*(?:Proc-Type|DEK-Info):[^\r\n]*)*"
    r"(?:\r?\n[ \t]*[A-Za-z0-9+/]{16,}={0,2}[ \t]*)+"
    r"(?:\r?\n[ \t]*[A-Za-z0-9+/]{2,}={0,2}[ \t]*)?"
    r"|(?:\r?\n[ \t]*[A-Za-z0-9+/]{2,}={1,2}[ \t]*)*"
    r")"
)

# URL credentials: scheme://user:pass@host or scheme://:pass@host
_URL_USERPASS_RE = re.compile(r"(\b[A-Za-z][A-Za-z0-9+.-]*://)([^\s/@:]*:[^\s/@]+)@")

# Authorization: Bearer <token> (redacts any non-whitespace token after Authorization header)
_AUTH_BEARER_RE = re.compile(
    r"(?i)(\bAuthorization\s*[:=]\s*Bearer\s+)(?!\[REDACTED\])([^\s,;\"'`\]\})]+)"
)

# Standalone Bearer <token> (token-like: >=8 chars or digit/symbol; avoids "bearer of")
_BEARER_RE = re.compile(
    r"(?i)(\bBearer\s+)(?!\[REDACTED\])"
    r"(?=[A-Za-z0-9._~+/=-]{8,}(?:\b|$)|[A-Za-z0-9._~+/=-]*[0-9._~+/=-][A-Za-z0-9._~+/=-]*)"
    r"([A-Za-z0-9._~+/=-]+)"
)

# Known provider / platform secret prefixes.
_PROVIDER_TOKEN_PATTERNS: tuple[re.Pattern[str], ...] = (
    # OpenAI / Anthropic / Stripe style keys
    re.compile(r"\bsk-(?:proj-|ant-|live-|test-|svcacct-)?[A-Za-z0-9_-]{12,}"),
    # Google API keys
    re.compile(r"\bAIza[0-9A-Za-z_-]{16,}"),
    # Google OAuth access tokens
    re.compile(r"\bya29\.[0-9A-Za-z_-]{16,}"),
    # GitHub classic & fine-grained PATs
    re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{16,}\b"),
    re.compile(r"\bgithub_pat_[A-Za-z0-9_]{16,}\b"),
    # AWS access key IDs
    re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"),
    # Slack tokens
    re.compile(r"\bxox[baprs]-[0-9A-Za-z-]{10,}\b"),
    # Hugging Face tokens
    re.compile(r"\bhf_[A-Za-z0-9]{16,}\b"),
    # Standalone JWTs
    re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\b"),
)

# Key-value secret assignments: password=..., api_key: ..., token="...", secret='...', etc.
# Handles JSON `"api_key": "value"`, env `OPENAI_API_KEY=...`, YAML `token: ...`, CJK `密码：...`.
_KV_SECRET_RE = re.compile(
    r"(?i)"
    r"((?:api[_ -]?key|password|passwd|access[_ -]?token|refresh[_ -]?token|"
    r"auth[_ -]?token|client[_ -]?secret|private[_ -]?key|token|secret|"
    r"sessdata|bili_jct|密钥|密码)"
    r"[\"']?\s*[:=：]\s*)"
    r"(?:"
    r'"([^"\r\n]+)"'
    r"|'([^'\r\n]+)'"
    r"|(?!\[REDACTED(?:_PRIVATE_KEY)?\])([^\s,;\"'`\]\})&]+)"
    r")"
)

_NON_SECRET_LITERALS = frozenset(
    {"true", "false", "null", "none", "[redacted]", "[redacted_private_key]"}
)


def _replace_kv_secret(match: re.Match[str]) -> str:
    prefix = match.group(1)
    dq_val = match.group(2)
    sq_val = match.group(3)
    bare_val = match.group(4)

    if dq_val is not None:
        if dq_val.strip().lower() in ("[redacted]", "[redacted_private_key]"):
            return match.group(0)
        return f'{prefix}"{REDACTED}"'
    if sq_val is not None:
        if sq_val.strip().lower() in ("[redacted]", "[redacted_private_key]"):
            return match.group(0)
        return f"{prefix}'{REDACTED}'"
    assert bare_val is not None
    if bare_val.strip().lower() in _NON_SECRET_LITERALS:
        return match.group(0)
    return f"{prefix}{REDACTED}"


def redact_text(text: str | None) -> str:
    """Return text with API keys, tokens, PEM keys, URL user:pass, and KV secrets masked."""
    if text is None:
        return ""
    result = str(text)
    if not result:
        return ""

    # 1. PEM private keys first (can span many lines).
    result = _PEM_BLOCK_RE.sub(REDACTED_PRIVATE_KEY, result)
    result = _PEM_TRUNCATED_RE.sub(REDACTED_PRIVATE_KEY, result)

    # 2. URL embedded credentials (scheme://user:pass@host).
    result = _URL_USERPASS_RE.sub(rf"\1{REDACTED}@", result)

    # 3. Authorization Bearer headers and standalone Bearer tokens.
    result = _AUTH_BEARER_RE.sub(rf"\1{REDACTED}", result)
    result = _BEARER_RE.sub(rf"\1{REDACTED}", result)

    # 4. Known secret token prefixes (sk-, AIza, ghp_, github_pat_, AKIA, xox*, JWT, etc.).
    for pattern in _PROVIDER_TOKEN_PATTERNS:
        result = pattern.sub(REDACTED, result)

    # 5. Generic key=value / key: value credential assignments.
    result = _KV_SECRET_RE.sub(_replace_kv_secret, result)

    return result
