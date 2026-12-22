"""The ledger registry: one frozen entry per append-only JSONL ledger under
`state_dir`, plus the shared writer, reader and status report.

Ledger_Registry_And_Schema_Version_Directive: until now a dozen modules each
hand-rolled an append to a file only `grep .jsonl` could find, and no record
carried a schema version - readers infer record age from missing fields.
`LEDGERS` is the one inventory; `append()` is the writer migrated ledger
modules call, stamping `{"v": schema_version, "ts": ..., **record}` on every
line; `status()` feeds doctor's `ledgers:` block.

relpath is under the install's `state_dir`; the `dispatch_logs/` entries are
`settings.dispatch_logs`, which config derives as `state_dir/dispatch_logs`.
retention_days is the ledger's own configured retention (beat-ledger's
30-day rotate), not a new policy - None means it never rotates. Writers that
hold a resolved path instead of a state_dir (death_classifier's
caller-owns-the-dir contract, LocalLedger's configured ledger_file) call
`append_path` with the same name so the registry still supplies `v`.

Known ledgers with no fixed relpath - deliberately not registered: the
mailbox store (`[mailbox] store` is a configured path), the per-entity files
(`entities/<entity>/events.jsonl` and `pending_signals.jsonl`, the first a
projection of entities-audit.jsonl), `context/briefs/<agent>.jsonl`,
`evals/quarantine/<stamp>.jsonl`, the gzipped trajectory artifacts, and the
mailbox-relay branch files (`verify/requests.jsonl`, the inbox/outbox and
hub logs - they live on a git ref, not this machine's state_dir).
"""

from __future__ import annotations

import json
import os
import time
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

#: The same malformed-line cap eval_run.read_ledger enforces: a ledger noisier
#: than this is corrupt, not noisy, and a reader must fail loudly rather than
#: under-count a partial file. test_ledgers pins this equal to
#: eval_run.LEDGER_MALFORMED_MAX so the two can never drift apart.
MALFORMED_MAX = 5

#: The doctor block's warn thresholds: bytes and the share of lines carrying
#: no schema version.
SIZE_WARN = 50 * 1024 * 1024
UNVERSIONED_WARN = 0.10

#: status()'s bounded read: a ledger past this window contributes its first
#: line (the oldest record - the only thing the retention rule needs) plus
#: every complete line inside the last STATUS_TAIL_BYTES. A 200 MB ledger is
#: sampled, never scanned whole, on every pulse (Pulse_Watch_Stall WP5).
STATUS_TAIL_BYTES = 4 * 1024 * 1024

#: Record timestamp keys, most-canonical first. `ts` is the append envelope's
#: own stamp; the rest cover the ledgers written before it existed.
_TS_KEYS = ("ts", "at", "timestamp", "started", "ended")


class LedgerError(ValueError):
    """A ledger is corrupt beyond MALFORMED_MAX."""


@dataclass(frozen=True)
class Ledger:
    """One registered ledger: name = relpath minus .jsonl (unique - three
    different runs.jsonl files exist), owner_module = its writer.

    trimmed_by names the function that keeps the file bounded itself (a
    compacting rewrite on write). retention_days and max_bytes then describe
    when that trim acts, status() still reports age_overdue / over_cap as
    facts, but `overdue` stays False: the janitor's whole-file quarantine
    never takes a file its writer trims."""

    name: str
    relpath: str
    schema_version: int
    retention_days: int | None
    owner_module: str
    max_bytes: int | None = None
    trimmed_by: str | None = None


