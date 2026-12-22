"""The review half of the merge rule, shared by every path that merges.

A merge needs BOTH a safe verify record for the head (merge_defer / verify) AND
a review verdict a reviewer made at that exact head. A test result - a local
`agentflow verify` record, a lane report, a shared-ledger result, a peer's
`safe-merge: verified` line - is never the second half.

What counts as a review (docs/COLLABORATION.md section 3c):

- the stored verdict for the head: the review step's, or one recorded by hand
  with `agentflow review-record`;
- a PR comment from a trusted login ([accounts.*]) whose WHOLE body is
  `VERDICT: MERGE @ <sha>` (or MERGE_WITH_NITS, APPROVED) and
  `reviewer: <who>, head <sha>` at the full head, optionally with the
  safe-merge line and the Claude Code footer. Anything else in it: no approval.

A stored NEEDS_CHANGES holds. So does any other comment that mentions a verdict
or rejection and either names the head (any author) or is newer than the
approval (trusted author, sha or not). A trusted comment older than a later
approval or the stored verdict is superseded by it. The tools' own test records are not
review comments. In doubt, hold.
"""

from __future__ import annotations

import json
import os
import re
from datetime import datetime, timezone
from pathlib import Path

from agentflow_loop import (merge_builder, merge_hold_clear, merge_identity,
                            merge_peer_evidence, review_step)

COMMENT_SOURCE = "review-comment"
NO_VERDICT = "no stored review verdict for this head"
CHANGES_NEEDED = "CHANGES-NEEDED review at this head"
SELF_REVIEW = "reviewer is the builder"
NOT_ELIGIBLE = "the review verdict does not make this merge eligible"

_SHA = r"(?P<sha>[0-9a-fA-F]{40})"
_VERDICT_LINE = re.compile(rf"VERDICT: (?:MERGE|MERGE_WITH_NITS|APPROVED) @ {_SHA}", re.IGNORECASE)
_REVIEWER_LINE = re.compile(rf"reviewer: (?P<who>[\w .,=/()-]+), head {_SHA}", re.IGNORECASE)
_SAFE_LINE = re.compile(
    r"safe-merge: verified (?P<sha>[0-9a-f]{7,40}) - [^\n]*?"
    r"(?:\d+ passed, 0 failed(?:, \d+ skipped)?|-> exit 0)", re.IGNORECASE)
_FOOTER = "\U0001F916 Generated with [Claude Code](https://claude.com/claude-code)"
# words, not phrasings: a comment that is not an approval and uses one holds
_MENTION = re.compile(
    r"verdict|reject|merg|approv|chang|block|\bhold|nack|rework|revert", re.IGNORECASE)
# the tools' own test and deferral records
_RECORD_START = re.compile(
    r'\s*(?:verify \S+ @ \S+ merged onto |\{"evidence_ref"|#\d+ at [0-9a-f]+ verified on the laptop: )')
_RECORD_END = re.compile(r"Posted by `agentflow (?:merge|merge-ready|cloud-watch)`")
_HEXES = re.compile(r"\b[0-9a-fA-F]{7,40}\b")
_FULL_SHA = re.compile(r"[0-9a-f]{40}")
_NO_ACTORS = frozenset({"", "unknown", "dispatched", "cli"})
_VERDICTS = {"MERGE": "MERGE", "MERGE_WITH_NITS": "MERGE_WITH_NITS",
             "NEEDS_CHANGES": "NEEDS_CHANGES", "CHANGES-NEEDED": "NEEDS_CHANGES"}


def _names_head(sha: str, head: str) -> bool:
    return head.lower().startswith(sha.lower())


def _parse_approval(body: str) -> tuple[str, str] | None:
    """(head, reviewer) when the whole body is an approval, else None."""
    lines = [line.rstrip() for line in body.splitlines() if line.strip()]
    if lines and lines[-1] == _FOOTER:
        lines.pop()
    found = {p: [m for m in map(p.fullmatch, lines) if m]
             for p in (_VERDICT_LINE, _REVIEWER_LINE, _SAFE_LINE)}
    verdicts, reviewers, safe = found.values()
    if len(verdicts) != 1 or len(reviewers) != 1 or len(safe) + 2 != len(lines):
        return None
    head, who = verdicts[0]["sha"].lower(), reviewers[0]["who"].strip()
    if (reviewers[0]["sha"].lower() != head or _MENTION.search(who)
            or not all(_names_head(m["sha"], head) for m in safe)):
        return None
    return head, who


def _is_tool_record(body: str) -> bool:
    lines = body.strip().splitlines()
    return bool(_RECORD_START.match(body) or (lines and _RECORD_END.match(lines[-1])))


