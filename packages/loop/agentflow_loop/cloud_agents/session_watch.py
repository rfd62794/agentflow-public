"""`agentflow cloud poll`: one beat over the open cloud rows (spec 1.5).

Reads runs.jsonl for `where == "cloud-devin"` rows whose session has no
closing row (runs.jsonl is append-only: a finished or dead session gets a
SECOND row with the same provider_session_id and a final_status), rebuilds
each CloudHandle, takes one poll_once step and acts on the outcome:

- `ingest`: the real branch probe (exists and ahead of base on the repo's
  canonical remote, via git subprocess calls) plus the contract verdict;
  the row moves to Review, or to Blocked on a failed run - never a pass.
- `dead`: dead.mark_dead's log line + exit record, the row Blocked, the
  closing row written.
- `post_reply`: no send-message endpoint exists (spec 1.5), so the canned
  reply is recorded beside the log - a second `blocked` then Blocks the row.
- `keep_polling`: nothing.

One run per beat - the overseer calls it; nothing here loops or sleeps.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from datetime import datetime
from pathlib import Path

from agentflow_loop.cloud_agents import (
    base_branch, dead, devin_adapter, ingest, lane, ledger, poll)
from agentflow_loop.cloud_agents import settings as cloud_settings
from agentflow_loop.cloud_agents.adapter import CloudHandle
from agentflow_loop.cloud_agents.http import UrllibClient

_GIT_TIMEOUT = 30
_FETCH_TIMEOUT = 60
_NO_WINDOW = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0

#: service.create's child-name shape: <parent stem>__<n>_<slug>_Directive.md.
_CHILD = re.compile(r"^.+__\d+_(?P<slug>.+)_Directive$", re.IGNORECASE)


def _git(root: Path, *args: str, timeout: float = _GIT_TIMEOUT):
    try:
        return subprocess.run(["git", "-C", str(root), *args],
                              capture_output=True, text=True, encoding="utf-8",
                              errors="replace", stdin=subprocess.DEVNULL,
                              creationflags=_NO_WINDOW, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired):
        return None


def probe(repo: str, branch: str, *, base: str | None = None) -> tuple[bool, bool]:
    """(exists, ahead): does the repo's canonical remote carry `branch`, and
    is it ahead of `base`? The branch is the cloud run's only transport
    (spec 3.5) - a missing or not-ahead branch is a failed run."""
    from directive_queue_mcp import config as queue_config
    root = Path(queue_config.WORKSPACE_ROOT) / repo
    remote = queue_config.canonical_remote_name(root, repo)
    if not remote:
        return False, False
    base = base or base_branch.default_branch(root)
    listed = _git(root, "ls-remote", "--heads", remote, branch)
    if listed is None or listed.returncode != 0 \
            or not listed.stdout.strip():
        return False, False
    # Fetch both refs into remote-tracking refs, then count commits on the
    # branch not yet on base - no checkout or prior fetch state needed.
    _git(root, "fetch", "-q", remote,
         f"+refs/heads/{branch}:refs/remotes/{remote}/{branch}",
         timeout=_FETCH_TIMEOUT)
    _git(root, "fetch", "-q", remote,
         f"+refs/heads/{base}:refs/remotes/{remote}/{base}",
         timeout=_FETCH_TIMEOUT)
    count = _git(root, "rev-list", "--count",
                 f"{remote}/{base}..{remote}/{branch}")
    try:
        ahead = int((count.stdout or "").strip()) > 0
    except (TypeError, ValueError, AttributeError):
        ahead = False
    return True, ahead


#: The injectable's default: bound before run() so run's `probe` parameter can
#: shadow the module function of the same name.
_PROBE = probe


def _slug(file: str) -> str:
    """The slug inside service.create's child filename; a bare stem passes
    through."""
    stem = Path(str(file)).stem
    match = _CHILD.match(stem)
    if match:
        return match.group("slug")
    return stem[: -len("_Directive")] if stem.endswith("_Directive") else stem


def _handle(row: dict) -> CloudHandle:
    """The CloudHandle a ledger row stands for: the row carries repo, file,
    log, started and the provider fields; slug/branch derive from the file's
    name exactly as spawn_live set them. A review row's branch is the PR's
    head branch the row itself recorded (directive/<slug> is the fallback
    for rows written before the pilot)."""
    slug = _slug(str(row.get("file") or ""))
    pr = row.get("pr")
    return CloudHandle(
        where=str(row.get("where") or "cloud-devin"),
        session_id=str(row.get("provider_session_id") or ""),
        url=str(row.get("provider_url") or ""),
        run_id=str(row.get("run_id") or ""),
        slug=slug,
        repo=str(row.get("repo") or ""),
        branch=str(row.get("branch") or f"directive/{slug}"),
        created_at=str(row.get("started") or ""),
        mode=str(row.get("mode") or "build"),
        pr=pr if isinstance(pr, int) and not isinstance(pr, bool) else None)


def _open(rows) -> list[dict]:
    """The first row of each cloud-devin session with no closing row."""
    groups: dict[str, list] = {}
    order: list[str] = []
    for i, row in enumerate(rows or ()):
        if row.get("where") != "cloud-devin":
            continue
        key = str(row.get("provider_session_id") or f"_row_{i}")
        if key not in groups:
            groups[key] = []
            order.append(key)
        groups[key].append(row)
    return [groups[k][0] for k in order
            if not any(r.get("final_status") for r in groups[k])]


def _log_path(settings, row: dict) -> Path:
    if row.get("log"):
        return Path(str(row["log"]))
    slug = _slug(str(row.get("file") or "session"))
    return Path(settings.dispatch_logs) / f"{row.get('repo')}_{slug}_cloud-devin.log"


def _canned_path(log_path: Path) -> Path:
    return Path(f"{log_path}.canned.json")


def _canned_sent(log_path: Path) -> bool:
    return _canned_path(log_path).is_file()


def _mark_canned(log_path: Path, now: datetime) -> None:
    """Persist the first blocked answer's canned reply - there is no
    send-message endpoint to post it through, so the marker is how the next
    beat knows the one allowed reply was used (spec 1.5)."""
    try:
        log_path.parent.mkdir(parents=True, exist_ok=True)
        _canned_path(log_path).write_text(
            json.dumps({"sent_at": now.isoformat(timespec="seconds"),
                        "reply": poll.CANNED_REPLY}) + "\n", encoding="utf-8")
        with open(log_path, "a", encoding="utf-8") as out:
            out.write(f"cloud-devin: canned reply posted [{poll.CANNED_REPLY}]\n")
    except OSError:
        pass


def _close(row: dict, handle: CloudHandle, log_path: Path,
           final_status: str, acus=None) -> None:
    """The session's closing ledger row: same provider_session_id plus a
    final_status - lane._live/_today's session dedup reads it as closed.
    `acus` is the provider's own figure or None (never a guessed zero)."""
    try:
        ledger.write_cloud_row(handle.repo, str(row.get("file") or handle.slug),
                               handle, log_path, provider="devin", live=True,
                               final_status=final_status, acus=acus)
    except RuntimeError as exc:
        print(f"cloud poll: ledger close refused: {exc}", file=sys.stderr)


