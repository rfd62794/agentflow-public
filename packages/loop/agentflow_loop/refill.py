"""The queue refills its own backlog: a repo with intent and no active work gets a Draft.

The direction-doc layer (`docs/DIRECTION.md` next steps) gives every repo a stated
next thing to do, and `directive_queue_mcp.scanner.refill_candidates` finds the
repos that have one but no active directive. This pass writes each such repo a
Draft stub - `docs/directives/Refill_PhaseNNN_<slug>.md` - so an empty queue
refills itself instead of waiting for a human to notice.

It deliberately stops at Draft. Draft -> Queued stays a gated human (or delegated)
decision: the queue refills its own *backlog*, never its own *authority*. The pass
never edits an existing file, writes at most `MAX_PER_RUN` stubs per tick, and
drafts a repo at most once a day (`state_dir/refill-seen.json`, next to
`pulse-seen.json`). Every stub it writes is reported as a finding - a refill that
happened silently would look like directives appearing from nowhere.
"""

from __future__ import annotations

import json
import os
import tempfile
from datetime import datetime
from pathlib import Path

from agentflow_loop import board, plugins
from agentflow_loop.backlog import SLUG_RE

SEEN_FILE = "refill-seen.json"
MAX_PER_RUN = 3          # at most this many stubs in one tick
_INACTIVE_TIERS = frozenset({"parked", "done", "archived"})


def _log(settings, line: str) -> None:
    from agentflow_loop import tick      # late: tick imports this module at the top
    tick._log(settings, line)


