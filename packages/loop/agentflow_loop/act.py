"""Apply a headless result: review notes, queue status suggestions, messages to Robert."""

from __future__ import annotations

import re
from datetime import datetime
from pathlib import Path

from agentflow_loop import headless as fallback, messages
from agentflow_loop.messages import Message


def _safe(part: str) -> str:
    """Sanitize a string for safe use in filenames."""
    return re.sub(r"[^A-Za-z0-9._-]", "_", part)


def write_note(reviews: Path, name: str, text: str) -> Path:
    reviews.mkdir(parents=True, exist_ok=True)
    path = reviews / name
    path.write_text(text, encoding="utf-8")
    return path


def apply(trigger: dict, result: dict | None, raw: str, now: datetime, *, reviews: Path, notify_fn, set_status) -> str:
    kind = trigger["kind"]
    if result is None and kind == "review-verdict":
        # A verdict-shaped block the strict contract parse dropped is still a
        # verdict - salvage it before the run is written off as unparsed (a.8).
        from agentflow_loop import review_step
        result = review_step.salvage_result(raw)
    if result is None:
        reason = fallback.failure_reason(raw)
        note = write_note(reviews, f"unparsed-{_safe(trigger['id'])}.md",
                          f"# Failed heartbeat result ({kind}, {reason})\n\n```\n{raw[-8000:]}\n```\n")
        messages.deliver(notify_fn, Message(
            sender="Claude", category="alert",
            what=f"heartbeat ({kind}) failed: {reason}",
            affects=f"the raw output is saved as {note.name}",
            reply="the trigger is tried again the next time it is detected"))
        return reason

    details = result.get("details_md", "")
    if kind == "review":
        write_note(reviews, f"{_safe(trigger['repo'])}--{_safe(Path(trigger['file']).stem)}.md",
                   f"# Review: {trigger['repo']} / {trigger['file']}\n\n- Branch: `{trigger['branch']}` @ {trigger['sha']}\n"
                   f"- Verdict: {result.get('verdict', '')}\n- Reviewed: {now:%Y-%m-%d %H:%M} (headless fallback)\n\n{details}\n")
    elif kind == "review-verdict":
        from agentflow_loop import review_step
        review = result.get("review") if isinstance(result.get("review"), dict) else None
        if review is None or review.get("verdict") not in review_step.VERDICTS:
            review = review_step.missing_verdict()
        write_note(reviews, f"{_safe(trigger['repo'])}--{_safe(Path(trigger['file']).stem)}@{trigger['sha'][:7]}.md",
                   f"# Review verdict: {trigger['repo']} / {trigger['file']}\n\n- Branch: `{trigger['branch']}` @ {trigger['sha']}\n"
                   f"- Verdict: {review['verdict']}\n- Reviewed: {now:%Y-%m-%d %H:%M} (verify lane)\n\n{details}\n")
        trigger["_review"] = review          # review_step.run_one reads it back to save the JSON + decide
    elif kind == "memory":
        write_note(reviews, f"memory-tidy-{now:%Y-%m-%d}.md", f"# Memory tidy proposals {now:%Y-%m-%d}\n\n{details}\n")

    change = result.get("status_change")
    if isinstance(change, dict) and kind != "review-verdict":
        line = change.get("note") or result["summary"]
        if kind == "exited" and change.get("status") == "Blocked":
            set_status(trigger["repo"], trigger["file"], "Blocked", "In progress", note=line)
        elif kind == "triage" and change.get("status") == "Queued":
            set_status(trigger["repo"], trigger["file"], "Queued", None,
                       assigned_to=change.get("assigned_to"), note=f"suggested by heartbeat: {line}")

    if kind == "question":
        q = str(trigger.get("question") or "").strip()
        messages.deliver(notify_fn, Message(
            sender="Claude", category="answer",
            what=f"re: {q}" if q else "your question",
            affects=details or result["summary"]),
            urgent=True)
    else:
        messages.deliver(notify_fn, Message(
            sender="Claude", category="fyi",
            what=str(result["summary"])))
    return "ok"
