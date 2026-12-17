"""Owner-only, one-request mTLS connections to a socket-activated Mac worker."""

from __future__ import annotations

import asyncio
import json
import math
import secrets
import ssl
from contextlib import suppress
from pathlib import Path
from typing import Any

SERVER_NAME = "hakimi-agy-mac"
MODEL = "gemini-4-neon-xhigh"
LIMIT = 640 * 1024
PROTOCOL = 1
WORKER_ERRORS = {
    "cli_failed",
    "cli_error",
    "missing_agy",
    "cli_launch_failed",
    "unexpected_configuration",
    "unexpected_tool",
    "invalid_json",
    "inconsistent_output",
    "missing_fields",
    "invalid_output",
    "bad_stream",
    "input_limit",
    "invalid_schema",
    "incomplete",
    "output_limit",
    "timeout",
    "object_required",
    "duplicate_key",
    "worker_failed",
}


class BridgeError(Exception):
    """A stable diagnostic. Payload and provider output stay out of logs."""


def encode(data: dict) -> bytes:
    raw = json.dumps(data, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode()
    if len(raw) > LIMIT:
        raise BridgeError("agy_input_limit")
    return raw + b"\n"


async def receive(reader: asyncio.StreamReader, seconds: float) -> dict:
    line = await asyncio.wait_for(reader.readline(), timeout=seconds)
    if not line.endswith(b"\n") or len(line) > LIMIT + 1:
        raise BridgeError("agy_disconnected")
    row = json.loads(line)
    if not isinstance(row, dict):
        raise BridgeError("agy_invalid_message")
    return row


def matches(value: Any, schema: dict) -> bool:
    """Check the service's object, array and scalar schemas before accepting an answer."""
    kind = schema.get("type")
    if isinstance(kind, list):
        return any(matches(value, {**schema, "type": k}) for k in kind)
    if kind == "object":
        if not isinstance(value, dict) or any(k not in value for k in schema.get("required", ())):
            return False
        props = schema.get("properties", {})
        return all(
            matches(v, props[k]) if k in props else schema.get("additionalProperties") is not False
            for k, v in value.items()
        )
    if kind == "array":
        return isinstance(value, list) and all(matches(v, schema.get("items", {})) for v in value)
    if "enum" in schema and value not in schema["enum"]:
        return False
    if kind == "number":
        return type(value) is int or type(value) is float and math.isfinite(value)
    if kind == "integer":
        return type(value) is int
    if kind == "string":
        return isinstance(value, str)
    if kind == "boolean":
        return isinstance(value, bool)
    if kind == "null":
        return value is None
    return kind is None


def client_context(directory: Path) -> ssl.SSLContext:
    # No system roots, no local intermediary with access to the plaintext.
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    ctx.load_verify_locations(cafile=directory / "ca.pem")
    ctx.load_cert_chain(directory / "owner.pem", directory / "owner.key")
    return ctx


class OwnerBridge:
    """Bound the wait and serialize requests. Nothing is connected or polled at rest."""

    def __init__(self, timeout: float, *, host: str, port: int, directory: Path):
        self.host = host
        self.port = port
        self.directory = directory
        self.timeout = timeout
        self._gate = asyncio.Lock()
        self._waiting = 0
        self.successes = 0
        self.failures = 0
        self.last_error: str | None = None

    def status(self):
        return {
            "mode": "on_demand",
            "busy": int(self._gate.locked()),
            "pending": self._waiting,
            "successes": self.successes,
            "failures": self.failures,
            "last_error": self.last_error,
        }

    async def _exchange(self, packet: dict, deadline: float) -> dict:
        try:
            ctx = client_context(self.directory)
        except (ValueError, OSError):
            raise BridgeError("agy_credentials") from None
        try:
            async with asyncio.timeout(12):
                reader, writer = await asyncio.open_connection(
                    self.host,
                    self.port,
                    ssl=ctx,
                    server_hostname=SERVER_NAME,
                    ssl_handshake_timeout=10,
                    ssl_shutdown_timeout=2,
                    limit=LIMIT + 1,
                )
        except ssl.SSLError:
            raise BridgeError("agy_tls") from None
        except (OSError, TimeoutError):
            raise BridgeError("agy_offline") from None
        try:
            expected = {"type": "hello", "version": PROTOCOL, "model": MODEL, "zone": "owner"}
            if await receive(reader, 8) != expected:
                raise BridgeError("agy_invalid_worker")
            if packet["type"] == "job":
                remaining = int(deadline - asyncio.get_running_loop().time())
                if remaining < 10:
                    raise BridgeError("agy_timeout")
                packet["timeout"] = remaining - 5
            writer.write(encode(packet))
            await writer.drain()
            return await receive(reader, self.timeout)
        finally:
            writer.close()
            with suppress(OSError, TimeoutError):
                await asyncio.wait_for(writer.wait_closed(), 2)

    async def _send(self, packet: dict) -> dict:
        if self._waiting >= 4:
            raise BridgeError("agy_busy")
        try:
            async with asyncio.timeout(self.timeout) as timer:
                self._waiting += 1
                try:
                    await self._gate.acquire()
                finally:
                    self._waiting -= 1
                try:
                    return await self._exchange(packet, timer.when())
                finally:
                    self._gate.release()
        except TimeoutError:
            raise BridgeError("agy_timeout") from None
        except ssl.SSLError:
            raise BridgeError("agy_tls") from None
        except OSError:
            raise BridgeError("agy_disconnected") from None
        except (ValueError, RecursionError, OverflowError):
            raise BridgeError("agy_invalid_message") from None

    async def probe(self):
        """Manual health check only. No prompt, inference or generation metrics."""
        if await self._send({"type": "ping"}) != {"type": "pong"}:
            raise BridgeError("agy_invalid_message")

    async def generate(self, system: str, prompt: str, schema: dict | None) -> dict:
        request = {
            "type": "job",
            "id": secrets.token_hex(16),
            "system": system,
            "prompt": prompt,
            "schema": schema or {"type": "object"},
        }
        try:
            encode({**request, "timeout": 1200})
            reply = await self._send(request)
            if reply.get("id") != request["id"] or reply.get("type") != "result":
                raise BridgeError("agy_invalid_message")
            if "error" in reply:
                code = reply["error"]
                if not isinstance(code, str) or code not in WORKER_ERRORS:
                    code = "worker_failed"
                raise BridgeError("agy_" + code)
            obj = reply.get("data")
            if not isinstance(obj, dict) or not matches(obj, request["schema"]):
                raise BridgeError("agy_invalid_output")
        except BridgeError as exc:
            self.last_error = str(exc)
            self.failures += 1
            raise
        self.last_error = None
        self.successes += 1
        return obj
