"""`agentflow up`: one command that ensures the harness supervisor is running
and opens the overseer overview. Idempotent, deterministic - no model call on
the default path; --claude/--devin/--agent launch CLI clients of the running
supervisor (deterministic-shell spec 4a)."""

from ._shared import load_settings

NAME = "up"


def add_parser(sub) -> None:
    p = sub.add_parser("up", help="ensure the harness supervisor is running and show "
                                  "the overseer overview (deterministic - no model "
                                  "call on the default path)")
    p.add_argument("--detach", action="store_true",
                   help="ensure the supervisor and return - no overview (logon tasks)")
    p.add_argument("--claude", action="store_true",
                   help="launch the claude overseer client of this supervisor")
    p.add_argument("--devin", action="store_true",
                   help="launch the devin client of this supervisor")
    p.add_argument("--agent", action="append", default=[], metavar="NAME",
                   help="launch a registered CLI agent client (repeatable; combines "
                        "with --claude/--devin)")
    p.add_argument("--once", action="store_true",
                   help="draw one frame and exit (non-TTY output implies this)")
    p.add_argument("--every", type=float, default=None, metavar="N",
                   help="seconds between frames (default 5, minimum 1)")


def dispatch(args) -> int:
    settings = load_settings()
    if settings is None:
        return 2
    return main(settings, args)


def main(settings, args, *, ensure=None, view=None, agents=None, reconcile=None) -> int:
    """Compose the launcher, the agent clients and the view - every piece
    injectable so tests never spawn a real process or draw."""
    from agentflow_loop import boot_reconcile, shell_agents, shell_launcher, shell_view
    outcome = (ensure or shell_launcher.ensure_running)(settings)
    detail = (f" (pid {outcome.pid})" if outcome.pid else "") + \
        (f" - {outcome.detail}" if outcome.detail else "")
    print(f"supervisor: {outcome.status}{detail}")
    if outcome.status == "failed":
        return 1
    try:
        (reconcile or boot_reconcile.run)(settings, "up")
    except Exception as exc:                                            # noqa: BLE001
        print(f"boot reconcile failed: {exc}")
    names = list(dict.fromkeys(
        (["claude"] if args.claude else []) + (["devin"] if args.devin else [])
        + list(args.agent or ())))
    if names:
        rc = (agents or shell_agents.launch_clients)(settings, names)
        if rc:
            return rc
    if args.detach:
        return 0
    return (view or shell_view.show)(settings, every_s=args.every, once_only=args.once)
