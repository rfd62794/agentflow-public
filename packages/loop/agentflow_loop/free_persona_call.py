"""The native free lane as a specialist transport (persona upgrade 2, item C).

call_for(settings, kind) hands runner.call_model_for a prompt -> text
callable backed by agentflow_free.client.ask, so a `model: free` definition
can run without a `claude -p` spec or a devin harness. One ask per call, no
retry loop: the first 402/429/refusal ends the run and the client's own
provider fall-through is the only rotation.

guard() runs first on every prompt: free_egress.egress_text's scrub (token
shapes, the secrets_file's own path, home paths), then a hard refuse when
the scrubbed text names a repo in the install's protected set
(directive_queue_mcp.config.PROTECTED_REPOS, read the way
queue_health._protected_repos does) or any term in `[free] deny_terms` - on
a refuse nothing is sent.

Usage is recorded by client.ask itself (<state_dir>/free/usage.jsonl); this
adapter adds nothing to the ledger. No tools, no repo writes: the native
lane is advisory only.
"""

from __future__ import annotations

from typing import Callable

from agentflow_free import client
from agentflow_loop import free_egress


class FreeCallError(Exception):
    """The free lane could not produce an answer. RunnerError-compatible:
    it propagates out of runner.run's call_model as the run's failure."""


class FreeCallRefused(FreeCallError):
    """guard() refused the prompt - protected-repo or deny-term text.
    Nothing was sent."""


def _protected_repos() -> frozenset:
    try:
        from directive_queue_mcp import config as qconfig
        return frozenset(qconfig.PROTECTED_REPOS)
    except Exception:                                                    # noqa: BLE001
        return frozenset()


def _deny_terms(settings) -> list[str]:
    """`[free] deny_terms` - the install's own never-send list (employer,
    client, install-only markers; the code ships none)."""
    free = getattr(settings, "free", None) or {}
    terms = free.get("deny_terms") or []
    if not isinstance(terms, (list, tuple)):
        terms = [terms]
    return [str(t) for t in terms]


def guard(text, settings) -> str:
    """The scrubbed prompt safe to send, or FreeCallRefused: egress first,
    then a hard refuse when the scrubbed text names a protected repo or a
    deny_terms entry. Runs before client.ask - a refuse means nothing sent."""
    out = free_egress.egress_text(text, settings)
    for repo in _protected_repos():
        if repo and repo in out:
            raise FreeCallRefused(f"prompt names protected repo {repo!r}; not sent")
    for term in _deny_terms(settings):
        if term and term in out:
            raise FreeCallRefused("prompt names a [free] deny_terms entry; not sent")
    return out


def call_for(settings, kind) -> Callable[[str], str]:
    """One prompt -> text callable over client.ask: guard first, then a
    single ask; any (False, reason, meta) folds into FreeCallError - no
    retry, so the first 402/429/refusal ends the run."""
    from agentflow_loop import doctor

    def call(text: str) -> str:
        prompt = guard(text, settings)
        ok, answer, _meta = client.ask(
            getattr(settings, "free", None) or {}, prompt, kind=kind,
            settings=settings, read_secret=doctor.read_secret)
        if not ok:
            raise FreeCallError(f"free lane call failed for {kind}: {answer}")
        return answer

    return call
