"""The deferral instinct of `agentflow merge`: one pure decision, defer on doubt.

Robert's rule (COLLABORATION.md section 3a): Devin merges safe, verified PRs
under the same rules as Claude, and when unsure it defers to Robert rather
than merges. The sweep's holds catch what they were built to catch; this is
the single decision a PR must positively pass before the suite even runs - a
failed or ambiguous lookup, an unverified or moved head, a missing stored
report or review verdict, a non-MERGEABLE PR, secrets-looking content, a
deploy/publish or visual path all return a reason, and only a clean pass
returns None. "No objection found" is never a merge.

defer_reason is pure: MergeFacts carries only what the caller already
fetched, and every field is optional so "the lookup failed" is a value -
None on any field a check needs is itself a defer reason, never a pass.
gather_facts does the fetching through the seams safe_merge already has.
"""

from __future__ import annotations

import fnmatch
import logging
import re
from dataclasses import dataclass
from pathlib import Path

from agentflow_loop import (
    evidence,
    merge_builder,
    merge_hold_clear,
    merge_hold_rules,
    merge_mergeable,
    merge_peer_evidence,
    merge_ready,
    merge_report_order,
    merge_review,
    review_step,
    secret_redact,
    verify_lane,
    verify_result_sig,
)

log = logging.getLogger(__name__)
NEEDS_ROBERT, TOOL_MARK = merge_hold_clear.NEEDS_ROBERT, merge_hold_clear.TOOL_MARK

# §3a's blog carve-out: publishing is Robert's alone.
_BLOG_PATHS = ("blog/*", "*/blog/*", "posts/*", "*/posts/*")

_SECRET_FILES = frozenset({".env", "secrets.env"})
_SECRET_RES = secret_redact.SECRET_RES

_SAFE_MERGE_RE = re.compile(r"safe-merge:\s*verified\s+([0-9a-fA-F]{7,40})")

# Pseudo `tier` values on synthesized reports (no effective_tier field) mapped
# to the verify tier their evidence actually represents. Only "merge-evidence"
# maps: it exempts itself from the declared-class check (an already-merged
# verdict is settled fact). "peer-comment", "local-verify" and "ledger" carry
# the tier they actually ran in `run_tier` (a peer line's `tier=<t>`, the
# evidence record's suite.run_tier, the result's effective_tier/tier); with
# none recorded the tier is unknown and a declared class defers (PR #1107
# review: both used to read as `full`, so a scoped run met a `full` floor).
_RAN_TIER = {"merge-evidence": "merge-evidence"}

# Actors that never merge: a lookup that could not say who is running, a
# dispatched (headless) stamp and the pre-identity "cli" all defer - merge_log
# lines and mark_done carry a real actor now.
_NO_MERGE_ACTORS = frozenset({"", "unknown", "dispatched", "cli"})

# Fields a check reads; a None on any is itself a defer reason, so a field
# added later cannot silently pass the function.
_REQUIRED = ("repo", "actor", "is_draft", "base", "expected_base", "mergeable",
             "head", "verified_sha", "files", "diff", "comment_bodies",
             "report", "verdict", "branch")


@dataclass(frozen=True)
class MergeFacts:
    """Everything defer_reason may look at, each field optional so a failed
    lookup is representable. `branch` and `directive_status` only feed
    hold_reason's vouch exception; absent, they fail safe (no vouch)."""
    repo: str | None = None
    actor: str | None = None
    is_draft: bool | None = None
    base: str | None = None
    expected_base: str | None = None
    mergeable: str | None = None
    head: str | None = None
    verified_sha: str | None = None
    files: list | tuple | None = None
    diff: str | None = None
    comment_bodies: list | tuple | None = None
    comment_authors: list | tuple | None = None
    report: dict | None = None
    verdict: dict | None = None
    lookup_errors: list | tuple | None = None
    branch: str | None = None
    directive_status: object = None
    mergeable_source: str | None = None
    mergeable_base_sha: str | None = None
    trusted_logins: frozenset | None = None
    builder: str | None = None       # who built the head (merge_builder.builder_of)
    hold_builder: str | None = None  # the queue row's builder only (row_builder)
    declared_class: str | None = None   # the row's `| Change class |`, if any


def hold_comment(comment_bodies, **clear) -> bool:
    """A `needs-robert:` comment still holds: merge_hold_clear.live_holds."""
    return bool(merge_hold_clear.live_holds(comment_bodies, **clear))


