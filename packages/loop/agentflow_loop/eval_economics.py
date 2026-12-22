"""Eval economics: `agentflow eval economics` - dollars and quota per passed
task, per configuration and task size, plus a recommended routing table
(docs/superpowers/specs/2026-09-25-model-economics.md §3, §6 item 3).

Read-only over evals.jsonl: it never launches a trial and never writes anywhere
a dispatch path reads - the routing table is a recommendation for Robert to act
on by hand, not a policy (_launch_model and the backlog policy file are
untouched).

Judgment calls the spec leaves open - constants, documented, Robert can move:

- SMALL_MAX_MINUTES: task.toml carries no small/medium label, so the per-size
  view buckets on `human_minutes`: <= this is "small", else "medium". A task
  missing from tasks_by_id (the report ran against trials of tasks since
  dropped, or a hand-written fixture) lands in "unknown".
- ROUTING_FLOOR: a configuration is only eligible as a group's recommended
  config once it has at least this many resolved trials inside that group.
- Routing rows group by the task's `family` when task.toml names one, else by
  the size bucket above (today's harvested tasks all write family = "").
- "Free" in the tie-break: the config's agent is a free-lane agent
  (runner.FREE_AGENTS - aider*) or its resolved trials all priced at $0
  marginal.

Cost semantics (eval_run.Trial / evals.jsonl fields, Eval_Harness_Adapter):

- $ per passed task (marginal) = the mean of `usd_marginal` over the bucket's
  resolved trials that carry a figure - unresolved trials never enter the
  average, and a resolved trial with no price leaves the mean computed over the
  priced remainder with `cost_unknown` counting the gap (a free trial's 0.0 is
  a real price, never confused with a missing one). None when nothing resolved
  or no resolved trial is priced.
- quota % per passed task = the same mean over `quota_pct`.
- $ per passed task (fully loaded) = marginal + monthly_price / tasks the plan
  finished in the reporting window, per spec §3 - computed only when the
  config's subscription price is set in `[economics]` AND every resolved trial
  in the bucket names the same install (one install = one personal-or-team
  plan; the spec never mixes them, and `account_label` corroborates which
  account paid). Otherwise the literal string "unset" (§8.1) - never 0, never a
  guessed default. The amortization denominator counts resolved trials of the
  same subscription kind on that same install across the whole loaded file -
  "tasks that plan finished that month", with the (optionally --since-bounded)
  loaded file standing in for the month. Configs with no subscription (aider
  and friends) amortize nothing: fully loaded = marginal.
"""

from __future__ import annotations

import json
import tomllib
from pathlib import Path

from agentflow_loop import eval_stats, eval_tasks

#: human_minutes <= this reads "small", else "medium". A judgment call, not a
#: spec-given number - move it here if Robert draws the line elsewhere.
SMALL_MAX_MINUTES = 15.0

#: a config needs this many resolved trials inside a routing group before it is
#: eligible to be the group's recommendation. Documented, not spec-given.
ROUTING_FLOOR = 3

UNSET = "unset"


def _size_of(task: dict | None) -> str:
    """small | medium | unknown for one task.toml dict (None = task not found)."""
    minutes = (task or {}).get("human_minutes")
    if not isinstance(minutes, (int, float)) or isinstance(minutes, bool):
        return "unknown"
    return "small" if minutes <= SMALL_MAX_MINUTES else "medium"


def _group_of(task: dict | None) -> str:
    """The routing row a task belongs to: its family, else its size bucket."""
    return str((task or {}).get("family") or "") or _size_of(task)


def _subscription_key(config: str) -> str | None:
    """The [economics] price a config's agent draws on: devin* configs consume
    the install's Devin plan, claude* its Claude plan; anything else (aider,
    tobor, ...) has no subscription to amortize."""
    agent = str(config).split(":", 1)[0]
    for prefix, key in (("devin", "devin_monthly_usd"),
                        ("claude", "claude_monthly_usd")):
        if agent.startswith(prefix):
            return key
    return None


def _mean(rows: list[dict], field: str) -> float | None:
    """Mean of `field` over rows carrying a non-null value; None when none do."""
    values = [float(r[field]) for r in rows if r.get(field) is not None]
    return round(sum(values) / len(values), 6) if values else None


def _is_free(config: str, rows: list[dict]) -> bool:
    """The tie-break's "free configuration": a free-lane agent (aider*), or a
    config whose resolved trials all priced at exactly $0 marginal."""
    try:
        from directive_queue_mcp import runner
        free_agents = runner.FREE_AGENTS
    except Exception:                                                    # noqa: BLE001
        free_agents = ("aider",)
    if str(config).split(":", 1)[0] in free_agents:
        return True
    priced = [r for r in rows if r.get("resolved") and r.get("usd_marginal") is not None]
    return bool(priced) and all(float(r["usd_marginal"]) == 0.0 for r in priced)


