"""The peer-seen cache, and the one self-heal step: re-read the key directory.

Phase C (Smart_ID_Key_Revoke_Doctor_Directive §3.3). On 2026-09-26 genuine Tower mail
showed `verified: false` for hours while nothing flagged it: the local copy of
docs/identity was stale and nothing re-read it. Two pieces fix that class:

- **peer-seen.json** in the state dir: mailbox_client.mark() records
  {install: {"fp", "last_verified_at", "last_fetch_at"}} whenever a message verifies
  True, so doctor can say "this peer's key changed since it last verified" and the
  re-fetch below has somewhere to keep its rate limit.
- **remote_directory()**: when a signed message fails under an unknown or stale key,
  fetch the canonical remote once and verify again against docs/identity/ as that
  remote ref has it - a stale copy self-heals instead of failing. The re-fetch is
  rate-limited to once per peer per REFETCH_SECONDS (10 min), stamped in the same file.
"""

from __future__ import annotations

import json
import os
import subprocess
import tempfile
from datetime import datetime, timezone
from pathlib import Path

from directive_queue_mcp import identity

PEER_SEEN_FILE = "peer-seen.json"
REFETCH_SECONDS = 600                    # one re-fetch per signer install per 10 minutes
_NO_WINDOW = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _parse(value) -> datetime | None:
    try:
        t = datetime.fromisoformat(str(value))
    except (TypeError, ValueError):
        return None
    return t if t.tzinfo else t.replace(tzinfo=timezone.utc)


def peer_seen_path(state_dir: Path) -> Path:
    return Path(state_dir) / PEER_SEEN_FILE


def load_seen(state_dir: Path) -> dict:
    """{install: {"fp", "last_verified_at", "last_fetch_at"}}; {} when absent or
    malformed - a cache miss, never an error."""
    try:
        data = json.loads(peer_seen_path(state_dir).read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return {}
    if not isinstance(data, dict):
        return {}
    return {str(k): v for k, v in data.items() if isinstance(v, dict)}


def save_seen(state_dir: Path, seen: dict) -> None:
    """Atomic rewrite; a failed write loses a cache hint, never mail."""
    try:
        path = peer_seen_path(state_dir)
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(seen, indent=1, sort_keys=True) + "\n", encoding="utf-8")
        os.replace(tmp, path)
    except OSError:
        pass


def record_seen(seen: dict, install: str, fp: str, now: datetime | None = None) -> None:
    """`fp` is the signing fingerprint that just verified True for `install`."""
    entry = seen.setdefault(install, {})
    entry["fp"] = fp
    entry["last_verified_at"] = (now or _now()).isoformat(timespec="seconds")


def fetch_due(seen: dict, install: str, now: datetime | None = None) -> bool:
    """True when `install`'s directory has not been re-fetched inside REFETCH_SECONDS -
    an attempt counts even when it failed, so a dead remote cannot be hammered."""
    last = _parse((seen.get(install) or {}).get("last_fetch_at"))
    return last is None or ((now or _now()) - last).total_seconds() >= REFETCH_SECONDS


def stamp_fetch(seen: dict, install: str, now: datetime | None = None) -> None:
    seen.setdefault(install, {})["last_fetch_at"] = \
        (now or _now()).isoformat(timespec="seconds")


# ---- the directory as the canonical remote has it -----------------------------------------

# Bound ssh for the fetch only: a hung remote gets 10 s to connect and is
# never asked to prompt (the identity refetch must never block on a question).
# The queue package's copy of agentflow_loop.repo_env.bounded_ssh's rule: it is
# applied only when the user set no ssh of their own - GIT_SSH_COMMAND, GIT_SSH
# or core.sshCommand (git ranks the env var above both, so setting it would drop
# a user's `-i key`; PR #1069 review).
_FETCH_SSH_ENV = {"GIT_SSH_COMMAND": "ssh -o ConnectTimeout=10 -o BatchMode=yes"}


