"""`agentflow pr-conflicts`: the conflict map across open PRs and against main.

On 2026-10-01 claude-cloud held seven open PRs at once on mirror-org and
recomputed, by hand, every 3-minute beat, which pairs conflicted even though
each was clean against main (#11/#12 in silver.py, #14/#11 in test_doctor.py,
#14/#12 in silver.py). Whichever PR lands second must resync first. The data
is cheap and deterministic - `git merge-tree --write-tree --name-only` answers
it without touching a working tree or index - so it lives here, not in an
overseer's head.

`conflict_map(git, repo_root, refs, base=...)` is pure plumbing: it reads refs
(rev-parse), ancestry (merge-base --is-ancestor) and hypothetical merges
(merge-tree) only - never a fetch, never a checkout. The CLI adds the two
network-touching parts behind explicit seams: open-PR discovery reuses
merge_ready.list_prs (the same `gh pr list` prs-ensure and the sweep read),
and a fetch happens only under `--fetch`.
"""

from __future__ import annotations

import itertools
import json
from dataclasses import dataclass, field
from pathlib import Path

from agentflow_loop import merge_ready
from agentflow_loop import verify as verify_mod

DEFAULT_BASE = "origin/main"


@dataclass
class RefReport:
    """One ref's standing against the base."""
    label: str
    ref: str
    status: str = "unresolved"        # merged | clean | conflicting | unresolved | error
    conflicts: list[str] = field(default_factory=list)
    detail: str = ""


@dataclass
class PairConflict:
    """Two refs that cannot both land without a resync."""
    a: str
    b: str
    files: list[str] = field(default_factory=list)


@dataclass
class ConflictMap:
    base: str
    refs: list[RefReport] = field(default_factory=list)
    pairs: list[PairConflict] = field(default_factory=list)


# --- the plumbing ----------------------------------------------------------


def _resolve(git, repo, ref) -> str:
    """The commit sha `ref` names here, or "" when it does not resolve."""
    code, out = git(repo, "rev-parse", "--verify", "-q", f"{ref}^{{commit}}")
    return out.strip().splitlines()[0] if code == 0 and out.strip() else ""


def _is_ancestor(git, repo, ref, base) -> bool:
    """merge-base --is-ancestor: ref's head already sits in base's history."""
    code, _ = git(repo, "merge-base", "--is-ancestor", ref, base)
    return code == 0


def _conflicted_files(out: str) -> list[str]:
    """The Conflicted File Info section of a `merge-tree --write-tree
    --name-only` report: the first line is the toplevel tree oid, the file
    names follow (one per line, or after a blank line), and a blank line ends
    the section - the Informational Messages section that trails it is not
    filenames."""
    lines = out.splitlines()[1:]
    i = 0
    while i < len(lines) and not lines[i].strip():
        i += 1
    files = []
    while i < len(lines) and lines[i].strip():
        files.append(lines[i].strip())
        i += 1
    return files


def _merge_tree(git, repo, a, b) -> tuple[str, list[str], str]:
    """One hypothetical merge: ("clean", []), ("conflicting", files) or
    ("error", [], why). merge-tree writes objects only - no worktree, no index."""
    code, out = git(repo, "merge-tree", "--write-tree", "--name-only", a, b)
    if code == 0:
        return "clean", [], ""
    if code == 1:
        return "conflicting", _conflicted_files(out), ""
    tail = out.strip().splitlines()
    return "error", [], (tail[-1][:200] if tail else f"merge-tree exited {code}")


def conflict_map(git, repo_root, refs, *, base: str = DEFAULT_BASE) -> ConflictMap:
    """The full map for (label, ref) pairs against `base`: per ref a status of
    merged-into-base, clean, conflicting-with-base (with file names),
    unresolved or error; plus every conflicting pair among the resolved refs
    (with file names). Read-only: a missing base is an "error" per ref, never
    a fetch."""
    repo_root = Path(repo_root)
    cmap = ConflictMap(base=base)
    base_sha = _resolve(git, repo_root, base)
    resolved: list[RefReport] = []
    for label, ref in refs:
        rep = RefReport(label=label, ref=ref)
        sha = _resolve(git, repo_root, ref)
        if not sha:
            rep.status = "unresolved"
        elif not base_sha:
            rep.status, rep.detail = "error", f"base {base} not found"
            resolved.append(rep)
        elif _is_ancestor(git, repo_root, ref, base):
            rep.status = "merged"
            resolved.append(rep)
        else:
            status, files, err = _merge_tree(git, repo_root, base, ref)
            rep.status, rep.conflicts, rep.detail = status, files, err
            resolved.append(rep)
        cmap.refs.append(rep)
    for ra, rb in itertools.combinations(resolved, 2):
        status, files, _err = _merge_tree(git, repo_root, ra.ref, rb.ref)
        if status == "conflicting":
            cmap.pairs.append(PairConflict(ra.label, rb.label, files))
    return cmap


