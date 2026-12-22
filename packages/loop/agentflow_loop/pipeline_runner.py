"""The pipeline runner: a `kind: pipeline` manifest driven through child directives.

docs/directives/Pipeline_Runner_Directive.md (agent-types spec, phase 2; Robert approved
2026-09-24). A directive whose queue block carries `| Pipeline | <name> |` is a parent; while it
is **In progress**, each beat advances its pipeline by at most one step:

  agent step    a child directive, spawned through the `## Sub-tasks` checklist and
                subtasks.materialize - so the queue's own caps (max_depth, max_children), the
                `subtask:<kind>` policy stamp, the budget hold and Robert's approval all apply.
                The child carries `Agent type` (and `Persona`) and is created Queued. The step
                is done when the child is Done, or in Review with its branch when the next
                step takes `branch_pushed`.
  command step  an agent type on the deterministic lane (the checker: `agentflow verify
                {branch}`) runs here, on the branch the nearest agent step before it handed
                back. A failure with `on_fail: back:<id>` goes back to that step - a new child,
                never a re-opened one - at most the target type's `loop.retries` times, then
                the parent goes Blocked with the last failure.
  human step    (and `gate: human`) waits: the parent is listed as waiting on a person until
                `agentflow pipeline done <parent> <step>` records it.

The run log is the parent's own status log (store.append_log): one `pipeline <step>: <event>`
line per event - spawned, done, failed, retry, waiting, held, complete. Replaying those lines is
the whole state; there is no new store. It never approves, merges or grants anything.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace

from agentflow_loop import procs, repo_env

ACTOR = "pipeline-runner"
# `pipeline <step>: <event>[ <arg>][ - <detail>]` - an arg never starts with the dash.
_EVENT_RE = re.compile(r"pipeline ([a-z0-9][a-z0-9._-]*): (\w+)(?: (?![-—] )(\S+))?(?: [-—] (.*))?$")


@dataclass
class Run:
    """A parent's pipeline state, replayed from its status log."""
    state: dict = field(default_factory=dict)      # step id -> (event, arg, detail)
    child: dict = field(default_factory=dict)      # step id -> child file of the current round
    retries: dict = field(default_factory=dict)    # step id -> times it was sent back to
    approved: set = field(default_factory=set)     # steps a person let through (gate: human)
    complete: bool = False


def replay(log, steps) -> Run:
    ids = [s.id for s in steps]
    run = Run()
    for line in log:
        if "Blocked → " in str(line):
            # Robert took the parent out of Blocked: a failed or held step runs again.
            for sid in [k for k, v in run.state.items() if v[0] in ("failed", "held")]:
                run.state.pop(sid)
            continue
        m = _EVENT_RE.search(str(line))
        if not m:
            continue
        step, event, arg, detail = m.group(1), m.group(2), m.group(3) or "", m.group(4) or ""
        if step == "run" and event == "complete":
            run.complete = True
            continue
        if step not in ids:
            continue
        if event == "retry":
            i = ids.index(step)
            for later in ids[i:]:
                run.state.pop(later, None)
                run.child.pop(later, None)
            run.retries[step] = run.retries.get(step, 0) + 1
            run.complete = False
            continue
        if event == "approved":
            run.approved.add(step)
            continue
        run.state[step] = (event, arg, detail)
        if event == "spawned":
            run.child[step] = arg
    return run


def _kind(step_id: str) -> str:
    """The checklist kind for a step: the policy row's charset (`subtask:<kind>`)."""
    k = re.sub(r"[^a-z0-9-]+", "-", step_id.lower()).strip("-")
    return (k if k[:1].isalpha() else f"s-{k}")[:39] or "step"


def _assignee(spec, parent_state) -> str | None:
    from directive_queue_mcp import queue_block as qb
    for who in getattr(spec, "runs_on", None) or []:
        if who in qb.ASSIGNEES:
            return who
    return parent_state.assigned_to


def _title(pipe: str, step, round_: int) -> str:
    return f"{pipe} pipeline: {step.id}" + (f" (round {round_ + 1})" if round_ else "")


