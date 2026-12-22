"""The propulsion engine: an approved roadmap advances itself.

With a `status: approved` roadmap (agentflow_board.roadmap), code - not a model -
decides what happens next. Each pass walks the board's propelled projects, checks
the active milestone's exits on a per-repo cadence, advances it when every entry
holds, syncs queued steps with the queue, and turns the next ready step into a
directive - auto-approved through the queue's policy row only when it is small
and low-risk, left Queued for Robert otherwise.

Spec: docs/superpowers/specs/2026-09-22-roadmaps-design.md (R4, R5, R6) plus the
propulsion directive's 3a amendment:

  pick      `roadmap.next_steps` - needs satisfied, highest value first
  proof     a merged/Done directive marks its step `done` only after the step's
            own `accept` entries pass here - the check decides, never the agent
  gate      only `size: S|M` steps of an `auto_kinds` kind are auto-approved;
            `L` steps and steps with no `accept` entry are never dispatched
  breaker   a step queued over 3 days, or whose directive was blocked twice,
            goes back to `pending` and is not redispatched; a milestone with
            two circuit-broken steps becomes `blocked` and is reported
  re-plan   a stale roadmap (`roadmap.stale`), or an active milestone with no
            dispatchable step, gets one `Roadmap_Replan_<date>_Directive.md`
            (kind `docs`, Queued, never auto-approved)
  ledger    one JSON line per finished step in `propel_outcomes.jsonl`, read
            back by `agentflow propel --stats`

`run(settings, now, seams)` is pure orchestration - every file read, git call,
shell command, queue write and notification goes through `seams`, so tests drive
it against tmp_path repos with fakes and never touch a real checkout.

Children (docs/children.json, spec C1-C6): a repo pass builds one `_Unit` per
propelled thing - the repo plus every declared child with an approved roadmap.
A child is addressed `Repo/child-id`, keeps one open step like the repo, is
checked against its own root on the parent's cadence, and works under its
resolved direction caps (hours 0 skips it; high stakes means its steps are
never auto-approved). `[propel] max_open_per_repo` (default 2) bounds the
whole family's open steps. Directives always live in the repo's
docs/directives - the parent stays the git unit - with the child id in the
filename (`Roadmap_<child>_M1_M1.1_Directive.md`).
"""

from __future__ import annotations

import inspect
import json
import os
import re
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

from agentflow_board import roadmap
from agentflow_loop import directive_text, messages, quality, roadmap_exit
from agentflow_loop.messages import Message

STATE_FILE = "propel.json"
OUTCOMES_FILE = "propel_outcomes.jsonl"
#: The reserved `repos` key the tick's sub-task pass charges its approvals to.
#: It can never collide with a real repo: repos keys only ever come from the
#: board's project folders. Keeping it in the same `created`/`day` accounting
#: is what makes the spawn budget shared rather than parallel (S8).
SUBTASKS_KEY = "_subtasks"
TEST_TIMEOUT_S = 900                 # the spec's 15-minute cap for `test` checks
CIRCUIT_QUEUED_DAYS = 3
CIRCUIT_MAX_BLOCKS = 2
POLICY_KIND = "roadmap-step"
ACTOR = "agentflow-tick"

DEFAULT_TIERS = ("active", "infra")
DEFAULT_PRIORITY_REPOS = ("AgentFlow", "RFD_Memory_MCP")
DEFAULT_MAX_NEW_PER_DAY = 6
DEFAULT_AUTO_KINDS = ("tests", "docs", "refactor", "fix")
DEFAULT_CHECK_EVERY_HOURS = 24
DEFAULT_FOCUS_CHECK_EVERY_HOURS = 4
DEFAULT_MAX_OPEN_PER_REPO = 2

_SLUG_RE = re.compile(r"[^A-Za-z0-9._-]+")


def _log(settings, line: str) -> None:
    try:
        from agentflow_loop import tick      # late: tick imports this module
        tick._log(settings, line)
    except Exception:
        pass


def _cfg(settings) -> dict:
    """The raw [propel] table with the directive's defaults applied."""
    cfg = getattr(settings, "propel", None) or {}
    return {
        "enabled": bool(cfg.get("enabled", False)),
        "tiers": tuple(str(t) for t in (cfg.get("tiers") or DEFAULT_TIERS)),
        "priority": [str(r) for r in (cfg.get("priority_repos") or DEFAULT_PRIORITY_REPOS)],
        "max_new": int(cfg.get("max_new_per_day") or DEFAULT_MAX_NEW_PER_DAY),
        "auto_kinds": {str(k) for k in (cfg.get("auto_kinds") or DEFAULT_AUTO_KINDS)},
        "check_hours": float(cfg.get("check_every_hours") or DEFAULT_CHECK_EVERY_HOURS),
        "focus_check_hours": float(cfg.get("focus_check_hours")
                                   or DEFAULT_FOCUS_CHECK_EVERY_HOURS),
        # Open roadmap steps a repo's whole family - the repo itself plus its
        # children - may hold at once. A repo declaring twelve demos must not
        # fill the queue with them; the ceiling bounds the family, not each
        # child (each child still gets only one open step, like the repo).
        "max_open_per_repo": int(cfg.get("max_open_per_repo")
                                 or DEFAULT_MAX_OPEN_PER_REPO),
        # How old the newest green full-suite Evidence record on the default
        # branch may be before an exit/accept `test:` that runs the whole
        # suite reports "waiting on nightly full suite" (roadmap_exit).
        "full_suite_max_age_hours": float(
            cfg.get("full_suite_max_age_hours")
            or roadmap_exit.DEFAULT_FULL_SUITE_MAX_AGE_H),
    }


def _parse_dt(value) -> datetime | None:
    try:
        return datetime.fromisoformat(str(value))
    except (TypeError, ValueError):
        return None


def _log_time(entry: str) -> datetime | None:
    """The `YYYY-MM-DD HH:MM` stamp prefixing a queue-log entry."""
    stamp = entry.lstrip("- ").split(" · ", 1)[0].strip()
    try:
        return datetime.strptime(stamp, "%Y-%m-%d %H:%M")
    except ValueError:
        return None


