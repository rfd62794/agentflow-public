"""`agentflow directive`: authoring helpers - `new` renders a formulaic
directive into <repo>/docs/directives/."""

from ._shared import load_settings

NAME = "directive"


def add_parser(sub) -> None:
    di = sub.add_parser("directive", help="authoring helpers: `new` renders a formulaic "
                                          "directive (resync, salvage, zero-skip, requeue, "
                                          "small-fix, review) into <repo>/docs/directives/")
    disub = di.add_subparsers(dest="directive_cmd", required=True)
    dnew = disub.add_parser("new", help="render one template kind as a Draft directive")
    dnew.add_argument("--kind", required=True,
                      choices=("resync", "salvage", "zero-skip", "requeue",
                               "small-fix", "review"))
    dnew.add_argument("--from", dest="from_ref", default=None,
                      help="the evidence ref or branch this directive is about, "
                           "e.g. directive/foo")
    dnew.add_argument("--repo", default=None,
                      help="the workspace repo the file lands in, or a checkout path "
                           "(default: this checkout)")
    dnew.add_argument("--title", default=None, help="the H1; also derives the filename")
    dnew.add_argument("--file", default=None,
                      help="explicit filename under docs/directives/ (must end .md)")
    dnew.add_argument("--assignee", default=None, help="the queue's Assigned-to row")
    dnew.add_argument("--model", default=None,
                      help="the queue's Model row (default swe-2-high)")
    dnew.add_argument("--set", dest="sets", action="append", default=None,
                      metavar="NAME=VALUE",
                      help="fill another template field (never why_this_exists/the_work "
                           "- the judgment content stays the author's)")
    ddoc = disub.add_parser("doctor", help="fix the mechanical directive defects that "
                                          "block dispatch: bare path citations, a bare "
                                          "Exec(git) need, backticked runtime-state "
                                          "paths - dry-run unless --apply")
    ddoc.add_argument("file", help="the directive file to diagnose")
    ddoc.add_argument("--apply", action="store_true",
                      help="write the fixed text back to the same file "
                           "(default: print the fixes, write nothing)")


def dispatch(args) -> int:
    settings = load_settings()
    if settings is None:
        return 2
    if args.directive_cmd == "doctor":
        from agentflow_loop import directive_doctor
        return directive_doctor.main(settings, args)
    from agentflow_loop import directive_new
    return directive_new.main(settings, args)
