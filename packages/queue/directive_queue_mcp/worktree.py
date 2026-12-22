"""
Git worktrees for dispatched agents.

Each dispatched code agent gets its own worktree on its own
`directive/<slug>` branch, so Robert's checkout (and any uncommitted
work in it) is never touched, and "the work exists" becomes something
store.py can check with git.
"""

from __future__ import annotations

import hashlib
import re
import os
import shutil
import subprocess
from collections.abc import Iterable
from pathlib import Path, PurePosixPath, PureWindowsPath

from directive_queue_mcp import branch_sync, venv_pool, worktree_refs
from directive_queue_mcp.store import FETCH_TIMEOUT, branch_exists, canonical_ref, \
    git, is_merged, remote_tracking_refs, resolved_branch_ref
from directive_queue_mcp.worktree_guard import replace_orphan_skeleton, worktree_holding_branch

_NO_WINDOW = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0

class WorktreeError(Exception):
    """The worktree could not be created; nothing was dispatched."""


class MergeConflictError(WorktreeError):
    """A reused branch's resync hit a merge the harness could not finish - the
    note is the reason _dispatch writes when it Blocks the row instead of
    running the agent on a branch that cannot merge."""


def slugify(value: str, limit: int | None = 40) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", value.lower()).strip("-")
    return slug[:limit].strip("-") if limit is not None else slug


def branch_name(repo: str, filename: str) -> str:
    stem = Path(str(filename).replace("/", "-").replace("\\", "-")).stem  # rebuild/Foo.md -> rebuild-Foo
    stem_slug = slugify(stem, limit=None)
    if len(stem_slug) <= 40:
        return f"directive/{slugify(repo, 20)}-{stem_slug}"
    # Two long filenames once collapsed onto the same 40-char prefix, so the second
    # directive's dispatch could never cut its branch (2026-09-22, the paperdoll
    # pair). Keep a 33-char prefix plus 6 hex of sha1(stem): same bound, no collisions.
    digest = hashlib.sha1(stem.encode("utf-8")).hexdigest()[:6]
    return f"directive/{slugify(repo, 20)}-{stem_slug[:33]}-{digest}"


def is_valid_branch_name(repo_root: Path, name: str | None) -> bool:
    """Is `name` a branch `git worktree add -b` can actually cut?

    A directive's Branch row is free text: a stalled queue-maintenance pass can
    leave a placeholder like "TBD - filled in after triage" there, which is
    non-empty so `state.branch or branch_name(...)` (service._dispatch) reads it
    as an already-cut branch and retries onto it - `git worktree add -b "TBD -
    filled in after triage"` fails on the embedded space and the row is stuck
    there forever (2026-09-25). `git check-ref-format --branch` is the same rule
    git applies to `-b`; None/"" are never valid either. A bare single word with
    no illegal characters is syntactically valid by this rule and is
    deliberately NOT caught here.
    """
    if not name:
        return False
    return git(repo_root, "check-ref-format", "--branch", name).returncode == 0


