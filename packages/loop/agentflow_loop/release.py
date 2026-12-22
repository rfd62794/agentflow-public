"""`agentflow version` and `agentflow release <x.y.z>`: the repo's release tags.

`version` prints the VERSION file. `release` - on a clean `main` only - bumps
VERSION, prepends a CHANGELOG.md section built from the merged-directive
subjects (`Queue: <file> <from> -> Done`) since the last tag, commits both
files and creates the annotated tag `v<x.y.z>`. It never pushes: the tag is
local and Robert pushes it himself.
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
from datetime import date
from pathlib import Path

from agentflow_loop import config, repo_env

VERSION_RE = re.compile(r"^\d+\.\d+\.\d+$")
DONE_RE = re.compile(r"^Queue: (.+) -> Done")
HEADER = "# Changelog"

_NO_WINDOW = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0


def git(repo: Path, *args) -> tuple[int, str]:
    """One `git -C <repo>` call -> (exit code, output); (-1, "") when it cannot run."""
    try:
        # clean_env: commit/tag can fire hooks; they must not see the caller's
        # venv under `uv run agentflow` (the 2026-10-12 leak).
        r = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True,
                           timeout=60, stdin=subprocess.DEVNULL, creationflags=_NO_WINDOW,
                           env=repo_env.clean_env(repo))
    except (OSError, subprocess.TimeoutExpired):
        return -1, ""
    return r.returncode, (r.stdout + r.stderr).strip()


def version() -> int:
    """`agentflow version`: print the VERSION file's contents."""
    try:
        print((config.REPO_ROOT / "VERSION").read_text(encoding="utf-8").strip())
    except OSError as exc:
        print(f"version: {exc}", file=sys.stderr)
        return 2
    return 0


def merged_directives(repo: Path, last_tag: str) -> list[str]:
    """`Queue: <file> ... -> Done` subjects since `last_tag` (all history when
    empty), capture group 1, deduped in order."""
    args = ("log", f"{last_tag}..HEAD", "--format=%s") if last_tag \
        else ("log", "--format=%s")
    code, out = git(repo, *args)
    titles = []
    if code != 0:
        return titles
    for line in out.splitlines():
        m = DONE_RE.match(line.strip())
        if m and m.group(1) not in titles:
            titles.append(m.group(1))
    return titles


def _section(version: str, titles: list[str], today: date) -> str:
    bullets = "\n".join(f"- {t}" for t in titles) if titles \
        else "- (no directive merges recorded since the last tag)"
    return f"## {version} — {today.isoformat()}\n\n{bullets}\n"


def _prepend_changelog(path: Path, section: str) -> None:
    """Newest section first, under the `# Changelog` header when there is one."""
    if not path.exists():
        path.write_text(f"{HEADER}\n\n{section}", encoding="utf-8")
        return
    old = path.read_text(encoding="utf-8")
    if old.startswith(HEADER):
        rest = old[len(HEADER):].lstrip("\n")
        path.write_text(f"{HEADER}\n\n{section}" + (f"\n{rest}" if rest else ""),
                        encoding="utf-8")
    else:
        path.write_text(f"{section}\n{old}", encoding="utf-8")


def run(repo: Path, release_version: str, today: date | None = None) -> int:
    today = today or date.today()
    if not VERSION_RE.match(release_version):
        print(f"release: bad version {release_version!r} - want x.y.z (e.g. 0.1.0)",
              file=sys.stderr)
        return 2
    code, branch = git(repo, "rev-parse", "--abbrev-ref", "HEAD")
    if code != 0 or branch.strip() != "main":
        print(f"release: must run on main (this checkout is on "
              f"{branch.strip() or 'unknown'})", file=sys.stderr)
        return 2
    code, status = git(repo, "status", "--porcelain")
    if code != 0:
        print(f"release: git status failed: {status or f'exit {code}'}", file=sys.stderr)
        return 2
    if status.strip():
        print("release: working tree is not clean - commit or stash first",
              file=sys.stderr)
        return 2
    code, out = git(repo, "describe", "--tags", "--abbrev=0")
    last_tag = out.strip().splitlines()[0] if code == 0 and out.strip() else ""
    titles = merged_directives(repo, last_tag)
    (repo / "VERSION").write_text(f"{release_version}\n", encoding="utf-8")
    _prepend_changelog(repo / "CHANGELOG.md", _section(release_version, titles, today))
    code, out = git(repo, "add", "VERSION", "CHANGELOG.md")
    if code == 0:
        code, out = git(repo, "commit", "-m", f"Release {release_version}")
    if code != 0:
        print(f"release: commit failed: {out or f'exit {code}'}", file=sys.stderr)
        return 1
    code, out = git(repo, "tag", "-a", f"v{release_version}", "-m",
                    f"Release {release_version}")
    if code != 0:
        print(f"release: tag failed: {out or f'exit {code}'}", file=sys.stderr)
        return 1
    print(f"tag v{release_version} created locally; Robert pushes it "
          f"(git push origin v{release_version} / git push origin main --tags).")
    return 0


def main(args) -> int:
    return run(config.REPO_ROOT, args.version)
