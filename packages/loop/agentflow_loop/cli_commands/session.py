"""`agentflow session`: begin | beat | end | recover - the interactive-session
ledger and the dead-predecessor recovery plan (docs/SESSIONS.md)."""

import json

from ._shared import load_settings

NAME = "session"


def add_parser(sub) -> None:
    sp = sub.add_parser("session", help="interactive-session ledger: begin, beat, end; "
                                        "recover a confirmed-dead predecessor's mail, "
                                        "claims and unpushed work")
    verbs = sp.add_subparsers(dest="session_cmd", required=True)
    for name in ("begin", "beat", "end"):
        p = verbs.add_parser(name)
        p.add_argument("--session", default=None,
                       help="session id (default: AGENTFLOW_SESSION_ID, else "
                            "CLAUDE_SESSION_ID, else the id `begin` minted for this cwd)")
        p.add_argument("--json", action="store_true")
    verbs.choices["end"].add_argument("--reason", default="",
                                      help="why the session ended (recorded in the ledger)")
    rc = verbs.add_parser("recover", help="plan (or --apply) recovery of confirmed-dead "
                                          "predecessor sessions: mail cursor, roster end, "
                                          "interactive claims, unpushed work")
    rc.add_argument("--apply", action="store_true",
                    help="perform the plan and mark each predecessor recovered; "
                         "without it the plan is only printed")
    rc.add_argument("--json", action="store_true")
    rc.add_argument("--session", default=None,
                    help="the caller's session id (default: resolved as on begin)")


def _caller(settings, session_arg):
    """The calling session's identity: ledger id, queue actor, install name and
    its mailbox cursor name (best-effort - a hubless install just gets "")."""
    from agentflow_loop import session_ledger
    from directive_queue_mcp import service
    sid = session_arg or session_ledger.resolve_session_id(settings.state_dir)
    actor = service.cli_actor()
    cursor = ""
    try:
        from directive_queue_mcp import mailbox_client
        cursor = mailbox_client.settings(actor=actor).cursor_name
    except Exception:                                                # noqa: BLE001
        pass
    return sid, actor, str(settings.name), cursor


def _repo_paths(settings):
    from directive_queue_mcp import scanner
    return scanner.discover_repos(settings.workspace)


def _register_roster(sid: str, actor: str, install: str) -> str:
    """Best-effort roster row for the session, so `end`/recover's end_agent has
    an entry to close and mail addressed to a live entity forwards."""
    from directive_queue_mcp import mailbox_client
    s = mailbox_client.settings(actor=actor)
    if s.problems:
        return "mailbox: " + "; ".join(s.problems)
    mailbox_client.register(s.hubs, mailbox_client.token(s.token_file),
                            {"id": sid, "parent_id": "", "work_id": "",
                             "actor": actor, "install": install})
    return "roster registered"


def _close_roster(sid: str) -> str:
    from directive_queue_mcp import mailbox_client
    s = mailbox_client.settings()
    if s.problems:
        return "mailbox: " + "; ".join(s.problems)
    mailbox_client.end_agent(s.hubs, mailbox_client.token(s.token_file), sid)
    return "roster ended"


def _action_dict(a) -> dict:
    return {"kind": a.kind, "session_id": a.session_id, "detail": a.detail,
            "report_only": a.report_only, "done": a.done, "result": a.result}


def _caller_dict(caller) -> dict:
    return {"session_id": caller.session_id, "actor": caller.actor,
            "install": caller.install, "cursor_name": caller.cursor_name}


def _print_actions(actions, applied: bool) -> None:
    if not actions:
        print("session recover: no confirmed-dead predecessors - nothing to do")
        return
    verb = "applied" if applied else "planned"
    for a in actions:
        tail = f" -> {a.result}" if applied and a.result else ""
        flag = " (report only)" if a.report_only else ""
        print(f"  [{a.kind}]{flag} {a.session_id}: {a.detail}{tail}")
    print(f"session recover: {sum(1 for a in actions if not a.report_only)} actions "
          f"{verb}" + ("" if applied else " (dry run - --apply to perform)"))


def dispatch(args) -> int:
    settings = load_settings()
    if settings is None:
        return 2
    from agentflow_loop import session_ledger, session_recover
    sid, actor, install, cursor = _caller(settings, getattr(args, "session", None))
    after = session_ledger.dead_after_minutes(settings)

    def _plan(caller_sid: str):
        return session_recover.plan(
            settings.state_dir, settings.state_dir, _repo_paths(settings),
            caller=session_recover.Caller(caller_sid, actor, install, cursor),
            seams=session_recover.default_seams(settings), dead_after_min=after)

    if args.session_cmd == "begin":
        rec = session_ledger.begin(settings.state_dir, actor=actor, install=install,
                                   session_id=sid or None, cursor=cursor)
        try:
            roster = _register_roster(rec["session_id"], actor, install)
        except Exception as exc:                                    # noqa: BLE001
            roster = f"roster skipped: {exc}"
        actions = _plan(rec["session_id"])
        if args.json:
            print(json.dumps({"session_id": rec["session_id"], "actor": actor,
                              "install": install, "pid": rec["pid"], "roster": roster,
                              "plan": [_action_dict(a) for a in actions]}, default=str))
        else:
            print(f"session {rec['session_id']} began ({actor}@{install}, "
                  f"pid {rec['pid']}); {roster}")
            _print_actions(actions, applied=False)
        return 0

    if args.session_cmd == "beat":
        rec = session_ledger.beat(settings.state_dir, sid or None,
                                  actor=actor, install=install)
        if rec is None:
            print("session beat: no session id resolved - nothing recorded")
            return 1
        print(json.dumps(rec) if args.json else f"beat {rec['session_id']}")
        return 0

    if args.session_cmd == "end":
        rec = session_ledger.end(settings.state_dir, sid or None,
                                 reason=args.reason)
        if rec is None:
            print("session end: no session id resolved - nothing recorded")
            return 1
        try:
            roster = _close_roster(rec["session_id"])
        except Exception as exc:                                    # noqa: BLE001
            roster = f"roster end skipped: {exc}"
        if args.json:
            print(json.dumps({"ended": rec["session_id"], "roster": roster}))
        else:
            print(f"session {rec['session_id']} ended; {roster}")
        return 0

    actions = _plan(sid or "")
    if args.apply:
        actions = session_recover.apply(settings.state_dir, actions, by=sid or "",
                                        actor=actor,
                                        seams=session_recover.default_seams(settings))
    if args.json:
        print(json.dumps({"caller": _caller_dict(
            session_recover.Caller(sid or "", actor, install, cursor)),
            "applied": bool(args.apply),
            "actions": [_action_dict(a) for a in actions]}, default=str))
    else:
        _print_actions(actions, applied=bool(args.apply))
    return 0
