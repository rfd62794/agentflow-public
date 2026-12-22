"""`agentflow merge` - one gated, verified merge, right now, on whichever repo.

`agentflow merge-ready` (COLLABORATION.md section 3b) is the unattended overnight
sweep over every open PR on main; this command is the deliberate one-shot tool:
`agentflow merge <repo> <pr-or-branch>` resolves a single PR, a bare branch, or
an explicit list (comma-separated or repeated args), and with no ref at all it
delegates to `merge_ready.sweep` itself - called, not copied. The pieces are the
repo's own, composed in order:

- protected repos refuse outright (merge_ready.PROTECTED, the same tuple the
  sweep reads, checked before any gh/git call);
- a PR is held for Robert on the sweep's exact gates: draft, not based on
  --base, a `needs-robert:` comment, or merge_ready.hold_reason on its files;
- between those holds and the verify seam sits the deferral instinct
  (merge_defer.defer_reason): a PR must positively pass it - a moved or
  unverified head, a missing stored report or review verdict, a non-MERGEABLE
  PR, secrets-looking content, a deploy/publish or visual path, any failed
  lookup all defer it to Robert with a needs-robert comment (exit 4), so the
  tool never merges on "no objection found";
- evidence is a real verify.Report from verify.verify (the merged-tree suite in
  a throwaway worktree), and one line lands in <state_dir>/merge_log.jsonl
  BEFORE the merge runs - a crash between verify and merge still leaves what
  was verified against which head;
- the merge is `gh pr merge --merge --match-head-commit <head>` - the sweep's
  own two-step, duplicated line-for-line rather than contorting sweep's
  signature for a single PR: the head verify just merged must still be the head
  gh reported, then the merge is pinned to exactly that sha;
- a bare branch (no PR) merges by pushing the verified head onto the base -
  `git push origin <sha>:refs/heads/<base>` - only when that push is itself a
  fast-forward, checked by rfd_publish._is_ancestor itself;
- a reviewed head missing from the PR's remote (the 2026-09-25 failure mode:
  reviewed on forkcopy, the PR open against a diverged origin) is published as
  merge/<slug> through rfd_publish.publish_branch - gated, audited,
  fast-forward-only, never forced. Retargeting the PR's head ref
  (`gh pr edit --head`) stays manual - the tool reports it;
- serialization: one ref at a time; after every merge the base itself is
  re-verified (verify's own fetch=True re-reads it - no separate fetch step),
  and a red report stops the run with a "stopped" fix note in merge_log.jsonl;
- a merged branch a directive's queue row names is closed through
  directive_queue_mcp.service.mark_done - the caller-side gate every other Done
  path uses, never a direct queue-block write.

Dry run unless --apply (merge_ready's own convention): resolution and verify
always run for real - the suite IS the evidence - while comment/merge/push/
mark_done/log writes stay off.
"""

from __future__ import annotations

import fnmatch
import json
import re
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

from agentflow_loop.gh_rest import gh as _gh
from agentflow_loop import (core_close, default_base, evidence, merge_builder, merge_defer,
                            merge_defer_post, merge_hold_clear, merge_hold_rules,
                            merge_identity, merge_mirror, merge_peer_evidence,
                            merge_ready, merge_remotes, merge_review, rfd_publish)
from agentflow_loop import verify as verify_mod
from directive_queue_mcp import worktree as dq_worktree

LOG_NAME = "merge_log.jsonl"
Outcome = merge_ready.Outcome        # the same result shape the sweep prints

# merge_log.jsonl result values: "verified" is the pre-merge evidence line
# (verify.Report's head/base_sha/line, written before any side effect so a
# crash still leaves it), then "merged", "refused", "deferred" (handed to
# Robert with a needs-robert comment), "error", "published" (a merge/<slug>
# branch pushed, retarget manual) or "stopped" (red verify; the queue halts
# and rep.reasons ride in detail).


def log_path(settings) -> Path:
    return Path(settings.state_dir) / LOG_NAME


def _log(settings, *, actor, repo, pr=0, branch="", head="", base="main",
         base_sha="", result, line="", detail="", slug="", now=None) -> dict:
    """One JSONL line per merge event - refusals and stops included. The same
    append-only-never-fails style as rfd_publish._audit: the evidence record
    must never be the thing that breaks a merge run."""
    rec = {"timestamp": (now or datetime.now().astimezone()).isoformat(timespec="seconds"),
           "actor": actor or "", "repo": repo, "pr": pr, "branch": branch,
           "head": head or "", "base": base, "base_sha": base_sha or "",
           "result": result, "line": line or "", "detail": detail or "",
           "slug": slug or ""}
    if settings is None:
        return rec
    try:
        path = log_path(settings)
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "a", encoding="utf-8") as handle:
            handle.write(json.dumps(rec) + "\n")
    except OSError:
        pass
    return rec


# --- seams ---------------------------------------------------------------