def merged(repo_root: Path, branch: str, into: str, base_commit: str | None = None,
           canonical: str | None = None) -> bool:
    """Is `branch` merged into `into` *with work of its own*?

    The plain ancestor test passes for a branch that never committed — its tip is
    just an older commit of the base. Queue_Dependencies went Done that way on
    2026-09-22 with zero work, so merged means reachable AND carrying a commit the
    base did not have:

    - With the dispatch-time `Base commit` row: some commit in `base..tip` touches
      a path outside `docs/directives/` — queue-block bookkeeping is not work.
    - Without it (legacy branches): the tip is off the base's first-parent chain,
      or is itself a merge commit — the only shapes merged work can take. A plain
      commit fast-forwarded onto the chain reads as "never committed"; that is the
      known imprecision, and the Base commit row is the fix for new dispatches.
    - A deleted branch keeps Stall_Guard's rule: a merge commit naming it on the
      base is proof enough — there is no tip left to measure.

    `into` is measured by its remote-tracking refs (is_merged resolves them);
    the local ref is the fallback only when no remote carries the target. With
    `canonical` set, both the merge test below and the first-parent chain check
    see only that remote's refs (Canonical_Remote_Directive item c).

    `branch` itself is resolved the same way store does before either of the
    checks below reads its tip: canonical's own tracking ref when `canonical`
    is set and carries it, else resolved_branch_ref's remote-first pick - never
    the bare local name. A branch with no local head at all (only
    refs/remotes/<remote>/<branch>) used to read every commit past
    `base_commit` as nonexistent here, so real work was reported as "no
    commits of its own" (2026-09-26, RFD_Memory_MCP MemoryCountDiscrepancy: 3
    commits past base on a remote-only branch refused this way).
    """
    if not is_merged(repo_root, branch, into, canonical=canonical):
        return False
    if not branch_exists(repo_root, branch):
        return True                     # Stall_Guard's merge-commit-names-the-branch rule
    branch_ref = (canonical and canonical_ref(repo_root, canonical, branch)) \
        or resolved_branch_ref(repo_root, branch)
    if base_commit:
        commits = git(repo_root, "rev-list", f"{base_commit}..{branch_ref}").stdout.split()
        for sha in commits:
            touched = git(repo_root, "diff-tree", "--no-commit-id", "--name-only", "-r", sha)
            if any(p and not p.startswith("docs/directives/")
                   for p in touched.stdout.splitlines()):
                return True
        return False
    tip = git(repo_root, "rev-parse", branch_ref).stdout.strip()
    if canonical:
        ref = canonical_ref(repo_root, canonical, into)
        targets = [ref] if ref else [into]
    else:
        targets = remote_tracking_refs(repo_root, into) or [into]
    for target in targets:
        chain = git(repo_root, "rev-list", "--first-parent", target).stdout.split()
        if tip in chain:
            return git(repo_root, "rev-parse", "--verify", "--quiet",
                       f"{branch_ref}^2").returncode == 0
    return True


def _resolve(repo_root: Path, ref: str) -> str | None:
    result = git(repo_root, "rev-parse", "--verify", "--quiet", ref)
    return result.stdout.strip() if result.returncode == 0 else None


def _same_path(a: Path, b: Path) -> bool:
    """Same directory, tolerating Windows case/separator differences - the
    normalization is_registered_worktree applies to the porcelain list."""
    return a.resolve().as_posix().lower() == b.resolve().as_posix().lower()


def fresh_base(repo_root: Path, base: str) -> str:
    """The base a NEW dispatch worktree is cut from: origin's tip when it is newer.

    Dispatches used to branch off the local base however stale it was - on 2026-09-21
    a checkout 13 commits behind origin/main sent an agent building on code the fleet
    had already moved past, and the stale files made the queue misreport the directive.
    Fetch first, best effort: offline or no remote must never block an approval, so a
    failed fetch just falls back to the local base. `origin/<base>` wins when it exists
    and differs; an origin ref already at the local tip changes nothing. A retry never
    comes through here - its existing branch is the work so far.
    """
    try:
        git(repo_root, "fetch", "-q", "origin", timeout=FETCH_TIMEOUT)
    except subprocess.TimeoutExpired:
        pass                        # best effort: the local base is the fallback
    remote = f"origin/{base}"
    remote_tip = _resolve(repo_root, remote)
    if remote_tip is None or remote_tip == _resolve(repo_root, base):
        return base
    return remote


