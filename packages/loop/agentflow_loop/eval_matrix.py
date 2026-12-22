"""Eval matrix report: one model x role table with intervals and a routing
recommendation.

docs/superpowers/specs/2026-10-04-eval-matrix.md sections 4-5 and the
Eval_Matrix_Report directive. `eval economics` already routes by size; the
matrix adds role and the free_ramp stage (advisory -> gated -> autonomous).
Read-only over evals.jsonl and free_outcomes.jsonl: it launches nothing and
writes nowhere a decision path reads - the recommendation is a report for
Robert, never auto-wired (no ramp.json, no backlog_policy.yaml).

Two ledgers feed one cell shape:

- evals.jsonl rows (code roles) group by (config, task role) and classify
  through eval_stats.classify - infra-lost, suspect and unknown stay outside
  the fair denominator exactly as `eval results` counts them. pass@1 is the
  fair rate; pass^3 is eval_stats.pass_hat (all-k-resolved, tau-bench)
  averaged per task over tasks with >= k trials.
- free_outcomes.jsonl rows (non-code roles) join verdicts to predictions the
  way agentflow_free.outcomes.resolved does, reimplemented in memory because
  resolved() reads a path. Scores are outcomes.SCORES - the identical
  arithmetic free_ramp promotes on.

Judgment calls the spec leaves open - documented, Robert can move:

- "lower Wilson bound > 0.2" in section 5's code-role bar is read as the
  Wilson lower bound of the pass^3 estimate itself, each eligible task's
  C(c,k)/C(n,k) counting as a fractional success. A pass@1-bound reading is
  near-vacuous next to the >= 0.85 precision bar.
- pass^3 follows eval_stats' own convention: every recorded trial of a task
  counts in n - for a reliability metric ("all k succeed unattended") an
  infra-lost trial is a failed run - while pass@1 stays the fair view.
- Control rows (role "control" or the two control task ids) never form
  cells; they feed only the per-model control-green flag a code-role
  promotion needs (eval_audit.grader_sanity over the model's own control
  trials - fail closed when the pair never ran).
- An outcome row's model is its prediction's `model`, else `provider`, else
  "free" - the lane's slugs churn weekly; the cell row still names what the
  ledger recorded.
- gated -> autonomous in section 5 also requires zero out-of-scope edits and
  >= 80% reviewer acceptance on real work; neither is observable in these
  ledgers, so a promote verdict there lists them as unverified instead of
  pretending they passed.
"""

from __future__ import annotations

import statistics
from dataclasses import dataclass, field
from datetime import datetime

from agentflow_free import outcomes as free_outcomes

from agentflow_loop import eval_audit, eval_economics, eval_stats, free_ramp
from agentflow_loop.free_ramp_joiners import _age_s
from agentflow_loop.scorecard import wilson

#: spec section 4: k = 3 per cell on code roles.
DEFAULT_K = 3

#: Directive acceptance: a cell under this many fair trials shows "-" and
#: never earns a recommendation.
MIN_FAIR_TRIALS = 3

#: spec section 5's code-role bar: pass^3 >= this, with the pass^3 estimate's
#: own Wilson lower bound above PASS_HAT_LOWER_BAR.
PASS_HAT_BAR = 0.5
PASS_HAT_LOWER_BAR = 0.2

CONTROL_IDS = frozenset({eval_audit.CONTROL_TASK, eval_audit.KNOWN_FAIL_TASK})

#: The first-line mark a file this command wrote carries - the --write
#: overwrite guard (review_scorecard.cli's convention).
HEAD_MARK = "# Eval matrix"


