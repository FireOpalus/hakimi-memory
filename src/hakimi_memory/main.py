"""Uvicorn server CLI entrypoint for hakimi-memory."""

from __future__ import annotations

import logging

import uvicorn

from .app import create_app
from .config import Settings


def main() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    settings = Settings()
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
