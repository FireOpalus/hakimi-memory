"""Test the on-demand owner fallback on loopback with fresh two-party mTLS identities."""

from __future__ import annotations

import asyncio
import json
import socket
import ssl
from contextlib import asynccontextmanager, suppress

import pytest

from clients.agy_cli import pair
from clients.agy_cli.worker import tls_context
from hakimi_memory.pipeline.agy_bridge import MODEL, BridgeError, encode, receive
from hakimi_memory.pipeline.fact_extractor import FACT_JSON_SCHEMA
from hakimi_memory.pipeline.llm_router import LLMProviderError, LLMRouter
from tests.conftest import FakeLLMProvider

HELLO = {"type": "hello", "model": MODEL, "zone": "owner", "version": 1}


@pytest.fixture(autouse=True)
def identities(settings, tmp_path):
    folder = tmp_path / "certificates"
    pair.request(folder)
    pair.issue(folder, folder / "owner.csr")
    settings.agy_cli_tls_dir = folder
    settings.agy_cli_host = "127.0.0.1"
    settings.owner_llm_fallback = "agy_cli"
    return folder


@asynccontextmanager
async def active(settings, primary=None):
    fallback = FakeLLMProvider("vertex", responses=['{"profiles":[],"chronicles":[]}'])
    router = LLMRouter(settings, primary=primary, fallback=fallback)
    try:
        yield router, router.agy_bridge, fallback
    finally:
        await router.close()


@asynccontextmanager
async def worker(bridge, hello=HELLO, directory=None):
    incoming = asyncio.Queue()
    writers = []

    def connected(reader, writer):
        writers.append(writer)
        writer.write(encode(hello))
        incoming.put_nowait((reader, writer))

    ctx = tls_context(directory or bridge.directory)
    server = await asyncio.start_server(connected, "127.0.0.1", 0, ssl=ctx)
    bridge.port = server.sockets[0].getsockname()[1]

    class Stream:
        async def readline(self):
            self.reader, self.writer = await incoming.get()
            return await self.reader.readline()

        def write(self, msg):
            self.writer.write(msg)

    stream = Stream()
    try:
        yield stream, stream
    finally:
        server.close()
        for w in writers:
            w.close()
            with suppress(OSError, TimeoutError):
                await asyncio.wait_for(w.wait_closed(), 1)
        await asyncio.wait_for(server.wait_closed(), 1)


def call(router, text="{}"):
    return router.generate_json(
        zone="owner",
        system_prompt="fixture",
        user_prompt=text,
        job_id="internal-job-name",
        json_schema=FACT_JSON_SCHEMA,
    )


async def test_offline_keeps_owner_pending_without_sending_to_session_provider(settings):
    with socket.socket() as port:
        port.bind(("127.0.0.1", 0))
        settings.agy_cli_port = port.getsockname()[1]
        async with active(settings) as (router, bridge, vertex):
            assert router.status()["agy_cli"]["mode"] == "on_demand"
            with pytest.raises(LLMProviderError, match="agy_offline"):
                await call(router)
            assert not vertex.calls and bridge.failures == 1
            with pytest.raises(LLMProviderError, match="unknown_llm_zone"):
                await router.generate_json(zone="world", system_prompt="s", user_prompt="not a job")
            assert not vertex.calls


async def test_owner_failure_only_goes_to_agy_and_zone1_only_to_isolated_fallback(settings, caplog):
    primary = FakeLLMProvider(
        "hermes", responses=["monthly Google AI Ultra allowance PRIVATE_MARKER"]
    )
    async with (
        active(settings, primary) as (router, bridge, vertex),
        worker(bridge) as (reader, writer),
    ):
        group, resp = await router.generate_json(
            zone="session", system_prompt="x", user_prompt="group"
        )
        assert resp.provider == "vertex" and group["profiles"] == []
        waiting = asyncio.create_task(call(router, '{"part":1}'))
        request = await receive(reader, 1)
        assert request["type"] == "job" and request["prompt"] == '{"part":1}'
        assert "group" not in str(request) and "internal-job-name" not in str(request)
        writer.write(encode({"type": "result", "id": request["id"], "data": {"facts": []}}))
        answer, resp = await waiting
        assert answer == {"facts": []} and resp.used_fallback and resp.provider == "agy_cli"
        st = router.status()
        assert st["fallback_backend"] == f"agy_cli:{MODEL}"
        assert st["zone1_fallback_backend"].startswith("vertex:")
        assert st["summarizer_backend"] == st["fallback_backend"]
        assert st["last_primary_error"] == "hermes_monthly_allowance"
        assert (
            st["owner_fallback_calls"]
            == st["session_fallback_calls"]
            == st["agy_cli"]["successes"]
            == 1
        )
        assert st["fallback_calls"] == 2 and [c["user_prompt"] for c in vertex.calls] == ["group"]
        assert "PRIVATE_MARKER" not in str(st) + caplog.text


async def test_legacy_private_payload_masks_nested_escaped_credentials_before_forwarding(settings):
    secret = next(s for s in settings.configured_secrets() if len(s) > 8)
    pem = "-----BEGIN PRIVATE KEY-----\nSYNTHETIC_CONTENT\n-----END PRIVATE KEY-----"
    content = {"bullets": [{"excerpt": pem, "value": secret}], "valid_event_ids": ["ev1"]}
    async with active(settings) as (router, bridge, vertex), worker(bridge) as (r, w):
        task = asyncio.create_task(call(router, json.dumps(content)))
        msg = await receive(r, 1)
        assert "SYNTHETIC_CONTENT" not in msg["prompt"] and secret not in msg["prompt"]
        assert json.loads(msg["prompt"]) == {
            "bullets": [{"excerpt": "*" * len(pem), "value": "*" * len(secret)}],
            "valid_event_ids": ["ev1"],
        }
        w.write(encode({"type": "result", "id": msg["id"], "data": {"facts": []}}))
        await task
        assert not vertex.calls


