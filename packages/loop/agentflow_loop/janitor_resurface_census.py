"""resurface's census - the seam-side evidence gathering for one item each
(Resurface_Lost_Work_Janitor_Directive).

Split from janitor_resurface.py under the 600-line source ratchet - the same
move janitor_queue_unclog_report and queue_state.py made. Everything below
measures the world through the seams the pass hands in: the queue row's block
fields, a branch's remote ref and ahead count, a worktree's dirty flag and
idle age. Classification itself is facts' job; file shape and the report are
janitor_resurface_report's.
"""

from __future__ import annotations

from pathlib import Path

from agentflow_loop import janitor_resurface_facts as facts


def peer_names(seams) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """(peer actor suffixes, peer install names) from the queue's own
    install/suffix table minus this install."""
    try:
        from directive_queue_mcp import queue_block
        suffixes = dict(queue_block.INSTALL_SUFFIXES)
    except Exception:                                                    # noqa: BLE001
        suffixes = {}
    name = ""
    fn = getattr(seams, "install_name", None)
    if fn is not None:
        try:
            name = str(fn() or "")
        except Exception:                                                # noqa: BLE001
            name = ""
    own_suffix = suffixes.get(name, "")
    return (tuple(s for s in suffixes.values() if s and s != own_suffix),
            tuple(i for i in suffixes if i != name))


def root(seams, repo) -> Path:
    fn = getattr(seams, "repo_root", None)
    try:
        return Path(fn(repo)) if fn is not None else Path(repo)
    except Exception:                                                    # noqa: BLE001
        return Path(repo)


def remote_for(seams, repo) -> str:
    """The remote a measurement names: the row's head_remote is an account
    path (never a local remote name), so it is the configured canonical remote
    here, else 'origin'."""
    fn = getattr(seams, "canonical_remote", None)
    if fn is not None:
        try:
            return str(fn(root(seams, repo), repo) or "origin")
        except Exception:                                                # noqa: BLE001
            pass
    return "origin"


def remote_tip(repo_root, remote, branch, seams) -> tuple[bool, str]:
    """(exists, tip sha) for refs/remotes/<remote>/<branch> via the git seam."""
    try:
        code, _ = seams.git(Path(repo_root), "rev-parse", "--verify",
                            "--quiet", f"refs/remotes/{remote}/{branch}")
        exists = code == 0
    except Exception:                                                    # noqa: BLE001
        return False, ""
    tip = ""
    if exists:
        code, tip = seams.git(Path(repo_root), "rev-parse",
                              f"{remote}/{branch}")
        tip = tip if code == 0 else ""
    return exists, tip


def is_ancestor(repo_root, head, ref, seams) -> bool:
    try:
        code, _ = seams.git(Path(repo_root), "merge-base", "--is-ancestor",
                            head, ref)
        return code == 0
    except Exception:                                                    # noqa: BLE001
        return False


def repin(assigned_to: str, install: str) -> str | None:
    """The unscoped assignee a refresh writes when the row is host-scoped to
    another install (the stall the refresh fixes); None otherwise - a plain
    same-status write is refused by the queue grammar and recorded moved."""
    try:
        from directive_queue_mcp import queue_block
        host = queue_block.HOST_SCOPED.get(str(assigned_to or ""))
    except Exception:                                                    # noqa: BLE001
        host = None
    if host and host != install:
        return str(assigned_to).rsplit("-", 1)[0]
    return None


def row_item(d, seams, cfg, now, peers, prs_cache) -> dict:
    """One census item for a queue row - every signal measured seam-side."""
    repo = str(getattr(d, "repo", "") or "")
    name = getattr(d, "queue_name", None) \
        or Path(str(getattr(d, "path", "") or "")).name
    file = str(name)
    log = tuple(getattr(d, "queue_log", ()) or ())
    status = str(getattr(d, "queue_label", None)
                 or getattr(d, "explicit_status", "") or "")
    state = None
    read = getattr(seams, "read_state", None)
    if read is not None:
        try:
            state = read(getattr(d, "path", ""))
        except Exception:                                                # noqa: BLE001
            state = None
    branch = str(getattr(state, "branch", None)
                 or getattr(d, "branch", None) or "")
    head = str(getattr(state, "head_commit", None) or "")
    assigned = str(getattr(state, "assigned_to", None)
                   or getattr(d, "assigned_to", None) or "")
    prot = getattr(seams, "is_protected", None)
    item = {"item": "row", "repo": repo, "file": file, "status": status,
            "assigned_to": assigned, "branch": branch,
            "protected": bool(prot(repo)) if prot is not None else False,
            "peer": facts.peer_actor(log, peer_suffixes=peers[0],
                                     peer_installs=peers[1]),
            "has_run": False, "remote_tip_ahead": False,
            "branch_pushed": False, "has_open_pr": None,
            "approved_age_h": None, "row_age_h": None}
    get_rec = getattr(seams, "run_record", None)
    if get_rec is not None:
        try:
            item["has_run"] = get_rec(repo, file) is not None
        except Exception:                                                # noqa: BLE001
            item["has_run"] = True       # unreadable: assume a run exists
    stamp = facts.status_stamp(log, "Approved") or facts.newest_stamp(log)
    age = facts.age_hours(stamp, now) if stamp else None
    if age is None:
        age = facts.age_hours(getattr(d, "last_modified", None), now)
    item["approved_age_h"] = item["row_age_h"] = age
    if status == "Review" and branch:
        remote = remote_for(seams, repo)
        repo_root = root(seams, repo)
        exists, tip = remote_tip(repo_root, remote, branch, seams)
        item["branch_pushed"] = exists
        if exists and head:
            item["remote_tip_ahead"] = tip != head and is_ancestor(
                repo_root, head, f"{remote}/{branch}", seams)
        if repo not in prs_cache:
            fn = getattr(seams, "prs", None)
            prs_cache[repo] = fn(repo_root) if fn is not None else None
        open_pr_heads = prs_cache[repo]
        if open_pr_heads is not None:
            item["has_open_pr"] = branch in open_pr_heads
    return item


