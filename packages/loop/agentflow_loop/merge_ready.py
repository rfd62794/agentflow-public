"""The overnight merge sweep: verify each open PR locally and merge what is provably safe.

Robert, 2026-09-24: "I can't stay up to approve each PR, there has to be a better way
through the collective" and "No GitHub CI/CD, ONLY LOCAL". COLLABORATION.md section 3a
already has the shape - a checker that did not build the work verifies, then a merge - but
it needed a Claude and a Devin awake for every PR. Here the checker is `agentflow verify`
(deterministic: the branch merged onto current main, full suite, integrity check), and the
merge is gh on the install that runs the sweep.

What it never merges, whatever the suite says (they are held and listed for Robert):
- drafts, PRs not based on main, and PRs with a `needs-robert:` comment;
- PRs touching what section 3a reserves for Robert, recognised by path: dependencies,
  allow-list / rules / collaboration policy, CI config, and the web UI (a visual change);
- anything in a protected repo (a production service) - refused outright.

Safety: dry run unless apply=True; at most `limit` merges per sweep; the safe-merge line is
posted before the merge (the record exists even if the merge fails), and the merge is pinned
with --match-head-commit to the exact head that was verified, so a push after verification
voids it. The next PR is verified against the main that the previous merge produced.
"""

from __future__ import annotations

import fnmatch
import json
import os
import subprocess
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace

from agentflow_board.prs import PR_LIST_LIMIT
from agentflow_loop.gh_rest import gh as _gh
from agentflow_loop import (default_base, merge_hold_clear, merge_hold_rules,
                            merge_identity, merge_peer_evidence,
                            verify as verify_mod)
# The "dependencies" hold's one exception (workspace-member registration /
# directive vouch) lives in merge_hold_deps - split out for the 600-line
# architecture ratchet; hold_reason and the default seams call back into it.
from agentflow_loop.merge_hold_deps import (_dependency_hold_is_lifted,
                                            _directive_state)
from directive_queue_mcp import config as qconfig

_NO_WINDOW = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0

# The install's opt-in protected set ([repos].protected / DQ_PROTECTED_REPOS) -
# no repo is protected by default (Robert, 2026-10-12). Bound at import like
# qconfig.PROTECTED_REPOS itself; tests monkeypatch this name.
PROTECTED = qconfig.PROTECTED_REPOS
# COLLABORATION.md section 3a "nothing needs Robert's eyes", by path. Conservative on
# purpose: a false hold costs one morning glance, a false merge costs trust.
HOLD_PATHS = (
    ("dependencies", ("pyproject.toml", "*/pyproject.toml", "uv.lock", "package.json",
                      "*/package.json", "package-lock.json", "*/package-lock.json",
                      "requirements*.txt", "*/requirements*.txt")),
    ("permission or allow-list rules", ("*devin_rules*.json", "*/sandbox.py", "RULES.md",
                                        "AGENTS.md", "CLAUDE.md", "docs/COLLABORATION.md")),
    ("CI or deploy config", (".github/*",)),
    ("a visual change (web UI)", ("packages/web/*",)),
)


@dataclass
class Outcome:
    number: int
    title: str
    action: str            # "merged" | "would merge" | "held" | "not safe" | "error"
    detail: str = ""
    target: str = ""       # the `target:` line a resolved PR prints (safe_merge)
    owner: str = ""        # an owner hold behind a draft or another-base hold


