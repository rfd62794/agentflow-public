"""`agentflow install-task`: register a scheduled task - tick (default), chat,
web, collective, mailbox, memory, chrome-watchdog, console-hider, machine-sample,
pulse, shell, overseer-terminal, devin-overseer, overseer-gate (printed, not
applied, unless --apply), boot-overseer (at-startup; needs elevation or
--logon-fallback) or core (the deterministic core's one at-startup task; same
elevation rule, --replace-boot-overseer migrates off the boot task)."""

from ._shared import load_settings

NAME = "install-task"


def add_parser(sub) -> None:
    it = sub.add_parser("install-task", help="register a scheduled task: tick (default), chat, web, "
                                             "collective, mailbox, memory, chrome-watchdog, console-hider, machine-sample, pulse, "
                                             "shell, overseer-terminal, devin-overseer or overseer-gate")
    it.add_argument("which", nargs="?", default="tick",
                    choices=("tick", "chat", "web", "collective", "mailbox", "mailbox-bridge",
                             "mailbox-replicate", "memory", "chrome-watchdog", "console-hider",
                             "machine-sample", "pulse", "shell",
                             "overseer-terminal", "devin-overseer", "overseer-gate",
                             "boot-overseer", "core", "watchdog"))
    it.add_argument("--shim", action="store_true",
                    help="fallback: launch through the venv pythonw.exe shim (two processes per "
                         "service) instead of the base interpreter directly")
    it.add_argument("--apply", action="store_true",
                    help="actually register (overseer-gate only prints the command without it)")
    it.add_argument("--enable", action="store_true",
                    help="register enabled (overseer-gate registers disabled without it)")
    it.add_argument("--no-recycle", action="store_true",
                    help="register without recycling the running task (mailbox only)")
    it.add_argument("--dry-run", action="store_true",
                    help="print the registration command and register nothing (boot-overseer)")
    it.add_argument("--uninstall", action="store_true",
                    help="remove the task instead of registering it (boot-overseer)")
    it.add_argument("--logon-fallback", action="store_true",
                    help="register an at-logon trigger instead of at-startup - no "
                         "elevation needed, fires only after someone logs on (boot-overseer, core)")
    it.add_argument("--replace-boot-overseer", action="store_true",
                    help="core only: unregister 'AgentFlow Boot Overseer' once the "
                         "core task is registered - the explicit migration")


def dispatch(args) -> int:
    settings = load_settings()
    if settings is None:
        return 2
    from agentflow_loop import install_task
    return install_task.main(settings, args.which,
                             apply=getattr(args, "apply", False),
                             enable=getattr(args, "enable", False),
                             recycle=not getattr(args, "no_recycle", False),
                             dry_run=getattr(args, "dry_run", False),
                             uninstall=getattr(args, "uninstall", False),
                             logon_fallback=getattr(args, "logon_fallback", False),
                             replace_boot_overseer=getattr(args, "replace_boot_overseer", False),
                             shim=getattr(args, "shim", False))
