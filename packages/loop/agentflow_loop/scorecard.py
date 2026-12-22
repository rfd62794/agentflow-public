"""Eval phase 1: a scorecard from the history the queue already holds (no new spend).

docs/superpowers/specs/2026-09-24-eval-framework.md. Every dispatch is already recorded in
its directive's queue log - "Approved → In progress — dispatched devin on personal-laptop
...; lane=...; model=..." - and so is how the attempt ended (Review, Blocked with a reason,
killed, requeued) and whether its Review was accepted (Done) or sent back. Read together
they are an observational eval: per agent / install / model / agent type, how often an
attempt reaches Review, how often that Review is accepted without rework, how long it
takes, and why the others failed.

Industry practice this follows (the spec cites each):
- grade the outcome, not the path: Review then Done is the outcome, the deterministic
  checker (`agentflow verify`) and a person decided it (Anthropic, "Demystifying evals");
- small samples get Wilson 95% intervals, never a bare percentage (Miller 2024,
  "Adding error bars to evals"; Bowyer et al. 2025 on small-n intervals);
- failures are bucketed by cause, and the failure bank (`agentflow eval failures`) is where
  the phase-2 task set starts: 20-50 tasks from real failures (Anthropic).

Read-only: it parses git-tracked directive files and never writes the queue. Protected
repos are never read.
"""

from __future__ import annotations

import json
import re
import statistics
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path

from agentflow_budget.interval import low_n, wilson

# "2026-09-22 21:56 · dispatcher · Approved → In progress — note"
_LINE_RE = re.compile(r"^(?P<at>\d{4}-\d{2}-\d{2}(?: \d{2}:\d{2})?)[^·]*·\s*(?P<actor>[^·]+?)\s*·\s*"
                      r"(?P<old>[^·→]+?)\s*→\s*(?P<new>[^—]+?)\s*(?:—\s*(?P<note>.*))?$")
_DISPATCH_RE = re.compile(r"dispatched\s+(?P<agent>[\w-]+)(?:\s+on\s+(?P<install>[\w-]+))?")
_MODEL_RE = re.compile(r"\bmodel=(?P<model>[^;)\s]+)")
_TYPE_RE = re.compile(r"\btype=(?P<type>[^;)\s]+)")
_LANE_RE = re.compile(r"\blane=(?P<lane>[^;)\s]+)")
# "; agent_id=<ulid>" on the dispatch note - the run's own join key, minted by
# service._dispatch before the claim. Notes predating the key carry none;
# silver._agent_id_of reads the same shape.
_AGENT_ID_RE = re.compile(r"\bagent_id=(?P<agent_id>[0-9A-Za-z]+)")

# Failure causes, first match wins, root cause before consequence: "a tool call was rejected
# ...; resume cap reached" is a refusal, "process gone ...; resume cap" a dead process - the
# cap is what ended the run, not why it failed. The words are the ones the harness and the
# Claudes write in Blocked notes (a dry run over 264 dispatches, 2026-09-24).
CAUSES = (
    ("refused", re.compile(r"refus|\brejected\b|not permitted|permission|push denied", re.I)),
    ("process_died", re.compile(r"\bdied\b|\bdead\b|process gone|shutdown|pause|restart|"
                                r"exited", re.I)),
    ("stalled", re.compile(r"stall|went quiet|no activity|hung|timed? ?out", re.I)),
    ("conflict", re.compile(r"conflict|rebase|behind", re.I)),
    ("tests_failed", re.compile(r"test|failed|NOT SAFE|verify|verification|assert", re.I)),
    ("uncommitted", re.compile(r"uncommitted|not committed|not pushed", re.I)),
    ("unverified_report", re.compile(r"no check marker|reported;", re.I)),
    ("resume_cap", re.compile(r"resume cap", re.I)),
    ("budget", re.compile(r"\bcap\b|budget|credits|quota|limit", re.I)),
)
OTHER = "other"


@dataclass
class Attempt:
    repo: str
    directive: str
    agent: str
    install: str
    model: str
    agent_type: str
    started: str
    outcome: str = "open"           # review | blocked | killed | requeued | superseded | open
    ended: str = ""
    cause: str = ""                 # for blocked/killed: a CAUSES name or "other"
    note: str = ""
    accepted: bool | None = None    # review attempts: Done (True), sent back (False), pending
    minutes: float | None = None
    lane: str = ""                  # the dispatch's lane note, or one derived from the model
    agent_id: str = ""              # the dispatch note's agent_id=<ulid>; "" pre-key


def _when(stamp: str) -> datetime | None:
    for fmt in ("%Y-%m-%d %H:%M", "%Y-%m-%d"):
        try:
            return datetime.strptime(stamp, fmt)
        except ValueError:
            continue
    return None