def _evidence_rep(settings, repo_name, repo_root, git, *, head, base_sha):
    """A stored lane verdict reusable as the merge gate's evidence, or None.

    The verify lane already ran the merged-tree suite and pinned WHAT it ran:
    the record carries the exact head sha, the base sha it merged onto, the
    resulting merged_tree and the suite counts. Robert approved reusing a
    fresh stored verdict at the same head 2026-11-04.

    The pin is the head sha plus drift analysis: the head must match exactly
    and the record's suite must be green. An exact base-sha match accepts
    outright; when the base moved, the verdict still transfers iff the drift
    set avoids everything the suite exercised - the branch's own files, the
    package roots its tests run, and docs/directives for a repo-wide lint
    run. Anything else is bookkeeping or an unrelated package and the stored
    verdict stands; anything inside those paths and the real suite runs."""
    if settings is None or not head or not base_sha:
        return None
    path = Path(settings.state_dir) / "evidence" / f"{repo_name}__{head[:12]}.json"
    try:
        rec = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    suite = rec.get("suite") or {}
    if (rec.get("head") != head
            or int(suite.get("failures_total", 1) or 0)
            or not evidence.suite_is_clean(
                suite, rec.get("merged_tree"), rec.get("integrity"))):
        return None
    if rec.get("base") != base_sha:
        code, out = git(repo_root, "diff", "--name-only",
                        rec["base"], base_sha)
        if code != 0 or not _drift_clear(set(out.split()), rec, suite):
            return None
    line = (f"stored lane verdict: {int(suite.get('passed', 0))}p/0f/"
            f"{int(suite.get('skipped', 0))}s on merged tree "
            f"{str(rec.get('merged_tree') or '')[:12]} "
            f"({rec.get('by', '?')} {str(rec.get('at') or '')[:10]}, "
            f"tier={suite.get('tier', 'full')})")
    return SimpleNamespace(head=head, base_sha=base_sha, safe=True, line=line,
                           reasons=[], merged_tree=rec.get("merged_tree"))


def _drift_clear(drift, rec, suite) -> bool:
    """True when no path that moved on the base sits inside anything the
    stored suite run exercised. Protected: the branch's own scope files,
    every `packages/<pkg>` root appearing in the scope or the suite command,
    and docs/directives for a repo-wide `lint --all` run (it reads every
    directive, so a drifted one could flip the verdict). Queue bookkeeping
    and unrelated packages drift freely."""
    protected = set(rec.get("scope") or [])
    cmd = str(suite.get("cmd") or "")
    roots = {m.group(0) + "/" for p in list(protected) + [cmd]
             for m in [re.match(r"packages/[^/\s\"']+", p)] if m}
    if "lint" in cmd and "--all" in cmd:
        roots.add("docs/directives/")
    for path in drift:
        if path in protected:
            return False
        if any(path.startswith(root) for root in roots):
            return False
    return True


def default_seams(repo_root, settings=None, *, actor=None) -> SimpleNamespace:
    """Every effect this command has, behind one fakeable namespace - the same
    shape merge_ready.default_seams already uses, plus publish (rfd_publish's
    gated path) and mark_done (the queue's Done rule)."""
    def _verify(branch, base, remote="origin", fetch=True):
        return verify_mod.verify(repo_root, branch, base=base, remote=remote,
                                 baseline=True, fetch=fetch)

    def _publish(name, dry_run):
        if settings is None:
            return {"ok": False, "result": "refused",
                    "detail": "no install settings - no [publish] path on this install"}
        return rfd_publish.publish_branch(
            repo_root, settings, name, dry_run=dry_run,
            actor=actor or merge_identity.resolve_actor())

    def _mark_done(repo, filename):
        from directive_queue_mcp import service as dq_service
        return dq_service.mark_done(repo, filename, actor=actor)

    def _core_close(repo, filename, **core):
        # The merge path's close (Core_Merge_Closes_Row WP2): the reserved core
        # actor, after core_close's own merge_log evidence check.
        return core_close.close(repo_root, filename, settings=settings, **core)

    def _canonical():
        try:
            from directive_queue_mcp import config as dq_config
            return dq_config.canonical_remote_name(Path(repo_root), Path(repo_root).name)
        except Exception:                                                # noqa: BLE001
            return None

    return SimpleNamespace(
        gh=_gh,
        git=verify_mod._git,
        verify=_verify,
        diff=lambda number, slug=None: _gh(
            "pr", "diff", str(number), "--repo",
            slug or merge_ready.slug_of(repo_root) or ""),
        remotes=lambda: merge_remotes.github_remotes(repo_root, verify_mod._git),
        mirror=lambda remote, refspec: verify_mod._git(
            repo_root, "push", remote, refspec),
        directive_status=lambda branch: merge_ready._directive_state(repo_root, branch),
        remote_head=lambda ref: merge_ready._remote_head(repo_root, ref,
                                                         remote=_canonical()),
        canonical_remote=_canonical,
        publish=_publish,
        mark_done=_mark_done,
        core_close=_core_close,
        stored_verdict=lambda head, bsha: _evidence_rep(
            settings, Path(repo_root).name, repo_root, verify_mod._git,
            head=head, base_sha=bsha))


# --- repo and ref resolution ---------------------------------------------


def resolve_repo(name) -> Path | None:
    """<repo> as a checkout path, else a repo directory under the queue's
    WORKSPACE_ROOT - the same case-insensitive name match service._find_repo
    makes for a `repo` argument."""
    p = Path(str(name))
    if p.is_dir():
        return p.resolve()
    from directive_queue_mcp import config as dq_config, scanner
    for path in scanner.discover_repos(dq_config.WORKSPACE_ROOT):
        if path.name.lower() == str(name).lower():
            return path
    return None


def _remotes(git, repo_root) -> list[str]:
    code, out = git(repo_root, "remote")
    return out.split() if code == 0 else []


def _remote_branch_sha(git, repo_root, remote, branch) -> str:
    """The sha `<remote>/<branch>`'s tracking ref heads at; "" when absent."""
    code, out = git(repo_root, "rev-parse", "--verify", "-q", f"{remote}/{branch}")
    return out.split()[0] if code == 0 and out.split() else ""


def _has_commit(git, repo_root, sha) -> bool:
    code, out = git(repo_root, "rev-parse", "--verify", "-q", f"{sha}^{{commit}}")
    return code == 0 and bool(out.split())


def _directive_path(repo_root, branch) -> Path | None:
    """The docs/directives file whose queue-block Branch row is `branch`."""
    from directive_queue_mcp import scanner, store
    for path in scanner.discover_directive_files(Path(repo_root)):
        try:
            state = store.read_state(path)
        except Exception:                                                # noqa: BLE001
            continue                    # an unreadable row is not this branch's
        if (state.branch or "") == branch:
            return path
    return None