def _body(pipe: str, step, parent: str, handed: str) -> str:
    takes = f"\n\nIt takes `{step.takes}` from the step before it: {handed}." if step.takes else ""
    note = f"\n\n{step.note}" if step.note else ""
    return f"""## 1. Why this exists

The `{step.id}` step of the `{pipe}` pipeline that `{parent}` runs (docs/directives/
Pipeline_Runner_Directive.md). The parent's scope owns this work; this child is its
`{step.id}` step as a `{step.type}`{f" acting as {step.persona}" if step.persona else ""}.{takes}{note}

## 2. Rules

- child of {parent}: do this step only; never widen it.

## 3. Completion criteria

- [ ] This step's output contract is met and verified by the repo's own checks.
"""


def _add_checklist_line(path: Path, line: str) -> None:
    """Append one unchecked line to the parent's `## Sub-tasks` section (created before the
    queue block when absent). A plain body edit, committed by the log write that follows."""
    from directive_queue_mcp import queue_block as qb
    text = path.read_text(encoding="utf-8")
    lines = text.splitlines(keepends=True)
    head = next((i for i, x in enumerate(lines) if re.match(r"^##\s+sub-?tasks\s*$", x.strip(), re.I)), None)
    if head is None:
        # Anchored (qb.block_pattern), not a plain substring search: `text.find(qb.START)`
        # matched a prose mention of the marker (e.g. quoted in backticks) exactly like the
        # 2026-09-27 queue_block/order_file bug, and inserted the new section at that prose
        # position instead of ahead of the real block.
        match = qb.block_pattern(qb.START, qb.END).search(text)
        section = f"## Sub-tasks\n\n{line}\n\n"
        text = text[:match.start()] + section + text[match.start():] if match \
            else text.rstrip("\n") + "\n\n" + section
        path.write_text(text, encoding="utf-8")
        return
    end = next((i for i in range(head + 1, len(lines)) if re.match(r"^#{1,2}(\s|$)", lines[i])),
               len(lines))
    while end > head + 1 and not lines[end - 1].strip():
        end -= 1
    lines.insert(end, line + "\n")
    path.write_text("".join(lines), encoding="utf-8")


# ---- the queue and the catalog, behind one seam object ---------------------------------------

def default_seams(repo_root: Path | None = None) -> SimpleNamespace:
    from agentflow_agents import catalog as catalog_mod
    from agentflow_loop.config import REPO_ROOT
    from directive_queue_mcp import config as qconfig
    from directive_queue_mcp import scanner, service, store, subtasks

    def parents():
        out = []
        for repo in scanner.discover_repos(qconfig.WORKSPACE_ROOT):
            if repo.name in qconfig.PROTECTED_REPOS:
                continue                          # never read, never written
            for path in scanner.discover_directive_files(repo):
                try:
                    st = store.read_state(path)
                except OSError:
                    continue
                if st.pipeline:
                    out.append((repo, path, st))
        return out

    def run(cmd: str, cwd: Path) -> tuple[int | str, str]:
        # Kills the whole process tree on a timeout (procs.run_killing_tree), not just
        # the shell - a hung checker used to be indistinguishable from a slow one and
        # could hold the tick lock the same way precheck's did (2026-09-26).
        try:
            # clean_env: a command step runs the repo's own tooling - never
            # the caller's venv (verify's _run does the same for its suite).
            code, out = procs.run_killing_tree(cmd, cwd=cwd, timeout=60 * 60,
                                               env=repo_env.clean_env(cwd))
        except OSError as exc:
            return 1, f"could not run {cmd!r}: {exc}"
        lines = [x for x in out.splitlines() if x.strip()]
        return code, (lines[-1].strip() if lines else (out.strip() or f"exit {code}"))

    return SimpleNamespace(
        catalog=lambda: catalog_mod.scan(catalog_mod.default_roots(None, repo_root or REPO_ROOT, None)),
        parents=parents,
        read_state=store.read_state,
        find=lambda repo, name: next((p for p in scanner.discover_directive_files(repo)
                                      if scanner.queue_name(p) == name), None),
        log=lambda path, repo, note: store.append_log(path, repo, note, ACTOR),
        spawn=lambda repo, parent, item, **kw: subtasks.materialize(repo, parent, item,
                                                                    actor=ACTOR, **kw),
        parse_items=subtasks.parse,
        block=lambda repo, name, reason: service.set_status(
            repo, name, "Blocked", "In progress", note=reason, actor=ACTOR),
        run=run)


