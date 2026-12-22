"""A git push that can carry a gh account's credentials (spec C3).

A remote that names a `gh_user` is pushed with `GH_TOKEN` from
`gh auth token -u <user>` and gh as the credential helper - the recipe that
works by hand, so one install can push to a remote its default git credentials
cannot. Without a `gh_user` it is a plain `git push`. Never `--force`.

Every call is hidden (no console window from the pulse's pythonw) and capped at
120 s. `seams.run(argv, env=None) -> (code, output)` is the one thing tests fake.
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path
from types import SimpleNamespace

from agentflow_loop import hard_stop
from agentflow_loop.repo_env import clean_env

TIMEOUT_S = 120
_NO_WINDOW = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0


def _run(argv: list[str], env: dict | None = None) -> tuple[int, str]:
    """One hidden subprocess; (-1, "") when it cannot even be started or its
    tree overruns the cap (the tree is killed, never just the direct child)."""
    try:
        r = hard_stop.run_process(argv, timeout_s=TIMEOUT_S, text=True,
                                  creationflags=_NO_WINDOW, env=env)
    except (OSError, subprocess.TimeoutExpired):
        return -1, ""
    return r.returncode, (r.stdout + r.stderr).strip()


def default_seams() -> SimpleNamespace:
    return SimpleNamespace(run=_run)


def push(repo: Path, url: str, refspec: str, gh_user: str | None = None,
         seams=None, env_extra: dict | None = None) -> tuple[bool, str]:
    """Push `refspec` to `url`; (ok, detail). With `gh_user`, under that account's token.

    `env_extra` merges into the push's environment - the publish tool's
    GIT_SSH_COMMAND for a scoped deploy key rides here, never ambient.

    The base env is repo_env.clean_env(repo), not the caller's: the remote's
    hooks (and a hook-enabled target's pre-push) run the repo's own checks,
    which must not see this install's .venv under `uv run agentflow` (the
    2026-10-12 Svc_Dashboard merge push abort)."""
    seams = seams or default_seams()
    args = ["git", "-C", str(repo)]
    env = clean_env(repo)
    if gh_user:
        code, out = seams.run(["gh", "auth", "token", "-u", gh_user])
        token = out.strip()
        if code != 0 or not token:
            return False, f"gh auth token -u {gh_user}: {out or f'exit {code}'}"
        env["GH_TOKEN"] = token
        args += ["-c", "credential.helper=",
                 "-c", "credential.helper=!gh auth git-credential"]
    if env_extra:
        env.update(env_extra)
    code, out = seams.run(args + ["push", url, refspec], env=env)
    return code == 0, out
