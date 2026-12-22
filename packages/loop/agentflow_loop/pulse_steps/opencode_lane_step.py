"""The OpenCode lane step: one task at a time, up to and including a DRAFT PR.

Default OFF (`[opencode.lane] enabled = false`). The step NEVER merges, approves,
marks a row Done, pushes to main, edits `agentflow.toml` or changes a queue row.
Every external effect is an injected seam (`Seams`), so tests never shell out.

Gates, in order (each skip is recorded once in gate-log with its reason):
off, rung, paused, usage, host (cpu + heavy lease), lock, daily cap, open-PR cap.
Then plan, collision SKIPs, a real linked worktree, the launcher, and the post-run
gate (scope, security, tautology, order-swap, mutation); only a clean run is
committed on `opencode/<slug>`, pushed, opened as a DRAFT PR and verify-requested.
Rollout rungs: 1 plan only, 2 supervised run-once, 3 pulse with per_day cap,
4 needs `owner_decision` (else the step treats it as 3).
Reversal: `agentflow opencode lane pause`; `[opencode.lane] enabled = false`;
close open lane PRs by hand; `git revert` a merged lane test file's PR.

Bounds. The child enforces its own wall clock: launcher `timeout_s` + 60 s per phase,
hard-capped at 2700 s (`wall_clock_bound`); a timer kills the child's subprocess tree
and the pass is REJECTed with reason `wall-clock`. `lane pause` is COOPERATIVE: a
running child checks the marker before every git/gh/pytest/launcher call and stops
at the next phase boundary (outcome skip); it never kills a call already in flight.
Generated tests run in a scrubbed environment (best effort, not a sandbox; see
opencode_lane_seams).
"""

from __future__ import annotations

import json
import os
import re
import time
from dataclasses import dataclass, field, replace
from datetime import datetime
from functools import partial
from pathlib import Path

from agentflow_loop import (gate_log, heavy_gate, opencode_agent, opencode_agent_guard,
                            opencode_lane_ctl as ctl, opencode_lane_gate as gate,
                            opencode_lane_seams as live, pilot_test_mutation, scrub)
from agentflow_loop.opencode_lane_plan import plan_lane_tasks
from agentflow_loop.opencode_lane_prompt import build_prompt

KEY = "opencode-lane"
BRANCH_PREFIX = "opencode/"
RETRIES = 3
RETRY_WAIT_S = 20


@dataclass
class Seams:
    git: object = None            # git(cwd, *args) -> (rc, out)
    gh: object = None             # gh(cwd, *args) -> (rc, out)
    pytest: object = None         # pytest(worktree, args) -> (rc, out)
    launch: object = None         # launch(settings, repo, worktree, prompt) -> RunResult
    usage: object = None          # usage() -> UsageReading
    cpu: object = None            # cpu() -> percent or None
    admit: object = None          # admit(settings, kind=, holder=, log=) -> Decision
    release: object = None        # release(settings, lease)
    mail: object = None           # mail(text)
    verify_request: object = None  # verify_request(repo, ref, pr) -> (rc, out)
    rows: object = None           # rows(repo_root, allowed_repos) -> [row]
    pid_alive: object = None
    clock: object = None          # clock() -> monotonic seconds (wall-clock guard)
    kill_tree: object = None      # kill_tree() -> None: kill the child's subprocess tree
    timer: object = None          # timer(seconds, fn) -> object with start()/cancel()
    sleep: object = None
    log: object = None
    pid: int = field(default_factory=os.getpid)


def resolve(seams, settings, repo_root, now) -> Seams:
    s = replace(seams) if seams else Seams()
    s.git = s.git or live.git
    s.gh = s.gh or live.gh
    s.pytest = s.pytest or live.pytest
    s.launch = s.launch or opencode_agent.run
    s.usage = s.usage or (lambda: opencode_agent._call_usage(opencode_agent.read_usage,
                                                              settings, now))
    s.cpu = s.cpu or live.cpu_percent
    s.admit = s.admit or heavy_gate.admit
    s.release = s.release or heavy_gate.release
    s.mail = s.mail or live.mail
    s.verify_request = s.verify_request or partial(live.verify_request, repo_root)
    s.rows = s.rows or live.gather_rows
    s.sleep = s.sleep or time.sleep
    s.clock = s.clock or time.monotonic
    s.kill_tree = s.kill_tree or live.kill_children
    s.timer = s.timer or live.make_timer
    s.log = s.log or (lambda line: None)
    return s


