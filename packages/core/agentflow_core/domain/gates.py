"""The `Depends on` gate: which of a directive's prerequisites are still unmet.

Ordering used to live in prose ("HOLD until X merges") that only a human read, so
an approval dispatched immediately. `unmet` is the check every dispatch path and
the tick share: a dependency is satisfied when its queue status is Done, or when
it is in Review with verifiably landed work (merge_evidence's verdict on the
recorded Head commit when one exists — it survives a deleted-after-merge branch;
else worktree.merged's live-ref check — an ancestor tip alone is not enough; the
branch must carry a commit of its own), or
when it closed Superseded carrying `commit:<sha>` evidence whose sha is an
ancestor of the dep repo's default branch — the supersede gate already verified
that proof at write time, so the dependent's work is verifiably on main and
re-pointing `Depends on` by hand is bookkeeping, not a gate.

A dependency is a filename in the same repo's docs/directives/, or
`OtherRepo:file.md` for a cross-repo gate. A missing file is reported, never
silently satisfied — a typo'd dependency must not quietly open the gate.

The pure rules (Core_Extract, layered migration step 1). Every filesystem/git
read goes through `seams` (read_state, read_text, default_branch, merged, verdict, commit_merged), which the
caller must supply: directive_queue_mcp.gates.default_seams() builds the real
ones from store/worktree, and that module's unmet() defaults to them.
"""

from __future__ import annotations

import re
from pathlib import Path

from agentflow_core.domain.queue_block import _DONE_WORDS
from agentflow_core.domain.queue_state import STATUSES

#: The `commit:<sha>` a Superseded row's `superseded_by:` note carries - the
#: token shape supersede.py's gate verified before the write landed.
_SUPERSEDED_COMMIT_RE = re.compile(r"superseded_by:\s*commit:([0-9a-fA-F]{4,40})\b")

#: The legacy done-words (queue_block._DONE_WORDS, the vocabulary legacy_bucket
#: reads) that mean a prerequisite's work is finished. "supersed" is left out -
#: a Superseded dep is satisfied only by its merged `commit:<sha>` proof below -
#: and so are "verified"/"implemented"/"retroactive", which say nothing about
#: the work having landed.
_DEP_DONE_WORDS = frozenset({"done", "complete", "completed", "resolved"})


def _dep_done(status: str | None) -> bool:
    """True for `Done` or a done-word status ("Complete", "Completed",
    "Complete (merged, commit abc)"), case-insensitive. Only the leading WHOLE word
    counts: "Review", "Blocked", "In progress (nearly complete)" stay unmet."""
    words = (status or "").strip().lower().split()
    # Whole first word, trailing punctuation only: "Done." and "Done (merged #12)"
    # count; "Done-ish", "Donezo" and "Completely stuck" do not.
    return bool(words) and words[0].rstrip(".,;:!") in _DEP_DONE_WORDS


def held(dep_lines: list[str], depends_on) -> list[str]:
    """The dep tokens still unmet — every unmet() line begins with its dep
    token — plus any `dep cycle:` diagnostic line (S9): a deadlock must
    surface in the digest rather than hold silently."""
    deps = [dep for dep in depends_on
            if any(line == dep or line.startswith(dep + ":") or line.startswith(dep + " ")
                   for line in dep_lines)]
    return deps + [line for line in dep_lines if line.startswith("dep cycle:")]


def _dep_cycle(repo: str, file: str | None, state, workspace: Path, seams) -> list[str] | None:
    """The first `Depends on` cycle reachable from this directive, as display
    names `[A, B, A]`; None when the reachable graph is acyclic (S9).

    The hold itself needs no detection — a cycle already fails closed because
    every member stays non-terminal forever. This walks the same states unmet
    reads so the held reason can NAME the deadlock instead of listing each
    member's status as if it were ordinary unfinished work.
    """
    start = (repo, file)

    def deps_of(node) -> list[tuple[str, str]]:
        node_repo, node_file = node
        if node == start:
            depends = state.depends_on or ()
        else:
            dep_state = seams.read_state(workspace / node_repo / "docs" / "directives" / node_file)
            depends = (getattr(dep_state, "depends_on", ()) or ()) if dep_state is not None else ()
        out = []
        for dep in depends:
            dep_repo, sep, dep_file = dep.partition(":")
            out.append((dep_repo, dep_file) if sep else (node_repo, dep))
        return out

    def show(node) -> str:
        node_repo, node_file = node
        return node_file if node_repo == repo else f"{node_repo}:{node_file}"

    path: list[tuple[str, str]] = [start]
    on_path = {start}
    done: set[tuple[str, str]] = set()
    stack = [iter(deps_of(start))]
    while stack:
        advanced = False
        for nxt in stack[-1]:
            if nxt in on_path:
                i = path.index(nxt)
                return [show(node) for node in path[i:]] + [show(nxt)]
            if nxt in done:
                continue
            path.append(nxt)
            on_path.add(nxt)
            stack.append(iter(deps_of(nxt)))
            advanced = True
            break
        if not advanced:
            stack.pop()
            node = path.pop()
            on_path.discard(node)
            done.add(node)
    return None


