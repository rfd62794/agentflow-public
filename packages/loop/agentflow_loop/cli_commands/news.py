"""`agentflow news`: what the other agents changed on main since this session
last looked."""

import sys

from agentflow_loop import config, power

NAME = "news"


def add_parser(sub) -> None:
    nw = sub.add_parser("news", help="what the other agents changed on main since this session last looked")
    nw.add_argument("--hook", action="store_true", help="UserPromptSubmit hook: read session JSON on stdin, print hook JSON")
    nw.add_argument("--no-fetch", action="store_true",
                    help="hook mode: skip the git fetch (the ambient pulse fetches keep origin/main fresh)")


def dispatch(args) -> int:
    return _news(args.hook, no_fetch=args.no_fetch)


def _news(as_hook: bool, no_fetch: bool = False) -> int:
    """Always exits 0 and prints nothing on any failure: a prompt hook that errors would get in
    the way of every message."""
    import json
    from agentflow_loop import news
    try:
        settings = config.load()
        session = "cli"
        cwd = ""
        if as_hook:
            try:
                data = json.loads(sys.stdin.read() or "{}")
            except ValueError:
                data = {}
            session = data.get("session_id") or "unknown"
            cwd = str(data.get("cwd") or "")
            # --no-fetch: a prompt hook must never block on git (a fetch past the
            # hook's time budget is a silent 127); the pulse fetches keep the
            # data fresh. scripts/news-hook.cmd passes it.
            if not no_fetch:
                news.fetch_if_stale(config.REPO_ROOT, settings.state_dir / "news-fetch.stamp")

        def _power_line() -> str:
            """The mode + overseer cadence a session should pace on (deduped per
            session inside for_session - it re-states 5m the prompt after max ends)."""
            rec = power.read(settings)
            mode = str((rec or {}).get("mode") or "normal")
            line = (f"power mode {mode.upper() if mode == 'max' else mode} - "
                    f"overseer beat {power.beat_minutes(settings):g}m")
            if rec and rec.get("until"):
                line += f" (until {power.clock(rec['until'])})"
            return line

        def _review_due() -> list[str]:
            """The Review pile's drain lines for this install's actor - the
            hook sees them once per change, only while a pile is at/over cap."""
            from agentflow_loop import review_drain
            from directive_queue_mcp import service
            return review_drain.due_lines(settings, actor=service.cli_actor())

        lines = news.for_session(config.REPO_ROOT, settings.state_dir, session,
                                 power_line=_power_line, review_due=_review_due)
        if as_hook:
            # The ledger hook (P0_Measure): one cheap in-process call inside
            # the same fail-silent region - its own except so a ledger error
            # can never swallow the lines this prompt already produced.
            try:
                from agentflow_loop import beat_ledger
                beat_ledger.record(settings.state_dir,
                                   "digest-empty" if not lines else "other",
                                   source="news-hook", model_turn=False,
                                   cfg=getattr(settings, "beat_ledger", None))
            except Exception:
                pass
            # The catchup marker's cli surface: a genuine user prompt is the
            # only real "you looked" signal the hook sees (Catchup 3.5). Its
            # own try/except, fail-silent like its neighbours.
            try:
                from agentflow_loop import catchup
                catchup.mark_seen(settings.state_dir, "cli")
            except Exception:
                pass
            # The session ledger's beat rides the same hook: this is the one
            # recurring call that runs INSIDE the interactive session (the
            # overseer sweep is install-scoped and could never tell sessions
            # apart), so it is what keeps a live session's record fresh.
            try:
                if session not in ("unknown", "cli"):
                    from agentflow_loop import session_ledger
                    from directive_queue_mcp import service
                    session_ledger.beat(settings.state_dir, session,
                                        actor=service.cli_actor(),
                                        install=settings.name, cwd=cwd or None)
            except Exception:
                pass
        nudge = None
        if as_hook and cwd:
            # The context ledger's one advisory line (Context_Budget_Directive
            # 3.3): past session_soft it says so and points at /compact and
            # `agentflow handoff --resume-brief`; it never becomes a second line.
            # Its own try/except: a nudge failure must not drop the coordination
            # lines for this prompt (fail silent, never block).
            try:
                from agentflow_budget import claude
                from agentflow_loop import context
                nudge = context.nudge(settings, claude.project_slug(cwd),
                                      None if session == "unknown" else session)
            except Exception:
                nudge = None
    except Exception:
        return 0
    if as_hook:
        payload = news.hook_payload(lines, nudge=nudge)
        if payload:
            print(json.dumps(payload))
    else:
        print("\n".join(lines) or "nothing new")
    return 0