@dataclass
class PassResult:
    outcome: str          # off | skip | accept | reject | fail
    reason: str = ""
    pr: int | None = None
    sha: str = ""
    slug: str = ""
    leftover: str = ""


def _skip(settings, s, reason, outcome="skip") -> PassResult:
    gate_log.note(getattr(settings, "state_dir", None), KEY, f"{outcome}: {reason}", s.log)
    return PassResult(outcome, reason)


PHASE_S = 60                    # wall-clock allowance per phase on top of the launcher timeout
PHASE_COUNT = 5                 # setup, launcher, static gate, test runs, publish
PR_LIST_LIMIT = 200


class Abort(Exception):
    """Stop the pass at a phase boundary: `outcome` and `reason` become the PassResult."""

    def __init__(self, outcome: str, reason: str):
        super().__init__(reason)
        self.outcome, self.reason = outcome, reason


def wall_clock_bound(oc) -> float:
    """launcher timeout_s + 60 s per phase, never above the 2700 s hard cap."""
    return float(min(ctl.WALL_CLOCK_CAP_S, float(oc["timeout_s"]) + PHASE_S * PHASE_COUNT))


class Watch:
    """The child's own deadline and pause check. A timer fires at the bound and kills the
    child's subprocess tree (`kill_tree` seam); `check` is the phase-boundary test."""

    def __init__(self, s, state_dir, limit: float):
        self.s, self.state_dir, self.limit = s, state_dir, limit
        self.t0 = s.clock()
        self.expired = False
        self._timer = s.timer(limit, self._fire)

    def start(self) -> None:
        self._timer.start()

    def stop(self) -> None:
        try:
            self._timer.cancel()
        except Exception:                                                # noqa: BLE001
            pass

    def _fire(self) -> None:
        self.expired = True
        try:
            self.s.kill_tree()
        except Exception:                                                # noqa: BLE001
            pass

    def check(self, phase: str = "", *, pausable: bool = True) -> None:
        if self.expired or self.s.clock() - self.t0 > self.limit:
            self.expired = True
            raise Abort("reject", "wall-clock")
        if pausable and ctl.is_paused(self.state_dir):
            raise Abort("skip", f"paused mid-run (cooperative stop before {phase})")


def _guarded(s, watch):
    """Seams whose every call is a phase boundary: pause/deadline checked before, deadline
    again after (a call the timer killed must not be mistaken for a plain failure)."""
    def wrap(fn, phase):
        def call(*args, **kw):
            watch.check(phase)
            out = fn(*args, **kw)
            watch.check(phase, pausable=False)
            return out
        return call
    return replace(s, git=wrap(s.git, "git"), gh=wrap(s.gh, "gh"),
                   pytest=wrap(s.pytest, "pytest"), launch=wrap(s.launch, "launcher"))


def _clean(settings, text) -> str:
    """Truncate then scrub a reason before it reaches mail, gate-log or the ledger:
    it can embed model-derived import/kwarg/path names."""
    secrets = getattr(settings, "secrets_file", None)
    try:
        return scrub.scrub_text(str(text)[:160], secrets_file=secrets)[:160]
    except Exception:                                                    # noqa: BLE001
        return "reason withheld (scrub failed)"


def count_open_lane_prs(s, repo_root):
    """(open lane PR count, open PR list) or (None, []) = fail CLOSED. Lists OPEN PRs only
    and filters by head prefix `opencode/`; a result at PR_LIST_LIMIT may be truncated and
    so cannot be trusted either."""
    rc, out = s.gh(repo_root, "pr", "list", "--state", "open", "--limit", str(PR_LIST_LIMIT),
                   "--json", "number,title,state,headRefName,mergedAt")
    prs = _json(out) if rc == 0 else None
    if not isinstance(prs, list) or len(prs) >= PR_LIST_LIMIT:
        return None, []
    prs = [p for p in prs if isinstance(p, dict) and p.get("state", "OPEN") == "OPEN"]
    lane = sum(1 for p in prs if str(p.get("headRefName", "")).startswith(BRANCH_PREFIX))
    return lane, prs


