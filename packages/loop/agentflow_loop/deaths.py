"""``eval deaths``: the post-mortem reporter for runs that died without a report.

Process_Died_Diagnosis_Directive.md (a): ``process_died`` is scorecard's name
for Blocked-note text, not a death_classifier signature - every run in that
class ended with no recorded exit code, no memory reading and no OS event
consulted. This reporter joins what the install already holds - runs.jsonl
records (the smart_kill/ended markers kill.py appends and, once instrumented,
the record's free_ram_gb/runs_alive spawn facts), the exit watcher's
<log>.exit.json records, death_events.jsonl, the devin supervisor's run
records, the dispatch logs and the directive queue logs - plus the Windows
Event Log evidence, and prints one row per unreported death plus the
hypothesis verdict.

Read-only like scorecard: facts in, text out, never writes. OS evidence reads
through wevtutil; any failure there (a POSIX box, no wevtutil, a refused
query, a timeout) reads as "no OS data", never an error.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
from collections import Counter
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path

from agentflow_loop import run_alive, scorecard

#: NTSTATUS-class exit codes Windows reports on resource exhaustion:
#: STATUS_NO_MEMORY, STATUS_INSUFFICIENT_RESOURCES, ERROR_OUTOFMEMORY.
_OOM_CODES = {0xC0000017, 0xC000009A, 0x8007000E}
#: Free RAM under this at the moment of death reads as memory pressure -
#: admission launches agents that expect GBs of headroom.
_LOW_RAM_GB = 2.0
#: Two unrelated pids dead inside this window is one external event (power
#: loss, teardown), not two independent per-run bugs.
_SIMULTANEOUS_MIN = 10
#: OS evidence is read across +/- this window around the death bound.
_EVENT_WINDOW = timedelta(minutes=15)
#: A run record and a queue-log attempt are the same dispatch within this skew
#: (the record stamps second precision, the queue log minutes).
_ATTEMPT_SKEW = timedelta(minutes=10)

_AGENT_BINARY = {"devin": "devin", "claude": "claude", "aider": "aider", "tobor": "openclaw"}

_KIND_LABEL = {"deliberate": "harness-self-kill", "memory": "memory pressure",
               "power": "host/power teardown", "crash": "agent crash"}

_EVIDENCE = re.compile(r"Event\[\d+\]:", re.M)


@dataclass
class Death:
    """One run record that ended without a report, with the evidence found."""

    repo: str
    directive: str
    agent: str
    pid: int
    started: str
    bound: datetime | None            # best estimate of when the process died
    runtime_min: int | None           # record start -> bound, in minutes
    last_line: str                    # the log's last non-empty line
    last_offset: int | None           # its byte offset in the log
    siblings: int | None              # other run records plausibly live at bound
    resumes: bool                     # a later run record or devin resume leg followed
    cluster: bool                     # another pid died inside _SIMULTANEOUS_MIN
    kind: str                         # deliberate | memory | power | crash | explained | silent
    exit: dict | None = None          # the <log>.exit.json record, when one exists
    marker: dict | None = None        # the kill ledger line (smart_kill/ended), when one
    classified: str = ""              # a death_events signature naming this death
    diagnosis: str = ""               # diagnose_log's read of the log tail
    os_crash: list = field(default_factory=list)   # WER/Application Error lines naming the agent
    os_power: list = field(default_factory=list)   # Kernel-Power / Kernel-General event lines
    os_checked: bool = False                       # the event log answered at all (vs 'no OS data')


# ---- ledger readers ----------------------------------------------------------------------------


def _read_jsonl(path) -> list[dict]:
    """Every dict line of a JSONL file; missing/garbage reads as []."""
    try:
        lines = Path(path).read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    out = []
    for line in lines:
        try:
            obj = json.loads(line.strip())
        except ValueError:
            continue
        if isinstance(obj, dict):
            out.append(obj)
    return out


def _ts(value) -> datetime | None:
    """An ISO stamp or epoch float -> naive datetime (record convention is local)."""
    if value is None:
        return None
    if isinstance(value, (int, float)):
        try:
            return datetime.fromtimestamp(value)
        except (OSError, OverflowError, ValueError):
            return None
    try:
        return datetime.fromisoformat(str(value)).replace(tzinfo=None)
    except (TypeError, ValueError):
        return None


def _minute_stamp(text) -> datetime | None:
    """The queue-log 'YYYY-MM-DD HH:MM' stamp format."""
    try:
        return datetime.strptime(str(text).strip(), "%Y-%m-%d %H:%M")
    except (TypeError, ValueError):
        return None


def _key(rec: dict) -> tuple[str, str]:
    return (str(rec.get("repo") or "").lower(), str(rec.get("file") or "").lower())


def _marker_for(rec: dict, markers: list[dict]) -> dict | None:
    """The kill ledger line for this run: same pid, same (repo, file)."""
    for m in markers:
        if (m.get("pid") == rec.get("pid")
                and str(m.get("repo")) == str(rec.get("repo"))
                and str(m.get("file")) == str(rec.get("file"))):
            return m
    return None


def _devin_records() -> list:
    """devin_cli_mcp's run records; an install without the package reads as []."""
    try:
        from devin_cli_mcp import runs as devin_runs
        return devin_runs.all_records()
    except Exception:                                                    # noqa: BLE001
        return []


