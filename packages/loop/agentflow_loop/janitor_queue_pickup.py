"""The `queue_pickup` janitor kind and `agentflow queue-pickup`
(Queue_Pickup_Janitor_Directive WP2): report-first, off by default.

One function, `build`, scans the workspace, runs the detectors in
janitor_queue_pickup_facts and writes
`<state_dir>/janitor/queue_pickup/report.{json,md}` (atomic replace). The
janitor kind and the standalone verb both call it, so the overseer beat can
run the report without depending on the tick the janitor lives in.

The kind runs only when BOTH `[janitor.kinds] queue_pickup = true` and
`[janitor.queue_pickup] enabled = true`. The verb runs whenever it is asked.
Neither approves anything. Only the kind, under `apply = true` on a live
(not dry-run) pass, writes the queue or mails: the one done_if_merged fix
class and capped escalation mail in janitor_queue_pickup_apply (WP3). The
verb is always report-only.

Every seam is read-only: dispatch_gates.explain in quiet mode, git reads for
merge evidence, runs.jsonl for live runs, the linter, the tick log's tail.
"""

from __future__ import annotations

import json
import os
import tempfile
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

from agentflow_loop import janitor_queue_pickup_facts as facts

KIND = "queue_pickup"
_LOG_TAIL_BYTES = 1 << 20


def report_dir(settings) -> Path | None:
    state_dir = getattr(settings, "state_dir", None)
    return Path(state_dir) / "janitor" / KIND if state_dir else None


def _atomic_write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(text)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


# --- default seams: the real, read-only reads --------------------------------------


def _git(repo_root: Path, *args: str) -> tuple[int, str]:
    from directive_queue_mcp import store
    proc = store.git(repo_root, *args)
    return proc.returncode, (proc.stdout or "").strip()


def _is_merged(workspace: Path, row) -> bool | None:
    """The row's Branch exists and is merged into its base with work of its own.

    worktree.merged is the queue's own answer (the one done_if_merged trusts):
    with a Base commit row the branch must carry a commit past it outside
    docs/directives/; without one its tip must be off the base's first-parent
    line. A fresh branch cut from the base, or from a merged feature tip, is
    not flagged; a fast-forwarded legacy branch is missed - this under-reports
    rather than calls live work merged. Local refs only: nothing fetches."""
    from directive_queue_mcp import config as qconfig
    from directive_queue_mcp import store, worktree
    repo_root = workspace / row.repo
    branch = row.branch
    canonical = qconfig.canonical_remote_name(repo_root, row.repo)
    branch_ref = (store.canonical_ref(repo_root, canonical, branch) if canonical else None) \
        or store.resolved_branch_ref(repo_root, branch)
    code, tip = _git(repo_root, "rev-parse", "--verify", "--quiet", f"{branch_ref}^{{commit}}")
    if code != 0 or not tip:
        return None                                      # no branch: normal for Queued
    base = (row.base_branch if row.base_branch not in (None, "", "-")
            else store.default_branch(repo_root))
    return worktree.merged(repo_root, branch, base, getattr(row, "base_commit", None),
                           canonical=canonical)


def _own_dispatch_claim(row) -> bool:
    """The newest '-> In progress' entry is this install's own dispatcher claim
    (`dispatched <agent> on <install> in`) and the row is neither a pipeline
    parent nor a self-claiming assignee - the only In progress rows whose run
    record this install can see (dispatch_txn._own_stale_claim's rule)."""
    from directive_queue_mcp import config as qconfig
    from directive_queue_mcp import queue_block as qb
    from directive_queue_mcp import store
    if (row.assigned_to or "") in qb.SELF_CLAIMING:
        return False
    if getattr(store.read_state(row.path), "pipeline", None):
        return False
    install = qconfig.INSTALL_NAME or "unconfigured"
    for entry in reversed(tuple(row.queue_log or ())):
        entry = str(entry)
        if "→ In progress" in entry or "-> In progress" in entry:
            return "dispatched " in entry and f" on {install} in " in entry
    return False


def _run_alive_fn():
    from directive_queue_mcp import runner
    runs = runner.last_runs()

    def run_alive(row) -> bool:
        rec = runs.get((row.repo.lower(), row.queue_name.lower()))
        return bool(rec) and runner.record_alive(rec)
    return run_alive


def _explain(row) -> list:
    from directive_queue_mcp import dispatch_gates, store
    state = store.read_state(row.path)
    return [(h.gate, h.reason, h.fix_hint)
            for h in dispatch_gates.explain(row, state, quiet=True).holds]