def verified_sha_in(comment_bodies) -> str | None:
    """The newest `safe-merge: verified <sha>` claim in these bodies, if any."""
    found = None
    for body in comment_bodies or []:
        match = _SAFE_MERGE_RE.search(body or "")
        if match:
            found = match.group(1)
    return found


def _secret_diff(diff: str) -> str | None:
    """The pattern CLASS of a secrets-looking added line, never its text."""
    for line in diff.splitlines():
        if not line.startswith("+") or line.startswith("+++"):
            continue
        for label, pattern in _SECRET_RES:
            if pattern.search(line):
                return label
    return None


def defer_reason(facts: MergeFacts) -> str | None:
    """The first reason this PR defers to Robert, or None when every check
    positively passes. Uncertainty always defers, never merges. When the
    suite evidence on record is a trusted peer's safe-merge comment rather
    than a stored lane report, the reason - and so the posted needs-robert
    note and the CLI line - states that source."""
    reason = _first_reason(facts)
    tier = (facts.report or {}).get("tier")
    if reason and tier in ("peer-comment", "local-verify"):
        reason += (f"; evidence: {tier} from "
                   f"{facts.report.get('verifier') or '?'}")
    return reason


def _first_reason(facts: MergeFacts) -> str | None:
    actor = (facts.actor or "").strip()
    if actor in _NO_MERGE_ACTORS:
        return (f"actor {actor or '<unset>'} - only a named interactive or "
                "delegated actor merges")
    if facts.repo in merge_ready.PROTECTED:
        return f"{facts.repo} is protected (production service) - Robert merges there himself"
    files = facts.files
    if facts.repo is not None and "blog" in str(facts.repo).lower():
        return "a blog repo - Robert publishes himself"
    if files is not None:
        if any(fnmatch.fnmatch(f, p) for f in files for p in _BLOG_PATHS):
            return "touches blog publishing - Robert publishes himself"
        hold = merge_ready.hold_reason(
            files, branch=facts.branch or "", diff=facts.diff or "",
            directive_status=facts.directive_status)
        if hold:
            return hold
        hits = merge_hold_rules.deploy_hits(files)
        if hits:
            return "touches deploy/publish/visual paths: " \
                   + ", ".join(sorted(hits)[:4])
        secret_file = next((f for f in files
                            if Path(f).name.lower() in _SECRET_FILES), None)
        if secret_file:
            return f"changes a secrets file: {secret_file}"
    if facts.diff is not None:
        secret = _secret_diff(facts.diff)
        if secret:
            return f"secrets-looking added line ({secret})"
    if facts.is_draft:
        return "draft PR"
    if facts.base != facts.expected_base:
        return f"based on {facts.base or '?'}, not {facts.expected_base or '?'}"
    if hold_comment(facts.comment_bodies, authors=facts.comment_authors,
                    trusted_logins=facts.trusted_logins or (), head=facts.head,
                    builder=facts.hold_builder, files=facts.files):
        return "a needs-robert: comment"
    if facts.mergeable != "MERGEABLE":
        return f"gh reports mergeable={facts.mergeable or 'missing'}, not MERGEABLE"
    if not facts.verified_sha:
        return "no verified sha on record"
    if not facts.head or len(str(facts.verified_sha)) < 7 \
            or not str(facts.head).startswith(str(facts.verified_sha)):
        return f"verified sha {facts.verified_sha} is not the current head"
    if facts.report is None:
        return "no stored verify report for this head"
    if not facts.report.get("safe"):
        if facts.report.get("outcome") == "inconclusive":
            # A suite kill is infrastructure, never a defect on the diff:
            # the defer reason says so rather than reading "not safe".
            why = facts.report.get("kill_reason") or "timeout"
            return (f"the stored verify report is inconclusive ({why}) - "
                    "the suite never judged the branch")
        return "the stored verify report is not safe"
    declared = (facts.declared_class or "").strip()
    if declared:
        # Item 8 of the change-classes directive: the recorded effective tier
        # must meet the declared class's floor. Pseudo-tier records map to
        # what they actually ran; an unrecorded or weaker tier defers, never
        # merges - and merge-evidence (already-merged verdicts) skips it.
        from agentflow_loop import verify_tier
        floor = verify_tier.class_floor(declared)
        raw = str(facts.report.get("tier") or "")
        ran = str(facts.report.get("effective_tier")
                  or facts.report.get("run_tier") or "").strip() \
            or (raw if verify_tier.tier_rank(raw) >= 0
                else _RAN_TIER.get(raw, ""))
        if ran != "merge-evidence" and not verify_tier.tier_meets(ran, floor):
            return (f"declared class {declared!r} requires a {floor} verify; "
                    f"the stored report ran {ran or 'an unrecorded tier'}")
    if facts.verdict is None:
        return merge_review.NO_VERDICT
    if facts.verdict.get("verdict") == "NEEDS_CHANGES":
        return merge_review.CHANGES_NEEDED
    if merge_review.is_self_review(facts.verdict, facts.builder):
        return merge_review.SELF_REVIEW
    if not review_step.merge_eligible(facts.report, facts.verdict,
                                      trusted_logins=facts.trusted_logins or ()):
        return "the review verdict does not make this merge eligible"
    tier = (facts.report or {}).get("tier")
    if tier in ("local-verify", "peer-comment", "ledger"):
        verifier = (facts.report or {}).get("verifier")
        if not verifier:
            return "no verifier identity on the evidence"
        if facts.builder is None:
            return "builder unknown"
        # a ledger verifier is an install name; the builder is an actor name, so match
        # it against every actor that install speaks for (docs/identity/<install>.actors)
        speaks = (facts.report or {}).get("verifier_actors") or ()
        # a peer or local verifier is a GitHub login or actor; the builder may be the
        # account that login maps to ([accounts] in settings), so compare that too
        account = (facts.report or {}).get("verifier_account")
        if verifier == facts.builder or account == facts.builder or facts.builder in speaks:
            return "verifier is the builder"
        if tier == "ledger":
            why = _ledger_independence(facts.builder, verifier,
                                       (facts.report or {}).get("install_actors"))
            if why:
                return why
    if facts.lookup_errors:
        return "lookup(s) failed: " + ", ".join(str(e) for e in facts.lookup_errors)
    missing = [name for name in _REQUIRED if getattr(facts, name) is None]
    if missing:
        return "missing facts: " + ", ".join(missing)
    return None


