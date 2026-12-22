"""Eval daily schedule: one capped provider sweep per day, off-peak.

docs/superpowers/specs/2026-10-04-eval-matrix.md rollout item 5 and the
Eval_Daily_Schedule directive. One sweep a day keeps the matrix fresh (the
last hand-run trial was 2026-09-29) without a human starting it, and
without competing with real directives for free quota or RAM - every guard
is eval_sweep's own: the sweep share of the provider's remaining daily
budget (retuned by [evals.daily] max_provider_fraction), the live
usage.jsonl re-check, the first 402/429 provider stop, the grader-sanity
abort, gaming mode, the 2.0 GB free-RAM floor.

- **Disabled by default.** due() says no unless [evals.daily] enabled is
  true; a scheduler that fires anyway spends nothing.
- **One provider per day, in rotation.** daily_plan picks the provider
  after the last run's in [free] providers - a quota wall on one lane
  rotates past it instead of starving the others. At most one provider's
  trials run per day.
- **Append-only ledger.** One summary line per firing day in
  <state_dir>/evals/daily.jsonl (created at runtime); the line is also the
  due/rotation memory - a transient skip (RAM, gaming) is recorded but does
  not consume the day, the way specialists.scheduled leaves a skipped job
  due. A budget skip does consume it: the share does not refill today.
- **Weekly matrix refresh.** When the newest daily line carrying
  "matrix": true is over MATRIX_EVERY_DAYS old (or none exists), the run
  rewrites docs/state/Eval_Matrix.md through the same
  build/render/HEAD_MARK path `agentflow eval matrix --write` uses - never
  over a hand-edited file.

Registering the schedule is a controller step (a [specialists.jobs] entry
running `uv run agentflow eval daily`, like transcript-review's) - nothing
here enables or registers itself.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

from agentflow_loop import eval_run, eval_sweep

#: The ledger: <state_dir>/evals/daily.jsonl, append-only, one summary line
#: per day the schedule fired (created at runtime).
DAILY_FILE = "daily.jsonl"

#: The off-peak default when [evals.daily] omits start_hour.
DEFAULT_START_HOUR = 2

#: "Refreshes Eval_Matrix.md weekly" - the interval between refreshes.
MATRIX_EVERY_DAYS = 7

#: [evals.daily] max_provider_fraction's default: the spec's sweep share.
DEFAULT_PROVIDER_FRACTION = eval_sweep.SWEEP_SHARE

#: Skip notes that mean "do not consume the day - retry later": a RAM or
#: gaming skip lifts on its own; a spent budget does not.
_TRANSIENT_MARKS = ("RAM", "gaming")


def daily_cfg(settings) -> dict:
    """The [evals.daily] table; absent or malformed = the disabled defaults."""
    evals = getattr(settings, "evals", None) or {}
    cfg = evals.get("daily") if isinstance(evals, dict) else None
    return dict(cfg) if isinstance(cfg, dict) else {}


def _aware(dt: datetime) -> datetime:
    return dt.astimezone() if dt.tzinfo is None else dt


def _start_hour(cfg: dict) -> int:
    try:
        hour = int(cfg.get("start_hour", DEFAULT_START_HOUR))
    except (TypeError, ValueError):
        return DEFAULT_START_HOUR
    return hour if 0 <= hour <= 23 else DEFAULT_START_HOUR


def _fraction(cfg: dict) -> float:
    """max_provider_fraction: the share of the provider's remaining daily
    budget the run may spend, clamped to (0, 1]; a bad value falls back to
    the spec's 0.20."""
    try:
        value = float(cfg.get("max_provider_fraction", DEFAULT_PROVIDER_FRACTION))
    except (TypeError, ValueError):
        return DEFAULT_PROVIDER_FRACTION
    return value if 0 < value <= 1.0 else DEFAULT_PROVIDER_FRACTION


def due(now: datetime, last_run, settings) -> bool:
    """Is today's sweep due? Only when [evals.daily] enabled is true, `now`
    is at/after start_hour, and no consuming run is recorded today
    (`last_run` None or dated before today). Disabled is the default - an
    install that never opted in always answers no."""
    cfg = daily_cfg(settings)
    if not cfg.get("enabled"):
        return False
    now = _aware(now)
    if now.hour < _start_hour(cfg):
        return False
    if last_run is None:
        return True
    return _aware(last_run).date() < now.date()


# ---- the ledger ---------------------------------------------------------------

def daily_path(settings) -> Path:
    return Path(settings.state_dir) / "evals" / DAILY_FILE


def load_daily(path) -> list:
    """The ledger's dict records (eval_run's tolerant reader: a missing
    file is [], a corrupt one raises)."""
    return [r for r in eval_run.read_ledger(path) if isinstance(r, dict)]


def _ts(value) -> datetime | None:
    try:
        return datetime.fromisoformat(str(value))
    except (TypeError, ValueError):
        return None


