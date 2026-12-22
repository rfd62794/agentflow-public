"""`agentflow repo add|show`: register a repo with the harness, or show its registration.

`repo add <name> --suite "<cmd>"` validates a RepoManifest (repo_register.validate)
then merges two things into the install's backlog_policy.yaml: the `repos` list
entry and `quality.checks.<name>.suite`. The merge goes through ruamel's
round-trip mode (the same convention agentflow_board.model uses for
projects.yaml) so a hand-edited policy file keeps its comments. The policy path
is settings.backlog_policy - `[install] backlog_policy` when set, else
<state_dir>/backlog_policy.yaml, the same resolution every load_policy caller
uses - so the command never creates a second policy file beside agentflow.toml.

The command also reports which of the repo's docs/DIRECTION.md and
docs/ROADMAP.md exist. It never creates them - the refill and roadmap passes
own that layer.
"""

import os
import sys
from pathlib import Path

from ._shared import load_settings

NAME = "repo"


def add_parser(sub) -> None:
    rp = sub.add_parser("repo", help="register a repo's suite command into the "
                                     "install's backlog_policy.yaml, or show its registration")
    rsub = rp.add_subparsers(dest="repo_cmd", required=True)

    ad = rsub.add_parser("add", help="register a repo - refuses a manifest with no "
                                     "verify command, a protected name, an unknown tier "
                                     "or a malformed sandbox need")
    ad.add_argument("name", help="the repo's folder name under [install] workspace")
    ad.add_argument("--suite", required=True, metavar="CMD",
                    help="the repo's own verify command (quality.checks.<name>.suite)")
    ad.add_argument("--tier", default="active", choices=("active", "infra", "parked"))
    ad.add_argument("--sandbox", action="append", default=[], metavar="RULE",
                    help="a devin_rules.json grant the repo's runs declare, e.g. "
                         "Exec(uv run pytest) or mcp__<server>__<tool>; repeatable")
    ad.add_argument("--coverage", type=int, default=None, metavar="PCT",
                    help="coverage percent target (quality.coverage.<name>)")
    ad.add_argument("--dry-run", action="store_true",
                    help="print the planned policy writes and exit 0 without writing")

    sh = rsub.add_parser("show", help="print a repo's registration")
    sh.add_argument("name")


def _yaml():
    """Round-trip YAML for the hand-edited policy file - the same settings
    agentflow_board.model._yaml uses so comments survive the merge."""
    from ruamel.yaml import YAML
    y = YAML()
    y.preserve_quotes = True
    y.width = 4096
    y.indent(mapping=2, sequence=4, offset=2)
    return y


def _load_doc(path: Path):
    from ruamel.yaml.comments import CommentedMap
    if not path.is_file():
        return CommentedMap(), False
    return _yaml().load(path.read_text(encoding="utf-8")) or CommentedMap(), True


def _docs_lines(repo_dir: Path) -> list[str]:
    """Which intent docs the repo has - reported, never created here."""
    return [f"docs/{name}: {'present' if (repo_dir / 'docs' / name).is_file() else 'missing'}"
            for name in ("DIRECTION.md", "ROADMAP.md")]


def _add(args, settings) -> int:
    from agentflow_loop import repo_register
    manifest = repo_register.RepoManifest(
        name=args.name, suite=args.suite, tier=args.tier,
        sandbox_needs=tuple(args.sandbox), coverage_target=args.coverage)
    reasons = repo_register.validate(manifest, protected=settings.protected)
    if reasons:
        for reason in reasons:
            print(f"refused: {reason}", file=sys.stderr)
        return 2
    policy_path = settings.backlog_policy
    try:
        doc, existed = _load_doc(policy_path)
    except Exception as exc:                                        # noqa: BLE001
        print(f"repo add: cannot read {policy_path}: {exc}", file=sys.stderr)
        return 2
    plan = repo_register.merge_policy(doc, manifest)
    repo_dir = Path(settings.workspace) / args.name
    print(f"policy: {policy_path}" + ("" if existed else " (new file)"))
    for line in plan:
        print(f"  {line}")
    for line in _docs_lines(repo_dir):
        print(f"  {line}")
    if args.dry_run:
        print("dry-run: nothing written")
        return 0
    policy_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = policy_path.with_name(policy_path.name + ".tmp")
    with open(tmp, "w", encoding="utf-8") as handle:
        _yaml().dump(doc, handle)
    os.replace(tmp, policy_path)
    print(f"repo {args.name}: registered")
    return 0


def _show(args, settings) -> int:
    from agentflow_loop import backlog
    policy_path = settings.backlog_policy
    policy = backlog.load_policy(policy_path)
    quality = policy.quality or {}
    entry = (quality.get("checks") or {}).get(args.name) or {}
    target = (quality.get("coverage") or {}).get(args.name)
    repo_dir = Path(settings.workspace) / args.name
    print(f"repo: {args.name}")
    print(f"  policy: {policy_path}")
    print(f"  registered: {args.name in policy.repos}")
    print(f"  suite: {entry.get('suite') or '(none)'}")
    print(f"  coverage: {target if target is not None else '(floor default)'}")
    print(f"  protected: {args.name in settings.protected}")
    print(f"  workspace dir: {'present' if repo_dir.is_dir() else 'absent'}")
    for line in _docs_lines(repo_dir):
        print(f"  {line}")
    if policy.load_error:
        print(f"  warning: {policy.load_error}")
    return 0


def dispatch(args) -> int:
    settings = load_settings()
    if settings is None:
        return 2
    return _show(args, settings) if args.repo_cmd == "show" else _add(args, settings)
