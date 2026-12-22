"""Fine-tune readiness gauge: `agentflow eval readiness` - READY only when all
four checks pass.

docs/superpowers/specs/2026-09-25-model-economics.md §7b. A gauge before any
spend: a LoRA fine-tune is real money and real complexity, so it starts only
once the data says the remaining failures are about skill, not about the
harness tripping the run before it got a fair shot. Until the gauge says
READY, §7a (lessons in the prompt) and harness fixes are the work.

Inputs are the two exported ledgers, never a live re-derivation - the same
decision lessons.py already made: `silver.rows()` walks git and sessions.db
per attempt (real cost), while reading `<state_dir>/evals/silver.jsonl` and
`<state_dir>/evals/evals.jsonl` is cheap, so this command is safe to run
often. A missing or empty export is reported explicitly and FAILS the check
it would have fed - absence is never a pass by omission.

The four checks (the spec gives no numbers; the thresholds are THIS
DIRECTIVE's documented defaults - Finetune_Readiness_Gauge_Directive §2 - and
a future directive may move them):

1. trajectories: silver rows carrying a session_id (a full Devin session) that
   are merged-after-review (`outcome == "review" and accepted is True`).
   Target TRAJECTORY_TARGET = 300 overall.
2. directive kind: those same rows bucketed by "directive kind". The spec
   names no kind taxonomy and silver rows carry no kind field, so the bucketing
   is this directive's own coarse proxy: the first `packages/<name>` token in
   the row's `sandbox_needs` list (the package the run most concretely touched),
   else "unclassified". It is not a claim of precision. Target KIND_TARGET =
   at least one kind with >= 100 - and "unclassified" is the no-token
   fallback, not a kind a fine-tune could target, so it never satisfies it.
3. eval health: the most recent stage-A batch in evals.jsonl (configs are
   model_sweep.STAGES["A"]'s own - imported, never re-listed) completed with
   no harness failures: every trial resolved, or failed as a fair capability
   miss (eval_stats.classify -> "unresolved"). "infra", "suspect" and
   "unknown" trials are all unhealthy - a trial that cannot be shown to have
   run clean never counts as healthy. No stage-A trials at all is UNHEALTHY:
   "no stage-A run recorded yet". A "batch" is the trials sharing the most
   recent `ts` calendar date - evals.jsonl carries no run id, so the date is
   the coarse proxy this directive chose.
4. remaining-failure share: over the same most recent stage-A batch (plus any
   trial whose config names a §7a lessons experiment - no such naming
   convention exists on this base yet, so today that set is empty and the
   report says so), the share of classifiable non-resolved trials that are
   skill-shaped: skill / (skill + harness), where unresolved -> skill and
   infra/suspect -> harness (a suspect run produced nothing the grader could
   judge - the trial never got a fair shot, so it sits with the harness
   deaths). Trials classified "unknown" sit in neither bucket and are reported
   separately. READY needs the share > SKILL_SHARE_MIN = 0.5 - again this
   directive's own threshold; the spec gives no number. `None` (nothing to
   score) never passes.

The silver-row label mix (check 2 of the report, informational - it does not
gate `ready`) maps scorecard.CAUSES names to accepted / died-skill /
died-harness / unknown exactly as the directive decided them; no second
vocabulary is invented.
"""

from __future__ import annotations

import json
import re
from dataclasses import asdict, dataclass, field
from pathlib import Path

from agentflow_loop import eval_stats, model_sweep, scorecard

#: This directive's own documented defaults - the spec names no numbers
#: (Finetune_Readiness_Gauge_Directive §2-§3: say so plainly, never invent
#: silently).
TRAJECTORY_TARGET = 300
KIND_TARGET = 100
SKILL_SHARE_MIN = 0.5

#: died-harness = every scorecard.CAUSES name except tests_failed - the whole
#: environment/infrastructure vocabulary (refused, process_died, stalled,
#: conflict, uncommitted, unverified_report, resume_cap, budget). died-skill =
#: tests_failed plus scorecard.OTHER ("other" - a run that failed on its own
#: work). Names are reused, never duplicated.
SKILL_CAUSES = frozenset({"tests_failed", scorecard.OTHER})
HARNESS_CAUSES = frozenset(name for name, _ in scorecard.CAUSES) - {"tests_failed"}

#: eval_stats.classify outcomes mapped onto the same split. "infra" is the
#: harness taxonomy outright; "suspect" (exit 0 under 3 min, f2p 0, no diff)
#: means the trial never got a fair shot, so it sits with the harness deaths.
_TRIAL_LABEL = {"unresolved": "died-skill", "infra": "died-harness",
                "suspect": "died-harness", "unknown": "unknown"}

_PACKAGE_RE = re.compile(r"packages/([A-Za-z0-9_-]+)")
UNCLASSIFIED = "unclassified"

