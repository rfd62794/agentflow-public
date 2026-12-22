"""Recover a confirmed-dead interactive session's mail cursor, claims and
unpushed work (Mailbox_Session_Recovery_Directive §2(4)).

`plan(ledger, state_dir, repo_paths)` walks the caller's confirmed-dead
predecessors (same actor AND install, never the caller itself, never one a
`recovered` record already names - session_ledger.predecessors carries the
rule) and lists the actions each would need:

- `cursor`     adopt_cursor(predecessor cursor, caller cursor) - delegated to
               the history directive's mailbox_cursor module; raises
               CursorUnavailable if it is absent;
- `roster`     end_agent on the predecessor's roster entry, so the hub stops
               holding mail for a dead entity;
- `claim`      every In progress row whose newest `interactive claim:` marker
               names the dead session is TRANSFERRED: a new marker log line
               (`recovered from <session_id>`) that keeps the row's status and
               re-attributes the claim to the caller - never silently released.
               A marker with no session id is reported only;
- `checkpoint` for each repo path the predecessor's cwd was in (and its
               .worktrees/* children): a dirty tree or commits not on any
               remote are pushed as a snapshot commit to
               refs/heads/wip/session-<session_id>-<slug> - dead_run_wip's ref
               scheme and guarded push, but an OUT-OF-TREE snapshot (a scratch
               GIT_INDEX_FILE + write-tree + commit-tree): the working tree and
               its real index are never touched.

`apply(actions)` performs them once per predecessor and appends the ledger's
`recovered` record - only when every applicable action for that predecessor
succeeded, so a failed step (or an absent mailbox_cursor dependency)
stays plannable and is retried by the next `session recover`, never silently
forgotten. Nothing here kills a process, edits a working tree, force-pushes,
or touches a remote beyond the wip/ ref push.
"""

from __future__ import annotations

import os
import re
import subprocess
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace

from agentflow_loop import pushing, session_ledger

_NO_WINDOW = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0


class RecoverError(ValueError):
    pass


class CursorUnavailable(RecoverError):
    """adopt_cursor lives in directive_queue_mcp.mailbox_cursor - absent only on
    a queue install older than Mailbox_History_And_Backlog."""


@dataclass(frozen=True)
class Caller:
    """The session doing the recovering: its ledger id, queue actor, install
    and mailbox cursor name (adopt_cursor's target)."""
    session_id: str
    actor: str
    install: str
    cursor_name: str = ""


@dataclass
class Action:
    """One planned recovery step; `report_only` rows are shown, never applied."""
    kind: str                    # cursor | roster | claim | checkpoint | report
    session_id: str              # the predecessor this recovers
    detail: str
    data: dict = field(default_factory=dict)
    report_only: bool = False
    done: bool = False
    result: str = ""


def _git(repo, *args, env: dict | None = None) -> tuple[int, str]:
    """The git seam shape this module uses: (code, combined output), `env` for
    the snapshot commit's scratch GIT_INDEX_FILE."""
    r = subprocess.run(["git", "-C", str(repo), *args], capture_output=True,
                       text=True, env=env, timeout=120, stdin=subprocess.DEVNULL,
                       creationflags=_NO_WINDOW)
    return r.returncode, (r.stdout + r.stderr).strip()


def adopt_cursor(predecessor_name: str, caller_name: str) -> str:
    """The mail-cursor handover, delegated to mailbox_cursor's never-backwards
    fold. On a queue install old enough to lack the module this still refuses
    with a clear reason instead of guessing at cursor files."""
    try:
        from directive_queue_mcp import mailbox_cursor
    except ImportError as exc:
        raise CursorUnavailable(
            "mail cursor adoption is not available: "
            "directive_queue_mcp.mailbox_cursor (Mailbox_History_And_Backlog_Directive) "
            "has not landed") from exc
    return str(mailbox_cursor.adopt_cursor(predecessor_name, caller_name))


def _end_agent(agent_id: str) -> str:
    """end_agent best-effort on the hub roster; a hub-free install reports the
    skip rather than failing the recovery."""
    from directive_queue_mcp import mailbox_client
    s = mailbox_client.settings()
    if s.problems:
        return "skipped: " + "; ".join(s.problems)
    mailbox_client.end_agent(s.hubs, mailbox_client.token(s.token_file), agent_id)
    return "roster ended"


