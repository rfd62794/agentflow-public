"""Daily harness report: one committed Markdown per day, dog-fed back into the queue.

Every section is computed from existing readers: `silver.rows` enriches dispatch attempts,
`scorecard.score` gives aggregated views, and `followups.add`/`promote` form the dog-food
loop. Recurring causes get a followup line; causes at `report_promote_count` not yet tracked
are promoted to Draft directive stubs. Report never approves/dispatches/merges.

Sibling modules (wip, directive_lint) are imported fail-soft via `_try_import` and reported
as named gaps if missing. Idempotent: refuses to rewrite docs/reports/daily/<date>.md
without `force`, and pulse level records `report_sent_date` in levels.json.
"""

from __future__ import annotations

from contextlib import suppress
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

from agentflow_loop import (alert_triage_p3, daily_report_dogfood,
                            delegate_report, escalation, eval_ladder,
                            eval_report, focus_report, followups, human_signal,
                            overnight_report, ownership_rollout, queue_health,
                            scorecard, silver)
from agentflow_loop.config import REPO_ROOT

ACTOR = "agentflow-report"
STATE_FILE = "daily_report.json"
REPORTS_DIR = Path("docs") / "reports" / "daily"
FOLLOWUP_TOP = 2
PROMOTE_COUNT = 3
MAIL_TO = "robert-claude-laptop"
EXAMPLE_ROWS = 3
WORST_LINT = 5

# ---- the Report


@dataclass(frozen=True)
class Report:
    """One day's data: one field per section the directive named, each ready to render."""
    date: str                          # now.date().isoformat(), local
    tz: str                            # the tz label the header used
    since_24h: datetime
    since_7d: str
    dispatches_24h: int = 0
    dispatches_7d: int = 0
    directives_24h: int = 0
    directives_7d: int = 0
    first_try_24h: int = 0
    first_try_7d: int = 0
    time_to_review: tuple[tuple[str, int | None, int], ...] = ()
    time_in_review: tuple[tuple[str, float, int], ...] | None = None
    causes_7d: tuple[tuple[str, int], ...] = ()
    cause_examples: dict = field(default_factory=dict)
    claude_lanes_24h: tuple[tuple[str, int], ...] = ()
    claude_lanes_7d: tuple[tuple[str, int], ...] = ()
    merges_24h: int = 0
    merges_7d: int = 0
    eval_rows: tuple[dict, ...] = ()
    eval_top_infra: str | None = None
    eval_floors: tuple[str, ...] | None = None
    escalations: tuple[str, ...] | None = None
    template_flags: tuple[str, ...] = ()
    wip_status: tuple[str, ...] | None = None
    lint_errors: int | None = None
    lint_warnings: int | None = None
    lint_worst: tuple[tuple[str, int], ...] = ()
    lint_new_errors: int | None = None
    lint_new_warnings: int | None = None
    lint_baselined: int | None = None
    lint_fixed: int | None = None
    stale_blocked: tuple[dict, ...] | None = None
    queue_health: tuple[str, ...] | None = None
    focus: tuple[str, ...] | None = None
    alert_fix: tuple[str, ...] | None = None
    shadow_lines: tuple[str, ...] | None = None
    leases_renewed_forever: tuple[str, ...] = ()
    delegate: tuple[str, ...] | None = None
    overnight: tuple[str, ...] | None = None
    gaps: tuple[str, ...] = ()
    dogfood: tuple[str, ...] = ()
    human_signal: tuple[str, ...] | None = None
    alerts: tuple[str, ...] | None = None


# ---- fail-soft imports

def _try_import(name: str):
    try:
        return __import__(name, fromlist=["_"])
    except ImportError:
        return None

# ---- seams


def _commit(repo_root: Path, path: Path, message: str):
    """Lazy like followups._commit: the queue store is imported at call time."""
    from directive_queue_mcp import store
    return store.commit_file(repo_root, path, message)


def _mail_send(settings, text: str) -> int | None:
    """mailbox.send resolved the way every `agentflow mailbox` caller resolves hub/token:
    the install's [mailbox] block via mailbox_client.settings (intro.hello's shape).
    Returns the message id, or None when this install has no mailbox configured."""
    from agentflow_loop import mailbox
    from directive_queue_mcp import mailbox_client
    s = mailbox_client.settings({"AGENTFLOW_CONFIG": str(getattr(settings, "source", ""))},
                                actor=settings.name)
    if not s.hubs or not s.token_file:
        return None
    return mailbox.send(s.hubs, mailbox_client.token(s.token_file),
                        settings.name, MAIL_TO, text)