def _catch_up_branch(repo_root: Path, branch: str, wt_path: Path | None) -> str | None:
    """Advance a reused dispatch branch to a remote twin that is strictly ahead.

    A re-dispatch continues on the branch the earlier attempt left - but a peer
    install may have pushed commits to <remote>/<branch> in between (the
    Copier_Golden_Paths rescue commit the laptop's reused branch never saw).
    Every configured remote is fetched best-effort, the claim check's pattern;
    the first one whose copy is strictly ahead (the local tip is an ancestor)
    wins, and the local branch fast-forwards to it. Only fast-forwards - a
    diverged remote, a remote behind us, and every git failure leave the branch
    untouched.

    The worktree, when one exists at `wt_path`, is the checkout holding the
    branch, so the branch can only move through it - and only when it is clean
    (a dirty worktree keeps its files and its tip; both are named instead).
    Returns the status-note fragment describing what happened, or None.
    """
    try:
        remotes = git(repo_root, "remote")
        if remotes.returncode != 0:
            return None
        diverged = None
        for name in remotes.stdout.split():
            if not name:
                continue
            try:
                fetch = git(repo_root, "fetch", "-q", name, timeout=FETCH_TIMEOUT)
            except (OSError, subprocess.TimeoutExpired):
                continue
            if fetch.returncode != 0:
                continue
            remote_ref = f"{name}/{branch}"
            if _resolve(repo_root, remote_ref) is None:
                continue                    # this remote does not carry the branch
            counts = git(repo_root, "rev-list", "--left-right", "--count",
                         f"{branch}...{remote_ref}")
            parts = counts.stdout.split()
            if counts.returncode != 0 or len(parts) != 2:
                continue
            try:
                ahead, behind = int(parts[0]), int(parts[1])
            except ValueError:
                continue
            if behind == 0:
                continue                    # equal, or the remote is behind us
            if ahead > 0:
                diverged = remote_ref
                continue
            if wt_path is not None:
                checked = git(wt_path, "branch", "--show-current").stdout.strip()
                if checked != branch:
                    return (f"not fast-forwarded: {remote_ref} is {behind} commit(s) "
                            f"ahead but {wt_path.name} has "
                            f"{checked or 'a detached HEAD'} checked out")
                dirty = git(wt_path, "status", "--porcelain",
                            "--untracked-files=no").stdout.strip()
                if dirty:
                    return (f"not fast-forwarded: {remote_ref} is {behind} commit(s) "
                            "ahead but the reused worktree is dirty")
                merged = git(wt_path, "merge", "--ff-only", remote_ref)
                if merged.returncode != 0:
                    detail = (merged.stderr or merged.stdout).strip() or "merge failed"
                    return f"not fast-forwarded to {remote_ref}: {detail}"
                return f"fast-forwarded {behind} commit(s) to {remote_ref}"
            moved = git(repo_root, "branch", "-f", branch, remote_ref)
            if moved.returncode != 0:
                detail = (moved.stderr or moved.stdout).strip() or "branch -f failed"
                return f"not fast-forwarded to {remote_ref}: {detail}"
            return f"fast-forwarded {behind} commit(s) to {remote_ref}"
        if diverged is not None:
            return f"not fast-forwarded: {branch} has diverged from {diverged}"
    except Exception:
        return None                         # best-effort: never fail a dispatch
    return None


#: The identity the harness merges a reused branch's base in under — defined in
#: branch_sync, which owns the merge machinery; aliased here for the existing
#: references to `worktree._MERGE_IDENT`.
_MERGE_IDENT = branch_sync._MERGE_IDENT


def _resync_branch(repo_root: Path, branch: str, base: str, wt_path: Path | None,
                   verdict) -> str | None:
    """Resync a reused dispatch branch: thin wrapper over branch_sync.resync.

    The base merge, the queue-file-only conflict resolution and the -rN
    carry-over all live in branch_sync. A result that is not ok raises
    MergeConflictError so service._dispatch Blocks the row instead of running
    the agent on a branch that cannot merge; anything else is the status note
    (or None) it always was.
    """
    result = branch_sync.resync(repo_root, wt_path, branch, base, verdict)
    if not result.ok:
        raise MergeConflictError(result.note)
    return result.note or None