# ---- one beat --------------------------------------------------------------------------------

def beat(seams=None) -> list[str]:
    """Advance every In-progress pipeline parent by at most one step; one line per action."""
    seams = seams or default_seams()
    from agentflow_agents import pipelines as pipes_mod
    from directive_queue_mcp import scanner
    cat = seams.catalog()
    known = {p.name: p for p in pipes_mod.pipelines(cat)}
    out = []
    for repo, path, st in seams.parents():
        if st.status != "In progress":
            continue
        qname = scanner.queue_name(path)
        pipe = known.get(st.pipeline)
        where = f"{repo.name}/{qname}"
        if pipe is None:
            reason = f"pipeline {st.pipeline!r} is not in the catalog"
            seams.block(repo.name, qname, reason)
            out.append(f"{where}: blocked - {reason}")
            continue
        errors = [p for p in pipes_mod.check(pipe, cat) if not p.warning]
        if errors:
            seams.block(repo.name, qname, f"pipeline check: {errors[0]}")
            out.append(f"{where}: blocked - pipeline check: {errors[0]}")
            continue
        line = advance(repo, path, st, pipe, cat, seams)
        if line:
            out.append(f"{where}: {line}")
    return out


def _handed(run: Run, steps, i: int) -> str:
    """What the nearest agent step before step i handed back (a branch, or a child file)."""
    for s in reversed(steps[:i]):
        ev = run.state.get(s.id)
        if ev and ev[0] == "done" and ev[1]:
            return ev[1]
    return ""


def advance(repo: Path, path: Path, st, pipe, cat, seams) -> str | None:
    steps = pipe.steps
    run = replay(st.log, steps)
    if run.complete:
        return None
    note = lambda text: seams.log(path, repo, text)        # noqa: E731
    for i, step in enumerate(steps):
        ev = run.state.get(step.id)
        if ev and ev[0] == "done":
            continue
        spec = cat.canonical("agent", step.type).spec if step.type else None
        # A person: a human step, or any step behind `gate: human`.
        if step.human or (step.gate == "human" and step.id not in run.approved):
            if ev is None:
                from directive_queue_mcp import scanner
                note(f"pipeline {step.id}: waiting - on a person: agentflow pipeline done "
                     f"{scanner.queue_name(path)} {step.id}")
                return f"{step.id} waits on a person"
            return None
        if spec is not None and spec.model == "deterministic":
            if ev and ev[0] == "failed":
                return None                             # handled when it failed
            branch = _handed(run, steps, i)
            cmd = spec.command.replace("{branch}", branch or "")
            if "{branch}" in spec.command and not branch:
                note(f"pipeline {step.id}: failed - no branch handed back to check")
                return _fail(repo, path, step, steps, run, spec, cat, seams, "no branch")
            code, line = seams.run(cmd, repo)
            if code == 0:
                note(f"pipeline {step.id}: done {branch or '-'} - {line}")
                return f"{step.id} passed: {line}"
            note(f"pipeline {step.id}: failed - {line}")
            return _fail(repo, path, step, steps, run, spec, cat, seams, line)
        return _agent_step(repo, path, st, step, i, steps, run, spec, pipe, seams, note)
    note("pipeline run: complete")
    return "complete"


def _fail(repo, path, step, steps, run, spec, cat, seams, line) -> str:
    target = step.on_fail[5:] if step.on_fail.startswith("back:") else ""
    if target:
        back = next(s for s in steps if s.id == target)
        tspec = cat.canonical("agent", back.type).spec if back.type else None
        limit = tspec.loop.retries if tspec is not None else 0
        if run.retries.get(target, 0) < limit:
            seams.log(path, repo, f"pipeline {target}: retry - {step.id} failed: {line}")
            return f"{step.id} failed; back to {target} ({run.retries.get(target, 0) + 1}/{limit})"
    reason = f"pipeline {step.id} failed: {line}"
    from directive_queue_mcp import scanner
    seams.block(repo.name, scanner.queue_name(path), reason)
    return f"blocked - {reason}"