def _slug(text: str) -> str:
    return _SLUG_RE.sub("-", str(text)).strip("-") or "step"


@dataclass(frozen=True)
class _Unit:
    """One thing propel propels: the repo itself (child None) or one declared
    child. `root` is always the repo checkout - git commits and docs/directives/
    live there, because the parent repo stays the git unit (spec C5). `docs` is
    where the unit's ROADMAP.md lives (docs/ for the repo; the child's `path`
    or `docs_path` for a child) and `check` is where its `file`/`test`/`grep`
    exit and accept entries run."""
    key: str                    # "Repo" or "Repo/child-id" - state key + address
    repo: str                   # the repo folder name
    root: Path                  # the repo checkout
    check: Path                 # root exit/accept checks run against
    docs: Path                  # the folder holding this unit's ROADMAP.md
    child: str | None = None
    auto_ok: bool = True        # a high-stakes child never auto-approves


def _children(root: Path) -> tuple:
    """The repo's declared children (docs/children.json, M6.1). () while the
    board package has no `children` module and () for a repo without the file -
    in both cases the repo propels exactly as it always has."""
    try:
        from agentflow_board import children
    except ImportError:
        return ()
    try:
        return tuple(children.load(root))
    except Exception:                                         # noqa: BLE001
        return ()


def _takes_child_id(fn) -> bool:
    """Does this board loader accept `child_id`? The M6.2 signature; before
    that lands it takes the repo root alone and the caller reads the child's
    own file instead."""
    try:
        return "child_id" in inspect.signature(fn).parameters
    except (TypeError, ValueError):
        return False


def _unit_roadmap(unit: _Unit):
    """The unit's roadmap, or None when absent/unreadable. M6.2's merged
    `roadmap.load(root, child_id)` when the installed signature offers it;
    the child's own ROADMAP.md parsed the same way otherwise."""
    if unit.child is None:
        return roadmap.load(unit.root)
    if _takes_child_id(roadmap.load):
        try:
            return roadmap.load(unit.root, unit.child)
        except TypeError:
            pass
    path = unit.docs / "ROADMAP.md"
    if not path.is_file():
        return None
    text = roadmap._read(path)
    if text is None:
        return roadmap.Roadmap(path=path,
                               errors=[f"{path.name}: could not read the file as utf-8"])
    data, errors = roadmap._load_block(text)
    return roadmap._to_roadmap(data, path, errors)


def _unit_caps(root: Path, child_id: str) -> tuple[str, str]:
    """(hours_per_week, stakes) a child works under. M6.2's merged direction
    when installed - the child's answers override the parent's, unanswered
    fields inherit, and the result can only ever tighten the parent's caps
    (C4); the repo's own DIRECTION.md stands in before that lands."""
    try:
        from agentflow_board import direction
    except ImportError:
        return "", ""
    try:
        if _takes_child_id(direction.load):
            d = direction.load(root, child_id)
        elif getattr(direction, "resolve", None) is not None:
            d = direction.resolve(root, child_id)
        else:
            d = direction.load(root)
    except Exception:                                         # noqa: BLE001
        return "", ""
    if d is None:
        return "", ""
    return str(getattr(d, "hours_per_week", "") or ""), \
        str(getattr(d, "stakes", "") or "")


def _roadmap_path(unit: _Unit) -> Path:
    return unit.docs / "ROADMAP.md"


def _roadmap_rel(unit: _Unit) -> str:
    """The unit's roadmap path relative to the checkout, for git add/commit."""
    try:
        return _roadmap_path(unit).relative_to(unit.root).as_posix()
    except ValueError:
        return _roadmap_path(unit).as_posix()


def directive_state(root: Path, filename: str):
    """The queue block of <repo>/docs/directives/<filename>; None when unreadable."""
    try:
        from directive_queue_mcp import queue_block as qb
    except ImportError:
        return None
    try:
        return qb.parse((root / "docs" / "directives"
                         / roadmap_exit.row_file(filename)).read_text(
            encoding="utf-8", errors="replace"))
    except OSError:
        return None


# --------------------------------------------------------------------------- state


def _load(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        data = {}
    if not isinstance(data, dict):
        data = {}
    repos = data.get("repos")
    return {"repos": repos if isinstance(repos, dict) else {},
            "waiting_sent": list(data.get("waiting_sent") or [])}


def _save(path: Path, state: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=1, sort_keys=True, default=str) + "\n",
                   encoding="utf-8")
    os.replace(tmp, path)


def created_today(state: dict, today: str) -> int:
    """The shared spawn budget's spend today: every `created` count stamped
    `day == today` — propel's own directives AND sub-task approvals, so the
    two engines draw one daily ceiling, not one each (sub-tasks spec S8)."""
    return sum(int(r.get("created", 0)) for r in state["repos"].values()
               if isinstance(r, dict) and r.get("day") == today)


def record_spawn(state: dict, key: str, today: str) -> None:
    """Charge one spawn to the shared day counter under `key` — the same
    `repos`/`created`/`day` accounting propel uses per repo."""
    rec = state["repos"].setdefault(key, {})
    if rec.get("day") != today:
        rec["day"] = today
        rec["created"] = 0
    rec["created"] = int(rec.get("created", 0)) + 1


def _outcome(settings, repo: str, step, srec: dict, result: str, now: datetime) -> None:
    """One JSON line per finished roadmap step - the data future size/value
    defaults get built on (3a.7). `result` is merged | failed-accept | blocked |
    circuit-broken."""
    minutes = None
    started = _parse_dt(srec.get("queued_at"))
    if started is not None:
        minutes = max(0, round((now - started).total_seconds() / 60))
    line = {"repo": repo, "step": step.id, "kind": step.kind, "size": step.size,
            "agent": str(srec.get("agent") or ""), "result": result,
            "minutes": minutes, "at": now.isoformat(timespec="seconds")}
    from agentflow_loop import ledgers
    ledgers.append(settings.state_dir, "propel_outcomes", line, now=now,
                   secrets_file=getattr(settings, "secrets_file", None))


