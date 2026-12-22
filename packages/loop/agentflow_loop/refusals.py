"""The refused-call ledger and the Blocked-note evidence.

A dispatch log can only say THAT a tool call was rejected; the session store
says WHICH one, but nothing durable recorded it — 77 of 171 refusal-dead rows
could not be diagnosed past "a call was refused". This module writes one jsonl
row per refused call beside runs.jsonl, appends a `postmortem:` line to
refusal-terminal dispatch logs (runner owns the line shape so the terminal
anchor still reads as a refusal), and puts the refused call in front of the
classified-death note. It never raises: a missing registry, absent sessions.db
or an unwritable ledger all read as zero rows — the ledger is evidence, never a
reason to fail a dead run's handling.
"""

from __future__ import annotations

import json
import logging
import re
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

log = logging.getLogger(__name__)

LEDGER = "refused_calls.jsonl"
_SAFE_CAP = 120
_URL_CRED_RE = re.compile(r"(://)[^/\s:@]+:[^@\s/]+@")
_BEARER_RE = re.compile(r"(?i)(\bbearer)\s+[^\s'\"]+")
_TOKEN_RE = re.compile(r"(?:ghp_|gho_|github_pat_|sk-|AIza)[A-Za-z0-9_-]+")
_ASSIGN_RE = re.compile(
    r"(?i)\b([a-z0-9_-]*?(?:password|passwd|token|secret|key))\s*=\s*[^\s'\"&;]+")


def _mask(text):
    """Every token-like shape in `text` masked to [redacted] — no cap. The
    grant draft needs the whole path/prefix, not a 120-char display cut."""
    if text is None:
        return None
    out = str(text)
    out = _URL_CRED_RE.sub(r"\1[redacted]@", out)
    out = _BEARER_RE.sub(r"\1 [redacted]", out)
    out = _TOKEN_RE.sub("[redacted]", out)
    out = _ASSIGN_RE.sub(r"\1=[redacted]", out)
    return out


def _safe(text):
    """A refused call's text made safe to store. A refused
    `curl -H "Authorization: Bearer ..."` or `export KEY=...` must never land
    verbatim in the ledger, the post-mortem line or the Blocked note: every
    token-like shape is masked to [redacted] FIRST (so a cut can't leave half
    a secret), then the whole string is capped at _SAFE_CAP chars. None stays
    None."""
    masked = _mask(text)
    return masked[:_SAFE_CAP] if masked is not None else None


def ledger_path(dispatch_logs=None) -> Path:
    """<dispatch-logs dir>/refused_calls.jsonl beside runs.jsonl and
    death_events.jsonl; the dir defaults to
    directive_queue_mcp.config.DISPATCH_LOG_DIR."""
    if dispatch_logs is None:
        try:
            from directive_queue_mcp import config as queue_config
            dispatch_logs = queue_config.DISPATCH_LOG_DIR
        except Exception:
            dispatch_logs = "."
    return Path(dispatch_logs) / LEDGER


def _sessions_and_record(repo: str, file: str):
    """(RunRecord | None, [session ids]) — the record's own session plus every
    session the worktree bound (a resumed run writes one the record may not
    name). Never raises."""
    try:
        from devin_cli_mcp import registry, runs
    except Exception:
        return None, []
    try:
        record = runs.for_directive(repo, file)
    except Exception:
        return None, []
    if record is None:
        return None, []
    ids = [record.session_id] if record.session_id else []
    try:
        for session in registry.sessions_for(Path(record.worktree)):
            if session.id not in ids:
                ids.append(session.id)
    except Exception:
        pass
    return record, ids


def _failures(record, ids):
    """[(session_id, ToolFailure)] across every session of the run."""
    out = []
    if not ids:
        return out
    try:
        from devin_cli_mcp import registry
    except Exception:
        return out
    for session_id in ids:
        try:
            failures = registry.refusals(session_id)
        except Exception:
            failures = []
        for failure in failures:
            out.append((session_id, failure))
    return out


def _calls_for(repo: str, file: str):
    """(RunRecord | None, [(masked-call, described)]) — the refused calls the
    store names for this directive's newest run; the run record's
    refused_command as a last-resort call when sessions say nothing. The call
    dict's command/target are _mask()'d (no cap — a grant needs the whole
    path/prefix), so a draft from one can never carry a secret into the ledger."""
    record, ids = _sessions_and_record(repo, file)
    pairs = [
        ({"command": _mask(f.command), "target": _mask(f.target)},
         _safe(f.describe()))
        for _sid, f in _failures(record, ids)
    ]
    if not pairs and record is not None and getattr(record, "refused_command", None):
        pairs.append(({"command": _mask(record.refused_command), "target": None},
                      _safe(record.refused_command)))
    return record, pairs


def _described_for(repo: str, file: str) -> list[str]:
    """_safe(describe()) per refused call the store names for this
    directive's newest run; the run record's refused_command when sessions
    say nothing; []."""
    _record_obj, pairs = _calls_for(repo, file)
    return [described for _call, described in pairs]