def slug_of(repo_root) -> str | None:
    """owner/repo for PR operations on this checkout.

    The canonical remote first (the install's configured upstream-of-record -
    on the Tower, origin is the fork while upstream is rfd62794, so a
    bare `origin` read resolves PRs against the wrong repo and every merge
    answers 'gh pr view failed'), `origin` as the fallback. Mirrors receive
    pushes of main but never carry the PRs themselves.
    """
    remote_names = []
    try:
        from directive_queue_mcp import config as qconfig
        canon = qconfig.canonical_remote_name(
            Path(repo_root), Path(repo_root).name)
        if canon:
            remote_names.append(canon)
    except Exception:                                                     # noqa: BLE001
        pass
    remote_names.append("origin")
    for remote in dict.fromkeys(remote_names):
        try:
            r = subprocess.run(
                ["git", "-C", str(repo_root), "remote", "get-url", remote],
                capture_output=True, text=True, stdin=subprocess.DEVNULL,
                timeout=30, creationflags=_NO_WINDOW)
        except (OSError, subprocess.TimeoutExpired):
            continue
        url = r.stdout.strip()
        # https/ssh github.com URLs, or scp-style/ssh aliases like
        # git@github-rfd62794-agentflow:rfd62794/AgentFlow.git - the alias
        # only counts when ~/.ssh/config resolves it to github.com, so a
        # git@gitlab.com:o/r URL no longer slips through as GitHub.
        from agentflow_loop import merge_remote_url
        slug, _note = merge_remote_url.slug_from_url(url)
        if slug:
            return slug
    return None


_DEPENDENCY_PATTERNS = next(patterns for label, patterns in HOLD_PATHS
                            if label == "dependencies")


def hold_reason(files: list[str], *, branch: str = "", diff: str = "",
                directive_status=None) -> str | None:
    """The existing dependency/rules/CI/web-UI holds, with one exception: a
    pyproject.toml/uv.lock change is not held when either
      (a) `branch` is a `directive/*` branch whose directive's queue-block
          Status (read via `directive_status`, a seam so tests never touch a
          real queue file) is Approved, In progress, or Review, AND that
          directive's own text names the dependency being added/changed; or
      (b) `diff` shows the pyproject.toml/uv.lock hunks add ONLY a new
          `packages/*` workspace member - a new `[tool.uv.workspace]` member
          path, a new `agentflow-<name> = { workspace = true }` /
          `<name> = { workspace = true }` source line, and/or the matching
          new package's own entry in uv.lock - never a version bump on an
          existing dependency and never an entirely new third-party package
          name that isn't itself a `packages/*` workspace member.
    Every other HOLD_PATHS label (rules, CI, web UI) and every other
    dependency-file change - a version bump, a brand-new third-party
    package, anything not provably workspace-member registration - still
    holds unconditionally, same as today."""
    dep_files = {f for f in files
                 if any(fnmatch.fnmatch(f, p) for p in _DEPENDENCY_PATTERNS)}
    lifted = bool(dep_files) and _dependency_hold_is_lifted(
        dep_files, branch=branch, diff=diff, directive_status=directive_status)
    for label, patterns in HOLD_PATHS:
        if label == "dependencies" and lifted:
            continue
        hit = [f for f in files if any(fnmatch.fnmatch(f, p) for p in patterns)]
        if not hit:
            continue
        if label == merge_hold_rules.RULES_LABEL:
            soft = merge_hold_rules.soft_hold(label, hit, diff)
            if soft:
                return soft
            continue
        return f"touches {label}: {', '.join(sorted(hit)[:4])}"
    return None


_REMOTE_TIMEOUT_S = 30


def _canonical_remote(repo_root) -> str | None:
    """The checkout's canonical remote name (the install's configured
    upstream-of-record - on the Tower, upstream is rfd62794 while origin is
    the fork), None when none resolves. The same source slug_of and
    verify_head.order already read."""
    try:
        from directive_queue_mcp import config as qconfig
        return qconfig.canonical_remote_name(Path(repo_root), Path(repo_root).name)
    except Exception:                                                     # noqa: BLE001
        return None


