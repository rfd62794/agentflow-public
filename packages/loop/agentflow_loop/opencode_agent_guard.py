"""Filesystem-backed gates for the OpenCode agent lane (no network, no writes).

Worktree identity, the D2 model registry and the recorded smoke result all fail closed:
an absent, unreadable or mismatching file means "not allowed", never "allowed".
"""

from __future__ import annotations

import json
import os
import shutil
import stat
from pathlib import Path

SMOKE_REPO = "OpenCodeSmoke"
OK_SCOPES = frozenset({"ok", "allowed"})
FOREIGN_CONFIGS = ("opencode.jsonc", ".opencode")


def _reparse(path: Path) -> bool:
    """True for a symlink, or on Windows a junction / any reparse point."""
    try:
        if path.is_symlink():
            return True
        attrs = getattr(os.lstat(path), "st_file_attributes", 0)
        return bool(attrs & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400))
    except OSError:
        return True


def _same(left, right) -> bool:
    try:
        return os.path.normcase(os.path.abspath(str(left))) == \
            os.path.normcase(os.path.abspath(str(right)))
    except (TypeError, ValueError):
        return False


def resolve_worktree(settings, worktree):
    """(resolved worktree, live repo root, repo name, gitdir), or None when it is not a real one.

    A real worktree lives under a `.worktrees` directory, has no link or junction
    component below it, carries a `.git` FILE whose gitdir sits under
    `<live repo>/.git/worktrees/<name>` and points back at that `.git` file, and is not
    itself a live checkout. The repo name is the live checkout's directory name taken from
    that gitdir (the git common dir's parent), never guessed from the worktree's own name.
    """
    try:
        raw = Path(worktree)
        absolute = Path(os.path.abspath(str(raw)))
        resolved = raw.resolve(strict=True)
        parts = [p.lower() for p in absolute.parts]
        if ".worktrees" not in parts:
            return None
        anchor = len(parts) - 1 - parts[::-1].index(".worktrees")
        probe = Path(*absolute.parts[:anchor])
        for part in absolute.parts[anchor:]:
            probe = probe / part
            if _reparse(probe):
                return None
        if not _same(resolved, absolute):
            return None
        marker = resolved / ".git"
        if _reparse(marker) or not marker.is_file():
            return None
        first = marker.read_text(encoding="utf-8").splitlines()[0]
        if not first.startswith("gitdir:"):
            return None
        gitdir = Path(first.split(":", 1)[1].strip())
        if not gitdir.is_absolute():
            gitdir = resolved / gitdir
        gitdir = gitdir.resolve(strict=True)
        if gitdir.parent.name != "worktrees" or gitdir.parent.parent.name != ".git":
            return None
        live = gitdir.parent.parent.parent
        if not (live / ".git").is_dir():
            return None
        back = (gitdir / "gitdir").read_text(encoding="utf-8").strip()
        if not _same(Path(back).resolve(strict=False), marker):
            return None
        for known in (getattr(settings, "workspace", None), live):
            if known and _same(Path(known).resolve(strict=False), resolved):
                return None
        return resolved, live, live.name, gitdir
    except (OSError, IndexError, ValueError, TypeError):
        return None


def branch_of(gitdir: Path) -> str:
    try:
        text = (gitdir / "HEAD").read_text(encoding="utf-8").strip()
    except OSError:
        return "unknown"
    if text.startswith("ref: refs/heads/"):
        return text[len("ref: refs/heads/"):]
    return "detached"


def has_foreign_config(worktree: Path) -> bool:
    return any((worktree / name).exists() for name in FOREIGN_CONFIGS)


def cli_refusal(cli: str, windows: bool | None = None) -> str | None:
    """On Windows a .cmd/.bat shim re-parses the prompt through cmd.exe: only a real .exe runs."""
    if not (os.name == "nt" if windows is None else windows):
        return None
    resolved = cli if Path(cli).suffix else (shutil.which(cli) or "")
    if Path(resolved).suffix.lower() != ".exe":
        return "opencode cli must resolve to a .exe on Windows"
    return None


def _read_json(path: Path):
    try:
        # utf-8-sig: Windows PowerShell 5.1 writes these hand-made files with a BOM.
        return json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, TypeError, ValueError):
        return None


def _forms(model: str) -> set[str]:
    text = str(model or "")
    forms = {text}
    if "/" in text:
        forms.add(text.split("/", 1)[1])
    return forms


def load_registry(state_dir) -> tuple[set[str], set[str], bool]:
    """(refused ids, allowed ids, registry_readable) from `<state_dir>/opencode/`.

    `refused.json` is a list of ids; `models.json` carries rows with a `scope` of `ok`
    (D2's default) or `allowed`, or `refused`. Unreadable `models.json` is not readable.
    """
    refused: set[str] = set()
    allowed: set[str] = set()
    if not state_dir:
        return refused, allowed, False
    root = Path(state_dir) / "opencode"
    doc = _read_json(root / "models.json")
    readable = isinstance(doc, dict) and isinstance(doc.get("models"), list)
    if readable:
        for row in doc["models"]:
            if not isinstance(row, dict) or not isinstance(row.get("id"), str):
                continue
            if row.get("scope") == "refused":
                refused.add(row["id"])
            elif row.get("scope") in OK_SCOPES:
                allowed.add(row["id"])
    extra = _read_json(root / "refused.json")
    if isinstance(extra, list):
        refused |= {item for item in extra if isinstance(item, str)}
    return refused, allowed, readable


def registry_verdict(model: str, state_dir) -> str | None:
    """'refused', 'unknown' or None (listed as allowed and not refused)."""
    refused, allowed, readable = load_registry(state_dir)
    forms = _forms(model)
    if forms & refused:
        return "refused"
    if not readable or not (forms & allowed):
        return "unknown"
    return None


def smoke_recorded(state_dir, expected_sha: str) -> bool:
    """True only for a recorded PASS whose permission-config hash matches the current one."""
    if not state_dir:
        return False
    doc = _read_json(Path(state_dir) / "opencode" / "smoke.json")
    return (isinstance(doc, dict) and doc.get("pass") is True
            and isinstance(doc.get("cli_version"), str) and bool(doc["cli_version"].strip())
            and doc.get("config_sha256") == expected_sha)
