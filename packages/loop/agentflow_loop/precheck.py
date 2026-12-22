"""The mechanical half of a review, run by code instead of a model.

Of 18 unattended Claude runs on 2026-09-21, 15 were reviews of branches in
Review - and much of a review is mechanical: does the branch have commits, do
the declared outputs exist, does the check command pass, do the report's
numbers match. A branch that fails these is Blocked with the precise reason
without spending a model run; one that passes reaches Claude with the facts
attached, so the model only judges design.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

from agentflow_board import deletion_guard
from agentflow_loop import integrity, procs, repo_env, verify
from agentflow_loop.precheck_recheck import (_FAILED_RE, _PASSED_RE,
                                           _SKIPPED_RE, _last_count,
                                           _merged_recheck, _tail,
                                           _write_evidence)
from agentflow_loop.precheck_markers import (  # noqa: F401 - re-exported, callers import from here
    _AIDER_INELIGIBLE, _AIDER_RE, _CHECK_RE, _EMPTIED_OK_RE, _FENCE, _OUTPUTS_RE, _SCOPE_RE,
    _in_scope, _outside_fences, _scope_matcher, aider_ineligible, check_command,
    emptied_ok_paths, output_paths, scope_paths)
from directive_queue_mcp import criteria as _criteria

_NO_WINDOW = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0


LOG_TAIL_CHARS = 4000
DEFAULT_TIMEOUT_S = 1800


@dataclass(frozen=True)
class Verdict:
    kind: str                    # "block" | "pass" | "unknown"
    reason: str = ""
    facts: list[str] = field(default_factory=list)


def _default_branch(repo_path: Path, seams) -> str:
    """The repo's real default branch, for triggers with no `base_branch` of their own.

    Hardcoding "main" blocked a genuinely good PhantomArbiter review (2026-09-22) with
    "could not inspect the diff (git exit 128)" - that repo's default is `master`. Same
    resolution `directive_queue_mcp.store.default_branch` already uses, through `seams.git`.
    """
    code, out = seams.git(repo_path, "symbolic-ref", "--short", "refs/remotes/origin/HEAD")
    if code == 0 and "/" in (out or ""):
        return out.strip().rsplit("/", 1)[-1]
    return "main"


def review(trigger: dict, directive_text: str, settings, seams) -> Verdict:
    """Check one review trigger; the first block wins.

    `seams` carries the outside world: `git(repo_path, *args) -> (code, out)`,
    `run(command, cwd, timeout) -> (code, out)`, `log_tail(repo, file) -> str`.
    """
    facts: list[str] = []
    repo = trigger["repo"]
    branch = trigger["branch"]
    repo_path = Path(settings.workspace) / repo
    base = trigger.get("base_branch") or _default_branch(repo_path, seams)
    conf = getattr(settings, "review", None) or {}

    # 1. Commits. Measured at the trigger's own head sha when it carries one: the
    # bare branch name resolves to this checkout's LOCAL ref first, and a local
    # ref left behind by an old worktree sits at the base commit while the remote
    # holds the real tip (2026-09-26: Small_Fixes_4 blocked "no commits beyond
    # main" with 7 work commits on rfd62794).
    head = trigger.get("sha") or branch
    code, out = seams.git(repo_path, "rev-list", "--count", f"{base}..{head}")
    count = (out or "").strip()
    if code != 0:
        facts.append(f"commit count failed ({code}): {_tail(out)}")
    elif count.isdigit() and int(count) == 0:
        return Verdict("block", f"no commits beyond {base}", facts)
    elif not count.isdigit():
        facts.append(f"commit count unreadable: {count!r}")

    # 2. Declared outputs. The `git diff --name-only base...head` set is computed
    #    once through changed_files() - the same diff answers this check, the
    #    scope check (6) and the pass verdict's Evidence record.
    declared = output_paths(directive_text)
    scoped = scope_paths(directive_text)
    changed: set[str] | None = None
    diff_ran = False

    def changed_files() -> set[str] | None:
        """The branch's changed paths, memoised; None when the diff failed."""
        nonlocal changed, diff_ran
        if not diff_ran:
            diff_ran = True
            code, out = seams.git(repo_path, "diff", "--name-only", f"{base}...{head}")
            if code != 0:
                facts.append(f"diff failed ({code}): {_tail(out)}")
            else:
                changed = {line.strip() for line in out.splitlines() if line.strip()}
        return changed

    if declared:
        files = changed_files()
        if files is not None:
            missing = [p for p in declared if p not in files]
            if missing:
                return Verdict("block", f"declared outputs missing: {'; '.join(missing)}", facts)

    # 3. Mass deletion: a branch deleting most of the tree wipes the repo on merge
    #    (RFDGameStudio PR #10, 2026-09-22). An unreadable count is a fact, not a
    #    block - the integrity check reports its own diff failure.
    counts = deletion_guard.branch_counts(repo_path, base, head, seams.git)
    if counts is None:
        facts.append("mass-deletion check could not read the branch")
    elif deletion_guard.is_mass_deletion(*counts):
        return Verdict("block", deletion_guard.note(*counts), facts)

    # 4. Test integrity: a branch can reach 0 failing / 0 skipped by deleting,
    #    skipping or weakening tests - the diff has to be clean before the
    #    check command's count means anything. <!-- allow-test-removal -->
    #    demotes removals to facts when the directive says behaviour is gone.
    findings = integrity.check(repo_path, base, head, seams)
    if findings:
        if "<!-- allow-test-removal -->" in directive_text:
            allowed = [f for f in findings if integrity.is_removal(f)]
            facts.extend(f"test integrity allowed: {f}" for f in allowed)
            findings = [f for f in findings if not integrity.is_removal(f)]
        if findings:
            extra = f" (+{len(findings) - 1} more)" if len(findings) > 1 else ""
            return Verdict("block", f"test integrity: {findings[0]}{extra}", facts)

    # 4b. Emptied files: the sandbox refuses deletions, so a run that cannot
    #     remove a file may zero it instead (Copier_Golden_Paths emptied three,
    #     2026-09-23) - and an emptied file passes every test that never reads
    #     it. The check keeps its own --numstat diff (the --name-only set stays
    #     the declared-markers' alone). A source/test file emptied this way
    #     Blocks; anything else, and any path the directive declares
    #     `<!-- emptied-ok: <path> -->`, is a fact for Claude.
    zeroed = integrity.emptied(repo_path, base, head, seams)
    if zeroed is None:
        facts.append("emptied-file check could not read the branch")
    else:
        declared_empty = emptied_ok_paths(directive_text)
        blocks, notes = [], []
        for path in zeroed:
            (blocks if integrity.is_source(path) and path not in declared_empty
             else notes).append(path)
        facts.extend(f"emptied-file: {path}" for path in notes)
        if blocks:
            more = f" (+{len(blocks) - 1} more)" if len(blocks) > 1 else ""
            return Verdict("block", f"emptied-file: {blocks[0]}{more}", facts)

    # 4c. The free pre-check (register PC-02): an oversized file or a failing
    #     structural test (registry, persona lists, CLI, docs paths) blocks here,
    #     before the check command's full suite and before any model reads the
    #     diff. Base findings stay facts - resyncing is the merge path's job.
    #     `[review] pr_precheck = false` turns it off; fake seams without it skip.
    pre = getattr(seams, "pr_precheck", None)
    if pre is not None and conf.get("pr_precheck", True):
        report = pre(repo_path, head, base)
        hard = [f for f in getattr(report, "findings", []) if f.blocking]
        if hard:
            return Verdict("block", f"pre-check: {hard[0].message} -> {hard[0].fix}", facts)
        facts.extend(f"pre-check {f.level}: {f.message}"
                     for f in getattr(report, "findings", [])
                     if not (f.check == "structural" and f.level == "warn"))  # not AgentFlow

    # 5. Check command: the directive's marker first, then the install's per-repo table.
    command = check_command(directive_text) or (conf.get("checks") or {}).get(repo)
    check_out = ""
    ran = False
    if not command:
        facts.append("no check command")
    else:
        workdir = Path(trigger.get("workdir") or "")
        if not workdir.is_dir():
            facts.append("worktree missing")
        else:
            timeout_s = int(conf.get("timeout_s", DEFAULT_TIMEOUT_S))
            code, check_out = seams.run(command, workdir, timeout_s)
            ran = True
            if code == "timeout":
                # A timeout is not proof the change is broken - the suite may
                # simply need longer under load (2026-09-25:
                # Observed_Capacity_Guard's 9-12-minute suite hit the old
                # 900s ceiling and was Blocked forever, its key marked
                # handled so it was never re-checked). Leave it for Claude
                # with the fact attached instead of auto-blocking.
                facts.append(f"pre-check timed out; not a failure ({_tail(check_out)})")
                return Verdict("unknown", "pre-check timed out; not a failure", facts)
            skipped = _last_count(_SKIPPED_RE, check_out)
            if code != 0 or skipped:
                # The red must survive the merged tree before it may bounce the
                # row: a defect that only shows on the branch's stale base - or
                # that the base also shows - is not this branch's to answer for
                # (see the _merged_recheck note above). None means no merged
                # tree could be built, so the branch's own red stands.
                adj = _merged_recheck(seams, repo_path, base, head,
                                      command, timeout_s)
                if adj is not None:
                    kind, reason, adj_out = adj
                    if kind == "block":
                        return Verdict("block", reason, facts)
                    if kind == "unknown":
                        facts.append(reason)
                        return Verdict("unknown", reason, facts)
                    facts.append("the branch-tree red was the stale base's; "
                                 f"clean merged onto {base}")
                    check_out = adj_out
                    skipped = _last_count(_SKIPPED_RE, check_out)
                    code = 0
            if code != 0:
                return Verdict("block", f"check failed ({code}): {_tail(check_out)}", facts)
            facts.append(f"check passed: {command}")
            # The floor counts a skip like a failure: a green exit code with skips in
            # the summary is a defect the review must not wave through (PRIORITIES.md).
            if skipped:
                return Verdict("block",
                               f"check shows {skipped} skipped - the floor is 0 skipped", facts)

    # 6. Scope conformance: a declared `<!-- scope: ... -->` marker means every
    #    file the branch touched must match one of its globs - the check that
    #    would have caught Self_Propel porting a whole second directive
    #    (determinism note, proposal #4). An unreadable diff is a fact, not a
    #    block - same rule the mass-deletion check already follows.
    if scoped is not None:
        files = changed_files()
        if files is None:
            facts.append("scope check could not read the branch")
        else:
            outside = sorted(p for p in files if not _in_scope(p, scoped))
            if outside:
                return Verdict("block", f"out of scope: {outside[0]}"
                               + (f" (+{len(outside) - 1} more)" if len(outside) > 1 else ""),
                               facts)

    # 7. Test-mapped criteria: each `<!-- test: <node id> -->` tag on a
    #    completion-criteria line names a real, collectable test. Whether it
    #    passes is check 5's job; this proves the node id exists, so a report
    #    cannot claim "criterion done" against a test that was never written.
    tests = _criteria.criteria_tests(directive_text)
    if tests:
        workdir = Path(trigger.get("workdir") or "")
        if not workdir.is_dir():
            facts.append("criteria tests could not run: worktree missing")
        else:
            code, collect_out = seams.run(
                "pytest --collect-only -q " + " ".join(tests), workdir,
                int(conf.get("timeout_s", DEFAULT_TIMEOUT_S)))
            if code == "timeout":
                # Same rule as the check command: a timeout proves nothing.
                facts.append("criteria collection timed out; not a failure")
            else:
                collected = {line.strip() for line in (collect_out or "").splitlines()}
                missing_ids = [n for n in tests if n not in collected]
                proven = [n for n in missing_ids if n in (collect_out or "")]
                if proven:
                    return Verdict("block",
                                   f"criteria test does not exist: {proven[0]}"
                                   + (f" (+{len(proven) - 1} more)" if len(proven) > 1 else ""),
                                   facts)
                if code != 0 or missing_ids:
                    # Nothing collected, or pytest could not run at all - an
                    # environment answer, not a missing test: a fact for Claude.
                    facts.append(f"criteria collection inconclusive ({code}): "
                                 f"{_tail(collect_out)}")

    # 8. Report numbers: a fact for Claude when the agent's summary and the real
    #    check disagree - never a block on its own.
    check_passed, check_failed = _last_count(_PASSED_RE, check_out), _last_count(_FAILED_RE, check_out)
    report = seams.log_tail(repo, trigger.get("file") or "")
    rep_passed, rep_failed = _last_count(_PASSED_RE, report), _last_count(_FAILED_RE, report)
    if check_passed is not None and rep_passed is not None:
        if rep_passed != check_passed:
            facts.append(f"report says {rep_passed} passed, check shows {check_passed}")
        if (rep_failed or 0) != (check_failed or 0):
            facts.append(f"report says {rep_failed or 0} failed, check shows {check_failed or 0}")

    if ran:
        # A "pass" verdict leaves its sha-keyed Evidence record - the merge
        # decision reads it, per Evidence_Records_Typed_Mail_Directive §2.3.
        path = _write_evidence(trigger, repo_path, base, head, changed_files,
                               check_out, command, settings, seams)
        if path:
            facts.append(f"evidence: {path}")
    return Verdict("pass" if ran else "unknown", "", facts)


