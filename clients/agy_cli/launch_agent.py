"""Build a per-user macOS on-demand job. Does not register services or open ports."""

from __future__ import annotations

import argparse
import os
import plistlib
import re
from pathlib import Path

LABEL = "com.boiser.hakimi-memory-agy"


def definition(
    directory: Path, port: int = 12152, label: str = LABEL, launcher: Path | None = None
):
    if not 1024 <= port <= 65535 or not re.fullmatch(r"[a-zA-Z0-9.-]+", label):
        raise ValueError("invalid service options")
    directory = directory.resolve()
    worker_path = str(directory / "worker.py")
    if launcher is not None:
        prog_args = [str(launcher), worker_path]
    else:
        prog_args = ["/usr/bin/python3", "-I", "-B", worker_path]
    job = {
        "Label": label,
        "ProgramArguments": prog_args,
        "WorkingDirectory": str(directory / "work"),
        "EnvironmentVariables": {
            "HOME": str(Path.home()),
            "PATH": f"{Path.home()}/.local/bin:/opt/homebrew/bin:/usr/bin:/bin:/usr/sbin:/sbin",
            "LANG": "en_US.UTF-8",
        },
        "Sockets": {
            "AGY": {
                "SockType": "stream",
                "SockFamily": "IPv4",
                "SockNodeName": "127.0.0.1",
                "SockServiceName": str(port),
            }
        },
        "RunAtLoad": False,
        "KeepAlive": False,
        "ThrottleInterval": 1,
        "ProcessType": "Background",
        "Umask": 0o077,
    }
    if launcher is not None:
        job["AssociatedBundleIdentifiers"] = [label]
    return job


if __name__ == "__main__":
    os.umask(0o077)
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("directory", type=Path)
    ap.add_argument("plist", type=Path)
    ap.add_argument("--label", default=LABEL)
    ap.add_argument("--port", type=int, default=12152)
    ap.add_argument("--launcher", type=Path, default=None)
    args = ap.parse_args()
    folder = args.directory.resolve()
    for f in ["mac.key", "mac.pem", "ca.pem", "agy_task.py", "worker.py"]:
        if not (folder / f).is_file() or (folder / f).is_symlink():
            ap.error("missing or symlinked " + f)
    if (folder / "mac.key").stat().st_mode & 0o077:
        ap.error("mac.key must be private")
    launcher_path: Path | None = None
    if args.launcher is not None:
        if (
            not args.launcher.is_file()
            or args.launcher.is_symlink()
            or not os.access(args.launcher, os.X_OK)
        ):
            ap.error("launcher must be an executable regular file")
        launcher_path = args.launcher.resolve()
    (folder / "work").mkdir(mode=0o700, exist_ok=True)
    with args.plist.open("xb") as out:
        plistlib.dump(definition(folder, args.port, args.label, launcher=launcher_path), out)
