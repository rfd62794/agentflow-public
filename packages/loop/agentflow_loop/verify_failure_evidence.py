"""The failure evidence a verify run keeps, and the env-suspect second look.

The 2026-10-10 PR #679 incident: a memory-starved full-tier verify reported
NOT safe with 247 failed + 85 errors, and the record kept only 20 names (all
from the alphabetically first file, green on main) and no log - nobody could
tell the env flake from a real regression, and the run could not be settled.

- cap/tail_of/write_log bound what a run leaves behind: up to 500 failure ids
  plus the true total, the output's last 60 lines, and a per-head .log under
  <state_dir>/verify/<repo>/ (its last 400 lines when longer). A log failure
  never changes the verdict - write_log returns "".
- is_env_suspect marks a run whose failure shape smells like the machine, not
  the code (>=10% of the fails are errors, or >5% of everything collected
  failed). env_suspect_rerun gives exactly that run one serial second look:
  just the failed ids (their unique file paths past 300 ids, under the
  Windows command-line limit), never the whole suite, and never twice.
  settle() folds the re-run into the verdict: a run that stays red reports
  `env-suspect, reran N: M still fail` first in the reasons; a cleared one
  goes back to safe and the note lives in the log instead.
"""

from __future__ import annotations

from pathlib import Path

from agentflow_loop import secret_redact
from agentflow_loop.verify_recipe import counts_of, failures_of


def cap(failures, limit=500) -> tuple[list[str], int]:
    """The first `limit` failure ids and the true total, so a record keeps a
    bounded list without pretending it was the whole list."""
    return list(failures)[:limit], len(failures)


def tail_of(out, n=60) -> list[str]:
    """The suite output's last `n` lines, with secret-shaped content redacted."""
    return secret_redact.redact_lines((out or "").splitlines())[-n:]


def write_log(state_dir, repo, head, out) -> str:
    """The suite output (its last 400 lines when longer) as
    <state_dir>/verify/<repo>/<head>.log; the path, or "" on any failure - a
    missing log never changes a verdict. With no state_dir given, this
    install's configured one resolves the same way _record's does; where none
    resolves (a bare clone) there is no log, same as there is no record."""
    if state_dir is None:
        try:
            from agentflow_loop import evidence
            state_dir = evidence.default_state_dir()
        except Exception:                                    # noqa: BLE001
            state_dir = None
    if state_dir is None or not head:
        return ""
    try:
        path = Path(state_dir) / "verify" / str(repo) / f"{head}.log"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("\n".join(tail_of(out, 400)) + "\n", encoding="utf-8")
        return str(path)
    except OSError:
        return ""


def is_env_suspect(counts) -> bool:
    """True when a suite's failure shape smells like the machine: fails =
    failed + error; suspect when at least 10% of the fails are errors
    (collection/import trouble) or more than 5% of everything collected
    failed."""
    fails = int(counts.get("failed", 0)) + int(counts.get("error", 0))
    collected = fails + int(counts.get("passed", 0)) + int(counts.get("skipped", 0))
    return fails > 0 and (int(counts.get("error", 0)) >= 0.10 * fails
                          or fails > 0.05 * collected)


def settle(first_counts, first_failures, rerun_counts, rerun_failures):
    """The verdict's numbers after the one re-run: the failures are the
    re-run's, `passed` regains the ids that went green (first_fails -
    rerun_fails), `failed`/`error` come from the re-run, and the note is
    exactly `env-suspect, reran N: M still fail` (N = ids re-run, M = ids
    still failing)."""
    first_fails = int(first_counts.get("failed", 0)) + int(first_counts.get("error", 0))
    rerun_fails = int(rerun_counts.get("failed", 0)) + int(rerun_counts.get("error", 0))
    counts = dict(first_counts)
    counts.update(passed=int(first_counts.get("passed", 0)) + (first_fails - rerun_fails),
                  failed=int(rerun_counts.get("failed", 0)),
                  error=int(rerun_counts.get("error", 0)))
    note = f"env-suspect, reran {len(first_failures)}: {len(rerun_failures)} still fail"
    return counts, list(rerun_failures), note


def env_suspect_rerun(run, suite, rep, cwd, timeout) -> str:
    """The one allowed re-run of an env-suspect default suite: `suite` plus
    rep's failed ids, quoted (their unique test-file paths when more than 300
    ids would overflow the Windows command line), serially - the caller's
    `suite` is DEFAULT_SUITE, which carries no `-n`. rep.counts/rep.failures
    settle on the re-run (the first run's numbers stay when its summary will
    not parse, noted as `env-suspect, rerun unreadable`); the note goes first
    in rep.reasons while failures remain. The returned text (note + re-run
    output) is for the caller to append to the logged output either way."""
    ids = list(rep.failures)
    if not ids:
        return ""
    if len(ids) > 300:                       # the Windows command-line limit
        ids = sorted({i.split("::", 1)[0] for i in ids})
    _code, out = run(suite + " " + " ".join(f'"{i}"' for i in ids), cwd, timeout)
    counts = counts_of(out)
    if counts:
        rep.counts, rep.failures, note = settle(rep.counts, rep.failures, counts,
                                                failures_of(out))
    else:
        note = "env-suspect, rerun unreadable"
    if rep.failures:
        rep.reasons.insert(0, note)
    return f"\n{note}\n{out}"


def keep(rep, state_dir, repo, out) -> None:
    """Fill the report's failure evidence from the final suite output (a
    re-run's note and output already appended): the last 60 lines, the
    uncapped failure-id total, and the written .log's path."""
    rep.tail = tail_of(out)
    rep.failures_total = len(rep.failures)
    rep.log = write_log(state_dir, repo, rep.head, out)


def evidence_fields(rep) -> dict:
    """The suite-dict keys verify._record adds to an Evidence record: the
    capped failure list, the true total, the output tail and the .log path -
    additive, so records written before these existed (or whose suite never
    ran) still parse."""
    ids, total = cap(getattr(rep, "failures", []) or [])
    smell = str(getattr(rep, "smell", "") or "none")
    return {"failures": ids, "failures_total": total,
            "tail": secret_redact.redact_lines(getattr(rep, "tail", []) or []),
            "log": getattr(rep, "log", "") or "",
            "smell": smell,
            **({"timed_out": True, "timeout_s": getattr(rep, "timeout_s", None),
                "progress_pct": getattr(rep, "progress_pct", None),
                # additive (P2): which early stop an inconclusive run names
                # and the projection it recorded
                "kill_reason": getattr(rep, "kill_reason", "") or "",
                "projected_total_s": getattr(rep, "projected_total_s", None)}
               if getattr(rep, "timed_out", False) else {}),
            **({"resource_kill": True,
                "resource_kill_reason":
                    getattr(rep, "resource_kill_reason", "") or ""}
               if getattr(rep, "resource_kill", False) else {}),
            **({"verify_error": rep.verify_error}
               if getattr(rep, "verify_error", "") else {})}