# --- post-merge: which open PRs a merge just broke ----------------------------


def newly_conflicted(before: ConflictMap, after: ConflictMap) -> list[RefReport]:
    """The refs `after` reports conflicting-with-base that `before` did not
    already report conflicting with the same file set - the branches a merge
    just broke. This is also the one-mail-per-(PR, file-set) guard: a
    steady-state conflict rides every map and is never re-reported, while a
    merge that widens the file set is a different (PR, set) pair and reports
    once more."""
    prev = {r.label: r for r in before.refs}
    out = []
    for r in after.refs:
        if r.status != "conflicting":
            continue
        was = prev.get(r.label)
        if was is not None and was.status == "conflicting" \
                and sorted(was.conflicts) == sorted(r.conflicts):
            continue
        out.append(r)
    return out


def owner_of(repo_root, branch: str) -> str | None:
    """The mailbox name owning a directive/* branch: the Assigned-to of the
    queue row whose dispatch branch this is (worktree.branch_name is the same
    name service._dispatch cuts). A branch no directive claims - a hand-pushed
    feature branch - has no owner to address: None."""
    if not branch.startswith("directive/"):
        return None
    from directive_queue_mcp import queue_block as dq_queue_block
    from directive_queue_mcp import scanner as dq_scanner
    from directive_queue_mcp import worktree as dq_worktree
    repo_root = Path(repo_root)
    directives = repo_root / "docs" / "directives"
    if not directives.is_dir():
        return None
    for path in sorted(directives.rglob("*.md")):
        if dq_worktree.branch_name(
                repo_root.name, dq_scanner.queue_name(path)) != branch:
            continue
        try:
            state = dq_queue_block.parse(
                path.read_text(encoding="utf-8", errors="replace"))
        except OSError:
            return None
        return getattr(state, "assigned_to", None) or None
    return None


def conflict_mail_text(number, branch: str, merged_number, files) -> str:
    """The one short mail: which PR, which files, and the merge that did it."""
    return (f"#{number} {branch}: now conflicts with main after "
            f"#{merged_number} merged - {', '.join(files)}. "
            "Resync main into the branch before it lands.")


# --- post-merge conflict mail (the Open_PR_Conflict_Map follow-up) ------------
# When a merge lands, origin/main gains the merged head: recompute the conflict
# map for the still-open PRs and mail each owner whose branch just became
# conflicted. At most one mail per (PR, conflicting-file-set) - the diff is
# against the map this sweep last computed, so a steady-state conflict is never
# re-mailed. Read-only git (merge-tree) plus the fetch the sweep's own verify
# already does; the only write is the mail. Best-effort throughout: a failed
# fetch or a broken mailbox mails nothing and never fails the sweep.

#: Resolved owners that are broadcast addresses, not one mailbox. A directive
#: `Assigned to` of `all` (or `*`) resolved through owner_of would send one
#: broadcast per newly-conflicted PR and blow the mail rate limit - the notify
#: step logs the outcome and sends nothing for these.
BROADCAST_OWNERS = frozenset({"all", "*"})


def conflict_snapshot(seams, repo_root, prs, *, skip=frozenset()):
    """The open-PR conflict map right now - merge-tree plumbing only."""
    git = getattr(seams, "git", None) or verify_mod._git
    refs = [(f"#{p.get('number')}", f"origin/{p.get('headRefName')}")
            for p in prs
            if p.get("headRefName") and p.get("number") not in skip]
    return conflict_map(git, repo_root, refs)


def _default_mailer():
    """send(to, text) through `agentflow mailbox send`'s own path: the hub when
    it answers, the git relay otherwise (mailbox_relay.send_any)."""
    from agentflow_loop import mailbox_relay
    from directive_queue_mcp import config as dq_config
    from directive_queue_mcp import mailbox_client
    block = mailbox_client.config_block()
    sender = mailbox_client.run_name("merge-ready", dq_config.install_name())
    s = mailbox_client.settings(block=block, actor=sender or "merge-ready")
    return lambda to, text: mailbox_relay.send_any(s, block, to, text)