def _directive_for_branch(repo_root, branch) -> str | None:
    """The docs/directives filename whose queue-block Branch row is `branch`,
    else None - the lookup §4.7's mark_done hand-off needs."""
    from directive_queue_mcp import scanner
    path = _directive_path(repo_root, branch)
    return scanner.queue_name(path) if path is not None else None


def _directive_log(repo_root, branch) -> list:
    """The status-log lines of the queue row naming `branch` ([] when none) -
    merge_builder reads the `-> Review` actor out of them."""
    path = _directive_path(repo_root, branch)
    if path is None:
        return []
    try:
        return path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return []


def _ls_remote_head(git, repo_root, remote, branch):
    """The sha `refs/heads/<branch>` heads at on `remote`, asked of the
    remote directly: the sha, "" when the branch is absent there, None when
    the remote could not answer at all (a failed lookup - a defer)."""
    code, out = git(repo_root, "ls-remote", remote, f"refs/heads/{branch}")
    if code != 0:
        return None
    for line in out.splitlines():
        fields = line.split()
        if len(fields) == 2 and fields[1] == f"refs/heads/{branch}":
            return fields[0]
    return ""


def _resolve(repo_root, n, *, seams, expect_head=None, only_remote=None):
    """The merge_remotes Resolution for PR `n` through this checkout's
    GitHub remotes and the seams' gh; canonical comes from the seam."""
    remotes = getattr(seams, "remotes", None)
    remotes = remotes() if callable(remotes) else \
        merge_remotes.github_remotes(repo_root, seams.git)
    canonical = getattr(seams, "canonical_remote", None)
    canonical = canonical() if callable(canonical) else None
    return merge_remotes.resolve_pr(n, remotes, seams.gh,
                                    expect_head=expect_head,
                                    only_remote=only_remote,
                                    canonical=canonical)


def _target_line(slug, n, view, remote_names=()) -> str:
    """The `target:` line dry-run and apply print per PR, before any verify
    or merge work - the fork, head, branch and base the gate resolved."""
    names = ", ".join(remote_names) or "?"
    return (f"target: {slug}#{n} head {str(view.get('headRefOid') or '')[:12]} "
            f"branch {view.get('headRefName') or ''} "
            f"base {view.get('baseRefName') or ''} "
            f"\"{str(view.get('title') or '')[:70]}\" via {names}")


def _diff_for(seams, n, slug):
    """The PR diff on the RESOLVED fork: diff seams that accept a slug get
    it; one-argument fakes (tests, merge_ready's own) keep their contract."""
    seam = getattr(seams, "diff", None)
    if seam is None:
        return None
    try:
        return seam(n, slug)
    except TypeError:
        return seam(n)


def _candidate_table(res) -> str:
    """The ambiguity refusal's candidate listing, one row per fork that
    answered with the PR: slug, head sha12, branch, title."""
    lines = [f"PR #{res.n} exists on more than one fork:"]
    for c in res.candidates:
        lines.append(f"  {c['slug']}  head {str(c['head'])[:12]}  "
                     f"branch {c['branch']}  \"{str(c['title'])[:60]}\"")
    return "\n".join(lines)


def _deferred(repo_root, view, n, *, title, head, branch, base, reason, slug,
              apply, settings, seams, actor, now):
    """The shared defer tail: post the needs-robert note on apply (once per
    reason+actor), log deferred, return the outcome - used by the defer gate
    and by resolution/head refusals alike."""
    if apply:
        bodies = [(c.get("body") or "") for c in (view or {}).get("comments") or []]
        if not merge_defer_post.already_posted(bodies, reason, actor) \
                and not merge_defer_post.post(seams, slug, n, reason=reason,
                                              actor=actor):
            detail = "could not post the needs-robert note; not merged"
            _log(settings, actor=actor, repo=Path(repo_root).name, pr=n,
                 branch=branch, head=head, base=base, result="error",
                 detail=detail, slug=slug, now=now)
            return [Outcome(n, title, "error", detail)], False
        _log(settings, actor=actor, repo=Path(repo_root).name, pr=n,
             branch=branch, head=head, base=base, result="deferred",
             detail=reason, slug=slug, now=now)
    return [Outcome(n, title, "deferred", reason)], True


# --- the one-shot paths ---------------------------------------------------


