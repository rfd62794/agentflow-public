"""`agentflow decompose`: compute a deterministic `## Sub-tasks` checklist for
a `## Decompose`-marked directive (or `## Next steps` for an order slug) —
dry-run by default, `--apply` to write. Spawning stays expand/run's job."""

import sys

from ._shared import load_settings

NAME = "decompose"


def add_parser(sub) -> None:
    d = sub.add_parser("decompose", help="compute a deterministic ## Sub-tasks checklist for "
                                         "a marked directive (## Next steps for an order "
                                         "slug); dry-run unless --apply")
    d.add_argument("target",
                   help="a directive filename or path, or an order slug under docs/orders")
    d.add_argument("--repo", default=None,
                   help="which workspace repo (default: the unique workspace match)")
    d.add_argument("--by", default=None,
                   choices=("package", "module", "criteria", "deliverable"),
                   help="the rule when the file carries no ## Decompose section "
                        "(a marker in the text always wins)")
    d.add_argument("--apply", action="store_true",
                   help="write the checklist section (default: print the partition only)")
    d.add_argument("--force", action="store_true",
                   help="with --apply, overwrite a section that already has "
                        "checked/spawned lines")


def dispatch(args) -> int:
    settings = load_settings()
    if settings is None:
        return 2
    from agentflow_loop import decompose
    result = decompose.run(settings, args.repo, args.target, by=args.by,
                           apply=args.apply, force=args.force)
    if result.get("table"):
        print(result["table"])
    if "error" in result:
        print(f"decompose: {result['error']}", file=sys.stderr)
        return 1
    if result.get("applied"):
        print(f"applied: {result['path']}")
    else:
        print("dry-run: nothing written (pass --apply to write)")
    return 0
