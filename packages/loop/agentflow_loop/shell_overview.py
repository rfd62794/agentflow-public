"""The `agentflow up` overview: collect() reads each source fail-soft into an
Overview; render() draws it as plain text.

Deterministic only - no model, no curses, no watch.py rendering (its data
functions are reused where they exist). Every source is wrapped individually:
a dead source renders `unavailable (reason)` and nothing else changes, so the
view still draws with everything down (spec 4a: "quiet" and "blind" must
differ - the supervisor heartbeat is the first line for exactly that reason).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

#: Most rows one source may print; the rest collapse into "+N more".
_LIMIT = 5
#: A dead run record only counts as a "ghost" while it is recent - every
#: completed run's pid is gone, so without the bound the ghosts list would be
#: the install's whole history.
_GHOST_WITHIN = timedelta(hours=24)


@dataclass(frozen=True)
class Unavailable:
    """A source that could not be read: renders `unavailable (<reason>)`."""
    reason: str


@dataclass
class Overview:
    """One field per source; each is the source's value or an Unavailable."""
    supervisor: object      # shell_liveness.Liveness
    queue: object           # {status: [directive titles]}
    runs: object            # {"live": [labels], "ghosts": [labels]}
    mail: object            # unread count (int)
    power: object           # "mode · limits" line
    budget: object          # rendered budget lines
    needs_judgment: object  # [lines]
    digest: object          # "nothing new/changes (<at>)" line
    cloud: object = None    # the cloud-agents lane's one-liner; None skips the row


def _attempt(fn) -> object:
    """Run one source; any failure becomes Unavailable, never an exception."""
    try:
        return fn()
    except Exception as exc:                                            # noqa: BLE001
        return Unavailable(f"{type(exc).__name__}: {exc}")


# --- the default sources (tests inject a SimpleNamespace of fakes) -------------


def _supervisor(settings):
    from agentflow_loop import shell_liveness
    return shell_liveness.read(settings.state_dir)


def _queue_by_status(settings) -> dict:
    """Directives grouped by queue status, from the same workspace scan the
    pulse and the HUD use. Protected repos never appear."""
    from directive_queue_mcp import scanner
    out: dict[str, list[str]] = {}
    for d in scanner.scan_workspace(Path(settings.workspace)) or []:
        if not getattr(d, "has_queue_block", False):
            continue
        if getattr(d, "repo", "") in (getattr(settings, "protected", None) or ()):
            continue
        status = getattr(d, "explicit_status", None) or "?"
        title = getattr(d, "title", "") or getattr(getattr(d, "path", None), "name", "?")
        out.setdefault(status, []).append(title)
    return {k: sorted(v) for k, v in sorted(out.items())}


def _runs_and_ghosts(settings, *, now: datetime | None = None) -> dict:
    """Latest run record per directive, split live vs ghost (recorded run whose
    pid is gone). Ghosts are bounded to the last day - older dead records are
    history, not ghosts."""
    from directive_queue_mcp import runner
    now = now or datetime.now()
    protected = {p.lower() for p in (getattr(settings, "protected", None) or ())}
    live, ghosts = [], []
    for rec in (runner.last_runs() or {}).values():
        repo = str(rec.get("repo") or "")
        if repo.lower() in protected:
            continue
        label = f"{repo}/{rec.get('file')}"
        if rec.get("agent"):
            label += f" ({rec['agent']})"
        if runner.record_alive(rec, runner.pid_alive, now):
            live.append((str(rec.get("started") or ""), label))
            continue
        try:
            started = datetime.fromisoformat(str(rec.get("started"))).replace(tzinfo=None)
        except (TypeError, ValueError):
            continue
        if now - started < _GHOST_WITHIN:
            ghosts.append((str(rec.get("started") or ""), label))
    live.sort(reverse=True)
    ghosts.sort(reverse=True)
    return {"live": [label for _s, label in live],
            "ghosts": [label for _s, label in ghosts]}


def _unread_mail(settings) -> int:
    from agentflow_loop import mail_beat
    return len(mail_beat.unread(settings.state_dir))


def _power_line(settings) -> str:
    from agentflow_loop import power
    return f"{power.current(settings)} · {power.limits_line(settings)}"


def _budget_lines(settings) -> list[str]:
    if not getattr(settings, "budget", None):
        return Unavailable("no [budget] configured")
    from agentflow_loop import spend
    from agentflow_budget import report
    return report.render_text(spend.current(settings)).splitlines()


def _needs_judgment(settings) -> list[str]:
    """Pending queue decisions plus the event-wake reasons (Event_Wake output
    when it exists): what a model beat would be woken for."""
    from agentflow_loop import oversight, wake
    out: list[str] = []
    data, _err = wake.read_wake(settings.state_dir)
    for reason in (data or {}).get("reasons") or []:
        if isinstance(reason, dict):
            out.append(f"wake: {reason.get('kind', '?')} {reason.get('who', '?')}"
                       f" {reason.get('id') or ''}".rstrip())
    dec = oversight.decisions(settings)
    if isinstance(dec, dict) and "error" not in dec:
        rows = (dec.get("decisions") or {}).get("items") or []
        for row in rows:
            out.append(f"decision: {row.get('title', row)}")
    elif isinstance(dec, dict):
        out.append(f"decisions: unavailable ({dec['error']})")
    return out


