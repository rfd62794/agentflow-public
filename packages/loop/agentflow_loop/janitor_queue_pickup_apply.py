"""The queue-pickup report's actions (Queue_Pickup_Janitor WP3).

Report-first: nothing here runs unless `[janitor.queue_pickup] apply = true`
and the janitor pass is live (not a dry run). The standalone
`agentflow queue-pickup` verb never applies.

Exactly ONE mechanical fix class: a `merged_still_open` row is moved to Done
through `service.mark_done` - the done_if_merged path, which re-proves the
merge itself - never a raw file edit. Before the call the row's status is
re-read and must still be what the report saw (a moved row is a no-op), the
repo must not be on `[repos] protected`, and `queue_block._ALLOWED` must have
the edge (Approved -> Done is not one, so an Approved row stays report-only).
The write carries the install's overseer actor; if the queue refuses that
actor the finding stays report-only with the refusal - permissions are never
widened here.

Everything else that needs a person is escalation: one mail per (row, class)
through disk_guard._mail_once (the seam the other kinds use), stamped in
`<state_dir>/janitor/queue_pickup_mail.json` with a cooldown, addressed to the
install's overseer only - no overseer, no mail. At most `max_escalations`
mails go out per pass; the rest wait for a later pass.
"""

from __future__ import annotations

import contextlib
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

FIX_CLASS = "merged_still_open"
#: Findings that mail the overseer. queued_waiting is pacing (next_approval
#: suggests one row per beat) and not_ours is another checkout's business.
ESCALATE = ("approved_held", "status_log_disagree", "merged_still_open",
            "in_progress_orphan", "no_runner", "unparseable")
#: mark_done re-fetches and re-proves the merge per row: a big backlog closes
#: over several passes, not in one long one.
MAX_FIXES_PER_PASS = 10
MAIL_STATE = "queue_pickup_mail.json"
_TOPIC = "janitor-queue_pickup"

#: The exact next command per class, for the mail.
_NEXT = {
    "approved_held": "agentflow queue-pickup (the report names the hold), then fix that gate",
    "status_log_disagree": "read the row's status log, then `agentflow queue set {repo} "
                           "{file} <right status> --expected <current status>`",
    "merged_still_open": "agentflow queue done {repo} {file}",
    "in_progress_orphan": "agentflow queue set {repo} {file} Blocked --expected "
                          "\"In progress\" --note \"orphaned run\"",
    "no_runner": "reassign {repo}/{file} to an agent this install runs, or claim it",
    "unparseable": "give {repo}/{file} a queue block (Queue_Legacy_Conversion's "
                   "`queue normalize` once it lands)",
}


def _overseer(settings) -> str:
    try:
        from agentflow_loop import hardware_alerts
        return hardware_alerts._overseer_actor(settings) or ""
    except Exception:                                                    # noqa: BLE001
        return ""


def default_seams(settings, send_mail=None) -> SimpleNamespace:
    """The real readers/writers. `send_mail` is the janitor pass's own seam;
    without it nothing mails (absent means skip, never probe)."""
    def read_status(repo: str, file: str) -> str | None:
        from directive_queue_mcp import service, store
        info = service._find(repo, file)
        return None if info is None else store.read_state(info.path).status

    def mark_done(repo: str, file: str, actor: str, note: str, expected: str) -> dict:
        from directive_queue_mcp import service
        return service.mark_done(repo, file, actor=actor, note=note,
                                 expected_status=expected)

    return SimpleNamespace(read_status=read_status, mark_done=mark_done,
                           send_mail=send_mail, overseer=lambda: _overseer(settings),
                           is_protected=lambda repo: str(repo).lower() in {
                               str(p).lower() for p in getattr(settings, "protected", ())})


def _edge_allowed(status: str | None) -> bool:
    from agentflow_core.domain import queue_block as qb
    return "Done" in (qb._ALLOWED.get(status) or set())


def _fix(f: dict, seams, actor: str, counts: dict) -> tuple[str, bool]:
    """(outcome, closed) for one merged_still_open finding."""
    repo, file = f["repo"], f["file"]
    seen = (f.get("data") or {}).get("status")
    if seams.is_protected(repo):
        return "report-only (protected repo)", False
    if not _edge_allowed(seen):
        return f"report-only ({seen} -> Done is not a legal edge)", False
    if not actor:
        return "report-only (this install names no overseer actor)", False
    try:
        now_status = seams.read_status(repo, file)
    except Exception as exc:                                             # noqa: BLE001
        return f"report-only (status unreadable: {type(exc).__name__})", False
    if now_status != seen:
        return f"no-op (status moved: {seen} -> {now_status})", False
    counts["fixes"] += 1
    try:
        res = seams.mark_done(repo, file, actor,
                              "queue-pickup janitor: branch merged while the row "
                              f"stayed {seen}", seen)
    except Exception as exc:                                             # noqa: BLE001
        res = {"error": f"{type(exc).__name__}: {exc}"}
    if not isinstance(res, dict) or "error" in res:
        err = res.get("error", "no result") if isinstance(res, dict) else "no result"
        return f"report-only (refused for {actor}: {str(err)[:160]})", False
    return "done", True


