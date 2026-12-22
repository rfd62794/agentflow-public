"""`spawn --where cloud-devin` without --dry-run: the live launch (spec 1.4).

spawn_dry_run.run routes here only after the protected-repo and cloud-claude
refusals, so every gate below is a hard stop BEFORE anything is created: the
body file, the admission lane plus the master dry_run flag, the repo's
canonical remote URL, the prompt secret scan, the API key. Only then does the
child row exist - create Queued, then the store's own Queued -> Approved ->
In progress moves - then the session POST, then the ledger row BEFORE any
poll (spec 1.4 step 5: a crash cannot orphan a paid session), the session URL
into the row's log, and the handle JSON on stdout. Everything from the
Approved row on is dispatch_launch's core, which the dispatcher's Execute-On
route runs too. The key never reaches stdout, stderr, the row, the log or the
prompt.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

from agentflow_loop.cloud_agents import dispatch_launch
from agentflow_loop.cloud_agents.spawn_dry_run import _base_for, read_body_file


def _actor(args, queue_service) -> str | None:
    """The same --as / cli_actor logic the local spawn path applies."""
    from agentflow_loop.cli_commands._shared import _dispatched_scoped_as
    if args.actor:
        return _dispatched_scoped_as(args.actor)
    return queue_service.cli_actor()


def run(args, settings, *, client=None) -> int:
    from directive_queue_mcp import service as queue_service
    from directive_queue_mcp import config as queue_config
    from directive_queue_mcp import store

    # --body-file is the directive text the session works from - required,
    # same shape as the dry run's refusal.
    if args.body_file is None:
        print("spawn: --where cloud-devin needs --body-file", file=sys.stderr)
        return 2
    try:
        directive_text = read_body_file(args.body_file)
    except OSError as exc:
        print(f"spawn: --body-file {args.body_file}: {exc}", file=sys.stderr)
        return 2

    # Admission: the fail-closed lane verdict, plus the master safety - a
    # config that still says dry_run may never send, whatever the gates say.
    cfg, reasons = dispatch_launch.admit(settings)
    if reasons:
        print(f"spawn: admission refused: {'; '.join(reasons)}", file=sys.stderr)
        dispatch_launch.note_refusal(settings, f"admission refused: {'; '.join(reasons)}")
        return 1

    pr = getattr(args, "pr", None)
    if getattr(cfg.pilot, "configured", False) or pr is not None:
        # The Tower pilot: a cloud row reviews a named PR, read-only. --pr
        # writes the Review-PR marker into the child's body so a later
        # dispatcher redispatch resolves the same review.
        from agentflow_loop.cloud_agents import lane
        if pr is None:
            print("spawn: [cloud_agents.pilot] is configured - --pr <n> is "
                  "required (a pilot cloud row reviews a named PR)",
                  file=sys.stderr)
            return 2
        if "Review-PR:" not in directive_text:
            directive_text = directive_text.rstrip() + f"\n\nReview-PR: {pr}\n"
        prep, err = dispatch_launch.prepare_review(
            repo=args.repo, slug=args.slug, directive_text=directive_text,
            settings=settings, cfg=cfg,
            repo_root=Path(queue_config.WORKSPACE_ROOT) / args.repo,
            base_branch=_base_for(args.repo),
            run_id=dispatch_launch.new_run_id("spawn"),
            rows=lane._read_runs(settings),
            protected=queue_config.PROTECTED_REPOS)
    else:
        # The repo URL comes from the checkout's own canonical remote - the
        # account/name guess produced https://github.com/rfd62794/PokeAgent for a
        # checkout whose real repo is Trailswarm. Missing means refuse, never guess.
        prep, err = dispatch_launch.prepare(
            repo=args.repo, slug=args.slug, directive_text=directive_text,
            settings=settings, branch=f"directive/{args.slug}",
            base_branch=_base_for(args.repo), run_id=dispatch_launch.new_run_id("spawn"))
    if prep is None:
        print(f"spawn: {err}", file=sys.stderr)
        dispatch_launch.note_refusal(settings, str(err))
        return 2

    actor = _actor(args, queue_service)
    if actor is None:
        print("spawn: --as may not claim a human or delegate actor from a "
              "dispatched run", file=sys.stderr)
        return 2
    title = args.title or " ".join(
        p[:1].upper() + p[1:] for p in args.slug.split("_") if p)
    # spec 3.1: the child row says where it runs - the field the dispatcher
    # honors for every other row.
    result = queue_service.create(
        args.repo, args.slug, parent=args.parent, status="Queued",
        title=title, body=directive_text, assigned_to=args.assign,
        model=args.model, kind=args.kind, actor=actor, execute_on="cloud-devin")
    if "error" in result:
        print(f"spawn: {result['error']}", file=sys.stderr)
        return 1
    child_name = result["file"]
    repo_root = Path(queue_config.WORKSPACE_ROOT) / result["repo"]
    child_path = repo_root / "docs" / "directives" / child_name
    run_id = prep.run_id
    try:
        # The first of the two store writes a dispatch claim performs:
        # nothing else may take Queued -> In progress, and a refusal leaves
        # the row as it is.
        store.update_status(child_path, repo_root, "Approved", "Queued",
                            actor, note=f"cloud-devin spawn (run {run_id})")
    except store.StoreError as exc:
        print(f"spawn: {exc}", file=sys.stderr)
        return 1

    def claim(branch):
        try:
            store.update_status(child_path, repo_root, "In progress", "Approved",
                                actor, branch=branch,
                                note=f"cloud-devin session pending (run {run_id})")
        except store.StoreError as exc:
            return str(exc)
        return None

    record, err = dispatch_launch.launch(
        prep, settings=settings, cfg=cfg, path=child_path, file=child_name,
        repo_root=repo_root, claim=claim, client=client,
        warn=lambda line: print(f"spawn: {line}", file=sys.stderr))
    if record is None:
        print(f"spawn: {err}", file=sys.stderr)
        return 1
    print(json.dumps(record))
    return 0