def _ledger_independence(builder: str, verifier: str, install_actors) -> str | None:
    """Why a ledger result from `verifier` is not independent of `builder`, or None.
    Actor names are not owned by one install: some are listed by none (a shared login,
    a tick), some by several. Only when exactly one install speaks for the builder can
    a result from another install be independent."""
    if not verifier:
        return "no verifier identity on the evidence"
    owners = builder_installs(builder, install_actors or {})
    if len(owners) != 1:
        return ("no single install speaks for the builder"
                if owners else "no install speaks for the builder")
    if verifier in owners:
        return "verifier is the builder"
    return None


def _signed(res: dict, seams) -> bool:
    try:
        return verify_result_sig.verified(res, verify_result_sig.identity_root(seams))
    except Exception:                                            # noqa: BLE001
        return False


def _actors_of(install: str, seams) -> list[str]:
    """Every actor name `install`'s key speaks for; just the install name if that
    list cannot be read (the builder check then still compares the bare name)."""
    try:
        from directive_queue_mcp import identity
        return sorted(identity.actors(verify_result_sig.identity_root(seams), install))
    except Exception:                                            # noqa: BLE001
        return [install]


def builder_installs(builder: str | None, install_actors: dict) -> list[str]:
    """The installs whose .actors list names `builder` (an install's own name counts)."""
    if not builder:
        return []
    return sorted(i for i, names in (install_actors or {}).items()
                  if builder == i or builder in (names or ()))


def _install_actors(seams) -> dict[str, list[str]]:
    """{install: actors it speaks for} for every install published in docs/identity.
    {} when the directory cannot be read: the ledger tier then defers (fail closed)."""
    try:
        from directive_queue_mcp import identity
        root = verify_result_sig.identity_root(seams)
        folder = root / identity.DIRECTORY
        signers = {f.name[:-len(".pub.sign")] for f in folder.glob("*.pub.sign")}
        listed = {f.name[:-len(".actors")] for f in folder.glob("*.actors")}
        if signers - listed:
            # a signing install with no list could speak for any name, so "only one
            # install lists the builder" can't be known: fail closed
            log.info("merge gate: no .actors list for %s; ledger tier defers",
                     ", ".join(sorted(signers - listed)))
            return {}
        names = signers | listed
        return {n: sorted(identity.actors(root, n)) for n in sorted(names) if n}
    except Exception:                                            # noqa: BLE001
        return {}