def stats_text(state_dir: Path) -> str:
    """`agentflow propel --stats`: success rate by kind and agent from the ledger."""
    try:
        rows = [json.loads(l) for l in (Path(state_dir) / OUTCOMES_FILE)
                .read_text(encoding="utf-8").splitlines() if l.strip()]
    except OSError:
        rows = []
    if not rows:
        return "no roadmap step outcomes yet"

    def rates(key: str) -> dict:
        groups: dict[str, list] = {}
        for row in rows:
            groups.setdefault(str(row.get(key) or "-"), []).append(row)
        return {name: (sum(1 for r in v if r.get("result") == "merged"), len(v))
                for name, v in sorted(groups.items())}

    lines = [f"{len(rows)} roadmap step outcome(s):"]
    for label, key in (("by kind", "kind"), ("by agent", "agent")):
        lines.append(f"{label}:")
        for name, (merged, total) in rates(key).items():
            lines.append(f"  {name}: {merged}/{total} merged ({round(100 * merged / total)}%)")
    return "\n".join(lines)


# --------------------------------------------------------------------------- checks


def _holds(root: Path, entry: dict, seams, full=None,
           run_tests: bool = True) -> tuple[bool | None, str]:
    """Does one exit/accept entry hold? (None, why) means unmeasurable: a `test`
    on a dirty checkout is skipped, not failed - a half-edited tree is not the
    repo's state (the same rule quality.run enforces for the suite finders).
    `full(cmd) -> (verdict, why)` answers a whole-suite `test` from recorded
    evidence (roadmap_exit) instead of running it inline under the 900 s cap."""
    key, value = next(iter(entry.items()))
    if key == "file":
        return (root / str(value)).is_file(), f"file {value}"
    if key == "grep":
        value = value if isinstance(value, dict) else {}
        path = root / str(value.get("path") or "")
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return False, f"grep {value.get('path')} unreadable"
        try:
            found = re.search(str(value.get("pattern") or ""), text) is not None
        except re.error:
            return False, f"grep {value.get('path')} bad pattern"
        return found, f"grep {value.get('path')}"
    if key == "test":
        if full is not None and roadmap_exit.is_full_suite_cmd(value):
            return full(str(value))
        if not run_tests:
            # The flow level's sync prologue never runs a suite inside its
            # short slice: the full propel pass (the tick) measures it.
            return None, "test left to the full propel pass"
        code, out = seams.git(root, "status", "--porcelain")
        if code != 0 or (out or "").strip():
            return None, "test skipped - checkout has uncommitted changes"
        code, out = seams.run(str(value), root, TEST_TIMEOUT_S)
        counts = quality.parse(out)
        ok = (code == 0 and (counts["failed"] or 0) == 0
              and (counts["skipped"] or 0) == 0 and (counts["errors"] or 0) == 0)
        return ok, f"test exit {code}"
    return False, f"unknown check {key!r}"


def _all_hold(root: Path, entries, seams, full=None,
              run_tests: bool = True) -> tuple[bool | None, str]:
    """Do all entries hold? None when any could not be measured (a skipped test
    is not a failure, but it is not a pass either - the milestone waits)."""
    reasons, undetermined = [], False
    for entry in entries:
        ok, why = _holds(root, entry, seams, full, run_tests)
        reasons.append(why)
        if ok is None:
            undetermined = True
        elif not ok:
            return False, "; ".join(reasons)
    if undetermined:
        return None, "; ".join(reasons)
    return True, "; ".join(reasons)


# --------------------------------------------------------------------------- helpers


def _repos(board, tiers, priority, protected) -> list[str]:
    """Eligible repo folder names, propelled in order: priority_repos first,
    then the focus project's repos, then board order. Tier-filtered, deduped,
    protected excluded."""
    focus_folders: set[str] = set()
    if board.focus:
        try:
            focus_folders = board.project(board.focus).folders()
        except KeyError:
            pass
    seen, candidates = set(), []
    for index, project in enumerate(board.projects()):
        if project.tier not in tiers:
            continue
        for folder in sorted(project.folders()):
            if folder in seen or folder in protected:
                continue
            seen.add(folder)
            candidates.append((folder, folder in focus_folders, index))
    rank = {name.lower(): i for i, name in enumerate(priority)}

    def order(item) -> tuple:
        repo, focused, index = item
        if repo.lower() in rank:
            return (0, rank[repo.lower()], index)
        if focused:
            return (1, 0, index)
        return (2, 0, index)

    return [repo for repo, _f, _i in sorted(candidates, key=order)]


def _move(unit: _Unit, fn, *args) -> bool:
    """A roadmap writer that reports success as "<id>: status -> <status>"."""
    try:
        return "->" in str(fn(_roadmap_path(unit), *args))
    except Exception:
        return False


def _move_step(unit: _Unit, step_id: str, status: str, *, directive=None) -> bool:
    """roadmap.set_step plus the one thing it cannot do: clear `directive`
    (directive=None leaves the field alone, "" clears it)."""
    def mutate(data):
        for m in data.get("milestones") or []:
            for s in m.get("steps") or []:
                if isinstance(s, dict) and s.get("id") == step_id:
                    s["status"] = status
                    if directive is not None:
                        s["directive"] = directive
                    return None
        return f"no step {step_id!r}"

    try:
        return roadmap._edit(_roadmap_path(unit), mutate) is None
    except Exception:
        return False


def _commit(root: Path, message: str, paths: list[str], seams) -> None:
    """Commit exactly the named paths in the repo (`--only`), like the queue's
    own status commits - an engine edit never sweeps up somebody else's work."""
    seams.git(root, "add", "--", *paths)
    seams.git(root, "commit", "--only", "-m", message, "--", *paths)


def _queue_block(assigned: str, log_entry: str, policy: str | None) -> str:
    from directive_queue_mcp import queue_block as qb
    return qb.render(qb.QueueState(status="Queued", assigned_to=assigned,
                                   log=(log_entry,), policy=policy))


