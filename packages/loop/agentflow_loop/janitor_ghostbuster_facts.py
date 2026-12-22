"""Pure classification for the `ghostbuster` janitor kind
(Ghost_Buster_Janitor_Directive): pid-identity match, record classification,
lease staleness. No I/O - every fact arrives as a plain argument.

The identity rule: a live process row proves it IS the recorded run when its
start time matches the record's `proc_started` (runner.pid_alive's own proof,
5s skew) or its command line carries the run's signature (the launch config
path, the log path, the agent_id, the worktree name, or repo+file together).
A row whose start time post-dates the recorded launch, whose image name is
wrong for the recorded agent, or whose command line lacks every signature is a
reused pid - a ghost. Anything the process table cannot answer is `unknown`,
never a guess.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import PurePath

GHOST_CAUSE = "ghost-pid-reuse"
ORPHAN_CAUSE = "orphan-record"

#: The classification table's order, first to last.
CLASSES = ("protected", "finished", "too_young", "live_ok", "pid_dead",
           "ghost", "orphan_record", "ambiguous")

#: proc_started-vs-created agreement window - runner.pid_alive's own 5s.
START_SKEW_S = 5.0
#: For records that predate `proc_started`: a run's process is created within
#: seconds of its `started` stamp; a pid whose process began long AFTER it
#: belongs to a later process (the reuse case).
START_GRACE_S = 600.0

#: Image-name expectations per recorded agent. Only agents whose launcher is a
#: fixed binary get an entry; anything unmapped carries no name signal.
AGENT_IMAGE_NAMES = {
    "devin": ("devin.exe",),
    "claude": ("claude.exe", "claude"),
    "tobor": ("tobor.exe", "tobor"),
    "free": ("uv.exe", "python.exe", "python3.exe"),
    "antigravity": ("uv.exe", "python.exe", "python3.exe"),
}


def _norm(text: str) -> str:
    return str(text).replace("/", "\\").lower()


def pid_of(record) -> int:
    try:
        return int(record.get("pid") or 0)
    except (TypeError, ValueError):
        return 0


def _float(value) -> float | None:
    if isinstance(value, bool):
        return None
    try:
        out = float(value)
    except (TypeError, ValueError):
        return None
    return out if out == out else None          # NaN is not a timestamp


def proc_started_of(record) -> float | None:
    return _float(record.get("proc_started"))


def started_dt(record) -> datetime | None:
    try:
        return datetime.fromisoformat(str(record.get("started")))
    except (TypeError, ValueError):
        return None


def record_age_minutes(record, now: datetime) -> float | None:
    started = started_dt(record)
    if started is None:
        return None
    return (now.replace(tzinfo=None) - started.replace(tzinfo=None)).total_seconds() / 60


def expected_names(agent) -> tuple:
    """The image names a live process may carry for this record's agent,
    or () when the agent's launcher is not a fixed binary."""
    return AGENT_IMAGE_NAMES.get(str(agent or "").split("-", 1)[0].lower(), ())


def signature_needles(record, branch: str | None = None) -> list[str]:
    """Strings the run's own command line must carry somewhere (normalized):
    the launch config path, the dispatch log path, the agent_id and the
    worktree dir name - each one unique to this run."""
    needles = []
    log = str(record.get("log") or "")
    if log:
        stem = log.rsplit(".", 1)[0] if "." in PurePath(log).name else log
        for suffix in (".devin.json", ".mcp.json"):
            needles.append(_norm(stem + suffix))
        needles.append(_norm(log))
    agent_id = str(record.get("agent_id") or "")
    if agent_id:
        needles.append(agent_id.lower())
    repo = str(record.get("repo") or "")
    if repo and branch:
        needles.append(_norm(f"{repo}--{str(branch).split('/', 1)[-1]}"))
    return [n for n in needles if n]


def _cmdline_carries_signature(record, cmdline: str, branch) -> bool:
    """The weak form: repo name AND file name both in the command line - the
    free/antigravity wrappers are launched `agentflow free-run <repo> <file>`."""
    ncmd = _norm(cmdline)
    if any(n in ncmd for n in signature_needles(record, branch)):
        return True
    repo, file = str(record.get("repo") or ""), str(record.get("file") or "")
    return bool(repo and file and _norm(repo) in ncmd and _norm(file) in ncmd)


def identity(record, proc, branch: str | None = None) -> tuple[str, str]:
    """(verdict, detail): "match" when the live row is provably the recorded
    run, "mismatch" when it provably is not, "unknown" when nothing decides.

    A signature match or an exact start-time match proves identity; an exact
    start-time mismatch disproves it even when a weaker leg agrees. Conflicting
    proof in both directions reads unknown - never a guess."""
    if not isinstance(proc, dict):
        return "unknown", "no process row"
    start_leg = name_leg = cmd_leg = None        # "match" | "mismatch:<why>" | None
    created = _float(proc.get("created"))
    ps = proc_started_of(record)
    if ps is not None and created is not None:
        if abs(created - ps) <= START_SKEW_S:
            start_leg = "match"
        else:
            start_leg = (f"mismatch:live process started "
                         f"{datetime.fromtimestamp(created):%H:%M:%S}, recorded "
                         f"proc_started {datetime.fromtimestamp(ps):%H:%M:%S}")
    elif created is not None:
        started = started_dt(record)
        if started is not None and created > started.timestamp() + START_GRACE_S:
            start_leg = ("mismatch:process started after the recorded launch "
                         f"({record.get('started')})")
        elif started is not None:
            start_leg = "weak"                   # within grace: consistent, not proof
    name = str(proc.get("name") or "")
    expected = expected_names(record.get("agent"))
    if expected and name:
        if name.lower() in expected:
            name_leg = "weak"
        else:
            name_leg = f"mismatch:wrong image name {name!r} for agent {record.get('agent')!r}"
    cmdline = str(proc.get("cmdline") or "")
    if cmdline.strip():
        if _cmdline_carries_signature(record, cmdline, branch):
            cmd_leg = "match"
        else:
            cmd_leg = "mismatch:cmdline lacks the run's signature (worktree path or agent_id)"
    legs = [l for l in (start_leg, name_leg, cmd_leg) if l]
    if start_leg == "match":
        if cmd_leg and cmd_leg.startswith("mismatch"):
            return "unknown", "conflicting signals: start time matches, cmdline lacks the signature"
        return "match", "process start matches proc_started"
    if cmd_leg == "match":
        if start_leg and start_leg.startswith("mismatch"):
            return "unknown", "conflicting signals: cmdline signature present, start time off"
        return "match", "cmdline carries the run's signature"
    bad = next((l.split(":", 1)[1] for l in legs if l.startswith("mismatch")), None)
    if bad is not None:
        return "mismatch", bad
    if any(l == "weak" for l in legs):
        return "match", "; ".join(
            n for l, n in zip(legs, ("start within launch grace", "image name matches agent"))
            if l == "weak") or "weak identity match"
    return "unknown", "no decidable signal (no start time, no cmdline, no name rule)"


