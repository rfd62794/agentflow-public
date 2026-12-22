"""`agentflow pr-platform`: show, suggest or set a PR's platform flag - Linux
safe, Windows safe or both (agentflow_loop.pr_platform, docs/VERIFY.md).

Needs no agentflow.toml: it talks to GitHub's REST API through `gh api`, so any
overseer on any install (or a cloud session) can read and set the flag."""

from __future__ import annotations

import json
import os
import subprocess

NAME = "pr-platform"
_NO_WINDOW = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0


def add_parser(sub) -> None:
    p = sub.add_parser(
        "pr-platform",
        help="show, suggest or set a PR's platform flag (linux | windows | both): "
             "which platform's green run is enough to merge it")
    p.add_argument("slug", help="owner/repo, e.g. rfd62794/agentflow")
    p.add_argument("pr", type=int, help="PR number")
    p.add_argument("--set", dest="flag", default=None,
                   help="write `Platform-safe: <flag>` into the PR body "
                        "(linux, windows or both)")
    p.add_argument("--apply-suggestion", action="store_true",
                   help="set the flag the diff suggests when the PR has none")
    p.add_argument("--json", action="store_true", help="print one JSON object")


def _gh(*args: str, stdin: str | None = None) -> str | None:
    """`gh api ARGS` -> stdout, or None on any failure. UTF-8 both ways (a PR
    body with an emoji survives a Windows cp1252 console), no inherited stdin,
    and the per-owner token override the board's own `gh` calls use."""
    from agentflow_board.prs import _gh_env, _repo_owner
    extra = {"stdin": subprocess.DEVNULL} if stdin is None else {"input": stdin}
    try:
        out = subprocess.run(["gh", "api", *args], capture_output=True, text=True,
                             encoding="utf-8", errors="replace", timeout=60,
                             check=False, creationflags=_NO_WINDOW,
                             env=_gh_env(_repo_owner(args)), **extra)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return out.stdout if out.returncode == 0 else None


def _json(raw: str | None, default):
    try:
        return json.loads(raw) if raw else default
    except ValueError:
        return None


def _files(slug: str, n: int) -> tuple[list[str], str] | None:
    files, diff, page = [], [], 1
    while True:
        raw = _gh(f"repos/{slug}/pulls/{n}/files?per_page=100&page={page}")
        if raw is None:
            return None
        rows = _json(raw, [])
        if not isinstance(rows, list):
            return None
        for row in rows:
            name = str(row.get("filename") or "")
            files.append(name)
            diff.append(f"+++ b/{name}\n{row.get('patch') or ''}")
        if len(rows) < 100:
            return files, "\n".join(diff)
        page += 1


def dispatch(args) -> int:
    from agentflow_loop import pr_platform
    if args.flag is not None and pr_platform.normalize(args.flag) is None:
        print(f"pr-platform: --set wants one of {', '.join(pr_platform.FLAGS)}")
        return 2
    raw = _gh(f"repos/{args.slug}/pulls/{args.pr}")
    if raw is None:
        print(f"pr-platform: could not read {args.slug}#{args.pr} (gh api failed)")
        return 2
    view = _json(raw, None)
    if not isinstance(view, dict):
        print(f"pr-platform: {args.slug}#{args.pr} came back unreadable")
        return 2
    current = pr_platform.flag_of(view)
    got = _files(args.slug, args.pr)
    suggested, why = pr_platform.suggest(*got) if got else (None, ["diff unreadable"])
    target = (pr_platform.normalize(args.flag) if args.flag is not None
              else suggested if args.apply_suggestion and current is None else None)
    wrote = False
    if target is not None and target != current:
        body = pr_platform.body_with_flag(view.get("body"), target)
        if _gh("-X", "PATCH", f"repos/{args.slug}/pulls/{args.pr}",
               "--input", "-", stdin=json.dumps({"body": body})) is None:
            print(f"pr-platform: could not write the flag on {args.slug}#{args.pr}")
            return 3
        current, wrote = target, True
    if args.json:
        print(json.dumps({"pr": args.pr, "flag": current, "suggested": suggested,
                          "reasons": why, "wrote": wrote}))
    else:
        shown = {"linux": "Linux safe", "windows": "Windows safe",
                 "both": "Linux and Windows safe"}.get(current or "", "unflagged")
        print(f"{args.slug}#{args.pr}: {shown}"
              + (" (written)" if wrote else "")
              + (f"; diff suggests {suggested} - {'; '.join(why)}" if suggested else ""))
    return 0
