"""`agentflow machine-sample`: the whole-machine resource sampler.
`--once` runs one cycle and prints the scrubbed row; `--serve` is the
resident loop honouring pause/backoff (needs `[profile] enabled = true`)."""

import json
from datetime import datetime

from ._shared import load_settings

NAME = "machine-sample"


def add_parser(sub) -> None:
    p = sub.add_parser("machine-sample",
                       help="sample whole-machine resource use "
                            "(per-app groups, chrome roles, gpu)")
    p.add_argument("--once", action="store_true",
                   help="one cycle; print the scrubbed row and exit")
    p.add_argument("--serve", action="store_true",
                   help="the resident sampler loop (honours pause/backoff)")


def dispatch(args) -> int:
    settings = load_settings()
    if settings is None:
        return 2
    from agentflow_loop import machine_sampler, machine_sampler_io
    if args.once:
        result = machine_sampler.run_cycle(
            settings, machine_sampler_io.default_seams(),
            datetime.now().astimezone())
        print(json.dumps(result.get("row") or {"status": result["status"]}))
        return 0
    return machine_sampler.serve(settings)