def _suggest():
    """directive_queue_mcp.suggest, or None on an install without part 2 —
    the ledger then keeps part-1 behaviour (suggested_grant stays None)."""
    try:
        from directive_queue_mcp import suggest
        return suggest
    except Exception:
        return None


def _grant_for(call, record) -> str | None:
    """suggested_grant for a row: the vetted draft or the NOT_GRANTABLE text."""
    suggest = _suggest()
    if suggest is None:
        return None
    try:
        worktree = getattr(record, "worktree", None) if record is not None else None
        return suggest.suggest_grant(call, worktree=worktree)
    except Exception:
        return None


def _grant_draft(call, record) -> str | None:
    """The grantable draft for the Blocked-note bullet, or None: the
    NOT_GRANTABLE text is a finding, not a bullet to paste."""
    suggest = _suggest()
    if suggest is None:
        return None
    grant = _grant_for(call, record)
    if not grant or grant == suggest.NOT_GRANTABLE:
        return None
    return grant


def _seen_keys(lines: list[str]) -> set:
    seen = set()
    for line in lines:
        try:
            row = json.loads(line)
        except ValueError:
            continue
        seen.add((str(row.get("repo")), str(row.get("directive")),
                  str(row.get("session_id")), row.get("call_index")))
    return seen


def _has_rows_for(seen: set, repo: str, file: str) -> bool:
    """True when the ledger already names this directive: a blind-spot row
    must never be appended beside real evidence for the same run."""
    return any(k[0] == str(repo) and k[1] == str(file) for k in seen)


def _failure_rows(base: dict, pairs, record_obj, source: str):
    """(rows, described) — one ledger row per (session_id, ToolFailure) pair;
    call_index is per-session, the same key space record() and record_spawn()
    dedupe on."""
    rows = []
    described = []
    per_session: dict[str, int] = {}
    for session_id, failure in pairs:
        index = per_session.get(session_id, 0)
        per_session[session_id] = index + 1
        safe_described = _safe(failure.describe())
        described.append(safe_described)
        call = {"command": _mask(failure.command), "target": _mask(failure.target)}
        rows.append({**base, "session_id": session_id, "call_index": index,
                     "tool": failure.tool, "command": _safe(failure.command),
                     "target": _safe(failure.target), "reason": _safe(failure.reason),
                     "described": safe_described, "source": source,
                     "suggested_grant": _grant_for(call, record_obj)})
    return rows, described


def _terminal(log_path) -> bool:
    """runner.refusal_terminal(log_path); False when the queue package or the
    log is unreachable."""
    try:
        from directive_queue_mcp import runner
        return runner.refusal_terminal(log_path)
    except Exception:
        return False


def _unavailable_row(base: dict) -> dict:
    """The ledger's blind spot made visible: a refusal-terminal death whose
    calls nothing could recover still gets exactly one row."""
    return {**base, "session_id": None, "call_index": 0,
            "tool": None, "command": None, "target": None,
            "reason": None,
            "described": "a tool call (arguments not captured)",
            "source": "unavailable"}


def _append(ledger: Path, rows: list, seen: set) -> int:
    """Append the rows `seen` does not already hold; the count written."""
    added = 0
    lines = []
    for row in rows:
        key = (str(row["repo"]), str(row["directive"]),
               str(row["session_id"]), row["call_index"])
        if key in seen:
            continue
        seen.add(key)
        lines.append(json.dumps(row, ensure_ascii=False))
        added += 1
    if lines:
        try:
            ledger.parent.mkdir(parents=True, exist_ok=True)
            with ledger.open("a", encoding="utf-8") as fh:
                for line in lines:
                    fh.write(line + "\n")
        except OSError:
            log.debug("refusal-ledger write failed: %s", ledger, exc_info=True)
            added = 0
    return added


def _postmortem(log_path, described, terminal: bool) -> None:
    """The dispatch-log post-mortem line, only on a refusal-terminal log."""
    if not terminal:
        return
    try:
        from directive_queue_mcp import runner
        runner.append_postmortem(log_path, described)
    except Exception:
        pass


def record(repo: str, file: str, log_path, *, path=None) -> int:
    """Append one row per refused call of this directive's newest run
    (idempotent) and append the dispatch-log post-mortem line. Returns how many
    rows were appended. NEVER raises: every import, read or write failure is
    swallowed."""
    try:
        return _record(repo, file, log_path, path=path)
    except Exception:
        log.debug("refusal-ledger record swallowed an error", exc_info=True)
        return 0