def _remote_head(repo_root, ref, *, remote: str | None = None) -> str | None:
    """The sha `ref` heads at on the remote, asked of the remote directly
    (ls-remote, no fetch): `remote` alone when named, else the canonical
    remote then origin (the order the fetch fallback already uses). None
    when no remote answers with the branch or git fails.

    The query names `refs/heads/<ref>` and only a line whose ref IS it
    answers: an ls-remote pattern tail-matches, so the old
    `--heads origin <ref>` could be answered by a pushed `<x>/<ref>` branch
    sorting first - a wrong base sha on a merge gate, supplied by anyone who
    can push a branch."""
    wanted = f"refs/heads/{ref}"
    remotes = [remote] if remote else \
        [r for r in dict.fromkeys((_canonical_remote(repo_root), "origin")) if r]
    for name in remotes:
        try:
            r = subprocess.run(
                ["git", "-C", str(repo_root), "ls-remote", name, wanted],
                capture_output=True, text=True, stdin=subprocess.DEVNULL,
                timeout=_REMOTE_TIMEOUT_S, creationflags=_NO_WINDOW)
        except (OSError, subprocess.TimeoutExpired):
            continue
        if r.returncode != 0:
            continue
        for line in r.stdout.splitlines():
            fields = line.split()
            if len(fields) == 2 and fields[1] == wanted:
                return fields[0]
    return None


def default_seams(repo_root, settings=None) -> SimpleNamespace:
    def _review_hold(branch, head, view):
        from agentflow_loop import merge_review     # it imports back through safe_merge
        return merge_review.review_hold(settings, repo_root, branch, head, view)

    def _builder(branch, view):
        from agentflow_loop import merge_builder, merge_review
        return merge_builder.row_builder(merge_review._row_log(repo_root, branch))

    return SimpleNamespace(
        review_hold=_review_hold,
        trusted_logins=merge_peer_evidence.trusted_logins(settings),
        builder=_builder,
        gh=_gh,
        verify=lambda branch, base: verify_mod.verify(repo_root, branch, base=base,
                                                      baseline=True),
        diff=lambda number: _gh("pr", "diff", str(number), "--repo", slug_of(repo_root) or ""),
        default_branch=lambda: default_base.resolve_base(repo_root),
        directive_status=lambda branch: _directive_state(repo_root, branch),
        remote_head=lambda ref: _remote_head(repo_root, ref),
        canonical_remote=lambda: _canonical_remote(repo_root))


def _view(seams, slug, number) -> dict:
    out = seams.gh("pr", "view", str(number), "--repo", slug, "--json",
                   "files,comments,headRefOid,isDraft,baseRefName,author,body,labels")
    return json.loads(out) if out else {}


def list_prs(seams, slug) -> list[dict] | None:
    """The sweep's own `gh pr list` call, parsed - the one shape the sweep and
    the TUI's PR pane both read, so they can never disagree about the fields.
    None when gh failed or printed something that is not a JSON list (an auth
    error can still produce output - 'no PRs' must only ever mean a real empty
    list); [] exactly when gh answered with an empty list."""
    listed = seams.gh("pr", "list", "--repo", slug, "--state", "open", "--json",
                      "number,title,headRefName,headRefOid,baseRefName,isDraft", "--limit",
                      str(PR_LIST_LIMIT))
    if listed is None:
        return None
    try:
        prs = json.loads(listed or "[]")
    except ValueError:
        return None
    return prs if isinstance(prs, list) else None


def _unsigned_suffix(rep) -> str:
    """'; unsigned commits missing Unsigned-Reason: <sha7>, ...' when the verify
    report lists commits with no gpgsig header and no trailer - a finding that
    rides the outcome detail (Commit_Signing_Health), never a refusal."""
    missing = [u for u in (getattr(rep, "unsigned", None) or []) if not u.get("reason")]
    if not missing:
        return ""
    shas = ", ".join(str(u.get("sha", ""))[:7] for u in missing[:4])
    tail = f" +{len(missing) - 4} more" if len(missing) > 4 else ""
    return f"; unsigned commits missing Unsigned-Reason: {shas}{tail}"


def _review_hold(seams, pr, view, head) -> str | None:
    """The review half of the merge rule. Seams with no review source hold:
    a green suite alone never merges."""
    gate = getattr(seams, "review_hold", None)
    if gate is None:
        return "no review verdict source for this sweep"
    return gate(pr.get("headRefName", ""), head, view)


