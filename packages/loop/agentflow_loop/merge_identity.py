"""Who `agentflow merge` acts as - and who may never run it.

Every merge_log.jsonl line, every mark_done call and every posted safe-merge
comment carries an actor, and "cli" was never a real one. This resolves the
queue's own identity instead - DQ_ACTOR / AGENTFLOW_AGENT through
directive_queue_mcp.service.cli_actor, so `devin-overseer` and
`robert-claude-<install>` record themselves as themselves - and turns "cannot
say" into "unknown", which merge_defer refuses rather than merges.

A dispatched run is refused outright. devin_rules.json is no barrier here: it
grants no merge command, but a missing allow entry is one edit from gone, and
the delegated overseer gets `agentflow` through OVERSEER_EXTRA_ALLOW
legitimately. The refusal therefore lives on AGENTFLOW_DISPATCHED - the
variable the runner sets for every dispatched run and spawn_overseer strips
from the beat it launches, so only a real dispatch - never the overseer - is
refused.
"""

from __future__ import annotations

import os

from directive_queue_mcp import service as dq_service


def resolve_actor(env: dict | None = None) -> str:
    """The actor merge evidence records: the queue's own CLI resolution
    (DQ_ACTOR, AGENTFLOW_AGENT, the dispatched downgrade, robert-claude
    qualified by install name). "unknown" when it cannot say - a defer reason
    in merge_defer, never the old "cli"."""
    return dq_service.cli_actor(env) or "unknown"


def refuse_if_dispatched(env: dict | None = None) -> str | None:
    """The one-line refusal a dispatched run gets, else None. safe_merge.main
    checks this before resolving a repo, so a dispatched run makes zero gh/git
    calls, dry run or apply."""
    env = os.environ if env is None else env
    if env.get(dq_service.DISPATCHED_ENV):
        return ("dispatched runs never merge (AGENTFLOW_DISPATCHED is set); "
                "merge from an interactive session or the delegated overseer")
    return None


def repoman_refusal(actor: str, repo: str, env: dict | None = None) -> str | None:
    """The one-line refusal a RepoMan seat gets on `repo`, else None.

    The queue's own grant parser answers: a RepoMan (any `<agent>-<device>-repoman`
    actor) may run `agentflow merge` only on the repository its [[repoman_grant]]
    assigns, under the explicit "merge" action - protected, malformed, no_grant,
    scope and action clauses all apply verbatim, so a missing capability is an
    actionable refusal, never a silent pass. Every other actor is untouched:
    repoman_grants.refusal returns None for them, so the overseer's and Robert's
    merge surface is byte-identical to before (Robert 2026-11-18: full guarded
    authority on a RepoMan's dedicated repo)."""
    from directive_queue_mcp import repoman_grants
    return repoman_grants.refusal(actor, repo, "merge", env=env)
