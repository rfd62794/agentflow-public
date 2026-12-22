"""Transports for moving one spool transfer directory.

The transport interface copies the contents of one transfer directory to
another transfer directory. ``push`` and ``pull`` return the relative paths
they copied when the transport can know that locally; command transports return
an empty list because the external command does not machine-report copied
files. ``LocalDirTransport`` is the reference implementation: it resumes at
file granularity by skipping a destination file whose size and sha256 already
match, and every write goes through ``<name>.part`` before the final rename so
an interrupted copy never looks complete.

``CommandTransport`` only builds ``scp``/``rsync`` argument lists and passes
those lists to the runner injected by its caller. It has no subprocess use of
its own. SSH commands are non-interactive (``BatchMode=yes``) and rsync copies
use ``--partial``, so a missing key fails fast and an interrupted transfer can
be retried.
"""

from __future__ import annotations

import hashlib
import shlex
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Protocol, Sequence

CHUNK_SIZE = 1024 * 1024
Runner = Callable[[Sequence[str]], object]


class TransportError(ValueError):
    """A transport endpoint or command name is malformed."""


class Transport(Protocol):
    """The small interface every spool transport implements."""

    def push(self, source_root: str | Path, destination_root: str | Path) -> list[str]:
        """Copy the contents of ``source_root`` into ``destination_root``."""

    def pull(self, source_root: str | Path, destination_root: str | Path) -> list[str]:
        """Copy the contents of ``source_root`` into ``destination_root``."""

    def exists(self, path: str | Path) -> bool:
        """Whether an endpoint path exists."""


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while chunk := handle.read(CHUNK_SIZE):
            digest.update(chunk)
    return digest.hexdigest()


def _copy_file(source: Path, destination: Path) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True)
    partial = destination.with_name(destination.name + ".part")
    with source.open("rb") as src, partial.open("wb") as dst:
        while chunk := src.read(CHUNK_SIZE):
            dst.write(chunk)
    partial.replace(destination)


class LocalDirTransport:
    """Copy transfer trees between two local directories."""

    def _copy_tree(self, source_root: str | Path, destination_root: str | Path) -> list[str]:
        source = Path(source_root)
        destination = Path(destination_root)
        if not source.is_dir():
            raise TransportError(f"transfer source {source} is not a directory")
        copied: list[str] = []
        files = [path for path in source.rglob("*") if path.is_file()]
        for path in sorted(files, key=lambda p: p.relative_to(source).as_posix()):
            relative = path.relative_to(source).as_posix()
            target = destination.joinpath(*relative.split("/"))
            if target.is_file() and target.stat().st_size == path.stat().st_size \
                    and _sha256(target) == _sha256(path):
                continue
            _copy_file(path, target)
            copied.append(relative)
        return copied

    def push(self, source_root: str | Path, destination_root: str | Path) -> list[str]:
        return self._copy_tree(source_root, destination_root)

    def pull(self, source_root: str | Path, destination_root: str | Path) -> list[str]:
        return self._copy_tree(source_root, destination_root)

    def exists(self, path: str | Path) -> bool:
        return Path(path).exists()


def rsync_args(source_root: str | Path, destination_root: str | Path) -> list[str]:
    """The rsync argument list for copying one tree's contents."""
    source = str(source_root).rstrip("/\\") + "/"
    destination = str(destination_root).rstrip("/\\") + "/"
    return ["rsync", "--archive", "--checksum", "--partial",
            "--rsh=ssh -o BatchMode=yes", source, destination]


def scp_args(source_root: str | Path, destination_root: str | Path) -> list[str]:
    """The scp argument list for copying one tree's contents."""
    source = str(source_root).rstrip("/\\") + "/."
    return ["scp", "-r", "-o", "BatchMode=yes", source, str(destination_root)]


def _split_remote(path: str | Path) -> tuple[str, str] | None:
    text = str(path)
    host, separator, remote = text.partition(":")
    if not separator or len(host) == 1 or not host or not remote:
        return None                      # local path (including a Windows drive path)
    return host, remote


def _returncode(result: object) -> int:
    if result is None:
        return 0
    if isinstance(result, int):
        return result
    return int(getattr(result, "returncode", 1))


@dataclass
class CommandTransport:
    """A transport whose copy commands are executed only by an injected runner."""

    runner: Runner
    command: str = "rsync"

    def __post_init__(self) -> None:
        if self.command not in {"rsync", "scp"}:
            raise TransportError("command must be 'rsync' or 'scp'")
        if not callable(self.runner):
            raise TransportError("runner must be callable")

    def args_for(self, source_root: str | Path, destination_root: str | Path) -> list[str]:
        """The argument list a copy would pass to the runner."""
        if self.command == "rsync":
            return rsync_args(source_root, destination_root)
        return scp_args(source_root, destination_root)

    def _copy(self, source_root: str | Path, destination_root: str | Path) -> list[str]:
        self.runner(self.args_for(source_root, destination_root))
        return []

    def push(self, source_root: str | Path, destination_root: str | Path) -> list[str]:
        return self._copy(source_root, destination_root)

    def pull(self, source_root: str | Path, destination_root: str | Path) -> list[str]:
        return self._copy(source_root, destination_root)

    def exists(self, path: str | Path) -> bool:
        remote = _split_remote(path)
        if remote is None:
            return Path(path).exists()
        host, remote_path = remote
        args = ["ssh", "-o", "BatchMode=yes", host, f"test -e {shlex.quote(remote_path)}"]
        return _returncode(self.runner(args)) == 0