def _owner_hold(seams, pr, view) -> str | None:
    """The holds only the owner clears: a needs-robert: comment still standing
    (merge_hold_clear, the gate's own predicate: a signed hold-clear: at this
    head drops an agent's signed hold, never Robert's; seams with no
    trusted_logins or no builder seam clear nothing), else a path section 3a
    reserves."""
    builder_seam = getattr(seams, "builder", None)
    builder = builder_seam(pr.get("headRefName", ""), view) if builder_seam else None
    if merge_hold_clear.view_holds(view, getattr(seams, "trusted_logins", None),
                                   builder=builder):
        return "a needs-robert: comment"
    files = [f.get("path", "") for f in view.get("files", [])]
    diff = ""
    diff_seam = getattr(seams, "diff", None)
    if diff_seam is not None and any(
            fnmatch.fnmatch(f, p) for f in files
            for p in _DEPENDENCY_PATTERNS + merge_hold_rules.SOFT_RULE_PATTERNS):
        diff = diff_seam(pr["number"]) or ""
    return hold_reason(files, branch=pr.get("headRefName", ""), diff=diff,
                       directive_status=getattr(seams, "directive_status", None))


def assess_pr(seams, slug, pr, *, verify: bool = True, view: dict | None = None):
    """sweep()'s per-PR gate as one callable - the draft/base/needs-robert/
    HOLD_PATHS holds, then (verify=True only) the merged-tree suite and the
    head pin. The pane calls it with verify=False for the cheap holds and
    verify=True on demand, so the TUI and the nightly sweep apply the same
    refusals. Returns (outcome, view, rep):

    - outcome.action is "held" / "not safe" / "error" verbatim, "unverified"
      when verify=False cleared every hold without running the suite, and
      "mergeable" when the suite passed and the head still matches;
    - view is the `gh pr view` payload (pass a cached one to skip the refetch);
    - rep is the verify() Report, or None when verification never ran.
    """
    n, title = pr["number"], pr.get("title", "")
    if pr.get("isDraft"):
        return Outcome(n, title, "held", "draft"), {}, None
    base = getattr(seams, "default_branch", lambda: "main")()
    if pr.get("baseRefName") != base:
        return Outcome(n, title, "held",
                       f"based on {pr.get('baseRefName')}, not {base}"), {}, None
    if view is None:
        view = _view(seams, slug, n)
    if not view:
        return Outcome(n, title, "error", "gh pr view failed"), view, None
    # The same predicate `agentflow merge` defers through, so the sweep and
    # the gate agree on what a hold is (the tool's own Posted-by defer record
    # is not one). merge_defer imports merge_ready - the lazy import keeps
    # this one-way.
    reason = _owner_hold(seams, pr, view)
    if reason:
        return Outcome(n, title, "held", reason), view, None
    head = view.get("headRefOid") or pr.get("headRefOid", "")
    if not verify:
        return Outcome(n, title, "unverified"), view, None
    review = _review_hold(seams, pr, view, head)      # before the suite: it is free
    if review:
        return Outcome(n, title, "held", review), view, None
    from agentflow_loop import pr_platform
    pre = pr_platform.pre_hold(view, getattr(seams, "platform", None))
    if pre:                       # this box's run can't satisfy the flag: no suite
        return Outcome(n, title, "held", pre), view, None
    rep = seams.verify(pr["headRefName"], base)
    if not rep.safe:
        if getattr(rep, "queue_timeout", False):
            # A queue wait on the machine's one suite slot is no code verdict:
            # held, like the lane's other non-verdicts.
            return Outcome(n, title, "held", "timeout (queue wait)"), view, rep
        if getattr(rep, "resource_kill", False):
            # The suite governor's kill is machine pressure, likewise no code
            # verdict - never a merge block.
            why = getattr(rep, "resource_kill_reason", "") or "governor"
            return Outcome(n, title, "held", f"resource-kill: {why}"), view, rep
        if getattr(rep, "timed_out", False):
            # A suite kill is infrastructure, never a defect: the suite
            # never judged the branch, so the PR holds rather than reading
            # "not safe" (Verify_Adaptive_Time_Limits P2).
            why = getattr(rep, "kill_reason", "") or "timeout"
            return Outcome(n, title, "held",
                           f"verify inconclusive ({why})"), view, rep
        return Outcome(n, title, "not safe", "; ".join(rep.reasons)[:300]), view, rep
    if not head or rep.head != head:
        return Outcome(n, title, "not safe",
                       f"head moved during verification ({rep.head[:7]} vs {head[:7]})"), view, rep
    platform_hold = pr_platform.merge_hold(view, rep, getattr(seams, "platform", None))
    if platform_hold:
        return Outcome(n, title, "held", platform_hold), view, rep
    return Outcome(n, title, "mergeable", rep.line + _unsigned_suffix(rep)), view, rep


