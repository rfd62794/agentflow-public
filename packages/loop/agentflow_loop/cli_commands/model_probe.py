"""`agentflow model-probe`: run the fixed probe task on one model and record
its cost in probes.jsonl."""

from ._shared import load_settings

NAME = "model-probe"


def add_parser(sub) -> None:
    mp = sub.add_parser("model-probe", help="run the fixed probe task (docs/probes/model-probe.md) "
                                            "on one model and record its cost in probes.jsonl")
    mp.add_argument("slug", help="a model slug from `agentflow models list`")
    mp.add_argument("--timeout", type=float, default=20.0, metavar="MINUTES",
                    help="kill the run and record a failure after this long (default 20)")


def dispatch(args) -> int:
    settings = load_settings()
    if settings is None:
        return 2
    from agentflow_loop import model_probe
    return model_probe.main(settings, args)
