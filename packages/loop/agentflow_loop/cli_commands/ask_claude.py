"""`agentflow ask-claude`: file one bounded Judgment row a Claude-login pulse
answers (Judgment_Rows_Ask_Claude_Directive - a Devin overseer's escalation
surface; a judgment is never a build task)."""

import os
import sys
from datetime import datetime
from pathlib import Path

from ._shared import load_settings

NAME = "ask-claude"


def add_parser(sub) -> None:
    p = sub.add_parser("ask-claude",
                       help="file a Judgment row: one bounded question a "
                            "Claude-login install answers on its next flow pulse")
    p.add_argument("repo", help="the repo the question is about")
    p.add_argument("--slug", required=True,
                   help="the row's name: docs/directives/Judgment_<slug>_Directive.md")
    p.add_argument("--question", required=True, help="one bounded question")
    p.add_argument("--evidence-file", default=None,
                   help="verbatim evidence for the answer (text file, at most 6 KB)")
    p.add_argument("--option", action="append", dest="options", default=[],
                   metavar="TEXT", help="one answer option; repeat 2-4 times")
    p.add_argument("--lane", choices=["haiku", "sonnet"], default=None,
                   help="pin the model lane (default: the judgment lane rule)")
    p.add_argument("--asked-by", default=None,
                   help="the mailbox actor the answer is mailed to "
                        "(default: $DQ_ACTOR or $AGENTFLOW_AGENT)")


def dispatch(args) -> int:
    asked_by = args.asked_by or os.environ.get("DQ_ACTOR") \
        or os.environ.get("AGENTFLOW_AGENT")
    if not asked_by:
        print("set --asked-by or DQ_ACTOR", file=sys.stderr)
        return 2
    settings = load_settings()
    if settings is None:
        return 2
    repo = args.repo
    if "/" in repo or "\\" in repo or ".." in repo or not repo.strip():
        print(f"repo {repo!r} must be a bare repo name (no path separators "
              "or '..')", file=sys.stderr)
        return 2
    from directive_queue_mcp import config as queue_config, store
    protected = {r.lower() for r in (getattr(settings, "protected", ()) or ())}         | {r.lower() for r in queue_config.PROTECTED_REPOS}
    if repo.lower() in protected:
        print(f"refusing: {repo} is a protected repo; no Judgment row filed",
              file=sys.stderr)
        return 2
    repo_root = Path(settings.workspace) / repo
    evidence = ""
    if args.evidence_file:
        try:
            evidence = Path(args.evidence_file).read_text(encoding="utf-8")
        except OSError as exc:
            print(f"evidence-file: {exc}", file=sys.stderr)
            return 2
    from agentflow_loop import judgment_rows
    lane = args.lane or judgment_rows.choose_lane(
        args.question, evidence, args.options, queue_config.claude_default_lane())
    try:
        path = judgment_rows.write(repo_root, args.slug, question=args.question,
                                   evidence=evidence, options=args.options,
                                   asked_by=asked_by, lane=lane,
                                   now=datetime.now())
    except judgment_rows.JudgmentError as exc:
        print(exc, file=sys.stderr)
        return 2
    # The row is docs; commit_status self-guards ([queue] commit_status off on
    # this install is a stderr note, never an error).
    store.commit_status(repo_root, path, None, "Queued", asked_by)
    print(path)
    return 0
