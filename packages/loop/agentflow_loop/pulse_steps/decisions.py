"""The tick's human-attention steps: the numbered-decisions digest (what only
Robert can decide, sent once when the set changes) and the daily board pass
whose proposals ride the same notifier. Its helpers are shared with the
`decide`/`decisions` verbs, which is why they live here and `tick` re-exports
them until the surfaces step removes the shim.
"""

from __future__ import annotations

from datetime import datetime

from agentflow_loop import board, inbox, messages, tick_watchdog
from agentflow_loop.messages import Message
from agentflow_loop.pulse_steps import _log, default_deps, scoped_deps


def _decisions(settings, deps, directives=None, *, write: bool = True) -> list:
    from agentflow_loop import decisions as dec
    if directives is None:
        directives = deps.directives()
    # Advisory only: unmet_offline answers held/unheld without the per-dep git
    # fetches unmet performs - 2026-11-16 measured `agentflow decisions` at
    # 173s inside pending() on workspace fetches. A dep whose merge cannot be
    # proven offline stays listed as held, which is the honest digest answer.
    unmet = getattr(deps, "unmet_offline", None) or getattr(deps, "unmet", None)
    return dec.number(dec.pending(directives, unmet=unmet,
                                  tip_ts=getattr(deps, "branch_tip_ts", None)),
                      settings.decisions_file, write=write)


def _coverage_gaps(settings, directives, now: datetime) -> list:
    """Repo names for the digest's coverage section; a scan failure just omits it."""
    try:
        from agentflow_loop import coverage
        return coverage.digest_gaps(settings, directives=directives, now=now)
    except Exception as exc:
        _log(settings, f"coverage digest failed: {exc}")
        return []


def _open_followups() -> list:
    """Open items in this checkout's docs/FOLLOWUPS.md for the digest's one-line
    count; like coverage gaps, a failure just omits the line."""
    try:
        from agentflow_loop import config, followups
        return [i for i in followups.load(config.REPO_ROOT / "docs" / "FOLLOWUPS.md")
                if not i.closed]
    except Exception:
        return []


def _focus_collapse(settings, items: list, now: datetime) -> tuple[list, str | None]:
    """The hard/hyper second stage on the ranked decisions list (hyper-focus
    spec §2.2): family rows keep their rank order, everything else folds into
    one count line. Any failure returns the list untouched - a focus read must
    never lose the digest."""
    try:
        from agentflow_loop import attention_focus, focus_state
        if focus_state.current(settings, now) not in focus_state.LEVELS:
            return items, None
        return attention_focus.collapse(items, lambda d: d.repo,
                                        board.focus_repos(settings))
    except Exception as exc:
        _log(settings, f"attention collapse failed: {exc}")
        return items, None


def decisions_pass(settings, deps, now: datetime, notify_fn) -> dict:
    """Tell Robert what only he can decide - once, and only when the set changes."""
    from agentflow_loop import decisions as dec

    # Sub-phase names (Pulse_Watch_Stall WP4): an attention hard stop at
    # "decisions pass" now names the call inside that actually held it.
    tick_watchdog.note_step("decisions: scan")
    directives = deps.directives()
    tick_watchdog.note_step("decisions: pending")
    items = _decisions(settings, deps, directives)
    if not items:
        return {"sent": False, "reason": "nothing waiting"}
    tick_watchdog.note_step("decisions: focus")
    items, collapsed = _focus_collapse(settings, items, now)
    # The coverage section rides inside a message that was already going out - a
    # gap alone never sends one (the fingerprint below stays decisions-only).
    tick_watchdog.note_step("decisions: coverage")
    text = dec.render(items, coverage=_coverage_gaps(settings, directives, now),
                      followups=_open_followups(), now=now)
    if collapsed:
        text = f"{text}\n{collapsed}" if text else collapsed

    tick_watchdog.note_step("decisions: notify")
    fingerprint = ",".join(f"{d.n}{d.status[:1]}" for d in items) + f"|{collapsed or ''}"
    try:
        last = settings.decisions_sent.read_text(encoding="utf-8").strip()
    except OSError:
        last = ""
    if fingerprint == last:
        return {"sent": False, "reason": "unchanged since the last message"}

    # The digest's numbered lines and reply verbs are dec.render's grammar - they
    # ride in `affects` untouched; the contract wraps them with sender + ask.
    # `actions` gives button-capable channels one row per actionable item.
    result = messages.deliver(notify_fn, Message(
        sender=messages.sender_of(settings), category="action",
        what=f"{len(items)} waiting on you" if items
             else collapsed or "nothing waiting on you",
        affects=text,
        actions=tuple(a for d in items for a in dec.actions(d))))
    if result == "sent":
        settings.decisions_sent.parent.mkdir(parents=True, exist_ok=True)
        settings.decisions_sent.write_text(fingerprint, encoding="utf-8")
    _log(settings, f"decisions: {result} ({len(items)} waiting)")
    return {"sent": result == "sent", "waiting": len(items)}