def default_seams(deps) -> SimpleNamespace:
    """The real subprocess seams for a tick. `run` is shell=True only because the
    command comes from the directive's own marker or the install's `[review] checks`
    table - never from a model. It kills the whole process tree on a timeout
    (procs.run_killing_tree) rather than just the shell - see that module's docstring
    for the 2026-09-26 tick-lock incident this replaces."""

    def git(repo_path: Path, *args: str) -> tuple[int, str]:
        result = subprocess.run(
            ["git", "-C", str(repo_path), *args],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            stdin=subprocess.DEVNULL, creationflags=_NO_WINDOW,
            env=repo_env.clean_env(repo_path),
        )
        return result.returncode, (result.stdout or "") + (result.stderr or "")

    def run(command: str, cwd: Path, timeout: int) -> tuple[int | str, str]:
        # clean_env: the check command resolves tools in the repo's env, not
        # the caller's venv (verify's _run does the same for its suite).
        return procs.run_killing_tree(command, cwd=cwd, timeout=timeout,
                                      env=repo_env.clean_env(cwd))

    def log_tail(repo: str, file: str) -> str:
        try:
            last_runs = getattr(deps, "last_runs", None)
            record = (last_runs() if last_runs else {}).get((repo.lower(), file.lower())) or {}
            path = record.get("log")
            if not path:
                return ""
            return Path(path).read_text(encoding="utf-8", errors="replace")[-LOG_TAIL_CHARS:]
        except (OSError, TypeError, AttributeError):
            return ""

    # prepare/cleanup are the merged-tree re-check's: the scratch worktree gets
    # the same linked dependency folders and manifest copies verify() gives its
    # throwaway tree, so the re-run does not fail on files git never brings.
    def pr_precheck(repo_path: Path, head: str, base: str):
        try:
            from agentflow_loop import pr_precheck as _pr
            return _pr.precheck(repo_path, head, base)
        except Exception:                                    # noqa: BLE001
            return None          # the pre-check is a shortcut, never a reason to stall

    return SimpleNamespace(git=git, run=run, log_tail=log_tail, pr_precheck=pr_precheck,
                           prepare=verify._prepare, cleanup=verify._cleanup)


