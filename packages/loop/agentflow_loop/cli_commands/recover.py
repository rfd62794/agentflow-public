"""`agentflow recover --dry-run`: print the ordered post-boot recovery steps it WOULD take
(supervisor, lanes, reconcile, overseers, session recover, mail bridge, task drift, doctor)
and take none. Phase 0 of the Safe_Reboot_And_Recovery directive; `--apply` arrives in a
later phase behind `[reboot] apply_lanes`."""

from ._shared import load_settings

NAME = "recover"


def add_parser(sub) -> None:
    p = sub.add_parser("recover", help="post-boot recovery: `--dry-run` prints the ordered "
                                       "steps it would take and takes none")
    p.add_argument("--dry-run", action="store_true",
                   help="print the plan only (the only mode in phase 0)")


def dispatch(args) -> int:
    if not getattr(args, "dry_run", False):
        print("recover: only --dry-run exists in phase 0 (no action is taken).")
        return 2
    settings = load_settings()
    if settings is None:
        return 2
    from agentflow_loop import recover
    print(recover.render(recover.dry_run(settings, recover.real_seams(settings))))
    return 0
