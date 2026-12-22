"""`agentflow work-desk`: one page for the whole workspace - repos, queue, decisions and the
harness. Deterministic, read-only, no model calls."""

from pathlib import Path

from ._shared import load_settings

NAME = "work-desk"


def add_parser(sub) -> None:
    wd = sub.add_parser(
        "work-desk",
        help="one page for the whole workspace: every repo's state, PRs and queue counts, open "
             "decisions and the harness (deterministic, read-only, no model call)")
    wd.add_argument("--json", action="store_true", help="print the model as JSON")
    wd.add_argument("--html", metavar="PATH", default=None,
                    help="write the self-contained HTML fragment to PATH")
    wd.add_argument("--repo-root", metavar="DIR", default=None,
                    help="the folder holding the repos (default: [install] workspace)")
    wd.add_argument("--no-network", action="store_true",
                    help="skip every gh call; PR columns read 'not looked up'")
    wd.add_argument("--decisions", metavar="PATH", default=None,
                    help="decisions file (default: docs/work_desk/decisions.toml)")


def dispatch(args) -> int:
    settings = load_settings()
    if settings is None:
        return 2
    import json
    from agentflow_loop.work_desk import collect, render_html, render_text, seams
    desk = collect.collect(
        settings, workspace=Path(args.repo_root) if args.repo_root else settings.workspace,
        network=not args.no_network, seams=seams.real(network=not args.no_network),
        decisions_path=args.decisions)
    if args.html:
        out = Path(args.html)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(render_html.render(desk), encoding="utf-8")
    if args.json:
        print(json.dumps(desk.to_dict(), indent=2))
    elif args.html:
        print(f"work-desk: wrote {out} ({len(desk.repos)} repos, "
              f"{len(desk.findings)} findings)")
    else:
        print(render_text.render(desk))
    return 0