# --- detached workers --------------------------------------------------------
#
# A check command can burn the whole [review] timeout_s (30 min default): on
# 2026-09-25 one inline precheck held tick.lock past the pulse's horizon and
# five Approved directives queued behind it. The check therefore runs in a
# detached `agentflow precheck-run <repo>:<file>` worker, spawned through
# levels._spawn_tick (pythonw + CREATE_NO_WINDOW, same as a tick). The pulse's
# side only ever: spawn (spec + lease written), collect (a finished result),
# apply. Under <state_dir>/precheck/ per directive:
#   <slug>.spec.json    {"key", "trig", "attempts"}  - what the worker checks
#   <slug>.lease        {"pid", "proc_started", "spawned"} - who is checking it
#   <slug>.result.json  {"key", "kind", "reason", "facts"} - what it found

WORKER_DIR = "precheck"
MAX_ATTEMPTS = 3       # workers that die without a verdict before Claude gets it


def _slug(repo: str, file: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "_", f"{repo}--{file}")


def _paths(settings, repo: str, file: str) -> tuple[Path, Path, Path]:
    """(spec, lease, result) for one directive's worker, under state_dir."""
    slug = _slug(str(repo), str(file))
    base = Path(settings.state_dir) / WORKER_DIR
    return (base / f"{slug}.spec.json", base / f"{slug}.lease",
            base / f"{slug}.result.json")