def cause_of(note: str) -> str:
    for name, pattern in CAUSES:
        if pattern.search(note or ""):
            return name
    return OTHER


def _family(agent: str) -> str:
    """devin-laptop -> devin-laptop stays; a Claude actor keeps its name."""
    return agent or "unknown"


def _lane_of(model: str) -> str:
    """The claude lane a slug spells ("claude-sonnet-5" -> "sonnet"); "" when the
    model names none — a devin slug has no lane to fall back to."""
    low = str(model or "").lower()
    for name in ("haiku", "sonnet", "opus", "fable"):
        if name in low:
            return name
    return ""


def attempts(repo: str, directive: str, log, *, model: str | None = None,
             agent_type: str | None = None, assigned_to: str | None = None) -> list[Attempt]:
    """The dispatch attempts in one directive's queue log, oldest first."""
    out: list[Attempt] = []
    current: Attempt | None = None
    reviewed: Attempt | None = None
    for raw in log:
        m = _LINE_RE.match(str(raw).strip().lstrip("- ").strip())
        if not m:
            continue
        old, new = m.group("old").strip(), m.group("new").strip()
        note, at = (m.group("note") or "").strip(), m.group("at")
        if new == "In progress":
            if reviewed is not None and reviewed.accepted is None:
                reviewed.accepted = False                 # Review sent back to work
            d = _DISPATCH_RE.search(note)
            mm, tm, lm = _MODEL_RE.search(note), _TYPE_RE.search(note), _LANE_RE.search(note)
            am = _AGENT_ID_RE.search(note)
            model_slug = mm.group("model") if mm else (model or "default")
            current = Attempt(
                repo=repo, directive=directive,
                agent=_family(d.group("agent") if d else (assigned_to or m.group("actor"))),
                install=(d.group("install") or "-") if d else "-",
                model=model_slug,
                agent_type=tm.group("type") if tm else (agent_type or "-"),
                started=at,
                # lane=haiku in the note wins; a lane-less claude note still
                # names its lane through the model slug it launched.
                lane=lm.group("lane") if lm else _lane_of(model_slug),
                agent_id=am.group("agent_id") if am else "")
            out.append(current)
            reviewed = None
            continue
        if old == "In progress" and current is not None and current.outcome == "open":
            current.ended, current.note = at, note[:300]
            if new == "Review" or new == "Done":
                current.outcome = "review"
                reviewed = current
                if new == "Done":
                    current.accepted = True
            elif new == "Blocked":
                current.outcome, current.cause = "blocked", cause_of(note)
            elif "killed" in new:
                current.outcome, current.cause = "killed", cause_of(note) if note else OTHER
            elif new == "Superseded":
                current.outcome = "superseded"
            else:
                current.outcome = "requeued"
            start, end = _when(current.started), _when(at)
            if start and end and len(current.started) > 10 and len(at) > 10:
                current.minutes = max(0.0, (end - start).total_seconds() / 60)
            continue
        if reviewed is not None and old == "Review" and reviewed.accepted is None:
            if new == "Done":
                reviewed.accepted = True
            elif new in ("Blocked", "Queued", "Approved"):
                reviewed.accepted = False
    return out


def collect(workspace_root: Path, protected=frozenset()) -> list[Attempt]:
    from directive_queue_mcp import scanner, store
    out: list[Attempt] = []
    for repo in scanner.discover_repos(Path(workspace_root)):
        if repo.name in protected:
            continue                                     # never read
        for path in scanner.discover_directive_files(repo):
            try:
                st = store.read_state(path)
            except OSError:
                continue
            if st is None:
                continue
            out += attempts(repo.name, scanner.queue_name(path), st.log, model=st.model,
                            agent_type=st.agent_type, assigned_to=st.assigned_to)
    return out


# ---- statistics ------------------------------------------------------------------------------

# wilson/low_n live in agentflow_budget.interval (the dependency-free side) and are
# re-exported here: eval_stats, eval_review, review_scorecard, improvement_report and
# eval_ladder all import them from this module.

@dataclass
class Row:
    key: str
    attempts: int = 0
    finished: int = 0
    review: int = 0
    accepted: int = 0
    judged: int = 0                  # review attempts whose Review was decided either way
    minutes: list = field(default_factory=list)
    causes: dict = field(default_factory=dict)

    def rate(self, num: int, den: int) -> dict:
        ci = wilson(num, den)
        return {"k": num, "n": den, "rate": (num / den) if den else None,
                "ci95": [round(ci[0], 3), round(ci[1], 3)] if ci else None}

    def as_dict(self) -> dict:
        return {"key": self.key, "attempts": self.attempts, "finished": self.finished,
                "review_rate": self.rate(self.review, self.finished),
                "accept_rate": self.rate(self.accepted, self.judged),
                "median_minutes_to_review": (round(statistics.median(self.minutes))
                                             if self.minutes else None),
                "causes": dict(sorted(self.causes.items(), key=lambda kv: -kv[1]))}