def _brief_append(path, source: str, text: str) -> None:
    from agentflow_loop import brief
    brief.append(path, source, text)


def default_seams() -> SimpleNamespace:
    """Seams for silver.rows plus report write seams for testability."""
    base = dict(vars(silver.default_seams()))
    return SimpleNamespace(rows=silver.rows, commit=_commit, mail=_mail_send,
                           brief=_brief_append, load_followups=followups.load,
                           add_followup=followups.add,
                           promote_followups=followups.promote,
                           eval_records=eval_report._eval_records,
                           settings=None, **base)

# ---- build


def _when(stamp) -> datetime | None:
    return scorecard._when(str(stamp or ""))


def _by_directive(rows: list[dict]) -> dict[tuple[str, str], list[dict]]:
    out: dict[tuple[str, str], list[dict]] = {}
    for r in rows:
        out.setdefault((str(r.get("repo") or ""), str(r.get("directive") or "")), []).append(r)
    return out


def _first_try(rows: list[dict]) -> int:
    """Directives that reached Done on their only attempt this window. On silver rows the
    agentflow_budget.scorecard `_BOUNCE` test (a Review -> In progress/Blocked log entry)
    degenerates to the single-attempt test: a bounced directive shows a second attempt row.
    """
    from agentflow_budget.scorecard import _BOUNCE  # the card's own regex, reused not copied
    return sum(1 for rs in _by_directive(rows).values()
               if len(rs) == 1 and rs[0].get("accepted") is True
               and not any(_BOUNCE.search(str(v)) for v in rs[0].values()))


def _attempt(r: dict) -> scorecard.Attempt:
    """A silver row back as the Attempt scorecard.score aggregates (note is the one field
    silver does not carry)."""
    return scorecard.Attempt(
        repo=str(r.get("repo") or ""), directive=str(r.get("directive") or ""),
        agent=str(r.get("agent") or ""), install=str(r.get("install") or "-"),
        model=str(r.get("model") or ""), agent_type=str(r.get("agent_type") or "-"),
        started=str(r.get("started") or ""), outcome=str(r.get("outcome") or "open"),
        ended=str(r.get("ended") or ""), cause=str(r.get("cause") or ""),
        accepted=r.get("accepted"), minutes=r.get("minutes"), lane=str(r.get("lane") or ""))


def _tz_name(now: datetime) -> str:
    return now.tzname() or datetime.now().astimezone().tzname() or "local"


