"""Tiered dispatch escalation: a cheap-first start, then one lane up on a real miss.

Tiered_Dispatch_Escalation_Directive. The measured pattern (metaharness/darwin,
SWE-bench Lite, batch-verified) is cheap base attempt -> escalate on clean
failure -> frontier only for the residue: the same resolve rate at materially
lower cost. The queue's lanes already move downward on the ceiling rule (a
child may sit at or below its parent's lane); this module is the only upward
move, and it exists only while ``[dispatch.escalation]`` opts in - disabled is
byte-identical to today.

- **policy(table) / policy_for(settings)** - ``[dispatch.escalation]`` as a
  frozen Policy; absent or odd input is the off default.
- **first_lane(directive, policy, floors)** - the Model-row token a dispatch
  starts on: the family's measured floor when the family is allowlisted (and
  the floor was measured under this directive's agent), else the row the queue
  block already names - today's resolution untouched. Two rows are settled
  before the floor is ever read (``author_pin``): a stamped bump's own answer,
  and an author-set pin, which always wins - cheap-first applies only to
  row-less directives.
- **should_escalate(outcome, reason, tier_ups_so_far, policy)** - the
  graded-miss gate: ``unresolved`` only (eval_stats' "a real attempt the
  grader failed"), under the tier-up budget. infra/suspect/unknown carry no
  model signal and are refused outright; an infrastructure death never
  escalates. The review step's NEEDS_CHANGES counts as the graded
  unresolved for now; eval_stats hidden-check miss is the future stricter
  source for unresolved.
- **next_lane(lane)** - one rung up the order the lane rides; None at the
  top, so a top-lane miss stays Blocked exactly as today.

Pure: no file, git, config or ledger reads happen here. The two call sites -
service._launch_model at dispatch and review_step's send-back on a graded
miss - inject every value the functions need.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

from agentflow_core.domain.queue_state import ESCALATION_STAMP_RE

#: The lane orders a bump walks, cheapest first: the claude lane order of
#: docs/LANES.md, and the devin policy lanes (_launch_model's own precedence:
#: cheap_model -> default_model -> strong, the CLI's account default).
LANE_ORDERS = (
    ("haiku", "sonnet", "opus", "fable"),
    ("cheap", "default", "strong"),
)

_ORDERED = frozenset(lane for order in LANE_ORDERS for lane in order)

#: eval_stats' five outcomes: only "unresolved" is an escalation signal - the
#: run attempted and the grader failed it. The rest name infrastructure,
#: noise or absent signal; none may move a lane.
ESCALATABLE = "unresolved"
NON_SIGNALS = frozenset({"infra", "suspect", "unknown"})

#: The stamp the queue block carries: `| Escalated | <from> → <to> (<reason>) |`
#: as the field value and `... · Escalated <from> → <to> (<reason>)` in the
#: status log - the marker tier_ups_used and the daily report both count.
#: Only the verb's own line shape counts (the same regex queue_state.parse
#: requires before honoring the row): hand-typed text naming an escalation
#: spends nothing.
ESCALATED_LOG_RE = ESCALATION_STAMP_RE
_LOG_DATE_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})")


def _slug(text) -> str:
    return re.sub(r"[^a-z0-9]+", "-", str(text).lower()).strip("-")


@dataclass(frozen=True)
class Policy:
    """`[dispatch.escalation]` parsed: off by default, one tier-up per
    directive, no family allowlisted, measured floors required."""
    enabled: bool = False
    max_tier_ups: int = 1
    families: tuple[str, ...] = ()
    require_floor: bool = True


def policy(table) -> Policy:
    """The `[dispatch.escalation]` table as a Policy; {} or an odd shape is the
    off default - a missing section and an explicitly disabled one behave
    identically."""
    table = table if isinstance(table, dict) else {}
    try:
        max_ups = int(table.get("max_tier_ups", 1))
    except (TypeError, ValueError):
        max_ups = 1
    fams = table.get("families")
    if not isinstance(fams, (list, tuple)):
        fams = ()
    return Policy(enabled=bool(table.get("enabled", False)),
                  max_tier_ups=max(0, max_ups),
                  families=tuple(_slug(f) for f in fams if _slug(f)),
                  require_floor=bool(table.get("require_floor", True)))


def policy_for(settings) -> Policy:
    """[dispatch.escalation] off a loaded install settings - absent settings,
    or a dispatch table without the section, gives the off default."""
    dispatch = getattr(settings, "dispatch", None) or {}
    return policy(dispatch.get("escalation") if isinstance(dispatch, dict) else None)


def _field(directive, *names):
    """The first non-None of `names` on a dict or an object - whichever shape
    the caller's directive record takes."""
    for name in names:
        value = directive.get(name) if isinstance(directive, dict) \
            else getattr(directive, name, None)
        if value is not None:
            return value
    return None


