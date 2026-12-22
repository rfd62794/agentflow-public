"""`agentflow claim` / `agentflow done`: the In-flight table as commands (spec C5).

`claim` inserts one row into the In flight table of the live checkout's STATUS.md,
commits just that file and pushes it to origin and each `[pulse] push_remotes` entry,
so the other install sees the claim within a minute. `done` removes the row the same
way. Both refuse to run anywhere but a `main` checkout - the table is shared state on
main, not something a worktree edits.
"""

from __future__ import annotations

import os
import subprocess
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

from agentflow_loop import pushing
from agentflow_loop.config import REPO_ROOT

_NO_WINDOW = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
STATUS_FILE = "STATUS.md"


class ClaimError(Exception):
    """A refused claim/done - the CLI prints the message and exits 1."""


def _git(repo, *args) -> tuple[int, str]:
    try:
        r = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True,
                           timeout=120, stdin=subprocess.DEVNULL, creationflags=_NO_WINDOW)
    except (OSError, subprocess.TimeoutExpired):
        return -1, ""
    return r.returncode, (r.stdout + r.stderr).strip()


def default_seams() -> SimpleNamespace:
    return SimpleNamespace(git=_git, push=pushing.push)


def _label(settings) -> str:
    return (getattr(settings, "collective", None) or {}).get("label") or settings.name


def _require_main(repo: Path, seams) -> None:
    code, out = seams.git(repo, "rev-parse", "--abbrev-ref", "HEAD")
    if code != 0:
        raise ClaimError(f"cannot tell the checkout's branch: {out or f'exit {code}'}")
    if out.strip() != "main":
        raise ClaimError(f"claims run on the live checkout, which must be on main; "
                         f"this checkout is on {out.strip()!r}")


def _cells(line: str) -> list[str]:
    return [c.strip() for c in line.strip().strip("|").split("|")]


def _is_separator(line: str) -> bool:
    cells = _cells(line)
    return line.strip().startswith("|") and bool(cells) \
        and all(c and set(c) <= set("-:") for c in cells)


def _inflight(path: Path) -> tuple[list[str], int]:
    """STATUS.md's lines and the index of the In-flight table's separator row."""
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        raise ClaimError(f"no STATUS.md at {path}")
    start = next((i for i, l in enumerate(lines) if l.strip().lower() == "## in flight"), None)
    if start is None:
        raise ClaimError("STATUS.md has no '## In flight' section")
    for i in range(start + 1, len(lines)):
        if lines[i].startswith("## "):
            break
        if _is_separator(lines[i]):
            return lines, i
    raise ClaimError("STATUS.md's In flight section has no table")


def _rows(lines: list[str], sep: int) -> list[tuple[int, str]]:
    """(line index, What cell) for each data row below the separator."""
    out = []
    for i in range(sep + 1, len(lines)):
        if not lines[i].strip().startswith("|"):
            break
        cells = _cells(lines[i])
        out.append((i, cells[0] if cells else ""))
    return out


def _remotes(settings) -> list[tuple[str, str | None]]:
    remotes = getattr(getattr(settings, "pulse", None), "push_remotes", ()) or ()
    return [("origin", None)] + [
        ((r.get("url") if isinstance(r, dict) else r),
         (r.get("gh_user") if isinstance(r, dict) else None))
        for r in remotes]


def _commit_and_push(settings, repo: Path, path: Path, lines: list[str], seams,
                     message: str, verb: str) -> str:
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    code, out = seams.git(repo, "commit", "--only", "-m", message, "--", STATUS_FILE)
    if code != 0:
        raise ClaimError(f"commit failed: {out or f'exit {code}'}")
    pushed, failed = [], []
    for url, gh_user in _remotes(settings):
        if not url:
            continue
        ok, detail = seams.push(repo, url, "HEAD:main", gh_user)
        (pushed if ok else failed).append(url if ok else f"{url}: {detail}")
    result = f"{verb}; pushed {', '.join(pushed)}" if pushed else verb
    if failed:
        result += f"; push failed ({'; '.join(failed)}) - the commit is local"
    return result


def claim(settings, what: str, branch: str | None = None, now: datetime | None = None,
          seams=None) -> str:
    """Add `| <what> | <label> | <branch or -> | claimed <date> |` to In flight, commit, push."""
    now = now or datetime.now()
    seams = seams or default_seams()
    repo = REPO_ROOT
    _require_main(repo, seams)
    path = repo / STATUS_FILE
    lines, sep = _inflight(path)
    if any(cell.lower() == what.strip().lower() for _, cell in _rows(lines, sep)):
        raise ClaimError(f"{what!r} is already in flight")
    label = _label(settings)
    row = f"| {what} | {label} | {branch or '-'} | claimed {now:%Y-%m-%d} |"
    lines.insert(sep + 1, row)
    return _commit_and_push(settings, repo, path, lines, seams,
                            f"In flight: {what} ({label})", f"claimed {what!r} as {label}")


def done(settings, what: str, now: datetime | None = None, seams=None) -> str:
    """Remove the In-flight row for `what`, commit, push."""
    now = now or datetime.now()
    seams = seams or default_seams()
    repo = REPO_ROOT
    _require_main(repo, seams)
    path = repo / STATUS_FILE
    lines, sep = _inflight(path)
    match = next((i for i, cell in _rows(lines, sep)
                  if cell.lower() == what.strip().lower()), None)
    if match is None:
        raise ClaimError(f"nothing in flight named {what!r}")
    label = _label(settings)
    del lines[match]
    return _commit_and_push(settings, repo, path, lines, seams,
                            f"In flight done: {what} ({label})", f"done {what!r} as {label}")
