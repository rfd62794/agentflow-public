"""The apply side of a deferral: one idempotent `needs-robert: <reason>` comment.

Kept in its own module so safe_merge.py stays under the size ratchet - the
decision lives in merge_defer, the command path in safe_merge, and only the
posting lives here. Idempotent on the (reason, actor) pair: rerunning on an
already-deferred PR posts nothing, so the PR shows one note per reason, not
one per run.
"""

from __future__ import annotations

from agentflow_loop import merge_defer


def already_posted(comment_bodies, reason: str, actor: str | None) -> bool:
    """A comment from this actor already opens with `needs-robert:` plus the
    first 60 chars of this reason - reposting adds nothing. The actor travels
    in the body's own "as <actor>" trailer, so a human note with the same
    opening never suppresses ours (the held gate catches those anyway)."""
    prefix = merge_defer.NEEDS_ROBERT + reason[:60]
    for body in comment_bodies or []:
        text = (body or "").lstrip()
        if text.startswith(prefix) and f"as {actor}" in text:
            return True
    return False


def post(seams, slug: str, n: int, *, reason: str, actor: str | None) -> bool:
    """Post the one `needs-robert: <reason>` note through the same gh seam the
    safe-merge line uses; False when gh refused (the caller logs error and
    still does not merge)."""
    body = (f"{merge_defer.NEEDS_ROBERT}{reason}\n\n"
            f"{merge_defer.TOOL_MARK} as {actor}.\n")
    return seams.gh("pr", "comment", str(n), "--repo", slug,
                    "--body", body) is not None