def _block(set_status, row: dict, handle: CloudHandle, note: str) -> None:
    result = set_status(handle.repo, str(row.get("file") or handle.slug),
                        "Blocked", "In progress", branch=handle.branch,
                        note=note, actor="cloud-devin")
    if isinstance(result, dict) and "error" in result:
        print(f"cloud poll: {result['error']}", file=sys.stderr)


def run(settings, *, client=None, probe=None, set_status=None, now=None,
        dry_run: bool = False) -> int:
    """One beat. Returns 0; a missing key refuses the real HTTP path (a fake
    client in tests needs none)."""
    cfg = cloud_settings.load(settings)
    rows = lane._read_runs(settings)
    open_rows = _open(rows)
    if not open_rows:
        print("cloud poll: no open cloud-devin sessions")
        return 0
    key = devin_adapter.load_key(settings)
    org_id = devin_adapter.load_org_id(settings)
    if (key is None or org_id is None) and client is None:
        for row in open_rows:
            print(f"{row.get('file')}: open session "
                  f"{row.get('provider_session_id')} cannot be polled - "
                  "no Devin API key or org id in the key/secrets file")
        return 2
    adapter = devin_adapter.DevinAdapter(client or UrllibClient(), key or "-",
                                         org_id or "-")
    probe = probe if probe is not None else _PROBE
    if set_status is None:
        from directive_queue_mcp import service as queue_service
        set_status = queue_service.set_status
    now = now or datetime.now().astimezone()
    moved = 0
    for row in open_rows:
        handle = _handle(row)
        file = str(row.get("file") or handle.slug)
        log_path = _log_path(settings, row)
        outcome = poll.poll_once(
            handle, adapter, now=now, timeout_min=cfg.timeout_min,
            canned_reply_sent=_canned_sent(log_path))
        if (outcome.kind == "keep_polling" and handle.mode == "review"
                and outcome.status is not None
                and ingest.contract_verdict(
                    outcome.status.structured_output) is not None):
            # The pilot's completion rule (Robert, docs PR #1063): a review
            # session may never reach exit on its own - a schema-valid
            # structured_output IS completion, whatever the state says.
            outcome = poll.PollOutcome("ingest", status=outcome.status)
        if dry_run:
            cause = f" ({outcome.cause})" if outcome.cause else ""
            print(f"{file}: {handle.session_id} -> would {outcome.kind}{cause}")
            continue
        if outcome.kind == "keep_polling":
            print(f"{file}: {handle.session_id} still running")
            continue
        moved += 1
        if outcome.kind == "post_reply":
            _mark_canned(log_path, now)
            print(f"{file}: {handle.session_id} blocked; canned reply recorded")
        elif outcome.kind == "block_row":
            _block(set_status, row, handle,
                   f"cloud-devin session blocked again after the canned reply: "
                   f"{handle.url}")
            _close(row, handle, log_path, "blocked",
                   getattr(outcome.status, "acus", None))
            print(f"{file}: {handle.session_id} blocked twice -> Blocked")
        elif outcome.kind == "dead":
            final = (outcome.status.state
                     if outcome.status and outcome.status.state
                     else outcome.cause)
            dead.mark_dead(handle, outcome.cause, log_path=log_path, now=now,
                           final_status=final)
            _block(set_status, row, handle,
                   f"cloud-devin session died ({outcome.cause}): {handle.url}")
            _close(row, handle, log_path, final,
                   getattr(outcome.status, "acus", None))
            print(f"{file}: {handle.session_id} {outcome.cause} -> dead, "
                  "row Blocked")
        elif outcome.kind == "ingest":
            result = ingest.ingest(
                handle, outcome.status, probe=probe,
                set_status=lambda repo, _f, status, expected, **kw:
                    set_status(repo, file, status, expected, **kw),
                result_parser=ingest.contract_verdict,
                mode=handle.mode)
            _close(row, handle, log_path, "finished",
                   getattr(outcome.status, "acus", None))
            if handle.mode == "review":
                # A review session can outlive its verdict - archive puts it
                # to sleep so it stops spending (Robert's completion rule).
                try:
                    adapter.archive(handle)
                except Exception:                                # noqa: BLE001
                    pass
            print(f"{file}: {handle.session_id} finished -> {result}")
    return 0