def _load_seen(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _save_seen(path: Path, seen: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, suffix=".tmp")
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(json.dumps(seen, indent=2, sort_keys=True) + "\n")
    os.replace(tmp, path)


def _inactive_repos(settings) -> frozenset:
    """Repo folder names the board marks parked/done/archived; empty when unreachable."""
    if not board.enabled(settings):
        return frozenset()
    try:
        from agentflow_board.model import Board
        out: set[str] = set()
        for project in Board.load(Path(settings.board_file)).projects():
            if project.tier in _INACTIVE_TIERS:
                out |= project.folders()
        return frozenset(out)
    except Exception as exc:
        _log(settings, f"refill: board unreadable, not excluding tiers: {exc}")
        return frozenset()


def _scan(workspace: Path, **kw):
    """The real candidate scan, imported late: the queue package reads its config
    from the environment at import time and cli._export_for_queue sets it first."""
    from directive_queue_mcp import scanner
    return scanner.refill_candidates(workspace, **kw)


def _slug(text: str) -> str:
    return SLUG_RE.sub("-", text.lower()).strip("-")[:60].strip("-") or "next-step"


def _stem(candidate) -> str:
    """`Refill_PhaseNNN_<slug>` - or plain `PhaseNNN_<slug>` when the repo's newest
    Done directive already follows the PhaseNNN_ naming convention."""
    slug = _slug(candidate.excerpt)
    if candidate.phase:
        prefix = "Phase" if candidate.phase_convention else "Refill_Phase"
        return f"{prefix}{candidate.phase}_{slug}"
    return f"Refill_{slug}"


def _suite_lookup(settings):
    """repo -> the install's declared suite command for it, or None.

    The stub's Verification names the repo's own suite when the policy knows it
    (`quality.checks.<repo>.suite` in backlog_policy.yaml - the same table
    write_directive reads for generated work orders); the lint is the fallback.
    """
    from agentflow_loop import backlog
    policy = backlog.load_policy(getattr(settings, "backlog_policy", None))
    return lambda repo: backlog._quality_check(policy, repo, "suite")


def _write_stub(repo_dir: Path, candidate, now: datetime,
                suite: str | None = None) -> Path:
    """Create the Draft stub. Create-only: a taken filename earns a -2, -3 suffix,
    never an overwrite - editing an existing directive is not this pass's job."""
    from directive_queue_mcp import queue_block as qb

    directives = repo_dir / "docs" / "directives"
    directives.mkdir(parents=True, exist_ok=True)
    stem = _stem(candidate)
    path, n = directives / f"{stem}.md", 2
    while path.exists():
        path = directives / f"{stem}-{n}.md"
        n += 1

    stamp = now.strftime("%Y-%m-%d %H:%M")
    block = qb.render(qb.QueueState(
        status="Draft", assigned_to="devin",
        log=(f"{stamp} · agentflow-tick · none → Draft — drafted by the queue refill pass",),
        phase=candidate.phase or None,
    ))
    title = candidate.excerpt[:80].rstrip()
    verify = (f"`{suite}` ends with 0 failed, 0 skipped - the repo's own suite, "
              "declared in the install's backlog_policy.yaml."
              if suite else
              "`uv run agentflow lint --new-only` exits 0 for this file - the "
              "expanded directive must add no new lint findings.")
    text = f"""# {title}

Drafted by the queue's refill pass from `docs/DIRECTION.md` - a starting point for
a human to scope, not a ready dispatch.

## Why this exists

The repo's direction doc names a next step and `docs/directives/` has no active
item, so the queue drafted this stub to hold the place. A scoping agent expands
it from the direction doc and the repo's own state before it is ever queued.

## The work

Read `docs/DIRECTION.md` (especially `## Next steps`) and the repo's current
state, then expand this stub into a scoped directive: what to change, the rules
for the run, and completion criteria a command can check.

> {candidate.excerpt}

## Completion criteria

- [ ] This stub is expanded into a scoped directive, or reported as a false positive.

## Verification

{verify}
"""
    path.write_text(text + "\n" + block + "\n", encoding="utf-8")
    return path


def run(settings, now: datetime, *, seams=None) -> dict:
    """One refill pass: Draft stubs for candidate repos, capped and debounced.

    `seams` is the test injection point: `candidates` replaces the workspace
    scan, `inactive` adds repo names to skip, `notify` replaces the notifier,
    `suite_for` replaces the policy's per-repo suite lookup.
    """
    seams = dict(seams or {})
    scan = seams.get("candidates") or _scan
    inactive = set(seams.get("inactive") or ()) | _inactive_repos(settings)
    try:
        candidates = scan(Path(settings.workspace),
                          protected=set(getattr(settings, "protected", ())),
                          inactive=inactive)
    except Exception as exc:
        _log(settings, f"refill: candidate scan failed: {exc}")
        return {"skipped": f"candidate scan failed: {exc}", "drafted": [], "findings": []}

    seen_path = settings.state_dir / SEEN_FILE
    seen = _load_seen(seen_path)
    today = now.strftime("%Y-%m-%d")

    drafted: list[str] = []
    findings: list[str] = []
    suite_for = seams.get("suite_for")            # tests inject; None resolves lazily
    for candidate in candidates:
        if len(drafted) >= MAX_PER_RUN:
            break
        if seen.get(candidate.repo) == today:
            continue                                # one draft per repo per day
        if suite_for is None:
            suite_for = _suite_lookup(settings)
        try:
            path = _write_stub(Path(settings.workspace) / candidate.repo, candidate, now,
                               suite=suite_for(candidate.repo))
        except OSError as exc:
            _log(settings, f"refill: could not draft for {candidate.repo}: {exc}")
            continue
        seen[candidate.repo] = today
        from directive_queue_mcp import scanner as _qscanner
        drafted.append(f"{candidate.repo}/{_qscanner.queue_name(path)}")
        findings.append(f"refill: drafted {path.stem} for {candidate.repo}")

    if drafted:
        _save_seen(seen_path, seen)

    notified = False
    if findings:
        try:
            notify = seams.get("notify")
            if notify is None:
                notify = plugins.build_notifier(settings).notify
            notified = notify("\n".join(findings)) == "sent"
        except Exception as exc:
            _log(settings, f"refill: notify failed: {exc}")

    summary = {"candidates": [c.repo for c in candidates], "drafted": drafted,
               "findings": findings, "notified": notified}
    _log(settings, f"refill {json.dumps(summary)}")
    return summary