def _devin_for(rec: dict, devin_records: list):
    """The supervisor record for this run's pid; None for non-devin agents."""
    for d in devin_records or []:
        if _key({"repo": d.repo, "file": d.directive}) != _key(rec):
            continue
        try:
            if int(getattr(d, "pid", 0) or 0) == int(rec.get("pid") or 0):
                return d
        except (TypeError, ValueError):
            continue
    return None


def _pid_alive(rec: dict) -> bool:
    """The record-liveness seam on the queue's own checker; a failure reads as
    dead (the reporter's job is corpses; a live pid it cannot verify stays a row)."""
    try:
        from directive_queue_mcp import runner
        return run_alive.run_alive(rec, pid_check=runner.pid_alive)
    except Exception:                                                    # noqa: BLE001
        return False


def _diagnose(log_path) -> str:
    """runner.diagnose_log through the queue's own seam; '' when unreadable."""
    try:
        from directive_queue_mcp import runner
        return runner.diagnose_log(log_path) or "" if log_path else ""
    except Exception:                                                    # noqa: BLE001
        return ""


def _exit_record(log_path) -> dict | None:
    try:
        from directive_queue_mcp import exitwatch
        return exitwatch.load_exit(log_path)
    except Exception:                                                    # noqa: BLE001
        return None


def _exit_records(rec: dict, devin_records: list) -> dict | None:
    """<log>.exit.json for the run; the matching devin record's log covers a
    resume leg's death, whose watcher keyed its record to the resume log."""
    found = _exit_record(rec.get("log"))
    if found:
        return found
    for d in devin_records or []:
        if _key({"repo": d.repo, "file": d.directive}) != _key(rec):
            continue
        found = _exit_record(getattr(d, "log", None))
        if found:
            return found
    return None


def _mtime(path) -> datetime | None:
    if not path:
        return None                          # Path("") is the checkout, not a log
    try:
        return datetime.fromtimestamp(Path(path).stat().st_mtime)
    except (OSError, TypeError, ValueError):
        return None


def _last_log_line(log_path) -> tuple[str, int | None]:
    """(last non-empty line, byte offset of its first byte) - what the run was
    doing when cut, for every silent-class row."""
    try:
        raw = Path(log_path).read_bytes()
    except (OSError, TypeError, ValueError):
        return "", None
    end = len(raw.rstrip())
    if end == 0:
        return "", None
    at = raw.rfind(b"\n", 0, end) + 1
    return raw[at:end].decode("utf-8", errors="replace").strip()[:140], at


def _match_attempt(rec: dict, attempts: list) -> scorecard.Attempt | None:
    """The queue-log attempt this run record is one leg of: same (repo, file),
    started within _ATTEMPT_SKEW of the record's stamp."""
    start = _ts(rec.get("started"))
    if start is None:
        return None
    best, skew = None, _ATTEMPT_SKEW
    for a in attempts or []:
        at = _minute_stamp(a.started)
        if at is None:
            continue
        delta = abs(at - start)
        if delta <= skew:
            best, skew = a, delta
    return best