def family_of(directive_file, families) -> str | None:
    """eval_ladder.live_by_family's join: the longest family name that prefixes
    the directive filename's slug ("Small_Fix_X_Directive.md" -> "small-fix").
    None when no known family prefixes it - there is no better join today."""
    slug = _slug(Path(str(directive_file or "")).stem)
    fams = sorted({_slug(f) for f in families or () if _slug(f)},
                  key=len, reverse=True)
    return next((f for f in fams if slug.startswith(f"{f}-")), None)


def _same_agent(floor_agent: str, assigned_to) -> bool:
    """Does a floor measured under `floor_agent` apply to this assignee? A
    "claude" floor covers claude-laptop/-cloud/-review-any, "devin" the devin
    forms; a floor under another agent is not evidence for this lane."""
    base = str(assigned_to or "").split("-", 1)[0]
    return bool(base) and base == str(floor_agent or "")


def _order_bottom(assigned_to) -> str | None:
    """The cheapest lane of the order this agent kind rides - the
    require_floor=false start. None for an agent on no order."""
    base = str(assigned_to or "").split("-", 1)[0]
    return {"claude": LANE_ORDERS[0][0], "devin": LANE_ORDERS[1][0]}.get(base)


def author_pin(directive) -> bool:
    """Is the `Model` row the author's own pin rather than the policy's?

    ``stamp_escalation`` is the only write a row ever gets through tooling and
    it writes the `Escalated` stamp beside it - and the parser honors that
    stamp only beside the verb's own status-log line (queue_state._stamped),
    so a row carrying no provenanced stamp was set by hand (or by the spawn
    verb at create()). The pin always wins: cheap-first applies only to
    row-less directives, and the bump never moves a pin (a graded miss must
    not ride a pinned "opus" up to "fable")."""
    return bool(_field(directive, "model")) and not _field(directive, "escalated")


def first_lane(directive, policy: Policy, floors) -> str | None:
    """The Model-row token this dispatch starts on.

    A measured floor applies when the family is allowlisted AND the floor was
    measured under this directive's agent ("claude:haiku" cheap-starts only a
    claude row). With require_floor = false an allowlisted family that has no
    floor starts at its agent order's bottom ("haiku"/"cheap") instead - the
    caller translates the lane name into a row value. Every other directive
    keeps the lane its queue block already names, which is exactly today's
    behaviour; a disabled policy returns the row untouched.

    Two states are settled before the floor is read at all. An `Escalated`
    stamp marks the row - or its absence (the devin "strong" lane carries
    none) - as the bump's own answer: returning the floor here would requeue
    the retry on the lane it already missed under while the report counts a
    bump that never ran. And an unstamped row is the author's pin, which the
    policy never overrides.
    """
    row = _field(directive, "model")
    if not (policy and policy.enabled):
        return row
    if _field(directive, "escalated") or author_pin(directive):
        return row
    fam = family_of(_field(directive, "file", "filename"),
                    (*policy.families, *(floors or {}).keys()))
    if fam is None or fam not in policy.families:
        return row
    cfg = str((floors or {}).get(fam) or "")
    agent, _, rest = cfg.partition(":")
    token = rest.split(":", 1)[0]
    if token and _same_agent(agent, _field(directive, "assigned_to")):
        return token
    if policy.require_floor:
        return row
    return _order_bottom(_field(directive, "assigned_to")) or row