def _mail_text(f: dict, outcome: str = "") -> str:
    nxt = _NEXT.get(f["detector"], "agentflow queue-pickup").format(
        repo=f["repo"], file=f["file"])
    tail = f" ({outcome})" if outcome else ""
    return (f"queue-pickup: {f['repo']}/{f['file']} {f['detector']}{tail} - "
            f"{f['reason']}. Next: {nxt}")[:600]


def _stamps_path(settings) -> Path:
    return Path(settings.state_dir) / "janitor" / MAIL_STATE


def _in_cooldown(settings, key: str, now: datetime, cooldown_s: float) -> bool:
    from agentflow_loop import disk_guard
    age = disk_guard._age_s(now, disk_guard._load_json(_stamps_path(settings)).get(key))
    return age is not None and 0 <= age < cooldown_s


def _prune(settings, now: datetime, cooldown_s: float) -> None:
    """Drop stamps past their cooldown so the file holds only live ones."""
    from agentflow_loop import disk_guard
    path = _stamps_path(settings)
    state = disk_guard._load_json(path)
    keep = {k: v for k, v in state.items()
            if (age := disk_guard._age_s(now, v)) is not None and 0 <= age < cooldown_s}
    if len(keep) != len(state):
        disk_guard._save_json(path, keep)


def _escalate(settings, f: dict, outcome: str, now: datetime, seams, cfg,
              counts: dict) -> str:
    from agentflow_loop import disk_guard
    send = getattr(seams, "send_mail", None)
    if send is None:
        return "escalation off (no mail seam)"
    to = seams.overseer()
    if not to:
        return "escalation off (no overseer to mail)"
    key = f"{f['detector']}:{f['repo']}/{f['file']}"
    cooldown_s = cfg.mail_cooldown_hours * 3600.0
    if _in_cooldown(settings, key, now, cooldown_s):
        return "escalated earlier (cooldown)"
    if counts["mails"] >= cfg.max_escalations:
        return f"escalation waits (max_escalations {cfg.max_escalations})"
    counts["mails"] += 1
    # _mail_once owns the stamp and the cooldown; its own address lookup falls
    # back to "all", so the send is pinned to the overseer resolved above.
    pinned = SimpleNamespace(send_mail=lambda st, _to, text, topic:
                             send(st, to, text, topic))
    disk_guard._mail_once(settings, key, _mail_text(f, outcome), _TOPIC, now, pinned,
                          cooldown_min=cfg.mail_cooldown_hours * 60.0,
                          state_name=MAIL_STATE)
    # _mail_once stamps only a send that succeeded
    return "escalated" if _in_cooldown(settings, key, now, cooldown_s) \
        else "escalation failed (send refused)"


def act(settings, report: dict, now: datetime, seams, cfg) -> list[dict]:
    """Run the fix class and the capped escalations over `report["findings"]`;
    one {repo, file, detector, action} per finding acted on or held. A finding
    that raises is recorded as failed and the pass goes on, so rows already
    closed stay in the report."""
    try:
        actor = seams.overseer() or ""
    except Exception:                                                    # noqa: BLE001
        actor = ""
    counts = {"fixes": 0, "mails": 0}
    actions: list[dict] = []
    with contextlib.suppress(Exception):         # the stamps are advisory
        _prune(settings, now, cfg.mail_cooldown_hours * 3600.0)
    for f in report.get("findings") or []:
        if not isinstance(f, dict) or f.get("detector") not in ESCALATE:
            continue
        try:
            actions.append(_act_one(settings, f, now, seams, cfg, actor, counts))
        except Exception as exc:                                         # noqa: BLE001
            actions.append({"repo": f.get("repo"), "file": f.get("file"),
                            "detector": f.get("detector"),
                            "action": f"failed ({type(exc).__name__}: {exc})"[:200]})
    return actions


def _act_one(settings, f: dict, now: datetime, seams, cfg, actor: str,
             counts: dict) -> dict:
    det = f["detector"]
    outcome, closed = "", False
    if det == FIX_CLASS:
        if counts["fixes"] >= MAX_FIXES_PER_PASS:
            outcome = f"report-only (max {MAX_FIXES_PER_PASS} fixes per pass)"
        else:
            outcome, closed = _fix(f, seams, actor, counts)
    if closed or outcome.startswith("no-op"):
        return {"repo": f["repo"], "file": f["file"], "detector": det,
                "action": outcome}
    mail = _escalate(settings, f, outcome, now, seams, cfg, counts)
    return {"repo": f["repo"], "file": f["file"], "detector": det,
            "action": "; ".join(x for x in (outcome, mail) if x)}