@dataclass
class Cell:
    """One (model, role) intersection of the matrix.

    `scored` holds every fair observation as (ts, score in [0,1]): a code
    trial scores 1.0 resolved / 0.0 unresolved, an outcome row scores
    outcomes.SCORES[verdict] - one code path computes pass@1, its Wilson
    interval and the decision window for both ledger shapes.
    """
    model: str
    role: str
    kind: str                       # "code" | "outcome" ("code+outcome" on a merge)
    stage: str = "advisory"
    moved_at: str = ""
    fair: int = 0                   # code: resolved+unresolved; outcome: scored rows
    resolved: int = 0               # code: resolved trials; outcome: "correct" verdicts
    infra_lost: int = 0
    suspect: int = 0
    unknown: int = 0
    scored: list = field(default_factory=list)     # [(ts, score)] sorted by ts
    tasks: dict = field(default_factory=dict)      # code only: task -> [resolved, trials]
    minutes: list = field(default_factory=list)
    usd_per_passed: float | None = None
    control_green: bool | None = None              # code cells only; None = n/a

    def windowed(self, window: int) -> list:
        """The newest `window` scored items - the ramp's own precision slice."""
        return self.scored[-window:] if window > 0 else list(self.scored)

    def score(self, window: int = 0) -> float | None:
        """pass@1 for code cells, precision for outcome cells - one formula."""
        items = self.windowed(window)
        return sum(s for _, s in items) / len(items) if items else None

    def interval(self, window: int = 0):
        """The Wilson 95% interval over the same (possibly fractional) scores."""
        items = self.windowed(window)
        return wilson(sum(s for _, s in items), len(items)) if items else None

    def pass_hat(self, k: int = DEFAULT_K) -> float | None:
        ests = [eval_stats.pass_hat(n, c, k)
                for c, n in self.tasks.values() if n >= k]
        return statistics.fmean(ests) if ests else None

    def pass_hat_interval(self, k: int = DEFAULT_K):
        """Wilson over the per-task pass^k estimates (each a fractional
        success) - the interval whose lower bound section 5 gates on."""
        ests = [eval_stats.pass_hat(n, c, k)
                for c, n in self.tasks.values() if n >= k]
        return wilson(sum(ests), len(ests)) if ests else None

    @property
    def median_minutes(self) -> float | None:
        return round(statistics.median(self.minutes), 1) if self.minutes else None

    def as_dict(self, window: int = 0, k: int = DEFAULT_K) -> dict:
        ci, ph, phci = self.interval(window), self.pass_hat(k), \
            self.pass_hat_interval(k)
        return {"model": self.model, "role": self.role, "kind": self.kind,
                "stage": self.stage, "fair": self.fair,
                "resolved": self.resolved, "infra_lost": self.infra_lost,
                "suspect": self.suspect, "unknown": self.unknown,
                "pass@1": round(self.score(window), 3)
                if self.score(window) is not None else None,
                "pass@1_ci95": [round(ci[0], 3), round(ci[1], 3)] if ci else None,
                f"pass^{k}": round(ph, 3) if ph is not None else None,
                f"pass^{k}_ci95": ([round(phci[0], 3), round(phci[1], 3)]
                                  if phci else None),
                "median_minutes": self.median_minutes,
                "usd_per_passed": self.usd_per_passed,
                "control_green": self.control_green}


@dataclass
class Matrix:
    """The grid plus the decision context: every cell, the ramp cfg the
    floors came from, and each config's grader-sanity verdict."""
    cells: list = field(default_factory=list)
    cfg: dict = field(default_factory=dict)
    controls: dict = field(default_factory=dict)     # config -> grader_sanity
    k: int = DEFAULT_K

    @property
    def models(self) -> list:
        return sorted({c.model for c in self.cells})

    @property
    def roles(self) -> list:
        return sorted({c.role for c in self.cells})

    def cell(self, model: str, role: str) -> Cell | None:
        for c in self.cells:
            if c.model == model and c.role == role:
                return c
        return None


# ---- ramp input ----------------------------------------------------------------

