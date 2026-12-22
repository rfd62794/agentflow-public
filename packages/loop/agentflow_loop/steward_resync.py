"""The conflict-free resync: merge the base into a PR branch mechanically.

Deterministic_Steward_Core scope item 2: when the merge evaluation reports
CONFLICTING on a verified head, the steward merges main into the branch
itself - no model, no worktree - but only when the conflict set is
empty-of-real-conflicts. "Real" is verify.py's own definition
(_BASE_SIDE_FILES: files like STATUS.md whose base side always wins the
merge). A conflict set that touches anything else is a real question and the
caller emits a judgment ticket instead.

Everything here is plumbing, exactly like pr_conflicts' read-only map plus
one commit-tree and one push:

- `git fetch <remote>` freshens the tracking refs (the only network read);
- `merge-tree --write-tree --name-only <head> <base>` produces both the
  merged tree oid and the conflicted file set without a worktree or index;
- conflicts that are all base-side files resolve with `-X theirs` (the second
  merge-tree arg is "theirs" - the base side, the same resolution verify's
  own --ours checkout applies);
- `git commit-tree <tree> -p <head> -p <base>` builds the merge commit with
  the branch head as first parent, so pushing it to the branch ref is a
  fast-forward - git itself refuses the push if the remote moved, and this
  module additionally re-reads the remote tip (ls-remote) right before
  pushing and refuses on any drift;
- the push is `git push <remote> <sha>:refs/heads/<branch>` - never --force.

apply=False runs every read and reports "would-resync" with the tree it
would have written - the dry-run contract the directive demands.
"""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

from agentflow_loop import verify as verify_mod

#: Files that never count as a "real" conflict - verify.py's own convention:
#: a merge conflicted only in these takes the base side and proceeds.
BASE_SIDE_FILES = verify_mod._BASE_SIDE_FILES

FETCH_TIMEOUT_S = 60


def _git(repo, *args, timeout=None):
    return verify_mod._git(repo, *args, timeout=timeout)


def _resolve(git, repo, ref) -> str:
    code, out = git(repo, "rev-parse", "--verify", "-q", f"{ref}^{{commit}}")
    return out.strip().splitlines()[0] if code == 0 and out.strip() else ""


def _is_ancestor(git, repo, older, newer) -> bool:
    code, _ = git(repo, "merge-base", "--is-ancestor", older, newer)
    return code == 0


def _remote_tip(repo, remote, branch, git) -> str:
    """The sha refs/heads/<branch> heads at on `remote`, asked of the remote
    itself (ls-remote, no fetch) - merge_ready._remote_head's contract."""
    code, out = git(repo, "ls-remote", remote, f"refs/heads/{branch}",
                    timeout=30)
    if code != 0:
        return ""
    for line in out.splitlines():
        fields = line.split()
        if len(fields) == 2 and fields[1] == f"refs/heads/{branch}":
            return fields[0]
    return ""


def _merge_tree(git, repo, head, base, *, resolve_theirs: bool) -> tuple[str, list[str], str]:
    """(tree_oid, conflicted_files, error) for merging base into head.
    --name-only prints the tree oid first, then the conflicted paths."""
    args = ["merge-tree", "--write-tree", "--name-only"]
    if resolve_theirs:
        args += ["-X", "theirs"]
    code, out = git(repo, *args, head, base)
    tree = out.splitlines()[0].strip() if out.splitlines() else ""
    if code == 0:
        return tree, [], ""
    if code == 1:
        return "", pr_conflicts_files(out), ""
    tail = out.strip().splitlines()
    return "", [], (tail[-1][:200] if tail else f"merge-tree exited {code}")


def pr_conflicts_files(out: str) -> list[str]:
    """The conflicted file names a --name-only merge-tree report lists
    (pr_conflicts._conflicted_files, re-pointed so this module's tests read
    one definition)."""
    from agentflow_loop import pr_conflicts
    return pr_conflicts._conflicted_files(out)