GROUPS = {
    "agent": lambda a: a.agent,
    "install": lambda a: a.install,
    "model": lambda a: a.model,
    "type": lambda a: a.agent_type,
    "repo": lambda a: a.repo,
    "agent-model": lambda a: f"{a.agent} / {a.model}",
    "lane": lambda a: a.lane or a.model,
}


def score(rows_in: list[Attempt], by: str = "agent", since: str | None = None) -> list[Row]:
    keyf = GROUPS[by]
    rows: dict[str, Row] = {}
    for a in rows_in:
        if since and a.started[:10] < since:
            continue
        row = rows.setdefault(keyf(a), Row(keyf(a)))
        row.attempts += 1
        if a.outcome in ("open", "superseded"):
            continue                              # not a verdict on the agent either way
        row.finished += 1
        if a.outcome == "review":
            row.review += 1
            if a.minutes is not None:
                row.minutes.append(a.minutes)
            if a.accepted is not None:
                row.judged += 1
                row.accepted += int(a.accepted)
        elif a.outcome in ("blocked", "killed"):
            row.causes[a.cause] = row.causes.get(a.cause, 0) + 1
        else:
            row.causes["requeued"] = row.causes.get("requeued", 0) + 1
    return sorted(rows.values(), key=lambda r: (-r.attempts, r.key))


def _pct(rate: dict) -> str:
    if rate["rate"] is None:
        return "-"
    lo, hi = rate["ci95"]
    mark = " low n" if low_n(rate["n"]) else ""
    return f"{rate['k']}/{rate['n']} {rate['rate']:.0%} [{lo:.0%}-{hi:.0%}]{mark}"


def report_text(rows: list[Row], by: str) -> str:
    if not rows:
        return "no dispatch attempts in the queue logs yet"
    lines = [f"{by:24} {'tries':>5}  {'reached Review [95% CI]':27} "
             f"{'accepted [95% CI]':25} {'med min':>7}  top failure causes"]
    for r in rows:
        d = r.as_dict()
        top = ", ".join(f"{k} {v}" for k, v in list(d["causes"].items())[:3]) or "-"
        med = d["median_minutes_to_review"]
        lines.append(f"{r.key[:24]:24} {r.attempts:>5}  {_pct(d['review_rate']):27} "
                     f"{_pct(d['accept_rate']):25} {med if med is not None else '-':>7}  {top}")
    lines.append("reached Review = finished attempts that ended in Review; accepted = of those "
                 "judged, Done without being sent back. Intervals are Wilson 95%.")
    return "\n".join(lines)


def failures(rows_in: list[Attempt], limit: int = 30, cause: str | None = None) -> list[Attempt]:
    """The failure bank, newest first: where the phase-2 task set comes from."""
    bad = [a for a in rows_in if a.outcome in ("blocked", "killed")
           and (cause is None or a.cause == cause)]
    return sorted(bad, key=lambda a: a.started, reverse=True)[:limit]


def failures_text(bad: list[Attempt]) -> str:
    if not bad:
        return "no failed attempts"
    return "\n".join(f"{a.started}  {a.cause:13} {a.agent:13} {a.repo}/{a.directive}: "
                     f"{' '.join(a.note.split())[:140]}" for a in bad)


def workspace(explicit=None) -> Path:
    """--workspace, else the queue's WORKSPACE_ROOT when it exists, else the folder holding
    this checkout (a cloud or fresh clone has no C:\\Github)."""
    from directive_queue_mcp import config as qconfig
    if explicit:
        return Path(explicit)
    root = Path(qconfig.WORKSPACE_ROOT)
    if root.is_dir():
        return root
    from agentflow_loop.config import REPO_ROOT
    return Path(REPO_ROOT).parent


def main(settings, args) -> int:
    from directive_queue_mcp import config as qconfig
    rows_in = collect(workspace(getattr(args, "workspace", None)),
                      frozenset(qconfig.PROTECTED_REPOS))
    if args.eval_cmd == "failures":
        bad = failures(rows_in, args.limit, args.cause)
        print(json.dumps([asdict(a) for a in bad], indent=2) if args.json else failures_text(bad))
        return 0
    rows = score(rows_in, args.by, args.since)
    print(json.dumps([r.as_dict() for r in rows], indent=2) if args.json
          else report_text(rows, args.by))
    return 0