def _read_json(path: Path) -> dict | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _default_pid_alive(pid, proc_started=None) -> bool:
    from directive_queue_mcp.runner import pid_alive
    return pid_alive(pid, proc_started)


def _lease_live(lease: dict | None, pid_alive) -> bool:
    """The lease names a live process that is still the same process it recorded
    (pid + start-time match - the check runs/watch use; a recycled pid is dead)."""
    pid_alive = pid_alive or _default_pid_alive
    try:
        pid = int((lease or {}).get("pid"))
    except (TypeError, ValueError):
        return False
    if pid <= 0:
        return False
    started = (lease or {}).get("proc_started")
    try:
        if started is None:
            return bool(pid_alive(pid))
        return bool(pid_alive(pid, started))
    except TypeError:
        try:
            return bool(pid_alive(pid))      # a one-argument seam cannot compare starts
        except Exception:                                       # noqa: BLE001
            return False
    except Exception:                                           # noqa: BLE001
        return False


def spawn(settings, trig: dict, *, spawn_fn=None, proc_started=None) -> bool:
    """Start the detached `agentflow precheck-run <repo>:<file>` worker for one
    trigger, recording its spec and lease. False once MAX_ATTEMPTS workers for
    this key have died without a verdict - the caller then leaves it to Claude."""
    spec_path, lease_path, _ = _paths(settings, trig.get("repo"), trig.get("file"))
    spec = _read_json(spec_path) or {}
    attempts = int(spec.get("attempts") or 0)
    if spec.get("key") != trig.get("key"):
        attempts = 0                       # a different sha earns fresh attempts
    if attempts >= MAX_ATTEMPTS:
        return False
    spec = {"key": trig.get("key"), "trig": trig, "attempts": attempts + 1}
    try:
        spec_path.parent.mkdir(parents=True, exist_ok=True)
        spec_path.write_text(json.dumps(spec, indent=1), encoding="utf-8")
    except OSError:
        return False
    if spawn_fn is None:
        from agentflow_loop import levels
        spawn_fn = levels._spawn_tick
    proc = spawn_fn(("precheck-run", f"{trig['repo']}:{trig['file']}"))
    pid = getattr(proc, "pid", None)
    started = None
    if pid:
        if proc_started is None:
            try:
                from directive_queue_mcp.runner import _proc_started as proc_started
            except Exception:                                   # noqa: BLE001
                proc_started = lambda _pid: None
        try:
            started = proc_started(int(pid))
        except Exception:                                       # noqa: BLE001
            started = None
    lease = {"pid": pid, "proc_started": started,
             "spawned": datetime.now().isoformat(timespec="seconds")}
    try:
        lease_path.write_text(json.dumps(lease), encoding="utf-8")
    except OSError:
        pass                             # a leaseless worker still writes its result
    return True


