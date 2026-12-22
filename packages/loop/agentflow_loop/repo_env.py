"""The environment a repo-facing child of a lane gets: the caller's, minus
the caller's own virtualenv.

`uv run agentflow verify|merge|dispatch` puts this install's `.venv/Scripts`
first on PATH and sets VIRTUAL_ENV. A child a lane spawns for the *target*
repo - its `agentflow.check`, a recipe step, or a git hook fired by
push/merge/commit - inherits both, so a bare `python`/`pytest` resolves to
AgentFlow's interpreter, not the repo's. Observed 2026-10-12 on Svc_Dashboard,
a non-uv repo: verify's suite and merge's fast-forward push pre-push hook ran
under AgentFlow's venv, `google.cloud.firestore` was not there, verify
reported NOT SAFE and the push aborted
(docs/directives/Verify_Merge_Lane_Path_Leak_Directive.md). The dispatch lane
already scrubs its spawned agent's env (directive_queue_mcp.runner.clean_env);
this is the same rule for the seams the lanes drive directly. A uv repo is
unaffected either way - `uv run` inside its checkout resolves the right
environment itself.
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

#: Interpreter-env vars that would point a repo command at a foreign env - the
#: drop list devin_cli_mcp.env and the dispatch runner already use. VIRTUAL_ENV
#: is handled separately: it survives only when it IS the child's own .venv.
_DROP = ("PYTHONHOME", "PYTHONSTARTUP", "PYTHONPATH")

#: The ssh a network git leg of a tick seam gets when the user configured none:
#: a remote stalled at connect fails in 10 s, and an ssh that wants to prompt
#: (passphrase, host key - it reads the console, not DEVNULL stdin, so under a
#: session-0 task nothing can ever answer) fails at once instead of holding the
#: tick (docs/notes/2026-11-14-tick-stall-identity-fetch-orphan-pipe.md).
#: peer_seen keeps the queue package's own copy - a standalone queue has no loop.
BOUNDED_SSH = "ssh -o ConnectTimeout=10 -o BatchMode=yes"
#: Only these verbs talk to a remote; a local `git show` never starts ssh.
NETWORK_VERBS = frozenset({"fetch", "push", "pull", "ls-remote", "clone"})
_NO_WINDOW = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0


def _norm(path) -> str:
    """One spelling per path: real separators, resolved case on Windows."""
    return os.path.normcase(os.path.normpath(str(path)))


def _own_venv(cwd) -> frozenset:
    """The normcased forms `<cwd>/.venv` may wear on PATH: the literal path and
    its realpath - verify's throwaway tree gets the checkout's .venv LINKED in,
    so an activated entry names the checkout's path, not the tree's."""
    if not cwd:
        return frozenset()
    venv = Path(cwd) / ".venv"
    forms = {_norm(venv)}
    try:
        forms.add(_norm(os.path.realpath(venv)))
    except OSError:
        pass
    return frozenset(forms)


def _under(entry: str, base: str) -> bool:
    """`entry` is `base` or lives somewhere inside it (normcased compare)."""
    n = _norm(entry)
    return n == base or n.startswith(base + os.sep)


def _entry_venv(entry: str) -> str | None:
    """The `.venv` dir a PATH entry lives in - path segments, not a substring,
    so `tools/.venv2` or `.venv-backup` never match - or None."""
    segs = _norm(entry).split(os.sep)
    return os.sep.join(segs[: segs.index(".venv") + 1]) if ".venv" in segs else None


def _foreign_venv(entry: str, own: frozenset, active: str | None) -> bool:
    """A PATH entry inside a virtualenv that is not the child's own `.venv`."""
    if any(_under(entry, o) for o in own):
        return False
    if _entry_venv(entry) is not None:
        return True
    # VIRTUAL_ENV need not be called .venv - any entry under the active env is
    # foreign the same way.
    return bool(active) and _under(entry, _norm(active))


def clean_env(cwd=None) -> dict:
    """os.environ with the caller's virtualenv scrubbed for a child at `cwd`.

    VIRTUAL_ENV survives only when it names `<cwd>/.venv` itself - a caller
    who activated the target repo's own env hands that repo its own
    interpreter, which is exactly what the child would resolve anyway. Every
    PATH entry inside a `.venv` dir, or under VIRTUAL_ENV, is dropped unless
    it is that same own venv - a bare `pytest` then resolves the repo's or
    the system interpreter instead of the lane's (the Svc_Dashboard leak).
    `cwd=None` scrubs without an own-venv anchor.
    """
    env = {k: v for k, v in os.environ.items() if k not in _DROP}
    own = _own_venv(cwd)
    active = os.environ.get("VIRTUAL_ENV")
    if active and not any(_under(active, o) for o in own):
        env.pop("VIRTUAL_ENV", None)
    path = env.get("PATH")
    if path:
        env["PATH"] = os.pathsep.join(
            p for p in path.split(os.pathsep)
            if p and not _foreign_venv(p, own, active))
    return env


def _verb(args) -> tuple[str | None, bool]:
    """(the git subcommand in `args`, whether a `-c core.sshCommand=` precedes it)."""
    it, own = iter(map(str, args)), False
    for a in it:
        if a in ("-c", "-C"):
            value = next(it, "")
            own |= a == "-c" and value.lower().startswith("core.sshcommand=")
        elif not a.startswith("-"):
            return a, own
    return None, own


def _config_ssh(repo, env: dict) -> bool:
    """True when the repo's git config (or GIT_CONFIG_* in `env`) sets
    core.sshCommand - and when that cannot be read: unknown is left alone."""
    from agentflow_loop import hard_stop      # lazy: repo_env stays a leaf on import
    try:
        r = hard_stop.run_process(["git", "-C", str(repo), "config", "--get",
                                   "core.sshCommand"], timeout_s=10, env=env, text=True,
                                  encoding="utf-8", errors="replace",
                                  creationflags=_NO_WINDOW)
    except (OSError, subprocess.SubprocessError):
        return True
    return r.returncode != 1   # 1 = unset; 0 = set; anything else = cannot tell


def bounded_ssh(env: dict, args, repo=None) -> dict:
    """`env` plus GIT_SSH_COMMAND=BOUNDED_SSH for a network git verb - only when
    the user configured no ssh of their own. git ranks GIT_SSH_COMMAND above
    core.sshCommand above GIT_SSH, so setting it over any of them would drop a
    user's `-i key` or wrapper (PR #1069 review, 2026-12-06): a caller's or the
    ambient GIT_SSH_COMMAND, GIT_SSH, `-c core.sshCommand=` in `args` and a
    configured core.sshCommand each win, and `env` comes back unchanged."""
    verb, own = _verb(args)
    if (verb not in NETWORK_VERBS or own or env.get("GIT_SSH_COMMAND")
            or env.get("GIT_SSH") or (repo is not None and _config_ssh(repo, env))):
        return env
    return {**env, "GIT_SSH_COMMAND": BOUNDED_SSH}
