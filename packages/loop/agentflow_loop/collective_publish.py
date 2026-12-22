"""Compare-and-set publishing machinery for collective status refs.

collective.py owns the document and state policy; this module owns the git
ref protocol: exact remote probes, rewrite/foreign-document refusal, snapshot
merge integration, bounded push retry, and the per-remote tip memory that makes
later rewrites visible. Everything is plumbing against the repository object
store - the checkout, index and current branch are never touched.
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import tempfile
from pathlib import Path

from agentflow_core.ports import Git
from agentflow_loop import hard_stop, repo_env, status_schema

PUBLISH_REMOTE_RETRIES = 3
_NO_WINDOW = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0


def _gh_token(user: str) -> tuple[str, str]:
    """(token, error) for one gh account, never written to config or the remote URL."""
    try:
        # hard_stop.run_process: a hung gh child is tree-killed on expiry, like
        # every other git/gh call (Hard_Stop_Step_Tree_Kill); stdin is DEVNULL.
        r = hard_stop.run_process(["gh", "auth", "token", "-u", user], timeout_s=30,
                                  text=True, creationflags=_NO_WINDOW,
                                  env=repo_env.clean_env(None))
    except (OSError, subprocess.TimeoutExpired) as exc:
        return "", f"gh auth token -u {user}: {exc}"
    token = r.stdout.strip()
    if r.returncode != 0 or not token:
        detail = (r.stdout + r.stderr).strip() or f"exit {r.returncode}"
        return "", f"gh auth token -u {user}: {detail}"
    return token, ""


def _status_tree(repo: Path, doc: dict, git: Git) -> str | None:
    """Write the status document as a one-file tree; None on any git failure."""
    fd, tmp = tempfile.mkstemp(suffix=".json")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(json.dumps(doc, indent=1, sort_keys=True, default=str) + "\n")
        code, blob = git.run(repo, "hash-object", "-w", tmp)
    finally:
        os.unlink(tmp)
    if code != 0 or not blob.strip():
        return None
    code, tree = git.run(repo, "mktree",
                         input_text=f"100644 blob {blob.strip()}\tstatus.json\n")
    return tree.strip() if code == 0 and tree.strip() else None


def _commit(repo: Path, install: str, doc: dict, git: Git, *, attempts: int = 2,
            tree: str | None = None) -> str | None:
    """status.json as the only file on refs/heads/status/<install>, chained on its tip.

    Git plumbing (hash-object / mktree / commit-tree / update-ref, the approach of
    agentflow_board.summary.publish) writes the commit directly - the working tree,
    index and current branch are never touched. The final update-ref is a
    compare-and-set: a same-machine publisher that somehow slipped past the lock
    makes the attempt fail or be rebuilt, never silently overwritten.
    """
    ref = f"refs/heads/status/{install}"
    tree = tree or _status_tree(repo, doc, git)
    if not tree:
        return None
    for _ in range(max(1, attempts)):
        code, parent = git.run(repo, "rev-parse", "--verify", "-q", ref)
        old = parent.strip() if code == 0 and parent.strip() else ""
        args = ["commit-tree", tree, "-m", f"status {doc.get('updated_at', '')}"]
        if old:
            args[2:2] = ["-p", old]
        code, commit = git.run(repo, *args)
        if code != 0 or not commit.strip():
            return None
        # A present old value pins that exact tip; the empty value pins creation,
        # so a first commit cannot overwrite a ref created in between either.
        code, _ = git.run(repo, "update-ref", ref, commit.strip(), old)
        if code == 0:
            return commit.strip()
    return None


def _remote_ref(install: str) -> str:
    return f"refs/heads/status/{install}"


def _tracking_ref(url: str, remote_ref: str) -> str:
    digest = hashlib.sha256(f"{url}\0{remote_ref}".encode("utf-8")).hexdigest()
    return f"refs/collective-publish/{digest}"


def _remote_auth(gh_user: str | None, gh_token) -> tuple[tuple[list[str], dict] | None, str]:
    """Git -c args plus child env for one publish remote's gh account."""
    if not gh_user:
        return None, ""
    token, problem = gh_token(gh_user)
    if not token:
        return None, problem or f"gh auth token -u {gh_user}: no token"
    return (["-c", "credential.helper=",
             "-c", "credential.helper=!gh auth git-credential"],
            {"GH_TOKEN": token}), ""


