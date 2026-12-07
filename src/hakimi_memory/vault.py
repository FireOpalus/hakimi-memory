"""Fernet Vault (100% wire-compatible with hakimi-surf) and E1 float16 vector codec."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import math
import numbers
import operator
import re
import struct
from collections.abc import Iterable, Sequence
from typing import Any

import numpy as np
from cryptography.fernet import Fernet, InvalidToken

SEMANTIC_MAGIC = b"E1"
LEGACY_HASH_DIM = 192
LEGACY_HASH_BYTES = LEGACY_HASH_DIM * 4
_MAX_SEMANTIC_DIM = 0xFFFF

DEFAULT_SEMANTIC_WEIGHT = 0.78
DEFAULT_SEMANTIC_LEX_WEIGHT = 0.22
DEFAULT_LEGACY_WEIGHT = 0.55
DEFAULT_LEGACY_LEX_WEIGHT = 0.45
DEFAULT_DECAY_SECONDS = 2_592_000.0

_WORD_RE = re.compile(r"[a-z0-9_]{2,}|[\u3400-\u9fff]")
_HAN_RE = re.compile(r"[\u3400-\u9fff]{2,}")


class VaultError(Exception):
    """Raised on decryption failure or context mismatch."""


class Vault:
    """Context-bound Fernet encryption & keyed HMAC digest, wire-compatible with hakimi-surf."""

    def __init__(self, key: str | bytes) -> None:
        raw_str = key.decode("ascii") if isinstance(key, bytes) else str(key)
        raw_str = raw_str.strip()
        if not raw_str:
            raise ValueError("Vault encryption key must be non-empty")
        raw_bytes = raw_str.encode("ascii")
        self.cipher = Fernet(raw_bytes)
        self.index_key = hmac.digest(
            base64.urlsafe_b64decode(raw_bytes), b"hakimi-index-v1", "sha256"
        )

    @classmethod
    def generate_key(cls) -> str:
        return Fernet.generate_key().decode("ascii")

    def digest(self, *parts: Any) -> str:
        raw = json.dumps(list(parts), ensure_ascii=True, separators=(",", ":")).encode("utf-8")
        return hmac.new(self.index_key, raw, hashlib.sha256).hexdigest()

    def seal(self, context: str, data: Any) -> bytes:
        raw = json.dumps({"context": context, "data": data}, ensure_ascii=False).encode("utf-8")
        return self.cipher.encrypt(raw)

    def open(self, context: str, token: bytes | memoryview) -> Any:
        try:
            decrypted = self.cipher.decrypt(bytes(token))
            obj = json.loads(decrypted)
        except (InvalidToken, ValueError, TypeError) as exc:
            raise VaultError("ciphertext_decrypt_failed") from exc
        if (
            not isinstance(obj, dict)
            or not isinstance(obj.get("context"), str)
            or not hmac.compare_digest(obj["context"], context)
        ):
            raise VaultError("ciphertext_context_mismatch")
        return obj["data"]

    def encrypt_bytes(self, raw: bytes) -> bytes:
        return self.cipher.encrypt(raw)

    def decrypt_bytes(self, token: bytes) -> bytes:
        try:
            return self.cipher.decrypt(token)
        except InvalidToken as exc:
            raise VaultError("ciphertext_decrypt_failed") from exc


def pack_semantic_vector(values: Sequence[float]) -> bytes:
    """L2-normalize a non-zero vector and pack as ``b'E1' + <H dim + <{dim}e``."""
    if isinstance(values, str | bytes | bytearray | memoryview) or not isinstance(values, Sequence):
        raise ValueError("embedding vector must be a numeric sequence")
    dim = len(values)
    if dim <= 0 or dim > _MAX_SEMANTIC_DIM:
        raise ValueError("invalid embedding dimension")

    vec = np.empty(dim, dtype=np.float64)
    for i, item in enumerate(values):
        if isinstance(item, bool) or not isinstance(item, numbers.Real):
            raise ValueError("embedding vector must contain finite real numbers")
        num = float(item)
        if not math.isfinite(num):
            raise ValueError("embedding vector contains NaN or Inf")
        vec[i] = num

    max_abs = float(np.max(np.abs(vec)))
    if max_abs == 0.0:
        normed = np.zeros(dim, dtype=np.float16)
    else:
        scaled = vec / max_abs
        norm = float(np.linalg.norm(scaled))
        if not math.isfinite(norm) or norm == 0.0:
            normed = np.zeros(dim, dtype=np.float16)
        else:
            normed = (scaled / norm).astype("<f2")
    return SEMANTIC_MAGIC + struct.pack("<H", dim) + normed.tobytes()


def is_semantic_blob(blob: bytes | bytearray | memoryview | None) -> bool:
    if not isinstance(blob, bytes | bytearray | memoryview):
        return False
    mv = memoryview(blob)
    if len(mv) < 6 or mv[:2].tobytes() != SEMANTIC_MAGIC:
        return False
    (dim,) = struct.unpack_from("<H", mv, 2)
    return dim > 0 and len(mv) == 4 + dim * 2


def unpack_semantic_vector(
    blob: bytes | bytearray | memoryview | None,
) -> tuple[str, tuple[float, ...]] | None:
    if not isinstance(blob, bytes | bytearray | memoryview):
        return None
    mv = memoryview(blob)
    if len(mv) >= 6 and mv[:2].tobytes() == SEMANTIC_MAGIC:
        (dim,) = struct.unpack_from("<H", mv, 2)
        if dim > 0 and len(mv) == 4 + dim * 2:
            values = struct.unpack_from(f"<{dim}e", mv, 4)
            if all(math.isfinite(v) for v in values):
                return ("semantic", values)
            return None
    if len(mv) == LEGACY_HASH_BYTES:
        values = struct.unpack_from(f"<{LEGACY_HASH_DIM}f", mv, 0)
        if all(math.isfinite(v) for v in values):
            return ("legacy_hash", values)
        return None
    return None


def semantic_blob_to_numpy(blob: bytes | bytearray | memoryview | None) -> np.ndarray | None:
    """Zero-copy unpack of an E1 float16 semantic blob into a float32 1-D numpy array."""
    if not is_semantic_blob(blob):
        return None
    arr = np.frombuffer(blob, dtype="<f2", offset=4).astype(np.float32)  # type: ignore[arg-type]
    if not bool(np.all(np.isfinite(arr))):
        return None
    return arr


def cosine_similarity_blobs(
    a: bytes | bytearray | memoryview | None,
    b: bytes | bytearray | memoryview | None,
) -> float | None:
    if not isinstance(a, bytes | bytearray | memoryview) or not isinstance(
        b, bytes | bytearray | memoryview
    ):
        return None
    a_sem = is_semantic_blob(a)
    b_sem = is_semantic_blob(b)
    if a_sem and b_sem:
        (dim_a,) = struct.unpack_from("<H", a, 2)
        (dim_b,) = struct.unpack_from("<H", b, 2)
        if dim_a != dim_b:
            return None
        va = np.frombuffer(a, dtype="<f2", offset=4).astype(np.float32)
        vb = np.frombuffer(b, dtype="<f2", offset=4).astype(np.float32)
        if not (bool(np.all(np.isfinite(va))) and bool(np.all(np.isfinite(vb)))):
            return None
        dot = float(np.dot(va, vb))
        return max(-1.0, min(1.0, dot)) if math.isfinite(dot) else None
    if not a_sem and not b_sem and len(a) == LEGACY_HASH_BYTES and len(b) == LEGACY_HASH_BYTES:
        va = np.frombuffer(a, dtype="<f4")
        vb = np.frombuffer(b, dtype="<f4")
        if not (bool(np.all(np.isfinite(va))) and bool(np.all(np.isfinite(vb)))):
            return None
        dot = float(np.dot(va, vb))
        return max(-1.0, min(1.0, dot)) if math.isfinite(dot) else None
    unpacked_a = unpack_semantic_vector(a)
    unpacked_b = unpack_semantic_vector(b)
    if unpacked_a is None or unpacked_b is None:
        return None
    kind_a, vec_a = unpacked_a
    kind_b, vec_b = unpacked_b
    if kind_a != kind_b or len(vec_a) != len(vec_b):
        return None
    dot = sum(map(operator.mul, vec_a, vec_b))
    return max(-1.0, min(1.0, float(dot))) if math.isfinite(dot) else None


def tokenize_cjk_terms(text: str) -> set[str]:
    """Extract lowercase ASCII tokens (len >= 2), CJK unigrams, and CJK bigrams."""
    raw = str(text or "")
    words = _WORD_RE.findall(raw.lower())
    han = _HAN_RE.findall(raw)
    return set(words + [s[i : i + 2] for s in han for i in range(len(s) - 1)])


def hash_vector_192(text: str, *, tokens: Iterable[str] | None = None) -> bytes:
    """Compute a normalized 192-dim little-endian float32 blake2s feature hash vector."""
    values = [0.0] * LEGACY_HASH_DIM
    if tokens is None:
        words: Iterable[str] = tokenize_cjk_terms(text)
    elif isinstance(tokens, set | frozenset):
        words = tokens
    else:
        words = set(tokens)
    for word in words:
        digest = hashlib.blake2s(word.encode("utf-8"), digest_size=4).digest()
        values[int.from_bytes(digest[:2], "little") % LEGACY_HASH_DIM] += 1 if digest[2] & 1 else -1
    norm = math.sqrt(sum(x * x for x in values)) or 1.0
    return struct.pack(f"<{LEGACY_HASH_DIM}f", *(x / norm for x in values))


def seal_vector_blob(vault: Vault, context: str, raw_vec: bytes | bytearray | memoryview) -> bytes:
    encoded = base64.b64encode(bytes(raw_vec)).decode("ascii")
    return vault.seal(context, encoded)


def open_vector_blob(vault: Vault, context: str, token: bytes) -> bytes:
    encoded = vault.open(context, token)
    if not isinstance(encoded, str | bytes | bytearray):
        raise VaultError("sealed_vector_payload_invalid")
    return base64.b64decode(encoded)


def try_open_vector_blob(vault: Vault, context: str, token: bytes | None) -> bytes | None:
    if not token:
        return None
    try:
        return open_vector_blob(vault, context, token)
    except Exception:
        return None


def decode_b64_vector(raw_b64: str | None) -> bytes | None:
    if not raw_b64 or not isinstance(raw_b64, str):
        return None
    try:
        decoded = base64.b64decode(raw_b64.strip(), validate=True)
    except Exception:
        return None
    return decoded if is_semantic_blob(decoded) else None


def lexical_overlap_norm(overlap: int, query_term_count: int, *, cap: int = 6) -> float:
    if query_term_count <= 0 or overlap <= 0:
        return 0.0
    return min(1.0, overlap / max(1, min(query_term_count, cap)))


def resolve_vector_similarity(
    entry_vec: bytes | bytearray | memoryview | None,
    *,
    semantic_query_vec: bytes | bytearray | memoryview | None = None,
    legacy_query_vec: bytes | bytearray | memoryview | None = None,
) -> tuple[float, bool]:
    if entry_vec is None:
        return (0.0, False)
    if is_semantic_blob(entry_vec):
        if semantic_query_vec is None:
            return (0.0, False)
        sim = cosine_similarity_blobs(semantic_query_vec, entry_vec)
        return (max(0.0, sim), True) if sim is not None else (0.0, False)
    if legacy_query_vec is None:
        return (0.0, False)
    sim = cosine_similarity_blobs(legacy_query_vec, entry_vec)
    return (max(0.0, sim), False) if sim is not None else (0.0, False)


def hybrid_score(
    vec_sim: float,
    lex_norm: float,
    *,
    used_semantic: bool = True,
    age_seconds: float = 0.0,
    recency_weight: float = 0.06,
    decay_seconds: float = DEFAULT_DECAY_SECONDS,
    heat: int = 0,
    heat_step: float = 0.005,
    heat_cap: int = 10,
) -> float:
    sim = max(0.0, float(vec_sim)) if math.isfinite(vec_sim) else 0.0
    lex = max(0.0, min(1.0, float(lex_norm))) if math.isfinite(lex_norm) else 0.0
    if used_semantic:
        base = max(sim, DEFAULT_SEMANTIC_WEIGHT * sim + DEFAULT_SEMANTIC_LEX_WEIGHT * lex)
    else:
        base = max(sim, DEFAULT_LEGACY_WEIGHT * sim + DEFAULT_LEGACY_LEX_WEIGHT * lex)
    if base <= 0.0:
        return 0.0
    recency_bonus = 0.0
    if recency_weight > 0.0 and decay_seconds > 0.0:
        age = max(0.0, float(age_seconds)) if math.isfinite(age_seconds) else 0.0
        recency_bonus = recency_weight * math.exp(-age / decay_seconds)
    heat_bonus = min(int(heat), int(heat_cap)) * heat_step if heat > 0 and heat_step > 0 else 0.0
    return min(1.0, max(0.0, base + recency_bonus + heat_bonus))