def _not_before(created, reviewed: str) -> bool:
    try:
        return datetime.fromisoformat(str(created)) >= datetime.fromisoformat(reviewed)
    except (TypeError, ValueError):
        return True                                  # unknown order: it holds


def _from_comments(comments, head: str, trusted,
                   reviewed_at: str | None) -> tuple[bool, dict | None]:
    """(CHANGES-NEEDED at head, the newest qualifying approval). `reviewed_at`
    is the stored verdict's time, None when nothing is stored."""
    approval, approved_at, others = None, 0, []
    for i, c in enumerate(comments or []):
        if not isinstance(c, dict):
            continue
        body = c.get("body") or ""
        login = str((c.get("author") or {}).get("login") or "")
        parsed = _parse_approval(body)
        if parsed:
            if login in trusted and parsed[0] == head.lower():
                approval, approved_at = {"verdict": "MERGE", "source": COMMENT_SOURCE,
                                         "login": login, "reviewer": parsed[1], "sha": head}, i
        # a whole-comment hold-clear (bare, or signed with cleared-by:) speaks to
        # the needs-robert: hold: no approval, no rejection; extra text is a mention
        elif (not _is_tool_record(body) and not merge_hold_clear.is_clear_comment(body)
              and _MENTION.search(body.replace("safe-merge", ""))):
            others.append((i, c.get("createdAt"), login in trusted, body))
    for i, created, ours, body in others:
        if any(_names_head(h, head) for h in _HEXES.findall(body)):
            # a trusted comment OLDER than the review of this head (a later qualifying
            # approval comment, or the stored verdict) is superseded by it; an
            # untrusted author's never is
            if ours and ((approval is not None and i < approved_at)
                         or (reviewed_at and not _not_before(created, reviewed_at))):
                continue
            return True, None
        if not ours:
            continue
        if approval:
            if i > approved_at:
                return True, None
        elif reviewed_at is not None and _not_before(created, reviewed_at):
            return True, None
    return False, approval


def review_at(settings, *, repo: str, branch: str, head: str, comments) -> dict | None:
    """The review verdict on record for exactly `head`, or None."""
    if not head:
        return None
    reviews = getattr(settings, "reviews", None)
    stored = review_step.stored_verdict(Path(reviews), repo, branch, head) if reviews else None
    if stored is not None and str(stored.get("sha") or head) != head:
        stored = None
    changes, approval = _from_comments(
        comments, head, merge_peer_evidence.trusted_logins(settings),
        None if stored is None else str(stored.get("reviewed_at") or ""))
    if changes:
        return {"verdict": "NEEDS_CHANGES", "source": COMMENT_SOURCE, "sha": head}
    return stored if stored is not None else approval


def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.casefold()).strip("-")


_FIELD_SPLIT = r"[,\s=:;()/\[\]]+"


def _first_word(text: str) -> str:
    return _slug(next((w for w in re.split(_FIELD_SPLIT, text) if w), ""))


def is_self_review(verdict: dict, builder: str | None) -> bool:
    """The builder named as the reviewer, its parent actor, or the recorder,
    whatever the case or punctuation. A hyphenated actor name also matches
    inside a longer one (`subagent-of-<builder>`); a bare account name matches
    only a whole word, or every `claude-*` overseer would count as `claude`.

    Own subagents are unique entities (docs/COLLABORATION.md section 3c,
    Robert 2026-12-12): a reviewer that names a subagent may have the builder
    as its parent actor and recorder. A reviewer that IS the builder is still
    a self-review."""
    who = _slug(builder or "")
    if not who:
        return False
    reviewer = str(verdict.get("reviewer") or "")
    first = _first_word(reviewer)
    if who in (_slug(reviewer), first):
        return True
    if first == "subagent" or first.startswith("subagent-"):  # names a subagent
        return False
    for field in ("reviewer", "recorded_by"):
        text = str(verdict.get(field) or "")
        if any(_slug(word) == who for word in re.split(_FIELD_SPLIT, text)):
            return True
        if "-" in who and f"-{who}-" in f"-{_slug(text)}-":
            return True
    return False


def _row_log(repo_root, branch) -> list:
    from agentflow_loop import safe_merge
    try:
        return safe_merge._directive_log(repo_root, branch)
    except Exception:                                                # noqa: BLE001
        return []


def _load_settings():
    from agentflow_loop import config
    try:
        return config.load()
    except config.ConfigError:
        return None