def _queued_at(srec: dict, qstate, now: datetime) -> datetime:
    """When the step's directive entered the queue: the engine's own record
    first, then the directive's first `-> Queued` log entry, else now."""
    when = _parse_dt(srec.get("queued_at"))
    if when is not None:
        return when
    for entry in getattr(qstate, "log", ()) or ():
        if "→ Queued" in entry:
            parsed = _log_time(entry)
            if parsed is not None:
                return parsed
    return now


def _is_circuit(rstate: dict, step_id: str) -> bool:
    rec = rstate.get("steps", {}).get(step_id)
    return bool(isinstance(rec, dict) and rec.get("circuit"))


def _creatable(step) -> bool:
    """The 3a.3 hard gate: only S/M steps with an acceptance check may become a
    directive. L and unsized/unverifiable steps are never dispatched."""
    return step.size in ("S", "M") and bool(step.accept)


def _why_not_creatable(step) -> str:
    reasons = []
    if step.size not in ("S", "M"):
        reasons.append(f"size {step.size or 'unset'}")
    if not step.accept:
        reasons.append("no acceptance check")
    return " / ".join(reasons)


# --------------------------------------------------------------------------- the pass


def _focus_family(settings, board_obj, now: datetime) -> frozenset:
    """Repo folder names (lowercased) in a `hyper`-focused family; empty at
    every other level. Fail-soft like the rest of this module: a missing
    `focus_state` (the sibling directive unmerged), an unreadable board or any
    other error means every repo keeps `check_hours`."""
    try:
        from agentflow_loop import focus_state
        if focus_state.current(settings, now) != "hyper":
            return frozenset()
        repos = focus_state.family_repos(
            board_obj, getattr(settings, "board_focus_local", ()) or ())
        return frozenset(str(r).lower() for r in repos)
    except Exception as exc:
        _log(settings, f"focus family unreadable: {exc}")
        return frozenset()


def _check_hours(repo: str, ctx) -> float:
    """The cadence this repo's milestone exits are checked on: the fast
    `focus_check_hours` only for an in-family repo under a `hyper` focus;
    `check_hours` for everything else (hyper-focus spec §2.4 - hyper changes
    *when* a check runs, never what it checks)."""
    if repo.lower() in (getattr(ctx, "focus_family", None) or frozenset()):
        return ctx.cfg["focus_check_hours"]
    return ctx.cfg["check_hours"]


def _drop_focus(repo: str, ctx) -> None:
    """The focused project's last milestone just closed: drop the level back to
    `soft` via focus_state.drop_to_soft (spec §3 - the roadmap is finished, the
    hold has nothing left to protect). Fail-soft - a missing focus_state module
    or any other error is one log line, never a broken exit-check pass."""
    try:
        from agentflow_loop import focus_state
        if focus_state.current(ctx.settings, ctx.now) not in focus_state.LEVELS:
            return
        board = getattr(ctx, "board", None)
        if board is None or not board.focus:
            return
        if repo.lower() not in {str(r).lower()
                                for r in board.project(board.focus).folders()}:
            return
        dropped = focus_state.drop_to_soft(ctx.settings, ctx.now)
        if dropped:
            _log(ctx.settings, f"focus: {board.focus}'s roadmap closed; "
                               f"level {dropped.get('level')} -> soft")
    except Exception as exc:
        _log(ctx.settings, f"focus drop_to_soft failed: {exc}")


def _full_hook(repo: str, ctx):
    """The `full` seam for `_holds`: a whole-suite `test:` entry is answered by
    the newest full-suite Evidence record, never run inline (roadmap_exit)."""
    state_dir = ctx.settings.state_dir
    max_age = ctx.cfg["full_suite_max_age_hours"]
    return lambda _cmd: roadmap_exit.full_suite_verdict(
        state_dir, repo, ctx.now, max_age_hours=max_age)


def _exit_check(unit: _Unit, rm, rstate: dict, ctx, notes: list) -> None:
    """The active milestone's exits, at most every check_every_hours per repo
    (focus_check_hours for a hyper-focused family repo). A child checks against
    its own root on the parent's cadence.
    All hold and every step is complete (done, or its row Done/Superseded)
    -> done, next pending -> active, one notification. A whole-suite `test:`
    entry reads the newest full-suite record instead of running (roadmap_exit);
    a missing or stale record is "waiting on nightly full suite", not a failure."""
    last = _parse_dt(rstate.get("checked_at"))
    if last is not None and ctx.now - last < timedelta(hours=_check_hours(unit.repo, ctx)):
        return
    rstate["checked_at"] = ctx.now.isoformat(timespec="seconds")
    active = next((m for m in rm.milestones if m.status == "active"), None)
    if active is None:
        return
    full = _full_hook(unit.repo, ctx)
    read_row = getattr(ctx.seams, "directive_state", None) or directive_state
    a = roadmap_exit.assess_milestone(
        active, unit.root,
        holds=lambda entry: _holds(unit.check, entry, ctx.seams, full,
                                   getattr(ctx, "create", True)),
        read_row=read_row)
    if a.verdict is not True:
        reason = "not met" if a.verdict is False else "unmeasured"
        ctx.out["skipped"].append(
            f"{unit.key}: milestone {active.id} exit {reason} ({'; '.join(a.blockers)})")
        return
    if not _move(unit, roadmap.set_milestone, active.id, "done"):
        ctx.out["skipped"].append(f"{unit.key}: could not mark milestone {active.id} done")
        return
    notes.append(f"milestone {active.id} done")
    idx = rm.milestones.index(active)
    nxt = next((m for m in rm.milestones[idx + 1:] if m.status == "pending"), None)
    if nxt is not None:
        _move(unit, roadmap.set_milestone, nxt.id, "active")
        notes.append(f"milestone {nxt.id} active")
    elif unit.child is None:
        _drop_focus(unit.repo, ctx)        # a child's roadmap ending keeps the focus
    msg = (f"{unit.key}: milestone {active.id} done - {active.title}; "
           f"next: {nxt.title if nxt else 'none'}")
    ctx.out["advanced"].append(msg)
    try:
        messages.deliver(ctx.seams.notify, Message(
            sender=messages.sender_of(ctx.settings), category="fyi",
            what=f"{unit.key}: milestone {active.id} done - {active.title}",
            affects=f"next: {nxt.title if nxt else 'none'}"))
    except Exception:
        pass


