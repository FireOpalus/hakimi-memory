"""Uvicorn server CLI entrypoint for hakimi-memory (single or dual-port with Inspector)."""

from __future__ import annotations

import asyncio
import logging
import signal
import sys
from contextlib import suppress

import uvicorn

from .app import MemoryService, create_app
from .config import Settings
from .inspector_app import create_inspector_app

log = logging.getLogger("hakimi_memory.main")


async def serve_dual_servers(
    settings: Settings,
    *,
    service: MemoryService | None = None,
) -> None:
    """Run main API (memory_port) and Inspector Hub (inspector_port) sharing one MemoryService."""
    if settings.inspector_port == settings.memory_port:
        raise ValueError(
            f"inspector_port ({settings.inspector_port}) must differ from "
            f"memory_port ({settings.memory_port})."
        )

    svc = service if service is not None else MemoryService(settings)
    main_app = create_app(settings, service=svc)
    inspector_app = create_inspector_app(
        settings,
        service=svc,
        manage_service_lifecycle=False,
        standalone=False,
    )

    main_server = uvicorn.Server(
        uvicorn.Config(
            main_app,
            host=settings.memory_host,
            port=settings.memory_port,
            log_level="info",
            access_log=False,
        )
    )
    inspector_server = uvicorn.Server(
        uvicorn.Config(
            inspector_app,
            host=settings.inspector_host,
            port=settings.inspector_port,
            log_level="info",
            access_log=False,
        )
    )

    # Coordinate signal handling across both uvicorn Server instances in one event loop.
    main_server.install_signal_handlers = lambda: None  # type: ignore[method-assign]
    inspector_server.install_signal_handlers = lambda: None  # type: ignore[method-assign]

    loop = asyncio.get_running_loop()

    def _trigger_shutdown() -> None:
        main_server.should_exit = True
        inspector_server.should_exit = True

    installed_signals: list[signal.Signals] = []
    for sig in (signal.SIGINT, signal.SIGTERM):
        with suppress(NotImplementedError, RuntimeError):
            loop.add_signal_handler(sig, _trigger_shutdown)
            installed_signals.append(sig)

    log.info(
        "event=dual_server_starting memory=%s:%d inspector=%s:%d",
        settings.memory_host,
        settings.memory_port,
        settings.inspector_host,
        settings.inspector_port,
    )

    main_task = asyncio.create_task(main_server.serve(), name="hakimi-memory-api")
    insp_task = asyncio.create_task(inspector_server.serve(), name="hakimi-memory-inspector")
    try:
        done, pending = await asyncio.wait(
            {main_task, insp_task},
            return_when=asyncio.FIRST_COMPLETED,
        )
        # If either server exits (normal stop or bind failure), shut down the peer cleanly.
        _trigger_shutdown()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
        for task in done:
            exc = task.exception()
            if exc is not None:
                raise exc
    finally:
        for sig in installed_signals:
            with suppress(NotImplementedError, RuntimeError):
                loop.remove_signal_handler(sig)


def main(argv: list[str] | None = None) -> None:
    args = list(sys.argv[1:] if argv is None else argv)
    if args and args[0] == "migrate-self-v2":
        from .migrate_self_v2 import run_cli

        raise SystemExit(run_cli(args[1:]))

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    settings = Settings()
    if settings.inspector_enabled:
        asyncio.run(serve_dual_servers(settings))
        return

    app = create_app(settings)
    uvicorn.run(
        app,
        host=settings.memory_host,
        port=settings.memory_port,
        log_level="info",
        access_log=False,
    )


if __name__ == "__main__":
    main()