def last_run(records) -> datetime | None:
    """The newest record's timestamp - None when the ledger has none."""
    for rec in reversed(list(records or [])):
        ts = _ts(rec.get("ts"))
        if ts is not None:
            return ts
    return None


def last_provider(records) -> str | None:
    """The provider the newest record named (ran or skipped) - the
    rotation's anchor: a skipped lane rotates past instead of being hit
    again tomorrow."""
    for rec in reversed(list(records or [])):
        provider = str(rec.get("provider") or "").strip()
        if provider:
            return provider
    return None


def _append(path: Path, rec: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(rec) + "\n")


# ---- the plan -------------------------------------------------------------------

def providers_for(settings) -> list[str]:
    free = getattr(settings, "free", None) or {}
    return eval_sweep.provider_names(free.get("providers") or [])


def daily_plan(providers, tasks, settings, usage, *, last=None,
               share: float = DEFAULT_PROVIDER_FRACTION):
    """(provider, cells): walk the rotation starting after `last` and take
    the first provider whose plan has a planned cell - at most one provider
    runs per day. A provider whose budget, model or gaming guard skips
    everything hands the next its turn; if none can spend today the FIRST
    candidate's (all-skipped) plan returns so the day records why."""
    providers = [str(p) for p in providers or [] if str(p).strip()]
    if not providers:
        return None, []
    start = providers.index(last) + 1 if last in providers else 0
    order = providers[start:] + providers[:start]
    fallback = None
    for provider in order:
        cells = eval_sweep.plan_sweep([provider], tasks, settings, usage, share=share)
        if fallback is None:
            fallback = (provider, cells)
        if any(c.status == "planned" for c in cells):
            return provider, cells
    return fallback


# ---- the weekly report ----------------------------------------------------------

def matrix_due(now: datetime, records, every_days: int = MATRIX_EVERY_DAYS) -> bool:
    """The weekly refresh: due when the newest ledger line that refreshed
    the matrix is over `every_days` old - or none ever did (the first run
    seeds the file)."""
    latest = None
    for rec in records or []:
        if not rec.get("matrix"):
            continue
        ts = _ts(rec.get("ts"))
        if ts is not None and (latest is None or ts > latest):
            latest = ts
    if latest is None:
        return True
    return _aware(now) - _aware(latest) >= timedelta(days=every_days)


def _default_matrix_refresh(settings, target=None, say=print) -> bool:
    """The weekly rewrite: the same build/render/write `agentflow eval
    matrix --write` does, HEAD_MARK overwrite guard included - a file this
    command never wrote is refused."""
    from agentflow_loop import eval_matrix
    from agentflow_loop.cli_commands import eval_matrix_cmd
    from agentflow_loop.config import REPO_ROOT
    args = SimpleNamespace(file=None, outcomes=None)
    evals_rows, outcome_rows, ramp = eval_matrix_cmd._load_inputs(args)
    text = eval_matrix.render_markdown(
        eval_matrix.build_matrix(evals_rows, outcome_rows, ramp))
    target = (Path(target) if target is not None
              else Path(REPO_ROOT) / eval_matrix_cmd.DEFAULT_WRITE)
    return eval_matrix_cmd._write(text, target, say=say) == 0


# ---- the run ---------------------------------------------------------------------

def _statuses(cells) -> dict:
    out: dict[str, int] = {}
    for c in cells:
        out[c.status] = out.get(c.status, 0) + 1
    return out


def _transient(cells) -> bool:
    """A skip day that must not consume the day: every cell skipped and a
    RAM/gaming guard named in the notes - those lift on their own, while a
    budget skip lasts until the provider's day resets."""
    notes = " ".join(str(c.note or "") for c in cells)
    return bool(cells) and all(c.status == "skipped" for c in cells) \
        and any(m in notes for m in _TRANSIENT_MARKS)


