"""Auto-resolve for the one reconcile conflict that is queue bookkeeping.

`agentflow publish --reconcile` (rfd_publish.reconcile_main) stops - and mails
both humans - whenever org main and rfd62794 main both touched the same
directive's queue block: a Status flip plus an appended status-log line on each
side is a real git conflict even though the queue grammar makes the merge
unambiguous (Queue_Block_Merge_Driver directive, 2026-10-15). This resolves
exactly that case; anything it cannot order stays a conflict - it never guesses.

- `resolve(base, ours, theirs)` - pure text merge. Outside the queue:start..
  queue:end markers a plain three-way rule (sides identical, or only one side
  moved); inside, the status log is the UNION of both sides' lines ordered by
  timestamp (duplicates dropped, ties stable with org first), and Status comes
  from the side whose last transition sits later in the unioned log. Refuses
  on: an outside change on both sides, a field changed on both sides the rule
  cannot order, a regressing Status, an edge absent from queue_block's edge
  map, an unparseable block, missing/duplicated markers.
- `try_resolve_conflicts(repo, org, rfd, git)` - the git shell. Conflicted
  paths come from `git merge-tree --write-tree --name-only` (the same form
  pr_conflicts relies on: first line the written tree, then the names). Every
  conflicted path must be a docs/directives/*.md file resolve() accepts, else
  None. On success the tree is rebuilt with hash-object + read-tree /
  update-index / write-tree over a throwaway GIT_INDEX_FILE - under the
  caller's scratch objects dir on a dry run, a private dir next to the repo
  otherwise. HEAD, the live index and the working tree are never touched.
"""

from __future__ import annotations

import re
import shutil
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

from agentflow_core.domain import queue_block as qb
from agentflow_loop import repo_env


def _edge_legal(current, new) -> bool:
    """Edge legality alone (no actor rules) against the queue-block edge map."""
    return new in qb._ALLOWED.get(current, set())

_PREFIX = "docs/directives/"

#: A date-only stamp ("2026-10-15 · ...") - a log's first line may carry one
#: (qb._LOG_TS_RE wants YYYY-MM-DD HH:MM). Sorts before same-day stamps.
_DATE_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})(?:\s|·|$)")

#: Status + Assigned to + Branch + Base branch follow the side the log picks;
#: a one-sided change relative to base always wins. Every other field merges
#: strictly three-way: identical, or only one side moved.
_FOLLOW_SIDE = ("assigned_to", "branch", "base_branch")
_THREE_WAY = ("policy", "depends_on", "base_commit", "parent", "depth", "phase",
              "model", "escalated", "agent_type", "persona", "pipeline",
              "head_commit", "head_remote", "kind", "priority")


@dataclass(frozen=True)
class Resolution:
    ok: bool
    text: str = ""
    reason: str = ""


@dataclass(frozen=True)
class Resolved:
    tree: str = ""
    files: tuple = field(default_factory=tuple)


def _marker_lines(text: str, marker: str) -> int:
    return sum(1 for line in text.splitlines() if qb.is_marker_line(line, marker))


def _span(text: str):
    return qb._BLOCK_RE.search(text)


def _without_block(text: str, m) -> str:
    return text[:m.start()] + text[m.end():]


def _stamp(entry: str) -> str | None:
    """A status-log line's sortable stamp: YYYY-MM-DD[ HH:MM], else None."""
    m = qb._LOG_TS_RE.match(entry)
    if m:
        return m.group(1)
    m = _DATE_RE.match(entry)
    return m.group(1) if m else None


def _transition(entry: str) -> tuple | None:
    """(from, to) of a ` · <actor> · <from> → <to>` line ('none' -> None), else
    None - assignee writes and Escalated stamps name no status source."""
    parts = entry.split(" · ", 2)
    if len(parts) < 3 or " → " not in parts[2]:
        return None
    frm, _, tail = parts[2].partition(" → ")
    frm = None if frm.strip() == "none" else frm.strip()
    if frm is not None and frm not in qb.STATUSES:
        return None
    return frm, tail.split(" — ", 1)[0].strip()