def _publish_head(repo_root, *, n, title, branch, head, base, pr_remote,
                  apply, slug, settings, seams, actor, now,
                  facts=None, view=None):
    """The reviewed head isn't the PR remote's branch tip (tonight's case: the
    reviewed commits lived on forkcopy while the PR's same-named origin branch
    diverged). Publish it as merge/<slug> through the gated ff-only path, then
    verify THAT - never merge the unreviewed tip the PR still points at.
    Retargeting the PR is a manual `gh pr edit --head` step the report names."""
    repo_name = Path(repo_root).name
    if not _has_commit(seams.git, repo_root, head):
        for remote in _remotes(seams.git, repo_root):
            seams.git(repo_root, "fetch", "-q", remote)       # best effort, each remote
    if not _has_commit(seams.git, repo_root, head):
        detail = f"reviewed head {head[:12]} is on no remote here - cannot publish it"
        if apply:
            _log(settings, actor=actor, repo=repo_name, pr=n, branch=branch, head=head,
                 base=base, result="error", detail=detail, now=now)
        return [Outcome(n, title, "error", detail)], False
    mbranch = f"merge/{dq_worktree.slugify(title or branch)}"
    if apply:
        code, out = seams.git(repo_root, "update-ref", f"refs/heads/{mbranch}", head)
        if code != 0:
            detail = f"could not point {mbranch} at {head[:12]}: {out.strip()[:120]}"
            _log(settings, actor=actor, repo=repo_name, pr=n, branch=branch, head=head,
                 base=base, result="error", detail=detail, now=now)
            return [Outcome(n, title, "error", detail)], False
        res = seams.publish(mbranch, False)                 # ff-only or refused - never forced
        if not res.get("ok"):
            detail = f"publish {mbranch}: {res.get('detail', 'refused')}"
            _log(settings, actor=actor, repo=repo_name, pr=n, branch=mbranch, head=head,
                 base=base, result="refused", detail=detail, now=now)
            return [Outcome(n, title, "refused", detail)], False
        seams.git(repo_root, "fetch", "-q", pr_remote)
        base_sha = _remote_branch_sha(seams.git, repo_root, pr_remote, base)
        stored = getattr(seams, "stored_verdict", None)
        rep = stored(head, base_sha) if stored is not None else None
        if rep is None and facts is not None:
            from agentflow_loop import verify_cloud_evidence
            rep = verify_cloud_evidence.merge_rep(
                settings, seams, repo_name, repo_root, head=head,
                base_sha=base_sha, facts=facts, view=view, branch=branch,
                remote=pr_remote, base=base)
        if rep is not None:
            print(f"merge: #{n} stored verdict at {head[:12]} satisfies the "
                  f"gate for {mbranch} ({rep.line})", flush=True)
        else:
            print(f"merge: #{n} verifying published {mbranch} merged onto "
                  f"{base} (full suite)", flush=True)
            rep = seams.verify(mbranch, base, remote=pr_remote)
        if not rep.safe:
            detail = f"{mbranch} published but not safe on {base}: " \
                     + "; ".join(rep.reasons)[:240]
            _log(settings, actor=actor, repo=repo_name, pr=n, branch=mbranch, head=head,
                 base=base, base_sha=rep.base_sha, result="stopped",
                 detail=detail, now=now)
            return [Outcome(n, title, "not safe", detail)], False
        detail = (f"published {mbranch} @ {head[:12]} (verified safe on {base}); "
                  f"retarget manually: gh pr edit {n} --repo {slug} --head {mbranch}")
        _log(settings, actor=actor, repo=repo_name, pr=n, branch=mbranch, head=head,
             base=base, base_sha=rep.base_sha, result="published",
             line=rep.line, detail=detail, now=now)
        return [Outcome(n, title, "published", detail)], True
    # dry run: nothing is pushed, so verify the reviewed head where it already
    # lives - the remote whose same-named branch is exactly it.
    src_remote = next((r for r in _remotes(seams.git, repo_root)
                       if _remote_branch_sha(seams.git, repo_root, r, branch) == head), None)
    if src_remote:
        rep = seams.verify(branch, base, remote=src_remote)
        verdict = rep.line if rep.safe else "NOT SAFE: " + "; ".join(rep.reasons)[:240]
    else:
        verdict = "verify skipped - the head is a commit no remote branch names"
    detail = (f"head {head[:12]} is not the tip of {pr_remote}/{branch}; would publish "
              f"{mbranch} via `agentflow publish branch`, then retarget manually: "
              f"gh pr edit {n} --repo {slug} --head {mbranch}. {verdict}")
    return [Outcome(n, title, "would publish", detail)], True


