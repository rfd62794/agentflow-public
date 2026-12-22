"""`agentflow review-clone`: a read-only clone of another install's ref, for review.

Reviewing a branch that lives under another GitHub account (or another
install's fork) means authenticating as that account for exactly one clone -
the pushing.py recipe, run backwards: `gh auth token` never touches disk, the
token rides only in the child process's GH_TOKEN env, and git's credential
helper is a `-c` command-line override for that one invocation, never written
to the clone's .git/config. The remote URL is the plain https URL - no embedded
credentials, ever.

Clones land in <state_dir>/review-clones/<repo>-<shortref>-<timestamp>/ - the
dir name is built only once the ref resolves to a sha, so `shortref` is a real
12-char sha prefix, never the raw ref (which can contain a `/`). Every clone
carries a REVIEW_CLONE_README.md naming its source, so a found clone is
self-describing. A clone is for reading: nothing here pushes, comments or
merges, and a protected repo is refused before any git/gh call.

GC: the tick deletes clones older than 24h, once a day via due()/mark_done()
on review-clone-gc-day.txt - the same shape audit-day.txt uses.

Every subprocess goes through seams.run(argv, env=None) -> (code, output); the
tests fake `gh auth token` there and run real git against local bare fixtures -
no network, ever. seams.remote_url (fixtures only) replaces the github URL.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import time
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

from agentflow_loop import tick_watchdog

TIMEOUT_S = 120
_NO_WINDOW = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0

STAMP = "%Y%m%d_%H%M%S"            # the house dir-stamp (service.py dispatch logs)
GC_AFTER = timedelta(hours=24)
_MARKER = "review-clone-gc-day.txt"
README = "REVIEW_CLONE_README.md"
WARNING = "third-party code: do not copy into personal memory, notes or repos"


def _run(argv: list[str], env: dict | None = None) -> tuple[int, str]:
    """One hidden subprocess; (-1, "") when it cannot even be started."""
    try:
        r = subprocess.run(argv, capture_output=True, text=True, timeout=TIMEOUT_S,
                           stdin=subprocess.DEVNULL, creationflags=_NO_WINDOW, env=env)
    except (OSError, subprocess.TimeoutExpired):
        return -1, ""
    return r.returncode, (r.stdout + r.stderr).strip()


def default_seams() -> SimpleNamespace:
    return SimpleNamespace(run=_run)


def _protected() -> frozenset | None:
    """The queue's live floor plus whatever env/config add - or None when the list
    cannot be read, which the caller treats as a refusal (never fail open on the
    service repos). Imported lazily like every cross-package call: the queue reads
    its config from the environment at import time."""
    try:
        from directive_queue_mcp import config as queue_config
        return frozenset(queue_config.PROTECTED_REPOS)
    except Exception:
        return None


def _fail(staging: Path, what: str, out: str) -> dict:
    shutil.rmtree(staging, ignore_errors=True)
    return {"error": f"{what}: {out}"}


def clone(settings, owner_repo: str, ref: str, *, account: str | None = None,
          seams=None, now: datetime | None = None) -> dict:
    """Shallow-clone `ref` of `owner/repo` into <state_dir>/review-clones/, read-only.

    Returns {"path", "sha", "default_branch", "base_sha"} on success - base_sha is
    the merge-base of the cloned ref and the default branch (None when the two
    share no history) - or {"error": str} on any refusal or failure.
    """
    seams = seams or default_seams()
    now = now or datetime.now()
    repo = owner_repo.rsplit("/", 1)[-1]
    protected = _protected()
    if protected is None:
        return {"error": "directive_queue_mcp.config unreadable - cannot check "
                         "the protected list, refusing to clone"}
    if repo in protected:
        return {"error": f"{repo} is a protected repo - it is never cloned"}
    # Values that land in an argv as positionals must not look like options: a
    # ref such as `--upload-pack=...` would otherwise be parsed by git as a flag.
    for label, value in (("ref", ref), ("account", account or "")):
        if value.startswith("-"):
            return {"error": f"refusing {label} starting with '-': {value!r}"}

    gh =["gh", "auth", "token"] + (["--user", account] if account else [])
    code, out = seams.run(gh)
    token = out.strip()
    if code != 0 or not token:
        return {"error": f"{' '.join(gh)}: {out or f'exit {code}'}"}
    env = dict(os.environ, GH_TOKEN=token)
    auth = ["-c", "credential.helper=", "-c", "credential.helper=!gh auth git-credential"]
    url = getattr(seams, "remote_url", None) or f"https://github.com/{owner_repo}.git"

    root = Path(settings.state_dir) / "review-clones"
    stamp = now.strftime(STAMP)
    # The final name needs the resolved sha, so fetch into a staging dir first
    # and rename once it is known. A leftover staging dir still ends in the
    # timestamp, so gc collects it like any other clone.
    staging = root / f"{repo}-fetch-{stamp}"
    try:
        root.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        return {"error": f"mkdir {root}: {exc}"}

    def git(*args: str, remote: bool = False) -> tuple[int, str]:
        argv = ["git", "-C", str(staging)]
        if remote:                               # -c overrides; never written to disk
            argv += auth
        return seams.run(argv + list(args), env=env if remote else None)

    code, out = seams.run(["git", "init", "-q", str(staging)])
    if code != 0:
        return {"error": f"git init {staging}: {out or f'exit {code}'}"}
    code, out = git("remote", "add", "origin", url)
    if code != 0:
        return _fail(staging, "git remote add origin", out or f"exit {code}")
    code, out = git("fetch", "--depth", "1", "origin", "--", ref, remote=True)
    if code != 0:
        return _fail(staging, f"git fetch --depth 1 origin {ref}", out or f"exit {code}")
    code, out = git("rev-parse", "FETCH_HEAD")
    sha = out.strip()
    if code != 0 or not sha:
        return _fail(staging, "git rev-parse FETCH_HEAD", out or f"exit {code}")
    code, out = git("checkout", "-q", sha)       # detached HEAD: for reading, never committing
    if code != 0:
        return _fail(staging, f"git checkout {sha}", out or f"exit {code}")

    # The default branch without gh: ls-remote --symref reports `ref: refs/heads/<name>`.
    code, out = git("ls-remote", "--symref", "origin", "HEAD", remote=True)
    default_branch = None
    if code == 0:
        for line in out.splitlines():
            parts = line.split()
            # the remote's own HEAD symref: `ref: refs/heads/<name>\tHEAD` -
            # remote-tracking symref lines (refs/remotes/...) do not qualify
            if len(parts) == 3 and parts[0] == "ref:" and parts[2] == "HEAD" \
                    and parts[1].startswith("refs/heads/"):
                default_branch = parts[1][len("refs/heads/"):]
                break
    if default_branch is None:
        return _fail(staging, "git ls-remote --symref origin HEAD", out or f"exit {code}")

    # Full depth this time: merge-base needs shared history a shallow fetch may not have.
    code, out = git("fetch", "origin", default_branch, remote=True)
    if code != 0:
        return _fail(staging, f"git fetch origin {default_branch}", out or f"exit {code}")
    code, out = git("merge-base", sha, "FETCH_HEAD")
    base_sha = out.strip() if code == 0 and out.strip() else None

    dest = root / f"{repo}-{sha[:12]}-{stamp}"
    try:
        staging.rename(dest)
    except OSError as exc:
        shutil.rmtree(staging, ignore_errors=True)
        return {"error": f"rename {staging} -> {dest}: {exc}"}

    # --local, not the merged view: the question is what landed in THIS clone's
    # .git/config. (Merged would see the machine's system http.ssl* settings and
    # cry wolf; a leaked http.extraHeader is what must never appear here.)
    code, out = seams.run(["git", "-C", str(dest), "config", "--local",
                           "--get-regexp", r"http\."])
    if code == 0 and out.strip():
        return {"error": f"http config leaked into {dest}/.git/config: {out}"}
    (dest / README).write_text(
        f"review clone of {owner_repo} @ {ref} -> {dest}\n{WARNING}\n",
        encoding="utf-8")
    return {"path": str(dest), "sha": sha, "default_branch": default_branch,
            "base_sha": base_sha}


def gc(settings, now: datetime | None = None, *, deadline=None,
       clock=time.monotonic) -> dict:
    """Delete review clones older than 24h. A name whose trailing -<timestamp>
    does not parse is left alone and reported in `skipped`, never deleted blind.

    `deadline` (a `clock()` value, None = unbounded) is the tick's bound, checked
    between clones: past it the pass stops with `deferred: True` added and the next tick
    carries on (each clone removed is gone for good, so nothing is redone)."""
    now = now or datetime.now()
    root = Path(settings.state_dir) / "review-clones"
    removed: list[str] = []
    skipped: list[str] = []
    try:
        entries = sorted(root.iterdir())
    except OSError:
        return {"removed": removed, "skipped": skipped}
    for entry in entries:
        if deadline is not None and clock() >= deadline:
            return {"removed": removed, "skipped": skipped, "deferred": True}
        tick_watchdog.note_step("review-clone gc")
        if not entry.is_dir():
            continue
        try:
            stamp = datetime.strptime(entry.name.rsplit("-", 1)[-1], STAMP)
        except ValueError:
            skipped.append(entry.name)
            continue
        if now - stamp > GC_AFTER:
            shutil.rmtree(entry, ignore_errors=True)
            removed.append(str(entry))
    return {"removed": removed, "skipped": skipped}


def _marker(settings) -> Path:
    return Path(settings.state_dir) / _MARKER


def due(settings, now: datetime) -> bool:
    """The gc pass runs once a day - the same marker shape audit-day.txt uses."""
    try:
        return _marker(settings).read_text(encoding="utf-8").strip() != now.strftime("%Y-%m-%d")
    except OSError:
        return True


def mark_done(settings, now: datetime) -> None:
    _marker(settings).parent.mkdir(parents=True, exist_ok=True)
    _marker(settings).write_text(now.strftime("%Y-%m-%d"), encoding="utf-8")
