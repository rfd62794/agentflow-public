"""Who built the head a merge would land - the builder!=verifier check.

Builder != verifier was policy only (DELEGATION.md section 5): nothing
compared the two, so a verifier could stamp its own work. builder_of names
the builder the gate compares against the evidence's verifier:

- a queue row naming the branch: the actor of the row's last `-> Review`
  status-log transition (the run that produced the work);
- no row: the PR author's GitHub login, mapped to the owning
  [accounts.<name>] table when settings.accounts declares that login
  (github/gh_user/github_login/login), else the raw login;
- neither answers: None - a defer reason, never a pass.
"""

from __future__ import annotations

import re

_REVIEW_EDGE = re.compile(r"·\s*(?P<actor>[^·]+?)\s*·\s*[^·]*→\s*Review\b")
_LOGIN_KEYS = ("github", "gh_user", "github_login", "login")


def _account_of(login: str, settings) -> str | None:
    """The [accounts.<name>] table name whose declared logins include
    `login`, else None."""
    accounts = getattr(settings, "accounts", None) if settings is not None else None
    if not isinstance(accounts, dict):
        return None
    for name, entry in accounts.items():
        if isinstance(entry, str):
            if entry == login:
                return str(name)
            continue
        for key in _LOGIN_KEYS:
            value = entry.get(key) if isinstance(entry, dict) \
                else getattr(entry, key, None)
            if isinstance(value, str) and value == login:
                return str(name)
    return None


def row_builder(row_log) -> str | None:
    """The builder a queue row names (its last `-> Review` actor), with no
    login/account fallback - None when no row names one. merge_hold_clear
    uses only this: every PR's author login is the same shared account, so
    the fallback cannot tell which agent built it."""
    actor = None
    for line in row_log or []:
        m = _REVIEW_EDGE.search(str(line))
        if m:
            actor = m.group("actor").strip()
    return (actor.split(" (")[0] or None) if actor else None   # "(delegated)" rides along


def builder_of(view: dict, row_log, settings) -> str | None:
    """The builder identity, or None when nothing names it."""
    actor = row_builder(row_log)
    if actor:
        return actor
    author = view.get("author") if isinstance(view, dict) else None
    login = str((author or {}).get("login") or "")
    if not login:
        return None
    return _account_of(login, settings) or login


def account_of(login: str, settings) -> str | None:
    """Public name for _account_of: the account a login maps to, else None."""
    return _account_of(login, settings) if login else None
