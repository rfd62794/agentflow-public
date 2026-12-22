"""The RepoMan grant: a repo-scoped subset of the Overseer's [delegate] envelope.

The Repo Manager seat (persona `repo-manager`, mail name `<agent>-<device>-repoman`)
sits just under the Overseer with power over ONE repo - or, with the wildcard
`repo = "*"`, over every repo (Robert 2026-10-14: "all repos are open"). That power is data, not
code: a `[[repoman_grant]]` table in the install's agentflow.toml, read per call
from AGENTFLOW_CONFIG exactly like [delegate] - deleting it revokes without a
restart, and every malformed path fails closed.

A wildcard grant covers any repo that is not protected (config.PROTECTED_REPOS is
checked first in refusal(), so "*" never reaches a protected repo). When an actor
holds both an exact-repo grant and a "*" grant, the exact one wins - its (possibly
narrower) actions apply, the wildcard is only the fallback.

A grant only ever NARROWS. refusal() can refuse, never allow: service.py runs it
IN ADDITION to the existing delegate-envelope checks on set_status, approve,
redispatch and mark_done, and safe_merge runs it on `agentflow merge`, so even a
grant listing "approve"/"done"/"dispatch"/"merge" leaves the overseer's rules
fully in force. Nothing here writes a grant - Robert or the overseer edits the
toml by hand (a live-config edit, backed up first); RepoMan has no code path to it.
"""

from __future__ import annotations

import os
import tomllib
from dataclasses import dataclass

from directive_queue_mcp import config

#: The only actions a grant may name. The original four stay byte-identical;
#: "status" covers set_status's intermediate targets (status_action below),
#: "dispatch" the public redispatch/dispatch entry points, "merge" the
#: `agentflow merge` surface (Robert 2026-11-18: full guarded authority on a
#: RepoMan's dedicated repo). A grant written before these existed still
#: parses - the new names simply fail closed for it like any unlisted action.
ACTIONS = ("draft", "queue", "approve", "done", "status", "dispatch", "merge")

#: `repo = "*"` in a grant means "any repo" (minus protected ones).
WILDCARD = "*"

#: The grant record's complete schema - power config parses exactly or not at all:
#: an unknown key is a typo that must refuse every RepoMan edge, never warn-and-ignore.
_GRANT_KEYS = frozenset({"actor", "repo", "actions", "granted_at", "granted_by"})


def is_repoman(actor: str) -> bool:
    """Is `actor` a RepoMan seat name? The `-repoman` suffix IS the seat - the
    persona's `actor: devin` frontmatter is only the queue-actor class."""
    return str(actor).endswith("-repoman")


@dataclass(frozen=True)
class Grant:
    actor: str
    repo: str
    actions: tuple[str, ...]
    granted_at: str
    granted_by: str


def find_grant(grants, repo: str):
    """The grant among `grants` covering `repo`: the exact-repo grant if there is
    one (it wins, so its narrower actions apply), else the "*" wildcard, else None.
    Callers pre-filter `grants` to one actor when that matters."""
    exact = next((g for g in grants if g.repo == repo), None)
    if exact is not None:
        return exact
    return next((g for g in grants if g.repo == WILDCARD), None)


def status_action(status: str) -> str:
    """The grant action a set_status target maps to.

    The four original verbs keep their own names - Queued -> Approved is the
    approve edge whatever surface writes it, and Done/Superseded are closes a
    "done" grant must still cover (mark_done's internal set_status calls re-run
    this same lookup, so a close can never ride a "status"-only grant). Every
    remaining target - the legal intermediate statuses In progress, Review and
    Blocked, and any unknown one - shares "status": the transition rules still
    refuse what a RepoMan's actor class could never write, so the capability
    only ever widens to edges already legal."""
    return {"Draft": "draft", "Queued": "queue", "Approved": "approve",
            "Done": "done", "Superseded": "done"}.get(status, "status")


