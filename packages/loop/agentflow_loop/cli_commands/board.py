"""`agentflow board`: refresh the project board and its status page.

`board` and `focus` share one dispatch block on args.cmd - it lives here
verbatim; focus's module delegates to it rather than duplicating it."""

import sys

from agentflow_loop import focus_state, power

from ._shared import load_settings

NAME = "board"


def add_parser(sub) -> None:
    bd = sub.add_parser("board", help="refresh the project board and its status page")
    bd.add_argument("--fetch", action="store_true", help="git fetch every repo first (slow)")
    bd.add_argument("--offline", action="store_true", help="skip the GitHub listing")


def dispatch(args) -> int:
    settings = load_settings()
    if settings is None:
        return 2
    from agentflow_loop import board, deps as deps_mod
    if not board.enabled(settings):
        print("no board: set [board] file in agentflow.toml", file=sys.stderr)
        return 2
    if args.cmd == "focus":
        from agentflow_board import run as board_run
        delta = None
        if args.for_ is not None:
            delta = power.parse_duration(args.for_)
            if delta is None:
                print(f"bad --for {args.for_!r}: want a duration like 30m, 2h or 1h30m",
                      file=sys.stderr)
                return 2
            if args.level is None:
                print("--for only applies with --level", file=sys.stderr)
                return 2
        if args.clear:
            if args.level is not None:
                print("--clear takes no --level", file=sys.stderr)
                return 2
            print(board_run.set_focus(settings.board_file, None))
            focus_state.drop_to_soft(settings)   # the record is inert under no focus anyway
        elif not args.name and args.level is None:
            repos = board_run.focus_repos(settings.board_file, settings.board_focus_local)
            print(f"{repos or 'no focus set'} (level {focus_state.current(settings)})")
            return 0
        else:
            if args.name:
                try:
                    print(board_run.set_focus(settings.board_file, args.name))
                except KeyError:
                    print(f"no project called {args.name!r} on the board", file=sys.stderr)
                    return 2
            elif focus_state.current(settings) == "off":
                print("no focus set - name a project for --level to bind to",
                      file=sys.stderr)
                return 2
            if args.level is not None:
                focus_state.set_level(settings, args.level, for_=delta, set_by="cli")
            rec = focus_state.read(settings)
            until = f" until {power.clock(rec['until'])}" if rec and rec.get("until") else ""
            print(f"level {focus_state.current(settings)}{until}")
        fetch, offline = False, True
    else:
        fetch, offline = args.fetch, args.offline
    directives = deps_mod.default(settings, None).directives()
    directives = [d for d in directives if getattr(d, "repo", None) not in settings.protected]
    result = board.run(settings, directives, fetch=fetch, offline=offline)
    print(f"{result['projects']} projects | {result['active']} active | {len(result['proposals'])} proposals | "
          f"{result['waiting']} waiting on you | focus: {result['focus'] or '-'}")
    for label, text in result["proposals"]:
        print(f"  {label}: {text}")
    return 0