def build(workspace_root, now: datetime, *, since_24h: datetime, since_7d: str,
          seams=None) -> Report:
    """Every section's data, from one silver.rows call (the 7d window; the 24h view is a
    `started`-time slice of the same rows) plus scorecard.score and the fail-soft imports."""
    seams = seams or default_seams()
    workspace_root = Path(workspace_root)
    all_rows = seams.rows(workspace_root, seams, since=since_7d)
    rows_24h = [r for r in all_rows
                if (_when(r.get("started")) or datetime.min) >= since_24h]
    groups_24h = _by_directive(rows_24h)
    groups_7d = _by_directive(all_rows)

    by_repo = scorecard.score([_attempt(r) for r in all_rows], by="repo")
    ttr = tuple((row.key, row.as_dict()["median_minutes_to_review"], row.judged)
                for row in by_repo)
    causes: dict[str, int] = {}
    for row in by_repo:
        for name, n in row.as_dict()["causes"].items():
            causes[name] = causes.get(name, 0) + n
    ranked = sorted(causes.items(), key=lambda kv: (-kv[1], kv[0]))

    examples: dict[str, list[str]] = {}
    for r in all_rows:
        cause = r.get("cause")
        if not cause or r.get("outcome") not in ("blocked", "killed"):
            continue
        slot = examples.setdefault(str(cause), [])
        slot.insert(0, f"{r.get('repo')}/{r.get('directive')} {str(r.get('started'))[:10]}")
        del slot[EXAMPLE_ROWS:]

    protected = claude_agents = frozenset()
    try:
        from directive_queue_mcp import config as qconfig, runner as qrunner
        protected = frozenset(qconfig.PROTECTED_REPOS)
        claude_agents = frozenset(qrunner.CLAUDE_AGENTS) | {"claude-cloud"}
    except ImportError:
        pass

    def _lane_counts(rows: list[dict]) -> tuple[tuple[str, int], ...]:
        counts: dict[str, int] = {}
        for r in rows:
            if r.get("agent") not in claude_agents:
                continue
            # A pre-lanes record's slug names its lane; a bare default is "unrecorded".
            lane = str(r.get("lane") or "") \
                or scorecard._lane_of(str(r.get("model") or "")) or "unrecorded"
            counts[lane] = counts.get(lane, 0) + 1
        return tuple(sorted(counts.items(), key=lambda kv: (-kv[1], kv[0])))

    settings = getattr(seams, "settings", None)
    repos = sorted({str(r.get("repo") or "") for r in all_rows if r.get("repo")})

    gaps: list[str] = []
    try:
        eval_rows, eval_top_infra = eval_report.build_eval_section(seams, now)
        eval_floors = eval_ladder.daily_floors(seams, all_rows)  # floor vs live, 7d
    except Exception as exc:                                            # noqa: BLE001
        gaps.append(f"Evals: could not read the eval ledger ({exc})")
        eval_rows, eval_top_infra, eval_floors = (), None, None
    try:
        escalations = escalation.daily_escalations(seams, all_rows, since_7d)
    except Exception as exc:                                            # noqa: BLE001
        gaps.append(f"Escalations: could not count them ({exc})")
        escalations = None

    # The template model-binding flag (scaffold parity): a pin gated under
    # one model while last week's dispatches ran another is the DSPy
    # transfer trap made visible, not silent.
    template_flags: tuple[str, ...] = ()
    try:
        from agentflow_loop import template_candidates
        state_dir = getattr(settings, "state_dir", None) if settings is not None else None
        if state_dir:
            template_flags = tuple(
                template_candidates.binding_flags(state_dir, all_rows, now=now))
    except Exception as exc:                                            # noqa: BLE001
        gaps.append(f"template binding flags: could not read the pins ({exc})")

    wip = _try_import("agentflow_loop.wip")
    if wip is None:
        gaps.append("time-in-Review / WIP-limit status / stale Blocked rows: unavailable, "
                    "WIP_Limits_Directive.md not yet merged (agentflow_loop.wip missing)")
        tir, wip_status, stale = None, None, None
    else:
        tir, wip_status, stale = wip.report_sections(
            settings, repos, workspace_root, now,
            now - timedelta(days=7), protected, seams, gaps)
        with suppress(Exception):   # the Caps line lands inside WIP limits
            mod = _try_import("agentflow_loop.caps_report")
            if mod is not None and settings is not None and wip_status is not None:
                wip_status = (*wip_status, mod.daily_line(settings, now, days=7))

    lint_mod = _try_import("agentflow_loop.directive_lint")
    lint_errors = lint_warnings = None
    lint_new_errors = lint_new_warnings = lint_baselined = lint_fixed = None
    lint_worst: tuple[tuple[str, int], ...] = ()
    if lint_mod is None:
        gaps.append("lint findings: unavailable, Directive_Linter_Directive.md not yet "
                    "merged (agentflow_loop.directive_lint missing)")
    else:
        try:
            results = lint_mod.lint_all(workspace_root, protected=protected, seams=seams)
            lint_errors = sum(len(r.errors) for r in results)
            lint_warnings = sum(len(r.findings) - len(r.errors) for r in results)
            # Lint_New_Warnings_Only: the report reads the new counts when a
            # baseline exists; the totals stay under lint_errors/lint_warnings.
            base_mod = _try_import("agentflow_loop.directive_lint_baseline")
            if base_mod is not None:
                parts = base_mod.partition(results)
                if parts.baseline_seen:
                    lint_new_errors = sum(1 for f in parts.new
                                          if getattr(f, "level", "") == "error")
                    lint_new_warnings = len(parts.new) - lint_new_errors
                    lint_baselined, lint_fixed = parts.baselined, parts.fixed
            lint_worst = tuple(sorted(
                ((Path(getattr(r, "path", "")).name or str(getattr(r, "path", "?")),
                  len(r.errors)) for r in results if len(r.errors)),
                key=lambda kv: (-kv[1], kv[0]))[:WORST_LINT])
        except Exception as exc:                                        # noqa: BLE001
            gaps.append(f"lint findings: agentflow_loop.directive_lint failed ({exc})")

    queue_health_lines = queue_health.report_lines(
        workspace_root, now, settings=settings, seams=seams, gaps=gaps)
    focus_lines = focus_report.section(settings, now, gaps)
    # Alert_Triage_P2 (WP5): the daily summary's fix counts off the
    # alert_triage ledger - attempted, fixed, failed, gates that blocked.
    try:
        from agentflow_loop import alert_triage
        state_dir = getattr(settings, "state_dir", None) if settings else None
        alert_fix = tuple(alert_triage.daily_fix_lines(state_dir, since_24h)) \
            if state_dir else None
    except Exception as exc:                                            # noqa: BLE001
        gaps.append(f"alert auto-fix: could not read the ledger ({exc})")
        alert_fix = None
    shadow_mod = _try_import("agentflow_loop.free_shadow_replay")
    shadow_lines = tuple(shadow_mod.report_lines(settings, now)) if shadow_mod else None
    delegate_lines = delegate_report.section(settings, now, seams, gaps)
    overnight_lines = overnight_report.section(settings, now, gaps)
    alert_lines = alert_triage_p3.daily_section(settings, now, gaps)

    return Report(
        date=now.date().isoformat(), tz=_tz_name(now),
        since_24h=since_24h, since_7d=since_7d,
        dispatches_24h=len(rows_24h), dispatches_7d=len(all_rows),
        directives_24h=len(groups_24h), directives_7d=len(groups_7d),
        first_try_24h=_first_try(rows_24h), first_try_7d=_first_try(all_rows),
        time_to_review=ttr, time_in_review=tir, causes_7d=tuple(ranked),
        cause_examples=examples,
        claude_lanes_24h=_lane_counts(rows_24h), claude_lanes_7d=_lane_counts(all_rows),
        merges_24h=sum(1 for rs in groups_24h.values()
                       if any(r.get("merged") is True for r in rs)),
        merges_7d=sum(1 for rs in groups_7d.values()
                      if any(r.get("merged") is True for r in rs)),
        eval_rows=eval_rows, eval_top_infra=eval_top_infra,
        eval_floors=eval_floors, escalations=escalations,
        template_flags=template_flags,
        wip_status=wip_status, lint_errors=lint_errors, lint_warnings=lint_warnings,
        lint_worst=lint_worst, lint_new_errors=lint_new_errors,
        lint_new_warnings=lint_new_warnings, lint_baselined=lint_baselined,
        lint_fixed=lint_fixed, stale_blocked=stale, focus=focus_lines,
        alert_fix=alert_fix, shadow_lines=shadow_lines,
        leases_renewed_forever=ownership_rollout.report_section(settings, now),
        delegate=delegate_lines, overnight=overnight_lines,
        queue_health=queue_health_lines, gaps=tuple(gaps),
        human_signal=human_signal.counts(
            getattr(settings, "state_dir", None), since_7d),
        alerts=alert_lines)


