"""The queue bookkeeping sweep's real seams: every git read and effect the
steps make, behind the one fakeable namespace ``default_seams`` builds (split
out of queue_bookkeeping.py to stay under the architecture size ratchet; the
names are re-imported there, so callers and tests are unchanged)."""

from __future__ import annotations

import subprocess
from pathlib import Path
from types import SimpleNamespace

from directive_queue_mcp import config as queue_config
from directive_queue_mcp import queue_block, store
from directive_queue_mcp import worktree as dq_worktree

from agentflow_loop.bookkeeping_tips import snapshot as remote_tips_snapshot

#: The tick's own queue actor (see queue_bookkeeping.ACTOR, which re-exports it).
ACTOR = queue_block.AUTO_RETRY_ACTOR


# --- the real seams ---------------------------------------------------------


def _repo_root(settings, repo) -> Path:
    """The repo's checkout under this install's workspace (the queue's
    WORKSPACE_ROOT when settings carries none)."""
    root = getattr(settings, "workspace", None) or queue_config.WORKSPACE_ROOT
    return Path(root) / repo


def _fetch(repo_root) -> str | None:
    """``git fetch`` each configured remote once - the freshness every remote-
    tracking measurement below needs. The first failure's error text is the
    return; None means every remote answered. Bounded by worktree.FETCH_TIMEOUT,
    the same ceiling every queue fetch carries."""
    for remote in queue_config.remotes_to_check(repo_root):
        try:
            got = store.git(repo_root, "fetch", remote,
                            timeout=dq_worktree.FETCH_TIMEOUT)
        except (OSError, subprocess.TimeoutExpired) as exc:
            return f"git fetch {remote}: {exc}"
        if got.returncode != 0:
            tail = (got.stderr or got.stdout or "").strip().splitlines() \
                or ["failed"]
            return f"git fetch {remote}: {tail[-1]}"
    return None


def _into_ref(repo_root, into: str) -> str | None:
    """The remote-tracking ref `into` is measured against: canonical's own
    copy when this checkout has one, else the first tracking ref any remote
    carries - never the bare local branch, which is exactly the stale-ref
    shape this sweep exists to stop mis-measuring."""
    canon = queue_config.canonical_remote_name(repo_root, repo_root.name)
    ref = canon and store.canonical_ref(repo_root, canon, into)
    if ref:
        return ref
    refs = store.remote_tracking_refs(repo_root, into)
    return refs[0] if refs else None


def _ahead(repo_root, branch: str, base_ref: str) -> int:
    """store.commits_beyond, except a failed `rev-list` raises instead of
    reading as 0 commits: the sweep then records the row as unmeasured (short
    TTL), never as a settled no-work answer cached for hours."""
    ref = store.resolved_branch_ref(repo_root, branch)
    got = store.git(repo_root, "rev-list", "--count", f"{base_ref}..{ref}")
    if got.returncode != 0:
        raise RuntimeError(f"git rev-list exited {got.returncode}: "
                           f"{(got.stderr or '').strip()[-120:]}")
    return int(got.stdout.strip() or 0)


def _tip_on_main(repo_root, branch: str, into: str) -> bool | None:
    """Is the branch's resolved tip on `into`'s first-parent chain - i.e. the
    branch never diverged (its tip IS a main commit)? None when the tip cannot
    be resolved at all (a deleted branch): divergence is then unprovable, and
    mark_done's own deleted-branch gates are the judge, not this sweep. The
    resolution is canonical-first, the same pick mark_done's _branch_tip makes."""
    canon = queue_config.canonical_remote_name(repo_root, repo_root.name)
    ref = (canon and store.canonical_ref(repo_root, canon, branch)) \
        or store.resolved_branch_ref(repo_root, branch)
    got = store.git(repo_root, "rev-parse", ref)
    tip = got.stdout.strip() if got.returncode == 0 else ""
    if not tip:
        return None
    return store.is_on_first_parent_chain(repo_root, tip, into)


def _read_text(path) -> str:
    """The directive file's current text, for the step (c) gate re-checks."""
    return Path(path).read_text(encoding="utf-8", errors="replace")


def _preflight_needs(text: str, repo: str) -> list:
    """preflight.needs on the directive's current text - [] when the block's
    sandbox needs are all declared now."""
    from directive_queue_mcp import preflight
    return preflight.needs(text, repo=repo)


def _gates_unmet(repo: str, state, workspace, file: str) -> list:
    """gates.unmet on the parsed row - [] when every declared Depends on is
    satisfied now."""
    from directive_queue_mcp import gates
    return gates.unmet(repo, state, workspace, file=file)


def _deps_unmet(repo: str, state, workspace, file: str) -> list:
    """The same Depends-on read through gates.offline_seams - step (d) is a
    local pass like (c): no fetches inside the tick, so a dep the local
    clone cannot prove merged reads unmet and the row is held, never
    silently treated as satisfied."""
    from directive_queue_mcp import gates
    return gates.unmet(repo, state, workspace, gates.offline_seams(),
                       file=file)