def _agent_step(repo, path, st, step, i, steps, run, spec, pipe, seams, note) -> str | None:
    child = run.child.get(step.id)
    if not child:
        rounds = run.retries.get(step.id, 0)
        title = _title(pipe.name, step, rounds)
        find = lambda: next((it for it in seams.parse_items(                # noqa: E731
            path.read_text(encoding="utf-8")).items if not it.checked and it.title == title), None)
        item = find()
        if item is None:                         # a spawn that was held reuses its line
            _add_checklist_line(path, f"- [ ] {title} | {_kind(step.id)} | "
                                      f"{_assignee(spec, st) or '-'} | "
                                      f"the {step.id} step of the {pipe.name} pipeline")
            item = find()
        if item is None:
            return f"{step.id}: could not read back its checklist line"
        from directive_queue_mcp import scanner
        qname = scanner.queue_name(path)
        got = seams.spawn(repo.name, qname, item,
                          body=_body(pipe.name, step, qname, _handed(run, steps, i) or "-"),
                          agent_type=step.type, persona=step.persona)
        if "error" in got:
            ev = run.state.get(step.id)
            if not (ev and ev[0] == "held" and ev[2] == got["error"]):
                note(f"pipeline {step.id}: held - {got['error']}")
            return f"{step.id} held: {got['error']}"
        note(f"pipeline {step.id}: spawned {got['file']}")
        return f"{step.id}: spawned {got['file']} (Queued - approve it to start)"
    cpath = seams.find(repo, child)
    if cpath is None:
        return None
    cst = seams.read_state(cpath)
    nxt = steps[i + 1] if i + 1 < len(steps) else None
    handed_branch = nxt is not None and nxt.takes == "branch_pushed"
    if cst.status == "Done" or (cst.status == "Review" and handed_branch and cst.branch):
        note(f"pipeline {step.id}: done {cst.branch or child}")
        return f"{step.id} done ({cst.status}: {cst.branch or child})"
    ev = run.state.get(step.id)
    if cst.status in ("Blocked", "Superseded") and not (ev and ev[0] == "held"):
        note(f"pipeline {step.id}: held - {child} is {cst.status}")
        return f"{step.id} held: {child} is {cst.status}"
    return None


# ---- status and the human step ---------------------------------------------------------------

def status_lines(seams=None) -> list[str]:
    seams = seams or default_seams()
    from agentflow_agents import pipelines as pipes_mod
    known = {p.name: p for p in pipes_mod.pipelines(seams.catalog())}
    out = []
    for repo, path, st in seams.parents():
        pipe = known.get(st.pipeline)
        from directive_queue_mcp import scanner
        qname = scanner.queue_name(path)
        if pipe is None:
            out.append(f"{repo.name}/{qname} ({st.status}): pipeline {st.pipeline!r} unknown")
            continue
        run = replay(st.log, pipe.steps)
        marks = []
        for s in pipe.steps:
            ev = run.state.get(s.id)
            marks.append(f"{s.id}={ev[0] if ev else '-'}"
                         + (f"({run.child[s.id]})" if s.id in run.child and ev and ev[0] != "done" else ""))
        state = "complete" if run.complete else st.status
        out.append(f"{repo.name}/{qname} [{pipe.name}, {state}]: " + ", ".join(marks))
    return out or ["no directive runs a pipeline (a `| Pipeline | <name> |` queue row)"]


def waiting_step(log) -> str | None:
    """From the status log alone (no catalog - decisions reads this for every row): the step
    a pipeline parent is waiting on a person for, or None. A `waiting` line with no later
    `done`/`approved`/`retry` for that step, or a `run: complete`, is an open wait."""
    open_step = None
    for line in log:
        m = _EVENT_RE.search(str(line))
        if not m:
            continue
        step, event = m.group(1), m.group(2)
        if event == "waiting":
            open_step = step
        elif open_step == step and event in ("done", "approved", "retry"):
            open_step = None
        elif step == "run" and event == "complete":
            open_step = None
    return open_step


def waiting_on_person(st, pipe) -> str | None:
    """The step a live pipeline parent is waiting on a person for, or None."""
    run = replay(st.log, pipe.steps)
    for s in pipe.steps:
        ev = run.state.get(s.id)
        if ev and ev[0] == "done":
            continue
        if ev and ev[0] == "waiting" and (s.human or s.id not in run.approved):
            return s.id
        return None
    return None