def _bound_of(rec: dict, attempt, marker, exit_rec, devin_rec) -> datetime | None:
    """When the run most plausibly died, most-direct evidence first: the exit
    record's true exit instant, the kill marker's stamp, the devin supervisor's
    last session activity, the dispatch log's mtime, the attempt's end."""
    for cand in (_ts(exit_rec.get("exited_at")) if exit_rec else None,
                 _ts(marker.get("ended")) if marker else None,
                 _ts(getattr(devin_rec, "last_activity", None) if devin_rec else None),
                 _mtime(rec.get("log")),
                 _minute_stamp(attempt.ended) if attempt else None):
        if cand is not None:
            return cand
    return None


def _live_at(rec: dict, bound: datetime | None, at: datetime) -> bool:
    """A sibling run record plausibly alive at `at`: it started no later and its
    own bound is `at` or later - or, with no bound at all, it simply started
    before (the conservative read: it may have died unrecorded)."""
    start = _ts(rec.get("proc_started")) or _ts(rec.get("started"))
    if start is None or start > at:
        return False
    return bound is None or bound >= at


def _resumed(rec: dict, records: list, devin_records: list) -> bool:
    """Whether work continued after this leg died: a later run record for the
    same directive (a nudge, a redispatch) or a devin resume leg."""
    key, start = _key(rec), str(rec.get("started") or "")
    for other in records:
        if other is not rec and _key(other) == key and str(other.get("started") or "") > start:
            return True
    for d in devin_records or []:
        if (_key({"repo": d.repo, "file": d.directive}) == key
                and int(getattr(d, "resumes", 0) or 0) > 0):
            return True
    return False


def _classified_for(rec: dict, events: list, bound: datetime | None) -> str:
    """The death_events signature nearest this death (within the day), so a
    classified death never counts as silent."""
    key = _key(rec)
    best, gap = "", timedelta(days=1)
    for ev in events:
        if (str(ev.get("repo")).lower(), str(ev.get("directive")).lower()) != key:
            continue
        at = _ts(ev.get("at"))
        delta = abs(at - bound) if at and bound else timedelta(minutes=1)
        if delta <= gap:
            best, gap = str(ev.get("signature") or ""), delta
    return best


def _exit_code(exit_rec: dict | None) -> int | None:
    """The record's exit code masked unsigned (records store the DWORD)."""
    try:
        return int(exit_rec["exit_code"]) & 0xFFFFFFFF
    except (TypeError, ValueError, KeyError):
        return None


def _low_ram(exit_rec: dict | None) -> bool:
    try:
        return float(exit_rec["free_ram_gb_at_death"]) < _LOW_RAM_GB
    except (TypeError, ValueError, KeyError):
        return False


# ---- OS evidence -------------------------------------------------------------------------------


def _wevtutil(log_name: str, query: str, *, timeout: float = 20.0) -> str | None:
    """`wevtutil qe <log> /q:<query> /f:text` output, or None on ANY failure -
    a non-Windows box, no wevtutil, a refused query, a timeout all read as
    'no OS data', never an error."""
    if os.name != "nt":
        return None
    try:
        out = subprocess.run(
            ["wevtutil", "qe", log_name, f"/q:{query}", "/f:text", "/c:40"],
            capture_output=True, text=True, stdin=subprocess.DEVNULL,
            timeout=timeout, creationflags=subprocess.CREATE_NO_WINDOW)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return out.stdout if out.returncode == 0 else None


def _window(bound: datetime) -> tuple[str, str]:
    """The XPath SystemTime bounds: local stamps -> UTC, padded by the window."""
    lo = (bound - _EVENT_WINDOW).astimezone(timezone.utc)
    hi = (bound + _EVENT_WINDOW).astimezone(timezone.utc)
    fmt = "%Y-%m-%dT%H:%M:%S.000Z"
    return lo.strftime(fmt), hi.strftime(fmt)