def should_escalate(outcome, reason, tier_ups_so_far: int, policy: Policy) -> bool:
    """The graded-miss gate. Only "unresolved" - a real attempt the grader
    failed - moves a lane up, and only while the tier-up budget lasts.
    infra/suspect/unknown say nothing about the model (an infrastructure death
    never escalates); resolved needs nothing. `reason` is the stamp's text,
    not a second gate."""
    if not (policy and policy.enabled):
        return False
    if str(outcome or "").lower() != ESCALATABLE:
        return False
    return int(tier_ups_so_far or 0) < int(policy.max_tier_ups)


def next_lane(lane: str | None) -> str | None:
    """One rung up the lane order `lane` rides; None at the top (a top-lane
    miss stays Blocked, exactly as today) or off every order."""
    for order in LANE_ORDERS:
        if lane in order:
            idx = order.index(lane)
            return order[idx + 1] if idx + 1 < len(order) else None
    return None


def lane_of_row(model, kind, assigned_to, *, row_to_lane=None, kind_lane=None,
                default_lane=None, run_lane=None, run_model=None):
    """The lane a run rides, as an order member the bump can step from.

    A run record's own `lane` wins when it names an order member - the ground
    truth of what ran (a claude run records its lane name; a policy-lane devin
    run records cheap/default/strong). Else a `Model` row or the recorded
    model resolves through row_to_lane (claude lane names and listed slugs,
    the devin slugs config maps to cheap/default). An unrowed claude rides
    kind_lane or the install default; an unrowed devin is "strong". None = an
    explicit pin no order can place - a deliberate choice the bump never
    overrides."""
    if run_lane in _ORDERED:
        return str(run_lane)
    token = model or run_model
    if token:
        maps = row_to_lane or {}
        return maps.get(str(token)) or maps.get(str(token).lower())
    if str(assigned_to or "").startswith("claude"):
        return kind_lane or default_lane
    return "strong"


def tier_ups_used(log) -> int:
    """How many lane bumps this directive already spent - the `Escalated`
    stamp lines its queue-block status log carries. Only the verb's own line
    counts (the escalation actor's stamped entries): hand-typed text naming
    an escalation never spends the budget."""
    return sum(1 for entry in log or () if ESCALATED_LOG_RE.search(str(entry)))


def stamp_text(lane_from: str, lane_to: str, reason: str) -> str:
    """The `| Escalated |` row's value - "<from> → <to> (<reason>)", collapsed
    to one table-cell-safe line."""
    reason = " ".join(str(reason or "").split()).replace("|", "/")
    return f"{lane_from} → {lane_to} ({reason})"


def log_line(lane_from, lane_to, reason, *, actor, now) -> str:
    """The status-log entry the stamp writes - the same marker tier_ups_used
    and the daily report count."""
    return f"{now} · {actor} · Escalated {stamp_text(lane_from, lane_to, reason)}"


def escalated_state(state, *, model, stamp, log_entry):
    """The queue state after one stamp: `| Model |` at the bumped lane (None
    removes the row - the strong lane carries none), `| Escalated |` at the
    bump text, one log line appended. dataclasses-agnostic: the caller hands
    back whatever QueueState it read."""
    import dataclasses
    return dataclasses.replace(
        state, model=model, escalated=stamp,
        log=tuple(state.log or ()) + (log_entry,))


def measured_floors(records=None, families=None) -> dict[str, str]:
    """{family: floor config} - eval_ladder's answer for every family with a
    measured floor, kept as the raw "agent:model[:type[:persona]]" config
    string so first_lane can check the floor's agent against the directive's."""
    from agentflow_loop import eval_ladder, eval_report
    if records is None:
        records = eval_report._eval_records()
    if families is None:
        families = eval_ladder.task_families()
    out = {}
    for fam, rungs in eval_ladder.ladder(records, families=families).items():
        fl = eval_ladder.floor(rungs)
        if fl:
            out[fam] = fl
    return out


# ---- the daily report's escalation lines -------------------------------------


def _is_stamp(entry, since: str | None) -> bool:
    """Is this status-log line an Escalated stamp inside the window?"""
    text = str(entry)
    if ESCALATED_LOG_RE.search(text) is None:
        return False
    day = _LOG_DATE_RE.match(text)
    return bool(day) and (not since or day.group(1) >= str(since))