def _finish_done(unit: _Unit, s, srec: dict, ctx, notes: list) -> None:
    """A merged directive is proof of nothing on its own: the step is `done`
    only when its own `accept` entries pass here, run by the engine (3a.2)."""
    if not s.accept:
        _move_step(unit, s.id, "pending", directive="")
        srec["note"] = "directive Done but the step has no accept entries to prove it"
        notes.append(f"step {s.id} pending (no accept)")
        _outcome(ctx.settings, unit.key, s, srec, "failed-accept", ctx.now)
        return
    verdict, why = _all_hold(unit.check, s.accept, ctx.seams, _full_hook(unit.repo, ctx),
                             getattr(ctx, "create", True))
    if verdict is True:
        if _move_step(unit, s.id, "done"):
            notes.append(f"step {s.id} done")
            _outcome(ctx.settings, unit.key, s, srec, "merged", ctx.now)
        return
    if verdict is None:
        ctx.out["skipped"].append(f"{unit.key}: step {s.id} accept unmeasured ({why})")
        return
    _move_step(unit, s.id, "pending", directive="")
    srec["note"] = f"accept failed: {why}"
    notes.append(f"step {s.id} pending (accept failed)")
    _outcome(ctx.settings, unit.key, s, srec, "failed-accept", ctx.now)


def _circuit_worthy(qstate, srec: dict, now: datetime) -> bool:
    """Queued over 3 days, or blocked twice. A directive in Review is Robert's
    merge decision in flight - its age is his queue latency, not agent failure."""
    status = getattr(qstate, "status", "") or ""
    if status in ("Done", "Superseded", "Review"):
        return False
    blocks = sum(1 for e in getattr(qstate, "log", ()) or () if "→ Blocked" in e)
    if blocks >= CIRCUIT_MAX_BLOCKS:
        return True
    queued_at = _parse_dt(srec.get("queued_at"))
    return queued_at is not None and now - queued_at > timedelta(days=CIRCUIT_QUEUED_DAYS)


def _circuit_break(unit: _Unit, s, srec: dict, ctx, notes: list) -> None:
    _move_step(unit, s.id, "pending", directive="")
    srec["circuit"] = True
    srec["note"] = "circuit-broken: blocked twice or queued over 3 days"
    notes.append(f"step {s.id} circuit-broken")
    ctx.out["waiting"].append(
        f"{unit.key}: step {s.id} ({s.title or s.id}) circuit-broken - pending, not redispatched")
    _outcome(ctx.settings, unit.key, s, srec, "circuit-broken", ctx.now)


def _sync(unit: _Unit, rm, rstate: dict, ctx, notes: list) -> None:
    """Sync queued steps with the queue: Done -> done (via accept), Superseded
    -> pending cleared, blocked-twice or 3-day-old -> circuit-broken."""
    queued = [(m, s) for m in rm.milestones for s in m.steps if s.status == "queued"]
    for m, s in queued:
        srec = rstate["steps"].setdefault(s.id, {})
        srec.setdefault("milestone", m.id)
        qs = ctx.seams.directive_state(unit.root, s.directive) if s.directive else None
        if qs is None:
            ctx.out["skipped"].append(
                f"{unit.key}: step {s.id} directive {s.directive or '?'} unreadable")
            continue
        if getattr(qs, "assigned_to", None):
            srec["agent"] = qs.assigned_to
        srec["queued_at"] = _queued_at(srec, qs, ctx.now).isoformat(timespec="minutes")
        if qs.status == "Done":
            _finish_done(unit, s, srec, ctx, notes)
        elif qs.status == "Superseded":
            _move_step(unit, s.id, "pending", directive="")
            srec["note"] = "directive superseded"
            notes.append(f"step {s.id} pending (superseded)")
            _outcome(ctx.settings, unit.key, s, srec, "blocked", ctx.now)
        elif _circuit_worthy(qs, srec, ctx.now):
            _circuit_break(unit, s, srec, ctx, notes)


def _block_check(unit: _Unit, rm, rstate: dict, ctx, notes: list) -> None:
    """A milestone with two circuit-broken steps is blocked and reported (3a.5)."""
    active = next((m for m in rm.milestones if m.status == "active"), None)
    if active is None:
        return
    broken = [sid for sid, rec in rstate["steps"].items()
              if isinstance(rec, dict) and rec.get("circuit") and rec.get("milestone") == active.id]
    if len(broken) < CIRCUIT_MAX_BLOCKS:
        return
    if not _move(unit, roadmap.set_milestone, active.id, "blocked"):
        return
    notes.append(f"milestone {active.id} blocked")
    msg = f"{unit.key}: milestone {active.id} blocked after {len(broken)} circuit-broken steps"
    ctx.out["waiting"].append(msg)
    try:
        messages.deliver(ctx.seams.notify, Message(
            sender=messages.sender_of(ctx.settings), category="alert",
            what=msg,
            reply="its steps stopped auto-dispatching - edit the roadmap to restart"))
    except Exception:
        pass


def _check_lines(entries) -> str:
    lines = []
    for entry in entries:
        key, value = next(iter(entry.items()))
        if key == "test":
            lines.append(f"- `test`: `{value}` - must exit 0 and show 0 failed, "
                         "0 skipped (run in the repo root)")
        elif key == "file":
            lines.append(f"- `file`: `{value}` must exist")
        elif key == "grep":
            value = value if isinstance(value, dict) else {}
            lines.append(f"- `grep`: `{value.get('pattern')}` must be found in "
                         f"`{value.get('path')}`")
    return "\n".join(lines)