def merge_one(seams, slug, pr, rep, *, head: str) -> Outcome:
    """The apply tail of sweep()'s per-PR loop, shared with the TUI's PR pane:
    the safe-merge comment first (the record exists even if the merge fails),
    then the merge pinned with --match-head-commit to the head that was
    verified, so a push after verification voids it. Only ever call it for an
    assess_pr() "mergeable" - the holds and the verify belong to the caller,
    exactly as in sweep()."""
    n, title = pr["number"], pr.get("title", "")
    # re-read at merge time: a CHANGES-NEEDED posted during the suite holds
    review = _review_hold(seams, pr, _view(seams, slug, n), head)
    if review:
        return Outcome(n, title, "held", review)
    body = (f"{rep.line}\n\nPosted by `agentflow merge-ready` (merged-tree run on this "
            "install; COLLABORATION.md section 3b).\n")
    if seams.gh("pr", "comment", str(n), "--repo", slug, "--body", body) is None:
        return Outcome(n, title, "error", "could not post the safe-merge line; not merged")
    if seams.gh("pr", "merge", str(n), "--repo", slug, "--merge",
                "--match-head-commit", head) is None:
        return Outcome(n, title, "error", "gh pr merge failed (head moved or not mergeable)")
    return Outcome(n, title, "merged", rep.line + _unsigned_suffix(rep))


def send_back(seams, slug, pr, note: str = "") -> Outcome:
    """The PR pane's send-back: one `gh pr comment` through the same seams.gh
    the safe-merge line posts through - a comment only, never a status change
    or a close. `note` is the optional one line Robert typed."""
    n, title = pr["number"], pr.get("title", "")
    note = " ".join(str(note).split())
    body = f"send-back: {note}" if note else "send-back: rework needed (no note)"
    body += ("\n\nPosted by `agentflow watch` (the PR pane's send-back - a comment "
             "only, no status change).\n")
    if seams.gh("pr", "comment", str(n), "--repo", slug, "--body", body) is None:
        return Outcome(n, title, "error", "could not post the send-back comment")
    return Outcome(n, title, "sent back", note)