def notify_newly_conflicted(seams, repo_root, prs, merged_pr, merged_nums, before):
    """The post-merge step: refetch origin, remap the still-open PRs and mail
    each owner of a branch that just became conflicted, naming the files and
    the PR that landed. Returns (outcomes, map) where map is the before-map for
    the next merge - `before` unchanged when the fetch could not see the merge,
    so a later merge still diffs against the last honest map."""
    git = getattr(seams, "git", None) or verify_mod._git
    code, _ = git(repo_root, "fetch", "-q", "origin")
    if code != 0:
        return [], before
    after = conflict_snapshot(seams, repo_root, prs, skip=merged_nums)
    newly = newly_conflicted(before, after)
    if not newly:
        return [], after
    by_label = {f"#{p.get('number')}": p for p in prs}
    send = getattr(seams, "mail", None) or _default_mailer()
    outcomes = []
    for rep in newly:
        pr = by_label.get(rep.label) or {}
        n = pr.get("number") or 0
        branch = pr.get("headRefName") or rep.ref
        owner = owner_of(repo_root, branch)
        if not owner:
            outcomes.append(merge_ready.Outcome(
                n, branch, "conflict mail",
                "newly conflicted, no directive owner - nobody mailed"))
            continue
        if str(owner).strip().lower() in BROADCAST_OWNERS:
            outcomes.append(merge_ready.Outcome(
                n, branch, "conflict mail",
                f"newly conflicted, broadcast owner {owner!r} - nobody mailed"))
            continue
        text = conflict_mail_text(
            n, branch, merged_pr.get("number"), rep.conflicts)
        try:
            send(owner, text)
            outcomes.append(merge_ready.Outcome(n, branch, "conflict mail",
                                                f"mailed {owner}"))
        except Exception as exc:                                    # noqa: BLE001
            outcomes.append(merge_ready.Outcome(n, branch, "conflict mail",
                                                f"send to {owner} failed: {exc}"))
    return outcomes, after


# --- output ----------------------------------------------------------------


_STATUS_TAIL = {"merged": "merged-into-base", "clean": "clean",
                "unresolved": "unresolved"}


def render(cmap: ConflictMap) -> str:
    lines = [f"base: {cmap.base}"]
    for r in cmap.refs:
        if r.status == "conflicting":
            tail = "conflicting-with-base" + \
                   (" " + ", ".join(r.conflicts) if r.conflicts else "")
        elif r.status == "error":
            tail = f"error: {r.detail}"
        else:
            tail = _STATUS_TAIL.get(r.status, r.status)
        lines.append(f"{r.label} {r.ref}: {tail}")
    pairs = "; ".join(f"{p.a}<>{p.b} {', '.join(p.files)}" for p in cmap.pairs)
    lines.append(f"pairs: {pairs or 'none'}")
    return "\n".join(lines)


def to_dict(cmap: ConflictMap) -> dict:
    return {"base": cmap.base,
            "refs": [{"label": r.label, "ref": r.ref, "status": r.status,
                      "conflicts": list(r.conflicts), "detail": r.detail}
                     for r in cmap.refs],
            "pairs": [{"a": p.a, "b": p.b, "files": list(p.files)}
                      for p in cmap.pairs]}


def compact(cmap: ConflictMap, *, base_name: str = "main") -> str:
    """The one-line form beat-report prints: `#11<>#12 silver.py; #14 vs main
    test_doctor.py`, or `none`."""
    parts = [f"{p.a}<>{p.b} {', '.join(p.files)}" for p in cmap.pairs]
    parts += [f"{r.label} vs {base_name} {', '.join(r.conflicts)}"
              for r in cmap.refs if r.status == "conflicting"]
    return "; ".join(parts) or "none"


# --- the CLI tail ------------------------------------------------------------


def _discover_refs(seams, slug) -> list[tuple[str, str]] | None:
    """(label, ref) per open PR, from the same `gh pr list` the sweep and
    prs-ensure read: label is the PR number, ref the origin tracking branch
    (a fork head never fetched reports 'unresolved' - nothing fetches here).
    None when gh itself failed."""
    prs = merge_ready.list_prs(seams, slug)
    if prs is None:
        return None
    return [(f"#{p.get('number')}", f"origin/{p.get('headRefName')}")
            for p in prs if p.get("headRefName")]


def main(args, *, git=None, seams=None) -> int:
    repo_root = Path(args.repo)
    git = git or verify_mod._git
    if getattr(args, "fetch", False):
        git(repo_root, "fetch", "-q", "origin")
    if getattr(args, "refs", None):
        refs = [(r.strip(), r.strip()) for r in args.refs.split(",") if r.strip()]
    else:
        seams = seams or merge_ready.default_seams(repo_root)
        slug = getattr(args, "slug", None) or merge_ready.slug_of(repo_root)
        if not slug:
            print("pr-conflicts: no github origin on this checkout; "
                  "discovery needs the network - pass --refs")
            return 1
        refs = _discover_refs(seams, slug)
        if refs is None:
            print("pr-conflicts: gh pr list failed - discovery needs the "
                  "network; pass --refs")
            return 1
    cmap = conflict_map(git, repo_root, refs, base=args.base)
    if getattr(args, "json", False):
        print(json.dumps(to_dict(cmap), indent=1))
    else:
        print(render(cmap))
    return 0