def _step_directive(unit: _Unit, active, step) -> str:
    """The fixed template: title, the step's detail, the milestone's exit checks
    as verification, and the standard rules block from directive_text."""
    fix_note = ""
    if step.kind == "fix":
        # 3a.4: fixes have the lowest agent success rates - the branch goes
        # through the queue's normal Claude review before it can merge.
        fix_note = ("\n> This is a `fix` step: before the branch can merge, the "
                    "queue's normal Claude review must pass on it.\n")
    accept = ""
    if step.accept:
        accept = ("\n\nThis step's own acceptance checks - the engine runs these "
                  "to mark the step done:\n\n" + _check_lines(step.accept))
    return f"""# {unit.key}: {step.title or step.id}

## 1. Why this exists

This directive was created by AgentFlow's propulsion engine, not written by hand.
`{unit.key}` has an approved `{_roadmap_rel(unit)}`; this is step {step.id} of milestone
{active.id}, "{active.title}". Verify the step against the roadmap before doing it.
{fix_note}
## 2. The work

{step.detail or step.title}

## 3. Verification

The milestone's exit checks (the engine evaluates them in the repo root; all
must hold for the milestone to be done):

{_check_lines(active.exit) or "- (none declared)"}
{accept}

{directive_text.RULES}

## 4. Completion criteria

- [ ] The work in §2 is done and the checks in §3 pass.
- [ ] Nothing outside this step's scope was modified.
- [ ] If a command is refused or the step was mis-specified, stop and report it.
"""


def _replan_directive(unit: _Unit, rm, today: str, reason: str) -> str:
    path = _roadmap_rel(unit)
    return f"""# {unit.key}: re-plan the roadmap

## 1. Why this exists

AgentFlow's propulsion engine found this unit's `{path}` {reason}.
Re-draft it:

- keep every `done` milestone's id, title and `status: done` exactly as they are;
- set `status: draft` and `reviewed: "{today}"` - Robert approves the re-drafted
  roadmap again before the swarm propels it;
- apply `stop_if` ("{rm.stop_if or '-'}") and `revive_if` ("{rm.revive_if or '-'}");
- refresh the active milestone's steps: every step gets `size`, `value`, honest
  `needs`, and at least one `accept` entry; `L` steps are split into S/M steps;
- keep the rest of the file's prose - add or replace only the `yaml roadmap`
  block and the "why" paragraph.

{directive_text.RULES}

## 4. Completion criteria

- [ ] `{path}` re-drafted: `status: draft`, `reviewed` = {today}.
- [ ] Done milestones are unchanged.
- [ ] Report what changed and why.
"""


def _next_filename(unit: _Unit, base: str, ctx) -> str | None:
    """The file a step's directive should live in. A terminal directive of the
    same name is history - retry as -r2, -r3...; an open one means the step is
    already covered and nothing new is written."""
    folder = unit.root / "docs" / "directives"
    if not (folder / base).exists():
        return base
    state = ctx.seams.directive_state(unit.root, base)
    if state is not None and getattr(state, "status", None) not in ("Done", "Superseded"):
        return None
    stem = base[: -len("_Directive.md")]
    for n in range(2, 10):
        name = f"{stem}-r{n}_Directive.md"
        if not (folder / name).exists():
            return name
    return None


def _create(unit: _Unit, active, step, rstate: dict, ctx, family: dict) -> None:
    stem = f"Roadmap_{_slug(active.id)}_{_slug(step.id)}"
    if unit.child:
        stem = f"Roadmap_{_slug(unit.child)}_{_slug(active.id)}_{_slug(step.id)}"
    base = f"{stem}_Directive.md"
    filename = _next_filename(unit, base, ctx)
    if filename is None:
        family["open"] += 1                     # an open directive covers this step
        ctx.out["skipped"].append(
            f"{unit.key}: step {step.id} already has an open directive")
        return
    auto = unit.auto_ok and step.kind in ctx.cfg["auto_kinds"]
    stamp = ctx.now.strftime("%Y-%m-%d %H:%M")
    # The Policy row is written only on directives the policy actor may approve:
    # a feature/design step carrying it could be auto-approved later (R3).
    block = _queue_block("devin",
                         f"{stamp} · {ACTOR} · none → Queued — roadmap step "
                         f"{step.id} of milestone {active.id} ({step.kind})"
                         + (f" in {unit.key}" if unit.child else ""),
                         POLICY_KIND if auto else None)
    path = unit.root / "docs" / "directives" / filename
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(_step_directive(unit, active, step) + "\n" + block + "\n",
                    encoding="utf-8")
    if not _move_step(unit, step.id, "queued", directive=filename):
        ctx.out["skipped"].append(f"{unit.key}: could not mark step {step.id} queued")
        return
    _commit(unit.root, f"roadmap: {unit.key} step {step.id} queued -> {filename}",
            [_roadmap_rel(unit), f"docs/directives/{filename}"], ctx.seams)
    srec = rstate["steps"].setdefault(step.id, {})
    srec.update({"milestone": active.id, "agent": "devin",
                 "queued_at": ctx.now.isoformat(timespec="minutes")})
    rstate["created"] = int(rstate.get("created", 0)) + 1
    ctx.created += 1
    family["open"] += 1
    ctx.out["created"].append(f"{unit.key}/{filename}")
    if not auto:
        ctx.out["waiting"].append(
            f"{unit.key}: {step.title or step.id} ({step.kind}) waits for your approval")
        return
    # The file lives in the repo's docs/directives - the queue addresses it by
    # the repo folder, the `Repo/child-id` address lives in the filename and
    # the step's own record.
    result = ctx.seams.approve(unit.repo, filename)
    if isinstance(result, dict) and "error" in result:
        ctx.out["waiting"].append(
            f"{unit.key}: {step.title or step.id} ({step.kind}) waits for your approval "
            f"- policy approve failed: {result['error']}")


def _replan_stem(unit: _Unit) -> str:
    return (f"Roadmap_Replan_{_slug(unit.child)}_" if unit.child
            else "Roadmap_Replan_")