def branch_item(repo, repo_root, remote, br, seams, row_by_branch,
                peers) -> dict:
    """One census item for a local branch - remote-ref and ahead measured via
    the git seam (never a checkout)."""
    name = str(br.get("name") or "")
    peer = ""
    owner = row_by_branch.get((repo.lower(), name))
    if owner is not None:
        peer = facts.peer_actor(owner["log"], peer_suffixes=peers[0],
                                peer_installs=peers[1]) or ""
    item = {"item": "branch", "repo": repo, "name": name, "remote": remote,
            "repo_root": str(repo_root),
            "protected": bool(getattr(seams, "is_protected",
                                      lambda r: False)(repo)),
            "peer": peer, "ahead": 0, "ff": True,
            "committed": br.get("committed")}
    if not facts.branch_in_scope(name):
        return item
    exists, _tip = remote_tip(repo_root, remote, name, seams)
    if exists:
        try:
            code, out_txt = seams.git(repo_root, "rev-list", "--count",
                                      f"{remote}/{name}..{name}")
            item["ahead"] = int(str(out_txt).strip() or 0) if code == 0 else 0
        except Exception:                                                # noqa: BLE001
            item["ahead"] = 0
        item["ff"] = is_ancestor(repo_root, f"{remote}/{name}", name, seams) \
            if item["ahead"] else True
    else:
        try:
            code, out_txt = seams.git(repo_root, "rev-list", "--count", name,
                                      "--not", f"--remotes={remote}")
            item["ahead"] = int(str(out_txt).strip() or 0) if code == 0 else 0
        except Exception:                                                # noqa: BLE001
            item["ahead"] = 0
    return item


def wt_item(entry, seams, cfg, now, row_live) -> dict:
    """One census item for a worktree under the root."""
    path = Path(entry["path"])
    name = entry["name"]
    tail = facts.repo_tail(name)
    repo = tail[0] if tail else ""
    item = {"item": "worktree", "path": str(path), "name": name, "repo": repo,
            "protected": False, "peer": "",
            "row_live": bool(row_live(tail)) if tail else False,
            "ahead_of_main": False, "dirty": False, "idle_days": None}
    prot = getattr(seams, "is_protected", None)
    if prot is not None and repo and prot(repo):
        item["protected"] = True
    repo_root = root(seams, repo) if repo else None
    try:
        code, out_txt = seams.git(path, "status", "--porcelain")
        item["dirty"] = code == 0 and bool(out_txt.strip())
    except Exception:                                                    # noqa: BLE001
        item["dirty"] = False
    try:
        item["idle_days"] = (now.timestamp() - path.stat().st_mtime) / 86400
    except OSError:
        item["idle_days"] = None
    if not item["row_live"] and repo_root is not None:
        try:
            code, br = seams.git(path, "rev-parse", "--abbrev-ref", "HEAD")
            branch = br.strip() if code == 0 else ""
        except Exception:                                                # noqa: BLE001
            branch = ""
        if branch and branch != "HEAD":
            base_fn = getattr(seams, "default_branch", None)
            base = base_fn(repo_root) if base_fn is not None else "main"
            try:
                code, out_txt = seams.git(repo_root, "rev-list", "--count",
                                          f"{base}..{branch}")
                item["ahead_of_main"] = code == 0 \
                    and int(str(out_txt).strip() or 0) > 0
            except Exception:                                            # noqa: BLE001
                item["ahead_of_main"] = False
    return item