def _lint_ok(row) -> bool | None:
    """The approval linter's verdict, or None when it cannot answer -
    service._lint_error reads a broken linter as "pass", which would label the
    row approvable; the report fails closed instead. Like `queue approve`, the
    dispatch lint fast-forwards the row's local Branch ref (`git fetch .
    origin/<ref>:<ref>`, no network, never forced) - the kind's one git write."""
    from directive_queue_mcp import config as qconfig
    try:
        from agentflow_loop import directive_lint
        result = directive_lint.lint(row.path, workspace_root=qconfig.WORKSPACE_ROOT,
                                     repo=row.repo, dispatch=True)
    except Exception:                                                # noqa: BLE001
        return None
    return bool(result.ok)


def _claude_runner(agent: str) -> bool | None:
    """runner.resolve_cli's own answer: the configured claude CLI name
    (config.claude_cli) found on this process's PATH. False only on the
    runner's own not-found refusal; anything else is unknown."""
    from directive_queue_mcp import queue_block as qb
    from directive_queue_mcp import runner
    if agent in qb.SELF_CLAIMING:
        return True                              # it claims its own work
    if agent not in runner.CLAUDE_AGENTS:
        return None
    try:
        runner.resolve_cli(agent)
    except runner.RunnerError:
        return False
    except Exception:                                                # noqa: BLE001
        return None
    return True


def _last_refusal_fn(settings):
    path = getattr(settings, "log_file", None)
    if path is None and getattr(settings, "state_dir", None) is not None:
        path = Path(settings.state_dir) / "agentflow.log"
    lines: list[str] = []
    if path is not None:
        try:
            lines = Path(path).read_bytes()[-_LOG_TAIL_BYTES:].decode(
                "utf-8", errors="replace").splitlines()
        except OSError:
            lines = []

    def last_refusal(row) -> str | None:
        for line in reversed(lines):
            low = line.lower()
            if row.queue_name in line and ("held" in low or "refus" in low):
                return line.strip()[:240]
        return None
    return last_refusal


def default_seams(settings) -> SimpleNamespace:
    from directive_queue_mcp import scanner
    workspace = Path(getattr(settings, "workspace", "") or ".")
    linked: dict[str, bool] = {}

    def linked_worktree(row) -> bool:
        if row.repo not in linked:
            linked[row.repo] = (workspace / row.repo / ".git").is_file()
        return linked[row.repo]

    def row_text(row) -> str:
        return Path(row.path).read_text(encoding="utf-8", errors="replace")

    return SimpleNamespace(
        scan=lambda: scanner.scan_workspace(workspace),
        explain=_explain, is_merged=lambda row: _is_merged(workspace, row),
        own_dispatch_claim=_own_dispatch_claim, run_alive=_run_alive_fn(),
        lint_ok=_lint_ok, claude_runner=_claude_runner,
        linked_worktree=linked_worktree, row_text=row_text,
        last_refusal=_last_refusal_fn(settings))


# --- the one function both entry points call ---------------------------------------


def _memoized(seams):
    """One answer per row per pass for the costly seams: D5 and next_approval
    both lint a Queued row, and lint/explain read git and config."""
    cached = SimpleNamespace(**vars(seams))
    for name in ("lint_ok", "explain", "row_text"):
        fn = getattr(seams, name, None)
        if fn is None:
            continue
        memo: dict = {}

        def wrapped(row, _fn=fn, _memo=memo):
            key = (row.repo, row.queue_name)
            if key not in _memo:
                _memo[key] = _fn(row)
            return _memo[key]
        setattr(cached, name, wrapped)
    return cached



def build(settings, now: datetime | None = None, seams=None, *, write: bool = True,
          act=None) -> dict:
    """Scan, detect, and (write=True) persist report.{json,md}. Never raises on a
    seam failure: an unreadable answer is reported as unknown, never fixed.
    `act(report, now)`, given only by a live janitor pass under apply = true,
    runs WP3's fix class and escalations before the report is written, and
    its outcomes land in the report's `actions`."""
    now = now or datetime.now()
    if now.tzinfo is not None:
        # `agentflow janitor` hands kinds an aware UTC clock; queue-log stamps
        # are naive local time, so compare in naive local time.
        now = now.astimezone().replace(tzinfo=None)
    cfg = facts.Config.from_settings(settings)
    seams = _memoized(seams or default_seams(settings))
    rows = seams.scan() or []
    found = facts.detect(rows, now, cfg, seams)
    flagged = {(f.repo, f.file) for f in found
               if f.detector in ("merged_still_open", "status_log_disagree",
                                 "unparseable", "not_ours")}
    report = {"kind": KIND, "generated_at": now.isoformat(timespec="seconds"),
              "rows_scanned": len(rows), "counts": facts.counts(found),
              "findings": [f.as_dict() for f in found],
              "next_approval": facts.next_approval(rows, now, cfg, seams, flagged),
              "apply": "on" if act is not None else "off", "actions": []}
    if act is not None:
        try:
            report["actions"] = act(report, now)
        except Exception as exc:                                         # noqa: BLE001
            report["actions"] = [{"action": f"apply failed: {type(exc).__name__}: {exc}"}]
    root = report_dir(settings)
    if write and root is not None:
        try:
            _atomic_write(root / "report.json",
                          json.dumps(report, indent=1, default=str) + "\n")
            _atomic_write(root / "report.md", facts.render_md(report))
            report["path"] = str(root / "report.md")
        except OSError as exc:              # e.g. report.md held open on Windows
            report["write_error"] = str(exc)
    return report