def classify(record, proc, *, now: datetime, min_age_min: float,
             orphan_age_days: float, protected: bool, row_status: str | None,
             branch: str | None = None, table_ok: bool = True) -> dict:
    """One report row: {class, reason, repo, file, agent, pid, recorded_*,
    live_*, identity} for a single newest-per-row run record. `proc` is the
    process-table row for the record's pid or None; `table_ok` False means the
    table itself was unreadable. `row_status` is the directive row's queue
    status (None when no row is found)."""
    repo, file = str(record.get("repo") or ""), str(record.get("file") or "")
    pid = pid_of(record)
    out = {"repo": repo, "file": file, "agent": str(record.get("agent") or ""),
           "pid": pid, "recorded_started": str(record.get("started") or ""),
           "recorded_proc_started": record.get("proc_started"),
           "row_status": row_status or "",
           "live_name": str((proc or {}).get("name") or "") if isinstance(proc, dict) else "",
           "live_created": (proc or {}).get("created") if isinstance(proc, dict) else None,
           "identity": "", "class": "", "reason": ""}

    def done(cls: str, reason: str) -> dict:
        out["class"], out["reason"] = cls, reason
        return out

    if protected:
        return done("protected", f"protected repo ({repo})")
    if record.get("ended") or record.get("dead") or record.get("cause"):
        # A finished record - a normal exit line or this kind's own reap
        # marker (pid-less, keeps the original `started`). Without this check
        # the marker ages past orphan_age_days and reaps itself again every
        # pass, growing runs.jsonl without bound.
        return done("finished", "record already carries ended/dead/cause - "
                                "finished work, never re-reaped")
    age_m = record_age_minutes(record, now)
    if age_m is not None and age_m < min_age_min:
        return done("too_young", f"age {age_m:.0f}m < min_age_min {min_age_min:g}m")
    if not table_ok:
        return done("ambiguous", "process table unreadable")
    if pid <= 0 or proc is None:
        # The pid is dead. A record this old that no In-progress row still
        # claims is pure leftover; anything else is dead-agents' beat.
        orphan_min = orphan_age_days * 24 * 60
        if age_m is not None and age_m >= orphan_min and row_status != "In progress":
            return done("orphan_record",
                        f"pid {pid or '-'} dead, age {age_m / 1440:.1f}d "
                        f">= {orphan_age_days:g}d, no live queue reference")
        return done("pid_dead", f"pid {pid or '-'} not alive - dead-agents' death policy owns it")
    verdict, detail = identity(record, proc, branch)
    out["identity"] = detail
    if verdict == "match":
        return done("live_ok", detail)
    if verdict == "mismatch":
        return done("ghost", f"pid {pid} alive but is not the recorded run: {detail}")
    return done("ambiguous", detail)


def stale_lease_matches(data: dict, now: datetime, *, ttl_minutes: float,
                        pending_ttl_minutes: float, agent_ids=(),
                        work_ids=()) -> dict:
    """Expired agent-leases.json entries that belong to a reaped record:
    {"leases": [keys], "pending": [indices]}. Expired means the entry
    leases.read() would already hide - an unparseable stamp or age past TTL.
    Matching means the lease key is the record's agent_id, or the entry's
    work_id names the record's directive slug."""
    agent_ids = {str(a) for a in agent_ids if a}
    work_ids = {str(w) for w in work_ids if w}
    now = now.replace(tzinfo=None)

    def _age(ts) -> float | None:
        try:
            then = datetime.fromisoformat(str(ts)).replace(tzinfo=None)
        except (TypeError, ValueError):
            return float("inf")                  # undatable entries read stale too
        return (now - then).total_seconds() / 60

    out = {"leases": [], "pending": []}
    leases = data.get("leases") or {}
    if isinstance(leases, dict):
        for key, lease in leases.items():
            if not isinstance(lease, dict):
                continue
            if key not in agent_ids and lease.get("work_id") not in work_ids:
                continue
            age = _age(lease.get("started"))
            if age is None or age >= ttl_minutes:
                out["leases"].append(key)
    pending = data.get("pending") or []
    if isinstance(pending, list):
        for i, entry in enumerate(pending):
            if not isinstance(entry, dict) or entry.get("work_id") not in work_ids:
                continue
            age = _age(entry.get("ts"))
            if age is None or age >= pending_ttl_minutes:
                out["pending"].append(i)
    return out
