"""`agentflow pipeline`: workflows as steps of agent types - show | check |
run | status | done | roadblocks."""

from pathlib import Path

from ._shared import load_settings

NAME = "pipeline"


def add_parser(sub) -> None:
    pl = sub.add_parser("pipeline", help="workflows as steps of agent types: show | check "
                                         "(describe) | run | status | done (drive them) | "
                                         "roadblocks (roadblock-first ordering, read-only)")
    pl.add_argument("pipeline_cmd", choices=("show", "check", "run", "status", "done",
                                             "roadblocks"))
    pl.add_argument("name", nargs="?", default=None,
                    help="show/check: one pipeline (default: all); done: the parent directive file")
    pl.add_argument("step", nargs="?", default=None, help="done: the step a person finished")
    pl.add_argument("--project", type=Path, default=Path.cwd(),
                    help="the repo whose manifests count (default: here)")


def dispatch(args) -> int:
    if args.pipeline_cmd in ("show", "check"):
        # Settings-free like capabilities: the catalog is read from the checkout.
        from agentflow_agents import pipelines
        return pipelines.main(args)
    settings = load_settings()
    if settings is None:
        return 2
    # run | status | done drive the queue, so they need the install's workspace.
    from agentflow_loop import pipeline_runner
    return pipeline_runner.main(settings, args)
