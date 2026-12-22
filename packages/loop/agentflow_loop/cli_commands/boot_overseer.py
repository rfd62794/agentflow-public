"""`agentflow boot-overseer`: the command the `AgentFlow Boot Overseer`
scheduled task runs at boot - a bounded readiness wait, then the supervisor
and the resident overseer driver (agentflow_loop.boot_overseer). Idempotent;
safe to re-run by hand."""

from ._shared import load_settings

NAME = "boot-overseer"


def add_parser(sub) -> None:
    sub.add_parser("boot-overseer", help="at-boot launcher: bounded readiness wait, then "
                                         "the supervisor + resident overseer driver "
                                         "(run by the AgentFlow Boot Overseer task)")


def dispatch(args) -> int:
    settings = load_settings()
    if settings is None:
        return 2
    from agentflow_loop import boot_overseer
    return boot_overseer.run(settings, boot_overseer.real_seams(settings))
