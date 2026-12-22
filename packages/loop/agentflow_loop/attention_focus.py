"""The hard/hyper attention collapse (hyper-focus spec §2.2).

`agentflow_board.focus.order` is the soft half - family items first, nothing
dropped. At `hard`/`hyper` a second stage folds everything outside the family
into one count line per surface. One function, one wiring point
(`tick.decisions_pass`, which assembles the ranked decisions digest every
attention surface shares): brief lines, watch-feed rows and decisions rows are
all just lists with a `repo_of` extractor. At `off`/`soft` nothing changes -
the caller gates on `focus_state.current` before calling, and an empty
`focus_repos` is a straight pass-through here.
"""

from __future__ import annotations

from agentflow_board import focus

#: The one line every non-family item collapses into.
COLLAPSED = "{n} other item(s), unchanged - see agentflow queue"


def _members(focus_repos) -> set[str]:
    """The family as a set of repo names, whether passed as a set, list or comma string."""
    if isinstance(focus_repos, str):
        values = focus_repos.split(",")
    else:
        values = focus_repos or ()
    return {str(part).strip() for value in values
            for part in str(value).split(",") if str(part).strip()}


def collapse(items, repo_of, focus_repos) -> tuple[list, str | None]:
    """(family items ordered focus-first, collapsed line) for a ranked list.

    The ordering is `focus.order`'s own, never reimplemented: its output keeps
    only the family rows (which stay in the list's existing rank order), and
    the `n` others become one COLLAPSED line - `None` when nothing was
    excluded. Empty `focus_repos` (off/soft, or no family resolved) returns the
    items unchanged with no line.
    """
    items = list(items)
    repos = _members(focus_repos)
    if not repos:
        return items, None
    ordered = focus.order(items, repo_of, repos)
    wanted = {r.lower() for r in repos}
    family = [i for i in ordered if str(repo_of(i) or "").lower() in wanted]
    other = len(ordered) - len(family)
    return family, (COLLAPSED.format(n=other) if other else None)