def _remote_tip(repo: Path, url: str, remote_ref: str, git: Git,
                auth: tuple[list[str], dict] | None = None,
                git_env=None) -> tuple[str | None, str]:
    """(tip, error) for the remote status ref; (None, "") means it does not exist.

    The tip is read with ls-remote, then that exact object is fetched into a
    per-remote tracking ref. Fetching the exact sha keeps a remote advance between
    the two reads from making the pre-push check lie, while a non-fast-forward of
    the tracking ref is treated as ambiguous remote history rather than hidden.

    The remote reads run through `git_env` - the env-capable, non-port seam
    (collective._git_env) - because `auth` carries GH_TOKEN in the child
    environment and `git.run` is the fixed Git port surface.
    """
    auth_args, env_extra = auth or ([], None)
    probe = git_env or git.run
    kw = {"env_extra": env_extra} if env_extra else {}
    code, out = probe(repo, *auth_args, "ls-remote", url, remote_ref, **kw)
    if code != 0:
        return None, f"ls-remote {remote_ref} failed: {out or f'exit {code}'}"
    tips = []
    for line in out.splitlines():
        parts = line.split()
        if len(parts) >= 2 and parts[1] == remote_ref:
            tips.append(parts[0])
    if len(set(tips)) > 1:
        return None, f"ambiguous remote status ref {remote_ref}: multiple tips"
    if not tips:
        tracking = _tracking_ref(url, remote_ref)
        code, known = git.run(repo, "rev-parse", "--verify", "-q", tracking)
        if code == 0 and known.strip():
            return None, (f"ambiguous remote status ref {remote_ref}: the ref disappeared "
                          "after being published; refusing to recreate it")
        return None, ""
    tip = tips[0]
    if (len(tip) not in (40, 64)
            or any(c not in "0123456789abcdef" for c in tip.lower())):
        return None, f"ambiguous remote status ref {remote_ref}: malformed tip {tip!r}"
    tracking = _tracking_ref(url, remote_ref)
    code, out = probe(repo, *auth_args, "fetch", url, f"{tip}:{tracking}", **kw)
    if code != 0:
        detail = out or f"exit {code}"
        if "non-fast-forward" in detail.lower():
            detail = ("remote status history is not a fast-forward from the last "
                      f"fetch ({detail})")
        return None, f"fetch of remote status tip failed: {detail}"
    code, got = git.run(repo, "rev-parse", "--verify", "-q", tracking)
    if code != 0 or got.strip() != tip:
        return None, f"ambiguous remote status ref {remote_ref}: fetched tip could not be verified"
    return tip, ""


def _remote_doc_problem(repo: Path, tip: str, install: str, git: Git) -> str:
    """Empty when the remote tip carries a status document for this install."""
    code, out = git.run(repo, "show", f"{tip}:status.json")
    if code != 0:
        return f"remote status tip {tip[:12]} has no readable status.json"
    try:
        doc = json.loads(out)
    except ValueError:
        return f"remote status tip {tip[:12]} carries invalid JSON"
    if not isinstance(doc, dict):
        return f"remote status tip {tip[:12]} carries a non-object status document"
    other = doc.get("install")
    if other != install:
        return (f"remote status document belongs to {other or '<missing install>'}, "
                f"not {install}; refusing to integrate")
    _, problem = status_schema.read_status(doc)
    if problem:
        return f"remote status tip {tip[:12]}: {problem}"
    return ""


def _local_tip(repo: Path, ref: str, git: Git) -> tuple[str | None, str]:
    code, out = git.run(repo, "rev-parse", "--verify", "-q", ref)
    if code != 0 or not out.strip():
        return None, f"local status ref {ref} could not be read"
    return out.strip(), ""


