"""`agentflow repoman-check`: the pre-queue gate for a RepoMan batch
(repoman_gates.py on repoman_gates_facts' gathered state). Read-only: it
writes nothing, queues nothing, mails nothing."""

import json
import sys
from dataclasses import asdict
from pathlib import Path

NAME = "repoman-check"


def add_parser(sub) -> None:
    p = sub.add_parser("repoman-check",
                       help="pre-queue gates on a RepoMan directive batch "
                            "(local git only; exit 1 on errors, 2 on "
                            "bad arguments or a protected repo)")
    p.add_argument("--repo", required=True,
                   help="path to the target checkout")
    p.add_argument("--files", nargs="+", default=None, metavar="F",
                   help="directive filenames under docs/directives/")
    p.add_argument("--all-new", action="store_true",
                   help="check every docs/directives/*.md absent from "
                    "origin/main (working tree and remote branches)")
    p.add_argument("--measured-count", type=int, default=None, metavar="N",
                   help="the suite's real baseline test count (baseline-stale)")
    p.add_argument("--child", default=None, metavar="ID",
                   help="the child id of the checkout's repo (e.g. shoal) - "
                        "gates the batch's filenames and scope paths against "
                        "that child; an unknown id exits 2")
    p.add_argument("--json", action="store_true", dest="json_out")


def _read_directive(repo: Path, state, run, name: str) -> str | None:
    """The batch file's text: the working tree first, then any remote branch
    or pull ref that carries it (a file can exist only on a branch - that is
    exactly what uncommitted-live must read to flag). The working-tree read
    resolves first and must stay inside docs/directives/ - a symlinked
    filename must not hand back a file elsewhere."""
    from agentflow_loop import repoman_gates_facts as facts
    rel = f"docs/directives/{name}"
    try:
        base = (repo / "docs" / "directives").resolve()
        f = (base / name).resolve()
        if f.parent == base and f.is_file():
            return f.read_text(encoding="utf-8", errors="replace")
    except OSError:
        pass
    for ref, paths in {**state.remote_files, **state.open_pr_files}.items():
        if rel in paths:
            return facts.show_text(repo, run, ref, rel)
    return None


def _batch(repo: Path, state, args, run) -> tuple[dict, list[str]]:
    """(filename -> text, problems): --files plus --all-new's every
    docs/directives/*.md absent from origin/main."""
    names = list(args.files or [])
    if args.all_new:
        seen = set(names)
        tree = sorted((repo / "docs" / "directives").glob("*.md")) \
            if (repo / "docs" / "directives").is_dir() else []
        candidates = [f"docs/directives/{f.name}" for f in tree]
        for paths in (*state.remote_files.values(),
                      *state.open_pr_files.values()):
            candidates += sorted(paths)
        for rel in candidates:
            name = rel.rsplit("/", 1)[-1]
            if rel not in state.main_files and name not in seen:
                seen.add(name)
                names.append(name)
    batch, problems = {}, []
    for name in names:
        # --files takes bare filenames: a separator or a `..` path component
        # would read outside docs/directives/ (`..\..\outside.md` reached a
        # .md outside the repo on Windows, where rsplit('/') strips
        # nothing). `..` inside a single component - `a..b.md` - is a
        # legitimate name, not traversal.
        parts = name.replace("\\", "/").split("/")
        if "/" in name or "\\" in name or ".." in parts:
            problems.append(
                f"repoman-check: refusing --files name {name!r} - pass a "
                "bare docs/directives/ filename")
            continue
        if not name.endswith(".md") and not (repo / "docs" / "directives"
                                             / name).is_file():
            name += "_Directive.md"
        text = _read_directive(repo, state, run, name)
        if text is None:
            problems.append(f"repoman-check: cannot read {name}")
            continue
        batch[name] = text
    return batch, problems


def dispatch(args) -> int:
    import subprocess
    from directive_queue_mcp import config
    repo = Path(args.repo).resolve()
    # the check keys on the checkout's dir name, so also strip the
    # `<Repo>--<branch>` worktree suffix - a protected repo's worktree names
    # no protected repo but is one.
    names = {repo.name, repo.name.split("--", 1)[0]}
    if names & config.PROTECTED_REPOS:
        print(f"repoman-check: {repo.name} is a protected repo",
              file=sys.stderr)
        return 2
    if not repo.is_dir() or not (repo / ".git").exists():
        print(f"repoman-check: {repo} is not a git checkout", file=sys.stderr)
        return 2
    if not args.files and not args.all_new:
        print("repoman-check: pass --files and/or --all-new", file=sys.stderr)
        return 2
    child = None
    if getattr(args, "child", None):
        from agentflow_board import children as board_children
        from agentflow_loop import repoman_child
        # the worktree suffix goes the way the protected-repo check strips
        # it: the child is addressed through the master's own dir.
        master = repo.name.split("--", 1)[0]
        try:
            ctx = repoman_child.resolve_context(
                repo.parent, f"{master}/{args.child}")
        except (KeyError, ValueError) as exc:
            print(f"repoman-check: {exc.args[0]}", file=sys.stderr)
            return 2
        others = tuple(
            (c.id, (c.path,) if c.docs_path in (None, c.path)
             else (c.path, c.docs_path))
            for c in board_children.load(repo.parent / master)
            if c.id != ctx.child)
        child = (ctx, others)
    from agentflow_loop import repoman_gates, repoman_gates_facts
    run = subprocess.run
    state = repoman_gates_facts.gather(repo, run=run)
    batch, problems = _batch(repo, state, args, run)
    for problem in problems:
        print(problem, file=sys.stderr)
    if not batch:
        return 2
    gates = repoman_gates.check_batch(
        state, batch, measured_count=args.measured_count, child=child)
    errors = sum(1 for g in gates if g.severity == "error")
    summary = (f"{errors} error(s), {len(gates) - errors} warning(s) across "
               f"{len(batch)} file(s); origin/main as of "
               f"{state.origin_main_sha or 'unavailable'}")
    if args.json_out:
        print(json.dumps({"repo": str(repo), "files": sorted(batch),
                          "origin_main": state.origin_main_sha,
                          "errors": errors, "warnings": len(gates) - errors,
                          "gates": [asdict(g) for g in gates]}, indent=1))
    else:
        for g in gates:
            print(f"{g.severity}  {g.code}  {g.directive or '-'}: {g.message}")
        print(f"repoman-check: {summary}")
    return 1 if errors else 0