def _ledger_evidence(settings, seams, repo: str, branch: str,
                     head: str, author: str | None = None, *,
                     files=None, diff=None, builder=None,
                     branch_ref: str | None = None, pr_body: str = "",
                     repo_root=None, base: str | None = None) -> tuple | None:
    """(report, verdict) synthesized from the shared verify ledger's result
    chain for (repo, head): a request served by an install that is neither
    the requester nor the PR author is already the non-author property the
    gate wants. Linux cloud results route through `verify_cloud_evidence.accept`
    and return a report-only `ledger-cloud` pair with verdict=None (never
    replacing the review). None when unreadable or nothing qualifies.

    Every other (legacy-path) result must also carry a signature by the
    install it names (verify_result_sig): `install` is self-declared, so an
    unsigned or forged result never counts there, and a result from the
    builder's own install is not independent evidence."""
    if not head:
        return None
    try:
        from agentflow_loop import verify_lane_requests
        from agentflow_loop.verify_ledger import _fold
        ledger = getattr(seams, "ledger", None) \
            or verify_lane_requests.default_ledger(settings)
        if ledger is None:
            return None
        folds = _fold(ledger.read())
    except Exception:                                            # noqa: BLE001
        return None
    author = str(author or "")
    install_actors = _install_actors(seams)
    own = set(builder_installs(builder, install_actors))
    for _rid, slot in reversed(list(folds.items())):
        req, res = slot.get("request"), slot.get("result")
        if not req or not res or res.get("repo") != repo:
            continue
        rsha = str(res.get("sha") or "")
        if not rsha or not str(head).startswith(rsha):
            continue
        requester, verifier = str(req.get("requester") or ""), \
            str(res.get("install") or "")
        if not verifier or verifier == requester or (author and verifier == author):
            continue        # a self-answered or author-served request is not peer evidence
        # A configured cloud peer's result NEVER takes the legacy path below,
        # whatever platform it self-reports (it is self-reported, so forgeable).
        from agentflow_loop import verify_cloud_lane
        # Match peers loosely (strip, case-fold): a near-miss spelling must reach accept(),
        # which then refuses it, rather than fall to the legacy path.
        peers = {str(x).strip().casefold() for x in verify_cloud_lane.cloud_peers(settings)}
        # A Linux result that says it came from a local (non-cloud) install takes the
        # legacy path like any other platform's: since #1372 its verify can read safe when
        # the only skips are windows-only (Robert, 2026-12-12, RULES.md "Linux runs and
        # Windows-only tests"); no other Linux result leaves accept().
        linux_cloud = str(res.get("platform") or "").startswith("linux") \
            and res.get("install_kind") != "local"
        if linux_cloud or verifier.strip().casefold() in peers:
            from agentflow_loop import verify_cloud_evidence
            git = getattr(seams, "git", None)
            list_at_tip = list_at_base = tip_sha = None
            if repo_root is not None and git is not None:
                from agentflow_loop.verify_reports import _remote
                remote = _remote(Path(repo_root), repo)
                base_name = base or "main"
                c_tip, out_tip = git(repo_root, "rev-parse", "--verify", "-q",
                                     f"{remote}/{base_name}")
                tip_sha = out_tip.strip().splitlines()[0] \
                    if c_tip == 0 and out_tip.strip() else base_name
                list_at_tip = verify_cloud_evidence.read_skip_list_at(
                    git, repo_root, tip_sha)
                list_at_base = verify_cloud_evidence.read_skip_list_at(
                    git, repo_root, str(res.get("base_sha") or ""))
            ok, _ = verify_cloud_evidence.accept(
                settings, req, slot.get("claim"), res,
                head=head, files=files, diff=diff, builder=builder,
                branch_ref=branch_ref or branch, author=author,
                list_at_base=list_at_base, list_at_tip=list_at_tip,
                repo_root=repo_root, git=git, ledger=ledger, pr_body=pr_body,
                base_tip=tip_sha)
            if ok:
                n_skip = verify_cloud_evidence.raw_skipped(res)
                line = verify_cloud_evidence.report_line(
                    head, n_skip, str(res.get("skip_list_sha") or ""))
                report = {"repo": repo, "branch": branch, "sha": head,
                          "outcome": "safe", "safe": True, "line": line,
                          "counts": dict(res.get("counts") or {}),
                          "reasons": [], "conflicts": [], "new_failures": [],
                          "integrity": [], "tier": "ledger-cloud",
                          "run_tier": str(res.get("effective_tier")
                                          or res.get("tier") or "full"),
                          "verifier": verifier, "checked_at": res.get("at")}
                return (report, None)
            return None
        # Legacy path (its verdict is never used as the review): the builder's install must be knowable
        # and the result signed by the install it names. Cloud results above are
        # judged by accept() instead and never carry a verdict.
        if builder and len(own) != 1:
            return None     # which results are the builder's own can't be known: none count
        if not _signed(res, seams):
            # a signature is needed to COUNT a result, not to defer: an unsigned
            # green is skipped, but an unsigned red (a died, moved, expired or lost
            # run, or an install without a sign key) still decides, as on main. A
            # forged red can only delay a merge, never cause one.
            if res.get("safe") and res.get("outcome") == "safe":
                log.info("merge gate: ledger result for %s@%s by %r ignored: no valid "
                         "signature from that install", repo, rsha[:12], verifier)
                continue
            return None
        if verifier in own:
            # the builder's own install: a green from it is skipped so it cannot hide
            # an older, independent result (the gate would refuse it anyway); a red
            # from it is still failure evidence for this sha and decides
            if res.get("safe") and res.get("outcome") == "safe":
                continue
            return None
        report = verdict = None
        if res.get("safe") and res.get("outcome") == "safe":
            report = {"repo": repo, "branch": branch, "sha": head,
                      "outcome": "safe", "safe": True,
                      "line": str(res.get("line") or ""),
                      "counts": dict(res.get("counts") or {}),
                      "reasons": [], "conflicts": [], "new_failures": [],
                      "integrity": [], "tier": "ledger",
                      # no recorded tier is an unknown tier, never `full`:
                      # a declared class then defers (fail closed)
                      "run_tier": str(res.get("effective_tier")
                                      or res.get("tier") or ""),
                      "verifier": verifier, "checked_at": res.get("at"),
                      "verifier_actors": _actors_of(verifier, seams),
                      "install_actors": install_actors}
            verdict = {"source": "ledger", "verifier": verifier,
                       "requester": requester, "sha": head,
                       "install_actors": install_actors}
        return (report, verdict) if report else None
    return None


