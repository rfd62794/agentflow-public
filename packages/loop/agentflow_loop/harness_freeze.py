"""The harness mechanism freeze (Harness_Mechanism_Freeze_Directive, 2026-10-10).

A dated freeze on new *mechanism* directives in the harness repos, held in
config - a freeze written in a note is forgotten by the next overseer beat, so
the freeze is a `[harness]` table the `harness-freeze` directive-lint rule
reads at authoring time. While today < `freeze_until`, a directive in
`freeze_repos` whose Kind row is not in `freeze_allow_kinds` (a missing Kind
counts as `feature`), whose filename `freeze_exempt_files` does not name, and
whose Priority row is not high/urgent is refused - death-class escalations
stay allowed; the floor is non-negotiable. Fixes, tests, docs, game/client
repos and the 2026-10-10 directive set are never frozen.

The freeze's exit is measured, not dated by mood: `[harness] freeze_exit`
carries the three thresholds the doctor line prints beside the 7-night numbers
once `agentflow report overnight` exists (overnight_report.py from
Overnight_Report_Three_Numbers_Directive - absent until it lands, and then the
line prints the date alone). The exit decision at the date is Robert's.

Inert until `freeze_until` is set in the live agentflow.toml; everything here
fails open - an absent, unreadable or malformed config is no freeze, never a
broken gate.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime

DEFAULT_REPOS = frozenset({"AgentFlow", "Agents"})
DEFAULT_ALLOW_KINDS = frozenset({"fix", "tests", "docs"})
#: [harness] freeze_exit defaults - the three overnight numbers' exit bounds.
DEFAULT_PREP_MINUTES_MAX = 15.0
DEFAULT_BLOCKS_PER_NIGHT_MAX = 2.0
DEFAULT_ACCEPTANCE_MIN = 0.8


@dataclass(frozen=True)
class Freeze:
    """A configured mechanism freeze. `until` is the date it ends: today >=
    until means no freeze - an expired date is inert like an absent one."""
    until: date
    repos: frozenset = DEFAULT_REPOS
    allow_kinds: frozenset = DEFAULT_ALLOW_KINDS
    exempt_files: frozenset = field(default_factory=frozenset)
    prep_minutes_max: float = DEFAULT_PREP_MINUTES_MAX
    blocks_per_night_max: float = DEFAULT_BLOCKS_PER_NIGHT_MAX
    acceptance_min: float = DEFAULT_ACCEPTANCE_MIN


def _as_date(value) -> date | None:
    """A `date` out of a date, datetime, or `YYYY-MM-DD` string; else None."""
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    try:
        return date.fromisoformat(str(value).strip())
    except (TypeError, ValueError):
        return None


def _strs(value) -> frozenset:
    """A frozenset of strings out of a toml list; a non-iterable is empty."""
    try:
        return frozenset(str(v) for v in value)
    except TypeError:
        return frozenset()


def _num(table: dict, key: str, default: float) -> float:
    try:
        return float(table.get(key, default))
    except (TypeError, ValueError):
        return default


def from_table(harness: dict | None) -> Freeze | None:
    """The Freeze a `[harness]` table declares; None when `freeze_until` is
    absent or unparseable - no date, no freeze, and a malformed date fails open
    rather than gating every directive on a config typo."""
    harness = harness or {}
    until = _as_date(harness.get("freeze_until"))
    if until is None:
        return None
    exit_cfg = harness.get("freeze_exit")
    exit_cfg = exit_cfg if isinstance(exit_cfg, dict) else {}
    repos = _strs(harness.get("freeze_repos")) or DEFAULT_REPOS
    kinds = _strs(harness.get("freeze_allow_kinds")) or DEFAULT_ALLOW_KINDS
    return Freeze(
        until=until,
        repos=repos,
        allow_kinds=frozenset(str(k).strip().lower() for k in kinds),
        exempt_files=_strs(harness.get("freeze_exempt_files")),
        prep_minutes_max=_num(exit_cfg, "prep_minutes_max", DEFAULT_PREP_MINUTES_MAX),
        blocks_per_night_max=_num(exit_cfg, "blocks_per_night_max",
                                  DEFAULT_BLOCKS_PER_NIGHT_MAX),
        acceptance_min=_num(exit_cfg, "acceptance_min", DEFAULT_ACCEPTANCE_MIN),
    )


def current() -> Freeze | None:
    """The live install's configured freeze, read per call like every other
    `[harness]`/`[dispatch]` knob (config.load is uncached by convention - the
    lint rule and doctor line pick a `freeze_until` edit up on their next run).
    An absent or unreadable config is no freeze: the gate fails open, never on."""
    try:
        from agentflow_loop import config as lconfig
        return from_table(getattr(lconfig.load(), "harness", None) or {})
    except Exception:                                     # noqa: BLE001
        return None


def applies(freeze: Freeze | None, repo: str | None, kind: str | None,
            filename: str | None, priority: str | None, today) -> str | None:
    """The refusal reason, or None when the freeze lets this directive through.

    Refused only when ALL of: today < `freeze.until`, `repo` is in
    `freeze.repos`, the filename is not exempt, `kind` is not in
    `freeze.allow_kinds` (a missing Kind counts as `feature`), and `priority`
    is not high/urgent - death-class escalations stay allowed. Every other
    combination is None."""
    if freeze is None:
        return None
    day = _as_date(today)
    if day is None or day >= freeze.until:
        return None
    if repo not in freeze.repos:
        return None
    if str(priority or "").strip().lower() in ("high", "urgent"):
        return None
    if str(filename or "") in freeze.exempt_files:
        return None
    kind_name = str(kind or "").strip().lower() or "feature"
    if kind_name in {str(k).strip().lower() for k in freeze.allow_kinds}:
        return None
    return (f"harness mechanism freeze until {freeze.until.isoformat()}: "
            f"{repo} directives of kind {kind_name!r} are refused "
            f"(allowed kinds: {', '.join(sorted(freeze.allow_kinds))}; "
            "an exempt file or a Priority high/urgent row still passes)")


# --- the doctor line ------------------------------------------------------------


def _overnight_numbers(settings, today: date) -> dict | None:
    """The trailing-7 numbers `agentflow report overnight` publishes, or None:
    overnight_report is absent on any base that predates
    Overnight_Report_Three_Numbers, and a report that cannot answer (or has no
    trailing block) degrades to the date-only line - never a doctor error."""
    try:
        from agentflow_loop import overnight_report
        rep = overnight_report.report(today)
        if not isinstance(rep, dict):
            return None
        trailing = (rep.get("trailing7") or rep.get("trailing")
                    or rep.get("seven_night") or rep)
        return {"prep_minutes": float(trailing["prep_minutes"]),
                "blocks_per_night": float(trailing["blocks_per_night"]),
                "acceptance": float(trailing["acceptance"])}
    except Exception:                                     # noqa: BLE001
        return None


def doctor_rows(settings, now=None, overnight=None) -> list[tuple[bool, str]]:
    """One info row while a freeze is active: `harness-freeze: active until
    <date>` plus, when `agentflow report overnight` can answer, the 7-night
    numbers beside their `[harness] freeze_exit` thresholds - the measured exit
    Robert decides from. `overnight` is the test seam: a (settings, today) ->
    dict|None callable carrying prep_minutes / blocks_per_night / acceptance."""
    freeze = from_table(getattr(settings, "harness", None) or {})
    if freeze is None:
        return []
    day = _as_date(now) or date.today()
    if day >= freeze.until:
        return []
    line = f"harness-freeze: active until {freeze.until.isoformat()}"
    numbers = (overnight or _overnight_numbers)(settings, day)
    if numbers:
        line += (f" - 7-night: prep {numbers['prep_minutes']:g}m "
                 f"(exit <= {freeze.prep_minutes_max:g}), "
                 f"blocks {numbers['blocks_per_night']:g}/night "
                 f"(<= {freeze.blocks_per_night_max:g}), "
                 f"acceptance {numbers['acceptance']:.0%} "
                 f"(>= {freeze.acceptance_min:g})")
    return [(True, line)]