def board_pass(settings, deps, now: datetime, notify_fn) -> None:
    """The daily board pass (board.due) plus its between-passes snapshot: facts,
    proposals for Robert to decide, and the once-a-day coverage map. A failure
    in any part is a log line, never a lost board pass."""
    if board.due(settings, now):
        try:
            result = board.run(settings, deps.directives(), fetch=True, now=now)
            board.mark_done(settings, now)
            _log(settings, f"board: {len(result['changes'])} facts, {len(result['proposals'])} proposals, focus={result['focus']}")
            if result["proposals"]:
                lines = [f"{label}: {text}" for label, text in result["proposals"][:8]]
                messages.deliver(notify_fn, Message(
                    sender=messages.sender_of(settings), category="action",
                    what=f"board: {len(lines)} proposal(s) to decide",
                    affects="\n".join(lines),
                    reply="reply yes/no P<n>"))
        except Exception as exc:                                       # noqa: BLE001
            _log(settings, f"board pass failed: {exc}")
        # The coverage map is the board pass's sibling: once a day, publish
        # a map. Rewrites docs/coverage/latest.{json,md} and commits them as
        # queue bookkeeping - but only when the map moved, so a quiet day
        # leaves the checkout untouched. Its own try: a coverage failure is
        # a log line, never a lost board pass.
        try:
            from agentflow_loop import coverage
            cov = coverage.refresh(settings, now=now)
            if cov.get("committed"):
                _log(settings, "coverage: snapshot refreshed and committed")
            elif cov.get("changed"):
                _log(settings, "coverage: snapshot rewritten, commit failed - left dirty")
            elif cov.get("skipped"):
                _log(settings, f"coverage: {cov['skipped']}")
        except Exception as exc:                                       # noqa: BLE001
            _log(settings, f"coverage refresh failed: {exc}")
    elif board.enabled(settings):
        # Between daily passes, keep the local site's lists one tick fresh.
        try:
            board.snapshot(settings, now)
        except Exception as exc:                                       # noqa: BLE001
            _log(settings, f"board snapshot failed: {exc}")


def apply_reply(settings, text: str, *, deps, actor) -> str:
    """`agentflow decide`: apply a digest reply such as 'retry 3' or 'drop 1,2'.
    `tick.apply_reply` keeps the public signature (deps optional, actor defaulting
    to CLI_ACTOR) and delegates here."""
    from agentflow_loop import decisions as dec

    if board.enabled(settings):
        from agentflow_board import run as board_run
        answered = board_run.answer(settings.board_file, text, settings.state_dir)
        if answered is not None:
            _log(settings, f"board decide {text!r} -> {answered}")
            return answered

    parsed = dec.parse_reply(text)
    if parsed is None:
        return f"not understood: {text}"
    deps = scoped_deps(settings, deps) if deps is not None else default_deps(settings)
    items = _decisions(settings, deps)
    now = datetime.now()

    def ask(question: str) -> None:
        trig = inbox.new_trigger("question", now, f"question:{now.isoformat()}", True, question=question)
        inbox.write(trig, settings.inbox)

    lines = dec.apply_reply(*parsed, items, service=deps.service, ask=ask,
                            actor=actor, approve_actor=actor, via_chat=False)
    _log(settings, f"decide {text!r} -> {lines}")
    return "\n".join(lines)


def numbered_decisions(settings, *, deps=None, write: bool = True) -> list:
    """The numbered decisions list every surface shares (digest, chat, `approve N`,
    the TUI). write=False is health's read-only read: same numbering, no rewrite
    of decisions.json."""
    deps = scoped_deps(settings, deps) if deps is not None else default_deps(settings)
    return _decisions(settings, deps, write=write)


def decisions_text(settings, *, deps=None) -> str:
    """`agentflow decisions`: what is waiting on Robert right now, numbered for `decide`."""
    from agentflow_loop import decisions as dec

    deps = scoped_deps(settings, deps) if deps is not None else default_deps(settings)
    directives = deps.directives()
    items = _decisions(settings, deps, directives)
    now = datetime.now()
    gaps = _coverage_gaps(settings, directives, now)
    return dec.render(items, coverage=gaps, followups=_open_followups(), now=now,
                      over_hard=dec.over_hard_rows(settings)) \
        or "nothing waiting on you"


def register_steps(registry) -> None:
    """Register this module's steps under the names run() has always used."""
    registry("decisions_pass", decisions_pass)
    registry("board_pass", board_pass)
