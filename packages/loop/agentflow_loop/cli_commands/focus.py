"""`agentflow focus`: set the project family the loop serves first."""

import sys

from agentflow_loop import focus_state, power

NAME = "focus"


def add_parser(sub) -> None:
    fc = sub.add_parser("focus", help="set the project the loop serves first")
    fc.add_argument("name", nargs="?")
    fc.add_argument("--clear", action="store_true")
    fc.add_argument("--add", metavar="REPO", help="add a project to the active focus family")
    fc.add_argument("--remove", metavar="REPO", help="remove a project from the active focus family")
    fc.add_argument("--list", action="store_true", help="list the active focus family")
    fc.add_argument("--level", choices=focus_state.LEVELS, default=None,
                    help="hold every dispatch outside the family (hard) or hyper "
                         "(same hold plus the pack/cadence directives)")
    fc.add_argument("--for", dest="for_", metavar="DURATION",
                    help="expire the level after this long: 30m, 2h, 1h30m")
    fc.add_argument("--plan", metavar="REPO", help="prefill the repo's direction "
                    "questionnaire, then draft a roadmap skeleton + Draft directives")
    fc.add_argument("--answers", metavar="FILE", help="the filled questionnaire (with --plan)")
    fc.add_argument("--max-directives", type=int, default=12)
    fc.add_argument("--dry-run", action="store_true")


def _unknown(unknown) -> int:
    for name in unknown:
        print(f"no project called {name!r} on the board", file=sys.stderr)
    return 2


def _level_line(settings, *, with_expiry: bool = False) -> str:
    rec = focus_state.read(settings)
    line = f"level {focus_state.current(settings)}"
    if rec and rec.get("until"):
        line += f" until {power.clock(rec['until'])}"
    elif with_expiry:
        line += " (no expiry)"
    return line


def _focus_line(board_obj) -> str:
    names = focus_state.family_names(board_obj)
    repos = sorted(focus_state.family_repos(board_obj))
    return f"focus: {', '.join(names)} (repos: {', '.join(repos) or '-'})"


def _print_list(settings, board_obj) -> None:
    names = focus_state.family_names(board_obj)
    if not names:
        print("no focus set (level off)")
        return
    print(f"family: {', '.join(names)}")
    print(_level_line(settings, with_expiry=True))


def _write_family(board_obj, names, message: str) -> None:
    focus_state.set_family(board_obj, names)
    board_obj.save()
    from agentflow_board import model
    model.commit_edit(board_obj.path, message[:200])


def _refresh(settings, deps_mod, loop_board) -> int:
    directives = deps_mod.default(settings, None).directives()
    directives = [d for d in directives if getattr(d, "repo", None) not in settings.protected]
    result = loop_board.run(settings, directives, fetch=False, offline=True)
    print(f"{result['projects']} projects | {result['active']} active | {len(result['proposals'])} proposals | "
          f"{result['waiting']} waiting on you | focus: {result['focus'] or '-'}")
    for label, text in result["proposals"]:
        print(f"  {label}: {text}")
    return 0


def _duration(args) -> tuple[bool, object]:
    delta = None
    if args.for_ is not None:
        delta = power.parse_duration(args.for_)
        if delta is None:
            print(f"bad --for {args.for_!r}: want a duration like 30m, 2h or 1h30m",
                  file=sys.stderr)
            return False, None
        if args.level is None:
            print("--for only applies with --level", file=sys.stderr)
            return False, None
    return True, delta


def _resolve_or_report(settings, board_obj, text) -> tuple[tuple[str, ...], int | None]:
    members, unknown = focus_state.resolve_names(settings, board_obj, text)
    if unknown:
        return members, _unknown(unknown)
    if not members:
        print("the focus family is empty", file=sys.stderr)
        return members, 2
    return members, None