def worker_running(settings, trig: dict, pid_alive=None) -> bool:
    """This trigger's lease names a live worker process."""
    _, lease_path, _ = _paths(settings, trig.get("repo"), trig.get("file"))
    return _lease_live(_read_json(lease_path), pid_alive)


def live_workers(settings, pid_alive=None) -> int:
    """Precheck workers alive right now - the count [review] max_workers caps."""
    try:
        paths = list((Path(settings.state_dir) / WORKER_DIR).glob("*.lease"))
    except OSError:
        return 0
    return sum(1 for path in paths if _lease_live(_read_json(path), pid_alive))


def collect(settings, trig: dict) -> Verdict | None:
    """The worker's verdict once its result file landed; None while it runs.

    A result written for a different trigger key (the sha moved mid-check) is
    stale: it is dropped and the caller respawns for the current key."""
    _, _, result_path = _paths(settings, trig.get("repo"), trig.get("file"))
    raw = _read_json(result_path)
    if raw is None:
        return None
    if raw.get("key") != trig.get("key"):
        try:
            result_path.unlink(missing_ok=True)
        except OSError:
            pass
        return None
    kind = str(raw.get("kind") or "")
    if kind not in ("block", "pass", "unknown"):
        return None
    return Verdict(kind, str(raw.get("reason") or ""),
                   [str(f) for f in raw.get("facts") or []])


def clear(settings, trig: dict) -> None:
    """Drop a directive's worker artifacts once its verdict has been applied."""
    for path in _paths(settings, trig.get("repo"), trig.get("file")):
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass


def worker_main(settings, target: str, *, seams=None) -> int:
    """`agentflow precheck-run <repo>:<file>` - the detached worker.

    The trigger it checks comes from the spec file the spawning tick wrote; its
    verdict lands in the result file the next tick collects. The check's own
    [review] timeout_s is unchanged - a worker still gets its full allowance;
    it simply holds no lock while it waits.
    """
    match = re.fullmatch(r"(.+?)[:/]([^:/]+)", str(target or ""))
    if not match:
        return 2
    repo, file = match.group(1), match.group(2)
    spec_path, lease_path, result_path = _paths(settings, repo, file)
    spec = _read_json(spec_path) or {}
    trig = spec.get("trig")
    if not isinstance(trig, dict):
        return 2
    try:
        text = Path(trig.get("path") or "").read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        verdict = Verdict("unknown", f"directive unreadable: {exc}")
    else:
        try:
            if seams is None:
                from agentflow_loop import deps as deps_mod, plugins
                deps = deps_mod.default(
                    settings, plugins.build(getattr(settings, "ledger", ""), settings))
                seams = default_seams(deps)
            verdict = review(trig, text, settings, seams)
        except Exception as exc:                                # noqa: BLE001
            verdict = Verdict("unknown", f"precheck raised {exc}")
    payload = {"key": spec.get("key"), "repo": repo, "file": file,
               "kind": verdict.kind, "reason": verdict.reason,
               "facts": list(verdict.facts),
               "finished": datetime.now().isoformat(timespec="seconds")}
    try:
        result_path.write_text(json.dumps(payload, indent=1), encoding="utf-8")
        lease_path.unlink(missing_ok=True)
    except OSError:
        return 1
    return 0