def gather_facts(view: dict, *, repo: str, actor, expected_base: str, n: int,
                 branch: str, head: str, settings, seams,
                 slug: str = "", repo_root=None, builder=None, hold_builder=None) -> MergeFacts:
    """The MergeFacts the caller can already see: the `gh pr view` fields, the
    diff seam's text, and the verify lane + review step's stored evidence for
    THIS head - never fabricated, so a PR the pipeline has not seen defers.
    Every lookup that failed lands in lookup_errors as a name, not an
    exception; with `settings is None` report and verdict stay None and the
    PR defers."""
    files = None
    raw_files = view.get("files")
    if isinstance(raw_files, list):
        files = [f.get("path", "") for f in raw_files if isinstance(f, dict)]
    bodies = authors = None
    raw_comments = view.get("comments")
    if isinstance(raw_comments, list):
        bodies, authors = [], []
        for c in raw_comments:
            if isinstance(c, dict):
                bodies.append(c.get("body") or "")
                authors.append({"login": (c.get("author") or {}).get("login"),
                                "created_at": c.get("createdAt")})
    errors = []
    if files is None:
        errors.append("files")
    if bodies is None:
        errors.append("comments")
    if "mergeable" not in view:
        errors.append("mergeable")
    diff = None
    diff_seam = getattr(seams, "diff", None)
    if diff_seam is not None:
        try:
            # the diff of the RESOLVED fork, as _merge_pr reads it; a
            # one-argument seam (tests, merge_ready's own) keeps its contract
            try:
                diff = diff_seam(n, slug or None)
            except TypeError:
                diff = diff_seam(n)
        except Exception:                                            # noqa: BLE001
            diff = None
    if diff is None:
        errors.append("diff")
    report = verdict = None
    state_dir = getattr(settings, "state_dir", None) if settings is not None else None
    if state_dir:
        try:
            report = verify_lane.stored_report(Path(state_dir), repo, branch, head)
        except Exception:                                            # noqa: BLE001
            errors.append("report")
    if report is not None and merge_report_order.in_future(report.get("checked_at")):
        # a stored report stamped later than now + skew is not evidence (the
        # stamps are unsigned JSON): the gate reads it as a failed lookup
        report = None
        errors.append("report-timestamp")
    lane_report = report
    # The verdict comes from a reviewer at this head and from nowhere else:
    # none of the test evidence below ever fills it.
    if settings is not None:
        try:
            verdict = merge_review.review_at(
                settings, repo=repo, branch=branch, head=head,
                comments=raw_comments if bodies is not None else None)
        except Exception:                                            # noqa: BLE001
            errors.append("verdict")
    # A peer install's signed safe-merge comment stands in for a verify report
    # this install lacks, when its author is in settings' trusted logins.
    # Never saved to state_dir.
    logins = merge_peer_evidence.trusted_logins(settings)
    peer = merge_peer_evidence.report_from_comments(
        bodies, authors=authors, head=head, trusted_logins=logins,
        repo=repo, branch=branch) if report is None else None
    if peer is not None:
        login = str(peer.get("verifier") or "")
        peer["verifier_account"] = merge_builder.account_of(login, settings) or login
    if report is None:
        report = peer
    # A ledger result chain stands in for the stored records a draft-PR row
    # (never a queue row) can never produce: request + result where the
    # serving install is neither the requester nor the PR author is the
    # non-author property the gate wants (a.7). Never saved to state_dir.
    if report is None:
        author = str((view.get("author") or {}).get("login") or "")
        led = _ledger_evidence(
            settings, seams, repo, branch, head,
            author=author or None, files=files, diff=diff, builder=builder,
            branch_ref=branch, pr_body=str(view.get("body") or ""),
            repo_root=repo_root, base=expected_base)
        if led:
            report = report or led[0]            # the report only, never led[1]
    # This install's own `agentflow verify` evidence stands in for a missing
    # lane report: the sha-keyed record `verify` wrote for this exact head.
    # Never copied into verify/ or reviews/ - it lives in MergeFacts for one
    # decision, so a pushed head invalidates it on its own. Beside a stored
    # lane report for the same head, the newest CONCLUSIVE verdict decides
    # (merge_report_order): an old lane timeout no longer blocks a newer green
    # local verify; a FAILED lane report never yields to a local record (only a
    # newer lane report replaces it), and integrity findings on either record
    # hold the merge.
    if state_dir and (report is None or report is lane_report):
        ev = evidence.read(repo, head, state_dir)
        if ev is not None and merge_report_order.in_future(ev.at):
            ev = None
            errors.append("evidence-timestamp")
        if ev is not None and (report is None
                               or merge_report_order.local_wins(report, ev)):
            suite = dict(ev.suite or {})
            safe = evidence.suite_is_clean(suite, ev.merged_tree)
            findings = merge_report_order.local_integrity(ev)
            by = ev.by or ""
            report = {"repo": repo, "branch": branch, "sha": head,
                      "outcome": "safe" if safe else "not_safe", "safe": safe,
                      "line": f"local verify by {by or '?'} @ {head[:12]}",
                      "counts": suite, "tier": "local-verify",
                      # the exec tier the local run used (evidence.py) - a
                      # record without one is unknown, never read as full
                      "run_tier": str(suite.get("run_tier") or ""),
                      "verifier": by, "checked_at": ev.at,
                      "verifier_account": merge_builder.account_of(by, settings) or by,
                      # integrity findings stay visible (and reviewable): a
                      # removal-only set can be waived by a reviewer verdict
                      "reasons": [f"integrity: {f}" for f in findings],
                      "conflicts": [], "new_failures": [],
                      "integrity": findings}
    # The row's declared change class is gate input (item 8): the stored
    # report's effective tier must meet its floor. A failed lookup counts
    # against the merge like every other lookup.
    declared_class = None
    dss = getattr(seams, "directive_status", None)
    if callable(dss) and branch:
        try:
            declared_class = getattr(dss(branch), "change_class", None)
        except Exception:                                            # noqa: BLE001
            errors.append("directive_status")
    mergeable = merge_mergeable.settle(view, n=n, head=head, base=expected_base,
                                       slug=slug, repo_root=repo_root,
                                       seams=seams)
    return MergeFacts(
        repo=repo, actor=actor, is_draft=view.get("isDraft"),
        declared_class=declared_class,
        base=view.get("baseRefName"), expected_base=expected_base,
        mergeable=mergeable, head=head,
        verified_sha=(report or {}).get("sha") or verified_sha_in(bodies),
        files=files, diff=diff, comment_bodies=bodies, comment_authors=authors,
        report=report, verdict=verdict, lookup_errors=errors,
        branch=branch,
        directive_status=getattr(seams, "directive_status", None),
        mergeable_source=view.get("mergeable_source"), trusted_logins=logins,
        mergeable_base_sha=view.get("mergeable_base_sha"), builder=builder,
        hold_builder=hold_builder)
