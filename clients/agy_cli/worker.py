#!/usr/bin/env python3
"""Handle one mutually authenticated request on a launchd socket, then exit."""

from __future__ import annotations

import ctypes
import os
import re
import signal
import socket
import ssl
import sys
from pathlib import Path

# Standalone installs keep the matching helper next to this file. A checkout
# uses the exact same runner as the discoverable Codex skill.
ROOT = Path(__file__).resolve().parent
HELPERS = (
    ROOT if (ROOT / "agy_task.py").is_file() else ROOT.parents[1] / "skills/agy-subagent/scripts"
)
sys.path.insert(0, str(HELPERS))
import agy_task  # noqa: E402

MAX_FRAME = 640 * 1024
HELLO = {"type": "hello", "version": 1, "model": agy_task.DEFAULT_MODEL, "zone": "owner"}


def invoke(request, workspace):
    token = request.get("id")
    if (
        request.get("type") != "job"
        or not isinstance(token, str)
        or not re.fullmatch("[a-f0-9]{32}", token)
    ):
        raise agy_task.TaskError("protocol")
    reply = {"type": "result", "id": token}
    try:
        if set(request) != {"type", "id", "system", "prompt", "schema", "timeout"}:
            raise agy_task.TaskError("protocol")
        seconds = request["timeout"]
        if type(seconds) is not int or not 5 <= seconds <= 1200:
            raise agy_task.TaskError("protocol")
        if not isinstance(request["prompt"], str):
            raise agy_task.TaskError("protocol")
        # Structured memory pipelines send static system rules and a JSON
        # document. Only the latter carries evidence. No arbitrary CLI options.
        material = agy_task.parse(request["prompt"])
        if not isinstance(material, dict):
            raise agy_task.TaskError("protocol")
        reply["data"] = agy_task.execute(
            request["system"], material, schema=request["schema"], timeout=seconds, cwd=workspace
        )
    except agy_task.TaskError as exc:
        reply["error"] = str(exc)
    except (ValueError, OSError, RecursionError):
        reply["error"] = "worker_failed"
    return reply


def receive(stream):
    data = stream.readline(MAX_FRAME + 2)
    if not data:
        raise EOFError
    if not data.endswith(b"\n") or len(data) > MAX_FRAME + 1:
        raise agy_task.TaskError("bad_frame")
    row = agy_task.parse(data)
    if not isinstance(row, dict):
        raise agy_task.TaskError("bad_frame")
    return row


def send(stream, row):
    data = agy_task.compact(row).encode()
    if len(data) > MAX_FRAME:
        raise agy_task.TaskError("too_long")
    stream.write(data + b"\n")
    stream.flush()


def serve(source, sink, workspace):
    send(sink, HELLO)
    request = receive(source)
    if request == {"type": "ping"}:
        send(sink, {"type": "pong"})
        return
    send(sink, invoke(request, workspace))


def activated_socket():
    """Take the single loopback listener held by macOS while the worker is idle."""
    libc = ctypes.CDLL(None)
    fds = ctypes.POINTER(ctypes.c_int)()
    count = ctypes.c_size_t()
    if libc.launch_activate_socket(b"AGY", ctypes.byref(fds), ctypes.byref(count)):
        raise agy_task.TaskError("socket_missing")
    try:
        if count.value != 1:
            raise agy_task.TaskError("socket_count")
        return socket.socket(fileno=fds[0])
    finally:
        libc.free(fds)


def tls_context(directory):
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    ctx.load_cert_chain(str(directory / "mac.pem"), str(directory / "mac.key"))
    ctx.load_verify_locations(cafile=str(directory / "ca.pem"))
    ctx.verify_mode = ssl.CERT_REQUIRED
    return ctx


def handle(conn, directory, workspace):
    conn.settimeout(8)
    with tls_context(directory).wrap_socket(conn, server_side=True) as channel:
        if ("DNS", "hakimi-owner") not in channel.getpeercert().get("subjectAltName", ()):
            raise agy_task.TaskError("wrong_client")
        with channel.makefile("rb") as source, channel.makefile("wb") as sink:
            serve(source, sink, workspace)


def main():
    os.umask(0o077)
    with activated_socket() as server:
        if server.getsockname()[0] != "127.0.0.1":
            raise agy_task.TaskError("not_loopback")
        server.settimeout(4)
        conn, peer = server.accept()
    with conn:
        if peer[0] != "127.0.0.1":
            return
        handle(conn, ROOT, ROOT / "work")


def stop(*_):
    raise SystemExit(0)


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, stop)
    try:
        main()
    except (OSError, EOFError, ValueError, agy_task.TaskError):
        # No diagnostics containing network bytes, account data or memory text.
        raise SystemExit(1) from None