# ---- render

def _rate(k: int, n: int) -> str:
    return "-" if not n else f"{k}/{n} ({k / n:.0%})"


def render_markdown(report: Report) -> str:
    """One Markdown document, sections in the directive's own order, the terse
    scorecard.report_text/agent-type-lines style: numbers first, then the ranked list."""
    lines = [f"# Daily harness report — {report.date}", ""]
    lines.append(f"Windows: 24h since {report.since_24h:%Y-%m-%d %H:%M}, "
                 f"7d since {report.since_7d} ({report.tz})")
    lines += ["", "## Dispatches",
              f"24h: {report.dispatches_24h} dispatches across "
              f"{report.directives_24h} directives; first-try "
              f"{_rate(report.first_try_24h, report.directives_24h)}",
              f"7d: {report.dispatches_7d} dispatches across "
              f"{report.directives_7d} directives; first-try "
              f"{_rate(report.first_try_7d, report.directives_7d)}"]
    if report.claude_lanes_24h or report.claude_lanes_7d:
        show = lambda pairs: ", ".join(f"{n} {lane}" for lane, n in pairs) or "none"
        lines.append(f"claude lanes — 24h: {show(report.claude_lanes_24h)}; "
                     f"7d: {show(report.claude_lanes_7d)}")

    lines += ["", "## Time to Review"]
    rows = [r for r in report.time_to_review if r[1] is not None]
    if rows:
        for repo, med, judged in rows:
            lines.append(f"{repo}: median {med} min to Review ({judged} judged, 7d)")
    else:
        lines.append("no judged Review arrivals this window")

    lines += ["", "## Time in Review"]
    if report.time_in_review is None:
        lines.append("unavailable - WIP_Limits_Directive.md not yet merged "
                     "(agentflow_loop.wip missing)")
    elif report.time_in_review:
        for repo, med, n in report.time_in_review:
            lines.append(f"{repo}: median {med:.1f}h in Review ({n} closed, 7d)")
    else:
        lines.append("no closed Reviews this window")

    lines += ["", "## Failure causes"]
    if report.causes_7d:
        lines.append("7d, blocked/killed/requeued attempts: "
                     + ", ".join(f"{name} {n}" for name, n in report.causes_7d))
    else:
        lines.append("no failed attempts this window")

    lines += ["", "## Evals"]
    if report.eval_rows:
        for row in report.eval_rows:
            lines.append(f"{row['config']}: {row['trials']} trials (7d), fair pass@1 "
                         f"{row['pass1']}, infra-lost {row['infra_lost']}")
        if report.eval_top_infra:
            lines.append(f"top infra-death reason: {report.eval_top_infra}")
    else:
        lines.append("no eval trials in the last 7 days")
    lines += [f"  {ln}" for ln in report.eval_floors or ()]
    lines += [f"  {ln}" for ln in report.escalations or ()]
    for flag in report.template_flags:
        lines.append(f"FLAG: {flag}")

    lines += ["", "## Merges",
              f"24h: {report.merges_24h} directives merged · "
              f"7d: {report.merges_7d} directives merged"]

    lines += ["", "## Delegate authority", *(report.delegate or delegate_report.UNAVAILABLE)]

    lines += ["", "## WIP limits"]
    if report.wip_status is None:
        lines.append("unavailable - WIP_Limits_Directive.md not yet merged "
                     "(agentflow_loop.wip missing)")
    else:
        lines += list(report.wip_status)

    lines += ["", "## Lint findings"]
    if report.lint_errors is None:
        lines.append("unavailable - Directive_Linter_Directive.md not yet merged "
                     "(agentflow_loop.directive_lint missing)")
    elif report.lint_new_errors is not None:
        # Baseline in play: the section leads with the new counts; totals
        # stay on the fields (their own keys) for the reader.
        lines.append(f"new: {report.lint_new_errors} error(s), "
                     f"{report.lint_new_warnings} warning(s) "
                     f"(baseline: {report.lint_baselined}, {report.lint_fixed} fixed; "
                     f"totals {report.lint_errors}e/{report.lint_warnings}w)")
        if report.lint_worst:
            lines.append("worst by error count: " + ", ".join(
                f"{name} {n}" for name, n in report.lint_worst))
    else:
        lines.append(f"{report.lint_errors} error(s), {report.lint_warnings} warning(s) "
                     "across the queue")
        if report.lint_worst:
            lines.append("worst by error count: " + ", ".join(
                f"{name} {n}" for name, n in report.lint_worst))

    lines += ["", "## Stale Blocked"]
    if report.stale_blocked is None:
        lines.append("unavailable - WIP_Limits_Directive.md not yet merged "
                     "(agentflow_loop.wip missing)")
    elif report.stale_blocked:
        for row in report.stale_blocked:
            lines.append(f"- {row.get('repo')}/{row.get('file')}: blocked "
                         f"{row.get('days')}d (since {row.get('since')}) - "
                         f"{row.get('suggestion', '?')}: "
                         f"{' '.join(str(row.get('note') or '').split())[:120]}")
    else:
        lines.append("none stale")

    lines += ["", "## Overnight", *(report.overnight or overnight_report.UNAVAILABLE)]

    lines += list(report.queue_health or ())
    lines += ["", "## Focus", *(report.focus or focus_report.UNAVAILABLE)]
    if report.alert_fix:
        lines += ["", "## Alert auto-fix", *report.alert_fix]
    lines += (["", "## Shadow replay", *report.shadow_lines]
              if report.shadow_lines else [])

    if report.leases_renewed_forever:
        lines += ["", "## Leases renewed forever",
                  *(f"- {line}" for line in report.leases_renewed_forever)]

    lines += ["", "## Human signal (7d)",
              *(report.human_signal or ["unavailable - no state_dir"])]

    lines += ["", "## Alert triage",
              *(report.alerts or alert_triage_p3.UNAVAILABLE)]

    if report.dogfood:
        lines += ["", "## Dog-food"] + [f"- {line}" for line in report.dogfood]
    if report.gaps:
        lines += ["", "## Gaps"] + [f"- {gap}" for gap in report.gaps]
    return "\n".join(lines) + "\n"