async def test_valid_hermes_response_wins_even_if_text_mentions_allowance(settings):
    primary = FakeLLMProvider(
        "hermes", responses=['{"facts":[],"note":"monthly Google AI Ultra allowance"}']
    )
    async with active(settings, primary) as (router, bridge, vertex):
        data, resp = await call(router)
        assert resp.provider == "hermes" and not data["facts"]
        assert not vertex.calls and bridge.failures == 0


@pytest.mark.parametrize(
    "bad,code",
    [
        ({"data": {"facts": [{"topic": "no evidence"}]}}, "agy_invalid_output"),
        ({"data": {"facts": "bad"}}, "agy_invalid_output"),
        ({"error": "echo secret payload"}, "agy_worker_failed"),
        ({"error": "timeout"}, "agy_timeout"),
        ({"id": "wrong", "data": {"facts": []}}, "agy_invalid_message"),
        ({"type": "tool", "data": {"facts": []}}, "agy_invalid_message"),
    ],
)
async def test_bad_response_is_never_sent_to_vertex_or_written_to_status(settings, bad, code):
    async with active(settings) as (router, bridge, vertex), worker(bridge) as (r, w):
        task = asyncio.create_task(call(router))
        request = await receive(r, 1)
        w.write(encode({"type": "result", "id": request["id"], **bad}))
        with pytest.raises(LLMProviderError, match=code):
            await task
        assert "secret payload" not in str(router.status())
        assert bridge.failures == 1 and not vertex.calls


async def test_probe_no_inference_then_fresh_connections_each_job(settings):
    async with active(settings) as (router, bridge, vertex), worker(bridge) as (r, w):
        ping = asyncio.create_task(bridge.probe())
        assert await receive(r, 1) == {"type": "ping"}
        w.write(encode({"type": "pong"}))
        await ping
        assert bridge.successes == 0 and bridge.failures == 0
        for n in range(2):
            task = asyncio.create_task(call(router, str(n)))
            req = await receive(r, 1)
            assert req["prompt"] == str(n)
            assert bridge.status()["busy"] == 1
            w.write(encode({"type": "result", "id": req["id"], "data": {"facts": []}}))
            await task
            assert await r.reader.read() == b""
        assert bridge.successes == 2 and not vertex.calls


async def test_disconnect_does_not_retry_user_data_on_next_connection(settings):
    async with active(settings) as (router, bridge, vertex), worker(bridge) as (r, w):
        first = asyncio.create_task(call(router, "first"))
        await receive(r, 1)
        second = asyncio.create_task(call(router, "second"))
        await asyncio.sleep(0)
        assert bridge.status()["pending"] == 1
        r.writer.close()
        with pytest.raises(LLMProviderError, match="agy_disconnected"):
            await asyncio.wait_for(first, 2)
        msg = await receive(r, 1)
        assert msg["prompt"] == "second"
        w.write(encode({"type": "result", "id": msg["id"], "data": {"facts": []}}))
        await second
        assert not vertex.calls


async def test_cancellation_releases_waiters_and_limits_backlog(settings):
    async with active(settings) as (router, bridge, vertex), worker(bridge) as (r, w):
        first = asyncio.create_task(call(router))
        await receive(r, 1)
        waiting = [asyncio.create_task(call(router)) for _ in range(4)]
        await asyncio.sleep(0)
        assert bridge.status()["pending"] == 4
        with pytest.raises(LLMProviderError, match="agy_busy"):
            await call(router)
        for task in [*waiting, first]:
            task.cancel()
        await asyncio.gather(first, *waiting, return_exceptions=True)
        assert bridge.status()["pending"] == bridge.status()["busy"] == 0
        assert not vertex.calls


async def test_misidentified_worker_gets_no_prompt(settings):
    async with (
        active(settings) as (router, bridge, vertex),
        worker(bridge, {**HELLO, "zone": "session"}) as (r, w),
    ):
        with pytest.raises(LLMProviderError, match="agy_invalid_worker"):
            await call(router, "hidden")
        assert await r.readline() == b""
        assert not vertex.calls


async def test_unrelated_pair_rejected_and_missing_key_never_downgrades(settings, tmp_path):
    other = tmp_path / "foreign"
    pair.request(other)
    pair.issue(other, other / "owner.csr")
    async with active(settings) as (router, bridge, vertex), worker(bridge, directory=other):
        with pytest.raises(LLMProviderError, match="agy_tls"):
            await call(router)
        bridge.directory = tmp_path / "missing"
        with pytest.raises(LLMProviderError, match="agy_credentials"):
            await call(router)
        assert not vertex.calls


async def test_overlimit_frame_opens_no_connection(settings):
    with pytest.raises(BridgeError, match="input_limit"):
        encode({"task": "x" * 700000})
    async with active(settings) as (router, bridge, vertex):
        with pytest.raises(LLMProviderError, match="agy_input_limit"):
            await call(router, "原话" * 200000)
        assert not vertex.calls and bridge.failures == 1


def test_tls_server_requires_dedicated_client_certificate(identities):
    ctx = tls_context(identities)
    assert ctx.verify_mode == ssl.CERT_REQUIRED
    assert len(ctx.get_ca_certs()) == 1
    with pytest.raises(FileExistsError):
        pair.request(identities)