def _json(out):
    try:
        return json.loads(out)
    except ValueError:
        return None


def _stem(path: str) -> str:
    return path.rsplit("/", 1)[-1].removesuffix(".py").lower()


def collision(task, branch, repo_root, prs, s) -> str | None:
    """A SKIP reason when this module already has a branch, a PR or a test on main."""
    rc, out = s.git(repo_root, "branch", "--list", branch)
    if rc != 0 or out.strip():
        return "branch exists locally" if rc == 0 else "git branch check failed"
    rc, out = s.git(repo_root, "ls-remote", "--heads", "origin", branch)
    if rc != 0 or out.strip():
        return "branch exists on origin" if rc == 0 else "git ls-remote failed"
    for pr in prs:
        title = str(pr.get("title", "")).lower()
        merged = str(pr.get("mergedAt") or "")
        recent = pr.get("state") == "OPEN" or (merged and _days_old(merged) <= 14)
        if recent and (pr.get("headRefName") == branch or re.search(
                rf"\b{re.escape(_stem(task.path))}\b", title)):
            return f"PR #{pr.get('number')} already covers {_stem(task.path)}"
    rc, _ = s.git(repo_root, "cat-file", "-e", f"origin/main:{task.test_path}")
    if rc == 0:
        return "test file already exists on origin/main"
    return None


def _days_old(stamp: str) -> float:
    try:
        then = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
        return (datetime.now(then.tzinfo) - then).total_seconds() / 86400
    except ValueError:
        return 9999.0


def cleanup_worktree(s, repo_root, worktree: Path) -> str:
    """Always-run cleanup. Returns the leftover path ('' when gone); never deletes
    anything outside `.worktrees`, and only through `git worktree remove/prune`."""
    if ".worktrees" not in [p.lower() for p in worktree.parts]:
        return str(worktree)
    for attempt in range(RETRIES):
        s.git(repo_root, "worktree", "remove", "--force", str(worktree))
        if not worktree.exists():
            return ""
        if attempt < RETRIES - 1:
            s.sleep(RETRY_WAIT_S)
    s.git(repo_root, "worktree", "prune")
    return str(worktree) if worktree.exists() else ""


def _pr_number(out: str) -> int | None:
    m = re.search(r"/pull/(\d+)", out or "")
    return int(m.group(1)) if m else None


def _provenance(model, results) -> str:
    return (f"Written by the OpenCode Go lane (model {model}), NOT reviewed. Gate results: "
            f"{results}. Needs an independent review and a verify at the exact head before "
            "merge; the lane never merges, approves or marks anything Done.\n\n"
            "Generated by the OpenCode Go lane harness.")


def post_run(settings, s, task, worktree: Path, model) -> tuple[str | None, str | None]:
    """(new_test_file, reject_reason): the whole post-run gate, cheapest check first and
    generated code only executed after the static checks passed."""
    rc, out = s.git(worktree, "status", "--porcelain", "--untracked-files=all")
    if rc != 0:
        return None, "git status failed after the run"
    new, why = gate.scope_check(out, task.test_path)
    if why:
        return None, why
    try:
        text = (worktree / new).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return new, "new test file unreadable"
    secrets = getattr(settings, "secrets_file", None)
    why = (gate.security_scan(text, partial(scrub.scrub_text, secrets_file=secrets))
           or gate.tautology_reason(text)
           or gate.order_swap(partial(s.pytest, worktree), new))
    if why:
        return new, why
    killed, reason = pilot_test_mutation.check(
        worktree, task.path, new, lambda cwd, tp: s.pytest(worktree, [str(tp)]))
    return (new, None) if killed else (new, f"mutation check failed: {reason}")


