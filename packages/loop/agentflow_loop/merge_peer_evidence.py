"""A peer install's signed safe-merge comment as merge evidence.

The verify lane's stored report and the review step's stored verdict are the
normal evidence a merge needs. When a DIFFERENT install ran the suite, its
records live in ITS state dir - the only thing on this side is the
`safe-merge: verified <sha> - suite N passed, 0 failed` comment it posted on
the PR (ExampleScraper #22, 2026-10-10: the Tower's run was real and green
and the merge still deferred on "no stored verify report").

With the comment's author login in this install's trusted logins - the
`[accounts.*]` tables of agentflow.toml, surfaced as `settings.accounts` -
the comment stands in for the missing report: a synthetic report (tier
"peer-comment"). It is never the review - the gate still needs a reviewer's
verdict at the head (merge_review). The report is never written to state_dir:
it lives in MergeFacts for this one decision, so a pushed head invalidates it
on its own.

No logins configured means no peer evidence - the old deferral stands, and
that emptiness is the install's veto over the policy.
"""

from __future__ import annotations

import re

# `safe-merge: verified <sha> - suite <N> passed, <F> failed[, <K> skipped]`;
# the ".*/suite ->" span tolerates the report line's own arrow decoration. A
# scoped run discloses `tier=<t>` in place of `suite` (COLLABORATION.md 3a);
# group 2 captures it whole (`\S+`, so `test-only` is not cut to `test`).
_SAFE_RE = re.compile(
    r"safe-merge:\s*verified\s+([0-9a-fA-F]{7,40})\s*-\s*"
    r"(?:suite|tier=(\S+))\s+.*?(\d+)"
    r"\s+passed\s*,\s*(\d+)\s+failed(?:\s*,\s*(\d+)\s+skipped)?")

# The [accounts.<name>] keys a GitHub login can ride under; `gh_user` is the
# repo's established spelling (pulse.push_remotes, collective peers).
_LOGIN_KEYS = ("github", "gh_user", "github_login", "login")


def trusted_logins(settings) -> frozenset:
    """The GitHub logins this install's [accounts.*] tables declare, read
    through `settings` only - never the toml. Missing or empty -> an empty
    set, which makes report_from_comments answer None for every comment."""
    entries = []
    accounts = getattr(settings, "accounts", None) if settings is not None else None
    if isinstance(accounts, dict):
        entries += accounts.values()
    elif isinstance(accounts, (list, tuple, set)):
        entries += accounts
    else:
        entries += [getattr(settings, name, None) for name in ("claude", "devin")]
    logins = set()
    for entry in entries:
        if isinstance(entry, str):
            if entry:
                logins.add(entry)
            continue
        for key in _LOGIN_KEYS:
            value = (entry.get(key) if isinstance(entry, dict)
                     else getattr(entry, key, None))
            if isinstance(value, str) and value:
                logins.add(value)
    return frozenset(logins)


def _author(entry) -> tuple[str, str]:
    """(login, created_at) from an authors entry: a bare login string, a
    (login, created) pair, or a dict carrying login + created_at/createdAt."""
    if isinstance(entry, str):
        return entry, ""
    if isinstance(entry, dict):
        return (str(entry.get("login") or ""),
                str(entry.get("created_at") or entry.get("createdAt") or ""))
    if isinstance(entry, (list, tuple)) and entry:
        return str(entry[0] or ""), str(entry[1] if len(entry) > 1 else "")
    return "", ""


def report_from_comments(bodies, *, authors, head, trusted_logins,
                         repo=None, branch=None) -> dict | None:
    """The newest qualifying peer safe-merge comment as a synthetic verify
    report (tier "peer-comment", verifier = the comment's login), else None.

    Qualifying: the author login is trusted; the body carries
    `safe-merge: verified <sha> - suite <N> passed, 0 failed` (a trailing
    `, <K> skipped` is tolerated); <sha> is a >= 7-char prefix of `head`.
    A failed count other than 0, an untrusted login or a sha mismatch
    disqualifies that comment."""
    if not trusted_logins or not head:
        return None
    found = None
    for body, author in zip(bodies or [], authors or []):
        login, created_at = _author(author)
        if login not in trusted_logins:
            continue
        match = _SAFE_RE.search(body or "")
        if not match:
            continue
        sha = match.group(1)
        if int(match.group(4)) != 0 or len(sha) < 7 \
                or not str(head).startswith(sha):
            continue
        found = {"repo": repo, "branch": branch, "sha": head,
                 "outcome": "safe", "safe": True, "line": match.group(0),
                 "counts": {"passed": int(match.group(3)), "failed": 0,
                            "skipped": int(match.group(5) or 0)},
                 "tier": "peer-comment", "verifier": login,
                 # the tier the peer actually ran: a plain `suite` line is
                 # the full run; `tier=<t>` is that scoped tier (an unknown
                 # name stays as written and fails the declared-class floor)
                 "run_tier": match.group(2) or "full",
                 "checked_at": created_at,
                 "reasons": [], "conflicts": [], "new_failures": [],
                 "integrity": []}
    return found