def create_worktree(repo_root: Path, branch: str, base: str, worktrees_root: Path,
                    *, reuse: bool = False,
                    copied_out: list[str] | None = None,
                    note_out: list[str] | None = None,
                    stale_verdict=None,
                    _move_orphan_func=None) -> Path:
    """Make the worktree a dispatch runs in.

    `reuse` continues a directive that ran before, on its already-existing branch -
    creating that branch again would fail, which made every retry impossible
    (including the ones Robert triggers from Telegram). The earlier attempt's
    commits are the work so far, so a fresh base would silently discard them; the
    caller must not treat a reused worktree as one it created, since the dispatch
    error path deletes worktrees it created.

    `copied_out`, when given, receives the manifest files copy_worktree_files put
    in. `note_out`, when given, receives the catch-up/resync note a reused branch
    earned, or why it was left alone. `stale_verdict` is the pre-dispatch stale
    gate's verdict (service._dispatch computes it for a reuse), threaded through
    so the merge-tree conflict check is not computed twice. `_move_orphan_func` is
    a testing seam passed through to the orphan-skeleton replacement.
    """
    path = worktrees_root / f"{repo_root.name}--{branch.split('/', 1)[-1]}"
    copied = copied_out if copied_out is not None else []
    if worktree_refs.branch_resolved(repo_root, branch, reuse):
        holder = worktree_holding_branch(repo_root, branch)
        if not reuse:
            where = f"; it is checked out in worktree {holder}" if holder is not None else ""
            raise WorktreeError(f"branch {branch} already exists in {repo_root.name}{where}; reuse or delete it first")
        # 2026-10-06: the branch can already be checked out in a DIFFERENT
        # worktree (a hand-made one carried a directive's branch). `worktree
        # add` dies on "already checked out" there - and the -f below would
        # silently double-check it out. Refuse, naming the occupant, before
        # anything moves; holder == path is the ordinary reuse and falls through.
        if holder is not None and not _same_path(holder, path):
            raise WorktreeError(
                f"branch {branch} is already checked out in worktree {holder}; "
                "refusing to provision a second checkout of it")

        orphans_root = worktrees_root / "_orphans"
        if replace_orphan_skeleton(repo_root, path, orphans_root, _move_orphan_func):
            if note_out is not None:
                note_out.append(f"moved orphaned skeleton to {orphans_root.name}")
            # -f overrides any stale registration git might still have for this path
            result = git(repo_root, "worktree", "add", "-f", str(path), branch)
            if result.returncode != 0:
                raise WorktreeError(result.stderr.strip() or f"could not attach a worktree to {branch}")
        else:
            # Valid registered worktree or the branch outlived its directory
            note = _catch_up_branch(repo_root, branch, path if path.is_dir() else None)
            if note and note_out is not None:
                note_out.append(note)
            if not path.is_dir():
                # The branch outlived its worktree (removed, or cleaned up by hand). Attach a
                # new one to it - note no -b, which would try to create the branch again.
                result = git(repo_root, "worktree", "add", str(path), branch)
                if result.returncode != 0:
                    raise WorktreeError(result.stderr.strip() or f"could not re-attach a worktree to {branch}")

        note = _resync_branch(repo_root, branch, base, path, stale_verdict)
        if note and note_out is not None:
            note_out.append(note)
        link_shared_dirs(repo_root, path)
        copied.extend(copy_worktree_files(repo_root, path))
        return path             # the in-progress work is already checked out there

    # Branch doesn't exist - check for a stray dir at the target path. A
    # registered worktree (or a plain file) refuses; an unregistered skeleton
    # moves to _orphans - reported in the note, never deleted.
    orphans_root = worktrees_root / "_orphans"
    if path.exists():
        if not replace_orphan_skeleton(repo_root, path, orphans_root, _move_orphan_func):
            raise WorktreeError(f"worktree folder already exists: {path}")
        if note_out is not None:
            note_out.append(f"moved orphaned skeleton to {orphans_root.name}")

    worktrees_root.mkdir(parents=True, exist_ok=True)
    result = git(repo_root, "worktree", "add", "--no-track", "-b", branch, str(path), worktree_refs.resolve_base(repo_root, base))
    if result.returncode != 0:
        raise WorktreeError(result.stderr.strip() or f"git worktree add failed for {branch}")
    link_shared_dirs(repo_root, path)
    copied.extend(copy_worktree_files(repo_root, path))
    return path


# The gitignored dependency folders every dispatch needs but git never brings - missing
# one looks like the agent giving up, not a dependency problem, because the tool reaches
# for a download and the non-interactive run rejects the confirmation.
SHARED_DIR_NAMES = ("node_modules", ".venv")
# How deep to look for it. RFDGameStudio keeps its real dependencies in ts/node_modules
# (328 entries) while the repo root has 1, so a root-only search finds a folder, links it,
# looks successful, and still leaves `npx` in ts/ with nothing to run.
SHARED_DIR_MAX_DEPTH = 2


def shared_dirs(repo_root: Path, max_depth: int = SHARED_DIR_MAX_DEPTH) -> list[str]:
    """Relative paths of the dependency folders worth linking, nearest first.

    Searched rather than hardcoded: a monorepo puts them under each package, and a repo
    that grows a second one should not need this file edited. Directories git manages are
    skipped, and so is anything already inside a node_modules.
    """
    found: list[str] = []
    for name in SHARED_DIR_NAMES:
        for path in sorted(repo_root.rglob(name)):
            if not path.is_dir():
                continue
            rel = path.relative_to(repo_root)
            if len(rel.parts) > max_depth:
                continue
            if any(part in (".git", *SHARED_DIR_NAMES) for part in rel.parts[:-1]):
                continue          # never a dependency dir nested inside another
            if name == ".venv" and (path.parent / "uv.lock").is_file():
                # `uv run` in the worktree would re-point this venv's editable installs at the
                # worktree, rewriting the main checkout's environment through the junction.
                # A uv project builds its own .venv from the uv cache instead.
                continue
            found.append(rel.as_posix())
    return found


