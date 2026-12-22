"""Which repos are the harness, what a blocker is, who may release a harness
row, and the external-first ordering. Pure functions - no I/O.

Robert's rule (2026-11-08): the harness serves external projects; work on the
harness itself (default `[harness] harness_repos = ["AgentFlow"]`) is low
priority unless it is a blocker. A row is a blocker when its `Priority` row is
`urgent` - set via the existing `set_priority <repo> <file> urgent` verb, never
a new band value (`queue_block.PRIORITY_BANDS` validates and a fifth value
would brick every older process reading the row, the same class of breakage
as a new config section).

Ordering is a stable rank: 0 for external repos and harness blockers, 1 for
other harness rows - the incoming order survives inside each rank.
"""

from __future__ import annotations

import re

DEFAULT_HARNESS_REPOS = ("AgentFlow",)

#: Status-log shape: `- 2026-11-08 08:36 · actor · A → B — note`. Same source
#: pattern as pulse_steps._APPROVED_RE, plus the actor group it lacks. The
#: HH:MM is optional: hand-written overseer entries are date-only
#: (`- 2026-11-24 · devin-tower-overseer · none → Approved — ...`), and with a
#: mandatory time they never matched, so those person approvals read as none
#: and the harness row stayed held (found live 2026-12-01, 8 rows).
_APPROVED_RE = re.compile(
    r"^-?\s*\d{4}-\d{2}-\d{2}(?: \d{2}:\d{2})?\s*·\s*(?P<actor>[^·]+?)\s*·\s*"
    r"[^·]*?→\s*Approved\b(?P<tail>.*)$")

#: A dispatch rollback writes `In progress → Approved — dispatch rolled back:
#: ...` as the dispatcher. It is bookkeeping, not an approval: skipped like an
#: auto-retry so it cannot shadow the person's approval behind it.
_ROLLBACK_PREFIX = "dispatch rolled back"


def _auto_retry_prefix() -> str:
    try:
        from agentflow_loop.pulse_steps import AUTO_RETRY_PREFIX
        return AUTO_RETRY_PREFIX
    except Exception:                                                # noqa: BLE001
        return "auto-retry 1/1:"


def harness_repos(settings) -> tuple:
    """`[harness] harness_repos`, default ("AgentFlow",); a malformed value
    (not a list/tuple of names) falls back to the default."""
    cfg = getattr(settings, "harness", None)
    raw = cfg.get("harness_repos", DEFAULT_HARNESS_REPOS) \
        if isinstance(cfg, dict) else DEFAULT_HARNESS_REPOS
    if not isinstance(raw, (list, tuple)):
        return DEFAULT_HARNESS_REPOS
    repos = tuple(str(r) for r in raw if str(r).strip())
    return repos or DEFAULT_HARNESS_REPOS


def is_harness_repo(settings, repo) -> bool:
    """`repo` is one of this install's harness repos (case-insensitive)."""
    name = str(repo or "").strip().lower()
    return bool(name) and any(name == str(r).strip().lower()
                              for r in harness_repos(settings))


def is_blocker(directive) -> bool:
    """The row's `Priority` row is `urgent` - the legal blocker mark."""
    return getattr(directive, "priority", None) == "urgent"


def rank(settings, directive) -> int:
    """0 for any non-harness repo and for a harness blocker; 1 for other
    harness rows."""
    if is_blocker(directive) or \
            not is_harness_repo(settings, getattr(directive, "repo", None)):
        return 0
    return 1


def order(items, settings, *, repo_of, priority_of) -> list:
    """Stable sort by rank: external projects and harness blockers first,
    incoming order kept within a rank. `repo_of`/`priority_of` adapt the item
    shape (a scanned directive, a lane Candidate, a request record)."""
    def key(item):
        if str(priority_of(item) or "") == "urgent" \
                or not is_harness_repo(settings, repo_of(item)):
            return 0
        return 1
    return sorted(items, key=key)


#: Actors that approve interactively but are in neither queue_block set: the
#: install-scoped Devin sessions (devin, devin-ide, devin-tower, devin-tower-
#: overseer, devin-home-overseer, devin-laptop-overseer ...) and an install's
#: Claude by its short name. Seen as `Queued -> Approved` authors in the repo's
#: git log and queue logs; Claude and Devin may both approve (CLAUDE.md).
EXTRA_PEOPLE = frozenset({"devin", "devin-ide", "agy", "claude", "claude-laptop", "claude-tower"})


def people() -> frozenset:
    """Actors whose `-> Approved` counts as a person approving: humans, the
    built-in and this install's [queue] delegates, and EXTRA_PEOPLE."""
    from directive_queue_mcp import queue_block as qb
    found = qb.HUMAN_ACTORS | qb.DELEGATE_ACTORS | EXTRA_PEOPLE
    try:
        found = found | qb.delegate_actors()
    except Exception:                                            # noqa: BLE001
        pass
    return found


def _is_person(actor, people_set) -> bool:
    """In the set, or an interactive devin-<install>[-overseer] session
    (never the `dispatcher`, tick or policy actors). A carried delegate stamp
    logs the actor as `<name> (delegated)` (queue_block renders it that way),
    so the suffix is stripped before either check - otherwise every
    overseer/devin-ide approval (Queued->Approved is human-only, so the stamp
    is always carried) fails both branches and the harness hold never
    releases."""
    actor = actor.removesuffix(" (delegated)")
    # Prefix matching is safe: the actor is read from the queue log, which only
    # check_transition-vetted writes reach, and a dispatched run's DQ_ACTOR is
    # downgraded to bare "devin" (service._scoped_actor) before it can write a
    # name shaped like this. The shape only widens WHO COUNTS AS A PERSON for the
    # harness hold, never what any actor may do.
    from directive_queue_mcp import queue_block as qb
    return (actor in people_set or actor in qb.OVERSEER_ACTORS
            or (actor.startswith(("devin-", "agy-", "claude-"))
                and actor.endswith(("-overseer", "-ide"))))


def approved_by_person(queue_log, people) -> bool:
    """True when the newest NON-auto `-> Approved` status-log entry was written
    by a person (an actor in `people`, or a devin-*-overseer session). Entries
    whose note starts with AUTO_RETRY_PREFIX are the tick's own retry and are
    skipped - the approval before them still stands, so a person-approved row
    that died and was retried stays released. An entry by agentflow-tick,
    backlog-policy, dispatcher or any other automated actor is not a person.
    No Approved entry -> False."""
    for entry in reversed(tuple(queue_log or ())):
        m = _APPROVED_RE.match(str(entry).strip())
        if not m:
            continue
        tail = m.group("tail") or ""
        note = tail.split("—", 1)[1].strip() if "—" in tail else ""
        if note.startswith(_auto_retry_prefix()) or note.startswith(_ROLLBACK_PREFIX):
            continue                        # the tick's retry / a dispatch rollback: look further back
        return _is_person(str(m.group("actor")).strip(), set(people))
    return False


def auto_work_allowed(settings, directive, people) -> bool:
    """May the machine dispatch or verify-sweep this row unattended? True for
    a non-harness repo, a blocker (`Priority: urgent`), or a row whose latest
    approval was a person's. Otherwise the harness row waits for a human or
    overseer approve (or an explicit `agentflow verify request`)."""
    return (not is_harness_repo(settings, getattr(directive, "repo", None))
            or is_blocker(directive)
            or approved_by_person(getattr(directive, "queue_log", ()) or (),
                                  people))
