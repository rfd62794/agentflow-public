"""Eval provider sweep runner: the guarded, provider-by-provider driver over the
eval-matrix spec's free lanes.

docs/superpowers/specs/2026-10-04-eval-matrix.md section 4 and the
Eval_Provider_Sweep_Runner directive. `eval run` has no provider budget or RAM
guard, so a naive sweep across the free lanes can starve real work or sit in a
402/429 retry loop (2026-09-29: aider+gemini-pro-latest burned 26 trials on
RESOURCE_EXHAUSTED). This module wraps `eval_run` with the spec's guards:

- **Budget.** A sweep spends at most 20% of a provider's REMAINING daily budget
  (OpenRouter 990 req, Gemini 250 req, Groq 500k tokens per day - the spec's
  fallback caps; `[free.limits]` config and the provider-learned cap in
  `<state_dir>/free/limits.json` win over them; today's spend comes from
  `<state_dir>/free/usage.jsonl`). Real work always wins: the budget arithmetic
  counts usage BEFORE any sweep cell is planned.
- **RAM.** Trials start only while free RAM is above 2.0 GB (stricter than
  [limits] min_free_ram_gb's 1.5/4.0) - `ram_ok`.
- **Gaming mode.** The sweep skips entirely while the install is in `gaming`
  power mode - evals never compete with a human's machine.
- **One provider at a time.** `run_sweep` walks cells grouped by provider; the
  first 429/402 stops that provider (the trial records `infra-lost`, nothing
  retries) and the sweep moves on to the next provider.
- **Grader sanity first.** control-always-pass and known-fail-inverted run
  before any role cell; `eval_audit.grader_sanity` red aborts the rest of that
  provider's plan - a broken harness produces no trustworthy trials.

The launcher is a seam: `launcher(cell, task, n)` returns the trial rows it
produced (evals.jsonl-shaped dicts). The real launcher wraps `eval_run.run`
(which appends to evals.jsonl itself and dedups recorded trials, so trial n of
a task is run() with k=n and the recorded trials are skipped). Tests inject
fakes - nothing here ever calls a provider directly.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Iterable, Mapping

from agentflow_loop import eval_audit, eval_run, power

#: spec section 4: a sweep spends at most 20% of a provider's remaining daily
#: budget. Real work claims the other share first - `usage` is read before any
#: cell is planned.
SWEEP_SHARE = 0.20

#: spec section 4's RAM rule: start only while free RAM is above 2.0 GB
#: (stricter than the dispatch floor - an eval agent is never worth stalling
#: the machine for).
RAM_FLOOR_GB = 2.0

#: spec section 4: "k = 3 per cell on code roles (5 for the two controls
#: once)". The control pair runs once per provider, at this k.
CONTROL_K = 5
DEFAULT_K = 3

#: The spec's fallback daily caps, used only when neither [free.limits] nor the
#: learned cap in free/limits.json answers: OpenRouter 990 requests/day,
#: Gemini 250 requests/day, Groq 500,000 tokens/day (Groq is token-counted -
#: budget._TOKEN_COUNTED's rule, kept in sync through that module).
SPEC_CAPS = {"openrouter": 990, "gemini": 250, "groq": 500_000}

#: Infra-lost reasons that mean the PROVIDER is done for today - the 402/429
#: family. "token-limit" is deliberately absent: an output-token ceiling is a
#: model property, not a provider wall (the audit's agent-totals-gates case),
#: and "timeout"/"refusal"/"empty-diff"/"died" are trial-local, not provider
#: state. eval_audit._PROVIDER_REASONS is the vocabulary this set is drawn
#: from.
PROVIDER_STOP_REASONS = frozenset({
    "provider-402/429", "RESOURCE_EXHAUSTED", "billing/quota",
    "rate-limit-429", "quota"})

CONTROL_IDS = frozenset({eval_audit.CONTROL_TASK, eval_audit.KNOWN_FAIL_TASK})

#: Planning estimate of what ONE trial costs the provider's daily counter.
#: A `free:<provider>` trial is exactly one client.ask call - 1 request,
#: ~2k tokens. An `aider:<model>` trial drives litellm itself (its calls never
#: touch usage.jsonl, so real spend is unmetered): a small fix is a repo map
#: plus a few edit rounds - roughly 5 requests / 20k tokens. These numbers
#: size the plan only; the hard stop is always the first real 429/402.
REQUESTS_PER_TRIAL = {"free": 1, "aider": 5}
TOKENS_PER_TRIAL = {"free": 2_000, "aider": 20_000}


@dataclass
class Cell:
    """One (provider row x role column) unit of the sweep - the eval matrix's
    cell. `tasks` are eval_run.select-shaped dicts (or bare ids for a fake);
    `expected` is the planned cost in `unit` against the provider's daily cap;
    `allowance` is this provider's whole 20%-of-remaining sweep budget.
    status: planned | done | stopped | aborted | skipped."""
    provider: str
    config: str                 # eval config, e.g. "aider:gemini/gemini-3.8-flash"
    model: str | None = None    # the resolved slug; a ":free" suffix cannot
                                # survive Config.parse's agent:model:type split
    role: str = ""              # "control" | the task's role ("small-fix", ...)
    tasks: list = field(default_factory=list)
    k: int = DEFAULT_K          # trials per task in this cell
    expected: int = 0
    unit: str = "requests"      # the provider's counter unit (groq: tokens)
    used: int = 0               # provider's spend today BEFORE the sweep
    cap: int | None = None      # daily cap; None = unknown (fail open)
    allowance: float = 0.0      # SWEEP_SHARE of (cap - used), inf when uncapped
    status: str = "planned"
    note: str = ""
    results: list = field(default_factory=list)

    @property
    def trials(self) -> int:
        return self.k * len(self.tasks)


# ---- counters and caps -------------------------------------------------------------

def _token_counted(provider: str) -> bool:
    from agentflow_free import budget as free_budget
    return provider in free_budget._TOKEN_COUNTED


def _counts_for(provider: str, usage) -> dict:
    """This provider's daily counts out of `usage`. Accepts the plan-time
    shape {provider: {"requests","tokens_in","tokens_out"}} (what load_usage
    builds), a bare counts dict for the provider itself, or a bare int
    (requests). Missing/unreadable -> zeros, never raises."""
    counts = usage.get(provider) if isinstance(usage, dict) else None
    if isinstance(counts, dict):
        return counts
    if isinstance(counts, (int, float)):
        return {"requests": int(counts)}
    if isinstance(usage, dict) and any(
            k in usage for k in ("requests", "tokens_in", "tokens_out")):
        return usage
    if isinstance(usage, (int, float)):
        return {"requests": int(usage)}
    return {}


def _used_units(provider: str, counts: dict) -> int:
    if _token_counted(provider):
        try:
            return int(counts.get("tokens_in") or 0) + int(counts.get("tokens_out") or 0)
        except (TypeError, ValueError):
            return 0
    try:
        return int(counts.get("requests") or 0)
    except (TypeError, ValueError):
        return 0


def daily_cap(provider: str, settings, model: str | None = None) -> int | None:
    """The provider's daily cap: [free.limits] when configured, else the
    provider-learned cap in free/limits.json at the lane's own 99% (both via
    agentflow_free.budget.effective_cap), else the spec's fallback table.
    None means unknown - the sweep fails open, the lane's own gate still
    applies at call time."""
    from agentflow_free import budget as free_budget
    try:
        cap, _source = free_budget.effective_cap(settings, provider, model)
    except Exception:                                                    # noqa: BLE001
        cap = None
    if cap is not None:
        return cap
    return SPEC_CAPS.get(provider)


def sweep_allowance(provider: str, usage, settings,
                    share: float = SWEEP_SHARE) -> tuple[int, int | None, float, str]:
    """(used, cap, allowance, unit) - today's spend, the daily cap, `share`
    of what is left (inf when the cap is unknown), and the counter
    unit ("tokens" for token-counted providers, else "requests")."""
    counts = _counts_for(provider, usage)
    used = _used_units(provider, counts)
    cap = daily_cap(provider, settings)
    unit = "tokens" if _token_counted(provider) else "requests"
    allowance = float("inf") if cap is None else max(0.0, (cap - used) * share)
    return used, cap, allowance, unit


def budget_ok(provider: str, usage, settings, share: float = SWEEP_SHARE) -> bool:
    """True while this provider still has sweep budget: no live exhaustion
    marker in free/limits.json (a real 429 already proved it dead), and the
    `share` of its REMAINING daily budget (cap - usage.jsonl's count for
    today) buys one unit; uncapped fails open - the spec bounds three lanes."""
    from agentflow_free import limits as free_limits
    try:
        if free_limits.exhausted_until(
                getattr(settings, "state_dir", None), provider) is not None:
            return False
    except Exception:                                                    # noqa: BLE001
        pass
    cap = daily_cap(provider, settings)
    if cap is None:
        return True
    remaining = cap - _used_units(provider, _counts_for(provider, usage))
    return remaining * share >= 1


def ram_ok(free_gb: float, floor: float = RAM_FLOOR_GB) -> bool:
    """The sweep's RAM guard: start only while free RAM is above `floor`
    (default the spec's 2.0 GB)."""
    try:
        return float(free_gb) > floor
    except (TypeError, ValueError):
        return False


def load_usage(settings, providers: Iterable[str], now=None) -> dict:
    """{provider: today's daily_counts} read from <state_dir>/free/usage.jsonl
    - the "real work already spent" half of the budget math."""
    from agentflow_free import usage as free_usage
    state_dir = getattr(settings, "state_dir", None)
    return {p: free_usage.daily_counts(state_dir, p, now) for p in providers}


# ---- plan-time helpers ---------------------------------------------------------------

def provider_names(providers) -> list[str]:
    """The --providers value normalized: accepts a space-separated list and/or
    comma-joined names, lowercased, deduped, order kept."""
    out: list[str] = []
    for item in providers or []:
        for name in str(item).split(","):
            name = name.strip().lower()
            if name and name not in out:
                out.append(name)
    return out


def _provider_model(settings, provider: str) -> str | None:
    """The model slug a code sweep runs on this provider, in aider's
    <provider>/<slug> form: [free.models].<provider> first (a per-kind table's
    "code" pick, then "default", then its first value), else a
    [free] code_models entry already in provider form. None when the install
    names none - the row plans as skipped, never guessed."""
    free = getattr(settings, "free", None) or {}
    models = free.get("models") or {}
    entry = models.get(provider) if isinstance(models, dict) else None
    if isinstance(entry, dict):
        slug = entry.get("code") or entry.get("default") \
            or next(iter(entry.values()), None)
    else:
        slug = entry
    if slug:
        slug = str(slug).strip()
        return slug if slug.startswith(f"{provider}/") else f"{provider}/{slug}"
    for m in free.get("code_models") or []:
        m = str(m).strip()
        if m.startswith(f"{provider}/"):
            return m
    return None


def _row_entry(row, settings) -> dict:
    """A plan row normalized to {provider, config, note}: a bare provider name
    resolves its config through _provider_model; an explicit "config" wins
    (e.g. "free:gemini" for a non-code role suite). `note` marks the whole
    provider skipped without guessing a lane."""
    if isinstance(row, str):
        row = {"provider": row}
    row = dict(row or {})
    provider = str(row.get("provider") or "").strip()
    config = str(row.get("config") or "").strip()
    model = None
    note = row.get("note")
    if not provider and config:
        try:
            parsed = eval_run.Config.parse(config)
            # aider:gemini/x -> "gemini"; free:gemini -> "gemini" (the free
            # config's model slot carries the provider name itself)
            provider = (parsed.model or parsed.agent or "").split("/", 1)[0]
        except eval_run.RunError as exc:
            note = note or str(exc)
    if not config:
        slug = _provider_model(settings, provider)
        if slug:
            config = f"aider:{slug}"
            # Keep the resolved slug: "aider:openrouter/x:free" reparses as
            # model "openrouter/x" + type "free" - the bare suffix cannot
            # survive Config.parse's four-slot split.
            model = slug
        else:
            note = note or (f"{provider}: no free model configured "
                            f"([free.models].{provider} / [free] code_models)")
    if config and not note and config.startswith("aider"):
        check = model
        if check is None:
            try:
                parsed = eval_run.Config.parse(config)
                check = parsed.model
                # An explicit "aider:provider/x:free" carries the OpenRouter
                # free-pool marker in the type slot - fold it back into the
                # slug (no agent type is named "free").
                if check and parsed.type == "free" and parsed.persona is None:
                    check = model = f"{check}:free"
            except eval_run.RunError as exc:
                note = note or str(exc)
        if check is not None:
            refused = eval_run.check_free_model(settings, check)
            if refused:
                note = refused
    return {"provider": provider, "config": config, "model": model, "note": note}


def _task_id(task) -> str:
    return str(task.get("id") if isinstance(task, dict) else task)


def _task_k(task, default: int) -> int:
    if isinstance(task, dict):
        try:
            return max(1, int(task.get("k") or default))
        except (TypeError, ValueError):
            pass
    return default


def _role_groups(roles) -> "list[tuple[str, list]]":
    """The suite's (role, tasks) pairs in suite order, controls extracted into
    a single leading "control" group (control-always-pass first, then
    known-fail-inverted). Accepts a mapping {role: [tasks]} or a flat iterable
    of task dicts grouped on task["role"]."""
    if isinstance(roles, Mapping):
        ordered = [(str(r), list(t or [])) for r, t in roles.items()]
    else:
        grouped: dict[str, list] = {}
        for t in roles or []:
            role = str(t.get("role") or "feature") if isinstance(t, dict) else "feature"
            grouped.setdefault(role, []).append(t)
        ordered = list(grouped.items())
    controls: list = []
    rest: list[tuple[str, list]] = []
    for role, tasks in ordered:
        keep = []
        for t in tasks:
            (controls if _task_id(t) in CONTROL_IDS or role == "control"
             else keep).append(t)
        if keep:
            rest.append((role, keep))
    controls.sort(key=lambda t: 0 if _task_id(t) == eval_audit.CONTROL_TASK else 1)
    return ([("control", controls)] if controls else []) + rest


def _agent_kind(config: str) -> str:
    return "free" if str(config).startswith("free:") else "aider"


def _expected(config: str, provider: str, k: int, n_tasks: int) -> int:
    kind = _agent_kind(config)
    per = (TOKENS_PER_TRIAL if _token_counted(provider)
           else REQUESTS_PER_TRIAL)[kind]
    return k * n_tasks * per


def _gaming(settings, now=None) -> bool:
    if settings is None:
        return False
    try:
        return power.current(settings, now) == "gaming"
    except Exception:                                                    # noqa: BLE001
        return False


def plan_sweep(rows, roles, settings, usage, share: float = SWEEP_SHARE) -> list[Cell]:
    """The sweep plan: one Cell per (provider row, role column), the control
    pair first for every provider. Cells the budget cannot cover land as
    "skipped" with the reason - dry-run prints the same table either way.

    `rows` are provider names or {"provider","config","note"} dicts (a bare
    name resolves to `aider:<provider>/<[free.models] slug>`); `roles` is a
    {role: [tasks]} mapping or the flat eval_run.select task list; `usage` is
    the {provider: counts} map load_usage builds (or a bare counts dict per
    provider in tests); `share` retunes the 20% sweep share ([evals.daily]).
    """
    groups = _role_groups(roles)
    gaming = _gaming(settings)
    cells: list[Cell] = []
    for row in rows:
        entry = _row_entry(row, settings)
        provider = entry["provider"]
        used, cap, allowance, unit = sweep_allowance(provider, usage, settings, share)
        affordable = budget_ok(provider, usage, settings, share)
        spent = 0.0
        for role, tasks in groups:
            k = CONTROL_K if role == "control" else max(
                (_task_k(t, DEFAULT_K) for t in tasks), default=DEFAULT_K)
            expected = _expected(entry["config"], provider, k, len(tasks))
            cell = Cell(provider=provider, config=entry["config"],
                        model=entry["model"], role=role,
                        tasks=list(tasks), k=k, expected=expected, unit=unit,
                        used=used, cap=cap, allowance=allowance)
            if gaming:
                cell.status, cell.note = "skipped", "gaming mode is on - evals wait"
            elif entry["note"]:
                cell.status, cell.note = "skipped", entry["note"]
            elif not affordable:
                cell.status, cell.note = "skipped", (
                    f"no sweep budget: {used}/{cap} {unit} used today leaves a "
                    f"{allowance:g}-{unit} share (< 1)")
            elif spent + expected > allowance:
                cell.status, cell.note = "skipped", (
                    f"over the 20% sweep share: needs {expected} {unit}, "
                    f"{allowance - spent:g} left")
            else:
                spent += expected
            cells.append(cell)
    return cells


# ---- the run ---------------------------------------------------------------------------

def _log_text(row: dict) -> str:
    """The trial's log text for classification: a log_text field wins, else
    the record's log file (tail only - a 200k read is plenty for a 429)."""
    if row.get("log_text"):
        return str(row["log_text"])
    try:
        path = Path(str(row.get("log") or ""))
        if path.is_file():
            return path.read_text(encoding="utf-8", errors="replace")[-200_000:]
    except (OSError, TypeError, ValueError):
        pass
    return ""


def _classify(row: dict) -> tuple[str, str | None]:
    """(verdict, infra reason) for one launcher's row - eval_audit's rules,
    over the record plus its log."""
    log_text = _log_text(row)
    verdict = eval_audit.classify_trial(row, log_text)
    reason = eval_audit.infra_reason(row, log_text) if verdict == "infra-lost" else None
    return verdict, reason


def _run_cell(cell: Cell, launcher, say) -> str | None:
    """Run every (task, trial) of one cell through the launcher. Returns the
    provider-stop reason on the first 402/429 (the trial is infra-lost and
    never retried) or a launch refusal, else None."""
    for task in cell.tasks:
        task_id = _task_id(task)
        for n in range(1, cell.k + 1):
            try:
                rows = list(launcher(cell, task, n) or [])
            except eval_run.RunError as exc:
                cell.status = "stopped"
                cell.note = f"{cell.provider} stopped: launch refused - {exc}"
                say(f"  {cell.provider}: launch refused on {task_id} #{n} - {exc}")
                return cell.note
            for row in rows:
                row = {**row, "task": row.get("task") or task_id,
                       "trial": row.get("trial") or n}
                verdict, reason = _classify(row)
                cell.results.append({**row, "sweep_class": verdict, "infra": reason})
                if reason in PROVIDER_STOP_REASONS:
                    cell.status = "stopped"
                    cell.note = (f"{cell.provider} stopped: {reason} on {task_id} "
                                 f"#{n} - infra-lost, never retried")
                    say(f"  {cell.provider}: {reason} on {task_id} #{n} - "
                        "provider stopped, the trial is infra-lost")
                    return cell.note
    cell.status = "done"
    return None


def _mark(group: list[Cell], status: str, note: str) -> None:
    for c in group:
        if c.status == "planned":
            c.status, c.note = status, note


def run_sweep(cells, launcher, now, *, settings=None, free_ram=None,
              say=print, share: float = SWEEP_SHARE) -> list[Cell]:
    """Walk the plan one provider at a time.

    Guards, in order: a `gaming` power mode or free RAM under the 2.0 GB
    floor skips everything; a provider whose live usage.jsonl count has
    meanwhile reached the cap is skipped without a launch (settings carries
    state_dir); the first 402/429 anywhere in a provider's trials stops that
    provider - the trial records infra-lost and nothing retries - and the
    sweep moves on; after the control pair lands, eval_audit.grader_sanity
    red aborts the provider's remaining cells (a sweep without its controls
    proved nothing). `launcher(cell, task, n)` returns the trial rows it
    produced; `free_ram` is a callable GB probe; `share` the re-check's.
    """
    cells = list(cells)
    now = now or datetime.now().astimezone()
    if _gaming(settings, now):
        _mark(cells, "skipped", "gaming mode is on - evals wait")
        say("eval sweep skipped: gaming mode is on")
        return cells
    if free_ram is not None and not ram_ok(free_ram()):
        _mark(cells, "skipped", f"free RAM under {RAM_FLOOR_GB:g} GB")
        say(f"eval sweep skipped: free RAM under {RAM_FLOOR_GB:g} GB")
        return cells

    groups: dict[str, list[Cell]] = {}
    for cell in cells:
        groups.setdefault(cell.provider, []).append(cell)

    for provider, group in groups.items():
        # The live re-check: real work since the plan may have spent the share.
        state_dir = getattr(settings, "state_dir", None) if settings else None
        if state_dir:
            from agentflow_free import usage as free_usage
            try:
                fresh = free_usage.daily_counts(state_dir, provider, now)
                if not budget_ok(provider, {provider: fresh}, settings, share):
                    _mark(group, "skipped",
                          f"{provider}: the {share:.0%} sweep share is spent by now")
                    continue
            except Exception:                                            # noqa: BLE001
                pass

        controls = [c for c in group if c.role == "control"]
        role_cells = [c for c in group if c.role != "control"]
        stop = None
        for cell in controls:
            if cell.status == "planned":
                stop = _run_cell(cell, launcher, say)
                if stop:
                    break
        if stop is None:
            sanity = eval_audit.grader_sanity(
                [r for c in controls for r in c.results])
            if not sanity["ok"]:
                stop = "grader_sanity red: " + "; ".join(sanity["reasons"])
                say(f"  {provider}: {stop} - role cells aborted")
                _mark(role_cells, "aborted", stop)
                continue
        else:
            _mark(role_cells, "stopped", stop)
            _mark([c for c in controls if c.status == "planned"], "stopped", stop)
            continue

        for cell in role_cells:
            if cell.status != "planned":
                continue
            stop = _run_cell(cell, launcher, say)
            if stop is not None:
                _mark([c for c in role_cells if c.status == "planned"],
                      "stopped", stop)
                break
    return cells


# ---- the real launcher and the plan table -------------------------------------------

def eval_run_launcher(*, repos: dict, out_dir, seams=None,
                      timeout_minutes: float = eval_run.DEFAULT_TIMEOUT_MINUTES,
                      keep: bool = False, say=print):
    """The production seam for run_sweep: one `eval_run.run` call per
    (task, trial number). eval_run dedups on evals.jsonl itself, so asking
    for k=n when n-1 trials are recorded runs exactly trial n; each trial it
    runs is appended there and classified here."""
    from agentflow_loop import eval_run as er
    seams = seams or er.Seams()
    out_dir = Path(out_dir)

    def launch(cell: Cell, task, n: int):
        cfg = er.Config.parse(cell.config)
        if cell.model and cfg.model != cell.model:
            # The plan's resolved slug is authoritative: "aider:provider/x:free"
            # reparses as model "provider/x" + type "free" (model_sweep builds
            # the Config object directly for the same reason). str(cfg) still
            # lands the identical ledger key.
            cfg = er.Config(cfg.agent, cell.model)
        task_dict = dict(task) if isinstance(task, dict) else None
        if task_dict is None:
            raise er.RunError(f"live sweep needs full task dicts, got {task!r}")
        trials = er.run([task_dict], cfg, k=n, max_credits=None, repos=repos,
                        out_dir=out_dir, seams=seams, timeout_minutes=timeout_minutes,
                        keep=keep, say=say)
        return [vars(t) for t in trials]

    return launch


def print_plan(cells, *, dry_run: bool = True, say=print) -> None:
    """One line per provider, then one line per cell: trials, the expected
    spend, and the budget it would use - the acceptance table."""
    say("eval sweep plan" + (" - DRY RUN, nothing launches" if dry_run else ""))
    current = None
    for cell in cells:
        if cell.provider != current:
            current = cell.provider
            cap = f"{cell.cap}/day" if cell.cap is not None else "uncapped"
            share = ("no 20% bound" if cell.allowance == float("inf")
                     else f"{cell.allowance:g} {cell.unit} sweep share")
            say(f"provider {cell.provider}: cap {cap}, used {cell.used}, {share}, "
                f"config {cell.config or '(unresolved)'}")
        line = (f"  {cell.role:<28} {len(cell.tasks)} task(s) x k={cell.k} = "
                f"{cell.trials} trials, ~{cell.expected} {cell.unit}")
        if cell.status != "planned":
            line += f"   {cell.status}"
            if cell.note:
                line += f" - {cell.note}"
        else:
            line += "   planned"
        say(line)
