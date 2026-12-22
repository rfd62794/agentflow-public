"""The 'Delegate authority' view: when the grant was turned on, what it did this week.

`[queue] delegate = true` extends approve and Done - the two verbs RULES.md reserves
for Robert - to `devin-overseer` and any name in `[queue] delegates`. The grant is
ambient: nothing records when it was turned on, and only the `<actor> (delegated)`
stamp in each directive's queue log records its use. A grant nobody can see is a
grant nobody reviews, so this module sums both halves.

grants/since/weekly are pure over injected data; section() (the daily report's
'## Delegate authority', the focus_report/eval_report shape) and info_line()
(doctor's one info row) do the reads - the [queue] table on settings, the config
backup ring (config.backups), and the workspace's queue logs (scanner). Report
only: nothing here changes the grant, a gate, or a config value.
"""

from __future__ import annotations

import tomllib
from datetime import date, datetime, timedelta
from pathlib import Path

from agentflow_core.domain.queue_block import DELEGATE_ACTORS

from agentflow_loop import scorecard

#: render_markdown's line when the section could not be measured (the cause is
#: already named in report.gaps - the "unavailable" convention ## WIP limits uses).
UNAVAILABLE = ("unavailable - delegate authority could not be measured (see Gaps)",)


def _delegate_on(queue) -> bool:
    """`[queue] delegate = true`, the literal TOML true - anything else is off."""
    return isinstance(queue, dict) and queue.get("delegate") is True


def grants(config) -> list[str]:
    """The delegate names in force: DELEGATE_ACTORS plus the install's [queue]
    delegates while `delegate = true` holds in `config` (the [queue] table);
    [] when the grant is off. Membership alone grants nothing in the real read
    either - this answers "who is a delegate", never "may they act"."""
    if not _delegate_on(config):
        return []
    extra = config.get("delegates")
    names = set(DELEGATE_ACTORS)
    if isinstance(extra, list):
        names |= {n.strip() for n in extra if isinstance(n, str) and n.strip()}
    return sorted(names)


def _day(when) -> date:
    return when.date() if isinstance(when, datetime) else when


def since(backup_ring) -> date | None:
    """The oldest ring entry's date where `delegate = true` already held, or None
    when the ring does not reach back that far: the oldest surviving backup
    already had it on (the grant predates the ring), or none did. Each entry is
    (date, held) with held True/False - None for a file that will not parse,
    which still anchors the ring but can never vouch."""
    entries = sorted((_day(day), held) for day, held in backup_ring)
    for i, (day, held) in enumerate(entries):
        if held is True:
            return None if i == 0 else day
    return None


def weekly(entries, now) -> dict:
    """7-day sums over the `(delegated)` queue-log lines: {approvals, dones,
    requeues, by_actor, by_repo}. entries are (repo, log_line) pairs - the stamp
    itself carries no repo. A delegated -> Queued is the bounded requeue; ->
    Approved and -> Done are the two verbs the grant exists for."""
    cutoff = now - timedelta(days=7)
    out = {"approvals": 0, "dones": 0, "requeues": 0, "by_actor": {}, "by_repo": {}}
    for repo, raw in entries:
        m = scorecard._LINE_RE.match(str(raw).strip().lstrip("- ").strip())
        if not m or "(delegated)" not in m.group("actor"):
            continue
        when = scorecard._when(m.group("at"))
        if when is None or when < cutoff:
            continue
        new = m.group("new").strip()
        if new == "Approved":
            out["approvals"] += 1
        elif new == "Done":
            out["dones"] += 1
        elif new == "Queued":
            out["requeues"] += 1
        actor = m.group("actor").removesuffix(" (delegated)").strip()
        out["by_actor"][actor] = out["by_actor"].get(actor, 0) + 1
        out["by_repo"][str(repo)] = out["by_repo"].get(str(repo), 0) + 1
    return out


# ---- the I/O half (the pure functions' injected sources) ----------------------

def _scan_workspace(workspace_root):
    """scanner.scan_workspace, lazy like daily_report._commit - the queue
    package is imported at call time."""
    from directive_queue_mcp import scanner
    return scanner.scan_workspace(Path(workspace_root))


def _delegated_entries(workspace_root, scan=None) -> list[tuple[str, str]]:
    """(repo, log line) per queue-log entry in the workspace's directives."""
    return [(str(getattr(d, "repo", "")), str(line))
            for d in (scan or _scan_workspace)(workspace_root)
            for line in getattr(d, "queue_log", ()) or ()]


def ring_of(config_path) -> list[tuple[date, bool | None]]:
    """(backup date, delegate-held) per file in config.backups(config_path)'s
    ring, newest first like the ring itself, with the live file leading - it is
    the state every backup was taken of, and a grant flipped on since the newest
    .bak is otherwise invisible. A file that exists but will not parse yields
    (date, None): it still anchors "does the ring reach back", it just cannot
    vouch."""
    from agentflow_loop import config as loop_config
    out = []
    paths = [Path(config_path)] + list(loop_config.backups(Path(config_path)))
    for path in paths:
        if not path.is_file():
            continue
        try:
            held = _delegate_on(tomllib.loads(
                path.read_text(encoding="utf-8")).get("queue", {}))
        except (OSError, ValueError):                        # TOMLDecodeError, UnicodeDecodeError
            held = None
        out.append((_day(datetime.fromtimestamp(path.stat().st_mtime)), held))
    return out


def _ranked(pairs) -> str:
    return ", ".join(f"{name} {n}" for name, n in
                     sorted(pairs, key=lambda kv: (-kv[1], kv[0])))


def _lines(settings, now: datetime, seams) -> tuple[str, ...]:
    names = grants(getattr(settings, "queue", None) or {})
    if not names:
        return ("off - [queue] delegate is not true",)
    scan = getattr(seams, "scan", None) if seams is not None else None
    week = weekly(_delegated_entries(settings.workspace, scan=scan), now)
    source = getattr(settings, "source", None)
    when = since(ring_of(source)) if source else None
    lines = [f"on since {when.isoformat() if when else 'unknown'} "
             f"- delegates: {', '.join(names)}",
             f"7d: {week['approvals']} approvals, {week['dones']} dones, "
             f"{week['requeues']} requeues"]
    if week["by_actor"]:
        lines.append(f"by actor: {_ranked(week['by_actor'].items())}")
    if week["by_repo"]:
        lines.append(f"by repo: {_ranked(week['by_repo'].items())}")
    return tuple(lines)


def section(settings, now: datetime, seams, gaps: list[str]) -> tuple[str, ...] | None:
    """Render-ready lines for the daily report's '## Delegate authority'; None
    plus one named gap when unmeasurable. `off` renders as its own line - an off
    grant is a fact, not a missing source."""
    if settings is None:
        gaps.append("delegate authority: unavailable - no install settings "
                    "([queue] needed)")
        return None
    try:
        return _lines(settings, now, seams)
    except Exception as exc:                                            # noqa: BLE001
        gaps.append(f"delegate authority: could not build the section ({exc})")
        return None


def info_line(settings, now: datetime | None = None,
              scan=None) -> tuple[bool, str] | None:
    """doctor's one info row, only while the grant is on: the delegate names and
    the week's delegated-approval count. None when [queue] delegate is off - a
    quiet row would repeat what the absent grant already says."""
    names = grants(getattr(settings, "queue", None) or {})
    if not names:
        return None
    week = weekly(_delegated_entries(settings.workspace, scan=scan),
                  now or datetime.now())
    return (True, f"delegates: on - {', '.join(names)}; "
                  f"{week['approvals']} delegated approval(s) this week")
