"""`agentflow models`: the Devin model inventory - refresh | list | report |
compat."""

from ._shared import load_settings

NAME = "models"


def add_parser(sub) -> None:
    mo = sub.add_parser("models", help="the Devin model inventory: refresh | list | report | compat")
    mosub = mo.add_subparsers(dest="models_cmd", required=True)
    mosub.add_parser("refresh", help="re-fetch `devin models list` into state_dir/models/")
    mosub.add_parser("list", help="show the catalog snapshot (warns when stale)")
    mosub.add_parser("changes", help="what the last refresh changed (free/paid, price, added, removed) and "
                                     "free offers ending soon; exit 10 when there is something to act on")
    mosub.add_parser("report", help="per-model sessions, tokens, credits, ACU, runs, success rate, "
                                    "plus the probes table")
    moc = mosub.add_parser("compat", help="probe every registered model over the fixed task "
                                          "set; results land in state_dir/models/ and feed "
                                          "lane quarantine")
    moc.add_argument("--model", default=None, help="probe only this spec (default: every "
                                                   "registry row)")
    moc.add_argument("--timeout", type=float, default=2.0, metavar="MINUTES",
                     help="per-call timeout (default 2)")


def dispatch(args) -> int:
    settings = load_settings()
    if settings is None:
        return 2
    from agentflow_loop import models
    return models.main(settings, args)