def _merge_pr(repo_root, n, *, base, apply, resolution, settings, seams, actor,
              now):
    repo_name = Path(repo_root).name
    res = resolution
    if res.error:
        return [Outcome(n, "", "error", res.error)], False
    if res.defer:
        if res.candidates:
            print(_candidate_table(res), flush=True)
        return _deferred(repo_root, res.view, n, title="", head="", branch="",
                         base=base, reason=res.defer, slug=res.slug, apply=apply,
                         settings=settings, seams=seams, actor=actor, now=now)
    slug = res.slug
    raw = seams.gh("pr", "view", str(n), "--repo", slug, "--json",
                   "number,title,headRefName,headRefOid,baseRefName,isDraft,comments,files,"
                   "mergeable,author,body,labels")
    if raw is None:
        return [Outcome(n, "", "error", "gh pr view failed")], False
    view = json.loads(raw)
    title, branch = view.get("title", ""), view.get("headRefName", "")
    head = view.get("headRefOid", "")
    target = _target_line(slug, n, view, res.remote_names)
    print(target, flush=True)
    # the sweep's holds, in the sweep's order (§4.2 - same checks, not copies)
    held = None
    row_log = _directive_log(repo_root, branch)
    builder = merge_builder.builder_of(view, row_log, settings)
    hold_builder = merge_builder.row_builder(row_log)   # holds: the row's builder only
    if view.get("isDraft"):
        held = "draft"
    elif view.get("baseRefName", base) != base:
        held = f"based on {view.get('baseRefName')}, not {base}"
    elif merge_hold_clear.view_holds(
            view, merge_peer_evidence.trusted_logins(settings), head=head,
            builder=hold_builder):
        held = "a needs-robert: comment"
    else:
        files = [f.get("path", "") for f in view.get("files", [])]
        diff = ""
        diff_seam = getattr(seams, "diff", None)
        if diff_seam is not None and any(
                fnmatch.fnmatch(f, p) for f in files
                for p in merge_ready._DEPENDENCY_PATTERNS
                + merge_hold_rules.SOFT_RULE_PATTERNS):
            diff = _diff_for(seams, n, slug) or ""
        held = merge_ready.hold_reason(
            files, branch=branch, diff=diff,
            directive_status=getattr(seams, "directive_status", None))
    if held:
        if apply:
            _log(settings, actor=actor, repo=repo_name, pr=n, branch=branch,
                 head=head, base=base, result="refused", detail=f"held: {held}",
                 slug=slug, now=now)
        return [Outcome(n, title, "held", held, target=target)], True
    if not head or not branch:
        return [Outcome(n, title, "error", "gh pr view returned no head")], False

    # The deferral instinct (the Devin merge rule): every doubt hands the PR to
    # Robert - a failed lookup, a moved or unverified head, a missing verdict,
    # secrets-looking content - never a merge on "no objection found". It runs
    # after the sweep's holds and before the suite, so a deferred PR costs no
    # verify run and a deferred outcome never reaches a merge call.
    facts = merge_defer.gather_facts(
        view, repo=repo_name, actor=actor, expected_base=base, n=n,
        branch=branch, head=head, settings=settings, seams=seams,
        slug=slug, repo_root=repo_root, builder=builder, hold_builder=hold_builder)
    reason = merge_defer.defer_reason(facts)

    # §4.6: the resolved remote's own tip of this branch, asked of the remote
    # (ls-remote, never a stale tracking ref). Missing there -> the reviewed
    # head lives on another fork: the publish path. Different sha -> the head
    # moved: a defer, never a merge of the unreviewed tip.
    pr_remote = res.remote or "origin"
    if not reason:
        remote_sha = _ls_remote_head(seams.git, repo_root, pr_remote, branch)
        if remote_sha is None:
            reason = f"lookup failed: {pr_remote}"
        elif not remote_sha:
            return _publish_head(repo_root, n=n, title=title, branch=branch,
                                 head=head, base=base, pr_remote=pr_remote,
                                 apply=apply, slug=slug, settings=settings,
                                 seams=seams, actor=actor, now=now,
                                 facts=facts, view=view)
        elif remote_sha != head:
            reason = f"head moved on {slug}"
    if reason:
        outs, cont = _deferred(repo_root, view, n, title=title, head=head,
                               branch=branch, base=base, reason=reason,
                               slug=slug, apply=apply, settings=settings,
                               seams=seams, actor=actor, now=now)
        outs[0].target = target
        return outs, cont

    seams.git(repo_root, "fetch", "-q", pr_remote)            # best effort

    base_sha = _remote_branch_sha(seams.git, repo_root, pr_remote, base)
    stored = getattr(seams, "stored_verdict", None)
    rep = stored(head, base_sha) if stored is not None else None
    if rep is None:
        from agentflow_loop import verify_cloud_evidence
        rep = verify_cloud_evidence.merge_rep(
            settings, seams, repo_name, repo_root, head=head,
            base_sha=base_sha, facts=facts, view=view, branch=branch,
            remote=pr_remote, base=base)
    from agentflow_loop import pr_platform
    if (rep is not None and pr_platform.merge_hold(view, rep, getattr(seams, "platform", None))
            and not pr_platform.pre_hold(view, getattr(seams, "platform", None))):
        # wrong-platform evidence (e.g. a Linux cloud run for a Windows-safe PR)
        # on a box whose own run CAN satisfy the flag: run the suite here instead
        rep = None
    if rep is not None:
        print(f"merge: #{n} stored verdict at {head[:12]} satisfies the gate "
              f"({rep.line})", flush=True)
    else:
        pre = pr_platform.pre_hold(view, getattr(seams, "platform", None))
        if pre:   # this box's own run could never satisfy the flag: skip the suite
            if apply:
                _log(settings, actor=actor, repo=repo_name, pr=n, branch=branch,
                     head=head, base=base, base_sha=base_sha, result="refused",
                     detail=f"held: {pre}", slug=slug, now=now)
            return [Outcome(n, title, "held", pre, target=target)], True
        print(f"merge: #{n} verifying {branch} merged onto {base} "
              f"(full suite - long on a busy box)", flush=True)
        rep = seams.verify(branch, base, remote=pr_remote)
    if not rep.safe:
        detail = "; ".join(rep.reasons)[:300]
        if apply:
            _log(settings, actor=actor, repo=repo_name, pr=n, branch=branch, head=head,
                 base=base, base_sha=rep.base_sha, result="stopped", detail=detail,
                 slug=slug, now=now)
        return [Outcome(n, title, "not safe", detail, target=target)], False
    if rep.head != head:
        # merge_ready's own comparison: the head verify merged must still be the
        # head gh reported. The merge below is pinned the same way.
        detail = f"head moved during verification ({rep.head[:12]} vs {head[:12]})"
        if apply:
            _log(settings, actor=actor, repo=repo_name, pr=n, branch=branch, head=head,
                 base=base, base_sha=rep.base_sha, result="refused", detail=detail,
                 slug=slug, now=now)
        return [Outcome(n, title, "not safe", detail, target=target)], False
    platform_hold = pr_platform.merge_hold(view, rep, getattr(seams, "platform", None))
    if platform_hold:
        if apply:
            _log(settings, actor=actor, repo=repo_name, pr=n, branch=branch, head=head,
                 base=base, base_sha=rep.base_sha, result="refused",
                 detail=f"held: {platform_hold}", slug=slug, now=now)
        return [Outcome(n, title, "held", platform_hold, target=target)], True
    if not apply:
        outs = [Outcome(n, title, "would merge", rep.line, target=target)]
        return outs + _mirror_preview(repo_root, remote=pr_remote, slug=slug,
                                      base=base, seams=seams), True

    # re-read at merge time (as merge_ready.merge_one does): a CHANGES-NEEDED
    # posted or recorded during the suite holds. An unreadable view holds too.
    again = seams.gh("pr", "view", str(n), "--repo", slug, "--json", "comments,author")
    review = merge_review.review_hold(settings, repo_root, branch, head,
                                      json.loads(again) if again else {})
    if review:
        _log(settings, actor=actor, repo=repo_name, pr=n, branch=branch, head=head,
             base=base, base_sha=rep.base_sha, result="deferred", detail=review,
             slug=slug, now=now)
        return [Outcome(n, title, "deferred", review, target=target)], True

    # evidence lands before any side effect: a crash between verify and merge
    # still leaves what was verified against which head (§4.3).
    _log(settings, actor=actor, repo=repo_name, pr=n, branch=branch, head=head,
         base=base, base_sha=rep.base_sha, result="verified", line=rep.line,
         slug=slug, now=now)
    ran = ("linux cloud run; no merged-tree run on this install"
           if getattr(rep, "evidence_tier", "") == "ledger-cloud"
           else "merged-tree run on this install")
    ran_on = pr_platform.run_platform(rep, getattr(seams, "platform", None))
    ran += f", {ran_on} platform" if ran_on and ran_on not in ran.lower() else ""
    body = (f"{rep.line}\n\nPosted by `agentflow merge` as {actor} "
            f"({ran}; "
            "docs/directives/Safe_Merge_Tool_Directive.md).\n")
    if seams.gh("pr", "comment", str(n), "--repo", slug, "--body", body) is None:
        detail = "could not post the safe-merge line; not merged"
        _log(settings, actor=actor, repo=repo_name, pr=n, branch=branch, head=head,
             base=base, base_sha=rep.base_sha, result="error", detail=detail,
             slug=slug, now=now)
        return [Outcome(n, title, "error", detail, target=target)], False
    print(f"merge: #{n} verified safe ({rep.line}) - merging", flush=True)
    if seams.gh("pr", "merge", str(n), "--repo", slug, "--merge",
                "--match-head-commit", head) is None:
        detail = "gh pr merge failed (head moved or not mergeable)"
        _log(settings, actor=actor, repo=repo_name, pr=n, branch=branch, head=head,
             base=base, base_sha=rep.base_sha, result="error", detail=detail,
             slug=slug, now=now)
        return [Outcome(n, title, "error", detail, target=target)], False
    _log(settings, actor=actor, repo=repo_name, pr=n, branch=branch, head=head,
         base=base, base_sha=rep.base_sha, result="merged", line=rep.line,
         slug=slug, now=now)
    outs = [Outcome(n, title, "merged", rep.line, target=target)]
    post, cont = _after_merge(repo_root, n=n, branch=branch, base=base,
                              remote=pr_remote, slug=slug, settings=settings,
                              seams=seams, actor=actor, now=now, head=head,
                              verified_tree=str(getattr(rep, "merged_tree", "") or ""),
                              evidence_tier=str(getattr(rep, "evidence_tier", "") or ""))
    return outs + post, cont


