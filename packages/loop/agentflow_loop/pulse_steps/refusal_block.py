"""A refused dispatch stops retrying: classify the dispatch error and, for a
deterministic refusal, Block the row once instead of re-refusing every pass.

`service._dispatch` returns `"sandbox needs refused: ..."` (and the lint gate
returns `"directive lint failed ..."`) before any claim - the row stays
Approved, and the tick used to try the identical dispatch every pass
(Help_Menu_By_Intent, 14:21 and 14:38 on 2026-11-08, the same refusal each
time). A sandbox refusal, and a lint refusal citing only text findings, cannot
change without a human editing the directive or the grants, so the answer is a
Block, not a retry; a lint refusal citing a repo-state finding keeps retrying
(see REPO_STATE_LINT_CODES). Everything else - `held`
results (which never reach this path), gate-check failures, claim races,
network and unknown errors - keeps today's behavior.

The Blocked note deliberately avoids the generic-dead-run text
("is gone and the directive never moved"): `_auto_retry_cause` only retries
GENERIC_DEAD_RUN blocks, and this row must not come back.
"""

from __future__ import annotations

#: Errors that cannot resolve without a human edit; anything else is a maybe.
DETERMINISTIC_PREFIXES = ("sandbox needs refused", "directive lint failed")

#: Lint findings that depend on repo state and can clear when the base changes.
REPO_STATE_LINT_CODES = ("dispatch-path-missing", "dispatch-check-failed",
                         "read", "branch-conflict")

HOLD_REASON = "dispatch refused (deterministic, no retry)"


def deterministic_reason(error: str) -> str | None:
    """The matched prefix for a deterministic refusal, else None."""
    text = str(error or "")
    for prefix in DETERMINISTIC_PREFIXES:
        if text.startswith(prefix):
            if prefix == "directive lint failed" and any(
                    f"[{code}]" in text for code in REPO_STATE_LINT_CODES):
                # Findings render as `[code]` (Finding.__str__), so a bare
                # substring match would hit 'read' inside 'already'/'thread'
                # or inside a message/path and keep a deterministic refusal
                # retrying forever.
                return None
            return prefix
    return None


def block_refused(deps, repo: str, file: str, error: str, out: dict) -> bool:
    """Block the row once for a deterministic refusal. Returns True when this
    pass is done with the row - blocked, or the Block write itself failed (the
    failure is recorded and the row is still not retried this pass); False
    when the error is not deterministic and the caller keeps today's path."""
    if deterministic_reason(error) is None:
        return False
    result = deps.set_status(
        repo, file, "Blocked", "Approved",
        note=f"{HOLD_REASON}: {error}"[:300])
    if isinstance(result, dict) and "error" in result:
        out["errors"].append(
            f"{repo}/{file}: refusal Block failed: {result['error']}")
        return True
    out["blocked"].append(f"{repo}/{file}")
    return True