def _cloud_line(settings) -> str:
    from agentflow_loop.cloud_agents import pulse_line
    return pulse_line.line(settings)


def _last_digest(settings):
    """The verdict `agentflow beat-digest` last stored; Unavailable when it has
    never run (beat-digest.json missing or predates the verdict key)."""
    from agentflow_loop import wake
    verdict = wake.read_last_digest(settings.state_dir)
    if verdict is None:
        return Unavailable("no digest yet")
    what = "nothing new" if verdict["nothing_new"] else "changes"
    return f"{what} ({verdict.get('at') or '?'})"


def default_sources(settings) -> SimpleNamespace:
    """The real readers, one callable per source. Each is injected separately so
    a test (or a dead dependency) replaces exactly one."""
    return SimpleNamespace(
        supervisor=lambda: _supervisor(settings),
        queue=lambda: _queue_by_status(settings),
        runs=lambda: _runs_and_ghosts(settings),
        mail=lambda: _unread_mail(settings),
        power=lambda: _power_line(settings),
        budget=lambda: _budget_lines(settings),
        needs_judgment=lambda: _needs_judgment(settings),
        digest=lambda: _last_digest(settings),
        cloud=lambda: _cloud_line(settings),
    )


def collect(settings, *, sources=None) -> Overview:
    """Read every source, fail-soft per source."""
    s = sources or default_sources(settings)
    return Overview(
        supervisor=_attempt(s.supervisor),
        queue=_attempt(s.queue),
        runs=_attempt(s.runs),
        mail=_attempt(s.mail),
        power=_attempt(s.power),
        budget=_attempt(s.budget),
        needs_judgment=_attempt(s.needs_judgment),
        digest=_attempt(s.digest),
        cloud=_attempt(getattr(s, "cloud", lambda: None)),
    )


# --- render --------------------------------------------------------------------


def _age(seconds: float | None) -> str:
    if seconds is None:
        return "never"
    s = max(0, int(seconds))
    if s < 60:
        return f"{s}s ago"
    if s < 3600:
        return f"{s // 60}m ago"
    return f"{s // 3600}h{(s % 3600) // 60:02d}m ago"


def _clip(lines: list[str], width: int) -> list[str]:
    width = max(20, int(width or 80))
    return [line if len(line) <= width else line[: width - 1] + "…" for line in lines]


def _detail(lines: list[str], items, fmt=str) -> None:
    for item in list(items)[:_LIMIT]:
        lines.append(f"  {fmt(item)}")
    if len(items) > _LIMIT:
        lines.append(f"  +{len(items) - _LIMIT} more")


def _render_section(lines: list[str], label: str, value) -> None:
    """One section's lines; Unavailable is a one-line answer, not a failure."""
    if isinstance(value, Unavailable):
        lines.append(f"{label}: unavailable ({value.reason})")
        return
    if label == "supervisor":
        if value.pid is None:
            lines.append("supervisor: not running (pulse task is the backstop)")
        elif value.alive:
            stale = " STALE" if value.stale else ""
            lines.append(f"supervisor: alive (pid {value.pid}) · "
                         f"heartbeat {_age(value.heartbeat_age_s)}{stale}")
        else:
            lines.append(f"supervisor: pid {value.pid} gone · "
                         f"heartbeat {_age(value.heartbeat_age_s)}")
    elif label == "queue":
        if not value:
            lines.append("queue: empty")
        else:
            total = sum(len(v) for v in value.values())
            lines.append(f"queue: {total} · "
                         + " · ".join(f"{len(v)} {k}" for k, v in value.items()))
            for status, titles in value.items():
                _detail(lines, [f"{status}: {t}" for t in titles])
    elif label == "runs":
        live, ghosts = value.get("live") or [], value.get("ghosts") or []
        lines.append(f"runs: {len(live)} live · {len(ghosts)} ghosts")
        _detail(lines, live)
        _detail(lines, [f"ghost: {g}" for g in ghosts])
    elif label == "mail":
        lines.append(f"mail: {value} unread")
    elif label == "power":
        lines.append(f"power: {value}")
    elif label == "budget":
        rows = value if isinstance(value, list) else [str(value)]
        if not rows:
            lines.append("budget: none")
        else:
            lines.append(f"budget: {rows[0]}")
            _detail(lines, rows[1:])
    elif label == "needs-judgment":
        if not value:
            lines.append("needs-judgment: none")
        else:
            lines.append(f"needs-judgment: {len(value)}")
            _detail(lines, value)
    elif label == "cloud":
        lines.append(str(value))                        # already a "cloud: ..." line
    else:
        lines.append(f"{label}: {value}")


def render(overview: Overview, width: int = 80) -> str:
    """The overview as plain text - the heartbeat line first so a blind view is
    distinguishable from a quiet one."""
    lines = ["agentflow up - overseer overview"]
    for label, value in (("supervisor", overview.supervisor),
                         ("queue", overview.queue),
                         ("runs", overview.runs),
                         ("mail", overview.mail),
                         ("power", overview.power),
                         ("budget", overview.budget),
                         ("needs-judgment", overview.needs_judgment),
                         ("digest", overview.digest),
                         ("cloud", getattr(overview, "cloud", None))):
        if label == "cloud" and value is None:
            continue
        _render_section(lines, label, value)
    return "\n".join(_clip(lines, width))
