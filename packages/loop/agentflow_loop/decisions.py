"""The decisions only Robert can make, put where he actually is.

The queue can now find work and dispatch it, but four transitions stay human and three
of them are the ones that stall: `Blocked -> Queued` (retry this), `-> Superseded` (drop
this), and `Review -> Done` (it is finished). On 2026-09-20 that was 14 directives
waiting - 10 in Review, 4 Blocked - every one of them blocked on Robert being at a
keyboard rather than on anything technical.

He is on Telegram all day. So the queue asks there.

What is deliberately NOT offered: a one-tap `Done`. `store.update_status` refuses
`Review -> Done` unless the branch is already merged into the default branch, and
merging is a desk activity. A button that fails is worse than no button, so Review items
are listed as waiting on him and nothing more.

The reply syntax has to survive being typed with a thumb on a phone, so it is one short
word and a number, case-insensitive, and several numbers may share a verb.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

from directive_queue_mcp import priority as priority_mod

from agentflow_loop import messages, reassign_suggestions

# Verb -> canonical action. Synonyms exist because the reply is typed from memory, on a
# phone, hours after the message that prompted it.
VERBS = {
    "retry": "retry", "go": "retry", "again": "retry", "yes": "retry", "y": "retry",
    # `drop` is Superseded, which is TERMINAL - _ALLOWED has no edge out of it, so it
    # cannot be undone. That rules out the short synonyms a person types by reflex: "no
    # 4" and "n 4" far more often mean "not number 4" than "destroy number 4". An
    # irreversible action gets an unambiguous word or it does not get typed by accident.
    "drop": "drop", "kill": "drop", "abandon": "drop",
    "why": "why", "?": "why", "explain": "why", "what": "why",
}
_REPLY_RE = re.compile(r"^\s*([a-z?]+)\s*([\d\s,]*)\s*$", re.IGNORECASE)


@dataclass(frozen=True)
class Decision:
    n: int
    repo: str
    file: str
    title: str
    status: str
    branch: str | None = None
    waiting_on: tuple[str, ...] = ()

    @property
    def actionable(self) -> bool:
        """Can this be resolved from a phone at all?

        Review cannot: Done needs the branch merged first. Saying so plainly is the
        point - an affordance that fails on tap teaches him to ignore the message.
        """
        return self.status == "Blocked"


class _Rows(list):
    """pending()/number()'s return: the display rows, plus `suggestion_rows`.

    The decision-only detail render needs for its reassign section (assignee,
    queue log, declared sandbox needs) does not fit the row dicts' small shape
    - test_pending_rows_keep_their_dict_shape pins exactly five keys - so the
    Queued/Approved scan rows sitting on a stalled assignee ride along here,
    pre-fetched with their `## Sandbox needs`, for the pure
    reassign_suggestions.suggest to judge. Tick's collapse copies the items
    into a plain list under hard/hyper focus, which drops the section the same
    way it drops the rows - consistent, and the fingerprint never sees it.
    """
    suggestion_rows: tuple = ()


def _needs_of(d):
    """A directive's parsed `## Sandbox needs` for the reassign check; None
    when the file cannot be read, so the suggestion never assumes a grant-free
    row."""
    path = getattr(d, "path", None)
    if path is None:
        return None
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    from directive_queue_mcp import sandbox
    return sandbox.parse_needs(text)


def _suggestion_rows(directives):
    """The stalled-assignee candidates among the scan, in the row shape
    reassign_suggestions.suggest reads. suggest re-checks every condition
    itself - this is only the file fetch its purity cannot do."""
    rows = []
    for d in directives:
        status = (getattr(d, "queue_label", "") or "").strip()
        who = (getattr(d, "assigned_to", "") or "").strip()
        path = getattr(d, "path", None)
        if (path is None or status not in reassign_suggestions.STALLED_STATUSES
                or who not in reassign_suggestions.STALLED_ASSIGNEES):
            continue
        rows.append(SimpleNamespace(
            repo=getattr(d, "repo", ""), file=path.name, queue_label=status,
            assigned_to=who, queue_log=getattr(d, "queue_log", ()) or (),
            needs=_needs_of(d)))
    return tuple(rows)


def _h1(path) -> str:
    """The directive's first `# ` heading, or "" - found here so a directive object
    that carries no `title` still names its work, not its filename."""
    if path is None:
        return ""
    try:
        for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
            if line.startswith("# "):
                return line[2:].strip()
    except OSError:
        pass
    return ""


def _title(d) -> str:
    """What Robert sees for a directive: its `title`, else the file's H1, else a
    cleaned-up filename stem (`Chat_Readability_Directive` -> `Chat readability`).
    A title that IS the bare stem means the scanner found no heading - read the
    file once more before settling for the filename."""
    path = getattr(d, "path", None)
    title = str(getattr(d, "title", "") or "").strip()
    stem = path.stem if path is not None else ""
    if title and title != stem:
        return title
    return _h1(path) or messages.clean_stem(title or stem)


_RANK = {"Blocked": 0, "Review": 1, "In progress": 1, "Queued": 2, "Approved": 3}
#: An interactive claim whose branch has been quiet this long is listed as a
#: stale interactive claim - surfaced only, the digest never writes to the row.
STALE_CLAIM_HOURS = 48


def _stale_claim_note(d, tip_ts, now) -> str | None:
    """The waiting_on line when this In progress row is an interactive claim
    whose branch has had no new commit for STALE_CLAIM_HOURS - else None.

    Read-only by design: the digest lists the row so Robert sees a claimed
    directive nobody pushed to, and that is all it does. Anything that cannot
    be measured (no marker, no branch, no tip_ts seam, a git failure) lists
    nothing rather than guess.
    """
    if tip_ts is None:
        return None
    from directive_queue_mcp.queue_block import interactive_claimed
    if not interactive_claimed(getattr(d, "queue_log", ()) or ()):
        return None
    branch = getattr(d, "queue_branch", None) or getattr(d, "branch", None)
    if not branch:
        return None
    try:
        ts = tip_ts(getattr(d, "repo", ""), branch)
    except Exception:                                                    # noqa: BLE001
        return None
    if ts is None:
        return None
    quiet = now - datetime.fromtimestamp(ts)
    if quiet < timedelta(hours=STALE_CLAIM_HOURS):
        return None
    return (f"stale interactive claim: {branch} has had no new commit in "
            f"{int(quiet.total_seconds() // 3600)}h")


def pending(directives, unmet=None, now=None, tip_ts=None) -> list:
    """Directives waiting on a human, Blocked first because those are answerable, then
    Review, then Queued (waiting on approval - `approve N` starts one), then Approved ones
    held on their dependencies.

    An Approved directive whose `Depends on` gate is still closed belongs here too,
    flagged `waiting_on` so it reads as held-for-dependencies rather than as work
    Robert must unblock. `unmet` is the queue's gate evaluator (deps.unmet); without
    it gated directives simply stay out of the list, as before.

    Within a status bucket the order is the queue's dispatch key
    (work-prioritization.md §5) - band, most-unblocking, age - the same answer
    the tick gives when it picks work, not the old alphabetical (repo, file).
    """
    directives = list(directives)
    now = now or datetime.now()
    out = []
    by_key = {}
    for d in directives:
        status = (getattr(d, "queue_label", "") or "").strip()
        path = getattr(d, "path", None)
        if path is None:
            continue
        depends = getattr(d, "depends_on", None) or ()
        if status == "Approved" and depends and unmet is not None:
            try:
                held = unmet(getattr(d, "repo", ""), path.name)
            except Exception:
                held = list(depends)          # unknown is still "waiting on <deps>"
            if held:
                from directive_queue_mcp import gates
                out.append({
                    "repo": getattr(d, "repo", ""), "file": path.name,
                    "title": _title(d)[:90],
                    "status": status, "branch": getattr(d, "branch", None),
                    "waiting_on": tuple(gates.held(held, depends) or list(depends)),
                })
                by_key[(getattr(d, "repo", ""), path.name)] = d
            continue
        if status == "In progress":
            # A pipeline parent at a person's step (pipeline_runner): listed, never actionable
            # from a phone - `agentflow pipeline done <file> <step>` records it.
            from agentflow_loop.pipeline_runner import waiting_step
            step = waiting_step(getattr(d, "queue_log", ()) or ())
            if step:
                out.append({
                    "repo": getattr(d, "repo", ""), "file": path.name,
                    "title": _title(d)[:90], "status": status,
                    "branch": getattr(d, "branch", None),
                    "waiting_on": (f"you: pipeline step {step}",),
                })
                by_key[(getattr(d, "repo", ""), path.name)] = d
                continue
            # An interactive claim whose branch has gone quiet past
            # STALE_CLAIM_HOURS is surfaced for Robert to see - listed only,
            # the row itself is never written from here.
            stale = _stale_claim_note(d, tip_ts, now)
            if stale:
                out.append({
                    "repo": getattr(d, "repo", ""), "file": path.name,
                    "title": _title(d)[:90], "status": status,
                    "branch": getattr(d, "branch", None),
                    "waiting_on": (stale,),
                })
                by_key[(getattr(d, "repo", ""), path.name)] = d
            continue
        if status not in ("Blocked", "Review", "Queued"):
            continue
        out.append({
            "repo": getattr(d, "repo", ""), "file": path.name,
            "title": _title(d)[:90],
            "status": status, "branch": getattr(d, "branch", None),
        })
        by_key[(getattr(d, "repo", ""), path.name)] = d
    out.sort(key=lambda r: (_RANK.get(r["status"], 9),
                            priority_mod.dispatch_key(by_key[(r["repo"], r["file"])],
                                                      directives, now)))
    result = _Rows(out)
    result.suggestion_rows = _suggestion_rows(directives)
    return result


def number(rows: list, state_file: Path, *, write: bool = True) -> list:
    """Give each row a small stable number, reused across messages.

    A number has to mean the same thing tomorrow as it did in this morning's message, or
    a reply typed from a scrolled-back message does the wrong thing. So the mapping is
    persisted and a number is only recycled once its directive stops being pending.
    `write=False` computes the same numbering - the saved map is still read and free
    numbers still assigned - but never touches the file (health's read-only read).
    """
    try:
        saved = json.loads(state_file.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        saved = {}

    keys = {f"{r['repo']}/{r['file']}": r for r in rows}
    assigned = {k: int(n) for n, k in saved.items() if k in keys}
    taken = set(assigned.values())

    out = []
    for key, row in keys.items():
        if key not in assigned:
            n = next(i for i in range(1, 1000) if i not in taken)
            taken.add(n)
            assigned[key] = n
        out.append(Decision(assigned[key], row["repo"], row["file"], row["title"],
                            row["status"], row["branch"], tuple(row.get("waiting_on", ()))))

    if write:
        state_file.parent.mkdir(parents=True, exist_ok=True)
        state_file.write_text(
            json.dumps({str(v): k for k, v in assigned.items()}, indent=1),
            encoding="utf-8")
    numbered = _Rows(sorted(out, key=lambda d: (not d.actionable, d.n)))
    numbered.suggestion_rows = getattr(rows, "suggestion_rows", ())
    return numbered


def actions(d: Decision) -> tuple:
    """The buttons one digest item may carry. Only an actionable (Blocked) item gets
    a row: a button is a promise, and retry/drop on a Review item is one apply_reply
    can only refuse - the same affordance-honesty rule that kept Done off the digest.
    Labels are the exact typed syntax, so the button teaches the fallback grammar."""
    if d.status == "Queued" and not d.waiting_on:
        return (messages.Action("approve", f"approve {d.n}", d.n),
                messages.Action("why", f"? {d.n}", d.n))
    if not d.actionable:
        return ()
    return (messages.Action("retry", f"retry {d.n}", d.n),
            messages.Action("drop", f"drop {d.n}", d.n),
            messages.Action("why", f"? {d.n}", d.n))


def over_hard_rows(settings) -> list[dict]:
    """context.over_hard plus each row's hard line, for render's `over_hard`. Advisory
    only: a missing sidecar, an absent [context] section or anything else that fails
    yields nothing - `agentflow decisions` never breaks over it."""
    try:
        from agentflow_loop import context
        hard = context._policy(settings).session_hard
        return [{**r, "hard": hard} for r in context.over_hard(settings)]
    except Exception:                                                    # noqa: BLE001
        return []


def render(decisions: list, coverage: list | None = None,
           followups: list | None = None, now=None,
           over_hard: list | None = None) -> str:
    """The message. Short, because it is read on a lock screen.

    `coverage` is the names of active repos with an empty queue and no fresh
    DIRECTION.md (coverage.digest_gaps) - surfaced so a repo silently starving
    shows up next to the items waiting on him. `followups` is the open items in
    docs/FOLLOWUPS.md (followups.load) - one count line, so a finding that is not
    a directive yet still has a place he sees. `over_hard` is over_hard_rows: Claude
    sessions past [context] session_hard - he decides whether to compact or hand off.
    Surfacing only: none of these ever promotes anything or sends a message on its own.

    The reassign section is the same posture: `suggestion_rows` arrives attached
    to `decisions` by number() (a plain list carries none), the pure
    reassign_suggestions.suggest picks the stalled Queued/Approved rows, and the
    lines stay unnumbered so no reply verb can ever reach them.
    """
    suggestions = reassign_suggestions.suggest(
        getattr(decisions, "suggestion_rows", ()), now)
    if (not decisions and not coverage and not followups and not over_hard
            and not suggestions):
        return ""
    blocked = [d for d in decisions if d.actionable]
    review = [d for d in decisions if d.status == "Review" and not d.waiting_on]
    queued = [d for d in decisions if d.status == "Queued" and not d.waiting_on]

    lines = []
    if blocked:
        lines.append(f"{len(blocked)} stuck, reply to restart:")
        lines += [f"{d.n}. {d.title[:70]} ({d.repo})" for d in blocked]
        lines.append("retry N to run it again, drop N to kill it, ? N to ask me why.")
    if review:
        lines.append(f"{len(review)} done and waiting on your merge:")
        lines += [f"- {d.title[:70]} ({d.repo})" for d in review[:6]]
        if len(review) > 6:
            lines.append(f"- and {len(review) - 6} more")
    if queued:
        lines.append(f"{len(queued)} queued, waiting on your approval:")
        lines += [f"{d.n}. {d.title[:70]} ({d.repo})" for d in queued[:6]]
        if len(queued) > 6:
            lines.append(f"- and {len(queued) - 6} more")
        lines.append("approve N to start one.")
    stale_claims = [d for d in decisions if d.status == "In progress" and d.waiting_on
                    and str(d.waiting_on[0]).startswith("stale interactive claim:")]
    person = [d for d in decisions if d.status == "In progress" and d.waiting_on
              and str(d.waiting_on[0]).startswith("you:")]
    if person:
        lines.append(f"{len(person)} pipeline(s) waiting on you:")
        lines += [f"- {d.title[:70]} ({d.repo}) - {d.waiting_on[0][5:]}: "
                  f"agentflow pipeline done {d.file} {d.waiting_on[0].rsplit(' ', 1)[-1]}"
                  for d in person[:6]]
    if stale_claims:
        lines.append(f"{len(stale_claims)} stale interactive claim(s) - no new commit "
                     f"in {STALE_CLAIM_HOURS}h:")
        lines += [f"- {d.title[:70]} ({d.repo}) - {d.waiting_on[0]}"
                  for d in stale_claims[:6]]
        if len(stale_claims) > 6:
            lines.append(f"- and {len(stale_claims) - 6} more")
    held = [d for d in decisions if d.waiting_on and d.status != "In progress"]
    if held:
        lines.append(f"{len(held)} approved, gated on dependencies:")
        lines += [f"- {d.title[:70]} ({d.repo}) - waiting on {', '.join(d.waiting_on)}"
                  for d in held[:6]]
        if len(held) > 6:
            lines.append(f"- and {len(held) - 6} more")
    if suggestions:
        lines.append(f"{len(suggestions)} queued or approved on an assignee "
                     "nothing dispatches:")
        lines += [f"- {s.line}" for s in suggestions[:6]]
        if len(suggestions) > 6:
            lines.append(f"- and {len(suggestions) - 6} more")
    if coverage:
        lines.append(f"{len(coverage)} project(s) with an empty queue and no fresh "
                     "direction (coverage only - nothing is promoted):")
        lines += [f"- {name}" for name in coverage[:8]]
        if len(coverage) > 8:
            lines.append(f"- and {len(coverage) - 8} more")
    if over_hard:
        from agentflow_budget.context import fmt_tokens
        lines.append(f"{len(over_hard)} session(s) past the context hard line - "
                     "/compact or agentflow handoff --resume-brief:")
        lines += [f"- {r['slug'][:50]} ({r['session'][:8] or '?'}): "
                  f"ctx {fmt_tokens(r['context'])} / hard {fmt_tokens(r['hard'])}"
                  for r in over_hard[:6]]
        if len(over_hard) > 6:
            lines.append(f"- and {len(over_hard) - 6} more")
    if followups:
        from datetime import datetime
        oldest = min(followups, key=lambda i: (i.when, i.n))
        days = max(0, ((now or datetime.now()) - oldest.when).days)
        lines.append(f"Follow-ups: {len(followups)} open (oldest F{oldest.n}, "
                     f"{days} day{'s' if days != 1 else ''}) - agentflow followup list")
    return "\n".join(lines)


def parse_reply(text: str) -> tuple[str, list] | None:
    """Turn a chat reply into (action, [numbers]), or None if it is not one.

    Returning None for anything unrecognised matters: this runs over Robert's ordinary
    Telegram messages, and a parser that guesses would act on a sentence that was never
    meant as a command.
    """
    match = _REPLY_RE.match(text or "")
    if not match:
        return None
    verb = VERBS.get(match.group(1).lower())
    numbers = [int(n) for n in re.findall(r"\d+", match.group(2))]
    if not verb or not numbers:
        return None
    return verb, numbers


def apply_reply(action: str, numbers: list, decisions: list, *, service, ask,
                actor: str = "tobor-chat", approve_actor: str = "tobor", via_chat: bool = True) -> list:
    """Perform the action. Returns one human-readable line per number.

    `actor` must be one of the queue's human actors. The defaults are the Telegram path:
    `tobor-chat` means "Robert said this in his direct chat"; a scheduled Tobor job uses
    plain `tobor` and cannot reach any of this. `agentflow decide`, typed by Robert at the
    machine, passes its install-scoped `robert-claude` actor (tick.CLI_ACTOR) for all
    three roles and `via_chat=False`.
    """
    by_n = {d.n: d for d in decisions}
    out = []
    for n in numbers:
        d = by_n.get(n)
        if d is None:
            out.append(f"{n}: no such item")
            continue
        if action == "why":
            ask(f"Robert asked why {d.repo}/{d.file} is {d.status}. Look at the directive "
                f"and its dispatch log, then answer him in one short message.")
            out.append(f"{n}: asking Claude")
            continue
        if not d.actionable:
            if d.waiting_on:
                out.append(f"{n}: gated - waiting on {', '.join(d.waiting_on)}")
            else:
                out.append(f"{n}: in Review - merge the branch first, then mark it Done")
            continue
        if action == "drop":
            r = service.set_status(d.repo, d.file, "Superseded", d.status,
                                   note="dropped by Robert", actor=actor)
            out.append(f"{n}: {r.get('error') or 'dropped'}")
            continue
        if action == "retry":
            r = service.set_status(d.repo, d.file, "Queued", "Blocked", actor=actor)
            if "error" in r:
                out.append(f"{n}: {r['error']}")
                continue
            r = service.approve(d.repo, d.file, assigned_to="devin", via_chat=via_chat, actor=approve_actor)
            out.append(f"{n}: {r.get('error') or 'running again'}")
    return out