def _queue_log_scan(workspace_root):
    """(repo, filename, status-log) per queue-blocked directive in the
    workspace - the stamped Escalated lines the report counts. Protected
    repos are excluded the way every sweep excludes them."""
    from directive_queue_mcp import config as qconfig, scanner, store
    root = Path(workspace_root) if workspace_root else qconfig.WORKSPACE_ROOT
    out = []
    for repo in scanner.discover_repos(root):
        if repo.name in qconfig.PROTECTED_REPOS:
            continue
        for path in scanner.discover_directive_files(repo):
            state = store.read_state(path)
            if state is not None:
                out.append((repo.name, scanner.queue_name(path),
                            tuple(state.log or ())))
    return out


def _floor_first(live_rows, fam: str, floor_cfg: str) -> set[tuple[str, str]]:
    """(repo, directive) set of 7d dispatches that ran the family's measured
    floor config - eval_ladder.live_config's own naming, compared against the
    config's agent:model prefix (a type/persona tail is the scaffold, not the
    model)."""
    from agentflow_loop import eval_ladder
    short = ":".join(str(floor_cfg).split(":")[:2])
    out = set()
    for row in live_rows or ():
        if family_of(str(row.get("directive") or ""), (fam,)) != fam:
            continue
        if eval_ladder.live_config(row) == short:
            out.add((str(row.get("repo") or ""), str(row.get("directive") or "")))
    return out


def _saved(rungs, attempts: int) -> float | None:
    """attempts x (frontier - floor) at the ladder's measured $/resolve;
    "frontier" is the family's costliest priced config. None when either end
    is unmeasured or nothing ran cheap-first - an estimate is reported, a
    guess is not."""
    if not rungs or not attempts:
        return None
    from agentflow_loop import eval_ladder
    fl = eval_ladder.floor(rungs)
    rung = next((r for r in rungs if r["config"] == fl), None)
    priced = [r for r in rungs if r.get("cost_per_resolved") is not None]
    if rung is None or not priced or rung.get("cost_per_resolved") is None:
        return None
    return max(0.0, (priced[-1]["cost_per_resolved"]
                     - rung["cost_per_resolved"]) * attempts)


def daily_escalations(seams, live_rows, since: str, *, workspace_root=None
                      ) -> tuple[str, ...]:
    """The daily report's escalation lines: one per family that saw a stamped
    bump or a floor-first dispatch in the window - the stamped count, the
    floor-first count, and the est. cost saved vs "frontier first" at the
    ladder's measured $/resolve. Every stamped directive also counts as a
    floor-first dispatch: the bump is proof the run went cheap-first."""
    from agentflow_loop import eval_ladder, eval_report
    records_fn = getattr(seams, "eval_records", None) or eval_report._eval_records
    fams_fn = getattr(seams, "eval_families", None) or eval_ladder.task_families
    scan_fn = getattr(seams, "escalation_scan", None) or _queue_log_scan
    fams = fams_fn() or {}
    records = records_fn() or ()
    lad = eval_ladder.ladder(records, families=fams)
    names = tuple(dict.fromkeys([*fams.values(), *lad.keys()]))
    stamped: dict[str, set] = {}
    for repo, file, log in scan_fn(workspace_root) or ():
        fam = family_of(file, names)
        if fam is not None and any(_is_stamp(e, since) for e in log or ()):
            stamped.setdefault(fam, set()).add((str(repo), str(file)))
    floors = measured_floors(records, fams)
    floor_first = {fam: _floor_first(live_rows, fam, cfg)
                   for fam, cfg in floors.items()}
    lines = []
    for fam in sorted(set(stamped) | {f for f, s in floor_first.items() if s}):
        ran_floor = (stamped.get(fam) or set()) | floor_first.get(fam, set())
        saved = _saved(lad.get(fam) or (), len(ran_floor))
        tail = (f" - est. saved ${saved:.4f} vs frontier-first"
                if saved is not None else " - frontier/floor cost unmeasured")
        lines.append(f"{fam}: {len(stamped.get(fam) or ())} escalation(s), "
                     f"{len(ran_floor)} floor-first dispatch(es) (7d){tail}")
    return tuple(lines)