def link_shared_dirs(repo_root: Path, worktree_path: Path,
                     names: tuple[str, ...] | list[str] | None = None) -> list[str]:
    """Point the worktree at the main checkout's gitignored dependency folders.

    Without this every TypeScript directive dies the same way, and not in a way that
    looks like a dependency problem: the worktree has no `node_modules`, the agent runs
    `npx vitest`, npx tries to DOWNLOAD vitest, downloading needs a confirmation, and a
    non-interactive run rejects it. The log ends "rejected a tool call that requires
    confirmation" and the directive sits Blocked, as if the agent gave up. Six dispatches
    on 2026-09-19/20 ended exactly there.

    A junction rather than a copy: node_modules is large, and a dispatch that installs its
    own would spend minutes and disk per directive. A junction rather than a symlink:
    symlinks need Developer Mode or admin on Windows, junctions never do.

    Best effort by design - a repo with no node_modules is normal (every Python-only one),
    and failing to link must never fail the dispatch, because the agent may not need it.
    """
    linked: list[str] = []
    for name in (shared_dirs(repo_root) if names is None else names):
        source = repo_root / name
        target = worktree_path / name
        # A nested folder needs its parent tracked by git, or there is nothing in the
        # worktree to hang it on. Skip rather than create the parent: inventing a
        # directory git does not track would make the worktree diverge from the branch.
        if not source.is_dir() or target.exists() or not target.parent.is_dir():
            continue
        try:
            if os.name == "nt":
                subprocess.run(["cmd", "/c", "mklink", "/J", str(target), str(source)],
                               capture_output=True, text=True, check=True,
                               creationflags=_NO_WINDOW)
            else:
                os.symlink(source, target, target_is_directory=True)
        except (OSError, subprocess.SubprocessError):
            continue
        linked.append(name)
    return linked


def _is_link(path: Path) -> bool:
    """A junction is not a symlink to `is_symlink()`; both have to be checked."""
    return path.is_symlink() or getattr(os.path, "isjunction", lambda _: False)(str(path))


def unlink_shared_dirs(worktree_path: Path) -> list[str]:
    """Remove the links `link_shared_dirs` made, without touching what they point at.

    `git worktree remove` will not delete a directory that still holds them, so
    a removal left a shell containing `node_modules`, `.venv` and nothing else -
    no `.git`, no source.

    Removes the LINK only: `rmdir` drops the reparse point, never the target - a
    recursive delete that followed one would wipe the main checkout's
    node_modules. A real directory is never removed, and `rmdir` refusing a
    non-empty one is the backstop if that is ever wrong.
    """
    unlinked: list[str] = []
    if not worktree_path.is_dir():
        return unlinked
    # `shared_dirs` skips `.venv` beside a uv.lock - exactly where a pooled
    # [janitor.venv_share] junction lives; unlink_venv drops only pool links.
    if venv_pool.unlink_venv(worktree_path):
        unlinked.append(".venv")
    for name in shared_dirs(worktree_path):
        target = worktree_path / name
        if not _is_link(target):
            continue
        try:
            os.rmdir(target)
        except OSError:
            try:
                os.unlink(target)
            except OSError:
                continue
        unlinked.append(name)
    return unlinked


# The gitignored GENERATED files a dispatch needs but git never brings - the same
# failure shape as SHARED_DIR_NAMES, one level down. ts/src/games/game-metadata.json is
# generated, not installed, so no dependency folder covers it: two RFDGameStudio
# dispatches on 2026-09-23 died on "Failed to resolve import" because the worktree
# lacked the file and regenerating it needed a command the non-interactive run refuses.
# A repo opts in by committing this manifest - one path per line, `#` comments allowed.
WORKTREE_FILES_MANIFEST = ".agentflow/worktree-files"


def _manifest_rel(line: str) -> str | None:
    """A manifest line as a normalized repo-relative path, or None when it would
    reach outside the repo. The manifest names files; it must never become a way
    to follow a path out - absolute paths, `..` segments and anything inside
    `.git` are all refused."""
    rel = PurePosixPath(line.replace("\\", "/"))
    if PureWindowsPath(line).is_absolute() or rel.is_absolute():
        return None
    if ".." in rel.parts or ".git" in {part.lower() for part in rel.parts}:
        return None
    return rel.as_posix()


