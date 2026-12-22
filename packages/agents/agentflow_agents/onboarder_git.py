"""Repo Onboarder phase 1: the git seam.

The scanner and the reference checker touch a repo only through ``GitReader``
pinned to a ref - ``ls_tree``, ``show``, ``log``, ``log_files`` - never a
working checkout. ``SubprocessGitReader`` implements it with ``git -C <repo>``
subprocesses (argument lists, never ``shell=True``): it reads the committed
tree, so uncommitted files, local databases and credentials in a working copy
are unreachable by construction.

``skip_reason`` lives here too: it is the other half of the read boundary.
Paths it names are listed in the report's ``skipped`` and never opened -
``GitReader.show`` is never called for them.
"""

from __future__ import annotations

import fnmatch
import os
import subprocess
from pathlib import Path
from typing import NamedTuple, Protocol

_NO_WINDOW = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0


class CommitRow(NamedTuple):
    """One commit as the seam reports it; log() returns newest first."""

    hash: str
    iso_date: str
    author: str
    subject: str


class GitReader(Protocol):
    """The only way the scanner touches a repo: git reads pinned to a ref."""

    def ls_tree(self, ref: str) -> list[str]:
        """Tracked paths at ref."""
        ...

    def show(self, ref: str, path: str) -> bytes:
        """The blob at ref:path."""
        ...

    def log(self, ref: str) -> list[CommitRow]:
        """Commit rows at ref, newest first."""
        ...

    def log_files(self, ref: str, limit: int) -> list[tuple[str, list[str]]]:
        """(commit hash, paths touched) for up to limit commits, newest first."""
        ...


class SubprocessGitReader:
    """GitReader over ``git -C <repo>`` subprocesses: argument lists, never a shell.

    Reads the committed tree at a ref, so uncommitted files, local databases
    and credentials in a working copy are unreachable by construction.
    """

    def __init__(self, repo_path: str | Path):
        self.repo_path = Path(repo_path)

    @staticmethod
    def _check_ref(ref: str) -> None:
        if ref.startswith("-"):
            raise ValueError(f"ref must not start with '-': {ref!r}")

    @staticmethod
    def _split_nul(out: bytes) -> list[str]:
        # errors="replace": JSON-safe; undecodable bytes become U+FFFD.
        return [t.decode("utf-8", "replace") for t in out.split(b"\0")]

    def _run(self, *args: str) -> bytes:
        return subprocess.run(
            ["git", "-C", str(self.repo_path), *args],
            check=True,
            capture_output=True,
            stdin=subprocess.DEVNULL,
            creationflags=_NO_WINDOW,
        ).stdout

    def ls_tree(self, ref: str) -> list[str]:
        self._check_ref(ref)
        try:
            out = self._run("ls-tree", "-r", "-z", "--name-only", ref, "--")
        except subprocess.CalledProcessError:
            return []
        return [p for p in self._split_nul(out) if p]

    def show(self, ref: str, path: str) -> bytes:
        self._check_ref(ref)
        return self._run("show", f"{ref}:{path}")

    def log(self, ref: str) -> list[CommitRow]:
        self._check_ref(ref)
        try:
            out = self._run("log", "--format=%H%x1f%aI%x1f%an%x1f%s", ref, "--")
        except subprocess.CalledProcessError:
            return []
        rows = []
        for line in out.decode("utf-8", "replace").splitlines():
            parts = line.split("\x1f", 3)
            if len(parts) == 4:
                rows.append(CommitRow(*parts))
        return rows

    def log_files(self, ref: str, limit: int) -> list[tuple[str, list[str]]]:
        if limit <= 0:
            return []
        self._check_ref(ref)
        try:
            out = self._run(
                "log", "-z", f"--max-count={limit}", "--format=%x01commit:%H",
                "--name-only", ref, "--",
            )
        except subprocess.CalledProcessError:
            return []
        rows: list[tuple[str, list[str]]] = []
        for tok in self._split_nul(out):
            tok = tok.lstrip("\n")
            if tok.startswith("\x01commit:"):
                rows.append((tok[8:].strip(), []))
            elif tok and rows:
                rows[-1][1].append(tok)
        return rows


# --- the skip list (directive 3c rule 2): listed, never read -----------------

_SKIP_BASENAMES = (
    ".env", ".env.*", "*.pem", "*.key", "id_rsa*", "*credential*",
    "*secret*", "*token*", "*.eml", "*.mbox", "*inbox*",
)
_SKIP_COMPONENTS = frozenset({"data", "secrets", "secret", "credentials"})


def skip_reason(path: str) -> str | None:
    """The rule that skip-lists a repo-relative path, or None. Case-insensitive."""
    parts = path.replace("\\", "/").split("/")
    for part in parts:
        if part.lower() in _SKIP_COMPONENTS:
            return f"path component '{part.lower()}'"
    base = parts[-1].lower()
    for pattern in _SKIP_BASENAMES:
        if fnmatch.fnmatchcase(base, pattern):
            return f"basename matches '{pattern}'"
    return None