def _ramp_parts(ramp) -> tuple[dict, dict]:
    """(stages, cfg) out of whatever the caller handed over.

    `ramp` accepts the ramp.json state shape ({"workloads": {name:
    {"stage":..., "moved_at":...}}}), free_ramp.sweep()'s return dict, or a
    flat {key: "stage" | {"stage":...}} map keyed by role or "model:role".
    A "cfg" key carries the [free.ramp] table; absent, free_ramp.DEFAULTS
    applies - the spec's own floors (min_samples 10, window 30, 0.85/0.60,
    1-day cooldown)."""
    ramp = ramp if isinstance(ramp, dict) else {}
    cfg = dict(free_ramp.DEFAULTS)
    raw = ramp.get("cfg")
    if isinstance(raw, dict):
        for key in cfg:
            if key in raw:
                cfg[key] = raw[key]
        if isinstance(raw.get("workloads"), dict):
            cfg["workloads"] = raw["workloads"]
    stages: dict = {}
    for key, value in ramp.items():
        if key in ("cfg", "moves", "prescreen"):
            continue
        if isinstance(value, dict) and key in ("workloads", "stages"):
            stages.update(value)
        elif isinstance(value, (str, dict)):
            stages.setdefault(key, value)
    return stages, cfg


def _stage_entry(stages: dict, model: str, role: str):
    """The cell's ramp entry: "model:role" first (a per-cell stage), then
    "model/role", then the bare role (a workload-wide stage)."""
    for key in (f"{model}:{role}", f"{model}/{role}", role):
        entry = stages.get(key)
        if entry is not None:
            return entry
    return None


def _stage_of(entry) -> str:
    if isinstance(entry, str):
        stage = entry
    elif isinstance(entry, dict):
        stage = str(entry.get("stage") or "")
    else:
        stage = ""
    return stage if stage in free_ramp.STAGES else free_ramp.STAGES[0]


def _moved_at(entry) -> str:
    return str(entry.get("moved_at") or "") if isinstance(entry, dict) else ""


def _max_stage(cfg: dict, model: str, role: str) -> str:
    """The [free.ramp.workloads.<name>] cap for this cell, keyed by
    "model:role" or the bare role; "" when none applies."""
    own = cfg.get("workloads") or {}
    for key in (f"{model}:{role}", role):
        entry = own.get(key)
        if isinstance(entry, dict):
            cap = str(entry.get("max_stage") or "")
            if cap in free_ramp.STAGES:
                return cap
    return ""


# ---- cell builders ----------------------------------------------------------------

def _is_control(row: dict) -> bool:
    return (str(row.get("role") or "") == "control"
            or str(row.get("task") or "") in CONTROL_IDS)


def _code_cell(model: str, role: str, rows: list, stages: dict,
               sanity: dict) -> Cell:
    entry = _stage_entry(stages, model, role)
    cell = Cell(model=model, role=role, kind="code",
                stage=_stage_of(entry), moved_at=_moved_at(entry),
                control_green=bool(sanity.get("ok")))
    resolved_rows = []
    for r in rows:
        outcome, _ = eval_stats.classify(r)
        if r.get("minutes") is not None:
            try:
                cell.minutes.append(float(r["minutes"]))
            except (TypeError, ValueError):
                pass
        bucket = cell.tasks.setdefault(str(r.get("task") or ""), [0, 0])
        bucket[1] += 1                                # all trials count in pass^3's n
        if r.get("resolved"):
            resolved_rows.append(r)
            bucket[0] += 1
        if outcome == "resolved":
            cell.resolved += 1
            cell.scored.append((str(r.get("ts") or ""), 1.0))
        elif outcome == "unresolved":
            cell.scored.append((str(r.get("ts") or ""), 0.0))
        elif outcome == "infra":
            cell.infra_lost += 1
        elif outcome == "suspect":
            cell.suspect += 1
        elif outcome == "unknown":
            cell.unknown += 1
    cell.scored.sort(key=lambda item: item[0])
    cell.fair = len(cell.scored)
    # eval_economics' own formula: mean usd_marginal over the resolved trials
    # that carry a price - reused, not duplicated.
    cell.usd_per_passed = eval_economics._mean(resolved_rows, "usd_marginal")
    return cell