def run_daily(settings, tasks, launcher, *, now=None, free_ram=None,
              matrix=None, say=print) -> dict:
    """One firing of the daily schedule: the due() gate, the provider
    rotation, the guarded sweep, one summary line.

    `launcher`, `free_ram` and `matrix` are the seams tests fake (a launch,
    a GB probe, the weekly Eval_Matrix.md rewrite). Returns the ledger
    record it appended, or {"ran": False, "due": False} when the day is not
    due at all - the not-due firing writes nothing, so the scheduler's own
    daily cadence is the only throttle."""
    now = _aware(now or datetime.now().astimezone())
    path = daily_path(settings)
    records = load_daily(path)
    consumed = [r for r in records if not r.get("transient")]
    if not due(now, last_run(consumed), settings):
        say("eval daily: not due (disabled, before start_hour, or a "
            "consuming run already recorded today)")
        return {"ran": False, "due": False}

    cfg = daily_cfg(settings)
    record = {"ts": now.isoformat(timespec="seconds"), "provider": None,
              "ran": False, "transient": False, "note": "", "cells": {},
              "trials": 0, "resolved": 0, "infra_lost": 0, "matrix": False}

    providers = providers_for(settings)
    if eval_sweep._gaming(settings, now):
        record.update(note="gaming mode is on - evals wait", transient=True)
    elif free_ram is not None and not eval_sweep.ram_ok(free_ram()):
        record.update(note=f"free RAM under {eval_sweep.RAM_FLOOR_GB:g} GB",
                      transient=True)
    elif not providers:
        record["note"] = "no [free] providers configured"
    else:
        usage = eval_sweep.load_usage(settings, providers, now)
        provider, cells = daily_plan(providers, tasks, settings, usage,
                                     last=last_provider(records),
                                     share=_fraction(cfg))
        record["provider"] = provider
        if any(c.status == "planned" for c in cells):
            cells = eval_sweep.run_sweep(cells, launcher, now, settings=settings,
                                         free_ram=free_ram, say=say,
                                         share=_fraction(cfg))
        record["cells"] = _statuses(cells)
        record["trials"] = sum(len(c.results) for c in cells)
        record["resolved"] = sum(1 for c in cells for r in c.results
                                 if r.get("resolved"))
        record["infra_lost"] = sum(1 for c in cells for r in c.results
                                   if r.get("sweep_class") == "infra-lost")
        record["ran"] = bool(record["trials"])
        record["transient"] = _transient(cells)
        if not record["ran"]:
            record["note"] = next((str(c.note) for c in cells if c.note),
                                  "all cells skipped")

    if matrix_due(now, records):
        refresh = matrix or _default_matrix_refresh
        try:
            record["matrix"] = bool(refresh(settings))
        except Exception as exc:                                    # noqa: BLE001
            suffix = f"matrix refresh failed: {exc}"
            record["note"] = (record["note"] + "; " + suffix
                              if record["note"] else suffix)
    _append(path, record)
    summary = ("eval daily: "
               + (f"{record['provider']} " if record["provider"] else "")
               + ("ran" if record["ran"] else "skipped")
               + ((" " + ", ".join(f"{n} {s}" for s, n
                                   in sorted(record["cells"].items())))
                  if record["cells"] else "")
               + (f" - {record['note']}" if record["note"] else ""))
    say(summary)
    return record


# ---- the scheduled task's entry point ------------------------------------------

def add_arguments(p) -> None:
    """The `eval daily` flags on its subparser in cli_commands/eval.py."""
    p.add_argument("--suite", default="role-pinned",
                   help="eval suite (docs/evals/suites/<name>.txt or a "
                        "task.toml suite tag; default role-pinned)")
    p.add_argument("--tasks", default=None,
                   help="tasks folder (default docs/evals/tasks)")
    p.add_argument("--out", default=None,
                   help="where evals.jsonl goes (default state_dir/evals)")
    p.add_argument("--timeout", type=float, default=60.0,
                   help="minutes per trial")
    p.add_argument("--workspace", default=None,
                   help="the folder holding the repos (default: "
                        "WORKSPACE_ROOT, else this checkout's parent)")


def main(args) -> int:
    """`agentflow eval daily` - the command a scheduler registers. The
    [evals.daily] gate applies first: a disabled install answers 'not due'
    and spends nothing."""
    from agentflow_loop import eval_tasks, resources, scorecard
    from agentflow_loop.config import REPO_ROOT
    from directive_queue_mcp import config as qconfig
    settings = eval_run._settings()
    tasks_dir = (Path(args.tasks) if getattr(args, "tasks", None)
                 else Path(REPO_ROOT) / eval_tasks.TASKS_DIR)
    try:
        tasks = eval_run.select(
            tasks_dir, suite=getattr(args, "suite", None) or None,
            include_contract_gaps=getattr(args, "include_contract_gaps", False),
            say=print)
        if not tasks:
            raise eval_run.RunError("no tasks selected")
        root = scorecard.workspace(getattr(args, "workspace", None))
        repos = {t["repo"]: root / t["repo"] for t in tasks
                 if t["repo"] and (root / t["repo"]).is_dir()}
        repos.setdefault("", Path(REPO_ROOT))
        protected = sorted({str(t["repo"]) for t in tasks}
                           & {str(r) for r in qconfig.PROTECTED_REPOS})
        if protected:
            raise eval_run.RunError(f"protected repo(s) {protected}: never run")
        out_dir = (Path(args.out) if getattr(args, "out", None)
                   else eval_run._state_dir() / "evals")
        launcher = eval_sweep.eval_run_launcher(
            repos=repos, out_dir=out_dir,
            timeout_minutes=getattr(args, "timeout", 60.0), say=print)
        run_daily(settings, tasks, launcher, free_ram=resources.free_ram_gb,
                  say=print)
    except eval_run.RunError as exc:
        print(f"eval daily refused: {exc}")
        return 1
    return 0