def _publish(settings, s, task, worktree, new, repo_root, repo, branch, model, cfg):
    """Commit (harness, never the model), push that branch only, DRAFT PR, verify request."""
    git = lambda *a: s.git(worktree, *a)                                 # noqa: E731
    if git("add", "--", new)[0] != 0:
        return PassResult("fail", "git add failed", slug=task.slug)
    msg = (f"test: cover {task.path} (OpenCode Go lane)\n\nWritten by the OpenCode Go lane, "
           f"model {model}. NOT reviewed.\n\nLane: opencode-lane\nReviewed: no")
    if git("commit", "-m", msg)[0] != 0:
        return PassResult("fail", "git commit failed", slug=task.slug)
    rc, sha = git("rev-parse", "HEAD")
    sha = sha.strip()
    if rc != 0 or len(sha) != 40:
        return PassResult("fail", "git rev-parse failed", slug=task.slug)
    if not branch.startswith(BRANCH_PREFIX):
        return PassResult("fail", "refusing to push a non-lane branch", slug=task.slug)
    if git("push", "origin", f"HEAD:refs/heads/{branch}")[0] != 0:
        return PassResult("fail", "git push failed", slug=task.slug)
    rc, out = s.gh(repo_root, "pr", "create", "--draft", "--base", "main", "--head", branch,
                   "--title", f"test: cover {_stem(task.path)} (OpenCode lane, not reviewed)",
                   "--body", _provenance(model, "scope, security, tautology, order-swap, mutation"))
    pr = _pr_number(out)
    if rc != 0 or pr is None:
        return PassResult("fail", "gh pr create failed", sha=sha, slug=task.slug)
    s.verify_request(repo, f"{branch}@{sha}", pr)
    s.mail(f"OpenCode lane: draft PR #{pr} ({branch}) at {sha}, not reviewed; needs an "
           "independent review and a verify.")
    return PassResult("accept", "ok", pr=pr, sha=sha, slug=task.slug)


def _after_reject(settings, s, cfg, state_dir, result) -> None:
    st = ctl.load_state(state_dir)
    n = st.get("rejects", 0) + 1
    st["rejects"] = n
    if n >= cfg["reject_pause_after"]:
        ctl.pause(state_dir, f"auto-pause after {n} consecutive REJECTs")
        if not st.get("alerted"):
            st["alerted"] = True
            s.mail(f"OpenCode lane auto-paused after {n} consecutive REJECTs "
                   f"(last: {result.reason[:120]}). Resume with: agentflow opencode lane resume")
    ctl.save_state(state_dir, st)


def _remember(state_dir, **kv) -> None:
    ctl.save_state(state_dir, {**ctl.load_state(state_dir), **kv})


def run_pass(settings, now: datetime, budget_s=None, elapsed_s=0.0, *, seams=None,
             repo=None, supervised=False) -> PassResult:
    """One pass of the gate chain and at most one task."""
    from agentflow_loop.config import REPO_ROOT
    repo_root = Path(repo or REPO_ROOT)
    s = resolve(seams, settings, repo_root, now)
    cfg = ctl.lane_cfg(settings)
    oc = opencode_agent.normalise_config(getattr(settings, "opencode", None))
    state_dir = getattr(settings, "state_dir", None)
    # 1. enabled + smoke record
    if not cfg["enabled"] or oc["enabled"] is not True or not state_dir:
        return PassResult("off", "lane or opencode not enabled")
    if not opencode_agent_guard.smoke_recorded(state_dir, opencode_agent.config_sha256()):
        return PassResult("off", "no smoke record for the current permission config")
    rung, need = ctl.effective_rung(cfg), 2 if supervised else 3
    if rung < need:
        return PassResult("off", f"rung {rung} below the {need} this run needs")
    if budget_s is not None and budget_s - elapsed_s < oc["timeout_s"] + 120:
        return _skip(settings, s, "pulse budget too small for a lane run")
    if ctl.is_paused(state_dir):                                          # 2
        return _skip(settings, s, "paused (lane.paused marker)")
    reading = s.usage()                                                   # 3
    _remember(state_dir, usage=reading.worst_percent())
    if opencode_agent.check_usage(oc, reading):
        return _skip(settings, s, "usage unknown or at/above max_percent")
    cpu = s.cpu()                                                         # 4
    if cpu is None or cpu >= cfg["cpu_max_percent"]:
        return _skip(settings, s, f"host busy (cpu {cpu}%) or unmeasurable")
    decision = s.admit(settings, kind="verify", holder="opencode-lane", log=s.log)
    if not decision.ok:
        return _skip(settings, s, f"heavy gate: {decision.reason}")
    try:
        if not ctl.acquire_lock(state_dir, time.time(), s.pid, s.pid_alive):  # 5
            return _skip(settings, s, "another lane pass holds lane.lock")
        try:
            return _locked_pass(settings, s, cfg, oc, repo_root, now, state_dir)
        finally:
            ctl.release_lock(state_dir)
    finally:
        s.release(settings, decision.lease)


