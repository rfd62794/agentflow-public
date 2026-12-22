"""The verify lane as the independent verifier for an overseer-authored PR
(Main_Red_Fast_Lane directive, item 4).

COLLABORATION.md §3a: "the builder never checks its own work" - and §3b calls
`agentflow verify` itself the checker: "It is code, not the builder." When
the PR's author is an overseer actor, no separate session exists to produce
a review verdict (the 2026-10-16 #906 deadlock), so the lane's own stored
report stands in as the independent verification.

The rule is exact and fails closed. ALL of:

- the author is an overseer actor: an `overseer` hyphen-token in a name
  declared in docs/identity/*.actors (power._own_overseers' token rule -
  never a substring match, never an undeclared name);
- the report is a verify-lane report: outcome/sha/checked_at present, and
  NOT a peer-comment verdict stub (a `verifier` field is a session's claim,
  possibly the author's own);
- the report's `sha` equals the PR head.

Anything ambiguous - a missing author, an undeclared name, a report for a
different sha, a session-produced record - is "not independent".

No longer consulted by the merge gate (the owner, 2026-12-09: tests never stand
in for review). merge_defer needs a reviewer's verdict for every PR, and
review_step.merge_eligible refuses a "verify-lane" verdict.
"""

from __future__ import annotations

import re
from pathlib import Path

_DISPATCHED_RE = re.compile(r"dispatched\s+(\S+)\s+on\s+(\S+)")
_ENTRY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}(?: \d{2}:\d{2})? · (.*?) · (.*)$")


def _declared(repo_root) -> set[str]:
    """Every actor name any install declares in docs/identity/*.actors; an
    unreadable root or directory is an empty set - ambiguity never grants."""
    root = repo_root
    if root is None:
        try:
            from agentflow_loop import config as loop_config
            root = loop_config.REPO_ROOT
        except Exception:                                            # noqa: BLE001
            return set()
    try:
        from directive_queue_mcp import identity
        files = sorted((Path(root) / "docs" / "identity").glob("*.actors"))
    except (OSError, ImportError):
        return set()
    names = set()
    for f in files:
        try:
            names |= identity.actors(Path(root), f.stem)
        except Exception:                                            # noqa: BLE001
            pass
    return names


def overseer_actor(author, *, repo_root=None) -> bool:
    """Is `author` an overseer actor: an `overseer` hyphen-token in a name
    docs/identity/*.actors declares."""
    return isinstance(author, str) and bool(author) \
        and "overseer" in author.split("-") \
        and author in _declared(repo_root)


def _lane_report(report) -> bool:
    """A stored report the verify lane wrote - never a peer-comment verdict
    stub or a session's own record (a `verifier` field names an actor, not
    the lane)."""
    if not isinstance(report, dict):
        return False
    if report.get("tier") == "peer-comment" or report.get("verifier"):
        return False
    return bool(report.get("sha")) and "outcome" in report \
        and "checked_at" in report


def independent(author, report, pr_head, *, repo_root=None) -> bool:
    """The exact rule: overseer actor AND a lane report AND report.sha ==
    pr_head. Anything ambiguous is not independent."""
    return overseer_actor(author, repo_root=repo_root) \
        and _lane_report(report) \
        and bool(pr_head) and str(report.get("sha")) == str(pr_head)


def lane_verdict(author, report, pr_head, *, repo_root=None) -> dict | None:
    """The MERGE verdict a lane report substitutes for an overseer-authored
    PR, or None. Only ever synthesized over a `safe` report - the existing
    merge_eligible gate still reads the result."""
    if not (isinstance(report, dict) and report.get("safe")):
        return None
    if not independent(author, report, pr_head, repo_root=repo_root):
        return None
    return {"verdict": "MERGE", "source": "verify-lane",
            "sha": report.get("sha"), "author": author}


def author_for(branch, directive_status) -> str:
    """The work's author per the directive row's status log: a dispatched
    run's `<assignee>-<install>` from its `dispatched <agent> on <install>`
    note, else the row's first (creation) actor. "" on any ambiguity - a
    non-directive branch, a broken seam, a blockless file."""
    if not branch or directive_status is None:
        return ""
    try:
        state = directive_status(branch)
    except Exception:                                                # noqa: BLE001
        return ""
    text = getattr(state, "text", "") or ""
    first_actor = ""
    for line in text.splitlines():
        m = _ENTRY_RE.match(line.lstrip("- ").strip())
        if not m:
            continue
        actor = m.group(1).replace("(delegated)", "").strip()
        dispatched = _DISPATCHED_RE.search(m.group(2))
        if dispatched:
            return f"{dispatched.group(1)}-{dispatched.group(2)}"
        if not first_actor and m.group(2).lstrip().startswith("none"):
            first_actor = actor
    return first_actor