def summary_line(report: dict) -> str:
    c = report.get("counts") or {}
    return ("queue-pickup: " + ", ".join(f"{c.get(d, 0)} {d}" for d in facts.DETECTORS)
            + f" (of {report.get('rows_scanned', 0)} rows)")


def queue_pickup_kind(settings, now, seams, out, ctx) -> None:
    """The janitor kind: build the report when [janitor.queue_pickup] enabled.
    Off is silent - the pass's own skipped list already names a kind whose
    [janitor.kinds] switch is off, and this second switch keeps a pass that
    turns every kind on from scanning the workspace unasked."""
    cfg = facts.Config.from_settings(settings)
    if not cfg.enabled:
        return
    pickup = getattr(seams, "queue_pickup", None) if seams is not None else None
    live = bool(ctx.get("log", True)) and not ctx.get("dry_run", True)
    act = None
    if cfg.apply and live:
        from agentflow_loop import janitor_queue_pickup_apply as apply_mod
        act_seams = getattr(seams, "queue_pickup_act", None) if seams is not None else None
        act_seams = act_seams or apply_mod.default_seams(
            settings, send_mail=getattr(seams, "send_mail", None))

        def act(report, when):
            return apply_mod.act(settings, report, when, act_seams, cfg)
    report = build(settings, now, pickup, write=bool(ctx.get("log", True)), act=act)
    line = summary_line(report)
    done = sum(1 for a in report.get("actions") or [] if a.get("action") == "done")
    mailed = sum(1 for a in report.get("actions") or []
                 if "escalated" == str(a.get("action", "")).rsplit("; ", 1)[-1])
    if act is not None:
        line += f"; apply: {done} closed Done, {mailed} escalated"
    out["reported"].append(line)


# --- WP6 surfaces: read the saved report only, never walk the queue ---------------


def load_report(settings) -> dict | None:
    root = report_dir(settings)
    if root is None:
        return None
    try:
        data = json.loads((root / "report.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _report_age_hours(report: dict, now: datetime) -> float | None:
    try:
        at = datetime.fromisoformat(str(report.get("generated_at")))
    except (TypeError, ValueError):
        return None
    if at.tzinfo is not None:
        at = at.astimezone().replace(tzinfo=None)
    return max(0.0, (now - at).total_seconds() / 3600.0)


def _age_text(hours: float | None) -> str:
    if hours is None:
        return "age unknown"
    return f"{hours * 60:.0f}m old" if hours < 1 else f"{hours:.0f}h old"


def pickup_line(report: dict | None, now: datetime | None = None) -> str | None:
    """The beat_report `pickup:` line, or None when no report exists yet."""
    if not report:
        return None
    now = now or datetime.now()
    c = report.get("counts") or {}
    held = [f for f in report.get("findings") or [] if f.get("detector") == "approved_held"]
    oldest = max((float((f.get("data") or {}).get("age_days") or 0) for f in held),
                 default=0.0)
    parts = [f"{c.get('approved_held', 0)} approved held"
             + (f" (oldest {oldest:.0f}d)" if held else ""),
             f"{c.get('queued_waiting', 0)} queued waiting",
             f"{c.get('merged_still_open', 0)} merged-still-open",
             f"{c.get('in_progress_orphan', 0)} orphan in-progress"]
    na = report.get("next_approval") or {}
    nxt = (f"{na['repo']}:{na['file']}" if na.get("file") else "none")
    return (f"pickup: {', '.join(parts)}; next: {nxt} "
            f"(report {_age_text(_report_age_hours(report, now))})")


def doctor_line(settings, now: datetime | None = None) -> tuple[bool, str]:
    """The `pickup:` doctor row from the saved report. No report is ok (the
    kind is off by default); a stale report or any approved-held row warns."""
    now = now or datetime.now()
    report = load_report(settings)
    if report is None:
        return True, "pickup: no report yet (run `agentflow queue-pickup`)"
    cfg = facts.Config.from_settings(settings)
    age = _report_age_hours(report, now)
    held = (report.get("counts") or {}).get("approved_held", 0)
    line = pickup_line(report, now) or "pickup: report unreadable"
    # Stale only means something while the kind refreshes the report; a
    # one-off manual run with the kind off must not warn forever.
    if cfg.enabled and (age is None or age > cfg.report_stale_hours):
        return False, f"{line} - stale, rerun `agentflow queue-pickup`"
    return (held == 0), line
