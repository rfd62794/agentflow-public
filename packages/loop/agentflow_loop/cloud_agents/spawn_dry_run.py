"""`spawn --where cloud-*`: the dry-run request preview (spec 3.1), and the
route to spawn_live for the real cloud-devin launch.

cli_commands/spawn.py calls run() only when --where is not "local", so the
local path is byte-identical. The dry run prints the exact session request -
prompt, tags, max_acu_limit, the masked Authorization header and the target
URL - and sends nothing: this module never receives an HttpClient, never
reads the key, and never calls queue_service.create. The admission verdict
the spec also wants in this output is D2's lane; the line says so.
"""

from __future__ import annotations

import json
import sys
import uuid
from datetime import datetime
from pathlib import Path

from agentflow_loop.cloud_agents import base_branch, devin_adapter, prompt, repo_url
from agentflow_loop.cloud_agents import settings as cloud_settings

#: The documented default per-session ceiling: [cloud_agents] max_acu_limit's
#: default in settings.load.
MAX_ACU_LIMIT = 5
#: Fallback only: the real base is base_branch.default_branch(<checkout>).
BASE_BRANCH = base_branch.FALLBACK


def read_body_file(path) -> str:
    """The --body-file text; a leading UTF-8 BOM (PowerShell 5.1 writes one)
    is stripped so it never reaches the session prompt."""
    return path.read_text(encoding="utf-8").removeprefix("﻿")


def _base_for(repo: str) -> str:
    from directive_queue_mcp import config as queue_config
    return base_branch.default_branch(Path(queue_config.WORKSPACE_ROOT) / repo)


def _repo_url(repo: str) -> str:
    """The repo URL for the dry-run prompt: the checkout's canonical remote
    when one resolves, else the old account/name guess flagged on stderr
    (never stdout) so synthetic repos still print a request."""
    url = repo_url.canonical_repo_url(repo)
    if url is not None:
        return url
    from directive_queue_mcp import config as queue_config
    account = queue_config.canonical_account(repo)
    print("repo url: unverified guess", file=sys.stderr)
    return f"https://github.com/{account}/{repo}"


def run(args, settings) -> int:
    """The whole --where != local path. Protected repos refuse before anything
    is built - cloud agents never run there."""
    from directive_queue_mcp import config as queue_config
    if args.repo in queue_config.PROTECTED_REPOS:
        print(f"spawn: {args.repo} is protected; cloud agents never run there",
              file=sys.stderr)
        return 2
    if args.where == "cloud-claude":
        print("spawn: cloud-claude is not built yet (D3)", file=sys.stderr)
        return 2
    if not args.dry_run:
        from agentflow_loop.cloud_agents import spawn_live
        return spawn_live.run(args, settings)
    if args.body_file is None:
        print("spawn: --where cloud-devin --dry-run needs --body-file",
              file=sys.stderr)
        return 2
    try:
        directive_text = read_body_file(args.body_file)
    except OSError as exc:
        print(f"spawn: --body-file {args.body_file}: {exc}", file=sys.stderr)
        return 2
    cfg = cloud_settings.load(settings)
    pr = getattr(args, "pr", None)

    run_id = f"spawn-dry-{datetime.now():%Y%m%d-%H%M%S}-{uuid.uuid4().hex[:6]}"
    if getattr(cfg.pilot, "configured", False) or pr is not None:
        # The Tower pilot's preview: the row must name a Review-PR and pass
        # the pilot gate; need_key=False - a preview never reads the secret.
        from agentflow_loop.cloud_agents import dispatch_launch, lane
        if pr is not None and "Review-PR:" not in directive_text:
            directive_text = directive_text.rstrip() + f"\n\nReview-PR: {pr}\n"
        if pr is None:
            print("spawn: [cloud_agents.pilot] is configured - --pr <n> is "
                  "required (a pilot cloud row reviews a named PR)",
                  file=sys.stderr)
            return 2
        prep, err = dispatch_launch.prepare_review(
            repo=args.repo, slug=args.slug, directive_text=directive_text,
            settings=settings, cfg=cfg,
            repo_root=queue_config.WORKSPACE_ROOT / args.repo,
            base_branch=_base_for(args.repo), run_id=run_id,
            rows=lane._read_runs(settings),
            protected=queue_config.PROTECTED_REPOS, need_key=False)
        if prep is None:
            print(f"spawn: pilot refused: {err}", file=sys.stderr)
            return 2
        prompt_text = prep.prompt_text
    else:
        branch = f"directive/{args.slug}"
        try:
            from agentflow_loop.cloud_agents import dispatch_launch
            persona_text, why = dispatch_launch._composed_persona()
            if why:
                print(f"spawn: {why}", file=sys.stderr)
                return 2
            prompt_text = prompt.build_prompt(
                directive_text=directive_text, persona_text=persona_text or "",
                repo_url=_repo_url(args.repo), base_branch=_base_for(args.repo),
                branch=branch, run_id=run_id,
                setup=cfg.setup_for(args.repo))
        except ValueError as exc:
            print(f"spawn: {exc}", file=sys.stderr)
            return 2
    request = devin_adapter.build_request(
        prompt_text, run_id=run_id, slug=args.slug, repo=args.repo,
        install=getattr(settings, "name", "") or "",
        max_acu_limit=cfg.acu_limit(),
        schema=devin_adapter.result_schema())
    print(f"POST {devin_adapter.BASE_URL}/organizations/<org id>/sessions")
    print("Authorization: Bearer ***")
    print("admission: not evaluated (D2)")
    print(json.dumps(request, indent=2))
    print("DRY RUN - nothing sent")
    return 0
