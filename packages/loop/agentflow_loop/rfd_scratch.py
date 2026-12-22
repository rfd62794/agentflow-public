"""The merge-tree scratch objects dir, removed after the merge-tree runs.

`git merge-tree --write-tree` for a dry-run conflict check must not write
into the repo's real object store: GIT_OBJECT_DIRECTORY redirects the writes
to a throwaway dir mkdtemp'd NEXT TO the repo (a git subprocess must not
cross the basetemp/TMPDIR boundary). Nothing used to remove that dir - the
2026-10-15 audit counted 174 leaked rfd-merge-* dirs beside the Tower's
checkouts. The context manager's finally is the fix: the dir goes away on
every exit - clean merge, conflict (a nonzero merge-tree), or an exception
in the body - and a removal failure is swallowed: it must never replace the
caller's result or exception, and the janitor's publish_temp kind sweeps
whatever a crash or busy file still leaves.
"""

from __future__ import annotations

import contextlib
import tempfile
from pathlib import Path

from agentflow_loop import janitor_winrm, repo_env

SCRATCH_PREFIX = "rfd-merge-"


def objects_dir(gitdir) -> Path:
    """The object store behind `gitdir`. A linked worktree's git dir
    (`.git/worktrees/<name>`) has no `objects` of its own: its `commondir`
    file points at the main git dir, which holds the store. Pointing the
    alternates at the missing dir made every read in the scratch env fail
    (pr-precheck reported OK on nothing; merge-tree read as a conflict)."""
    gitdir = Path(gitdir)
    objects = gitdir / "objects"
    common = gitdir / "commondir"
    if not objects.is_dir() and common.is_file():
        try:
            rel = common.read_text(encoding="utf-8").strip()
        except OSError:
            return objects
        if rel:
            return (gitdir / rel).resolve() / "objects"
    return objects


@contextlib.contextmanager
def scratch_objects_env(repo, git):
    """Yield the env that redirects merge-tree's object writes to a scratch dir.

    Exactly what rfd_publish._scratch_objects_env returned: a full env dict
    (clean_env + GIT_OBJECT_DIRECTORY + GIT_ALTERNATE_OBJECT_DIRECTORIES), or
    None when `git rev-parse --absolute-git-dir` fails - the caller's env=None
    fall-through to the real object store stays as it was, and no dir is made.
    """
    code, gitdir = git(repo, "rev-parse", "--absolute-git-dir")
    if code != 0:
        yield None
        return
    # creation and cleanup are one unit: anything raising after mkdtemp (the env
    # build included) still reaches the finally
    tmp = tempfile.mkdtemp(prefix=SCRATCH_PREFIX, dir=str(Path(repo).resolve().parent))
    try:
        yield dict(repo_env.clean_env(repo), GIT_OBJECT_DIRECTORY=tmp,
                   GIT_ALTERNATE_OBJECT_DIRECTORIES=str(objects_dir(gitdir)))
    finally:
        try:
            janitor_winrm.rmtree(Path(tmp))
        except Exception:                                        # noqa: BLE001
            pass                # the sweep (publish_temp) is the backstop