def _merge_branch(repo_root, branch, *, base, apply, settings, seams, actor, now):
    """No PR to merge: the verified head is pushed onto <base>, ff-only -
    `git push origin <sha>:refs/heads/<base>` with rfd_publish._is_ancestor's
    own check first. The pushed sha is exactly what verify merged."""
    repo_name = Path(repo_root).name
    base_sha = _remote_branch_sha(seams.git, repo_root, "origin", base)
    stored = getattr(seams, "stored_verdict", None)
    # a branch merge needs the head the lane pinned: the remote tip of <branch>
    head_sha = _remote_branch_sha(seams.git, repo_root, "origin", branch)
    rep = stored(head_sha, base_sha) if stored is not None else None
    if rep is not None:
        print(f"merge: {branch} - stored verdict at {head_sha[:12]} satisfies "
              f"the gate ({rep.line})", flush=True)
    else:
        print(f"merge: {branch} - verifying merged onto {base} "
              f"(full suite - long on a busy box)", flush=True)
        rep = seams.verify(branch, base, remote="origin")
    if not rep.head:
        detail = "; ".join(rep.reasons)[:300] or f"origin/{branch} not found"
        if apply:
            _log(settings, actor=actor, repo=repo_name, branch=branch, base=base,
                 result="error", detail=detail, now=now)
        return [Outcome(0, branch, "error", detail)], False
    if not rep.safe:
        detail = "; ".join(rep.reasons)[:300]
        if apply:
            _log(settings, actor=actor, repo=repo_name, branch=branch, head=rep.head,
                 base=base, base_sha=rep.base_sha, result="stopped", detail=detail, now=now)
        return [Outcome(0, branch, "not safe", detail)], False
    # no PR, so only a stored review verdict at the verified head counts
    review = merge_review.review_hold(settings, repo_root, branch, rep.head,
                                      {"comments": []})
    if review:
        if apply:
            _log(settings, actor=actor, repo=repo_name, branch=branch, head=rep.head,
                 base=base, base_sha=rep.base_sha, result="deferred", detail=review,
                 now=now)
        return [Outcome(0, branch, "deferred", review)], True
    if not apply:
        outs = [Outcome(0, branch, "would merge", rep.line)]
        return outs + _mirror_preview(repo_root, remote="origin", slug="",
                                      base=base, seams=seams), True
    _log(settings, actor=actor, repo=repo_name, branch=branch, head=rep.head,
         base=base, base_sha=rep.base_sha, result="verified", line=rep.line, now=now)
    if not rfd_publish._is_ancestor(repo_root, f"origin/{base}", rep.head, seams.git):
        detail = f"pushing {rep.head[:12]} to {base} would not be a fast-forward"
        _log(settings, actor=actor, repo=repo_name, branch=branch, head=rep.head,
             base=base, base_sha=rep.base_sha, result="refused", detail=detail, now=now)
        return [Outcome(0, branch, "refused", detail)], False
    code, out = seams.git(repo_root, "push", "origin", f"{rep.head}:refs/heads/{base}")
    if code != 0:
        detail = f"git push origin {rep.head[:12]}:refs/heads/{base}: {out.strip()[:120]}"
        _log(settings, actor=actor, repo=repo_name, branch=branch, head=rep.head,
             base=base, base_sha=rep.base_sha, result="error", detail=detail, now=now)
        return [Outcome(0, branch, "error", detail)], False
    _log(settings, actor=actor, repo=repo_name, branch=branch, head=rep.head,
         base=base, base_sha=rep.base_sha, result="merged", line=rep.line, now=now)
    outs = [Outcome(0, branch, "merged", rep.line)]
    post, cont = _after_merge(repo_root, n=0, branch=branch, base=base,
                              remote="origin", slug="", settings=settings,
                              seams=seams, actor=actor, now=now, head=rep.head,
                              verified_tree=str(getattr(rep, "merged_tree", "") or ""))
    return outs + post, cont