def _replan(unit: _Unit, rm, reason: str, rstate: dict, ctx) -> None:
    """One `Roadmap_Replan_<date>_Directive.md`: kind docs, Queued, never
    auto-approved. Robert re-approves the re-drafted roadmap himself."""
    folder = unit.root / "docs" / "directives"
    filename = f"{_replan_stem(unit)}{ctx.today}_Directive.md"
    if (folder / filename).exists():
        return
    if folder.is_dir():
        # The stem-plus-date is this unit's replan file: a sibling child's
        # `Roadmap_Replan_<child>_...` never blocks the repo's own and the
        # repo's never blocks a child's.
        mine = re.compile(rf"^{re.escape(_replan_stem(unit))}"
                          r"\d{4}-\d{2}-\d{2}_Directive\.md$")
        for path in folder.glob("Roadmap_Replan_*_Directive.md"):
            if not mine.match(path.name):
                continue
            state = ctx.seams.directive_state(unit.root, path.name)
            if state is not None and getattr(state, "status", None) not in ("Done", "Superseded"):
                ctx.out["skipped"].append(f"{unit.key}: re-plan {path.name} is still open")
                return
    if ctx.created >= ctx.cfg["max_new"]:
        ctx.out["skipped"].append(f"{unit.key}: daily cap reached")
        return
    stamp = ctx.now.strftime("%Y-%m-%d %H:%M")
    block = _queue_block("devin",
                         f"{stamp} · {ACTOR} · none → Queued — roadmap {reason}",
                         None)                       # no Policy row: never auto-approved
    folder.mkdir(parents=True, exist_ok=True)
    (folder / filename).write_text(
        _replan_directive(unit, rm, ctx.today, reason) + "\n" + block + "\n",
        encoding="utf-8")
    _commit(unit.root, f"roadmap: {unit.key} re-plan -> {filename}",
            [f"docs/directives/{filename}"], ctx.seams)
    rstate["created"] = int(rstate.get("created", 0)) + 1
    ctx.created += 1
    ctx.out["created"].append(f"{unit.key}/{filename}")
    ctx.out["waiting"].append(f"{unit.key}: roadmap re-plan waits for your approval")


def _next_step(unit: _Unit, rm, rstate: dict, ctx, family: dict) -> None:
    """If the active milestone has no queued step, pick the best ready one
    (needs satisfied, highest value) and make it a directive - or a re-plan
    directive when the roadmap is stale or nothing is dispatchable."""
    if rm.milestones and all(m.status == "done" for m in rm.milestones):
        if not roadmap.stale(rm, ctx.now):
            return                                        # complete and fresh
        _replan(unit, rm, "is complete - draft the next milestones", rstate, ctx)
        return
    active = next((m for m in rm.milestones if m.status == "active"), None)
    if active is None:
        _replan(unit, rm, "has no active milestone", rstate, ctx)
        return
    if any(s.status == "queued" for s in active.steps):
        return                                            # one open step per unit
    ready = [s for s in roadmap.next_steps(rm) if not _is_circuit(rstate, s.id)]
    creatable = [s for s in ready if _creatable(s)]
    for s in ready:
        if not _creatable(s):
            ctx.out["waiting"].append(
                f"{unit.key}: {s.title or s.id} needs splitting ({_why_not_creatable(s)})")
    if roadmap.stale(rm, ctx.now) or not creatable:
        reason = ("is stale - `reviewed` passed `replan_after_days`"
                  if roadmap.stale(rm, ctx.now)
                  else "has an active milestone with no dispatchable step")
        _replan(unit, rm, reason, rstate, ctx)
        return
    if not ctx.dispatch_ok:
        ctx.out["skipped"].append(f"{unit.key}: dispatch paused by the budget gates")
        return
    if ctx.created >= ctx.cfg["max_new"]:
        ctx.out["skipped"].append(f"{unit.key}: daily cap reached")
        return
    if family["open"] >= ctx.cfg["max_open_per_repo"]:
        ctx.out["skipped"].append(
            f"{unit.key}: repo ceiling of {ctx.cfg['max_open_per_repo']} "
            "open step(s) reached")
        return
    _create(unit, active, creatable[0], rstate, ctx, family)


def _unit_pass(unit: _Unit, ctx, family: dict) -> None:
    """exit check -> queue sync -> block check -> next step, for one unit.
    ctx.create False stops after the block check (no create, replan or approval)."""
    create = getattr(ctx, "create", True)
    rm = _unit_roadmap(unit)
    if rm is None:
        ctx.out["skipped"].append(f"{unit.key}: no roadmap")
        return
    if rm.errors:
        ctx.out["skipped"].append(f"{unit.key}: roadmap has errors")
        return
    if rm.status != "approved":
        ctx.out["skipped"].append(f"{unit.key}: roadmap is {rm.status or 'unapproved'}")
        return
    rstate = ctx.state["repos"].setdefault(unit.key, {})
    if rstate.get("day") != ctx.today:
        rstate["day"] = ctx.today
        rstate["created"] = 0
    rstate.setdefault("steps", {})

    notes: list[str] = []                                 # ROADMAP.md mutations, for the commit
    _exit_check(unit, rm, rstate, ctx, notes)
    _sync(unit, rm, rstate, ctx, notes)
    _block_check(unit, rm, rstate, ctx, notes)
    if notes:
        _commit(unit.root, "roadmap: " + "; ".join(notes)[:200],
                [_roadmap_rel(unit)], ctx.seams)
    if not create:
        return                                            # the sync half only (Flow_Tail_Guarantee)
    rm = _unit_roadmap(unit)                              # fresh view after the writes
    if rm is None or rm.errors:
        return
    family["open"] += sum(1 for m in rm.milestones for s in m.steps
                          if s.status == "queued")
    _next_step(unit, rm, rstate, ctx, family)