def _directive_lint(settings, path):
    """The approve path's lint for one directive file: the same
    directive_lint.lint(dispatch=True) call service._lint_error makes before
    an approve, so a Draft with error-level findings is held, never
    promoted."""
    from agentflow_loop import directive_lint
    workspace = getattr(settings, "workspace", None) \
        or queue_config.WORKSPACE_ROOT
    return directive_lint.lint(path, workspace_root=workspace,
                               dispatch=True)


def _inactive_repos(settings) -> frozenset:
    """Repo folder names the board marks parked/done/archived - the same
    workspace-registry read refill's candidate scan already makes."""
    from agentflow_loop import refill
    return refill._inactive_repos(settings)


def _send_mail(to: str, text: str):
    """The install's mail door (mailbox_relay.send_any) under the tick's
    actor - judgment.py's shape. Routing failures raise; callers fail-soft."""
    from agentflow_loop import mailbox_relay
    from directive_queue_mcp import mailbox_client
    block = mailbox_client.config_block()
    return mailbox_relay.send_any(
        mailbox_client.settings(block=block, actor=ACTOR), block, to, text,
        kind="fyi", topic="bookkeeping-repeat")


def default_seams(settings, deps) -> SimpleNamespace:
    """Every effect and git read the sweep makes, behind one fakeable
    namespace - the same shape safe_merge/admission use. The verbs are the
    deps seam's own: deps.service.mark_done (the call the overseer makes) and
    deps.set_status."""
    svc = getattr(deps, "service", None)

    def evidence(repo: str, file: str) -> tuple[str, str, str]:
        # The landed probe's own helper, not a second merge test: kind
        # "merged"/"unmerged"/"unknown" through service.merge_verdict.
        from agentflow_loop import tick as tick_mod
        return tick_mod._merge_evidence(deps, repo, file, "landed_sha")

    def mark_done(repo: str, file: str) -> dict:
        return svc.mark_done(repo, file, actor=ACTOR)

    def set_status(repo: str, file: str, status: str, expected: str,
                   *, note: str | None = None) -> dict:
        return deps.set_status(repo, file, status, expected, note=note)

    # Per-pass memos (default_seams is built once per sweep): within a pass the
    # repo's refs are fixed (fetched once up front), so the target/ref lookups
    # that every row of a repo repeats (several git calls each) are asked once.
    memo: dict = {}

    def once(key, fn):
        if key not in memo:
            memo[key] = fn()
        return memo[key]

    def evidence_row(d, repo: str, file: str) -> tuple[str, str, str]:
        """The merge verdict for a row already in hand: no `_find` re-scan and
        no per-row fetch (the pass fetched the repo's remotes once). The one
        remote evidence() would also have fetched - the canonical one, when it
        is not among remotes_to_check - is fetched here once per repo."""
        from agentflow_loop import tick as tick_mod
        root = _repo_root(settings, repo)
        canon = once(("canon", root), lambda: queue_config.canonical_remote_name(
            root, root.name))
        if canon and canon not in once(("rem", root),
                                       lambda: queue_config.remotes_to_check(root)):
            def fetch_canon():
                try:        # fail-soft like the per-row refresh it replaces
                    store.git(root, "fetch", canon, timeout=dq_worktree.FETCH_TIMEOUT)
                except (OSError, subprocess.TimeoutExpired):
                    pass
            once(("canon-fetch", root), fetch_canon)
        shim = SimpleNamespace(service=SimpleNamespace(
            merge_verdict=lambda r, f: svc.merge_verdict_for(d, refresh=False),
            landed_sha=getattr(svc, "landed_sha", None)))
        return tick_mod._merge_evidence(shim, repo, file, "landed_sha")

    return SimpleNamespace(
        repo_root=lambda repo: _repo_root(settings, repo),
        fetch=_fetch,
        tips=lambda root: remote_tips_snapshot(root),
        evidence_row=evidence_row if hasattr(svc, "merge_verdict_for") else None,
        done_target=lambda root, base: once(
            ("done", root, base), lambda: store.done_target(root, base)),
        into_ref=lambda root, into: once(
            ("into", root, into), lambda: _into_ref(root, into)),
        ahead=_ahead,
        tip_on_main=_tip_on_main,
        evidence=evidence,
        mark_done=mark_done,
        set_status=set_status,
        pid_alive=lambda pid, proc_started=None: deps.pid_alive(pid, proc_started),
        read_text=_read_text,
        preflight_needs=_preflight_needs,
        gates_unmet=_gates_unmet,
        send_mail=_send_mail,
        deps_unmet=_deps_unmet,
        directive_lint=lambda path: _directive_lint(settings, path),
        inactive_repos=lambda: _inactive_repos(settings),
    )