def resync_branch(repo_root, branch: str, *, base: str = "main",
                  remote: str = "origin", apply: bool = False,
                  git=None, remote_tip=None, now=None) -> dict:
    """Merge <remote>/<base> into <remote>/<branch> when it is provably
    conflict-free-for-us: clean merge, or conflicts only in BASE_SIDE_FILES.

    Returns {"result": ..., "detail": ..., "files": [...], "head": sha,
    "new": sha, "tree": oid}. result is one of: up-to-date, already-merged,
    would-resync, resynced, conflicting (real conflicts - the caller
    tickets), refused (remote moved / push not ff / no tip), error."""
    now = now or datetime.now(timezone.utc)
    git = git or _git
    remote_tip = remote_tip or (lambda r, rem, b: _remote_tip(r, rem, b, git))
    repo_root = Path(repo_root)
    branch = str(branch or "").strip()
    out = {"branch": branch, "files": [], "head": "", "new": "", "tree": "",
           "result": "error", "detail": ""}
    if not branch:
        out["detail"] = "no branch name"
        return out
    from agentflow_loop import merge_ready
    if repo_root.name.casefold() in {str(n).casefold()
                                     for n in merge_ready.PROTECTED or ()}:
        out["result"] = "refused"
        out["detail"] = f"{repo_root.name} is protected: skipped"
        return out

    code, fetch_out = git(repo_root, "fetch", remote, timeout=FETCH_TIMEOUT_S)
    if code != 0:
        out["detail"] = f"git fetch {remote}: {fetch_out.strip()[:200]}"
        return out
    head = _resolve(git, repo_root, f"refs/remotes/{remote}/{branch}")
    base_sha = _resolve(git, repo_root, f"refs/remotes/{remote}/{base}")
    out["head"] = head
    if not head:
        out["detail"] = f"no {remote}/{branch} ref after fetch - " \
                        "a fork head cannot be resynced here"
        return out
    if not base_sha:
        out["detail"] = f"no {remote}/{base} ref after fetch"
        return out
    if _is_ancestor(git, repo_root, base_sha, head):
        out["result"] = "up-to-date"
        out["detail"] = f"{branch} already contains {remote}/{base}"
        return out
    if _is_ancestor(git, repo_root, head, base_sha):
        out["result"] = "already-merged"
        out["detail"] = f"{branch} is already contained in {remote}/{base}"
        return out

    tree, files, err = _merge_tree(git, repo_root, head, base,
                                   resolve_theirs=False)
    if err:
        out["detail"] = f"merge-tree: {err}"
        return out
    real = [f for f in files if f not in BASE_SIDE_FILES]
    out["files"] = files
    if real:
        out["result"] = "conflicting"
        out["detail"] = "real conflicts: " + ", ".join(real[:8])
        return out
    mode = "clean" if not files else "base-side files only"
    if not files:
        out["tree"] = tree
    else:
        # Conflicts confined to base-side files: re-run with -X theirs so the
        # written tree resolves them the way verify's --ours checkout does.
        tree, still, err = _merge_tree(git, repo_root, head, base,
                                       resolve_theirs=True)
        if err:
            out["detail"] = f"merge-tree -X theirs: {err}"
            return out
        if still:
            out["result"] = "conflicting"
            out["files"] = still
            out["detail"] = "unresolvable even base-side: " + ", ".join(still[:8])
            return out
        out["tree"] = tree
    if not out["tree"]:
        out["detail"] = "merge-tree wrote no tree"
        return out
    if not apply:
        out["result"] = "would-resync"
        out["detail"] = f"would merge {remote}/{base} into {branch} ({mode})"
        return out

    code, commit_out = git(repo_root, "commit-tree", out["tree"],
                           "-p", head, "-p", base_sha,
                           "-m", f"merge {remote}/{base} into {branch} "
                                 "(agentflow steward resync)")
    new = commit_out.strip().splitlines()[0] if code == 0 and commit_out.strip() else ""
    if not new:
        out["detail"] = f"commit-tree: {commit_out.strip()[:200] or f'exit {code}'}"
        return out
    out["new"] = new
    tip = remote_tip(repo_root, remote, branch)
    if not tip:
        out["result"] = "refused"
        out["detail"] = f"remote has no refs/heads/{branch} to ff onto - " \
                        "built the commit but pushed nothing"
        return out
    if tip != head:
        out["result"] = "refused"
        out["detail"] = f"{remote}/{branch} moved during the pass " \
                        f"({head[:10]} -> {tip[:10]}); built the commit, " \
                        "pushed nothing - the next pass re-tries"
        return out
    code, push_out = git(repo_root, "push", remote,
                         f"{new}:refs/heads/{branch}")
    if code != 0:
        out["result"] = "refused"
        out["detail"] = f"push refused (never forced): {push_out.strip()[:200]}"
        return out
    out["result"] = "resynced"
    out["detail"] = (f"merged {remote}/{base} into {branch} ({mode}): "
                     f"{head[:10]} + {base_sha[:10]} -> {new[:10]}")
    return out
