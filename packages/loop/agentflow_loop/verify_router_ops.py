"""verify_router's call-site helpers (Verify_Lane_Width P1): the lane's
`serve_route` (route before fit and admit), `_run_request`'s `authority`
(auto mode re-derives with the new resolve_tier semantics), direct
`agentflow verify` routing, and `agentflow verify lanes [--json] [--audit]`.
Split from verify_router.py to keep both modules under 200 lines."""

from __future__ import annotations

import json
import sys
from collections import Counter
from datetime import datetime
from pathlib import Path

from agentflow_loop import verify_router, verify_tier


def serve_route(seams, settings, workspace_root, req: dict, state_dir=None):
    """verify_router.route for a ledger request inside `_serve_request`, with
    the lane's own remote and log line; None on any failure."""
    try:
        from agentflow_loop import verify_lane
        from agentflow_loop.verify_reports import _remote
        repo_root = Path(workspace_root) / str(req.get("repo") or "")
        return verify_router.route(
            seams, settings, repo_root, req,
            remote=_remote(repo_root, str(req.get("repo") or "")),
            state_dir=state_dir,
            log=lambda line: verify_lane._lane_log(seams, settings, line))
    except Exception:                                                # noqa: BLE001
        return None


def fast_tier(settings, repo: str, tier: str) -> bool:
    """The router-derived fast class: docs/skip, or targeted where the repo
    has targeted = "auto" with its scoped recipe and full backstop."""
    return tier in verify_router.FAST_TIERS or (
        tier == "targeted" and verify_router.targeted_auto(settings, repo))


def authority(settings, req: dict, today: tuple, classify) -> tuple:
    """(tier, cmd, files) `_run_request` runs. `today` is its own (tier, cmd,
    files, eligible) from the declared-floor classify; outside `auto` mode it
    stands unchanged. In `auto` mode `classify(None)` re-derives the diff's
    own tier and verify_router.auto_tier picks per the request's tier_mode."""
    tier, cmd, files, eligible = today
    if verify_router.mode_for(settings, str(req.get("repo") or "")) != "auto":
        return tier, cmd, files
    derived, dcmd, dfiles = classify(None)
    run = verify_router.auto_tier(settings, str(req.get("repo") or ""), req,
                                  derived, eligible)
    if run == derived:
        return derived, dcmd, dfiles
    if run == tier:
        return tier, cmd, files
    return "full", None, dfiles


def direct(args, settings=None, git=None, log=None) -> tuple | None:
    """Direct `agentflow verify <branch>` through the router: (tier, suite)
    to run instead of full, or None (run as today). Shadow mode logs only;
    `auto` mode runs the docs/skip tier for a docs-only diff unless
    `--force-full` or an explicit `--suite`. Never raises."""
    try:
        if settings is None:
            from agentflow_loop import config
            cfg = getattr(args, "config", None)
            settings = config.load(cfg) if cfg else config.load()
    except Exception:                                                # noqa: BLE001
        settings = None
    try:
        from agentflow_loop import verify as verify_mod
        git = git or verify_mod._git
        log = log or (lambda line: print(line, file=sys.stderr))
        repo_root = Path(getattr(args, "repo", ".") or ".").resolve()
        remote = getattr(args, "remote", "origin") or "origin"
        base = getattr(args, "base", "main") or "main"
        from agentflow_loop import verify_head
        found = verify_head.resolve(
            repo_root, args.branch,
            remotes=verify_head.order(repo_root, remote), expected_sha=None, git=git)
        if not found.sha:
            return None                      # verify() itself will report the miss
        remote, sha = found.remote or remote, found.sha
        force = bool(getattr(args, "force_full", False))
        req = {"id": f"direct-{sha[:12]}", "repo": repo_root.name,
               "branch": args.branch, "sha": sha, "base": base, "tier": "full",
               "tier_mode": "force-full" if force else "auto"}
        from types import SimpleNamespace
        # verify-only settings: a direct verify logs its shadow line but never
        # writes the router state file (no state_dir reaches route()).
        r = verify_router.route(SimpleNamespace(git=git),
                                SimpleNamespace(verify=getattr(settings, "verify", None)),
                                repo_root, req, remote=remote, log=log)
        if r is None or r.mode != "auto" or force or getattr(args, "suite", None) \
                or r.run_tier not in verify_router.FAST_TIERS:
            return None
        tier, cmd, _files = verify_tier.classify(
            git, repo_root, repo_root.name, f"{remote}/{base}", sha, remote,
            docs_globs=verify_router.docs_globs(settings, log), settings=settings)
        return (tier, cmd) if tier in verify_router.FAST_TIERS else None
    except Exception:                                                # noqa: BLE001
        return None


def audit(state_dir) -> dict:
    """The shadow records summarized: totals, requested-vs-derived
    disagreements, the workdays covered, and VIOLATIONS - a derived `docs`
    or `skip` for a diff touching a HOLD path or a runtime `.md`/`.txt`
    (must be zero before a repo flips to `auto`, section 9)."""
    recs = (verify_router._load(state_dir).get("shadow") or {}) if state_dir else {}
    rows = [dict(v, id=k) for k, v in recs.items() if isinstance(v, dict)]
    days = set()
    for row in rows:
        try:
            at = datetime.fromisoformat(str(row.get("at")))
            if at.weekday() < 5:
                days.add(at.date().isoformat())
        except ValueError:
            pass
    return {"records": len(rows), "workdays": len(days),
            "by_repo": dict(Counter(str(r.get("repo")) for r in rows)),
            "disagreements": [r for r in rows
                              if r.get("requested") != r.get("derived")],
            "violations": [r for r in rows
                           if r.get("derived") in verify_router.FAST_TIERS
                           and (r.get("held") or r.get("runtime_md"))]}


def audit_text(summary: dict) -> str:
    lines = [f"verify router audit: {summary['records']} shadow record(s), "
             f"{summary['workdays']} workday(s), "
             f"{len(summary['disagreements'])} disagreement(s), "
             f"{len(summary['violations'])} violation(s)"]
    for repo, n in sorted(summary["by_repo"].items()):
        lines.append(f"  {repo}: {n}")
    for tag, key in (("VIOLATION", "violations"), ("disagree", "disagreements")):
        for r in summary[key][:50]:
            lines.append(f"  {tag} {r['id']} {r.get('repo')} requested="
                         f"{r.get('requested')} derived={r.get('derived')} "
                         f"held={'yes' if r.get('held') else 'no'} runtime-md="
                         f"{'yes' if r.get('runtime_md') else 'no'}")
    return "\n".join(lines)


def lanes_main(args) -> int:
    """`agentflow verify lanes [--json] [--audit]` - read-only."""
    from agentflow_loop import config, verify_fast_lane
    try:
        cfg = getattr(args, "config", None)
        settings = config.load(cfg) if cfg else config.load()
    except Exception as exc:                                         # noqa: BLE001
        print(f"verify lanes: {exc}")
        return 1
    sd = getattr(settings, "state_dir", None)
    out = {"router_mode": verify_router.mode_for(settings, ""),
           "fast_lane": verify_fast_lane.status(settings)}
    if getattr(args, "audit", False):
        out["audit"] = audit(sd)
    if getattr(args, "json", False):
        print(json.dumps(out, indent=2, default=str))
        return 0
    print(f"verify router: mode {out['router_mode']} (global default)")
    print(f"fast lane: {out['fast_lane']}")
    if "audit" in out:
        print(audit_text(out["audit"]))
    return 0