def _plan_resolved(records: list[dict], install: str, key: str) -> int:
    """Resolved trials of the same subscription on the same install across the
    whole loaded file - "tasks that plan finished that month" (spec §3), the
    loaded window standing in for the month."""
    return sum(1 for r in records
               if r.get("resolved") and r.get("install") == install
               and _subscription_key(str(r.get("config") or "")) == key)


def _loaded(resolved_rows: list[dict], records: list[dict], config: str,
            economics: dict) -> float | str | None:
    """Fully loaded $ per passed task for one bucket: the marginal mean plus the
    amortized subscription share. "unset" (spec §8.1) whenever it cannot be
    honestly computed: the price unset, installs missing or mixed across plans,
    or the marginal component unknown. None when nothing resolved."""
    if not resolved_rows:
        return None
    key = _subscription_key(config)
    marginal = _mean(resolved_rows, "usd_marginal")
    if key is None:
        return marginal                      # no subscription to amortize
    price = (economics or {}).get(key)
    installs = {r.get("install") for r in resolved_rows}
    if price is None or marginal is None or len(installs) != 1 or None in installs:
        return UNSET
    finished = _plan_resolved(records, next(iter(installs)), key)
    if not finished:
        return UNSET
    return round(marginal + float(price) / finished, 6)


def _failures(rows: list[dict]) -> dict[str, int]:
    """Failure causes for the bucket's non-resolved trials, grouped by
    eval_stats.classify's reason (the refused/timeout/no_diff/died/unresolved/
    unknown outcomes - Trial carries no dedicated cause field, `note`+`exit`+
    `refused` are what classify reads)."""
    out: dict[str, int] = {}
    for r in rows:
        if r.get("resolved"):
            continue
        outcome, reason = eval_stats.classify(r)
        label = reason if outcome == "infra" else outcome
        out[label] = out.get(label, 0) + 1
    return out


def _bucket(rows: list[dict], config: str, records: list[dict],
            economics: dict, size: str | None = None) -> dict:
    """The §3 metrics for one bucket of trials (a config, or a config x size).
    tasks/trials/resolved, pass@1 and median minutes come from
    eval_stats.summarize's own Summary rather than being re-derived here -
    pass@1 is the fair view (resolved / fair trials), the same headline
    `eval results` prints."""
    resolved_rows = [r for r in rows if r.get("resolved")]
    s = eval_stats.summarize(rows)[0]
    d = s.as_dict()
    out = {"config": config,
           "tasks": s.tasks, "trials": s.trials, "resolved": s.resolved,
           "pass_at_1": d["fair_pass@1"],
           "usd_per_passed": _mean(resolved_rows, "usd_marginal"),
           "usd_per_passed_loaded": _loaded(resolved_rows, records, config, economics),
           "quota_per_passed": _mean(resolved_rows, "quota_pct"),
           "median_minutes": d["median_minutes"],
           "cost_unknown": sum(1 for r in resolved_rows
                               if r.get("usd_marginal") is None),
           "failures": _failures(rows)}
    if size is not None:
        out["size"] = size
    return out


def by_config(records: list[dict], economics: dict | None = None) -> dict[str, dict]:
    """One metrics entry per `config` string in evals.jsonl."""
    econ = economics or {}
    out: dict[str, dict] = {}
    for config in sorted({r["config"] for r in records}):
        rows = [r for r in records if r["config"] == config]
        out[config] = _bucket(rows, config, records, econ)
    return out


def by_config_and_size(records: list[dict], tasks_by_id: dict[str, dict],
                       economics: dict | None = None) -> dict[tuple[str, str], dict]:
    """The same metrics bucketed by (config, task size) - size from the task's
    human_minutes against SMALL_MAX_MINUTES ("unknown" when the task is not in
    tasks_by_id)."""
    econ = economics or {}
    buckets: dict[tuple[str, str], list[dict]] = {}
    for r in records:
        key = (r["config"], _size_of(tasks_by_id.get(r.get("task"))))
        buckets.setdefault(key, []).append(r)
    return {key: _bucket(rows, key[0], records, econ, size=key[1])
            for key, rows in sorted(buckets.items())}