def _claim_rows(workspace) -> list:
    from directive_queue_mcp import scanner
    if workspace is None:
        from directive_queue_mcp import config
        workspace = config.WORKSPACE_ROOT
    return scanner.scan_workspace(Path(workspace))


def default_seams(settings=None, *, workspace=None) -> SimpleNamespace:
    """The real seams; tests replace the namespace wholesale (a fake pid probe,
    git runner and push, in-memory claim rows)."""
    from directive_queue_mcp import runner, store
    ws = Path(workspace) if workspace else getattr(settings, "workspace", None)
    return SimpleNamespace(
        pid_alive=runner.pid_alive,
        git=_git,
        push=lambda tree, url, refspec: pushing.push(Path(tree), url, refspec),
        adopt_cursor=adopt_cursor,
        end_agent=_end_agent,
        claim_rows=lambda: _claim_rows(ws),
        append_log=store.append_log,
    )


# ---- the plan -----------------------------------------------------------------

_CLAIM_SESSION_RE = re.compile(r"\bsession\s+([0-9A-Za-z_-]+)")


def _claim_session(log) -> str | None:
    """The session the NEWEST `interactive claim:` marker line names; None when
    the marker carries no session id."""
    from directive_queue_mcp.queue_block import INTERACTIVE_CLAIM_PREFIX
    for entry in reversed(tuple(log or ())):
        if INTERACTIVE_CLAIM_PREFIX in str(entry):
            match = _CLAIM_SESSION_RE.search(str(entry))
            return match.group(1) if match else None
    return None


def _key(path) -> str:
    """Case- and separator-normalised path string - Windows checkouts compare
    case-insensitively (a recorded cwd vs a discovered repo path)."""
    return os.path.normcase(os.path.normpath(str(path)))


def _worktrees_of(repo: Path) -> list[Path]:
    """The repo's worktree children - both layouts this workspace uses:
    <repo>/.worktrees/* and the sibling .worktrees/<repo>--* directory."""
    out = []
    inside = repo / ".worktrees"
    if inside.is_dir():
        out += [p for p in inside.iterdir() if p.is_dir()]
    siblings = repo.parent / ".worktrees"
    if siblings.is_dir() and siblings != inside:
        out += [p for p in siblings.iterdir()
                if p.is_dir() and p.name.startswith(repo.name + "--")]
    return out


def _trees_for(pred: dict, repo_paths) -> list[Path]:
    """Each repo path the predecessor's cwd was in, plus its worktree children."""
    cwd = str(pred.get("cwd") or "")
    if not cwd:
        return []
    try:
        cwd_key = _key(cwd)
        cwd_path = Path(cwd)
    except (OSError, ValueError):
        return []
    trees: list[Path] = []
    for rp in repo_paths:
        try:
            rp = Path(rp)
            rp_key = _key(rp)
        except (OSError, ValueError):
            continue
        in_repo = (cwd_key == rp_key or cwd_key.startswith(rp_key + os.sep)
                   or (cwd_path.parent.name == ".worktrees"
                       and cwd_path.name.lower().startswith(rp.name.lower() + "--")))
        if not in_repo:
            continue
        for tree in [rp, *_worktrees_of(rp)]:
            if _key(tree) not in {_key(t) for t in trees}:
                trees.append(tree)
    return trees


def _tree_state(tree: Path, seams) -> tuple[bool, int] | None:
    """(dirty, unpushed commit count); None when `tree` is not a git checkout.
    `--not --remotes` counts against remote-tracking refs as they stand - no
    fetch, so a stale tracking view can only over-report work to save."""
    code, _ = seams.git(tree, "rev-parse", "--git-dir")
    if code != 0:
        return None
    code, out = seams.git(tree, "status", "--porcelain")
    dirty = bool(code == 0 and out.strip())
    code, out = seams.git(tree, "rev-list", "--count", "HEAD", "--not", "--remotes")
    unpushed = int(out.strip()) if code == 0 and out.strip().isdigit() else 0
    has_head = seams.git(tree, "rev-parse", "--verify", "-q", "HEAD")[0] == 0
    return dirty, (unpushed if has_head else 0)