def _record(repo: str, file: str, log_path, *, path=None) -> int:
    ledger = Path(path) if path is not None else ledger_path()
    try:
        seen = _seen_keys(ledger.read_text(encoding="utf-8").splitlines())
    except OSError:
        seen = set()

    now = datetime.now().isoformat(timespec="seconds")
    base = {"at": now, "repo": repo, "directive": file, "suggested_grant": None}
    described = []

    record_obj, ids = _sessions_and_record(repo, file)
    if getattr(record_obj, "agent_id", None):
        base["agent_id"] = record_obj.agent_id
    rows, described = _failure_rows(base, _failures(record_obj, ids),
                                    record_obj, "sessions.db")

    if not rows and record_obj is not None and getattr(record_obj, "refused_command", None):
        safe_described = _safe(record_obj.refused_command)
        described.append(safe_described)
        call = {"command": _mask(record_obj.refused_command), "target": None}
        rows.append({**base, "session_id": record_obj.session_id, "call_index": 0,
                     "tool": None, "command": safe_described,
                     "target": None, "reason": None,
                     "described": safe_described, "source": "run_record",
                     "suggested_grant": _grant_for(call, record_obj)})

    terminal = _terminal(log_path)
    if not rows and terminal and not _has_rows_for(seen, repo, file):
        rows.append(_unavailable_row(base))

    added = _append(ledger, rows, seen)
    _postmortem(log_path, described, terminal)
    return added


def _sessions_for_spawn(worktree, before_sessions) -> list:
    """Fresh session ids this launch created: sessions bound to `worktree`
    minus the pre-launch snapshot — supervise_launched's binding rule, reused
    for a run that died before it could be adopted. A None snapshot means the
    pre-launch read failed, so no session is knowably fresh: []. Never raises."""
    if before_sessions is None:
        return []
    try:
        from devin_cli_mcp import registry
    except Exception:
        return []
    try:
        return [s.id for s in registry.sessions_for(Path(worktree))
                if s.id not in before_sessions]
    except Exception:
        return []


def record_spawn(repo: str, file: str, log_path, worktree, before_sessions,
                 *, agent_id: str | None = None, path=None) -> str | None:
    """The spawn-death half of record(): a run refused inside the spawn check
    never got a RunRecord — supervise_launched runs only after the check
    passes — so record() can only write the blind-spot row. The launch's own
    session diff (worktree sessions minus the pre-launch snapshot) names the
    session instead. Disposable_Run, 2026-10-18: the refusal reached
    sessions.db but no path ever looked, and the ledger stayed blind.

    Writes the same rows as record() with source "spawn" and returns the last
    refused tool's name — the call that ended the run — for the queue's death
    note, or None when nothing was recovered or the log is not
    refusal-terminal. NEVER raises."""
    try:
        return _record_spawn(repo, file, log_path, worktree, before_sessions,
                             agent_id=agent_id, path=path)
    except Exception:
        log.debug("refusal-ledger spawn capture swallowed an error", exc_info=True)
        return None


def _record_spawn(repo, file, log_path, worktree, before_sessions, *,
                  agent_id=None, path=None) -> str | None:
    ledger = Path(path) if path is not None else ledger_path()
    try:
        seen = _seen_keys(ledger.read_text(encoding="utf-8").splitlines())
    except OSError:
        seen = set()

    now = datetime.now().isoformat(timespec="seconds")
    base = {"at": now, "repo": repo, "directive": file, "suggested_grant": None,
            "agent_id": agent_id}

    # sessions_for is freshest-first; reversed so pairs ends on the freshest
    # session's failures - its last refusal is the call that ended the run.
    ids = list(reversed(_sessions_for_spawn(worktree, before_sessions)))
    pairs = _failures(None, ids)
    # The grant hint needs the run's worktree, which a spawn-dead run has even
    # though it has no RunRecord.
    rows, described = _failure_rows(
        base, pairs, SimpleNamespace(worktree=str(worktree)), "spawn")

    terminal = _terminal(log_path)
    if not rows and terminal and not _has_rows_for(seen, repo, file):
        rows.append(_unavailable_row(base))

    _append(ledger, rows, seen)
    _postmortem(log_path, described, terminal)

    if not terminal:
        return None
    for _sid, failure in reversed(pairs):
        if failure.tool:
            return failure.tool
    return None


def evidence_note(repo: str, file: str, note: str, *, cap: int = 300) -> str:
    """`note` with the refused-call evidence in front:
    'refused: <first described> (+N more); <note>', clipped to `cap`. Falls
    back to `note[:cap]` when the store names no refusal. A vetted grant draft
    rides the tail as '; ## Sandbox needs: - <draft>' when the whole note still
    fits `cap` — the draft is dropped first, never the refused call's own
    name."""
    try:
        record, pairs = _calls_for(repo, file)
    except Exception:
        record, pairs = None, []
    if not pairs:
        return note[:cap]
    described = [described for _call, described in pairs]
    first = described[0]
    more = f" (+{len(described) - 1} more)" if len(described) > 1 else ""
    text = f"refused: {first}{more}; {note}"
    draft = _grant_draft(pairs[0][0], record)
    if draft is not None:
        bullet = f"; ## Sandbox needs: - {draft}"
        if len(text) + len(bullet) <= cap:
            return text + bullet
    return text[:cap]