LEDGERS: tuple[Ledger, ...] = (
    Ledger("ledger", "ledger.jsonl", 1, None, "agentflow_loop.ledger"),
    Ledger("beat-ledger", "beat-ledger.jsonl", 1, 30, "agentflow_loop.beat_ledger"),
    Ledger("sessions", "sessions.jsonl", 1, None, "agentflow_loop.session_ledger"),
    Ledger("reclaim_auto", "reclaim_auto.jsonl", 1, None, "agentflow_loop.reclaim_auto"),
    Ledger("timings", "timings.jsonl", 1, None, "agentflow_loop.pacing"),
    Ledger("wake-minutes", "wake-minutes.jsonl", 1, None, "agentflow_budget.wakes"),
    Ledger("resource-runs", "resource-runs.jsonl", 1, None,
           "agentflow_loop.resource_sampler_io"),
    Ledger("propel_outcomes", "propel_outcomes.jsonl", 1, None, "agentflow_loop.propel"),
    Ledger("decompositions", "decompositions.jsonl", 1, None, "agentflow_loop.decompose"),
    Ledger("agents", "agents.jsonl", 1, None, "directive_queue_mcp.ids"),
    Ledger("entities-audit", "entities-audit.jsonl", 1, None,
           "agentflow_loop.overseer_entities"),
    Ledger("mail-new", "mail-new.jsonl", 1, None, "agentflow_loop.mail_beat"),
    Ledger("mailbox-local", "mailbox-local.jsonl", 1, None,
           "agentflow_loop.mailbox_peer_transports"),
    Ledger("janitor", "janitor.jsonl", 1, 30, "agentflow_loop.janitor",
           max_bytes=40 * 1024 * 1024),
    Ledger("overseer_events", "overseer_events.jsonl", 1, 7,
           "agentflow_loop.overseer_driver", max_bytes=40 * 1024 * 1024),
    Ledger("controller_events", "controller_events.jsonl", 1, None,
           "agentflow_loop.controller_beat"),
    Ledger("overseer-gate", "overseer-gate.jsonl", 1, None, "agentflow_loop.digest_gate"),
    Ledger("cloud_watch", "cloud_watch.jsonl", 1, None, "agentflow_loop.cloud_watch"),
    Ledger("dead-agents", "dead-agents.jsonl", 1, None, "agentflow_loop.dead_agents"),
    Ledger("boot-reconcile", "boot-reconcile.jsonl", 1, None,
           "agentflow_loop.boot_reconcile"),
    # one record per boot; reboot_readiness reads it back for the restart-storm
    # bounds (a week of boots), so it never rotates
    Ledger("reboot-report", "reboot-report.jsonl", 1, None, "agentflow_loop.recover"),
    Ledger("peer-events", "peer-events.jsonl", 1, None, "agentflow_loop.peer_events"),
    Ledger("power-remote", "power-remote.jsonl", 1, None, "agentflow_loop.power_remote"),
    Ledger("secrets-audit", "secrets-audit.jsonl", 1, None, "agentflow_loop.secrets_cmd"),
    Ledger("merge_log", "merge_log.jsonl", 1, None, "agentflow_loop.safe_merge"),
    Ledger("rfd_publish_log", "rfd_publish_log.jsonl", 1, None,
           "agentflow_loop.rfd_publish"),
    Ledger("web-chat", "web-chat.jsonl", 1, None, "agentflow_chat.adapters.web"),
    Ledger("av-bench", "av-bench.jsonl", 1, None, "agentflow_loop.defender_check"),
    Ledger("defender-fix", "defender-fix.jsonl", 1, None, "agentflow_loop.defender_fix"),
    Ledger("plan-usage", "plan-usage.jsonl", 1, None, "agentflow_budget.snapshots"),
    Ledger("devin-usage", "devin-usage.jsonl", 1, None, "agentflow_loop.devin_meter"),
    Ledger("subagent-tags", "subagent-tags.jsonl", 1, None, "agentflow_budget.leases"),
    Ledger("models/probes", "models/probes.jsonl", 1, None, "agentflow_loop.model_probe"),
    Ledger("free/runs", "free/runs.jsonl", 1, None, "agentflow_loop.free_run"),
    Ledger("free/usage", "free/usage.jsonl", 1, None, "agentflow_free.usage"),
    Ledger("free/reviewer_shadow", "free/reviewer_shadow.jsonl", 1, None,
           "agentflow_loop.reviewer_shadow"),
    Ledger("free/free_outcomes", "free/free_outcomes.jsonl", 1, None,
           "agentflow_free.outcomes"),
    Ledger("agents/lane_records", "agents/lane_records.jsonl", 1, None,
           "agentflow_agents.lane_records"),
    Ledger("agents/lane_outcomes", "agents/lane_outcomes.jsonl", 1, None,
           "agentflow_agents.lane_records"),
    Ledger("free/model_limits", "free/model_limits.jsonl", 1, None,
           "agentflow_free.model_limits"),
    Ledger("free/bench/provider_rows", "free/bench/provider_rows.jsonl", 1, None,
           "agentflow_free.bench"),
    Ledger("free/ramp_moves", "free/ramp_moves.jsonl", 1, None,
           "agentflow_loop.free_ramp_probation"),
    Ledger("antigravity/runs", "antigravity/runs.jsonl", 1, None,
           "agentflow_loop.antigravity_run"),
    Ledger("evals/daily", "evals/daily.jsonl", 1, None, "agentflow_loop.eval_daily"),
    Ledger("watchdog/chrome-watchdog", "watchdog/chrome-watchdog.jsonl", 1, None,
           "agentflow_loop.chrome_watchdog"),
    Ledger("watchdog-findings", "watchdog-findings.jsonl", 1, 7,
           "agentflow_loop.core_invariants_watchdog",
           max_bytes=10 * 1024 * 1024),
    Ledger("independent-watchdog", "independent-watchdog.jsonl", 1, None,
           "agentflow_loop.independent_watchdog"),
    Ledger("evals/evals", "evals/evals.jsonl", 1, None, "agentflow_loop.eval_run"),
    Ledger("evals/judge", "evals/judge.jsonl", 1, None, "agentflow_loop.eval_judge"),
    Ledger("evals/review_evals", "evals/review_evals.jsonl", 1, None,
           "agentflow_loop.eval_review"),
    Ledger("evals/mail-live", "evals/mail-live.jsonl", 1, None,
           "agentflow_loop.mail_eval_live"),
    Ledger("evals/silver", "evals/silver.jsonl", 1, None, "agentflow_loop.silver"),
    Ledger("alert_triage", "alert_triage.jsonl", 1, None,
           "agentflow_loop.alert_triage"),
    Ledger("evals/trajectories/pairs", "evals/trajectories/pairs.jsonl", 1, None,
           "agentflow_loop.trajectory"),
    Ledger("context/proposals", "context/proposals.jsonl", 1, None,
           "agentflow_loop.context_pack.proposals"),
    Ledger("context/receipts", "context/receipts.jsonl", 1, None,
           "agentflow_loop.context_pack.handoff_store"),
    Ledger("dispatch_logs/runs", "dispatch_logs/runs.jsonl", 1, None,
           "directive_queue_mcp.runner"),
    Ledger("dispatch_logs/costs", "dispatch_logs/costs.jsonl", 1, None,
           "directive_queue_mcp.costs"),
    Ledger("dispatch_logs/outcome_events", "dispatch_logs/outcome_events.jsonl",
           1, None, "directive_queue_mcp.outcome_events"),
    Ledger("dispatch_logs/refused_calls", "dispatch_logs/refused_calls.jsonl", 1, None,
           "agentflow_loop.refusals"),
    Ledger("dispatch_logs/death_events", "dispatch_logs/death_events.jsonl", 1, None,
           "agentflow_loop.death_classifier"),
    Ledger("dispatch_logs/auto_approve", "dispatch_logs/auto_approve.jsonl", 1, None,
           "agentflow_loop.auto_approve"),
    Ledger("dispatch_logs/unknown_signatures",
           "dispatch_logs/unknown_signatures.jsonl", 1, None,
           "agentflow_loop.death_classifier"),
    Ledger("dispatch_logs/delegate_actions",
           "dispatch_logs/delegate_actions.jsonl", 1, None,
           "directive_queue_mcp.delegate_audit"),
    Ledger("repo_exclusion", "repo_exclusion.jsonl", 1, None,
           "directive_queue_mcp.repo_guard"),
    Ledger("human-signal", "human-signal.jsonl", 1, None,
           "agentflow_loop.human_signal"),
    Ledger("judgments", "judgments.jsonl", 1, None,
           "agentflow_loop.judgment_ledger"),
    Ledger("events", "events.jsonl", 1, None, "agentflow_loop.events"),
    Ledger("machine-samples", "machine-samples.jsonl", 1, 7,
           "agentflow_loop.machine_sampler"),
    Ledger("machine-sessions", "machine-sessions.jsonl", 1, 90,
           "agentflow_loop.machine_profile_store"),
    Ledger("hardware-health", "hardware-health.jsonl", 1, 30,
           "agentflow_loop.hardware_health"),
    Ledger("disk-report", "disk-report.jsonl", 1, 30,
           "agentflow_loop.disk_report"),
    Ledger("cadence", "cadence.jsonl", 1, None, "agentflow_loop.cadence_report"),
    Ledger("steward-tickets", "steward-tickets.jsonl", 1, None,
           "agentflow_loop.steward_tickets"),
    Ledger("core-close", "core-close.jsonl", 1, None, "agentflow_loop.core_close"),
    # usage_ledger_io.trim() keeps both bounded: it rewrites a file once its oldest
    # line is KEEP_DAYS + TRIM_SLACK_DAYS (90 + 7) old or it is over MAX_BYTES (20 MB).
    # The figures here are trim's own (test_usage_ledger_io pins them), and trimmed_by
    # keeps the janitor from quarantining what trim keeps.
    Ledger("usage/rows", "usage/rows.jsonl", 1, 97, "agentflow_loop.usage_ledger_io",
           max_bytes=20 * 1024 * 1024,
           trimmed_by="agentflow_loop.usage_ledger_io.trim"),
    Ledger("usage/moments", "usage/moments.jsonl", 1, 97,
           "agentflow_loop.usage_ledger_io", max_bytes=20 * 1024 * 1024,
           trimmed_by="agentflow_loop.usage_ledger_io.trim"),
    Ledger("verify-cloud-divergences", "verify-cloud-divergences.jsonl", 1, None,
           "agentflow_loop.verify_cloud_audit"),
    Ledger("cloud/holds", "cloud/holds.jsonl", 1, 30,
           "agentflow_loop.cloud_agents.holds", max_bytes=5 * 1024 * 1024),
)