#: How a §7a lessons-experiment trial would name itself. Lessons_In_Prompt is
#: merged but its with/without-lessons experiment never ran, so no convention
#: exists on this base - the read is a plain substring on the config string
#: (e.g. a future `devin:swe-2-high+lessons`), and the report says when it
#: found none.
LESSONS_HINT = "lessons"

SILVER_FILE = "silver.jsonl"


@dataclass
class Readiness:
    trajectories: int = 0
    by_kind: dict = field(default_factory=dict)
    label_mix: dict = field(default_factory=dict)
    eval_health: bool = False
    eval_health_reason: str = ""
    skill_share: float | None = None
    ready: bool = False
    #: Which trials fed skill_share - the directive requires the gauge to "say
    #: so" when the §7a experiment contributed nothing (no such naming
    #: convention exists on this base yet).
    skill_share_basis: str = ""

    def as_dict(self) -> dict:
        return asdict(self)


def default_paths() -> tuple[Path, Path]:
    """(silver.jsonl, evals.jsonl), resolved the way `agentflow eval rows` and
    `eval results` resolve their defaults."""
    from agentflow_loop import eval_run
    base = eval_run._state_dir() / "evals"
    return base / SILVER_FILE, base / eval_run.EVALS_FILE


def _read_jsonl(path: Path) -> list[dict]:
    """The exported dict rows, or [] - a missing or empty file reads as no
    data, never an error (the caller fails the check itself). Past
    eval_run.LEDGER_MALFORMED_MAX unparseable lines the export is corrupt, not
    noisy: raises RunError instead of silently under-counting."""
    from agentflow_loop import eval_run
    return [row for row in eval_run.read_ledger(path) if isinstance(row, dict)]


def _kind_of(row: dict) -> str:
    """This directive's bucketing rule: the first `packages/<name>` token in
    the row's sandbox_needs rules, else "unclassified"."""
    for rule in row.get("sandbox_needs") or []:
        match = _PACKAGE_RE.search(str(rule))
        if match:
            return f"packages/{match.group(1)}"
    return UNCLASSIFIED


def _label_of(row: dict) -> str:
    """accepted / died-skill / died-harness / unknown for one silver row -
    the directive's decided mapping over scorecard.CAUSES names."""
    outcome, accepted = row.get("outcome"), row.get("accepted")
    if outcome == "review":
        if accepted is True:
            return "accepted"
        if accepted is False:
            return "died-skill"            # reached Review, sent back
        return "unknown"                   # review still pending
    if outcome in ("blocked", "killed"):
        cause = row.get("cause")
        if cause in SKILL_CAUSES:
            return "died-skill"
        if cause in HARNESS_CAUSES:
            return "died-harness"
    return "unknown"


def _stage_a_matchers() -> list:
    """Stage-A membership as predicates over a trial's `config` string, built
    from model_sweep.STAGES["A"] - imported, never re-listed. A literal
    {"config": ...} entry matches exactly, except the "{free}" OpenRouter
    placeholder, which the sweep resolves to `aider:openrouter/<slug>` at plan
    time - that entry matches by prefix. Selector entries ({"select": ...})
    carry no config string; stage A has none today."""
    matchers = []
    for entry in model_sweep.STAGES["A"]:
        config = entry.get("config")
        if not config:
            continue
        if "{free}" in config:
            prefix = config.split("{free}", 1)[0]
            matchers.append(lambda c, p=prefix: c.startswith(p))
        else:
            matchers.append(lambda c, wanted=config: c == wanted)
    return matchers


def _is_lessons_trial(rec: dict) -> bool:
    """A trial tagged as a §7a lessons experiment. No naming convention exists
    on this base yet (the experiment never ran): the read is a `lessons`
    substring on the config string."""
    return LESSONS_HINT in str(rec.get("config") or "").lower()


def _latest_batch(trials: list[dict]) -> tuple[str, list[dict]]:
    """(batch key, trials) for the most recent stage-A run - the trials
    sharing the latest `ts` calendar date (evals.jsonl has no run id, so the
    date is this directive's coarse proxy). A trial with no `ts` buckets under
    "", which only ever wins when every trial lacks one."""
    dated = [str(r.get("ts") or "")[:10] for r in trials]
    latest = max(dated)
    return latest, [r for r, d in zip(trials, dated) if d == latest]