def _resolved_outcomes(rows) -> list:
    """outcomes.join() over an already-loaded list - the one shared join, so
    a re-predicted key counts once and a `shadow: true` replay row (a
    parallel ledger, not a live sample) never forms a cell. Rows already
    joined (prediction and outcome both set) pass through."""
    rows = [r for r in rows or [] if isinstance(r, dict)]
    merged = free_outcomes.join(rows)
    merged += [r for r in rows if r.get("id") is not None
               and r.get("outcome") is not None
               and r.get("prediction") is not None and not r.get("shadow")]
    return [m for m in merged
            if str(m.get("outcome") or "") in free_outcomes.SCORES]


def _outcome_cell(model: str, role: str, rows: list, stages: dict) -> Cell:
    entry = _stage_entry(stages, model, role)
    cell = Cell(model=model, role=role, kind="outcome",
                stage=_stage_of(entry), moved_at=_moved_at(entry))
    for r in rows:
        cell.scored.append((str(r.get("resolved_at") or r.get("at") or ""),
                            free_outcomes.SCORES[str(r["outcome"])]))
        if r.get("outcome") == "correct":
            cell.resolved += 1
    cell.scored.sort(key=lambda item: item[0])
    cell.fair = len(cell.scored)
    # The free lane's marginal cost is $0 by construction - a real 0.0, not a
    # missing price (eval_economics' "free is 0.0" convention).
    cell.usd_per_passed = 0.0 if cell.resolved else None
    return cell


def _fold_outcomes(cell: Cell, rows: list) -> None:
    """A (model, role) seen in both ledgers: outcome scores join the code
    cell's window; the cell reports both origins."""
    for r in rows:
        cell.scored.append((str(r.get("resolved_at") or r.get("at") or ""),
                            free_outcomes.SCORES[str(r["outcome"])]))
        if r.get("outcome") == "correct":
            cell.resolved += 1
    cell.scored.sort(key=lambda item: item[0])
    cell.fair = len(cell.scored)
    if cell.usd_per_passed is None and cell.resolved:
        cell.usd_per_passed = 0.0
    cell.kind = "code+outcome"


def build_matrix(evals_rows, outcomes_rows, ramp) -> Matrix:
    """The full grid: one Cell per (model, role) with data in either ledger,
    plus each config's grader-sanity verdict and the ramp cfg the
    recommendation floors come from."""
    stages, cfg = _ramp_parts(ramp)
    trial_rows = [r for r in (evals_rows or [])
                  if isinstance(r, dict) and r.get("config")]
    cells: dict[tuple, Cell] = {}
    controls: dict[str, dict] = {}
    for config in sorted({str(r["config"]) for r in trial_rows}):
        mine = [r for r in trial_rows if str(r["config"]) == config]
        sanity = eval_audit.grader_sanity([r for r in mine if _is_control(r)])
        controls[config] = sanity
        by_role: dict[str, list] = {}
        for r in mine:
            if not _is_control(r):
                by_role.setdefault(str(r.get("role") or "feature"),
                                   []).append(r)
        for role in sorted(by_role):
            cells[(config, role)] = _code_cell(config, role, by_role[role],
                                               stages, sanity)
    by_outcome: dict[tuple, list] = {}
    for r in _resolved_outcomes(outcomes_rows):
        role = str(r.get("workload") or "").strip()
        if not role:
            continue
        model = str(r.get("model") or r.get("provider") or "free")
        by_outcome.setdefault((model, role), []).append(r)
    for (model, role), rows in sorted(by_outcome.items()):
        existing = cells.get((model, role))
        if existing is None:
            cells[(model, role)] = _outcome_cell(model, role, rows, stages)
        else:
            _fold_outcomes(existing, rows)
    return Matrix(cells=list(cells.values()), cfg=cfg, controls=controls)


# ---- the recommendation ----------------------------------------------------------------

