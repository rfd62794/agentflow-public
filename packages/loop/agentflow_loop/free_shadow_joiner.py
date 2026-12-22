"""shadow-review's outcome half: grading a MERGE/FIX/HOLD prediction against
what the queue shows actually happened to the row.

Truth, first match wins: the head pushed past the predicted sha is FIX (the
author kept working after the prediction); a Blocked row the verify lane
bounced (not_safe or conflict) is FIX; a Superseded row is HOLD; a row at
Done or Done (legacy) - mark_done refuses unless the branch tip is an
ancestor of main, so Done means merged - is MERGE when the head did not
move. A row Blocked for any other reason, or still in Review, proves
nothing: the joiner returns None and the row stays pending, the same
discipline review-triage keeps.

The note carries the truth (`truth=<X>; <why>`) so the promotion gate reads
it back through truth_of() without re-deriving. false_safe() names the miss
the gate cares about most: MERGE predicted against a FIX or HOLD truth.
"""

from __future__ import annotations

import re

TRUTHS = ("MERGE", "FIX", "HOLD")

_TRUTH_RE = re.compile(r"truth=(MERGE|FIX|HOLD)\b")


def _id_parts(row_id) -> tuple[str, str, str]:
    """shadow-review:<repo>/<file>:<sha> -> (repo, file, sha); empties on a
    shape the emitter never wrote. A local copy of
    free_ramp_joiners._id_parts - importing that module here would close an
    import cycle."""
    rest = str(row_id or "").split(":", 1)
    tail = rest[1] if len(rest) == 2 else ""
    repo, _, tail = tail.partition("/")
    file, _, key = tail.rpartition(":")
    return repo, file, key


def truth_of(note) -> str | None:
    """The truth a join note records (`truth=<X>; <why>`), or None."""
    m = _TRUTH_RE.match(str(note or ""))
    return m.group(1) if m else None


def false_safe(prediction, truth) -> bool:
    """The dangerous miss: MERGE predicted where the truth was FIX or HOLD."""
    return str(prediction).upper() == "MERGE" \
        and str(truth).upper() in ("FIX", "HOLD")


def _grade(prediction: str, truth: str, why: str):
    """correct on an exact match; partial when both said not-MERGE but named
    different stops (FIX vs HOLD - the model saw the trouble, misjudged its
    shape); wrong when exactly one side is MERGE."""
    if prediction == truth:
        verdict = "correct"
    elif prediction != "MERGE" and truth != "MERGE":
        verdict = "partial"
    else:
        verdict = "wrong"
    return verdict, f"truth={truth}; {why}"


def join(row: dict, ctx):
    """(verdict, why) or None while the row's fate is still open. An "other"
    prediction - claim() could not parse a verdict - discards at once."""
    prediction = str(row.get("prediction") or "")
    if prediction == "other":
        return "discarded", "unparseable verdict"
    repo, file, sha = _id_parts(row.get("id"))
    if not repo or not file or not sha or prediction not in TRUTHS:
        return None
    d = ctx.directive(repo, file)
    if d is None:
        return None                               # the row is gone; stays unresolved
    status = str(getattr(d, "queue_label", "") or "").strip()
    head = str(ctx.head_commit(d) or "")
    if head and head != sha:
        return _grade(prediction, "FIX", f"head moved on to {head[:12]}")
    if status == "Blocked":
        rep = ctx.verify_report(repo, str(getattr(d, "branch", "") or ""), sha)
        if isinstance(rep, dict) and rep.get("outcome") in ("not_safe", "conflict"):
            return _grade(prediction, "FIX",
                          f"verify bounced ({rep.get('outcome')})")
        return None                           # blocked for other reasons proves nothing
    if status == "Superseded":
        return _grade(prediction, "HOLD", "row superseded")
    if status in ("Done", "Done (legacy)"):
        return _grade(prediction, "MERGE", f"row reached {status}")
    return None
