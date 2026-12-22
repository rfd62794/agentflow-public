"""The free lane's outcome joiners, extracted from free_ramp.py under the
600-line source cap. A joiner takes a prediction ledger row plus the sweep's
`ctx` seam and returns ("correct"|"wrong"|"discarded", why) or None while the
row's fate is still open. `free_ramp` re-imports JOINERS/_age_s/_id_parts, so
sweep and tests keep working against `free_ramp.X`.
"""

from __future__ import annotations

import re
from datetime import datetime

#: A skeletal-draft prediction whose fix file never materialises, and a
#: mail-draft prediction whose send never lands, eventually resolve discarded.
DISCARD_AFTER_S = 7 * 86400
MAIL_STALE_S = 86400


def _age_s(at, now: datetime) -> float:
    try:
        then = datetime.fromisoformat(str(at))
    except (TypeError, ValueError):
        return 0.0
    if then.tzinfo is None and now.tzinfo is not None:
        now = now.replace(tzinfo=None)
    return max(0.0, (now - then).total_seconds())


def _id_parts(row_id) -> tuple[str, str, str]:
    """<workload>:<repo>/<file>:<key> -> (repo, file, key); empties on a shape
    the emitters never wrote."""
    rest = str(row_id or "").split(":", 1)
    tail = rest[1] if len(rest) == 2 else ""
    repo, _, tail = tail.partition("/")
    file, _, key = tail.rpartition(":")
    return repo, file, key


def _ge(a, b) -> bool:
    """True when iso stamp a is at-or-after b, lexicographic on same-shape
    isoformat strings (both writers stamp timespec='seconds')."""
    return str(a or "") >= str(b or "") and bool(a)


def _join_review_triage(row: dict, ctx):
    """The row's terminal fate: Done proves PASS; Superseded, a verify-bounce
    Blocked or a head pushed past the predicted sha proves FLAG. A queue row
    gone past DISCARD_AFTER_S resolves discarded - the outcome never
    materialised; a fresh one stays pending while a just-filed row races
    the scanner."""
    repo, file, sha = _id_parts(row.get("id"))
    predicted = str(row.get("prediction") or "")
    if not repo or predicted not in ("PASS", "FLAG"):
        return None
    d = ctx.directive(repo, file)
    if d is None:
        if _age_s(row.get("at"), ctx.now) > DISCARD_AFTER_S:
            return ("discarded", "queue row gone past the stale horizon")
        return None

    def verdict(flag_was_right: bool, why: str):
        correct = (predicted == "FLAG") == flag_was_right
        return ("correct" if correct else "wrong", why)

    status = str(getattr(d, "queue_label", "") or "").strip()
    if status in ("Done", "Done (legacy)"):
        return verdict(False, f"row reached {status}")
    if status == "Superseded":
        return verdict(True, "row superseded")
    if status == "Blocked":
        rep = ctx.verify_report(repo, str(getattr(d, "branch", "") or ""), sha)
        if isinstance(rep, dict) and rep.get("outcome") in ("not_safe", "conflict"):
            return verdict(True, f"verify bounced ({rep.get('outcome')})")
        return None                           # blocked for other reasons proves nothing
    head = str(ctx.head_commit(d) or "")
    if head and sha and head != sha:
        return verdict(True, f"head moved on to {head[:12]}")
    return None


def _norm(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", str(text or "").lower())


def _join_blocked_classify(row: dict, ctx):
    """The confirmed classification: death_events.jsonl's signature when the
    deterministic table caught it, else the unknown_signatures.jsonl
    diagnosis line."""
    repo, file, _key = _id_parts(row.get("id"))
    predicted = str(row.get("prediction") or "")
    if not repo or not predicted:
        return None
    for ev in reversed(ctx.death_events):
        if str(ev.get("repo")) == repo and str(ev.get("directive")) == file \
                and _ge(ev.get("at"), row.get("at")):
            sig = str(ev.get("signature") or "")
            return ("correct" if predicted == sig else "wrong",
                    f"death event: {sig}")
    for un in reversed(ctx.unknowns):
        if str(un.get("repo")) == repo and str(un.get("directive")) == file \
                and _ge(un.get("at"), row.get("at")):
            diag = str(un.get("diagnosis") or "")
            if str(un.get("free_hint") or "") == diag == predicted:
                return None               # the lane wrote it - never self-graded
            needle = _norm(predicted)
            return ("correct" if needle and needle in _norm(diag) else "wrong",
                    f"unknown record: {diag[:80]}")
    return None


def _join_skeletal_draft(row: dict, ctx):
    """The drafted file's fate: promoted past Draft = correct; still absent
    past the stale horizon = discarded. Lint-bounced stays Draft (pending) -
    a promotion refusal is the deterministic gate working, not evidence."""
    parts = str(row.get("id") or "").split(":")
    sig = parts[1] if len(parts) >= 3 else ""
    if not sig:
        return None
    status = ctx.draft_status(sig)
    if status is None:
        if _age_s(row.get("at"), ctx.now) > DISCARD_AFTER_S:
            return ("discarded", "no fix file materialised")
        return None
    if status == "Draft":
        return None
    return ("correct", f"fix file at {status}")


def _join_mail_draft(row: dict, ctx):
    """note_sent writes most verdicts at send time. A human-signal row naming
    this prediction's id outranks the horizon - the exact-key rule: `edit` is
    a partial (the draft shipped reworked), `discard` is a discard. Else the
    joiner only discards a draft whose send never landed inside the window."""
    ident = str(row.get("id") or "")
    for sig in reversed(list(getattr(ctx, "human_signals", ()) or ())):
        if str(sig.get("source_id") or "") != ident:
            continue
        if str(sig.get("actor_class") or "human") != "human":
            continue                      # an overseer's row proves nothing here
        kind = str(sig.get("kind") or "")
        if kind == "edit":
            return ("partial", "human-signal: edited before use")
        if kind == "discard":
            return ("discarded", "human-signal: dropped unused")
        return None                               # a non-verdict kind proves nothing
    if _age_s(row.get("at"), ctx.now) > MAIL_STALE_S:
        return ("discarded", "no send inside the window")
    return None


JOINERS = {"review-triage": _join_review_triage,
           "blocked-classify": _join_blocked_classify,
           "skeletal-draft": _join_skeletal_draft,
           "mail-draft": _join_mail_draft}

# shadow-review's joiner lives in its own module; imported after JOINERS so
# neither module needs the other at import time.
from agentflow_loop import free_shadow_joiner                     # noqa: E402
JOINERS["shadow-review"] = free_shadow_joiner.join
# shadow-review-ac grades under the same truth rules - _id_parts drops the
# id prefix, so the same joiner parses shadow-review-ac:<repo>/<file>:<sha>.
JOINERS["shadow-review-ac"] = free_shadow_joiner.join