# ---- publish

def _summary(report: Report) -> str:
    """The one line the brief and the mail both carry."""
    top = f"{report.causes_7d[0][0]} x{report.causes_7d[0][1]}" \
        if report.causes_7d else "none"
    return (f"daily report {report.date}: {report.dispatches_7d} dispatches (7d), "
            f"first-try {_rate(report.first_try_7d, report.directives_7d)}, "
            f"{report.merges_7d} merged; top cause: {top}")


def run_and_publish(settings, now: datetime, seams=None, *, force: bool = False) -> dict:
    """Build, dog-food, write docs/reports/daily/<date>.md, commit it, then the brief
    line and the mail. Either notification failing is logged and reported - the committed
    file is the artifact of record and a notification failure never blocks it."""
    seams = seams or default_seams()
    if not getattr(seams, "settings", None):
        seams.settings = settings
    repo_root = Path(REPO_ROOT)
    date = now.date().isoformat()
    out_path = repo_root / REPORTS_DIR / f"{date}.md"
    if out_path.exists() and not force:
        return {"skipped": f"{out_path.name} already written (force regenerates)",
                "path": str(out_path)}
    state_path = Path(settings.state_dir) / STATE_FILE
    state = daily_report_dogfood._load_state(state_path)
    report = build(settings.workspace, now,
                   since_24h=now - timedelta(hours=24),
                   since_7d=(now - timedelta(days=7)).date().isoformat(),
                   seams=seams)
    actions = daily_report_dogfood._dogfood(repo_root, report, settings, state,
                                            now, seams)
    report = replace(report, dogfood=tuple(actions))
    # Promotions are recorded before the write: a failed write retries the file
    # tomorrow without re-promoting the same causes.
    daily_report_dogfood._save_state(state_path, state)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(render_markdown(report), encoding="utf-8")
    committed = seams.commit(repo_root, out_path, f"Daily report {date}")
    summary = _summary(report)
    out = {"path": str(out_path), "committed": committed, "summary": summary,
           "actions": actions, "gaps": list(report.gaps)}
    from agentflow_loop import tick
    try:
        seams.brief(settings.brief_file, "daily-report", summary)
        out["brief"] = "sent"
    except Exception as exc:                                            # noqa: BLE001
        tick._log(settings, f"daily report: brief append failed: {exc}")
        out["brief"] = f"failed: {exc}"
    try:
        from agentflow_loop import free_ramp_emit
        body = f"{summary} - {REPORTS_DIR.as_posix()}/{out_path.name}"
        # Free_Lane_Ramp: eval-digest's gated fold lands the day's digest
        # inside this mail; mail_send emits the mail-draft prediction and
        # notes the sent-vs-drafted verdict. Both advisory - the send itself
        # is the same seams.mail call it always was.
        body = free_ramp_emit.digest_append(settings, body)
        mid = free_ramp_emit.mail_send(
            settings, body, lambda text: seams.mail(settings, text), now=now)
        out["mail"] = "skipped (no mailbox)" if mid is None else f"sent #{mid}"
    except Exception as exc:                                            # noqa: BLE001
        tick._log(settings, f"daily report: mail send failed: {exc}")
        out["mail"] = f"failed: {exc}"
    return out


def main(settings, args) -> int:
    """`agentflow report daily [--force]` - the manual entry the pulse level's scheduled
    run shares. Prints the one-line summary, or the skip reason."""
    result = run_and_publish(settings, datetime.now(), force=getattr(args, "force", False))
    print(result.get("summary") or result.get("skipped"))
    return 0