def _mirror_preview(repo_root, *, remote, slug, base, seams) -> list:
    """The dry-run mirror lines: `would mirror <base> to <other>` per
    other-owner remote of the same repo name, as outcomes (render prints
    them). The real push happens in _after_merge on apply."""
    push = getattr(seams, "mirror", None) or \
        (lambda r, s: seams.git(repo_root, "push", r, s))
    return [Outcome(0, "mirror", "would mirror", row["detail"])
            for row in merge_mirror.mirror(
                repo_root, remote=remote, slug=slug, base=base,
                git=seams.git, push=push, apply=False)]


def _after_merge(repo_root, *, n, branch, base, remote, slug, settings, seams,
                 actor, now, verified_tree="", head="", evidence_tier=""):
    """§4.5/§4.7: re-verify the freshly-merged base (verify's own fetch re-reads
    it), and on green close the directive row naming this branch through
    service.mark_done only. A red base stops the queue; a mark_done refusal is
    reported as a mismatch, never swallowed.

    When the just-merged head's verified merged_tree is still the base tip's
    tree - byte-identical content, so the suite verdict transfers - the
    post-merge suite is skipped (Robert 2026-11-04). Any drift (a push between
    verify and merge, a squash-shaped merge) makes the trees differ and the
    real re-verify runs."""
    repo_name = Path(repo_root).name
    outs: list[Outcome] = []
    rep = None
    if verified_tree:
        seams.git(repo_root, "fetch", "-q", remote)
        code, out = seams.git(repo_root, "rev-parse", "-q",
                              f"{remote}/{base}^{{tree}}")
        base_tree = out.split()[0] if code == 0 and out.split() else ""
        if base_tree and base_tree == verified_tree:
            print(f"merge: {base} tree matches the verified merged tree "
                  f"{verified_tree[:12]} - post-merge suite skipped", flush=True)
            rep = SimpleNamespace(safe=True, head="", base_sha="",
                                  line="post-merge base tree == verified "
                                       "merged_tree", reasons=[])
    if rep is None:
        print(f"merge: re-verifying {base} post-merge (full suite)", flush=True)
        rep = seams.verify(base, base, remote=remote)
    if not rep.safe:
        detail = f"post-merge {base} is red: " + "; ".join(rep.reasons)[:240]
        from agentflow_loop import verify_cloud_audit
        verify_cloud_audit.trip_if_cloud(
            settings, evidence_tier, repo=repo_name, branch=branch,
            head=head, detail=detail, mail=getattr(seams, "mail", None), now=now)
        _log(settings, actor=actor, repo=repo_name, pr=n, branch=branch, head=rep.head,
             base=base, base_sha=rep.base_sha, result="stopped", detail=detail, now=now)
        outs.append(Outcome(n, f"{base} re-verify", "not safe", detail))
        return outs, False
    # WP2: fast-forward the merged base onto the repo's other GitHub forks,
    # never forced; a mirror problem is reported and logged, never an error.
    push = getattr(seams, "mirror", None) or \
        (lambda r, s: seams.git(repo_root, "push", r, s))
    for row in merge_mirror.mirror(repo_root, remote=remote, slug=slug,
                                   base=base, git=seams.git, push=push,
                                   apply=True):
        result = {"skipped": "mirror_skipped", "failed": "mirror_failed"}.get(
            row["result"], "mirrored")
        _log(settings, actor=actor, repo=repo_name, pr=n, branch=branch,
             base=base, result=result, detail=row["detail"], now=now)
        print(row["detail"], flush=True)
        action = {"mirrored": "mirrored", "skipped": "skipped",
                  "failed": "mirror failed"}[row["result"]]
        outs.append(Outcome(n, "mirror", action, row["detail"]))
    filename = _directive_for_branch(repo_root, branch)
    if not filename:
        return outs, True
    core_on = getattr(seams, "core_close", None) is not None and core_close.enabled(settings)
    if core_on:
        # WP2: the row closes as agentflow-core under merge_log evidence; the
        # PR's merge commit comes from gh, a bare-branch merge is the pushed head.
        sha = core_close.merge_commit(seams.gh, slug, n) if n else head
        res = (seams.core_close(repo_name, filename, pr=n, branch=branch, head=head,
                                base=base, merge_sha=sha, path="merge") if sha else
               {"error": "core close refused: the merge commit sha is unknown"})
    else:
        res = seams.mark_done(repo_name, filename)
    if res.get("error"):
        detail = f"{filename}: mark_done refused - {res['error']}"
        _log(settings, actor=actor, repo=repo_name, pr=n, branch=branch, base=base,
             result="error", detail=detail, now=now)
        outs.append(Outcome(n, filename, "error", detail))
    else:
        outs.append(Outcome(n, filename,
                            "marked done (agentflow-core)" if core_on else "marked done",
                            str(res.get("status") or res.get("note") or "")))
    return outs, True


# --- the command -----------------------------------------------------------