def worktree_files(repo_root: Path) -> list[str]:
    """Repo-relative paths from the repo's `.agentflow/worktree-files` manifest.

    Missing manifest is the normal case - most repos have no generated files a
    dispatch needs - and reads as an empty list, as does one that cannot be read.
    Blank lines and `#` comments are ignored; unsafe lines are dropped by
    _manifest_rel.
    """
    try:
        text = (repo_root / WORKTREE_FILES_MANIFEST).read_text(
            encoding="utf-8", errors="replace")
    except OSError:
        return []
    paths: list[str] = []
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        rel = _manifest_rel(line)
        if rel is not None:
            paths.append(rel)
    return paths


def _inside_link(worktree_path: Path, target: Path) -> bool:
    """True when writing `target` would go through a linked dir. A junction's real
    folder lives in the MAIN checkout, so a file 'copied into the worktree' under
    one would land in the repo the worktree was cut from."""
    parent = target.parent
    while parent != worktree_path and parent != parent.parent:
        if _is_link(parent):
            return True
        parent = parent.parent
    return False


def _mkdir_in_tracked(worktree_path: Path, parent: Path) -> bool:
    """Create `parent` (and missing ancestors) only when it sits inside a
    git-tracked directory of the worktree. Inventing a directory where git
    tracks nothing would make the worktree diverge from its branch - the same
    rule link_shared_dirs applies to a nested node_modules. False when the
    deepest existing ancestor holds nothing tracked, or the mkdir fails."""
    existing = parent
    while existing != worktree_path and existing != existing.parent \
            and not existing.exists():
        existing = existing.parent
    if existing != worktree_path:
        # The worktree root is the tracked tree itself; anything shallower must
        # have tracked content below it or it is not a git-tracked directory.
        try:
            rel = existing.relative_to(worktree_path)
        except ValueError:
            return False            # not under the worktree at all - never create it
        out = git(worktree_path, "ls-files", "--", rel.as_posix())
        if out.returncode != 0 or not out.stdout.strip():
            return False
    try:
        parent.mkdir(parents=True)
    except OSError:
        return False
    return True


def copy_worktree_files(repo_root: Path, worktree_path: Path,
                        paths: Iterable[str] | None = None) -> list[str]:
    """Copy the manifest's generated files from the main checkout into the worktree.

    A copy, never a link: these are small files the agent may regenerate or edit,
    and a junction into the main checkout's source tree would let a run rewrite
    what every other checkout sees. Best effort like link_shared_dirs - a missing
    source, an already-present target, an unreadable manifest: all skip quietly,
    because the agent may regenerate the file itself and nothing here may fail a
    dispatch. Returns the repo-relative paths actually copied.
    """
    copied: list[str] = []
    for raw in (worktree_files(repo_root) if paths is None else paths):
        name = _manifest_rel(raw) if isinstance(raw, str) else None
        if name is None:
            continue
        source = repo_root / name
        target = worktree_path / name
        if not source.is_file() or target.exists():
            continue
        if _inside_link(worktree_path, target):
            continue
        if not target.parent.is_dir() and not _mkdir_in_tracked(worktree_path, target.parent):
            continue
        try:
            shutil.copy2(source, target)
        except OSError:
            continue
        copied.append(name)
    return copied


def remove_worktree(repo_root: Path, path: Path, branch: str) -> None:
    """
    Best-effort cleanup after a dispatch that failed partway through:
    remove the worktree and its branch so a retry doesn't collide with
    an orphaned one. Only call this on a worktree/branch created in the
    same dispatch attempt. Errors are ignored — this runs as part of
    already-failing error handling, and a leftover worktree/branch is
    a lesser problem than masking the original failure.
    """
    # Unlink first (git will not remove a dir holding junctions; errors are ignored here).
    unlink_shared_dirs(path)
    venv_pool.unlink_venv(path)   # shared_dirs skips .venv; pool junction, never a real venv
    git(repo_root, "worktree", "remove", "--force", str(path))
    git(repo_root, "branch", "-D", branch)
    # Backstop. If git still left the folder, drop it when it is empty; a non-empty one
    # means something is in there worth looking at, so leave it for a human.
    try:
        os.rmdir(path)
    except OSError:
        pass