def readiness(silver_path, evals_path) -> Readiness:
    """The four §7b checks over the exported files only - never a live
    silver.rows()/git/sessions.db call."""
    rows = _read_jsonl(Path(silver_path))
    records = eval_stats.load(Path(evals_path))
    out = Readiness()

    # Checks 1-2: trajectories + the label mix over every silver row.
    label_mix = {"accepted": 0, "died-skill": 0, "died-harness": 0, "unknown": 0}
    by_kind: dict[str, int] = {}
    trajectories = 0
    for row in rows:
        label_mix[_label_of(row)] += 1
        if (row.get("session_id") is not None and row.get("outcome") == "review"
                and row.get("accepted") is True):
            trajectories += 1
            kind = _kind_of(row)
            by_kind[kind] = by_kind.get(kind, 0) + 1
    out.trajectories = trajectories
    out.by_kind = dict(sorted(by_kind.items(), key=lambda kv: (-kv[1], kv[0])))
    out.label_mix = label_mix

    # Checks 3-4: eval health + remaining-failure share over stage-A trials.
    stage_a = [r for r in records
               if any(m(str(r.get("config") or "")) for m in _stage_a_matchers())]
    lessons = [r for r in records if _is_lessons_trial(r)]
    batch: list[dict] = []
    batch_key = ""
    if not stage_a:
        out.eval_health = False
        out.eval_health_reason = "no stage-A run recorded yet"
    else:
        batch_key, batch = _latest_batch(stage_a)
        bad = []
        for r in batch:
            if r.get("resolved"):
                continue
            outcome, reason = eval_stats.classify(r)
            if _TRIAL_LABEL.get(outcome, "unknown") != "died-skill":
                bad.append(f"{r.get('task')}:{outcome}"
                           + (f"({reason})" if reason else ""))
        out.eval_health = not bad
        out.eval_health_reason = (
            f"stage-A batch {batch_key}: {len(batch)} trial(s), no harness failures"
            if not bad else
            f"stage-A batch {batch_key}: {len(bad)} harness/unclean trial(s) - "
            + ", ".join(bad[:5]))
    pool = batch + lessons
    if stage_a:
        out.skill_share_basis = f"stage-A batch {batch_key}" + (
            f" + {len(lessons)} 7a lessons-experiment trial(s)" if lessons else
            " only - no 7a lessons-experiment naming convention exists on this "
            "base yet")
    elif lessons:
        out.skill_share_basis = f"{len(lessons)} 7a lessons-experiment trial(s) only"
    else:
        out.skill_share_basis = ("nothing to score - no stage-A run and no 7a "
                                 "lessons-experiment trials")
    skill = harness = unknown = 0
    for r in pool:
        if r.get("resolved"):
            continue
        label = _TRIAL_LABEL.get(eval_stats.classify(r)[0], "unknown")
        if label == "died-skill":
            skill += 1
        elif label == "died-harness":
            harness += 1
        else:
            unknown += 1
    if skill + harness:
        out.skill_share = skill / (skill + harness)
        if unknown:
            out.skill_share_basis += f" ({unknown} trial(s) classed unknown, out of the share)"

    # "at least one kind >= 100" - unclassified is the no-token fallback, not
    # a kind a fine-tune could target, so it never satisfies the check.
    out.ready = (out.trajectories >= TRAJECTORY_TARGET
                 and any(n >= KIND_TARGET for k, n in out.by_kind.items()
                         if k != UNCLASSIFIED)
                 and out.eval_health
                 and out.skill_share is not None
                 and out.skill_share > SKILL_SHARE_MIN)
    return out


def _report_text(r: Readiness) -> str:
    """Every check printed, pass or fail - never a bare verdict."""
    kinds = ", ".join(f"{k} {v}" for k, v in r.by_kind.items()) or "none"
    mix = r.label_mix
    lines = [
        f"trajectories: {r.trajectories} merged-after-review rows with a session "
        f"(target >= {TRAJECTORY_TARGET}; this directive's own default)",
        f"  by kind: {kinds} "
        f"(target: one kind >= {KIND_TARGET}; bucketing = first packages/<name> "
        f"token in sandbox_needs, else unclassified - a coarse proxy, not a taxonomy)",
        "label mix: "
        + " / ".join(f"{name} {mix.get(name, 0)}"
                     for name in ("accepted", "died-skill", "died-harness", "unknown")),
        f"eval health: {'OK' if r.eval_health else 'FAIL'} - {r.eval_health_reason}",
        ("remaining-failure share: "
         + (f"{r.skill_share:.0%} skill-shaped" if r.skill_share is not None
            else "no classifiable non-resolved trials")
         + f" over {r.skill_share_basis}"
         + f" (READY needs > {SKILL_SHARE_MIN:.0%}; this directive's own threshold)"),
        f"READY: {'yes' if r.ready else 'no'}",
    ]
    return "\n".join(lines)


def main(args) -> int:
    from agentflow_loop import eval_run
    try:
        r = readiness(*default_paths())
    except eval_run.RunError as exc:
        print(f"eval readiness: {exc}")
        return 1
    print(json.dumps(r.as_dict(), indent=2) if getattr(args, "json", False)
          else _report_text(r))
    return 0