def merge(repo_root, refs=(), *, base=None, apply=False, limit=3, slug=None,
          only_remote=None, settings=None, seams=None, actor=None,
          now=None) -> list[Outcome]:
    if Path(repo_root).name in merge_ready.PROTECTED:      # §4.2: before anything else
        return [Outcome(0, "", "error",
                        f"{Path(repo_root).name} is protected (production service); never merged here")]
    repo_root = Path(repo_root)
    base = default_base.resolve_base(repo_root, base)
    if apply and settings is None:
        return [Outcome(0, "", "error",
                        "no install settings - <state_dir>/merge_log.jsonl is "
                        "required evidence for a real merge")]
    actor = actor or merge_identity.resolve_actor()
    seams = seams or default_seams(repo_root, settings, actor=actor)
    if not refs:
        # §4.5: the no-ref sweep is merge_ready.sweep's own loop - call it,
        # don't copy. Its outcomes land in merge_log.jsonl either way.
        ready = merge_ready.default_seams(repo_root, settings)   # hold-clear inputs
        sweep_seams = SimpleNamespace(
            review_hold=lambda branch, head, view: merge_review.review_hold(
                settings, repo_root, branch, head, view),
            trusted_logins=ready.trusted_logins,
            builder=ready.builder,
            gh=seams.gh,
            verify=lambda branch, base2: seams.verify(branch, base2),
            default_branch=lambda: base,
            diff=getattr(seams, "diff", None),
            directive_status=getattr(seams, "directive_status", None),
            remote_head=getattr(seams, "remote_head", None) or (lambda ref: None))
        outcomes = merge_ready.sweep(repo_root, slug=slug, apply=apply, limit=limit,
                                     seams=sweep_seams)
        if apply:
            for o in outcomes:
                result = {"merged": "merged", "posed": "published"}.get(
                    o.action, "error" if "error" in o.action else "refused")
                _log(settings, actor=actor, repo=repo_root.name, pr=o.number, base=base,
                     result=result, detail=f"{o.action}: {o.detail}", now=now)
        return outcomes
    slug = slug or merge_ready.slug_of(repo_root) or ""
    outcomes: list[Outcome] = []
    merged = 0
    for ref in refs:
        if merged >= limit:
            outcomes.append(Outcome(0, str(ref), "held",
                                    f"merge limit {limit} reached this run"))
            continue
        outs, cont = _merge_one(repo_root, ref, base=base, apply=apply,
                                only_remote=only_remote, settings=settings,
                                seams=seams, actor=actor, now=now)
        outcomes += outs
        merged += sum(1 for o in outs if o.action == "merged")
        if not cont:
            break                                        # §4.5: red stops the queue
    return outcomes


def _merge_one(repo_root, ref, *, base, apply, only_remote, settings, seams,
               actor, now):
    ref = str(ref).strip()
    number, _, pin = ref.partition("@")          # `8@440328b83` pins a head
    if pin and number.isdigit():
        if len(pin) < 7:
            return [Outcome(int(number), "", "error",
                            "a head pin needs at least 7 chars")], True
        res = _resolve(repo_root, int(number), seams=seams, expect_head=pin,
                       only_remote=only_remote)
        return _merge_pr(repo_root, int(number), base=base, apply=apply,
                         resolution=res, settings=settings, seams=seams,
                         actor=actor, now=now)
    if ref.isdigit():
        res = _resolve(repo_root, int(ref), seams=seams,
                       only_remote=only_remote)
        return _merge_pr(repo_root, int(ref), base=base, apply=apply,
                         resolution=res, settings=settings, seams=seams,
                         actor=actor, now=now)
    return _merge_branch(repo_root, ref, base=base, apply=apply, settings=settings,
                         seams=seams, actor=actor, now=now)


def render(outcomes: list[Outcome], apply: bool) -> str:
    lines = [f"merge ({'apply' if apply else 'dry run'})"]
    for o in outcomes:
        if getattr(o, "target", ""):
            lines.append(f"  {o.target}")
        tag = f"#{o.number}" if o.number else (o.title or "?")
        title = f" {o.title[:60]}" if o.number and o.title else ""
        lines.append(f"  {tag}{title} {o.action}"
                     + (f" - {o.detail}" if o.detail else ""))
    held = [o for o in outcomes if o.action in ("held", "deferred")]
    if held:
        lines.append("waiting for Robert: " + ", ".join(
            f"#{o.number}" if o.number else o.title for o in held))
    return "\n".join(lines)


def _exit_code(outcomes: list[Outcome]) -> int:
    """0 merged/clean, 1 any error, 4 deferred-to-Robert - the code the overseer
    reads "hand it to Robert" from (3 is a pre-outcome refusal: a dispatched
    run, or a RepoMan outside its repo-scoped "merge" grant)."""
    if any(o.action == "error" for o in outcomes):
        return 1
    if any(o.action == "deferred" for o in outcomes) and all(
            o.action in ("merged", "deferred") for o in outcomes):
        return 4
    return 0


def main(args, settings=None) -> int:
    refusal = merge_identity.refuse_if_dispatched()
    if refusal:
        print(f"merge: {refusal}")
        return 3
    repo_root = resolve_repo(args.repo)
    if repo_root is None:
        print(f"merge: no repo {args.repo!r} under the workspace")
        return 2
    actor = merge_identity.resolve_actor()
    denied = merge_identity.repoman_refusal(actor, Path(repo_root).name)
    if denied:
        # Same exit as the dispatched refusal: refused before any outcome
        # exists, so no gh/git call has run and no merge_log line is owed.
        print(f"merge: {denied}")
        return 3
    refs = [r.strip() for a in args.refs for r in str(a).split(",") if r.strip()]
    apply = bool(args.apply and not args.dry_run)
    outcomes = merge(repo_root, refs, base=args.base, apply=apply, limit=args.limit,
                     only_remote=getattr(args, "remote", None),
                     settings=settings,
                     actor=actor)
    print(render(outcomes, apply))
    return _exit_code(outcomes)