_BY_NAME = {entry.name: entry for entry in LEDGERS}


def ledger(name: str) -> Ledger:
    """The registry entry for `name`; KeyError when it is not registered - a
    caller typo is a bug, never the silent write `append` swallows."""
    return _BY_NAME[name]


def _stamp(now) -> str:
    """The envelope's `ts`: `now` (datetime or string) or the local clock."""
    if now is None:
        now = datetime.now().astimezone()
    if hasattr(now, "isoformat"):
        return now.isoformat(timespec="seconds")
    return str(now)


@contextmanager
def locked(path, *, timeout: float = 5.0):
    """The cross-platform append lock for one ledger file, held on a sidecar.

    A ledger writer and the janitor's copy+truncate rotation use the same
    byte-range lock, so a writer keeping its ledger open can continue appending
    after an in-place truncation without losing a line. Acquisition failure
    after `timeout` seconds raises TimeoutError; callers that must never break
    measured work catch it as part of their existing broad ledger guard.
    """
    path = Path(path)
    lock_path = path.with_name(path.name + ".lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    handle = open(lock_path, "a+b")
    acquired = False
    deadline = time.monotonic() + max(0.0, float(timeout))
    try:
        while True:
            try:
                if os.name == "nt":
                    import msvcrt
                    handle.seek(0)
                    msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                acquired = True
                break
            except OSError:
                if time.monotonic() >= deadline:
                    raise TimeoutError(f"ledger lock timed out: {lock_path}")
                time.sleep(0.05)
        yield lock_path
    finally:
        if acquired:
            try:
                if os.name == "nt":
                    import msvcrt
                    handle.seek(0)
                    msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass
        handle.close()


def append(state_dir, name: str, record: dict, *, now=None,
           secrets_file=None) -> dict | None:
    """One `{"v": schema_version, "ts": ..., **record}` line on the named
    ledger's file under `state_dir` - a caller's own `ts` (or `v`) wins the
    merge. Never raises: the beat-ledger contract is that a ledger error can
    never break the work being measured. Returns the stamped row, or None
    when the write failed. Every record is scrub_record'ed before writing -
    `secrets_file` is the install's own when a caller has settings to hand
    (None keeps the generic pass)."""
    entry = ledger(name)
    return append_path(Path(state_dir) / entry.relpath, name, record, now=now,
                       secrets_file=secrets_file)


def append_path(path, name: str, record: dict, *, now=None,
                secrets_file=None) -> dict | None:
    """append() for a caller holding the resolved file path instead of a
    state_dir. The registry still supplies the schema version."""
    entry = ledger(name)
    try:
        from agentflow_loop import scrub
        row = {"v": entry.schema_version, "ts": _stamp(now),
               **scrub.scrub_record(record, secrets_file=secrets_file)}
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        with locked(path):
            with open(path, "a", encoding="utf-8") as handle:
                handle.write(json.dumps(row) + "\n")
        return row
    except Exception:                                                    # noqa: BLE001
        return None


def read(state_dir, name: str) -> tuple[list, int]:
    """(records, malformed) for the named ledger. Malformed lines are skipped
    and counted; past MALFORMED_MAX the ledger is corrupt, not noisy, and this
    raises LedgerError - eval_run.read_ledger's rule for every ledger. A
    missing file reads as ([], 0)."""
    entry = ledger(name)
    try:
        lines = (Path(state_dir) / entry.relpath).read_text(
            encoding="utf-8").splitlines()
    except OSError:
        return [], 0
    out, bad = [], 0
    for line in lines:
        try:
            out.append(json.loads(line))
        except ValueError:
            bad += 1
            if bad > MALFORMED_MAX:
                raise LedgerError(
                    f"{entry.relpath} has {bad} malformed line(s) - the ledger "
                    "is corrupt; fix or remove it before trusting its counts")
    return out, bad


def _record_ts(rec) -> datetime | None:
    """The record's timestamp - `ts` first, then the stamps the pre-registry
    ledgers use. None when nothing parses."""
    if not isinstance(rec, dict):
        return None
    for key in _TS_KEYS:
        value = rec.get(key)
        if value is None:
            continue
        try:
            return datetime.fromisoformat(str(value))
        except ValueError:
            continue
    return None


def _read_window(path: Path, tail_bytes: int) -> tuple[list[str], bool]:
    """(lines, sampled) for a ledger too big to scan whole: the file's first
    line - the oldest record, the only thing the retention rule needs - plus
    every complete line inside the last `tail_bytes`. The partial record the
    window lands in the middle of is dropped."""
    size = path.stat().st_size
    with open(path, "rb") as fh:
        first = fh.readline().decode("utf-8", "replace")
        fh.seek(max(0, size - tail_bytes))
        if size > tail_bytes:
            fh.readline()                                # skip the cut line
        tail = fh.read().decode("utf-8", "replace").splitlines()
    if tail and first.strip() and tail[0] == first:
        tail = tail[1:]                                  # head overlapped tail
    return ([first] if first.strip() else []) + tail, True


def status(state_dir, now=None, *, tail_bytes=None) -> list[dict]:
    """One dict per registered ledger: exists, bytes, lines, oldest/newest
    record timestamp, the count and share of lines without `v`, the
    configured retention_days and max_bytes, and the rotation flags:
    `age_overdue` (oldest line older than retention) and `over_cap` (bytes
    past max_bytes) stay separate so consumers can name the cause;
    `overdue` is either one firing, except on a ledger with `trimmed_by`
    set, which is never overdue. `tail_bytes` bounds the read: a file
    past the window reports `sampled` True, its first line's timestamp as
    oldest, and line/unversioned counts from the sampled window."""
    now = now or datetime.now().astimezone()
    out = []
    for entry in LEDGERS:
        row = {"name": entry.name, "relpath": entry.relpath, "exists": False,
               "bytes": 0, "lines": 0, "oldest_ts": None, "newest_ts": None,
               "unversioned": 0, "unversioned_share": 0.0, "sampled": False,
               "retention_days": entry.retention_days,
               "max_bytes": entry.max_bytes, "age_overdue": False,
               "over_cap": False, "overdue": False,
               "trimmed_by": entry.trimmed_by}
        path = Path(state_dir) / entry.relpath
        try:
            row["bytes"] = path.stat().st_size
            row["exists"] = True
            if tail_bytes and row["bytes"] > tail_bytes:
                lines, row["sampled"] = _read_window(path, tail_bytes)
            else:
                lines = path.read_text(
                    encoding="utf-8", errors="replace").splitlines()
        except OSError:
            out.append(row)
            continue
        oldest = newest = None
        for line in lines:
            if not line.strip():
                continue
            row["lines"] += 1
            try:
                rec = json.loads(line)
            except ValueError:
                row["unversioned"] += 1                     # no parse, no `v`
                continue
            if not (isinstance(rec, dict) and "v" in rec):
                row["unversioned"] += 1
            ts = _record_ts(rec)
            if ts is None:
                continue
            if ts.tzinfo is None:
                ts = ts.replace(tzinfo=now.tzinfo)
            oldest = ts if oldest is None or ts < oldest else oldest
            newest = ts if newest is None or ts > newest else newest
        row["oldest_ts"] = oldest.isoformat() if oldest else None
        row["newest_ts"] = newest.isoformat() if newest else None
        row["unversioned_share"] = (row["unversioned"] / row["lines"]
                                    if row["lines"] else 0.0)
        if entry.retention_days and oldest is not None:
            row["age_overdue"] = oldest < now - timedelta(
                days=entry.retention_days)
        row["over_cap"] = (entry.max_bytes is not None
                           and row["bytes"] > entry.max_bytes)
        # A self-trimming ledger is never overdue: its writer rewrites it, and the
        # janitor (which acts only on `overdue`) must not quarantine it whole.
        row["overdue"] = ((row["age_overdue"] or row["over_cap"])
                          and not entry.trimmed_by)
        out.append(row)
    return out


def _human(n: float) -> str:
    if n < 1024:
        return f"{n} B"
    for unit in ("KB", "MB", "GB", "TB"):
        n /= 1024
        if n < 1024 or unit == "TB":
            return f"{n:.1f} {unit}"
    return f"{n} B"


def _rotation_gate(settings) -> str | None:
    """Why an overdue ledger can never rotate on this install, or None when the
    janitor's ledgers kind will reach it: `[janitor] enabled = false` parks the
    whole pass and `[janitor.kinds] ledgers = false` skips just this kind -
    both default off, so an unconfigured install grows ledgers forever. Named
    on the doctor row so a disabled gate is visible instead of silent (the
    227 MB overseer_events, 2026-11-07)."""
    try:
        from agentflow_loop import janitor
        cfg = janitor._cfg(settings)
    except Exception:                                                    # noqa: BLE001
        return None
    if not cfg["enabled"]:
        return "never rotates: [janitor] enabled = false"
    if not cfg["kinds"].get("ledgers"):
        return "never rotates: [janitor.kinds] ledgers = false"
    return None


def doctor_checks(settings, *, now=None, tail_bytes=None) -> list[tuple[bool, str]]:
    """The doctor `ledgers:` block - one (healthy, text) row per registry
    entry. Red on the findings the directive names: over 50 MB, lines older
    than the configured retention, over the ledger's own rotation cap, more
    than 10% of lines without `v`. `tail_bytes` bounds the per-file read
    (STATUS_TAIL_BYTES on the pulse path); a sampled row's line count is a
    tail count, marked `+`.
    """
    state_dir = getattr(settings, "state_dir", None)
    if state_dir is None:
        return [(True, "ledgers: no state_dir configured")]
    gate = _rotation_gate(settings)
    out = []
    for row in status(state_dir, now or datetime.now().astimezone(),
                      tail_bytes=tail_bytes):
        if not row["exists"]:
            out.append((True, f"ledgers: {row['name']}: not created yet"))
            continue
        notes, info = [], []
        if row["trimmed_by"] and (row["age_overdue"] or row["over_cap"]):
            # The writer trims it on its next write; a quiet spell is not a fault.
            info.append(f"trim due, done by {row['trimmed_by']} on the next write")
        if row["bytes"] > SIZE_WARN:
            notes.append(f"over {SIZE_WARN // (1024 * 1024)} MB")
        if row["age_overdue"] and not row["trimmed_by"]:
            notes.append(f"lines older than {row['retention_days']}d retention")
        if row["unversioned_share"] > UNVERSIONED_WARN:
            notes.append(f"{row['unversioned_share']:.0%} of lines have no schema v")
        if row["over_cap"] and not row["trimmed_by"]:
            notes.append(f"over the {row['max_bytes'] // (1024 * 1024)} MB "
                         "rotation cap")
        if row["overdue"] and gate:
            notes.append(gate)
        text = (f"ledgers: {row['name']}: "
                f"{row['lines']}{'+' if row['sampled'] else ''} lines, "
                f"{_human(row['bytes'])}, "
                f"{row['unversioned_share']:.0%} unversioned"
                + (f", retention {row['retention_days']}d"
                   if row["retention_days"] else "")
                + "".join(f" ({i})" for i in info))
        out.append((not notes, text + (f" - {'; '.join(notes)}" if notes else "")))
    return out
