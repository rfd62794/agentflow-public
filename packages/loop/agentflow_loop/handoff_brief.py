"""The resume brief (`agentflow handoff --resume-brief`, Context_Budget_Directive 3.3).

Split out of handoff.py to keep that module under the size ratchet; handoff
re-exports every public and private name here, so existing imports keep working.
"""

from __future__ import annotations

from datetime import datetime
from pathlib import Path

RESUME_CAP = 12000          # characters; the fresh session should start near ~10k tokens


def _install_actors(settings) -> set[str]:
    """The actor names this install's queue writes wear: its scoped human actor
    (robert-claude-laptop), the harness's own actors and the dispatch identity."""
    from agentflow_loop import handoff          # late: handoff re-exports this module
    actors = {handoff.HANDOFF_ACTOR, handoff.TAKEOVER_ACTOR, "agentflow-beat", "devin"}
    try:
        from directive_queue_mcp import config as dq_config, service
        actors.add(service.cli_actor())
        actors.add(dq_config.human_actor("robert-claude"))
    except Exception:                                        # noqa: BLE001
        pass
    suffix = str(getattr(settings, "name", "") or "").rsplit("-", 1)[-1].lower()
    if suffix:
        actors |= {f"devin-{suffix}", f"claude-{suffix}",
                   f"robert-claude-{suffix}", f"tobor-{suffix}"}
    return {a for a in actors if a}


def _queue_today(settings, now: datetime) -> list[str]:
    """Status-log entries this install's actors wrote today, one line each."""
    from directive_queue_mcp import scanner
    today = now.strftime("%Y-%m-%d")
    actors = _install_actors(settings)
    rows = []
    try:
        infos = scanner.scan_workspace(Path(settings.workspace))
    except Exception:                                        # noqa: BLE001
        return rows
    for d in infos:
        for entry in getattr(d, "queue_log", ()) or ():
            # "2026-09-24 18:53 · robert-claude-laptop · none → Queued — note"
            parts = [p.strip() for p in str(entry).split("·")]
            if len(parts) < 3 or not parts[0].startswith(today):
                continue
            if parts[1] not in actors:
                continue
            rows.append(f"{d.repo}/{getattr(d, 'queue_name', '') or d.path.name}: "
                        f"{' · '.join(parts[2:])}")
    return rows[-25:]


def _transcript(roots, slug: str, session: str) -> Path | None:
    """The session's transcript under <claude root>/<slug>/ - direct, or nested
    the way a subagent's agent-<id>.jsonl sits under its parent's folder."""
    name = f"{session}.jsonl"
    for root in roots:
        base = Path(root) / slug
        direct = base / name
        if direct.is_file():
            return direct
        try:
            hit = next((p for p in base.rglob(name)), None) if base.is_dir() else None
        except OSError:
            hit = None
        if hit is not None:
            return hit
    return None


def resume_brief(settings, cwd: str, *, cap: int = RESUME_CAP,
                 now: datetime | None = None) -> Path | None:
    """Write `<state_dir>/resume-<session>.md` and return its path (None when the
    ledger has no context record for cwd's project yet).

    The brief is what a fresh session needs to pick this one up: this install's
    in-flight STATUS rows, the queue rows its actors touched today, open mail,
    and the transcript's last 10 turns clipped through brief.turn_entry - the
    whole thing under `cap` characters, so resuming costs ~3k tokens instead of
    the session's last-read context.
    """
    from agentflow_budget import claude
    from agentflow_loop import brief, context as ctx_loop, mail_beat, news, spend

    now = now or datetime.now()
    slug = claude.project_slug(cwd)
    latest = ctx_loop.read_latest(settings.state_dir).get(slug) or {}
    session = str(latest.get("session") or "")
    if not session:
        return None

    head = [f"# Resume brief - session {session}", "",
            "Start a fresh session and paste or open this file; "
            "then run `agentflow news` for what moved since.", ""]

    try:
        from agentflow_loop.config import REPO_ROOT
        status_md = (REPO_ROOT / "STATUS.md").read_text(encoding="utf-8")
    except OSError:
        status_md = ""
    suffix = str(getattr(settings, "name", "") or "").rsplit("-", 1)[-1].lower()
    rows = news.inflight_rows(status_md)
    mine = [r for r in rows if not suffix or suffix in r.lower()]
    if mine:
        head += ["## In flight (this install)",
                 *(f"- {r}" for r in mine), ""]

    touched = _queue_today(settings, now)
    if touched:
        head += ["## Queue rows this install touched today",
                 *(f"- {r}" for r in touched), ""]

    try:
        mail = [mail_beat.line(r) for r in mail_beat.unread(settings.state_dir)]
    except Exception:                                        # noqa: BLE001
        mail = []
    if mail:
        head += ["## Open mail", *(f"- {line}" for line in mail[:15]), ""]

    turns = []
    try:
        transcript = _transcript(spend.cfg(settings)["claude_roots"], slug, session)
        if transcript is not None:
            turns = [e for e in (brief.turn_entry(q, a)
                                 for q, a in claude.session_turns(transcript, 10)) if e]
    except Exception:                                        # noqa: BLE001
        turns = []

    body = "\n".join(head)
    if turns:
        body += "## Last turns\n"
        # Newest last; when the cap binds, the oldest turns are what it drops.
        kept = []
        for entry in reversed(turns):
            if len(body) + sum(len(k) + 3 for k in kept) + len(entry) + 3 > cap:
                continue
            kept.insert(0, entry)
        body += "".join(f"- {e}\n" for e in kept)
    if len(body) > cap:
        # cap - 2, not - 1: the "…\n" is 2 chars, so a cap-1 slice could land at cap+1.
        body = body[: cap - 2].rstrip() + "…\n"

    path = Path(settings.state_dir) / f"resume-{session}.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body, encoding="utf-8")
    return path