def _verdict(cell: Cell, matrix: Matrix, now: datetime) -> dict:
    """Spec section 5 for one cell: at most one stage step, never a skip,
    the ramp's own floors, max_stage caps and the 1-day cooldown."""
    cfg = matrix.cfg or {}
    try:
        min_samples = int(cfg.get("min_samples") or 10)
        window = int(cfg.get("window") or 30)
        promote_at = float(cfg.get("promote_at") or 0.85)
        demote_below = float(cfg.get("demote_below") or 0.60)
        cooldown_s = int(cfg.get("cooldown_s") or 86400)
    except (TypeError, ValueError):
        min_samples, window, promote_at, demote_below, cooldown_s = (
            10, 30, 0.85, 0.60, 86400)
    row = {"model": cell.model, "role": cell.role, "stage": cell.stage,
           "action": "hold", "to": None, "reasons": []}
    if cell.fair < MIN_FAIR_TRIALS:
        row["action"] = "insufficient"
        row["reasons"] = [f"{cell.fair} fair trial(s) under the "
                          f"{MIN_FAIR_TRIALS}-trial floor - the cell shows '-'"]
        return row
    items = cell.windowed(window)
    n = len(items)
    score = sum(s for _, s in items) / n if n else 0.0
    idx = free_ramp.STAGES.index(cell.stage)
    reasons: list[str] = []
    action, to = "hold", None
    if idx > 0 and n >= min_samples and score < demote_below:
        action, to = "demote", free_ramp.STAGES[idx - 1]
        reasons.append(f"precision {score:.0%} under the {demote_below:.0%} "
                       f"demote line over {n} samples")
    elif cell.stage == "advisory":
        if n < min_samples:
            reasons.append(f"{n} samples under min_samples {min_samples}")
        elif score < promote_at:
            reasons.append(f"precision {score:.0%} under promote_at "
                           f"{promote_at:.0%}")
        elif cell.kind != "outcome":
            # The code-role half of the bar: pass^3 on role-sized pinned
            # tasks with its Wilson lower bound, and the control pair green.
            if not cell.control_green:
                reasons.append("control pair not green - grader sanity failed "
                               "or the controls never ran")
            ph, phci = cell.pass_hat(matrix.k), cell.pass_hat_interval(matrix.k)
            if ph is None:
                reasons.append(f"no task has {matrix.k}+ trials - pass^"
                               f"{matrix.k} unmeasurable")
            else:
                if ph < PASS_HAT_BAR:
                    reasons.append(f"pass^{matrix.k} {ph:.0%} under "
                                   f"{PASS_HAT_BAR:.0%}")
                low = phci[0] if phci else 0.0
                if low <= PASS_HAT_LOWER_BAR:
                    reasons.append(f"pass^{matrix.k} Wilson lower bound "
                                   f"{low:.0%} not above {PASS_HAT_LOWER_BAR:.0%}")
        if not reasons:
            action, to = "promote", "gated"
            reasons.append(f"precision {score:.0%} over {n} samples clears "
                           f"the {promote_at:.0%} bar"
                           + (" (and the code-role pass^3/control gates)"
                              if cell.kind != "outcome" else ""))
    elif cell.stage == "gated":
        if n < window:
            reasons.append(f"{n} samples under the {window}-sample second window")
        elif score < promote_at:
            reasons.append(f"precision {score:.0%} under promote_at "
                           f"{promote_at:.0%} over the window")
        else:
            action, to = "promote", "autonomous"
            reasons.append(f"precision {score:.0%} holds over a full "
                           f"{window}-sample window")
            reasons.append("unverified here: zero out-of-scope edits and "
                           ">=80% reviewer acceptance on real work - confirm "
                           "both before acting on this")
    else:                                   # autonomous
        reasons.append("already at the top stage")
    if action == "promote":
        cap = _max_stage(cfg, cell.model, cell.role)
        if cap and free_ramp.STAGES.index(cap) < free_ramp.STAGES.index(to):
            action, to = "hold", None
            reasons = [f"max_stage {cap} caps the move - only a config edit "
                       "lifts it"]
    if action in ("promote", "demote") and cell.moved_at:
        age = _age_s(cell.moved_at, now)
        if age < cooldown_s:
            action, to = "hold", None
            reasons = [f"cooldown: last stage move {age / 3600:g}h ago under "
                       f"the {cooldown_s / 3600:g}h cooldown"]
    row["action"], row["to"], row["reasons"] = action, to, reasons
    return row