def _locked_pass(settings, s, cfg, oc, repo_root, now, state_dir) -> PassResult:
    rows = ctl.read_lane_rows(settings)                                   # 6
    done = ctl.count_today(rows, now)
    if done >= cfg["per_day"]:
        return _skip(settings, s, f"daily cap reached ({done}/{cfg['per_day']})")
    open_lane, prs = count_open_lane_prs(s, repo_root)                    # 7
    if open_lane is None:
        return _skip(settings, s, "gh pr list failed or result at the limit (fail closed)")
    rc, out = s.gh(repo_root, "pr", "list", "--state", "merged", "--limit", "100", "--json",
                   "number,title,state,headRefName,mergedAt")
    recent = _json(out) if rc == 0 else None      # soft duplicate check; main's test file backs it
    prs = prs + [p for p in recent if isinstance(p, dict)] if isinstance(recent, list) else prs
    _remember(state_dir, open_prs=open_lane, open_prs_ts=time.time())
    if open_lane >= cfg["max_open_lane_prs"]:
        return _skip(settings, s, f"open lane PRs at cap ({open_lane}/{cfg['max_open_lane_prs']})")
    candidates = plan_lane_tasks(s.rows(repo_root, cfg["allowed_repos"]),
                                 {**cfg, "per_pass": 4}, done)
    for task in candidates:
        branch = f"{BRANCH_PREFIX}{task.slug}"
        why = collision(task, branch, repo_root, prs, s)
        if why:
            gate_log.note(state_dir, f"{KEY}:{task.slug}", f"SKIP {why}", s.log)
            continue
        return _run_task(settings, s, cfg, oc, repo_root, task, branch, state_dir, now)
    return _skip(settings, s, "no candidate module")


def _run_task(settings, s, cfg, oc, repo_root, task, branch, state_dir,
              now=None) -> PassResult:
    repo = repo_root.name
    worktree = repo_root.parent / ".worktrees" / f"{repo}--oc-{task.slug}"
    model = oc["models"][0] if oc["models"] else ""
    result = PassResult("fail", "not started", slug=task.slug)
    state = {"output": "", "created": False}
    watch = Watch(s, state_dir, wall_clock_bound(oc))
    g = _guarded(s, watch)              # every work call is a phase boundary; cleanup uses `s`

    def attempt() -> PassResult:
        if worktree.exists():
            return _skip(settings, s, "worktree path exists")
        if g.git(repo_root, "fetch", "-q", "origin")[0] != 0:
            return _skip(settings, s, "git fetch failed")
        state["created"] = True
        if g.git(repo_root, "worktree", "add", str(worktree), "-b", branch, "origin/main")[0] != 0:
            state["created"] = worktree.exists()
            return _skip(settings, s, "worktree add failed")
        source = (worktree / task.path).read_text(encoding="utf-8")
        prompt = build_prompt(task.path, source, {"test_path": task.test_path})
        folder = ctl.folder(state_dir) / "prompts"
        folder.mkdir(parents=True, exist_ok=True)
        (folder / f"{task.slug}.txt").write_text(prompt, encoding="utf-8")
        run = g.launch(settings, None, str(worktree), prompt)
        state["output"] = getattr(run, "output_tail", "") or ""
        watch.check("post-run gate")
        if opencode_agent.refused(run):
            return _skip(settings, s, f"launcher refused: {run.reason}")
        if not run.ok:
            return PassResult("fail", f"launcher failed: {run.reason}", slug=task.slug)
        new, why = post_run(settings, g, task, worktree, model)
        if why:
            return PassResult("reject", why, slug=task.slug)
        watch.check("publish")
        return _publish(settings, s, task, worktree, new, repo_root, repo, branch, model, cfg)

    watch.start()
    leftover = ""
    try:
        result = attempt()
        result.slug = result.slug or task.slug
    except Abort as stop:
        result = PassResult(stop.outcome, stop.reason, slug=task.slug)
    except Exception as exc:                                              # noqa: BLE001
        result = PassResult("fail", f"error: {type(exc).__name__}", slug=task.slug)
    finally:
        watch.stop()
        if state["created"]:
            leftover = cleanup_worktree(s, repo_root, worktree)
            if result.outcome != "accept":
                s.git(repo_root, "branch", "-D", branch)
    result.reason = _clean(settings, result.reason)
    result.leftover = leftover
    output = state["output"]
    if leftover:
        s.mail(f"OpenCode lane: worktree leftover at {leftover}; remove it by hand.")
    # ts from the pass clock: count_today compares against `now`, not the wall clock.
    ts = (now or datetime.now()).isoformat(timespec="seconds")
    ctl.record_row(settings, task.slug, result.outcome, result.reason, output,
                   {"ts": ts, "pr": result.pr, "sha": result.sha, "leftover": leftover or None})
    st = ctl.load_state(state_dir)
    st["last_pass"] = datetime.now().isoformat(timespec="seconds")
    if result.outcome == "accept":
        st.update(rejects=0, alerted=False)
    ctl.save_state(state_dir, st)
    if result.outcome == "reject":
        _after_reject(settings, s, cfg, state_dir, result)
    gate_log.note(state_dir, KEY, f"{result.outcome}: {result.reason}", s.log)
    return result