def _adjust(settings, board_obj, args) -> int:
    if args.add and args.remove:
        print("use only one of --add and --remove", file=sys.stderr)
        return 2
    if args.name:
        print("--add/--remove take no focus name", file=sys.stderr)
        return 2
    if args.level is not None or args.for_ is not None:
        print("--add/--remove never change --level or --for", file=sys.stderr)
        return 2
    current = list(focus_state.family_names(board_obj))
    if not current:
        print("no focus set - name a project before adjusting it", file=sys.stderr)
        return 2
    text = args.add or args.remove
    members, status = _resolve_or_report(settings, board_obj, text)
    if status is not None:
        return status
    if args.add:
        for name in members:
            if name not in current:
                current.append(name)
    else:
        if not any(name in current for name in members):
            print(f"{text!r} is not in the active focus family", file=sys.stderr)
            return 2
        current = [name for name in current if name not in members]
        if not current:
            print("cannot remove the last focus family member; use --clear", file=sys.stderr)
            return 2
    _write_family(board_obj, current, f"board: focus family {', '.join(current)}")
    print(_focus_line(board_obj))
    print(_level_line(settings))
    return 0


def _quiet_board():
    """`(settings, board, has_family_record)` for dispatch routing, with no config error print."""
    try:
        from agentflow_loop import config
        settings = config.load()
    except Exception:
        return None, None, False
    board_obj = focus_state.load_board(settings)
    try:
        has_family = board_obj is not None and board_obj.setting("focus_family") is not None
    except AttributeError:
        has_family = False
    return settings, board_obj, has_family


def _family_semantics(args) -> bool:
    """Whether this invocation needs the multi-family path.

    Every invocation that existed before families still delegates to the shared
    board dispatch byte-for-byte when no family record is involved; the new path
    handles commas, configured family names, the adjust/list verbs, and writes
    over an existing family record so a later single-project focus cannot
    accidentally revive stale members.
    """
    if args.add or args.remove or args.list:
        return True
    if args.name and "," in args.name:
        return True
    settings, _board_obj, has_family = _quiet_board()
    if args.clear:
        return has_family
    if args.name and settings is not None:
        families = focus_state.configured_families(settings)
        if any(name.lower() == args.name.lower() for name in families):
            return True
    return has_family


def dispatch(args) -> int:
    if getattr(args, "plan", None):
        from ._shared import load_settings
        settings = load_settings()
        if settings is None:
            return 2
        from agentflow_loop import focus_plan
        return focus_plan.plan(args.plan, settings, answers=args.answers,
                               dry_run=args.dry_run, max_directives=args.max_directives)

    if not _family_semantics(args):
        from . import board
        return board.dispatch(args)

    from ._shared import load_settings
    settings = load_settings()
    if settings is None:
        return 2
    from agentflow_loop import board as loop_board, deps as deps_mod
    if not loop_board.enabled(settings):
        print("no board: set [board] file in agentflow.toml", file=sys.stderr)
        return 2
    board_obj = focus_state.load_board(settings)
    if board_obj is None:
        print("board unreadable: focus cannot change it", file=sys.stderr)
        return 2

    ok, delta = _duration(args)
    if not ok:
        return 2

    if args.clear:
        if args.level is not None:
            print("--clear takes no --level", file=sys.stderr)
            return 2
        if args.name or args.add or args.remove or args.list:
            print("--clear takes no name, --add, --remove or --list", file=sys.stderr)
            return 2
        focus_state.clear_family(board_obj)
        board_obj.save()
        from agentflow_board import model
        model.commit_edit(board_obj.path, "board: focus cleared")
        focus_state.drop_to_soft(settings)   # the record is inert under no focus anyway
        print("focus cleared")
    elif args.list:
        if args.name or args.add or args.remove or args.level is not None or args.for_ is not None:
            print("--list takes no name, --add, --remove, --level or --for", file=sys.stderr)
            return 2
        _print_list(settings, board_obj)
        return 0
    elif args.add or args.remove:
        status = _adjust(settings, board_obj, args)
        if status:
            return status
    elif not args.name and args.level is None:
        repos = loop_board.focus_repos(settings)
        print(f"{repos or 'no focus set'} (level {focus_state.current(settings)})")
        return 0
    else:
        if args.name:
            members, status = _resolve_or_report(settings, board_obj, args.name)
            if status is not None:
                return status
            label = ",".join(members)
            _write_family(board_obj, members, f"board: focus {label}")
            print(_focus_line(board_obj))
        elif focus_state.current(settings) == "off":
            print("no focus set - name a project for --level to bind to",
                  file=sys.stderr)
            return 2
        if args.level is not None:
            focus_state.set_level(settings, args.level, for_=delta, set_by="cli")
        print(_level_line(settings))
    return _refresh(settings, deps_mod, loop_board)
