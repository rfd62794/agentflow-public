"""The repo URL a cloud session prompt carries: the checkout's own canonical
remote, never the account/name guess.

The old _repo_url built https://github.com/{canonical_account}/{repo} - wrong
whenever the checkout's GitHub repo is named differently than the local folder
(the PokeAgent checkout's origin is rfd62794/Trailswarm, so a prompt would have
named a repo that does not exist and the cloud Devin would have nothing to
clone). canonical_remote_name already finds the local remote whose URL sits
under the canonical account; `git config --get remote.<name>.url` reads that
remote's URL as configured - `git remote get-url` would apply the host's
url.<base>.insteadOf rewrites (the Devin cloud VM maps github.com onto a
git-manager proxy) and leak the rewritten URL into the session prompt.
Credentials are stripped and the result normalised to
https://github.com/<acct>/<name>. Missing anything -> None: the live spawn
refuses rather than guess.
"""

from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path

from agentflow_loop.cloud_agents import prompt

_GIT_TIMEOUT = 30
_NO_WINDOW = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0

#: scp-style SSH remote (`git@<host>:<acct>/<name>.git`, also any other
#: user@host:path form). The host is not trusted: a canonical remote is a
#: GitHub remote, so ssh host aliases (github.com-personal) normalise onto
#: github.com - the account/path are what the canonical check matched on.
_SCP = re.compile(r"^[^/@\s]+@[^:/\s]+:(?P<path>.+)$")
_SSH_URL = re.compile(r"^ssh://(?:[^/@\s]+@)?[^/:\s]+(?::\d+)?/(?P<path>.+)$")


def _remote_url(root: Path, name: str) -> str | None:
    """The raw configured `remote.<name>.url` inside the checkout - a config
    read, never a fetch, and no insteadOf rewrite applied."""
    try:
        out = subprocess.run(["git", "config", "--get", f"remote.{name}.url"],
                             cwd=root, capture_output=True, text=True,
                             encoding="utf-8", errors="replace",
                             stdin=subprocess.DEVNULL,
                             creationflags=_NO_WINDOW, timeout=_GIT_TIMEOUT)
    except (OSError, subprocess.TimeoutExpired):
        return None
    if out.returncode != 0:
        return None
    return (out.stdout or "").strip() or None


def _normalize(url: str) -> str:
    """Prompt-safe form: userinfo off https URLs, scp/ssh forms onto
    https://github.com/<acct>/<name>, trailing .git dropped."""
    url = prompt.strip_userinfo(url)
    match = _SCP.match(url) or _SSH_URL.match(url)
    if match:
        url = f"https://github.com/{match.group('path')}"
    if url.endswith(".git"):
        url = url[: -len(".git")]
    return url


def canonical_repo_url(repo: str) -> str | None:
    """The repo's canonical GitHub remote URL, or None when the checkout, its
    canonical remote or the remote's URL is missing."""
    from directive_queue_mcp import config as queue_config
    root = Path(queue_config.WORKSPACE_ROOT) / repo
    if not (root / ".git").exists():
        return None
    name = queue_config.canonical_remote_name(root, repo)
    if not name:
        return None
    url = _remote_url(root, name)
    if not url:
        return None
    return _normalize(url) or None