def _event_lines(text: str) -> list[str]:
    """One 'EventID <id> <date> <first description line>' per event in wevtutil's
    /f:text output."""
    lines = []
    for block in _EVIDENCE.split(text)[1:]:
        eid = re.search(r"Event ID:\s*(\d+)", block)
        date = re.search(r"Date:\s*(\S+)", block)
        desc = ""
        if "Description:" in block:
            tail = block.split("Description:", 1)[1].strip().splitlines()
            desc = tail[0].strip() if tail else ""
        lines.append(f"EventID {eid.group(1) if eid else '?'} "
                     f"{date.group(1) if date else ''} {desc}".strip()[:160])
    return lines


def _os_events(bound: datetime | None, agent: str, wevtutil) -> tuple[list, list] | None:
    """(crash lines, power lines) the OS logged around the death, or None when
    the event log cannot be read at all - 'no OS data' is a finding, not a
    traceback. Crash lines are the WER/Application Error/Hang events that name
    the agent's binary; power lines the Kernel-Power/Kernel-General events in
    the window."""
    if bound is None or wevtutil is None:
        return None
    lo, hi = _window(bound)
    window = f"TimeCreated[@SystemTime>='{lo}' and @SystemTime<='{hi}']"
    try:
        app = wevtutil("Application",
                       f"*[System[(EventID=1000 or EventID=1001 or EventID=1002) and {window}]]")
        system = wevtutil("System",
                          f"*[System[((Provider[@Name='Microsoft-Windows-Kernel-Power'] "
                          f"and (EventID=41 or EventID=42 or EventID=107 "
                          f"or EventID=506 or EventID=507)) "
                          f"or (Provider[@Name='Microsoft-Windows-Kernel-General'] "
                          f"and (EventID=12 or EventID=13))) and {window}]]")
    except Exception:                                                    # noqa: BLE001
        return None                                     # a failed read is 'no OS data'
    if app is None and system is None:
        return None
    binary = (_AGENT_BINARY.get(str(agent).split("-")[0].lower()) or str(agent)).lower()
    crash = [line for line in _event_lines(app or "")
             if binary and (f"{binary}.exe" in line.lower() or binary in line.lower())]
    return crash, _event_lines(system or "")


# ---- classification ----------------------------------------------------------------------------


def _kind(marker, exit_rec, os_ev, classified, diagnosis) -> str:
    """The row's class, most-evidenced first: a kill marker is deliberate; an
    OOM-class exit code or GBs-free under the floor is memory pressure; OS
    power events are host teardown; a crash event or nonzero exit is the agent
    dying; a classifier signature or log diagnosis means the death was never
    silent; everything else is the class this instrument exists to solve."""
    if marker is not None:
        return "deliberate"
    code = _exit_code(exit_rec)
    if code in _OOM_CODES or _low_ram(exit_rec):
        return "memory"
    if os_ev and os_ev[1]:
        return "power"
    if os_ev and os_ev[0] or (code is not None and code != 0):
        return "crash"
    if classified or diagnosis:
        return "explained"
    return "silent"


def _verdict(rows: list) -> str:
    """One hypothesis for the table, per the directive's decision rule: all
    deliberate -> harness-self-kill (a mislabelled kill, not a mystery);
    exit-code/RAM pattern -> memory pressure; simultaneous deaths or power
    events -> host/power teardown; agent-named crashes -> agent crash;
    everything else -> inconclusive, the .exit.json fields decide it."""
    counts = Counter(d.kind for d in rows)
    total = len(rows)
    parts = ", ".join(f"{k} {v}" for k, v in sorted(counts.items()))
    if counts.get("deliberate") == total:
        return ("harness-self-kill: every unreported death carries a "
                "smart_kill/ended marker - a mislabelled deliberate kill, "
                "not a silent death")
    if not counts.get("silent"):
        decisive = {k: counts.get(k, 0) for k in ("memory", "power", "crash")}
        if any(decisive.values()):
            dominant = max(decisive, key=lambda k: decisive[k])
            return f"{_KIND_LABEL[dominant]} ({parts})"
        return f"no silent deaths; every row is explained or deliberate ({parts})"
    return ("inconclusive, instrumentation required - "
            f"{counts['silent']} of {total} rows have no exit, memory, power or "
            f"crash evidence ({parts}); the .exit.json fields instrumented by "
            "this directive decide it from here")