def _integrate_remote(repo: Path, ref: str, tree: str, local_tip: str, remote_tip: str,
                      doc: dict, git: Git) -> tuple[str | None, str]:
    """Make the current snapshot descend from both tips when the remote moved.

    Every status commit is a complete snapshot, so no content merge is needed. A
    two-parent commit with the same tree preserves both lineages and makes the
    push a fast-forward from the remote tip. No force-push is ever involved.
    """
    code, out = git.run(repo, "merge-base", "--is-ancestor", remote_tip, local_tip)
    if code == 0:
        return local_tip, ""                         # already a fast-forward
    if code != 1:
        return None, (f"ambiguous remote status history: merge-base failed: "
                      f"{out or f'exit {code}'}")
    args = ["commit-tree", tree, "-m", f"status {doc.get('updated_at', '')} integrate remote",
            "-p", local_tip, "-p", remote_tip]
    code, commit = git.run(repo, *args)
    if code != 0 or not commit.strip():
        return None, (f"could not commit the remote integration snapshot: "
                      f"{commit or f'exit {code}'}")
    code, out = git.run(repo, "update-ref", ref, commit.strip(), local_tip)
    if code != 0:
        return None, (f"local status ref moved during remote integration; refusing to "
                      f"overwrite it ({out or f'exit {code}'})")
    return commit.strip(), ""


def _record_pushed_tip(repo: Path, url: str, remote_ref: str, tip: str,
                       git: Git) -> str:
    """Remember the remote tip a successful push left, compare-and-set locally.

    Rewrite detection is only as good as this tracking ref: without recording the
    just-pushed tip, a later rewrite to any descendant of the PRE-push remote tip
    would look like an ordinary fast-forward and be integrated instead of refused.
    """
    tracking = _tracking_ref(url, remote_ref)
    code, out = git.run(repo, "rev-parse", "--verify", "-q", tracking)
    old = out.strip() if code == 0 and out.strip() else ""
    code, out = git.run(repo, "update-ref", tracking, tip, old)
    if code != 0:
        return (f"push succeeded but the remote-tip record could not be updated; "
                f"refusing to silently lose rewrite detection ({out or f'exit {code}'})")
    return ""


def _push_status_remote(repo: Path, url: str, gh_user: str | None, install: str,
                        tree: str, doc: dict, git: Git, push,
                        gh_token=None, git_env=None) -> tuple[bool, str]:
    """Fetch, validate, integrate if needed, then push one remote without force.

    A push that loses a race is retried only when a fresh fetch proves the remote
    tip actually moved. Credentials or hook failures therefore do not loop, while
    a same-install overlapping publish is integrated up to PUBLISH_REMOTE_RETRIES
    times and then reported rather than overwritten.
    """
    ref = _remote_ref(install)
    auth, problem = _remote_auth(gh_user, gh_token or _gh_token)
    if problem:
        return False, problem
    last = "push failed"
    for _ in range(PUBLISH_REMOTE_RETRIES):
        local_tip, problem = _local_tip(repo, ref, git)
        if problem:
            return False, problem
        remote_tip, problem = _remote_tip(repo, url, ref, git, auth,
                                          git_env=git_env)
        if problem:
            return False, problem
        if remote_tip:
            problem = _remote_doc_problem(repo, remote_tip, install, git)
            if problem:
                return False, problem
            local_tip, problem = _integrate_remote(repo, ref, tree, local_tip,
                                                   remote_tip, doc, git)
            if problem:
                return False, problem
        ok, detail = push(repo, url, f"{ref}:{ref}", gh_user)
        if ok:
            problem = _record_pushed_tip(repo, url, ref, local_tip, git)
            if problem:
                return False, problem
            return True, ""
        last = detail or "push failed"
        probe_tip, problem = _remote_tip(repo, url, ref, git, auth,
                                         git_env=git_env)
        if problem:
            return False, f"{last}; remote re-check failed: {problem}"
        if probe_tip == remote_tip:
            return False, last       # permission/hook/network failure, not a remote move
    return False, f"{last}; remote kept advancing after {PUBLISH_REMOTE_RETRIES} tries"
