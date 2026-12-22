"""`agentflow repoman-brief <repo>`: print the RepoMan session brief - the
persona charter + AgentFlow's docs/REPOMAN.md + the repo's own block - so the
role is assumable with one command (`repoman-brief Blog | devin ...`, or paste
into any session)."""

import sys
from pathlib import Path

from ._shared import load_settings

NAME = "repoman-brief"


def add_parser(sub) -> None:
    rb = sub.add_parser("repoman-brief",
                        help="print the RepoMan brief for one repo - persona + "
                             "docs/REPOMAN.md + the repo's own block, ready to "
                             "paste into a session")
    rb.add_argument("repo", help="a repo name under the install workspace")
    rb.add_argument("--workspace", type=Path, default=None,
                    help="where the repos live (default: the install's workspace)")


def dispatch(args) -> int:
    settings = load_settings()
    if settings is None:
        return 2
    if args.repo in settings.protected:
        print(f"{args.repo}: a protected repo can never be granted to a RepoMan",
              file=sys.stderr)
        return 2
    workspace = Path(args.workspace) if args.workspace else settings.workspace
    repo_path = workspace / args.repo
    if not repo_path.is_dir():
        print(f"{args.repo}: no repo at {repo_path}", file=sys.stderr)
        return 2
    from agentflow_loop import config, repoman_runbook
    from agentflow_agents import catalog
    cat = catalog.scan(catalog.default_roots(None, config.REPO_ROOT, workspace))
    entry = cat.canonical("persona", "repo-manager")
    if entry is None:
        print("warning: no repo-manager persona in the catalog", file=sys.stderr)
    persona_text = catalog.persona_text(entry, cat) if entry is not None else ""
    runbook = config.REPO_ROOT / "docs" / "REPOMAN.md"
    runbook_text = runbook.read_text(encoding="utf-8") if runbook.exists() else ""
    from directive_queue_mcp import repoman_grants
    grants, _ = repoman_grants.load()
    grant = repoman_grants.find_grant(grants, args.repo)
    print(repoman_runbook.brief(repo_path, persona_text, runbook_text, grant),
          end="")
    return 0