def _evidence(d: Death) -> str:
    """The row's evidence cell: the strongest fact first, the last words last."""
    bits = []
    if d.exit:
        if d.exit.get("open_error"):
            bits.append(f"exit.json: {d.exit['open_error']}")
        else:
            try:
                from directive_queue_mcp import exitwatch
                bits.append(exitwatch.describe(d.exit))
            except Exception:                                            # noqa: BLE001
                bits.append("exit.json present")
    if d.marker:
        bits.append(f"marker: {d.marker.get('smart_kill') or 'ended'}")
    if d.classified:
        bits.append(f"classifier: {d.classified}")
    if d.diagnosis:
        bits.append(f"log: {d.diagnosis}")
    if d.os_crash:
        bits.append(f"WER: {d.os_crash[0]}")
    if d.os_power:
        bits.append(f"os: {d.os_power[0]}")
    if d.cluster:
        bits.append("simultaneous death window")
    if d.last_line:
        off = f" @{d.last_offset}" if d.last_offset is not None else ""
        bits.append(f'last: "{d.last_line[:60]}"{off}')
    return "; ".join(bits)[:160]


# ---- the report --------------------------------------------------------------------------------


def _row(rec: dict, records: list, markers: list, events: list, attempts: list,
         devin_records: list, bounds: dict, pid_alive, diagnose, wevtutil) -> Death | None:
    """One Death row, or None when the record is not an unreported death
    (still running, or its attempt reached Review)."""
    try:
        pid = int(rec.get("pid") or 0)
    except (TypeError, ValueError):
        return None
    if pid <= 0 or pid_alive(rec):
        return None
    attempt = _match_attempt(rec, attempts)
    if attempt is not None and attempt.outcome == "review":
        return None                                        # it reported; not an unreported death
    key = _key(rec)
    marker = _marker_for(rec, markers)
    exit_rec = _exit_records(rec, devin_records)
    devin_rec = _devin_for(rec, devin_records)
    bound = bounds.get(id(rec))
    start = _ts(rec.get("proc_started")) or _ts(rec.get("started"))
    runtime = round((bound - start).total_seconds() / 60) if bound and start else None
    last_line, last_off = _last_log_line(rec.get("log"))
    siblings = None
    if bound is not None:
        siblings = sum(1 for other in records if other is not rec
                       and _live_at(other, bounds.get(id(other)), bound))
    classified = _classified_for(rec, events, bound)
    os_ev = _os_events(bound, str(rec.get("agent") or ""), wevtutil)
    diagnosis = diagnose(rec.get("log"))
    return Death(repo=str(rec.get("repo") or ""), directive=str(rec.get("file") or ""),
                 agent=str(rec.get("agent") or ""), pid=pid,
                 started=str(rec.get("started") or ""), bound=bound,
                 runtime_min=runtime, last_line=last_line, last_offset=last_off,
                 siblings=siblings, resumes=_resumed(rec, records, devin_records),
                 cluster=False, kind=_kind(marker, exit_rec, os_ev, classified, diagnosis),
                 exit=exit_rec, marker=marker, classified=classified,
                 diagnosis=diagnosis,
                 os_crash=list(os_ev[0]) if os_ev else [],
                 os_power=list(os_ev[1]) if os_ev else [],
                 os_checked=os_ev is not None)