def review_hold(settings, repo_root, branch: str, head: str, view: dict) -> str | None:
    """Why the review half is not met for `head`, or None. For the merge paths
    with no MergeFacts: the sweep, the PR pane, cloud-watch, a bare branch.
    `view` is the `gh pr view` payload ({"comments": []} when there is no PR)."""
    if "comments" not in (view or {}):
        return "could not read the PR comments for review verdicts"
    settings = settings if settings is not None else _load_settings()
    try:
        verdict = review_at(settings, repo=Path(repo_root).name, branch=branch,
                            head=head, comments=view["comments"])
    except Exception:                                                # noqa: BLE001
        return "the review verdict lookup failed"
    if verdict is None:
        return NO_VERDICT
    if verdict.get("verdict") == "NEEDS_CHANGES":
        return CHANGES_NEEDED
    if is_self_review(verdict, merge_builder.builder_of(
            view, _row_log(repo_root, branch), settings)):
        return SELF_REVIEW
    if not review_step.merge_eligible(
            {"safe": True, "sha": head}, verdict,
            trusted_logins=merge_peer_evidence.trusted_logins(settings)):
        return NOT_ELIGIBLE
    return None


# --- recording a review by hand (`agentflow review-record`) -------------------


def _gh_pr_view(repo_root, n: int, *, head: str, only_remote=None):
    """(view, None) for PR `n` on the fork `agentflow merge` would resolve,
    else (None, why)."""
    from agentflow_loop import safe_merge
    seams = safe_merge.default_seams(repo_root)
    res = safe_merge._resolve(repo_root, n, seams=seams, expect_head=head,
                              only_remote=only_remote)
    if res.error or res.defer:
        return None, res.error or res.defer
    raw = seams.gh("pr", "view", str(n), "--repo", res.slug, "--json",
                   "headRefOid,headRefName,author,state")
    if raw is None:
        return None, "gh pr view failed"
    return json.loads(raw), None


def record(settings, repo_root, n: int, *, head: str, verdict: str, reviewer: str,
           actor: str, env=None, pr_view=None, only_remote=None) -> tuple[bool, str]:
    """Store a reviewer's verdict for PR `n` at `head`. (ok, message)."""
    env = os.environ if env is None else env
    if merge_identity.refuse_if_dispatched(env):
        return False, "dispatched runs never record reviews (AGENTFLOW_DISPATCHED is set)"
    if (actor or "").strip() in _NO_ACTORS:
        return False, f"actor {actor or '<unset>'} - only a named actor records a review"
    denied = merge_identity.repoman_refusal(actor, Path(repo_root).name, env=env)
    if denied:
        return False, denied
    head = (head or "").strip().lower()
    if not _FULL_SHA.fullmatch(head):
        return False, "--head must be the full 40-character head sha"
    value = _VERDICTS.get((verdict or "").strip().upper())
    if value is None:
        return False, "--verdict must be MERGE, MERGE_WITH_NITS or CHANGES-NEEDED"
    reviewer = " ".join((reviewer or "").split())
    if not reviewer:
        return False, "--reviewer is required"
    if pr_view is None:
        view, why = _gh_pr_view(repo_root, n, head=head, only_remote=only_remote)
    else:
        view, why = pr_view(repo_root, n)
    if view is None:
        return False, why
    if view.get("headRefOid") != head:
        return False, (f"{head[:12]} is not the current head of #{n} "
                       f"({str(view.get('headRefOid') or '?')[:12]}) - review the new head")
    if view.get("state") != "OPEN":
        return False, f"#{n} is not open"
    branch = view.get("headRefName") or ""
    saved = {"verdict": value, "sha": head, "repo": Path(repo_root).name, "branch": branch,
             "pr": n, "reviewer": reviewer, "recorded_by": actor,
             "source": "review-record",
             "reviewed_at": datetime.now(timezone.utc).isoformat(timespec="seconds")}
    builder = merge_builder.builder_of(view, _row_log(repo_root, branch), settings)
    if value != "NEEDS_CHANGES" and is_self_review(saved, builder):
        return False, (f"{SELF_REVIEW} ({builder}) - have a different fresh subagent "
                       "review, or another actor record another reviewer")
    reviews = Path(settings.reviews)
    old = review_step.stored_verdict(reviews, saved["repo"], branch, head)
    if old is not None and old["verdict"] == "NEEDS_CHANGES" and value != "NEEDS_CHANGES":
        return False, (f"{CHANGES_NEEDED} is already stored - fix the findings and "
                       "review the new head")
    path = review_step.save_verdict(reviews, saved["repo"], branch, head, saved)
    return True, f"recorded {value} for #{n} at {head[:12]} by {reviewer}: {path}"
