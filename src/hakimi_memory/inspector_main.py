"""Standalone CLI entrypoint (`hakimi-memory-inspector`) for the Memory Inspector Hub."""

from __future__ import annotations

import argparse
import logging
from collections.abc import Sequence
from pathlib import Path

import uvicorn
from pydantic import SecretStr

from .config import Settings
from .inspector_app import create_inspector_app

log = logging.getLogger("hakimi_memory.inspector_main")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="hakimi-memory-inspector",
        description="Run the standalone Hakimi Memory Inspector & Diagnostics Hub.",
    )
    parser.add_argument(
        "--host",
        default=None,
        help="Bind host (default: HAKIMI_INSPECTOR_HOST or 127.0.0.1; never bind [::] publicly).",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=None,
        help="Bind port (default: HAKIMI_INSPECTOR_PORT or 12151).",
    )
    parser.add_argument(
        "--data-dir",
        type=Path,
        default=None,
        help="Override HAKIMI_MEMORY_DATA_DIR path containing owner.sqlite3 / world.sqlite3.",
    )
    parser.add_argument(
        "--env-file",
        type=Path,
        default=None,
        help="Optional .env file to load settings from.",
    )
    parser.add_argument(
        "--token",
        default=None,
        help="Override inspector auth token (prefer HAKIMI_INSPECTOR_TOKEN env var).",
    )
    parser.add_argument(
        "--log-level",
        default="info",
        choices=("debug", "info", "warning", "error"),
        help="Uvicorn log level (default: info).",
    )
    return parser


def load_settings_from_args(args: argparse.Namespace) -> Settings:
    kwargs: dict[str, object] = {}
    if args.env_file is not None:
        settings = Settings(_env_file=str(args.env_file))  # type: ignore[call-arg]
    else:
        settings = Settings()

    if args.host is not None:
        kwargs["inspector_host"] = str(args.host)
    if args.port is not None:
        kwargs["inspector_port"] = int(args.port)
    if args.data_dir is not None:
        kwargs["memory_data_dir"] = Path(args.data_dir)
    if args.token is not None:
        kwargs["inspector_token"] = SecretStr(str(args.token))
    # Standalone inspector runs diagnostics without spawning background archival/export workers.
    kwargs["background_workers_enabled"] = False
    return settings.model_copy(update=kwargs)


def main(argv: Sequence[str] | None = None) -> None:
    parser = build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    logging.basicConfig(
        level=getattr(logging, str(args.log_level).upper(), logging.INFO),
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    settings = load_settings_from_args(args)
    if not settings.effective_inspector_token:
        log.warning(
            "event=inspector_fail_closed reason=no_token_configured "
            "hint=set HAKIMI_INSPECTOR_TOKEN or HAKIMI_TOKEN_ADMIN"
        )
    app = create_inspector_app(settings, standalone=True)
    log.info(
        "event=inspector_starting host=%s port=%d data_dir=%s",
        settings.inspector_host,
        settings.inspector_port,
        settings.memory_data_dir,
    )
    uvicorn.run(
        app,
        host=settings.inspector_host,
        port=settings.inspector_port,
        log_level=args.log_level,
        access_log=False,
    )


if __name__ == "__main__":
    main()