def _repo_pass(repo: str, ctx) -> None:
    """One repo's pass: the repo unit itself, then every declared child whose
    effective direction leaves it room. `family["open"]` is the family's open
    roadmap steps this pass - pre-existing queued steps plus new directives -
    and `max_open_per_repo` caps it across repo and children alike."""
    root = Path(ctx.settings.workspace) / repo
    if not root.is_dir():
        ctx.out["skipped"].append(f"{repo}: no checkout")
        return
    family = {"open": 0}
    units = [_Unit(key=repo, repo=repo, root=root, check=root, docs=root / "docs")]
    for child in _children(root):
        key = f"{repo}/{child.id}"
        hours, stakes = _unit_caps(root, child.id)
        if hours == "0":
            ctx.out["skipped"].append(f"{key}: direction allows 0 h/week")
            continue
        units.append(_Unit(key=key, repo=repo, root=root,
                           check=root / child.path,
                           docs=root / (child.docs_path or child.path),
                           child=child.id, auto_ok=stakes != "high"))
    for unit in units:
        try:
            _unit_pass(unit, ctx, family)
        except Exception as exc:
            _log(ctx.settings, f"propel {unit.key} failed: {exc}")
            ctx.out["skipped"].append(f"{unit.key}: {exc}")


def _notify_waiting(ctx) -> None:
    """Each "waits on Robert" line is notified once ever - the item stays true
    until he acts, so repeating it every pass would be spam."""
    sent = set(ctx.state.get("waiting_sent") or [])
    fresh = [w for w in ctx.out["waiting"] if w not in sent]
    if not fresh:
        return
    try:
        result = messages.deliver(ctx.seams.notify, Message(
            sender=messages.sender_of(ctx.settings), category="action",
            what=f"{len(fresh)} item(s) waiting on you",
            affects="\n".join(fresh),
            reply="approve the queued directive, or fix what the line names"))
    except Exception:
        return
    if result == "sent":
        ctx.state["waiting_sent"] = sorted(sent | set(fresh))


def run(settings, now: datetime, seams, *, create: bool = True) -> dict:
    """One propulsion pass over the board's eligible projects. create=False runs
    only the sync half (exit evidence, queue sync, block check): it never
    creates, re-plans, picks a next step, approves or dispatches, and it never
    runs a `test:` entry (those wait for the full pass). It is NOT read-only:
    it still moves roadmap/step status, writes propel state, commits ROADMAP.md
    and notifies, exactly as the tick's pass does.

    Returns {"advanced", "created", "waiting", "skipped"}; every outside effect
    goes through `seams` (board, git, run, directive_state, approve, notify,
    dispatch_ok, protected)."""
    out = {"advanced": [], "created": [], "waiting": [], "skipped": []}
    cfg = _cfg(settings)
    if not cfg["enabled"]:
        out["skipped"].append("propel disabled")
        return out
    try:
        board_obj = seams.board()
    except Exception as exc:
        out["skipped"].append(f"board unreadable: {exc}")
        return out
    protected = (frozenset(getattr(settings, "protected", ()) or ())
                 | frozenset(getattr(seams, "protected", ()) or ()))
    state = _load(Path(settings.state_dir) / STATE_FILE)
    today = now.strftime("%Y-%m-%d")
    created = created_today(state, today)
    ctx = SimpleNamespace(settings=settings, seams=seams, cfg=cfg, out=out, state=state,
                          now=now, today=today, created=created,
                          create=create,
                          dispatch_ok=bool(getattr(seams, "dispatch_ok", True)),
                          board=board_obj,
                          focus_family=_focus_family(settings, board_obj, now))

    for repo in _repos(board_obj, cfg["tiers"], cfg["priority"], protected):
        if create and ctx.created >= cfg["max_new"]:
            out["skipped"].append(f"daily cap reached ({cfg['max_new']} new directives)")
            break
        try:
            _repo_pass(repo, ctx)
        except Exception as exc:
            _log(settings, f"propel {repo} failed: {exc}")
            out["skipped"].append(f"{repo}: {exc}")

    _notify_waiting(ctx)
    _save(Path(settings.state_dir) / STATE_FILE, state)
    return out


def status(settings, root: Path, repo: str, now: datetime) -> tuple[list, str]:
    """The read-only roadmap status behind `agentflow propel --status`:
    (assessments, active milestone id) for `root`'s docs/ROADMAP.md. Reads the
    roadmap, the directive files' queue blocks and the Evidence records; runs
    nothing and writes nothing - a scoped `test:` entry is reported unmeasured,
    never executed."""
    rm = roadmap.load(root)
    if rm is None:
        return [], ""
    cfg = _cfg(settings)
    ctx = SimpleNamespace(settings=settings, cfg=cfg, now=now)
    full = _full_hook(repo, ctx)

    def holds(entry):
        key, value = next(iter(entry.items()))
        if key == "test":
            if roadmap_exit.is_full_suite_cmd(value):
                return full(str(value))
            return None, "scoped test not run by status"
        return _holds(root, entry, None)

    active = next((m.id for m in rm.milestones if m.status == "active"), "")
    return [roadmap_exit.assess_milestone(m, root, holds=holds, read_row=directive_state)
            for m in rm.milestones], active


def default_seams(settings, deps, notify_fn, *, dispatch_ok: bool = True) -> SimpleNamespace:
    """The real seams for a tick: the install's board, quality's git/shell pair
    (hidden windows, the 15-minute timeout callers pass), the queue's policy
    approval, and the notifier. `dispatch_ok` is the tick's devin budget gate -
    creation waits when it is closed, checks and syncs still run."""
    from agentflow_board.model import Board
    q = quality.default_seams()
    protected = frozenset()
    try:
        from directive_queue_mcp import config as queue_config
        protected = frozenset(queue_config.PROTECTED_REPOS)
    except Exception:
        pass
    approve = getattr(deps, "approve", None) or (lambda repo, file: {"error": "queue unavailable"})
    return SimpleNamespace(
        board=lambda: Board.load(settings.board_file),
        git=q.git, run=q.run, directive_state=directive_state,
        approve=approve, notify=notify_fn or (lambda text: "sent"),
        dispatch_ok=dispatch_ok, protected=protected)