def _precheck_pr_cap(settings, state_dir, cfg, now_ts, seams, repo, now) -> bool:
    """True when the open-PR cap leaves room. The count is cached (PR_COUNT_TTL_S) so the
    pulse calls gh at most once per TTL; a gh failure is also remembered for the TTL and
    fails closed."""
    count = ctl.cached_open_prs(state_dir, now_ts)
    if count is None:
        state = ctl.load_state(state_dir)
        try:
            if now_ts - float(state.get("open_prs_fail_ts")) <= ctl.PR_COUNT_TTL_S:
                return False
        except (TypeError, ValueError):
            pass
        from agentflow_loop.config import REPO_ROOT
        s = resolve(seams, settings, Path(repo or REPO_ROOT), now)
        count, _prs = count_open_lane_prs(s, Path(repo or REPO_ROOT))
        if count is None:
            _remember(state_dir, open_prs_fail_ts=now_ts)
            gate_log.note(state_dir, KEY, "skip: gh pr list failed (fail closed)", None)
            return False
        ctl.remember_open_prs(state_dir, count, now_ts)
    if count >= cfg["max_open_lane_prs"]:
        gate_log.note(state_dir, KEY,
                      f"skip: open lane PRs at cap ({count}/{cfg['max_open_lane_prs']})", None)
        return False
    return True


def opencode_lane_step(settings, now, budget_s=None, elapsed_s=0.0, *, seams=None,
                       repo=None, spawn=None) -> bool:
    """The pulse's call. A cheap pre-check, then the work is detached (`spawn`) so a long
    run never blocks the pulse; with `spawn=False` the pass runs inline. True when a
    run was started or finished."""
    cfg = ctl.lane_cfg(settings)
    state_dir = getattr(settings, "state_dir", None)
    if not cfg["enabled"] or not state_dir:
        return False
    if spawn is False:
        return run_pass(settings, now, budget_s, elapsed_s, seams=seams,
                        repo=repo).outcome in ("accept", "reject", "fail")
    now_ts = time.time()
    if ctl.effective_rung(cfg) < 3 or ctl.is_paused(state_dir) \
            or ctl.count_today(ctl.read_lane_rows(settings), now) >= cfg["per_day"]:
        return False
    # A live lock means a child is running; a stale one (dead or reused pid, older than
    # the wall-clock bound, from before the boot) is recovered by the child's acquire_lock.
    if ctl.lock_state(state_dir, now_ts, getattr(seams, "pid_alive", None)) == "held":
        return False
    if not ctl.spawn_due(state_dir, now_ts):
        return False
    if not _precheck_pr_cap(settings, state_dir, cfg, now_ts, seams, repo, now):
        return False
    _remember(state_dir, last_spawn_ts=now_ts)
    (spawn or live.spawn_run_once)()
    return True
