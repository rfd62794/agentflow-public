"""`agentflow doctor`: check this install."""

from ._shared import load_settings

NAME = "doctor"


def add_parser(sub) -> None:
    doc = sub.add_parser("doctor", help="check this install")
    doc.add_argument("--capabilities", action="store_true",
                     help="just the capability report: what this install can do")
    doc.add_argument("--json", action="store_true", help="print findings as JSON; exit 0/1/2")
    doc.add_argument("--fix", action="store_true", help="apply repairable findings, then run doctor")
    doc.add_argument("--reconcile-report", action="store_true",
                     help="one pass over every workspace repo: which directive "
                          "branches exist only on a mirror, and which diverged "
                          "from canonical (read-only - it fixes nothing)")
    doc.add_argument("--av-bench", action="store_true",
                     help="read-only AV benchmark: time git status + pytest "
                          "collect on scratch worktrees (before/after adding "
                          "Defender exclusions)")


def dispatch(args) -> int:
    settings = load_settings()
    if settings is None:
        return 2
    from agentflow_loop import doctor
    return doctor.main(settings, capabilities_only=args.capabilities, json_output=args.json,
                       fix=args.fix, reconcile=args.reconcile_report,
                       av_bench=args.av_bench)