def _superseded_commit(state) -> str | None:
    """The `commit:<sha>` a Superseded dep's `-> Superseded` log entry carries
    as its superseded_by evidence, or None.

    None covers a row closed on `directive:<file>` evidence (the work may still
    be pending in the successor) and the note-free human close - neither proves
    the dep's work is on the base, so neither can satisfy the gate. Superseded
    is terminal, so at most one such entry exists.
    """
    for entry in state.log or ():
        if "→ Superseded" not in entry:
            continue
        match = _SUPERSEDED_COMMIT_RE.search(entry)
        return match.group(1) if match else None
    return None


def unmet(repo: str, state, workspace, seams, *, file: str | None = None) -> list[str]:
    """The `Depends on` entries not yet satisfied, one human line each.

    `file` is the directive's own filename — only the cycle diagnostic needs
    it (a cycle line names the nodes it loops through, starting here).
    `seams` is required here: core has no real filesystem to default to."""
    workspace = Path(workspace)
    out: list[str] = []
    for dep in state.depends_on or []:
        dep_repo, sep, dep_file = dep.partition(":")
        if not sep:
            dep_repo, dep_file = repo, dep_repo
        dep_path = workspace / dep_repo / "docs" / "directives" / dep_file
        dep_state = seams.read_state(dep_path)
        if dep_state is None:
            out.append(f"{dep}: not found")
            continue
        status = dep_state.status
        if _dep_done(status):
            continue
        if status == "Blocked":
            out.append(f"{dep} is Blocked")
            continue
        if status == "Superseded":
            sha = _superseded_commit(dep_state)
            if sha:
                dep_root = workspace / dep_repo
                into = dep_state.base_branch or seams.default_branch(dep_root)
                if seams.commit_merged(dep_root, sha, into):
                    continue
            out.append(f"{dep} was superseded - re-point Depends on")
            continue
        if status == "Review":
            dep_root = workspace / dep_repo
            into = dep_state.base_branch or seams.default_branch(dep_root)
            if dep_state.head_commit:
                # A recorded head is the one verdict's to judge (merge_evidence):
                # it survives the branch being deleted after its work landed -
                # the shape a live-ref check read as unmerged forever, holding
                # every dependent open. Without one the verdict can only answer
                # `unknown`, so the legacy branch measure keeps deciding.
                verdict = seams.verdict(dep_root, dep_state,
                                        seams.read_text(dep_path), into)
                if verdict.kind == "merged":
                    continue
                if verdict.kind == "unknown":
                    out.append(f"{dep} is in Review, cannot verify merge "
                               f"state: {verdict.reason}")
                    continue
                out.append(f"{dep} is in Review, not yet merged")
                continue
            if dep_state.branch and seams.merged(dep_root, dep_state.branch, into,
                                                 dep_state.base_commit):
                continue
            out.append(f"{dep} is in Review, not yet merged")
            continue
        out.append(f"{dep} is {status or 'not queued'}")
    cycle = _dep_cycle(repo, file, state, workspace, seams)
    if cycle:
        out.append("dep cycle: " + " -> ".join(cycle))
    return out


def illegal_status(repo: str, state, workspace, seams) -> list[str]:
    """`Depends on` entries whose row exists but whose Status cell is not a
    legal member of STATUSES ("Complete", prose) - one human line each. The gate
    tolerates done-words, but the cell is still a wedge no verb can transition,
    so the lint surfaces it at Draft time instead of as a silent hold."""
    workspace = Path(workspace)
    out: list[str] = []
    for dep in state.depends_on or []:
        dep_repo, sep, dep_file = dep.partition(":")
        if not sep:
            dep_repo, dep_file = repo, dep_repo
        dep_state = seams.read_state(workspace / dep_repo / "docs" / "directives" / dep_file)
        if dep_state is not None and dep_state.status and dep_state.status not in STATUSES:
            out.append(f"{dep}: Status {dep_state.status!r} is not a legal status "
                       f"(one of {', '.join(STATUSES)}) - fix its Status cell")
    return out
