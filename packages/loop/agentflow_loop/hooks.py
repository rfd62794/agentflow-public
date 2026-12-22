"""`agentflow hooks install|guard|show`: the golden-path pre-push hook and the
live-checkout guard.

Robert's rule: no GitHub CI/CD, only local. A repo's checks run in a pre-push hook - and
RFDGameStudio's took 5 minutes a push, so two queue bookkeeping pushes serialised for 4+ minutes
each (laptop relay #40, 2026-09-24). The fix is reusable, so it lives here once:
docs/templates/githooks/pre-push runs the repo's check before a push, and skips it when every
path in the pushed range is docs (docs/ or a top-level *.md - the queue's commits, notes).

`install` copies the template to <repo>/.githooks/pre-push, writes the live-checkout guard
(reference-transaction) beside it, points `core.hooksPath` there, and records the check command
(`agentflow.check`) and docs-only patterns (`agentflow.docsOnly`) in the repo's git config. It
never overwrites a different hook without --force; the old one is kept beside it as <name>.bak.

The guard keeps the checkout it is installed in on main: a `reference-transaction` hook aborts
any HEAD symref move to another branch in the primary worktree (worktrees, detached HEADs and
rebases pass; AGENTFLOW_ALLOW_LIVE_BRANCH overrides). `guard` installs only that hook - for the
live checkout, whose pre-push hook stays whatever it already is. Git shows the hook HEAD
symref moves only from 2.46 on; on an older git `install`, `guard` and `show` say the guard
is inert instead of implying it protects anything.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from pathlib import Path

TEMPLATE = Path("docs") / "templates" / "githooks" / "pre-push"
GUARD_TEMPLATE = Path("docs") / "templates" / "githooks" / "reference-transaction"
GUARD_NAME = "reference-transaction"
_NO_WINDOW = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0


class HookError(RuntimeError):
    pass


def _git(repo: Path, *args: str) -> tuple[int, str]:
    try:
        done = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True,
                              timeout=30, creationflags=_NO_WINDOW)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return 1, str(exc)
    return done.returncode, (done.stdout or "").strip()


GUARD_MIN_GIT = (2, 46)


def _git_version() -> tuple[int, int] | None:
    """(major, minor) of the git on PATH, or None when it cannot be read."""
    try:
        out = subprocess.run(["git", "--version"], capture_output=True, text=True,
                             timeout=30, creationflags=_NO_WINDOW).stdout or ""
    except (OSError, subprocess.TimeoutExpired):
        return None
    m = re.search(r"(\d+)\.(\d+)", out)
    return (int(m.group(1)), int(m.group(2))) if m else None


def guard_inert_reason(version: tuple[int, int] | None = None) -> str:
    """Why the installed guard cannot refuse anything here, or "" when it can (or
    git's version is unreadable). Git only passes HEAD symref updates - the
    checkout/switch the guard refuses - to reference-transaction from 2.46 on;
    an older git runs the hook but never shows it a branch switch."""
    version = _git_version() if version is None else version
    if version is None or version >= GUARD_MIN_GIT:
        return ""
    have = ".".join(map(str, version))
    need = ".".join(map(str, GUARD_MIN_GIT))
    return (f"warning: git {have} does not pass branch switches to reference-transaction "
            f"(needs {need}+); the guard is installed but cannot refuse a checkout here")


def _template(root: Path | None, rel: Path) -> Path:
    if root is None:
        from agentflow_loop.config import REPO_ROOT
        root = REPO_ROOT
    return Path(root) / rel


def template(root: Path | None = None) -> Path:
    return _template(root, TEMPLATE)


def guard_template(root: Path | None = None) -> Path:
    return _template(root, GUARD_TEMPLATE)


def _write_hook(top_path: Path, name: str, body: bytes, force: bool, done: list[str]) -> None:
    """Copy `body` to <top>/.githooks/<name>. Never clobbers a different hook
    without force; the old one is kept beside it as <name>.bak."""
    dest = top_path / ".githooks" / name
    if dest.exists() and dest.read_bytes() != body:
        if not force:
            raise HookError(f"{dest} exists and differs from the template; --force replaces it "
                            f"(the old one is kept as {name}.bak)")
        shutil.copyfile(dest, dest.with_name(f"{name}.bak"))
        done.append(f"kept the old hook as {dest.with_name(f'{name}.bak')}")
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(body)
    dest.chmod(0o755)
    done.append(f"wrote {dest}")


def _top(repo: Path) -> Path:
    code, top = _git(repo, "rev-parse", "--show-toplevel")
    if code != 0:
        raise HookError(f"{repo} is not a git checkout")
    return Path(top)


def install(repo: Path, *, check: str = "", docs_only: str = "", force: bool = False,
            root: Path | None = None) -> list[str]:
    """Install the hook into `repo`; returns what was done, one line each."""
    repo = Path(repo)
    top_path = _top(repo)
    done = []
    _write_hook(top_path, "pre-push", template(root).read_bytes(), force, done)
    _write_hook(top_path, GUARD_NAME, guard_template(root).read_bytes(), force, done)
    settings = [("core.hooksPath", ".githooks")]
    if check:
        settings.append(("agentflow.check", check))
    if docs_only:
        settings.append(("agentflow.docsOnly", docs_only))
    for key, value in settings:
        code, out = _git(top_path, "config", key, value)
        if code != 0:
            raise HookError(f"git config {key} failed: {out}")
        done.append(f"git config {key} = {value}")
    return done + _inert_lines()


def _inert_lines() -> list[str]:
    reason = guard_inert_reason()
    return [reason] if reason else []


def guard(repo: Path, *, force: bool = False, root: Path | None = None) -> list[str]:
    """Install only the live-checkout guard into `repo`. Unlike install() it
    leaves pre-push and the check config alone - it exists for a live checkout
    whose own hooks stay whatever they are."""
    repo = Path(repo)
    top_path = _top(repo)
    done = []
    _write_hook(top_path, GUARD_NAME, guard_template(root).read_bytes(), force, done)
    code, out = _git(top_path, "config", "core.hooksPath", ".githooks")
    if code != 0:
        raise HookError(f"git config core.hooksPath failed: {out}")
    done.append("git config core.hooksPath = .githooks")
    return done + _inert_lines()


def show(repo: Path, root: Path | None = None) -> list[str]:
    repo = Path(repo)
    top_path = _top(repo)
    dest = top_path / ".githooks" / "pre-push"
    state = ("missing" if not dest.exists() else
             "the golden-path template" if dest.read_bytes() == template(root).read_bytes()
             else "a custom hook (differs from the template)")
    lines = [f"hook: {dest} - {state}"]
    guard_dest = top_path / ".githooks" / GUARD_NAME
    guard_state = ("missing" if not guard_dest.exists() else
                   "the live-checkout guard template"
                   if guard_dest.read_bytes() == guard_template(root).read_bytes()
                   else "a custom hook (differs from the template)")
    lines.append(f"guard: {guard_dest} - {guard_state}")
    if guard_dest.exists():
        lines += _inert_lines()
    for key, default in (("core.hooksPath", "(unset: .git/hooks)"),
                         ("agentflow.check", "(unset: scripts/check.ps1 or .sh, else nothing)"),
                         ("agentflow.docsOnly", "(unset: docs/ *.md)")):
        _, value = _git(top_path, "config", "--get", key)
        lines.append(f"{key}: {value or default}")
    return lines


def main(args) -> int:
    if args.hooks_cmd in ("agent-gate", "agent-start", "agent-release"):
        from agentflow_loop import agent_gate
        return agent_gate.main(args.hooks_cmd)
    try:
        if args.hooks_cmd == "install":
            lines = install(Path(args.repo), check=args.check or "",
                            docs_only=args.docs_only or "", force=args.force)
        elif args.hooks_cmd == "guard":
            lines = guard(Path(args.repo), force=args.force)
        else:
            lines = show(Path(args.repo))
    except (HookError, OSError) as exc:
        print(f"hooks: {exc}")
        return 1
    print("\n".join(lines))
    return 0