def recommend(matrix: Matrix) -> list:
    """promote | hold | demote | insufficient per cell - spec section 5's
    decision rules with the stated floors. A report for Robert: nothing here
    writes ramp.json or any policy file."""
    now = datetime.now().astimezone()
    return [_verdict(c, matrix, now)
            for c in sorted(matrix.cells, key=lambda c: (c.model, c.role))]


# ---- rendering --------------------------------------------------------------------------

def _pct(value) -> str:
    return "-" if value is None else f"{value:.0%}"


def _cell_label(cell: Cell, window: int) -> str:
    """The pivot-table cell text: score [CI] over the decision window, or "-"
    under the fair-trial floor."""
    if cell.fair < MIN_FAIR_TRIALS:
        return "-"
    score, ci = cell.score(window), cell.interval(window)
    if score is None:
        return "-"
    return (f"{score:.0%} [{ci[0]:.0%}-{ci[1]:.0%}]" if ci else f"{score:.0%}")


def render_markdown(matrix: Matrix, window: int | None = None) -> str:
    """The report: the model x role pivot (each cell = score [Wilson 95%] or
    "-"), a per-cell detail table, the control pair's state per config, then
    the stage recommendations with their reasons."""
    cfg = matrix.cfg or {}
    try:
        window = int(window if window is not None
                     else cfg.get("window") or 30)
    except (TypeError, ValueError):
        window = 30
    lines = [f"{HEAD_MARK} - model x role", ""]
    if not matrix.cells:
        lines.append("no eval trials or free outcomes yet - "
                     "`agentflow eval run` / a free sweep first")
        return "\n".join(lines)
    roles = matrix.roles
    lines.append("| model | " + " | ".join(roles) + " |")
    lines.append("|---|" + "---|" * len(roles))
    for model in matrix.models:
        cells = {c.role: c for c in matrix.cells if c.model == model}
        lines.append(f"| {model} | " + " | ".join(
            _cell_label(cells.get(r), window) if cells.get(r) else "-"
            for r in roles) + " |")
    lines += ["", f"cell = score [Wilson 95%] over the newest {window} fair "
                  "observations (pass@1 on eval trials, precision on free "
                  f"outcomes); '-' = under {MIN_FAIR_TRIALS} fair trials or no "
                  "data", "", "## Cells", "",
              "| model | role | kind | stage | fair | infra | suspect | "
              "unknown | pass@1 [95%] | pass^3 | med min | $/passed |",
              "|---|---|---|---|---|---|---|---|---|---|---|---|"]
    for cell in sorted(matrix.cells, key=lambda c: (c.model, c.role)):
        label = _cell_label(cell, window)
        ph = cell.pass_hat(matrix.k)
        med = "-" if cell.median_minutes is None else f"{cell.median_minutes:g}"
        usd = ("-" if cell.usd_per_passed is None
               else f"{cell.usd_per_passed:.4f}")
        lines.append(f"| {cell.model} | {cell.role} | {cell.kind} | "
                     f"{cell.stage} | {cell.fair} | {cell.infra_lost} | "
                     f"{cell.suspect} | {cell.unknown} | {label} | "
                     f"{_pct(ph)} | {med} | {usd} |")
    bad = {m: s for m, s in matrix.controls.items() if not s.get("ok")}
    if bad:
        lines += ["", "## Control pair", ""]
        for model, sanity in sorted(bad.items()):
            lines.append(f"- {model}: not green - "
                         + "; ".join(sanity.get("reasons") or []))
    lines += ["", "## Recommendations", "",
              "| model | role | stage | action | reasons |",
              "|---|---|---|---|---|"]
    for r in recommend(matrix):
        action = r["action"] + (f" -> {r['to']}" if r["to"] else "")
        lines.append(f"| {r['model']} | {r['role']} | {r['stage']} | "
                     f"{action} | {'; '.join(r['reasons'])} |")
    lines += ["", "a report, not a policy - one stage step per evaluation, "
                  "never a skip; max_stage caps and the 1-day cooldown hold "
                  "even when the numbers clear the bars."]
    return "\n".join(lines)
