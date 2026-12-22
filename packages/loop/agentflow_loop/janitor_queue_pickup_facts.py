"""The queue-pickup detectors, pure (Queue_Pickup_Janitor WP2).

Every row that is not moving gets one finding saying which gate holds it and
who must act. Nothing here reads the disk, git or the clock: rows, `now` and
the seams (explain, is_merged, own_dispatch_claim, run_alive, lint_ok,
claude_runner, linked_worktree, row_text, last_refusal) are handed in by
janitor_queue_pickup, so the detectors are table tests.

Detectors (each finding carries repo, file and a one-line reason):
- D1 approved_held: Approved older than approved_days, with EVERY read-only
  dispatch gate holding it (dispatch_gates.explain), or the last logged
  refusal labelled from_log when no read-only gate holds it.
- D2 status_log_disagree: the Status cell differs from the target of the
  last status-log transition.
- D3 merged_still_open: Queued/Approved/In progress whose recorded Branch
  exists and is merged into its base. A missing branch is not flagged.
- D4 in_progress_orphan: In progress older than in_progress_days under this
  install's own dispatcher claim, with no live run.
- D5 queued_waiting: Queued older than queued_days, split by whether approval
  would pass the linter, and T3-looking rows marked report-only.
- D6 no_runner: assignee robert, or claude/claude-* where this install has no
  claude runner (Policy judgment rows excepted).
- D7 unparseable: a legacy status with no queue block, or an illegal cell.
- D8 not_ours: a row in a linked-worktree copy - counted apart and kept out
  of every other detector so duplicates stop inflating pending.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass, field
from datetime import datetime

from agentflow_core.domain.queue_state import STATUSES

from agentflow_loop import queue_health

DETECTORS = ("approved_held", "status_log_disagree", "merged_still_open",
             "in_progress_orphan", "queued_waiting", "no_runner", "unparseable",
             "not_ours")
_OPEN = ("Queued", "Approved", "In progress")
#: Words that make a row look like T3 work (deploy, access, money): reported,
#: never recommended for approval.
_T3_RE = re.compile(r"\b(deploy\w*|iam|billing|production|prod|credential\w*|"
                    r"secret\w*|payment\w*|dns|cloudflare)\b", re.IGNORECASE)
#: "A → B" or "A -> B" on a status-log line; the target runs to the next
#: separator.
_ARROW_RE = re.compile(r"(?:→|->)\s*([A-Za-z][A-Za-z ]*?)\s*(?:—|;|\(|$| - )")


def _bounded(value, default: float, lo: float, hi: float) -> float:
    """A finite float inside [lo, hi]; anything else keeps `default`."""
    try:
        v = float(value)
    except (TypeError, ValueError):
        return default
    return v if math.isfinite(v) and lo <= v <= hi else default


def _bounded_int(value, default: int, lo: int, hi: int) -> int:
    v = _bounded(value, float(default), float(lo), float(hi))
    return int(v) if float(v).is_integer() else default


@dataclass(frozen=True)
class Config:
    """[janitor.queue_pickup] with defaults; a bad value keeps its default."""
    enabled: bool = False
    approved_days: float = 3.0
    queued_days: float = 3.0
    in_progress_days: float = 3.0
    never: tuple = ()
    apply: bool = False
    report_stale_hours: float = 3.0
    home_repo: str = "AgentFlow"
    max_escalations: int = 5
    mail_cooldown_hours: float = 24.0

    @classmethod
    def from_settings(cls, settings) -> Config:
        raw = getattr(settings, "janitor", None) or {}
        raw = raw.get("queue_pickup", {}) if isinstance(raw, dict) else {}
        raw = raw if isinstance(raw, dict) else {}
        base = cls()

        def days(key):
            v = raw.get(key, getattr(base, key))
            try:
                v = float(v)
            except (TypeError, ValueError):
                return getattr(base, key)
            return v if v >= 0 else getattr(base, key)

        never = raw.get("never", ())
        never = tuple(str(n) for n in never) if isinstance(never, (list, tuple)) else ()
        return cls(enabled=bool(raw.get("enabled", False)),
                   approved_days=days("approved_days"),
                   queued_days=days("queued_days"),
                   in_progress_days=days("in_progress_days"),
                   never=never, apply=bool(raw.get("apply", False)),
                   report_stale_hours=days("report_stale_hours"),
                   home_repo=str(raw.get("home_repo", base.home_repo) or base.home_repo),
                   max_escalations=_bounded_int(raw.get("max_escalations"),
                                                base.max_escalations, 0, 50),
                   mail_cooldown_hours=_bounded(raw.get("mail_cooldown_hours"),
                                                base.mail_cooldown_hours, 1.0, 24.0 * 30))


@dataclass(frozen=True)
class Finding:
    detector: str
    repo: str
    file: str
    reason: str
    data: dict = field(default_factory=dict, compare=False)

    def as_dict(self) -> dict:
        return {"detector": self.detector, "repo": self.repo, "file": self.file,
                "reason": self.reason, **({"data": self.data} if self.data else {})}


def last_transition_target(queue_log) -> str | None:
    """The status the newest status transition on the log moved the row to.
    Arrow lines whose target is not a status (Priority -> high, Parent -> X)
    are skipped, not read as the last transition."""
    for raw in reversed(tuple(queue_log or ())):
        for m in _ARROW_RE.finditer(str(raw)):
            target = m.group(1).strip()
            if target in STATUSES:
                return target
    return None


def t3_looking(text: str) -> bool:
    return bool(_T3_RE.search(text or ""))


def _call(seams, name, *args, default=None):
    fn = getattr(seams, name, None)
    if fn is None:
        return default
    try:
        return fn(*args)
    except Exception:                                                # noqa: BLE001
        return default


def _skipped(row, never) -> bool:
    name = getattr(row, "queue_name", "") or ""
    return getattr(row, "repo", "") in never or name in never \
        or f"{getattr(row, 'repo', '')}:{name}" in never


def _days(row, now) -> float:
    return queue_health.age_hours(row, now) / 24.0


def _approved_held(row, now, cfg, seams, out) -> None:
    age = _days(row, now)
    if age <= cfg.approved_days:
        return
    holds = _call(seams, "explain", row, default=None)
    if holds:
        reason = "; ".join(f"{g}: {r}" for g, r, _hint in holds)
        out.append(Finding("approved_held", row.repo, row.queue_name,
                           f"Approved {age:.0f}d, held by {reason}",
                           {"age_days": round(age, 1),
                            "holds": [{"gate": g, "reason": r, "fix_hint": h}
                                      for g, r, h in holds]}))
        return
    logged = _call(seams, "last_refusal", row)
    why = (f"from_log: {logged}" if logged else
           "no read-only gate holds it; admission, the remote vote or the claim "
           "decides (see agentflow.log)" if holds is not None else
           "gates could not be read")
    out.append(Finding("approved_held", row.repo, row.queue_name,
                       f"Approved {age:.0f}d, {why}", {"age_days": round(age, 1)}))


def _row_findings(row, now, cfg, seams) -> list[Finding]:
    out: list[Finding] = []
    status = getattr(row, "explicit_status", None)
    has_block = bool(getattr(row, "has_queue_block", False))
    if not has_block:
        if status:
            out.append(Finding("unparseable", row.repo, row.queue_name,
                               f"legacy status {status!r} with no queue block; "
                               "`agentflow queue normalize` converts it"))
        return out
    if status not in STATUSES:
        out.append(Finding("unparseable", row.repo, row.queue_name,
                           f"illegal Status cell {status!r}"))
        return out
    target = last_transition_target(getattr(row, "queue_log", ()))
    if target and target in STATUSES and target != status:
        out.append(Finding("status_log_disagree", row.repo, row.queue_name,
                           f"Status says {status}, last log line moved it to {target}"))
    if status in _OPEN and getattr(row, "branch", None) not in (None, "", "-"):
        merged = _call(seams, "is_merged", row)
        if merged:
            out.append(Finding("merged_still_open", row.repo, row.queue_name,
                               f"{status} but branch {row.branch} is merged into "
                               f"{getattr(row, 'base_branch', None) or 'its base'}; "
                               "mark it Done through done_if_merged",
                               {"status": status}))
    if status == "Approved":
        _approved_held(row, now, cfg, seams, out)
    elif status == "In progress":
        # Only this install's own dispatcher claim can be judged here: a peer
        # install's run record lives on the peer, and hand, interactive,
        # pipeline and self-claiming rows never have one (dispatch_txn's
        # _own_stale_claim rule).
        age = _days(row, now)
        if age > cfg.in_progress_days \
                and _call(seams, "own_dispatch_claim", row) is True \
                and _call(seams, "run_alive", row) is False:
            out.append(Finding("in_progress_orphan", row.repo, row.queue_name,
                               f"In progress {age:.0f}d under this install's dispatcher claim, "
                               "no live run; reclaim or Block it",
                               {"age_days": round(age, 1)}))
    elif status == "Queued":
        age = _days(row, now)
        if age > cfg.queued_days:
            t3 = t3_looking(_call(seams, "row_text", row, default="") or "")
            lint = _call(seams, "lint_ok", row)
            if t3:
                why = "T3-looking (deploy/access/money words): report only"
            elif lint is True:
                why = "lint-clean: approvable"
            elif lint is False:
                why = "lint fails: fix the directive before approval"
            else:
                why = "lint not checked"
            out.append(Finding("queued_waiting", row.repo, row.queue_name,
                               f"Queued {age:.0f}d, {why}",
                               {"age_days": round(age, 1), "t3": t3, "lint_ok": lint}))
    agent = (getattr(row, "assigned_to", None) or "").strip().lower()
    if status in ("Queued", "Approved"):
        policy = (getattr(row, "policy", None) or "").lower()
        if agent == "robert":
            out.append(Finding("no_runner", row.repo, row.queue_name,
                               "assigned to robert: it belongs on Robert's own list, "
                               "no runner picks it up"))
        elif (agent == "claude" or agent.startswith("claude-")) \
                and "judgment" not in policy \
                and _call(seams, "claude_runner", agent) is False:
            out.append(Finding("no_runner", row.repo, row.queue_name,
                               f"assigned to {agent} but this install has no claude "
                               "runner: an install Claude must claim it, or reassign"))
    return out


def detect(rows, now: datetime, cfg: Config, seams) -> list[Finding]:
    """Every finding over `rows`, in row order. A linked-worktree copy gets only
    its not_ours finding; a `never` row gets nothing."""
    out: list[Finding] = []
    for row in rows:
        if _skipped(row, cfg.never):
            continue
        if _call(seams, "linked_worktree", row) is True:
            out.append(Finding("not_ours", row.repo, row.queue_name,
                               "row lives in a linked-worktree copy; the main "
                               "checkout's row is the one that counts"))
            continue
        out.extend(_row_findings(row, now, cfg, seams))
    return out


#: How many Queued rows next_approval runs the gates on before it gives up -
#: explain reads git and the linter, so a 99-row backlog is never walked whole.
NEXT_APPROVAL_MAX_CHECKED = 10


#: Holds that refuse a DISPATCH from this install but not an approval:
#: approve() defers a host-scoped row to its install, and a self-claiming
#: assignee picks its approved row up itself.
_APPROVAL_IGNORES = frozenset({"self_claiming", "host_scope"})


def next_approval(rows, now: datetime, cfg: Config, seams, exclude=()) -> dict:
    """WP5's suggestion: the oldest Queued row outside the home repo whose
    block is valid, that is lint-clean, not T3-looking, not robert's, and that
    no read-only dispatch gate would hold (Depends on, wip slot, budget...).
    Rows in `exclude` ((repo, file) pairs the detectors already flagged as
    merged or disagreeing with their log) are never suggested. Suggest-only:
    nothing here approves. {"repo", "file", "age_days"} or {"none": reason}."""
    exclude = set(exclude)
    home = (cfg.home_repo or "").lower()
    pool = []
    for row in rows:
        if _skipped(row, cfg.never) or getattr(row, "repo", "").lower() == home:
            continue
        if not getattr(row, "has_queue_block", False) \
                or getattr(row, "explicit_status", None) != "Queued":
            continue
        if _call(seams, "linked_worktree", row) is True:
            continue
        if (row.repo, row.queue_name) in exclude:
            continue
        pool.append((_days(row, now), row))
    if not pool:
        return {"none": "no external Queued rows"}
    pool.sort(key=lambda item: (-item[0], item[1].repo, item[1].queue_name))
    why: dict[str, int] = {}

    def skip(reason):
        why[reason] = why.get(reason, 0) + 1
    checked = unchecked = 0
    for age, row in pool:
        if (getattr(row, "assigned_to", None) or "").strip().lower() == "robert":
            skip("robert's")
            continue
        if t3_looking(_call(seams, "row_text", row, default="") or ""):
            skip("T3")
            continue
        if checked >= NEXT_APPROVAL_MAX_CHECKED:
            unchecked += 1
            continue
        checked += 1
        if _call(seams, "lint_ok", row) is not True:
            skip("lint")
            continue
        holds = _call(seams, "explain", row)
        if holds is None:
            skip("gates unreadable")
            continue
        if [h for h in holds if h[0] not in _APPROVAL_IGNORES]:
            skip("held")
            continue
        return {"repo": row.repo, "file": row.queue_name, "age_days": round(age, 1)}
    if unchecked:
        why["unchecked (cap)"] = unchecked
    tally = ", ".join(f"{n} {k}" for k, n in sorted(why.items()))
    return {"none": f"{len(pool)} external Queued, none eligible ({tally})"}


def next_approval_line(na: dict | None) -> str:
    if not na:
        return "next_approval: none (not computed)"
    if "none" in na:
        return f"next_approval: none ({na['none']})"
    return f"next_approval: {na['repo']}:{na['file']} (Queued {na.get('age_days', 0):.0f}d)"


def counts(findings) -> dict:
    tally = {d: 0 for d in DETECTORS}
    for f in findings:
        tally[f.detector] = tally.get(f.detector, 0) + 1
    return tally


def render_md(report: dict) -> str:
    """The report.md body: a count line per detector, then one line per finding."""
    lines = [f"# Queue pickup report ({report.get('generated_at', '?')})", ""]
    c = report.get("counts") or {}
    lines.append(" | ".join(f"{d} {c.get(d, 0)}" for d in DETECTORS))
    for det in DETECTORS:
        rows = [f for f in report.get("findings") or [] if f.get("detector") == det]
        if not rows:
            continue
        lines += ["", f"## {det} ({len(rows)})"]
        lines += [f"- {f['repo']}:{f['file']} - {f['reason']}" for f in rows]
    if report.get("apply") == "on":
        acts = report.get("actions") or []
        lines += ["", f"## actions ({len(acts)})"]
        lines += [f"- {a.get('repo', '?')}:{a.get('file', '?')} {a.get('detector', '')}"
                  f" - {a.get('action', '')}" for a in acts]
    lines += ["", next_approval_line(report.get("next_approval"))]
    return "\n".join(lines) + "\n"
