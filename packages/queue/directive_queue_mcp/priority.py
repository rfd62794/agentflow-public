"""Priority bands: one derived value per directive.

Spec: docs/superpowers/specs/2026-09-22-priority-bands-design.md (the derivation table,
V1-V8) plus docs/superpowers/specs/2026-09-27-work-prioritization.md §4 (the order-linked
rule this module adds ahead of the priority-bands table's rule 4/5). Pure functions, no I/O
beyond what the caller passes in (a workspace root for order resolution) - band() takes
everything it needs as arguments so it stays unit-testable without a live filesystem in the
common case.

The `Parent` overload (work-prioritization.md §3) is deliberately only *resolved* here:
a caller passes `order_status`, a callable naming whether `Parent` hits a live
docs/orders/<slug>.md. Callers that never supply one get no order-linked band - a plain
sub-task Parent is indistinguishable from an order slug until somebody looks at the file,
and looking at the file is the materializer directive's wiring, not this module's.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime
from pathlib import Path

# One source of truth: the queue block's Priority row validates against the same
# tuple, and that check now lives in core (agentflow_core.domain.queue_block).
from agentflow_core.domain.queue_block import PRIORITY_BANDS as BANDS

BAND_RANK = {b: i for i, b in enumerate(BANDS)}   # urgent=0 ... low=3; lower sorts first

PRIORITY_REPOS = ("AgentFlow", "RFD_Memory_MCP")

# The only Finding kinds a generated directive's Policy row can carry (backlog.py's
# Finding(...) call sites, confirmed 2026-09-27) mapped onto docs/PRIORITIES.md's
# categories. Anything else (including a hand-written directive's absent Policy row)
# matches neither rule 3 nor rule 7 - see Priority_Bands_Core_Directive.md's "known
# gap" note: no broader kind signal exists this round.
_FIX_KINDS = frozenset({"failing-test", "skipped-test"})
_TESTS_OR_DIRECTION_KINDS = frozenset({
    "untested-module", "coverage-below-target", "missing-direction", "missing-roadmap",
})


def _policy_kind(policy: str | None) -> str | None:
    """The bare category off a `Policy` row, dropping a `:<kind>` qualifier
    (queue_block._SUBTASK_RE's shape - `subtask:tests` -> `subtask`, not one of the
    Finding kinds above and therefore never matches _FIX_KINDS/_TESTS_OR_DIRECTION_KINDS,
    which is correct: a sub-task's own kind is not a backlog Finding kind)."""
    if not policy:
        return None
    return policy.split(":", 1)[0]


def band(directive, *, order_status=None, pile_over_cap: Callable[[str], bool] | None = None,
         now=None) -> tuple[str, str]:
    """(band, reason). `directive` needs: .priority (the override, or None), .repo,
    .policy, .parent, .tier (repo tier off projects.yaml, or None if unknown),
    .family (repo family, or None - nothing populates this yet, see the directive's
    "second known gap"; kept readable here so a future caller can wire it in without
    another signature change). `order_status` is a callable
    `(parent: str) -> str | None` - the resolved Order's status if `directive.parent`
    names a live docs/orders/<slug>.md file in this directive's repo, else None
    (a plain sub-task Parent, or no Parent at all). Passed in rather than resolved here
    so band() stays a pure function over facts the caller already has to hand -
    order_scanner.scan_orders needs a workspace root and does real file I/O.
    `pile_over_cap` is a callable on the same pattern, `(repo: str) -> bool`: true
    when the repo's Review pile is at or over its wip cap, which starves the
    Policy-stamped (generated) rows in that repo to `low` until the pile drains.
    None - every existing caller - keeps today's answer exactly.
    """
    if getattr(directive, "priority", None) in BANDS:
        return directive.priority, f"override: {directive.priority}"

    tier = getattr(directive, "tier", None)
    if tier in ("archived", "cold", "external"):
        return "low", "tier floor"

    kind = _policy_kind(getattr(directive, "policy", None))
    if kind in _FIX_KINDS:
        return "high", "PRIORITIES #1: the floor"

    parent = getattr(directive, "parent", None)
    if parent and order_status is not None:
        status = order_status(parent)
        if status is not None and status not in ("shipped", "accepted", "returned"):
            return "high", f"order: {parent}"

    policy = getattr(directive, "policy", None)
    if policy:
        if pile_over_cap is not None and pile_over_cap(directive.repo):
            return "low", "repo Review pile at cap"
        if directive.repo in PRIORITY_REPOS:
            return "normal", "quality-floor work where it counts"
        return "low", "machine file"

    if tier == "parked":
        return "low", "parked"

    if kind in _TESTS_OR_DIRECTION_KINDS:
        return "normal", "PRIORITIES #2-3"

    return "normal", "default"


def unblocks_count(filename, all_directives) -> int:
    """How many of `all_directives` name `filename` in their `Depends on` row.

    A plain case-insensitive filename match, workspace-wide: Depends on entries
    are filenames, and nothing scopes the comparison to one repo. A
    `Repo:file.md` cross-repo token is not a bare filename and never matches.
    """
    name = str(filename or "").strip().lower()
    if not name:
        return 0
    count = 0
    for d in all_directives:
        for dep in getattr(d, "depends_on", None) or ():
            if str(dep).strip().lower() == name:
                count += 1
                break
    return count


def age_seconds(directive, now) -> float:
    """Seconds since the directive's first status-log entry - its creation stamp -
    the same "%Y-%m-%d %H:%M · ..." line shape tick.py:_auto_retry_cause parses.
    Falls back to the file's mtime when the log is empty or the first stamp does
    not parse, and to 0.0 when even the path cannot be stat'd (a scan object
    whose file is gone must not break a sort)."""
    log = getattr(directive, "queue_log", ()) or ()
    if log:
        stamp = str(log[0]).lstrip("- ").split(" · ", 1)[0].strip()
        try:
            when = datetime.strptime(stamp, "%Y-%m-%d %H:%M").replace(tzinfo=now.tzinfo)
            return max(0.0, (now - when).total_seconds())
        except ValueError:
            pass
    try:
        return max(0.0, now.timestamp() - directive.path.stat().st_mtime)
    except (AttributeError, OSError):
        return 0.0


def dispatch_key(directive, all_directives, now=None,
                 pile_over_cap: Callable[[str], bool] | None = None) -> tuple:
    """The (band, -unblocks_count, age_seconds) sort tuple work-prioritization.md
    §5 hands to both tick.queue_maintenance's candidate order and
    decisions.pending()'s tiebreak - one place assembles it so the call sites
    never re-derive the shape. `pile_over_cap` is band()'s own callable passed
    straight through; callers that never supply one get today's bands."""
    now = now or datetime.now()
    filename = getattr(getattr(directive, "path", None), "name", None)
    return (BAND_RANK[band(directive, pile_over_cap=pile_over_cap)[0]],
            -unblocks_count(filename, all_directives),
            age_seconds(directive, now))


def resolve_order_status(workspace_root, repo: str, parent: str | None) -> str | None:
    """The `Status` row of `docs/orders/<parent>.md` in `repo`, or None.

    The Parent-overload rule (work-prioritization.md §3): a `Parent` value that
    names an order file in the directive's own repo resolves to that order's
    status; one that names no order resolves to None (a plain sub-task parent,
    or no Parent at all - which directive file a non-order Parent means stays
    the caller's question, not this function's). An unreadable order file
    answers None, matching order_scanner's skip-on-OSError convention."""
    if not parent:
        return None
    from directive_queue_mcp import order_scanner      # lazy: order_file imports queue_block
    stem = str(parent)
    if stem.lower().endswith(".md"):
        stem = stem[:-3]
    for path in order_scanner.discover_order_files(Path(workspace_root) / repo):
        if path.stem.lower() == stem.lower():
            try:
                return order_scanner.parse_order_file(repo, path).status
            except OSError:
                return None
    return None


def order_resolver(workspace_root, repo: str):
    """band()'s `order_status` callable, bound to one repo's docs/orders/ dir."""
    return lambda parent: resolve_order_status(workspace_root, repo, parent)