def routing(records: list[dict], tasks_by_id: dict[str, dict],
            floor: int = ROUTING_FLOOR) -> list[dict]:
    """The recommended config per task kind (family where task.toml names one,
    else the size bucket): the cheapest $-per-passed-task among configs with at
    least `floor` resolved trials in the group, ties broken toward the free
    configuration (free lane or $0-marginal), then alphabetically. A report,
    not a policy - nothing here feeds _launch_model or any dispatch path."""
    groups: dict[str, dict[str, list[dict]]] = {}
    for r in records:
        group = _group_of(tasks_by_id.get(r.get("task")))
        groups.setdefault(group, {}).setdefault(r["config"], []).append(r)
    out = []
    for group in sorted(groups):
        best = None
        for config in sorted(groups[group]):
            rows = groups[group][config]
            resolved_rows = [r for r in rows if r.get("resolved")]
            marginal = _mean(resolved_rows, "usd_marginal")
            if len(resolved_rows) < floor or marginal is None:
                continue
            cand = (marginal, 0 if _is_free(config, rows) else 1, config,
                    len(resolved_rows))
            if best is None or cand < best[0]:
                best = (cand, {"group": group, "config": config,
                               "usd_per_passed": marginal,
                               "resolved": len(resolved_rows)})
        if best is None:
            out.append({"group": group, "config": None, "usd_per_passed": None,
                        "resolved": 0,
                        "note": f"no config reached {floor} resolved trials with "
                                "a known marginal cost"})
        else:
            out.append(best[1])
    return out


def _tasks_by_id(tasks_dir: Path | None = None) -> dict[str, dict]:
    """task id -> its task.toml dict (id, human_minutes, family, ...), read from
    docs/evals/tasks under the repo root. Only task.toml is parsed - a task
    whose check.toml is malformed still contributes its size and family."""
    if tasks_dir is None:
        from agentflow_loop.config import REPO_ROOT
        tasks_dir = Path(REPO_ROOT) / eval_tasks.TASKS_DIR
    out = {}
    for path in sorted(Path(tasks_dir).glob("*/task.toml")):
        try:
            with open(path, "rb") as fh:
                task = tomllib.load(fh)
        except (OSError, tomllib.TOMLDecodeError):
            continue
        if task.get("id"):
            out[task["id"]] = task
    return out


def _economics() -> dict:
    """The [economics] table, {} when no config loads - the report still runs,
    the fully loaded column just reads "unset" everywhere (spec §8.1)."""
    from agentflow_loop import eval_run
    settings = eval_run._settings()
    return dict(getattr(settings, "economics", None) or {})


def _fmt_usd(value) -> str:
    if value is None:
        return "-"
    if isinstance(value, str):
        return value                                    # "unset"
    return f"{value:.4f}"


def report_text(per_size: dict[tuple[str, str], dict],
                route: list[dict]) -> str:
    """The plain-text view: one table of (config, task size) -> pass@1, $/passed
    marginal, $/passed fully loaded (or "unset"), quota%/passed, median
    minutes; the per-config failure causes; then the routing table."""
    if not per_size:
        return "no eval trials yet - `agentflow eval run`"
    lines = [f"{'config':30} {'size':7} {'pass@1':>6} {'$/pass':>8} "
             f"{'$/pass full':>11} {'quota%/pass':>11} {'med min':>7}"]
    for (config, size), row in per_size.items():
        p1 = "-" if row["pass_at_1"] is None else f"{row['pass_at_1']:.0%}"
        med = "-" if row["median_minutes"] is None else f"{row['median_minutes']:g}"
        quota = ("-" if row["quota_per_passed"] is None
                 else f"{row['quota_per_passed']:.2f}")
        lines.append(f"{config[:30]:30} {size:7} {p1:>6} "
                     f"{_fmt_usd(row['usd_per_passed']):>8} "
                     f"{_fmt_usd(row['usd_per_passed_loaded']):>11} "
                     f"{quota:>11} {med:>7}")
    causes = {c: row["failures"] for (c, _), row in per_size.items() if row["failures"]}
    if causes:
        lines.append("failure causes (non-resolved trials, by config): "
                     + "; ".join(f"{c}: " + ", ".join(f"{k}={n}" for k, n in sorted(v.items()))
                                 for c, v in sorted(causes.items())))
    lines.append(f"routing (family where a task names one, else the size bucket; "
                 f"a config needs >= {ROUTING_FLOOR} resolved trials in the group, "
                 "ties break toward the free lane; a recommendation for Robert, "
                 "not wired into dispatch):")
    for row in route:
        if row["config"] is None:
            lines.append(f"  {row['group']:20} -> -  ({row['note']})")
        else:
            lines.append(f"  {row['group']:20} -> {row['config']:28} "
                         f"${row['usd_per_passed']:.4f}/passed, "
                         f"{row['resolved']} resolved")
    return "\n".join(lines)


def main(args) -> int:
    records = eval_stats.load(eval_stats._evals_file(args))
    since = getattr(args, "since", None)
    if since:
        # the same YYYY-MM-DD prefix cut eval rows/scorecard apply, on the
        # trial's own "ts" stamp
        records = [r for r in records if str(r.get("ts") or "")[:10] >= since]
    econ = _economics()
    tasks = _tasks_by_id()
    per_config = by_config(records, econ)
    per_size = by_config_and_size(records, tasks, econ)
    route = routing(records, tasks)
    if args.json:
        print(json.dumps({"by_config": per_config,
                          "by_config_and_size": list(per_size.values()),
                          "routing": route},
                         indent=2))
    else:
        print(report_text(per_size, route))
    return 0
