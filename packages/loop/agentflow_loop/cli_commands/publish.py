"""`agentflow publish`: move rfd62794/AgentFlow through the one gated path -
main | branch <name> | --reconcile."""

from ._shared import load_settings

NAME = "publish"


def add_parser(sub) -> None:
    pub = sub.add_parser("publish", help="move rfd62794/AgentFlow through the one gated path: "
                                         "main | branch <name> | --reconcile - audited, "
                                         "fast-forward only ([publish] in agentflow.toml)")
    pub.add_argument("ref", nargs="?", default=None, help="'main' (default) or 'branch'")
    pub.add_argument("name", nargs="?", default=None,
                     help="the branch name for `publish branch`")
    pub.add_argument("--reconcile", action="store_true",
                     help="merge rfd62794's main into org main (merge commit, never rebase) "
                          "and push both remotes; refuses outright on a conflict")
    pub.add_argument("--dry-run", action="store_true",
                     help="print the ref, the old..new sha range and the check's verdict; "
                          "no git writes, no audit entry")


def dispatch(args) -> int:
    settings = load_settings()
    if settings is None:
        return 2
    # The gated rfd62794 path (Rfd_Publish_Tool): every call audits to
    # <state_dir>/rfd_publish_log.jsonl and refuses non-fast-forwards.
    from agentflow_loop import rfd_publish
    return rfd_publish.cli(settings, args)
