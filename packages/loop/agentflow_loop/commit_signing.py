"""The unsigned-commit audit shared by `agentflow verify` and `agentflow merge-ready`
(Commit_Signing_Health_Directive). The doctor `commit signing:` probe row lives
in doctor.py; this module answers the other half of the incident: unsigned
commits must say why.

Which commits in a branch's range carry no `gpgsig` header, and whether each
one explains itself with an `Unsigned-Reason:` trailer - an unsigned commit
without the trailer is indistinguishable from a mistake (the helper-outage
workaround makes commits with `git -c commit.gpgsign=false`). Trailer-less
unsigned commits are a finding: a warn riding the report, never a refusal.
"""

from __future__ import annotations

import re

from agentflow_loop import commit_trailers

_GPGSIG_RE = re.compile(r"^gpgsig ", re.MULTILINE)
_UNSIGNED_REASON_RE = re.compile(r"^Unsigned-Reason:[ \t]*(.*)$", re.MULTILINE)


def unsigned_commits(repo, base_sha: str, head: str, git) -> list[dict]:
    """The commits in `base_sha..head` carrying no `gpgsig` header, oldest first:
    [{"sha", "reason"}] where `reason` is the commit's `Unsigned-Reason:`
    trailer - "" when absent, which is the finding case. `git` is the
    (repo, *args) -> (code, out) seam; [] when git cannot answer: unsigned
    commits inform, they never decide."""
    code, out = git(repo, "rev-list", "--reverse", f"{base_sha}..{head}")
    if code != 0:
        return []
    rows = []
    for sha in out.split():
        c, body = git(repo, "cat-file", "-p", sha)
        if c != 0 or _GPGSIG_RE.search(body):
            continue
        m = _UNSIGNED_REASON_RE.search(body)
        rows.append({"sha": sha, "reason": m.group(1).strip() if m else ""})
    return rows


def render_unsigned(rows: list[dict]) -> list[str]:
    """The verify-render lines for unsigned_commits' rows: a count line that
    names the missing-trailer findings, then one line per commit (reason when
    it explains itself, MISSING marker when not). [] when there is nothing to
    say."""
    if not rows:
        return []
    missing = [u for u in rows if not u.get("reason")]
    lines = [f"  unsigned: {len(rows)} commit(s) with no gpgsig header"
             + (f" - {len(missing)} missing Unsigned-Reason:" if missing else "")]
    for u in rows[:5]:
        if u.get("reason"):
            lines.append(f"    {str(u.get('sha') or '')[:7]} {u['reason']}")
        else:
            lines.append("    " + commit_trailers.missing_trailer_message(u.get("sha")))
    if len(rows) > 5:
        lines.append(f"    +{len(rows) - 5} more")
    return lines