def _merge_log(ours_log, theirs_log) -> tuple[list | None, str]:
    """Both sides' log lines unioned, ordered by timestamp: duplicates drop,
    ties hold union order (org first), and an untimestamped line keeps its place
    by inheriting the stamp of the line it followed. Any transition edge the
    union carries that queue_block's edge map lacks refuses the merge."""
    union = list(dict.fromkeys([*ours_log, *theirs_log]))
    anchor, keys = "", []
    for i, entry in enumerate(union):
        stamp = _stamp(entry)
        if stamp is not None:
            anchor = stamp
        keys.append(stamp if stamp is not None else anchor)
    log = [union[i] for i in sorted(range(len(union)), key=lambda i: (keys[i], i))]
    for entry in log:
        edge = _transition(entry)
        if edge is not None and not _edge_legal(*edge):
            frm = "none" if edge[0] is None else edge[0]
            return None, f"illegal status transition {frm} → {edge[1]} in the unioned log"
    return log, ""


def _last_transition(log: list, side_entries: set) -> int | None:
    """The unioned log index of the last transition line this side carries."""
    found = None
    for i, entry in enumerate(log):
        if entry in side_entries and _transition(entry):
            found = i
    return found


def _merge_state(base, ours, theirs):
    log, why = _merge_log(ours.log, theirs.log)
    if log is None:
        return None, why
    pos_o = _last_transition(log, set(ours.log))
    pos_t = _last_transition(log, set(theirs.log))
    if pos_o is not None and pos_t is None:
        chosen, other = ours, theirs
    elif pos_t is not None and pos_o is None:
        chosen, other = theirs, ours
    elif pos_o != pos_t:
        chosen, other = (ours, theirs) if pos_o > pos_t else (theirs, ours)
    elif ours.status == theirs.status:
        chosen, other = ours, theirs          # tie on a shared line, same status
    else:
        return None, "Status differs but the unioned log's last transition is shared"
    status = chosen.status
    if status is not None and status not in qb.STATUSES:
        return None, f"Status {status!r} is not a legal status"
    if other.status != status and not _edge_legal(other.status, status or ""):
        return None, (f"Status would regress: {other.status!r} on one side, "
                      f"{status!r} by the unioned log")
    fields = {}
    for name in _FOLLOW_SIDE:
        b, o, t = getattr(base, name), getattr(ours, name), getattr(theirs, name)
        fields[name] = o if o == t else (t if o == b else
                                       (o if t == b else getattr(chosen, name)))
    for name in _THREE_WAY:
        b, o, t = getattr(base, name), getattr(ours, name), getattr(theirs, name)
        if o == t:
            fields[name] = o
        elif o == b:
            fields[name] = t
        elif t == b:
            fields[name] = o
        else:
            return None, f"{name.replace('_', ' ')} changed on both sides"
    return qb.QueueState(status=status, log=tuple(log), **fields), ""


def resolve(base: str, ours: str, theirs: str) -> Resolution:
    """Merge one file's three texts around its queue block; never guesses."""
    spans, states = {}, {}
    for name, text in (("base", base), ("ours", ours), ("theirs", theirs)):
        starts = _marker_lines(text, qb.START)
        ends = _marker_lines(text, qb.END)
        if name == "base" and starts == ends == 0:
            states[name] = qb.QueueState()      # add/add: no base block exists
            continue
        if starts != 1 or ends != 1:
            return Resolution(False, reason=f"{name}: queue markers missing or duplicated")
        m = _span(text)
        st = qb.parse(text)
        if m is None or st is None:
            return Resolution(False, reason=f"{name}: queue block does not parse")
        spans[name], states[name] = m, st
    base_out = _without_block(base, spans["base"]) if "base" in spans else base
    ours_out = _without_block(ours, spans["ours"])
    theirs_out = _without_block(theirs, spans["theirs"])
    if ours_out == theirs_out:
        carrier, cm = ours, spans["ours"]
    elif ours_out == base_out:
        carrier, cm = theirs, spans["theirs"]   # only theirs moved outside
    elif theirs_out == base_out:
        carrier, cm = ours, spans["ours"]       # only ours moved outside
    else:
        return Resolution(False, reason="both sides changed text outside the queue block")
    merged, why = _merge_state(states["base"], states["ours"], states["theirs"])
    if merged is None:
        return Resolution(False, reason=why)
    try:
        block = qb.render(merged)
    except qb.TransitionError as exc:
        return Resolution(False, reason=f"merged block does not render: {exc}")
    text = carrier[:cm.start()] + block + carrier[cm.end():]
    if not text.endswith("\n"):
        text += "\n"
    return Resolution(True, text=text)