def _fetch_env(repo) -> dict | None:
    """_FETCH_SSH_ENV, or None when the user configured their own ssh (or the
    config cannot be read - unknown is left alone)."""
    from directive_queue_mcp import store
    if os.environ.get("GIT_SSH_COMMAND") or os.environ.get("GIT_SSH"):
        return None
    try:
        r = store.git(Path(repo), "config", "--get", "core.sshCommand", timeout=10)
    except (OSError, subprocess.SubprocessError):
        return None
    return _FETCH_SSH_ENV if r.returncode == 1 else None


def _git(repo, *args) -> tuple[int, str]:
    """One `git -C repo <args>`: (returncode, stdout); (-1, "") when it cannot
    start or outlives the bound. Runs through store.git so a timeout kills the
    whole tree - a bare subprocess.run timeout kills git but not an ssh
    grandchild holding the output pipe, which is how the pulse froze."""
    from directive_queue_mcp import store
    try:
        r = store.git(Path(repo), *map(str, args), timeout=60,
                      env=_fetch_env(repo) if args and args[0] == "fetch" else None)
    except (OSError, subprocess.SubprocessError):
        return -1, ""
    return r.returncode, r.stdout


def remote_name(repo: Path) -> str | None:
    """The canonical remote name for this checkout, None when none resolves."""
    from directive_queue_mcp import config
    return config.canonical_remote_name(Path(repo), Path(repo).name)


def _note(step: str) -> None:
    """Journal this phase when running inside a level hard stop; a no-op
    otherwise. agentflow_loop is imported lazily - the queue package must
    never depend on it at module level."""
    try:
        from agentflow_loop import tick_watchdog
        tick_watchdog.note_step(step)
    except Exception:                                                    # noqa: BLE001
        pass


def _remote_head(repo, remote: str, git) -> str | None:
    """refs/remotes/<remote>/HEAD (the remote's default branch) when it resolves,
    else refs/remotes/<remote>/main; None when neither exists."""
    for ref in (f"refs/remotes/{remote}/HEAD", f"refs/remotes/{remote}/main"):
        code, out = git(repo, "rev-parse", "--verify", "-q", ref)
        if code == 0 and out.strip():
            return ref
    return None


def remote_directory(repo: Path, *, git=None) -> Path | None:
    """docs/identity as the canonical remote's default branch has it. Fetches the remote,
    then materialises the directory at that remote ref into a fresh temp dir shaped like
    a repo root (<tmp>/docs/identity/*), so identity.signers()/actors()/revoked() read it
    unchanged. None when this checkout has no canonical remote, the fetch fails, or the
    remote has no docs/identity. The temp dir lives for the process's lifetime."""
    from directive_queue_mcp import config
    g = git or _git
    repo = Path(repo)
    remote = config.canonical_remote_name(repo, repo.name)
    if not remote:
        return None
    _note(f"identity fetch {remote}")
    if g(repo, "fetch", "-q", remote)[0] != 0:
        return None
    _note(f"identity remote-head {remote}")   # a hard stop names the guilty sub-op
    ref = _remote_head(repo, remote, g)
    if ref is None:
        return None
    prefix = identity.DIRECTORY.as_posix() + "/"
    _note(f"identity ls-tree {remote}")
    code, out = g(repo, "ls-tree", "-r", "--name-only", ref, "--", prefix)
    names = [n.strip() for n in out.splitlines() if n.strip()] if code == 0 else []
    if not names:
        return None
    _note(f"identity materialize {remote} ({len(names)} files)")
    root = Path(tempfile.mkdtemp(prefix="agentflow-ids-"))
    (root / identity.DIRECTORY).mkdir(parents=True)
    kept = 0
    for name in names:
        code, content = g(repo, "show", f"{ref}:{name}")
        if code != 0:
            continue
        try:
            (root / identity.DIRECTORY / Path(name).name).write_text(
                content, encoding="utf-8")
            kept += 1
        except OSError:
            continue
    return root if kept else None