def load(env: dict | None = None) -> tuple[list[Grant], str | None]:
    """(grants, problem): every [[repoman_grant]] table in AGENTFLOW_CONFIG, or the
    malformed reason. ([], None) when the file or the key is absent - no grant is
    not a problem. One bad table - an unknown key, a missing or non-string field,
    a non-list `actions`, an action outside ACTIONS, or a `repo` in
    config.PROTECTED_REPOS - makes the WHOLE file malformed: never partially honored.
    """
    env = os.environ if env is None else env
    cfg = config._config_path(env)
    if not cfg:
        return [], None
    try:
        with open(cfg, "rb") as handle:
            raw = tomllib.load(handle).get("repoman_grant")
    except (OSError, tomllib.TOMLDecodeError) as exc:
        return [], f"cannot read {cfg}: {exc}"
    if raw is None:
        return [], None
    if not isinstance(raw, list):
        return [], "repoman_grant must be an array of tables ([[repoman_grant]])"
    grants: list[Grant] = []
    for index, entry in enumerate(raw):
        if not isinstance(entry, dict):
            return [], f"repoman_grant #{index + 1} must be a table"
        unknown = sorted(set(entry) - _GRANT_KEYS)
        if unknown:
            return [], (f"unknown key(s) {', '.join(unknown)} in repoman_grant "
                        f"#{index + 1}; known keys are {', '.join(sorted(_GRANT_KEYS))}")
        missing = sorted(_GRANT_KEYS - set(entry))
        if missing:
            return [], (f"repoman_grant #{index + 1} is missing field(s) "
                        f"{', '.join(missing)}")
        if any(type(entry[key]) is not str
               for key in ("actor", "repo", "granted_at", "granted_by")):
            return [], f"repoman_grant #{index + 1} fields must be strings"
        actions = entry["actions"]
        if not isinstance(actions, list) or not all(type(a) is str for a in actions):
            return [], (f"repoman_grant #{index + 1} actions must be a list "
                        "of action names")
        not_actions = [a for a in actions if a not in ACTIONS]
        if not_actions:
            return [], (f"repoman_grant #{index + 1} actions {not_actions} are not "
                        f"grant actions ({', '.join(ACTIONS)})")
        if entry["repo"] in config.PROTECTED_REPOS:
            return [], (f"repoman_grant #{index + 1} names protected repo "
                        f"{entry['repo']}; protected repos can never be granted")
        grants.append(Grant(actor=entry["actor"], repo=entry["repo"],
                            actions=tuple(actions), granted_at=entry["granted_at"],
                            granted_by=entry["granted_by"]))
    return grants, None


def refusal(actor: str, repo: str, action: str, env: dict | None = None) -> str | None:
    """The refusal for a RepoMan attempting `action` on `repo` - None when allowed,
    or when `actor` is not a RepoMan at all (this module changes nothing for any
    other actor). For a RepoMan every path fails closed and names its clause."""
    if not is_repoman(actor):
        return None
    if repo in config.PROTECTED_REPOS:
        return (f"repoman.protected: {repo} is a protected repo; a RepoMan grant "
                "can never cover it")
    grants, problem = load(env)
    if problem is not None:
        return f"repoman.malformed: {problem}"
    mine = [g for g in grants if g.actor == actor]
    if not mine:
        return (f"repoman.no_grant: {actor} holds no [[repoman_grant]] in "
                "AGENTFLOW_CONFIG - Robert or the overseer writes grants, never RepoMan")
    grant = find_grant(mine, repo)
    if grant is None:
        return (f"repoman.scope: {actor} is granted for "
                f"{', '.join(g.repo for g in mine)}, not {repo} "
                f'(a grant with repo = "{WILDCARD}" would cover every repo)')
    if action not in grant.actions:
        scope = "all repos" if grant.repo == WILDCARD else repo
        return (f"repoman.action: {actor}'s grant on {scope} allows "
                f"{', '.join(grant.actions) or 'nothing'}, not {action!r}")
    return None
