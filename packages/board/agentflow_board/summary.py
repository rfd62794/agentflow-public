"""The minimal layer one install shares with another: a per-project summary, nothing else."""

from __future__ import annotations

import base64
import json
import os
import subprocess
import tempfile
from datetime import datetime
from pathlib import Path

ALLOWED_KEYS = {"generated_at", "install", "focus", "projects"}
PROJECT_KEYS = {"name", "tier", "next", "waiting_count", "flags"}
_NO_WINDOW = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0


def build(rows, *, install: str, focus: str | None, now: datetime) -> dict:
    projects = []
    for row in rows:
        p = row.project
        projects.append({
            "name": p.name, "tier": p.tier, "next": p.next or "",
            "waiting_count": len(p.waiting or []),
            "flags": [[sev, text] for sev, text in row.flags if sev != "info"],
        })
    return {"generated_at": now.isoformat(timespec="minutes"), "install": install,
            "focus": focus, "projects": projects}


def write(path: Path, data: dict) -> Path:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=1), encoding="utf-8")
    return path


def _git(repo: Path, *args, input_text: str | None = None):
    return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, encoding="utf-8",
                          errors="replace", input=input_text,
                          stdin=None if input_text is not None else subprocess.DEVNULL,
                          creationflags=_NO_WINDOW)


def publish(repo_dir: Path, data: dict, *, branch: str = "board-summary",
            filename: str = "board-summary.json", push: bool = True, run=None) -> str:
    """Commit the summary as the only file on `branch`, without touching the checkout.

    Git plumbing (hash-object / mktree / commit-tree / update-ref) writes the commit directly,
    so the repo's working tree, index and current branch are never changed.
    """
    git = run or _git
    fd, tmp = tempfile.mkstemp(suffix=".json")
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(json.dumps(data, indent=1))
    try:
        blob = git(repo_dir, "hash-object", "-w", tmp).stdout.strip()
    finally:
        os.unlink(tmp)
    tree = git(repo_dir, "mktree", input_text=f"100644 blob {blob}\t{filename}").stdout.strip()
    parent = git(repo_dir, "rev-parse", "--verify", "-q", f"refs/heads/{branch}").stdout.strip()
    args = ["commit-tree", tree, "-m", f"board summary {data.get('generated_at', '')}"]
    if parent:
        args[2:2] = ["-p", parent]
    commit = git(repo_dir, *args).stdout.strip()
    if not commit:
        return "summary not published: commit failed"
    git(repo_dir, "update-ref", f"refs/heads/{branch}", commit)
    if push:
        r = git(repo_dir, "push", "-q", "origin", f"refs/heads/{branch}:refs/heads/{branch}")
        if r.returncode != 0:
            return f"summary committed to {branch} but not pushed: {r.stderr.strip()[:200]}"
    return f"summary published to {branch} ({commit[:7]})"


def _gh_fetch(spec: dict) -> str | None:
    env = dict(os.environ)
    try:
        token = subprocess.run(["gh", "auth", "token", "-u", spec["gh_user"]], capture_output=True, text=True,
                               timeout=30, stdin=subprocess.DEVNULL, creationflags=_NO_WINDOW).stdout.strip()
        if token:
            env["GH_TOKEN"] = token
        r = subprocess.run(["gh", "api", f"repos/{spec['repo']}/contents/{spec['path']}?ref={spec['ref']}"],
                           capture_output=True, text=True, timeout=60, env=env,
                           stdin=subprocess.DEVNULL, creationflags=_NO_WINDOW)
    except (OSError, subprocess.TimeoutExpired, KeyError):
        return None
    return r.stdout if r.returncode == 0 else None


def read_remote(spec: dict, *, fetch=None) -> tuple[dict | None, str]:
    raw = (fetch or _gh_fetch)(spec)
    if not raw:
        return None, f"could not fetch {spec.get('repo')}@{spec.get('ref')}"
    try:
        content = json.loads(raw)["content"]
        data = json.loads(base64.b64decode(content).decode("utf-8"))
    except (ValueError, KeyError, TypeError):
        return None, "summary unreadable"
    if not isinstance(data, dict) or not set(data) <= ALLOWED_KEYS:
        return None, "summary has unexpected fields"
    return data, ""