def plan(ledger, state_dir, repo_paths, *, caller: Caller, now=None, seams=None,
         dead_after_min: float = session_ledger.DEAD_AFTER_MIN) -> list[Action]:
    """The recovery actions for every confirmed-dead predecessor of the caller.
    `ledger` is session_ledger.sessions(state_dir) or the state_dir itself;
    `repo_paths` are the repo roots to search for the predecessor's trees."""
    seams = seams or default_seams()
    now_dt = session_ledger._norm_now(now)
    folded = session_ledger.sessions(ledger) if isinstance(ledger, (str, Path)) else ledger
    rows = list(seams.claim_rows() or [])
    actions: list[Action] = []
    for sid in sorted(folded):
        rec = folded[sid]
        if sid == str(caller.session_id) or rec.get("recovered"):
            continue
        if str(rec.get("actor") or "") != str(caller.actor) \
                or str(rec.get("install") or "") != str(caller.install):
            continue
        st = session_ledger._state_of(rec, now=now_dt, pid_alive=seams.pid_alive,
                                      dead_after_min=dead_after_min)
        if st == "dead":
            actions += _plan_dead(rec, caller, repo_paths, rows, seams)
        elif st == "unknown" and "began" in rec:
            actions.append(Action("report", sid, report_only=True,
                                  detail=f"session {sid} has no pid record - "
                                         "unknown, not auto-recovered"))
    return actions


def _plan_dead(pred: dict, caller: Caller, repo_paths, rows, seams) -> list[Action]:
    sid = str(pred["session_id"])
    out = [Action("cursor", sid,
                  data={"from": str(pred.get("cursor") or pred.get("actor") or ""),
                        "to": caller.cursor_name},
                  detail=f"adopt mail cursor {pred.get('cursor') or pred.get('actor')} "
                         f"-> {caller.cursor_name or '(unset)'}"),
           Action("roster", sid, data={"agent_id": sid},
                  detail=f"end roster entry {sid}")]
    for row in rows:
        if str(getattr(row, "queue_label", "") or "") != "In progress":
            continue
        log = getattr(row, "queue_log", ()) or ()
        try:
            from directive_queue_mcp.queue_block import interactive_claimed
            claimed = interactive_claimed(log)
        except Exception:                                            # noqa: BLE001
            claimed = False
        if not claimed:
            continue
        owner = _claim_session(log)
        label = f"{getattr(row, 'repo', '?')}/{getattr(getattr(row, 'path', None), 'name', '?')}"
        if owner is None:
            out.append(Action("report", sid, report_only=True,
                              detail=f"{label}: interactive claim has no session id - "
                                     "reported only"))
        elif owner == sid:
            out.append(Action("claim", sid,
                              data={"path": str(row.path),
                                    "repo_root": str(_repo_root_of(Path(row.path)))},
                              detail=f"{label}: transfer claim -> {caller.session_id}"))
    if not str(pred.get("cwd") or ""):
        out.append(Action("report", sid, report_only=True,
                          detail=f"session {sid} recorded no cwd - its checkouts "
                                 "cannot be located"))
        return out
    for tree in _trees_for(pred, repo_paths):
        state = _tree_state(tree, seams)
        if state is None:
            continue
        dirty, unpushed = state
        if not dirty and not unpushed:
            continue
        ref = _wip_ref(sid, tree)
        bits = (["dirty"] if dirty else []) + \
               ([f"{unpushed} unpushed commit{'s' if unpushed != 1 else ''}"] if unpushed else [])
        out.append(Action("checkpoint", sid,
                          data={"tree": str(tree), "ref": ref or "",
                                "dirty": dirty, "unpushed": unpushed},
                          detail=f"{tree.name}: {' + '.join(bits)} -> "
                                 f"{ref or 'UNSAFE REFNAME (refused)'}"))
    return out


def _repo_root_of(path: Path) -> Path:
    """The checkout a directive file lives in - the nearest ancestor holding a
    .git (a file in a linked worktree, a dir otherwise); path.parents[2] is the
    conventional <repo>/docs/directives/<file> fallback."""
    for cand in (path.parent, *path.parents):
        if (cand / ".git").exists():
            return cand
    parents = list(path.parents)
    return parents[2] if len(parents) > 2 else path.parent


def _wip_ref(session_id: str, tree: Path) -> str | None:
    """refs/heads/wip/session-<id>-<tree slug>, through dead_run_wip's own
    refname guard so a hostile tree name can never push outside wip/."""
    from agentflow_loop import dead_run_wip
    slug = re.sub(r"[^0-9A-Za-z-]+", "-", tree.name).strip("-") or "tree"
    return dead_run_wip._wip_ref(f"session-{session_id}-{slug}")


# ---- the apply ----------------------------------------------------------------