def sweep(repo_root, *, slug: str | None = None, apply: bool = False, limit: int = 3,
          seams=None, settings=None) -> list[Outcome]:
    seams = seams or default_seams(repo_root, settings)
    slug = slug or slug_of(repo_root)
    if not slug:
        return [Outcome(0, "", "error", "no github origin to read PRs from")]
    if slug.split("/")[-1] in PROTECTED:
        return [Outcome(0, "", "error", f"{slug} is protected (production service); never merged here")]
    prs = list_prs(seams, slug)
    if prs is None:
        return [Outcome(0, "", "error", "gh pr list failed (is gh installed and logged in?)")]
    outcomes: list[Outcome] = []
    merged = 0
    merged_nums: set = set()
    cmap = None        # the conflict map the last merge this sweep left behind
    # Step 0: pose the missing PR for any Review directive whose branch is pushed,
    # reusing the open-PR list just fetched, so this sweep can verify it below.
    from agentflow_loop import pr_conflicts, prs_ensure
    open_branches = {p.get("headRefName", "") for p in prs}
    outcomes.extend(prs_ensure.ensure(repo_root, slug=slug, open_branches=open_branches,
                                      apply=apply, seams=seams))
    for pr in sorted(prs, key=lambda p: p["number"]):
        gate, view, _rep = assess_pr(seams, slug, pr, verify=False)
        if gate.action != "unverified":
            if gate.action == "held" and not view:
                # a draft or another base returned before anything was read
                read = _view(seams, slug, pr["number"])
                gate.owner = (_owner_hold(seams, pr, read) or "") if read \
                    else "its holds could not be read"
            outcomes.append(gate)
            continue
        if merged >= limit:
            outcomes.append(Outcome(pr["number"], pr.get("title", ""), "held",
                                    f"merge limit {limit} reached this sweep"))
            continue
        gate, view, rep = assess_pr(seams, slug, pr, verify=True, view=view)
        if gate.action == "mergeable":
            if not apply:
                outcomes.append(Outcome(gate.number, gate.title, "would merge",
                                        rep.line + _unsigned_suffix(rep)))
                continue
            if cmap is None:
                cmap = pr_conflicts.conflict_snapshot(seams, repo_root, prs)
            head = view.get("headRefOid") or pr.get("headRefOid", "")
            gate = merge_one(seams, slug, pr, rep, head=head)
            if gate.action == "merged":
                merged += 1
                merged_nums.add(pr.get("number"))
                notes, cmap = pr_conflicts.notify_newly_conflicted(
                    seams, repo_root, prs, pr, merged_nums, cmap)
                outcomes.append(gate)
                outcomes.extend(notes)
                continue
        outcomes.append(gate)
    return outcomes


def render(outcomes: list[Outcome], apply: bool) -> str:
    lines = [f"merge-ready ({'apply' if apply else 'dry run'})"]
    for o in outcomes:
        lines.append(f"  #{o.number} {o.action}: {o.title[:60]}" + (f" - {o.detail}" if o.detail else "")
                     + (f" (also: {o.owner})" if o.owner else ""))
    held = [o for o in outcomes if o.action == "held"]
    owner = [o for o in held if o.owner or _needs_robert(o.detail)]
    if owner:
        lines.append(f"waiting for Robert: {len(owner)} PR(s) - "
                     + ", ".join(f"#{o.number}" for o in owner))
    if len(held) > len(owner):
        lines.append(f"held for other reasons: {len(held) - len(owner)} PR(s) - "
                     "`agentflow merge-unblock` gives each its next step")
    return "\n".join(lines)


def _needs_robert(detail: str) -> bool:
    """A hold only the owner clears: a needs-robert: comment or a path section 3a
    reserves. Drafts, stacked bases, missing reviews and machine waits are work
    for the builder, reviewer or overseer."""
    return detail == "a needs-robert: comment" or detail.startswith("touches ")


def _settings_or_none():
    """config.load() when the install has one, else None - no settings means no
    trusted logins, so every needs-robert: hold stands (the fail-closed answer)."""
    try:
        from agentflow_loop import config
        return config.load()
    except Exception:                                                     # noqa: BLE001
        return None


def main(args) -> int:
    # The public CLI edge takes `agentflow merge`'s two pre-effects refusals
    # verbatim, before slug resolution, gh or verify can run: a dispatched run
    # never reaches a merge surface, and a RepoMan seat only sweeps the repo
    # its [[repoman_grant]] assigns under the explicit "merge" action - exit 3
    # like safe_merge's. Internal callers (safe_merge's no-ref tail, the TUI's
    # PR pane) reach sweep() itself below and keep their own gates; this is
    # the command edge, not a new sweep gate, so nothing here widens an
    # interactive RepoMan either - the grant is adjudicated, never assumed.
    refusal = merge_identity.refuse_if_dispatched()
    if refusal:
        print(f"merge-ready: {refusal}")
        return 3
    actor = merge_identity.resolve_actor()
    repo_root = Path(args.repo).resolve()
    denied = merge_identity.repoman_refusal(actor, repo_root.name)
    if denied:
        print(f"merge-ready: {denied}")
        return 3
    outcomes = sweep(repo_root, slug=args.slug, apply=args.apply, limit=args.limit,
                     settings=_settings_or_none())
    print(render(outcomes, args.apply))
    return 1 if any(o.action == "error" for o in outcomes) else 0
