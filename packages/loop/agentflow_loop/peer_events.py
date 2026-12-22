"""The peer-events log: POST /announce's record, and its readers.

`collective_serve.App._announce` appends every announced event to
`<state_dir>/peer-events.jsonl`, stamped with `received_at`; the file is the
whole contract - it is read back by `GET /head` (recent_events), and its
`main_advanced` entries let `agentflow news` and the pulse's behind-check say
"peer <install> is at <sha>, fetch <remote>" instead of judging a stale local
main (the 24-behind false red, 2026-09-23).

Events are transport: recording one never re-authors queue state. Every
machine-touching call sits behind a small seam so tests stay hermetic.
"""

from __future__ import annotations

import json
import os
import subprocess
import tempfile
import threading
from datetime import datetime
from pathlib import Path

EVENTS_FILE = "peer-events.jsonl"
KEEP = 500

# The kinds POST /announce accepts; anything else is a 400. The claim pair is
# emitted beside the advisory /claim lease so the event log shows same-install
# claim activity too - recording is still all a receiver does.
KIND_FIELDS = {
    "branch_published": ("branch", "sha", "remote"),
    "main_advanced": ("remote", "sha"),
    "status_changed": ("directive", "from", "to", "actor"),
    "claim_taken": ("directive", "actor"),
    "claim_refused": ("directive", "actor", "holder"),
}

_LOCK = threading.Lock()
_NO_WINDOW = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0


def _git(repo: Path, *args: str) -> tuple[int, str]:
    """(code, stdout) - the seam shape pulse/collective use; tests inject."""
    try:
        r = subprocess.run(["git", "-C", str(repo), *args],
                           capture_output=True, text=True, encoding="utf-8",
                           errors="replace", timeout=30,
                           stdin=subprocess.DEVNULL, creationflags=_NO_WINDOW)
    except (OSError, subprocess.TimeoutExpired):
        return -1, ""
    return r.returncode, r.stdout


def events_path(state_dir: Path) -> Path:
    return Path(state_dir) / EVENTS_FILE


def record(state_dir: Path, event: dict, *, keep: int = KEEP) -> dict | None:
    """Append `event` (plus a local `received_at`) to the log, bounded to the
    last `keep` lines. Returns the stored event; a filesystem failure returns
    None rather than taking the announce endpoint down with it."""
    stored = dict(event)
    stored["received_at"] = datetime.now().isoformat(timespec="seconds")
    line = json.dumps(stored, default=str)
    state_dir = Path(state_dir)
    try:
        with _LOCK:
            state_dir.mkdir(parents=True, exist_ok=True)
            path = events_path(state_dir)
            try:
                lines = path.read_text(encoding="utf-8").splitlines()
            except OSError:
                lines = []
            lines = lines[-(keep - 1):] + [line] if keep > 1 else [line]
            fd, tmp = tempfile.mkstemp(dir=state_dir, suffix=".tmp")
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as handle:
                    handle.write("\n".join(lines) + "\n")
                os.replace(tmp, path)
            except BaseException:
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
                raise
    except OSError:
        return None
    return stored


def recent(state_dir: Path, n: int = 20) -> list[dict]:
    """The last `n` events, oldest first; unparseable lines are dropped."""
    try:
        lines = events_path(state_dir).read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    out = []
    for line in lines[-n:]:
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if isinstance(event, dict):
            out.append(event)
    return out


def latest_per(state_dir: Path, kind: str, keys: tuple[str, ...]) -> list[dict]:
    """The newest event of `kind` per distinct `keys` tuple, in file order."""
    best: dict[tuple[str, ...], dict] = {}
    for event in recent(state_dir, KEEP):
        if event.get("kind") != kind:
            continue
        best[tuple(str(event.get(k) or "") for k in keys)] = event
    return list(best.values())


def main_ahead(repo: Path, state_dir: Path, git=None) -> list[dict]:
    """Recorded `main_advanced` events whose sha is not in this repo at all -
    one per announcing install, the newest each. A commit we do not even hold
    means every local judgment of main is made off a stale fetch or mirror.
    A sha we do hold is left alone: the ordinary behind count against the
    remote that carried it is then telling the truth."""
    git = git or _git
    out = []
    for event in latest_per(state_dir, "main_advanced", ("install", "repo")):
        sha = str(event.get("sha") or "").strip()
        ev_repo = str(event.get("repo") or "")
        if not sha or (ev_repo and ev_repo.lower() != Path(repo).name.lower()):
            continue
        code, _ = git(repo, "cat-file", "-e", f"{sha}^{{commit}}")
        if code != 0:
            out.append(event)
    return out


def ahead_lines(repo: Path, state_dir: Path, git=None) -> list[str]:
    """'<repo>: main is behind <remote>/main - peer <install> is at <sha>,
    fetch <remote>' for each main_ahead event. Carries " behind " and "/main"
    like pulse's own behind lines, so it gets the same fyi-under-auto-update /
    alert-without treatment."""
    lines = []
    for event in main_ahead(repo, state_dir, git):
        install = str(event.get("install") or "peer")
        sha = str(event.get("sha") or "")[:12]
        remote = str(event.get("remote") or "origin")
        lines.append(f"{Path(repo).name}: main is behind {remote}/main - "
                     f"peer {install} is at {sha}, fetch {remote}")
    return lines