def _conflicted_paths(out: str) -> list[str]:
    """Conflicted names in a `merge-tree --write-tree --name-only` report (the
    parse pr_conflicts._conflicted_files makes): line 1 is the written tree
    oid, then names, one per line, ended by a blank line."""
    lines = out.splitlines()[1:]
    i = 0
    while i < len(lines) and not lines[i].strip():
        i += 1
    files = []
    while i < len(lines) and lines[i].strip():
        files.append(lines[i].strip())
        i += 1
    return files


def _g(git, repo, env, *args) -> tuple[int, str]:
    """One seam call; (-1, ..) when the seam cannot take env - without the
    redirect the plumbing would touch the live index, so that run refuses."""
    try:
        return git(repo, *args, env=env)
    except TypeError:
        return -1, "git seam takes no env"


def _show(git, repo, env, ref, path) -> str | None:
    code, out = _g(git, repo, env, "show", f"{ref}:{path}")
    return out if code == 0 else None


def try_resolve_conflicts(repo, org, rfd, git, *, env=None) -> Resolved | None:
    """A merged tree oid for a merge-tree conflict, iff every conflicted path is
    a docs/directives/*.md file whose queue block resolve() accepts. `env` is the
    caller's _scratch_objects_env dict on a dry run (writes land in that
    throwaway store); a real run needs hash-object/write-tree in the real store
    for the merge commit's push."""
    objdir = (env or {}).get("GIT_OBJECT_DIRECTORY")
    own_dir = objdir is None
    scratch = Path(objdir) if objdir else Path(
        tempfile.mkdtemp(prefix="rfd-qbm-", dir=str(Path(repo).resolve().parent)))
    env2 = dict(repo_env.clean_env(repo))
    env2.update(env or {})
    env2["GIT_INDEX_FILE"] = str(scratch / "queue-block-merge.index")
    try:
        code, out = _g(git, repo, env2, "merge-tree", "--write-tree",
                       "--name-only", org, rfd)
        if code != 1:
            return None
        files = _conflicted_paths(out)
        conflict_tree = out.splitlines()[0].strip() if out.splitlines() else ""
        if not files or not conflict_tree:
            return None
        if any(not (p.startswith(_PREFIX) and p.endswith(".md")) for p in files):
            return None
        _, mb = _g(git, repo, env2, "merge-base", org, rfd)
        base_sha = mb.splitlines()[0].strip() if mb.splitlines() else ""
        resolved = {}
        for path in files:
            ours_text = _show(git, repo, env2, org, path)
            theirs_text = _show(git, repo, env2, rfd, path)
            if ours_text is None or theirs_text is None:
                return None                     # a delete/modify is not bookkeeping
            base_text = _show(git, repo, env2, base_sha, path) if base_sha else None
            r = resolve(base_text or "", ours_text, theirs_text)
            if not r.ok:
                return None
            resolved[path] = r.text
        code, _ = _g(git, repo, env2, "read-tree", conflict_tree)
        if code != 0:
            return None
        for i, (path, text) in enumerate(resolved.items()):
            tmp = scratch / f"resolved-{i}.md"
            tmp.write_bytes(text.encode("utf-8"))
            code, blob = _g(git, repo, env2, "hash-object", "-w", str(tmp))
            if code != 0 or not blob.strip():
                return None
            _, entry = _g(git, repo, env2, "ls-tree", conflict_tree, "--", path)
            mode = entry.split()[0] if entry.split() else "100644"
            code, _ = _g(git, repo, env2, "update-index", "--add", "--cacheinfo",
                         f"{mode},{blob.strip()},{path}")
            if code != 0:
                return None
        code, tree = _g(git, repo, env2, "write-tree")
        if code != 0 or not tree.strip():
            return None
        return Resolved(tree=tree.strip().splitlines()[0], files=tuple(resolved))
    finally:
        if own_dir:
            shutil.rmtree(scratch, ignore_errors=True)


def merge_or_resolve(repo, org, rfd, git, merge_tree, *, dry_run, enabled):
    """`(code, out, auto)`: the merge-tree of org + rfd, and - when it conflicts
    and `enabled` - the queue-block auto-resolution. A dry run works in a
    scratch object dir so nothing lands in the repo."""
    import contextlib
    from agentflow_loop import rfd_scratch
    with (rfd_scratch.scratch_objects_env(repo, git) if dry_run
          else contextlib.nullcontext()) as env:
        code, out = merge_tree(repo, org, rfd, git, env=env)
        auto = (try_resolve_conflicts(repo, org, rfd, git, env=env)
                if code != 0 and enabled else None)
    return (0, auto.tree, auto) if auto else (code, out, None)