def collect(dispatch_log_dir, workspace=None, protected=frozenset(), *,
            attempts=None, devin_records=None, pid_alive=None, diagnose=None,
            wevtutil=_wevtutil) -> list[Death]:
    """Every run record that ended without a report, evidence attached.

    A record is an unreported death when its pid is dead and its queue-log
    attempt (matched by start stamp) never reached Review - Blocked, killed,
    requeued, superseded and still-"open" rows all ended the same way for the
    process. Pure reads only: nothing here writes a file, a status or a ledger.
    """
    dispatch_log_dir = Path(dispatch_log_dir)
    ledger = _read_jsonl(dispatch_log_dir / "runs.jsonl")
    records = [r for r in ledger if r.get("started")]           # runs, not kill markers
    markers = [r for r in ledger if r.get("ended") or r.get("smart_kill")]
    events = _read_jsonl(dispatch_log_dir / "death_events.jsonl")
    if attempts is None:
        attempts = scorecard.collect(Path(workspace), protected)
    by_key: dict = {}
    for a in attempts:
        by_key.setdefault((a.repo.lower(), a.directive.lower()), []).append(a)
    if devin_records is None:
        devin_records = _devin_records()
    pid_alive = pid_alive or _pid_alive
    diagnose = diagnose or _diagnose
    bounds = {}
    for rec in records:
        bounds[id(rec)] = _bound_of(rec, _match_attempt(rec, by_key.get(_key(rec), ())),
                                    _marker_for(rec, markers),
                                    _exit_records(rec, devin_records),
                                    _devin_for(rec, devin_records))
    rows = [row for rec in records
            if (row := _row(rec, records, markers, events, by_key.get(_key(rec), ()),
                            devin_records, bounds, pid_alive, diagnose, wevtutil))]
    # Simultaneous deaths of unrelated processes are one external event, not N
    # per-run bugs: two pids gone inside the same window is the power/teardown
    # tell. The upgrade reaches only rows with no stronger story of their own.
    bounded = [d for d in rows if d.bound is not None]
    for a in bounded:
        for b in bounded:
            if a is not b and a.pid != b.pid and \
                    abs((a.bound - b.bound).total_seconds()) <= _SIMULTANEOUS_MIN * 60:
                a.cluster = b.cluster = True
    for d in rows:
        if d.cluster and d.kind == "silent":
            d.kind = "power"
    return sorted(rows, key=lambda d: (d.bound or datetime.min, d.repo, d.directive))


def report_text(rows: list, log_dir=None) -> str:
    """The deaths table plus the verdict line."""
    if not rows:
        where = f" under {log_dir}" if log_dir else ""
        return (f"no dead run records{where}: no run ended unreported in the "
                "ledgers (fresh checkout, or every dead run reported)")
    lines = [f"{'repo/directive':44} {'pid':>7} {'agent':<7} {'mins':>6} "
             f"{'died ~':<15} {'sibs':>4} {'res':>3} {'kind':<10} evidence"]
    for d in rows:
        bound = d.bound.strftime("%m-%d %H:%M:%S") if d.bound else "-"
        key = f"{d.repo}/{d.directive}"[:44]
        runtime = d.runtime_min if d.runtime_min is not None else "-"
        sibs = d.siblings if d.siblings is not None else "-"
        lines.append(f"{key:44} {d.pid:>7} {d.agent[:7]:<7} {runtime:>6} "
                     f"{bound:<15} {sibs:>4} {'y' if d.resumes else '-':>3} "
                     f"{d.kind:<10} {_evidence(d)}")
    counts = Counter(d.kind for d in rows)
    parts = ", ".join(f"{k} {v}" for k, v in sorted(counts.items()))
    lines.append("")
    if not any(d.os_checked for d in rows):
        lines.append("OS event log: no OS data (wevtutil read nothing for any row)")
    lines += [f"{len(rows)} unreported deaths ({parts})",
              f"verdict: {_verdict(rows)}"]
    return "\n".join(lines)


def _row_dict(d: Death) -> dict:
    out = asdict(d)
    out["bound"] = d.bound.isoformat() if d.bound else None
    return out


def main(args) -> int:
    from directive_queue_mcp import config as qconfig
    log_dir = Path(qconfig.DISPATCH_LOG_DIR)
    rows = collect(log_dir, scorecard.workspace(getattr(args, "workspace", None)),
                   frozenset(qconfig.PROTECTED_REPOS))
    if getattr(args, "json", False):
        print(json.dumps([_row_dict(d) for d in rows], indent=2))
    else:
        print(report_text(rows, log_dir))
    return 0
