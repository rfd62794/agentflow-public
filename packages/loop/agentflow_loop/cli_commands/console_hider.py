"""`agentflow console-hider`: the resident helper that hides console windows
nobody opened (plink.exe / node / gcloud spawned by a windowless agent). `--once`
prints what it would do for each visible console window; `--dry-run` runs the
loop but only logs. The task installs through `agentflow install-task
console-hider`; the tick also starts it when it is not alive."""

from ._shared import load_settings

NAME = "console-hider"


def add_parser(sub) -> None:
    p = sub.add_parser("console-hider",
                       help="hide background console windows no interactive terminal owns")
    p.add_argument("--once", action="store_true",
                   help="print the verdict for each visible console window and exit (hides nothing)")
    p.add_argument("--dry-run", action="store_true",
                   help="run the loop but only log would-hide lines")


def dispatch(args) -> int:
    settings = load_settings()
    if settings is None:
        return 2
    from agentflow_loop import console_hider
    if args.once:
        console_hider.once()
        return 0
    if not console_hider.enabled(settings):
        print("console-hider: disabled ([windows] hide_background_consoles = false) or off Windows")
        return 0
    return console_hider.serve(settings, dry_run=args.dry_run)
