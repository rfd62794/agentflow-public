"""Is a git remote URL provably GitHub? The shared parser for
merge_ready.slug_of and merge_remotes.github_remotes.

https/ssh/scp forms with the literal `github.com` host parse directly; an
scp-style or ssh:// alias host (git@github.com-personal:o/r) only counts
when the first matching `Host` block in ~/.ssh/config resolves HostName to
github.com - an alias that resolves elsewhere or nowhere is excluded with a
note, never guessed to be GitHub (the 2026-11-09 wrong-fork incident:
`git@gitlab.com:o/r` used to pass as GitHub).
"""

from __future__ import annotations

import fnmatch
import re
from pathlib import Path

_URL_RES = (
    re.compile(r"^https?://(?:[^/@]+@)?([^/]+)/([^/]+)/([^/]+?)(?:\.git)?/?$", re.I),
    re.compile(r"^ssh://(?:[^/@]+@)?([^/]+)/([^/]+)/([^/]+?)(?:\.git)?/?$", re.I),
    re.compile(r"^[\w.-]+@([\w.-]+):([^/]+)/([^/]+?)(?:\.git)?/?$"),
)


def ssh_hostname(host: str, ssh_config_path=None) -> str | None:
    """The HostName of the first `Host` block matching `host` in the ssh
    config (first match wins; `Include` is not followed), or None."""
    path = Path(ssh_config_path) if ssh_config_path \
        else Path.home() / ".ssh" / "config"
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return None
    matched = False
    for raw in lines:
        key, _, value = raw.split("#", 1)[0].strip().partition(" ")
        pats = value.split()
        if key.lower() == "host":
            matched = any(fnmatch.fnmatch(host, p) for p in pats
                          if not p.startswith("!")) and \
                not any(fnmatch.fnmatch(host, p[1:]) for p in pats
                        if p.startswith("!"))
        elif matched and key.lower() == "hostname" and pats:
            return pats[0]
    return None


def slug_from_url(url: str, ssh_config_path=None) -> tuple[str | None, str]:
    """(owner/repo, host_note) when `url` provably reaches github.com -
    the literal host, or an ssh alias the config resolves there. (None,
    note) otherwise: an unresolved or foreign alias is never guessed."""
    m = next((rx.match(str(url).strip()) for rx in _URL_RES
              if rx.match(str(url).strip())), None)
    if not m:
        return None, "unrecognised remote url"
    host, owner, repo = m.groups()
    if host.lower() == "github.com":
        return f"{owner}/{repo}", ""
    resolved = ssh_hostname(host, ssh_config_path)
    if (resolved or "").lower() == "github.com":
        return f"{owner}/{repo}", f"{host} -> {resolved} via ssh config"
    return None, (f"{host} resolves to {resolved}, not github.com" if resolved
                  else f"{host} is not github.com (no ssh config match)")
