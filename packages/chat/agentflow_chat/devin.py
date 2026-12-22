"""`devin: <repo>: <task>` from any channel: write a small directive and dispatch it to Devin.

Ported from Portfolio's trinity/chat.py (devin_do), channel-neutral.
"""

from __future__ import annotations

import re
from datetime import datetime
from pathlib import Path

_DO_RE = re.compile(r"^\s*([A-Za-z0-9_.\-]+)\s*:\s*(\S.*)$", re.DOTALL)


def parse_do(text: str) -> tuple[str, str] | None:
    match = _DO_RE.match(text or "")
    return (match.group(1), match.group(2).strip()) if match else None


def _slug(text: str, limit: int = 40) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")[:limit].strip("-")


def write_directive(repo_root: Path, task: str, now: datetime, channel: str) -> Path:
    folder = repo_root / "docs" / "directives"
    folder.mkdir(parents=True, exist_ok=True)
    label = channel.capitalize()
    path = folder / f"{label}_{now:%Y%m%d_%H%M}_{_slug(task)}_Directive.md"
    path.write_text(
        f"# {repo_root.name} - {channel} task from Robert ({now:%Y-%m-%d %H:%M})\n\n## Task\n\n{task}\n\n## Notes\n\n"
        f"- Requested by Robert from {channel} (`devin: {repo_root.name}: ...`). Keep the change small and focused on exactly this task.\n"
        "- Add or update tests where the repo has them, and run them.\n"
        "- If the task is unclear or bigger than it looks, stop and report Blocked with the question in note.\n",
        encoding="utf-8",
    )
    return path


def devin_do(text: str, now: datetime, workspace: Path, service, *, actor: str, channel: str,
             protected: frozenset = frozenset()) -> dict:
    parsed = parse_do(text)
    if parsed is None:
        return {"error": "use: devin: <repo>: <task>"}
    repo, task = parsed
    if repo in protected:
        return {"error": f"{repo} is protected; work on it by hand"}
    root = Path(workspace) / repo
    if not (root / ".git").exists():
        return {"error": f"no repo named {repo} in {workspace}"}
    path = write_directive(root, task, now, channel)
    queued = service.set_status(repo, path.name, "Queued", None, assigned_to="devin",
                                note=f"from {channel}", actor=actor)
    if "error" in queued:
        return queued
    return service.approve(repo, path.name, assigned_to="devin", actor=actor)