def mark_done(parent: str, step_id: str, actor: str, seams=None) -> str:
    """A person records a human step (or a `gate: human`) as done."""
    seams = seams or default_seams()
    from agentflow_agents import pipelines as pipes_mod
    known = {p.name: p for p in pipes_mod.pipelines(seams.catalog())}
    from directive_queue_mcp import scanner
    parents = [(repo, path, st) for repo, path, st in seams.parents()
               if scanner.queue_name(path).lower() == parent.lower()
               or path.name.lower() == parent.lower()]
    if len(parents) > 1:
        names = ", ".join(scanner.queue_name(p) for _, p, _ in parents)
        return f"{parent!r} is ambiguous - name it {names}"
    for repo, path, st in parents:
        pipe = known.get(st.pipeline)
        if pipe is None or step_id not in {s.id for s in pipe.steps}:
            return f"{parent} has no step {step_id!r}"
        if waiting_on_person(st, pipe) != step_id:
            return f"{parent} is not waiting on a person for {step_id}"
        step = next(s for s in pipe.steps if s.id == step_id)
        event = "done" if step.human else "approved"
        seams.log(path, repo, f"pipeline {step_id}: {event} - by {actor}")
        return f"{parent}: {step_id} recorded {event} by {actor}"
    return f"no pipeline parent {parent!r}"


# ---- the pulse level's beat and the CLI ------------------------------------------------------

LOCK = "pipelines.lock"
LOCK_STALE_S = 70 * 60          # a command step (verify) may run up to an hour


def run_beat(settings, seams=None) -> list[str] | None:
    """One locked beat (the pulse spawns it detached; a verify outlives a minute). Its lines
    go to the brief. None when another beat holds the lock."""
    import time

    state_dir = Path(settings.state_dir)
    if not _take_lock(state_dir, time.time()):
        return None
    try:
        lines = beat(seams)
    finally:
        try:
            (state_dir / LOCK).unlink()
        except OSError:
            pass
    if lines and getattr(settings, "brief_file", None):
        from agentflow_loop import brief as brief_mod
        brief_mod.append(settings.brief_file, "pipelines", "\n".join(lines))
    return lines


def _take_lock(state_dir: Path, now: float) -> bool:
    path = state_dir / LOCK
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        if now - path.stat().st_mtime > LOCK_STALE_S:
            path.unlink()
    except OSError:
        pass
    try:
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    except FileExistsError:
        return False
    with os.fdopen(fd, "w") as handle:
        handle.write(str(os.getpid()))
    return True


def main(settings, args) -> int:
    if args.pipeline_cmd == "status":
        print("\n".join(status_lines()))
        return 0
    if args.pipeline_cmd == "done":
        if not args.name or not args.step:
            print("usage: agentflow pipeline done <parent directive file> <step id>")
            return 2
        from directive_queue_mcp import config as qconfig
        print(mark_done(args.name, args.step, qconfig.human_actor("robert-claude")))
        return 0
    if args.pipeline_cmd == "roadblocks":
        # 4.C's read-only dump: the dependency graph + roadblock-first score over
        # Blocked/Queued/Review rows. No ETA (spec 7), no JSON/board (4.D, later).
        from agentflow_loop import roadblocks
        rows = roadblocks.roadblock_report(settings.workspace)
        if not rows:
            print("pipeline roadblocks: no Blocked/Queued/Review rows")
            return 0
        for row in rows:
            line = (f"{'* ' if row['gates_multiple'] else '  '}"
                    f"{row['repo']}/{row['file']} {row['status']} "
                    f"blocks_n={row['blocks_n']} critical_path={row['critical_path']} "
                    f"age_days={row['age_days']:.1f} "
                    f"band={row['band']}({row['band_reason']}) "
                    f"gates:{'+'.join(row['surfaces']) if row['surfaces'] else '-'}")
            if row.get("cause_class"):
                line += f" cause={row['cause_class']}"
            if row.get("next_action"):
                line += f" next={row['next_action']}"
            print(line)
        return 0
    lines = run_beat(settings)
    if lines is None:
        print("pipelines: another beat is running")
    else:
        print("\n".join(lines) if lines else "pipelines: nothing to advance")
    return 0