def _snapshot_commit(tree: Path, session_id: str, seams) -> str:
    """A commit whose tree is the checkout's CURRENT dirty state, built on a
    scratch GIT_INDEX_FILE inside the real git dir: the working tree, its real
    index and its checked-out branch are all left exactly as found."""
    code, head = seams.git(tree, "rev-parse", "--verify", "-q", "HEAD")
    parent = head.strip() if code == 0 else ""
    code, gitdir = seams.git(tree, "rev-parse", "--git-dir")
    if code != 0 or not gitdir.strip():
        raise RecoverError(f"{tree}: not a git checkout")
    git_dir = Path(gitdir.strip())
    if not git_dir.is_absolute():
        git_dir = (tree / git_dir).resolve()
    fd, tmp = tempfile.mkstemp(dir=str(git_dir), prefix="session-index-")
    os.close(fd)
    os.unlink(tmp)                       # the scratch index must start absent, not zeroed
    env = {**os.environ, "GIT_INDEX_FILE": str(tmp)}
    from agentflow_loop import dead_run_wip
    try:
        code, out = seams.git(tree, "add", "-A", "--", ".",
                              *(f":!{p}" for p in dead_run_wip.SALVAGE_EXCLUDE), env=env)
        if code != 0:
            raise RecoverError(f"{tree}: scratch-index add failed: {out[:120]}")
        code, tree_sha = seams.git(tree, "write-tree", env=env)
        if code != 0 or not tree_sha.strip():
            raise RecoverError(f"{tree}: write-tree failed: {tree_sha[:120]}")
        args = ["commit-tree", tree_sha.strip()]
        if parent:
            args += ["-p", parent]
        args += ["-m", f"WIP snapshot: recovered session {session_id}"]
        code, commit = seams.git(tree, *args, env=env)
        if code != 0 or not commit.strip():
            raise RecoverError(f"{tree}: commit-tree failed: {commit[:120]}")
        return commit.strip()
    finally:
        try:
            os.unlink(tmp)
        except OSError:
            pass


def _apply_checkpoint(action: Action, seams) -> str:
    tree = Path(action.data["tree"])
    sha = _snapshot_commit(tree, action.session_id, seams) if action.data.get("dirty") \
        else seams.git(tree, "rev-parse", "HEAD")[1].strip()
    if not sha:
        raise RecoverError(f"{tree}: no HEAD to checkpoint")
    ref = str(action.data.get("ref") or "")
    if not ref:
        raise RecoverError(f"{tree}: refused - checkpoint ref name escapes wip/")
    ok, detail = seams.push(tree, "origin", f"{sha}:{ref}")
    if not ok:
        raise RecoverError(f"push of {ref} refused: {str(detail)[:100]}")
    return f"{ref}@{sha[:7]}"


_CLAIM_TRANSFER = "interactive claim: recovered from {pred}; no dispatch; session {caller}"


def apply(state_dir, actions, *, by: str, actor: str, now=None, seams=None) -> list[Action]:
    """Perform the plan once. A `recovered` record lands for each predecessor
    whose applicable actions ALL succeeded - a half-applied predecessor stays
    plannable so the next run retries what failed rather than losing it."""
    seams = seams or default_seams()
    for action in actions:
        if action.report_only:
            action.result = "report only"
            continue
        try:
            if action.kind == "cursor":
                action.result = str(seams.adopt_cursor(action.data["from"],
                                                       action.data["to"]) or "adopted")
            elif action.kind == "roster":
                action.result = str(seams.end_agent(action.data["agent_id"]))
            elif action.kind == "claim":
                note = _CLAIM_TRANSFER.format(pred=action.session_id, caller=by)
                seams.append_log(Path(action.data["path"]),
                                 Path(action.data["repo_root"]), note, actor)
                action.result = f"claim transferred ({note})"
            elif action.kind == "checkpoint":
                action.result = _apply_checkpoint(action, seams)
            else:
                raise RecoverError(f"unknown action kind {action.kind!r}")
            action.done = True
        except Exception as exc:                                    # noqa: BLE001
            action.result = f"failed: {exc}"
    done_by: dict[str, list[Action]] = {}
    for action in actions:
        done_by.setdefault(action.session_id, []).append(action)
    for sid, group in done_by.items():
        applicable = [a for a in group if not a.report_only]
        if applicable and all(a.done for a in applicable):
            session_ledger.record_recovered(
                state_dir, sid, by=by, now=now,
                results=[{"kind": a.kind, "detail": a.detail, "result": a.result}
                         for a in group])
    return actions
