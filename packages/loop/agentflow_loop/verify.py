"""Merged-tree verification: the checker's half of COLLABORATION.md section 3a, as a command.

precheck.review() runs a branch's check command on the branch as it stands. A branch that
was green when it was built can still break main once merged: on 2026-09-24 two Review
branches passed on their own and failed merged (a pid_alive signature main had changed
underneath one, a timezone-dependent test in the other). A Claude verifying a PR has to
merge the branch onto the current base, run the full suite there, run the integrity check,
and tell failures the branch introduced from ones main already had - by hand, every time.

verify() does exactly that and nothing else:
- it works in a throwaway worktree in the system temp dir, never in the caller's checkout,
  and removes it afterwards;
- it reads git and runs the suite; it never pushes, comments, merges or edits the queue.
  The safe-merge line it prints is for a Claude to post; posting stays a person's act.

`seams` is `git(repo, *args) -> (code, out)` and `run(command, cwd, timeout) -> (code, out)`,
plus optional `prepare(repo, tree) -> [notes]` / `cleanup(tree)`.

Which suite (laptop relay #53, 2026-09-24): `--suite` when given, else a per-repo
`[verify.recipes.<repo>]` recipe from the install's agentflow.toml when one exists, else the
repo's own check (`git config agentflow.check`, the golden-path hook's setting), else the
full pytest suite. A repo's own check is judged by its exit code - it may run several tools
whose summaries do not parse as one pytest line; a recipe splits exactly that kind of flat
check into named setup/build/test steps so a failure or hang names which step. The
throwaway worktree gets what a dispatch worktree gets (queue
worktree helpers): the checkout's node_modules / .venv linked in and the
`.agentflow/worktree-files` manifest copied, so a TS repo's suite does not fail on files git
never brings; the links come out again before the worktree is removed.
"""

from __future__ import annotations

import contextlib
import functools
import json
import os
import shutil
import subprocess
import tempfile
import threading
import time
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

# procs stays imported: tests monkeypatch verify.procs.run_killing_tree.
from agentflow_loop import (commit_signing, default_base, evidence, integrity,
                            procs, repo_env, verify_adaptive, verify_deps,
                            verify_failure_evidence, verify_head,
                            verify_runner_probe, verify_smell, touches_diff)
# The suite-summary parsers and [verify.recipes] machinery live in
# verify_recipe.py (split when this file reached the size ratchet); the names
# are re-imported here so verify.recipe_for/stage_counts/counts_of/failures_of/
# Recipe keep working for callers and monkeypatching tests.
from agentflow_loop.verify_recipe import (Recipe, TIMED_OUT, _FINAL_FAIL_RE,
                                          _run_recipe, counts_of, failures_of, honest_counts,
                                          progress_of, recipe_for, skip_floor_reason,
                                          stage_counts,
                                          suite_limit, timeout_reason)
# The subprocess run seam and the recipe setup-env wrapper live in
# verify_setup_env.py (second size-ratchet split); re-imported so verify._run
# (eval_run's seam default, the tests') and verify._setup_env_seams keep working.
from agentflow_loop.verify_setup_env import (SETUP_ENV_OVERRIDES, _run,
                                             _setup_env_seams, env_prepare)
# The suite basetemp pin (--basetemp sibling of the worktree) lives in
# verify_basetemp.py (the third size-ratchet split); `_run` and
# SETUP_ENV_OVERRIDES are passed in at the call so verify's own bindings are used.
from agentflow_loop.verify_basetemp import (_basetemp_seams, _paths_nest,
                                            _suite_basetemp,
                                            _suite_timeout_addopts)
# The `-n` worker arithmetic (Agent_Resource_Tracking items 6-7) lives in
# verify_workers.py (the fourth size-ratchet split); re-imported here so
# verify.worker_count/worker_decision/_workers_why keep working for callers
# (service._dispatch_suite_workers) and monkeypatching tests.
from agentflow_loop.verify_workers import (worker_count, worker_decision,
                                           _typical_worker_mb, _workers_why)
# The suite-selection block (suite_decision/suite_for/suite_priority and the
# -n arithmetic) lives in verify_suite.py (the fifth size-ratchet split);
# re-imported so verify.suite_for/suite_decision/suite_priority/_suite/
# _suite_workers keep working for callers and monkeypatching tests.
from agentflow_loop.verify_suite import (_suite, _suite_workers, suite_decision,
                                         suite_for, suite_priority)

_NO_WINDOW = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0

# `-p no:cacheprovider` stays: verify/precheck/eval run in throwaway worktrees where a
# cache is cold anyway, so the flag costs nothing (the dispatch templates drop it - a
# run's fail-fix-recheck loop rides --lf's lastfailed cache instead). `--durations=25`
# rides along so every verify/precheck tail names the suite's slowest 25 tests; the
# counts_of/failures_of regexes ignore the table.
DEFAULT_SUITE = "uv run pytest -q -p no:cacheprovider -rfEs --durations=25"
DEFAULT_TIMEOUT_S = 1800
#: Per-tier flat suite ceilings ([verify.timeouts] overrides per install):
#: targeted raised past the shared 1800 s that starved loaded boxes under
#: contention; full's floor stays 1800 s - the measured path (1.5x last
#: green, cap 10800) sizes real full-tier work. Docs stays cheap.
TIER_TIMEOUT_DEFAULT_S = {"full": DEFAULT_TIMEOUT_S, "targeted": 3600,
                          "test-only": 3600, "docs": DEFAULT_TIMEOUT_S,
                          "scaffold": DEFAULT_TIMEOUT_S, "skip": DEFAULT_TIMEOUT_S}


def _tier_timeout_default(settings, tier: str) -> int:
    """The flat suite ceiling for `tier` on this install: [verify.timeouts]
    <tier> when configured, else TIER_TIMEOUT_DEFAULT_S."""
    try:
        raw = ((getattr(settings, "verify", None) or {}).get("timeouts")
               or {}).get(tier)
    except Exception:                                            # noqa: BLE001
        raw = None
    try:
        v = int(raw)
    except (TypeError, ValueError):
        v = 0
    return v if v > 0 else int(TIER_TIMEOUT_DEFAULT_S.get(tier, DEFAULT_TIMEOUT_S))
# Merge convention (STATUS.md header): the In flight row is removed on merge, so a
# STATUS.md-only conflict takes the base side. Any other conflict is the branch's to fix.
_BASE_SIDE_FILES = ("STATUS.md",)


@dataclass
class Report:
    branch: str
    head: str = ""
    base: str = ""
    base_sha: str = ""
    conflicts: list[str] = field(default_factory=list)
    counts: dict = field(default_factory=dict)
    failures: list[str] = field(default_factory=list)
    base_failures: list[str] | None = None      # only with baseline=True
    integrity: list[str] = field(default_factory=list)
    reasons: list[str] = field(default_factory=list)
    safe: bool = False
    line: str = ""                              # the safe-merge line, when safe
    prepared: list[str] = field(default_factory=list)   # links/copies put in the worktree
    suite_exit: int | None = None               # set when the suite is the repo's own check
    steps: list[dict] = field(default_factory=list)     # one {name, command, code, seconds}
                                                        # per recipe step actually run
    suite_cmd: str = ""                         # the check that ran (or "recipe:<repo>")
    suite_seconds: float | None = None          # wall time of the suite/recipe run
    suite_workers: int = 1                      # the -n the suite ran with; 1 = none
    suite_priority: str = ""                    # the [verify] class the suite's tree
                                                # launched at (below_normal/normal)
    workers_why: str = ""                       # item 7's reason line for the -n choice
    verify_error: str = ""                      # the runner failed (pytest usage error / no
                                                # tests collected): no verdict on the diff
    queue_timeout: bool = False                 # the machine's one heavy-test slot never
                                                # freed in time: a queue wait, not a code verdict
    resource_kill: bool = False                 # governor-killed (machine pressure): a hold
    resource_kill_reason: str = ""
    evidence: str = ""                          # path of the written Evidence record, if any
    failures_total: int = 0                     # all suite failure ids, before any cap
    tail: list[str] = field(default_factory=list)   # the suite output's last 60 lines
    log: str = ""                               # the suite .log's path, if one was written
    unsigned: list[dict] = field(default_factory=list)   # {sha, reason} per gpgsig-less
                                                        # base..head commit; reason is the
                                                        # Unsigned-Reason: trailer ("" =
                                                        # the finding case)
    touches: list[str] = field(default_factory=list)  # paths outside ## Touches
    cached: dict | None = None              # {by, at} when the suite answer came from the
                                            # verify-result cache instead of a fresh run
    merged_tree: str = ""                   # merge-tree --write-tree oid; "" on conflict
    env_hash: str = ""                      # sha256 of the merged tree's uv.lock /
                                            # pyproject.toml / .python-version
    reuse: dict | None = None               # what was reused instead of a run, for audit:
                                            # {kind: tree|docs-only, reason, tree, ...}
    reuse_miss: str = ""                    # a docs-only diff that still ran in full, and why
    reuse_shadow: str = ""                  # shadow mode: the docs-only reuse it would have made
    cache_cmd: str = ""                     # the command the cache key was built from
                                            # (recipe runs: the joined step commands)
    tier: str = "full"                      # the tier this run executed under
    head_mismatch: bool = False             # the resolved remote tip was not the
                                            # expected PR/queue-row head: set on the
                                            # refusal, and stamped on an
                                            # --allow-stale-head run's stored report
    no_declared_suite: bool = False         # nothing named a test command at all
    timed_out: bool = False                 # the suite/step was killed by its timeout
    timeout_s: int | float | None = None    # the limit it ran under, when timed_out
    progress_pct: int | None = None         # the last [ NN%] marker in the tail, if any
    skip_reason: str = ""                   # why a tier="skip" run ran no suite
    smell: str = ""                         # verify_smell.stamp's starved|hung|none
    platform_skips: int = 0                 # declared `windows-only:` skips honest_counts
                                            # excused off Windows (reported, not counted)
                                            # annotation on a killed run
    kill_reason: str = ""                   # which early stop timed_out names:
    # "timeout" (the hard ceiling), "stalled", "projected_over_limit"; "" when
    # the run ended on its own. Any value means `inconclusive`, never not_safe.
    projected_total_s: float | None = None  # the `elapsed/(pct/100)` projection
    # an abort kill or a warn marker recorded, if the runner emitted one
    projection_warn: str = ""               # the `<projection warn: ...>` line
    # a project_action="warn" run stamped into the suite output, if any

    @property
    def new_failures(self) -> list[str]:
        if self.base_failures is None:
            return list(self.failures)
        return [f for f in self.failures if f not in set(self.base_failures)]


def _git(repo, *args, timeout=None):
    # merge/commit/push fire the repo's hooks; repo_env.clean_env keeps a hook's
    # bare `pytest`/`python` from resolving this install's .venv under
    # `uv run agentflow` (the 2026-10-12 Svc_Dashboard leak).
    p = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True,
                       encoding="utf-8", errors="replace", stdin=subprocess.DEVNULL,
                       env=repo_env.clean_env(repo),
                       timeout=timeout, creationflags=_NO_WINDOW)
    return p.returncode, (p.stdout or "") + (p.stderr or "")


def _prepare(repo_root, tree) -> list[str]:
    """Link the checkout's dependency folders and copy its manifest files into `tree`."""
    try:
        from directive_queue_mcp import worktree as wt
    except ImportError:
        return []
    notes = []
    linked = wt.link_shared_dirs(Path(repo_root), Path(tree))
    if linked:
        notes.append("linked " + ", ".join(linked))
    copied = wt.copy_worktree_files(Path(repo_root), Path(tree))
    if copied:
        notes.append("copied " + ", ".join(copied))
    return notes


def _cleanup(tree) -> None:
    """Unlink before `git worktree remove`: never let a removal reach through a link."""
    try:
        from directive_queue_mcp import worktree as wt
    except ImportError:
        return
    wt.unlink_shared_dirs(Path(tree))


def _write_marker(marker: Path, *, pid: int, started: datetime) -> None:
    try:
        marker.write_text(json.dumps({"pid": pid, "started": started.isoformat()}),
                          encoding="utf-8")
    except OSError:
        pass          # a missing marker only means the janitor falls back to age-only proof


def _remove_marker(marker: Path) -> None:
    try:
        marker.unlink()
    except OSError:
        pass


def default_seams() -> SimpleNamespace:
    return SimpleNamespace(git=_git, run=_run, prepare=_prepare, cleanup=_cleanup,
                           probe=_run)           # the xdist importability probe


class _Heartbeat:
    """Print `verify: <label> still running (Ns elapsed)` every INTERVAL_S while
    a long stage runs. A 40-minute merged-tree suite on a loaded box is silent
    by design (the runner captures all output), and to whoever launched
    `agentflow merge` that silence reads exactly like a wedge - the 2026-11-04
    incident had two real suite runs killed as "hung". The heartbeat is the
    progress line the log never carries."""

    INTERVAL_S = 300

    def __init__(self, label: str):
        self._label = label
        self._stop = threading.Event()
        self._t0 = time.monotonic()
        self._thread: threading.Thread | None = None

    def __enter__(self):
        self._thread = threading.Thread(target=self._beat, daemon=True)
        self._thread.start()
        return self

    def _beat(self) -> None:
        while not self._stop.wait(self.INTERVAL_S):
            print(f"verify: {self._label} still running "
                  f"({int(time.monotonic() - self._t0)}s elapsed)", flush=True)

    def __exit__(self, *exc) -> bool:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=2)
        return False


def _heartbeat_run(run):
    """Wrap a seams.run(command, cwd, timeout) so every long call reports life.
    Wrapped once on suite_seams it covers the recipe steps, the pytest run,
    the env-suspect rerun and the baseline re-run - all four go silent the
    same way. Short calls never hit the first interval; nothing changes for
    them."""
    @functools.wraps(run)
    def wrapped(command, cwd, timeout):
        label = str(command if isinstance(command, str)
                    else " ".join(command))[:60]
        with _Heartbeat(label):
            return run(command, cwd, timeout)
    return wrapped


def _load_settings():
    """The install's Settings, or None when unconfigured - the same fail-soft posture
    recipe_for() takes. suite_for() also runs from a bare clone with no agentflow.toml
    (verify's own docstring: "works in a throwaway worktree ... any clone"), and that
    path must keep looking exactly like it did before workers existed."""
    try:
        from agentflow_loop import config as loop_config
        return loop_config.load()
    except Exception:                                                    # noqa: BLE001
        return None


def verify(repo_root, branch: str, *, base: str | None = None, remote: str = "origin",
           suite: str | None = None, baseline: bool = False, fetch: bool = True,
           timeout: int | None = None, seams=None, workdir: Path | None = None,
           timing=None, state_dir=None, tier: str = "full",
           no_cache: bool = False, expected_sha: str | None = None,
           allow_stale_head: bool = False, force_full: bool = False) -> Report:
    """The merged-tree check. `timing(event, started, ended)` - optional, e.g.
    pacing.recorder - hears "start" before and "end" after, whatever the outcome; the
    Report is returned unchanged either way. An explicit `suite` always wins; without
    one, a configured [verify.recipes.<repo>] beats the flat agentflow.check/default
    suite - the same "explicit config beats the smart default" precedent wip.py's
    review_cap override sets. Every run that resolves a head also leaves its sha-keyed
    Evidence record (`state_dir`, else this install's configured one; none resolves ->
    no record - verify still runs from a bare clone). `expected_sha` pins the PR/row
    head the resolved remote tip must be (a queue row's Head commit supplies it when
    the caller does not); a mismatch refuses - `allow_stale_head` runs anyway and
    stamps `rep.head_mismatch` so the report cannot pass for current-head evidence.
    `force_full` (--force-full, a force-full request) takes no new reuse: no
    peer-ledger ingest and no docs-only base GREEN (verify_reuse.find)."""
    # The recipe/evidence key is the checkout's folder name - resolve() so a
    # `--repo .` run (the CLI default) names the folder, not "".
    repo_root = Path(repo_root).resolve()
    base = default_base.resolve_base(repo_root, base)
    # One settings load for the whole run - config.load() reads the install's
    # toml, and the timeout default, the cache record and _verify's suite block
    # each used to pay for their own.
    settings = _load_settings()
    if timeout is None:
        timeout = _tier_timeout_default(settings, tier)
    recipe, workers_why = None, ""
    if suite is None and tier != "skip":
        probe = (seams or default_seams()).git
        recipe = recipe_for(repo_root, probe)
        if recipe is None:
            suite, workers_why = suite_decision(repo_root, probe)
    started = datetime.now(timezone.utc)
    _tell(timing, "start", started, None)
    missing_suite = tier != "skip" and recipe is None and not suite
    try:
        if missing_suite:
            # a repo with no declared test command cannot produce merge
            # evidence - not "safe", just a refusal to invent one
            rep = Report(branch=branch, base=base)
            rep.tier = tier
            rep.no_declared_suite = True
            rep.reasons.append(
                f"no declared test command for {repo_root.name}; add "
                "[verify.recipes.<repo>], git config agentflow.check, or a "
                "\"Verify command:\" line to its AGENTS.md")
        else:
            rep = _verify(repo_root, branch, base=base, remote=remote, suite=suite,
                      baseline=baseline, fetch=fetch, timeout=timeout, seams=seams,
                      workdir=workdir, recipe=recipe, tier=tier, state_dir=state_dir,
                      no_cache=no_cache, workers_why=workers_why,
                      expected_sha=expected_sha, allow_stale_head=allow_stale_head,
                      settings=settings, force_full=force_full)
    finally:
        _tell(timing, "end", started, datetime.now(timezone.utc))
    # Post-mortem smell, between the suite ending and the result being
    # written: busy is sampled near kill time and the live clone count reads
    # beside repo_root (where verify clones land). Annotates only - the
    # verdict stays whatever _verify decided, a smell never passes.
    verify_smell.stamp(rep, settings, state_dir,
                       beside=[repo_root.parent])
    git = (seams or default_seams()).git
    rep.evidence = evidence.record_verify(repo_root, rep, git, state_dir, tier)
    # A PASSING verdict with a merged tree lands in the result cache
    # (verify_cache) so the next install asking the same key need not re-run
    # the suite; record() files nothing for any other verdict.
    try:
        from agentflow_loop import verify_cache
        if not rep.reuse and not rep.cached:   # a reuse of any kind is not a real run
            verify_cache.record(state_dir, rep, Path(repo_root).name, tier=tier,
                                settings=settings)
        from agentflow_loop import verify_reuse
        verify_reuse.log_shadow(state_dir, rep)   # shadow mode's agreement log
    except Exception:                                                    # noqa: BLE001
        pass                            # a cache write never changes the verdict
    return rep


def _tell(timing, event, started, ended) -> None:
    if timing is None:
        return
    try:
        timing(event, started, ended)
    except Exception:                                                    # noqa: BLE001
        pass                        # a timing record never changes what verify reports


@contextlib.contextmanager
def _queue_wait_guard(rep):
    """A follow-up run (the env-suspect rerun, the base re-run) that cannot get
    the heavy-test slot is a queue wait, not a verdict on the diff - the same
    non-verdict the first run's HeavySlotTimeout clause reports."""
    from agentflow_loop import heavy_test_slot
    try:
        yield
    except heavy_test_slot.HeavySlotTimeout as exc:
        rep.queue_timeout = True
        rep.reasons.append(f"timeout (queue wait): {type(exc).__name__}: {exc}")


def _verify(repo_root, branch: str, *, base, remote, suite, baseline, fetch, timeout, seams,
            workdir, recipe=None, tier="full", state_dir=None,
            no_cache: bool = False, workers_why: str = "",
            expected_sha: str | None = None,
            allow_stale_head: bool = False, settings=None,
            force_full: bool = False) -> Report:
    seams = seams or default_seams()
    repo_root = Path(repo_root).resolve()
    rep = Report(branch=branch, base=base)
    rep.tier = tier
    rep.workers_why = workers_why
    rep.suite_cmd = suite if suite is not None else (f"recipe:{repo_root.name}" if recipe is not None else "")
    if tier == "skip":
        # The provably zero-behavior tier: the merge and the integrity check
        # still run below; the suite and its resolution do not. The reason
        # rides suite_cmd so the evidence/result records carry why nothing ran.
        rep.skip_reason = "provably zero-behavior diff (docs-only, no directive files)"
        rep.suite_cmd = f"skip: {rep.skip_reason}"
    if recipe is not None and not recipe.test:
        # a recipe with an empty test list is a config error, not "safe" - refused
        # the same way an unreadable ref is: a reason, and nothing runs
        rep.reasons.append(f"recipe for {repo_root.name}: empty 'test' list")
        return rep
    # --remote is a preference, not the truth: resolve canonical-first
    # (verify_head) and refuse when the tip it finds is not the expected
    # PR/row head - a report must describe the commit that will merge.
    res = verify_head.resolve(repo_root, branch,
                              remotes=verify_head.order(repo_root, remote),
                              expected_sha=expected_sha
                              or verify_head.expected_for(repo_root, branch),
                              git=seams.git)
    remote = res.remote or remote
    rep.head_mismatch = res.matches_expected is False
    if rep.head_mismatch and not allow_stale_head:
        rep.reasons.append(res.note)
        return rep
    if res.remote:
        print(f"verify: resolved {branch} on {res.remote} @ {res.sha[:7]}")
    if fetch:
        code, out = seams.git(repo_root, "fetch", "-q", remote)
        if code != 0:
            rep.reasons.append(f"git fetch {remote} failed: {out.strip()[:200]}")
            return rep
    head_ref, base_ref = f"{remote}/{branch}", f"{remote}/{base}"
    for attr, ref in (("head", head_ref), ("base_sha", base_ref)):
        code, out = seams.git(repo_root, "rev-parse", "--verify", "-q", ref)
        if code != 0 or not out.strip():
            rep.reasons.append(f"{ref} not found")
            return rep
        setattr(rep, attr, out.strip().splitlines()[0])

    # Unsigned-commit audit (Commit_Signing_Health): a warn on the report,
    # never a reason - it can never refuse a merge.
    rep.unsigned = commit_signing.unsigned_commits(repo_root, rep.base_sha, rep.head,
                                                 seams.git)
    rep.touches = touches_diff.rows_for(repo_root, branch, rep.base_sha, rep.head, seams.git)
    owns_tree = workdir is None
    # mkdtemp next to the repo, never under TMPDIR: a dispatched env splits
    # pytest's basetemp (outside the checkout) from TMPDIR (.devin-scratch), and
    # the worktree's git subprocesses cannot cross that boundary. The janitor's
    # verify_dirs sweep follows the same repo-sibling roots.
    tree = Path(workdir) if workdir else Path(tempfile.mkdtemp(
        prefix="agentflow-verify-", dir=Path(repo_root).resolve().parent))
    # A sibling file, not one inside the dir: `git worktree add` refuses a non-empty
    # target, and the marker survives whatever the run does to the directory. It is the
    # janitor's proof-of-dead for a run killed before the finally below could execute.
    marker = tree.with_name(tree.name + ".janitor.json") if owns_tree else None
    if marker is not None:
        _write_marker(marker, pid=os.getpid(), started=datetime.now(timezone.utc))
    basetemp = None
    suite_seams = seams
    suite_out = ""          # the default suite's output: the floor reason names its skips
    try:
        code, out = seams.git(repo_root, "worktree", "add", "--detach", "-f", str(tree),
                              rep.base_sha)
        if code != 0:
            rep.reasons.append(f"could not create a worktree: {out.strip()[:200]}")
            return rep
        try:
            ident = ("-c", "user.name=agentflow-verify",
                     "-c", "user.email=verify@agentflow.invalid")
            code, _ = seams.git(tree, *ident, "merge", "--no-ff", "--no-edit", rep.head)
            if code != 0:
                _, out = seams.git(tree, "diff", "--name-only", "--diff-filter=U")
                conflicted = [f for f in out.split() if f]
                rep.conflicts = [f for f in conflicted if f not in _BASE_SIDE_FILES]
                if rep.conflicts or not conflicted:
                    seams.git(tree, "merge", "--abort")
                    rep.reasons.append("merge conflicts: " + ", ".join(rep.conflicts)
                                       if rep.conflicts else "merge failed")
                    return rep
                for f in conflicted:                      # base-side files only
                    seams.git(tree, "checkout", "--ours", "--", f)
                    seams.git(tree, "add", "--", f)
                seams.git(tree, *ident, "commit", "-q", "--no-edit")

            # The cache key (verify_cache): the merged tree this run would test
            # ("" on a conflicted merge - no key, always run), plus the resolved
            # command and the merged tree's lock/env hash. Consulted before the
            # suite starts; a hit skips only the suite - integrity still runs.
            code, out = seams.git(repo_root, "merge-tree", "--write-tree", rep.base_sha, rep.head)
            rep.merged_tree = out.splitlines()[0].strip() if code == 0 and out.strip() else ""
            rep.cache_cmd = (suite if recipe is None else
                             "; ".join(recipe.setup + recipe.build + recipe.test))
            from agentflow_loop import verify_cache, verify_reuse
            rep.env_hash = verify_cache.env_hash(seams.git, repo_root, rep.merged_tree) \
                if rep.merged_tree else ""
            hit, reuse = None, None
            if rep.merged_tree and not no_cache:
                hit, reuse = verify_reuse.find(
                    rep, seams, repo_root, tree, state_dir,
                    settings if settings is not None else _load_settings(),
                    remote, tier, recipe=recipe, force_full=force_full)
            prepare = getattr(seams, "prepare", None)
            if prepare is not None:
                rep.prepared = prepare(repo_root, tree)
            if tier == "skip":
                rep.counts = {"passed": 0, "failed": 0, "skipped": 0, "error": 0}
            elif hit is not None:
                rep.cached = {"by": str(hit.get("by") or ""), "at": str(hit.get("at") or ""),
                              "evidence_ref": str(hit.get("evidence_ref") or "")}
                rep.counts = {"passed": int(hit.get("passed", 0) or 0), "failed": 0,
                              "skipped": 0, "error": 0}
            elif reuse is not None:
                verify_reuse.apply(rep, reuse, seams, tree)
            else:
                for why in (rep.reuse_miss, rep.reuse_shadow):
                    if why:
                        print(f"verify: {why}")
                # Env prep BEFORE the timed suite: a uv worktree's cold .venv
                # build (~95 packages + the workspace's local wheels, minutes
                # under Defender) used to spend the suite's own limit before
                # the first test ran - and inside lint_scope's inner timeouts
                # for the docs tier. env_prepare is a no-op without uv.lock;
                # its own ENV_PREP_TIMEOUT_S bounds the build, and a failed
                # build fails the run here rather than inside the suite.
                prep_code, prep_out = env_prepare(seams, tree)
                if prep_code != 0:
                    rep.reasons.append(
                        "uv sync failed in the verify worktree: "
                        + (str(prep_out).strip()[-300:]
                           or f"exit {prep_code}"))
                    return rep
                suite_t0 = time.monotonic()
                # The suite's pytest basetemp is pinned to a sibling of the tree:
                # on a machine whose TEMP sits under the checkout parent the
                # default pytest-of-<user> can resolve inside the worktree, and
                # every fixture writing agentflow.toml then trips config's
                # "state_dir outside the checkout" guard (Tower, 2026-09-28:
                # 182 failures from one artifact, diagnosed only after a second
                # 14-minute run). Refuse outright if the two paths ever nest.
                basetemp = _suite_basetemp(tree)
                if _paths_nest(basetemp, tree):
                    rep.reasons.append(
                        f"basetemp {basetemp} is inside the checkout {tree}; refusing")
                    return rep
                from agentflow_loop import verify_clone_env
                # The caller's one settings load (verify() hoists it); a direct
                # _verify call still resolves its own, fail-soft.
                vsettings = settings if settings is not None else _load_settings()
                rep.suite_priority = suite_priority(vsettings)
                # [verify.governor] spec, once per run (None = dark default)
                from agentflow_loop import verify_gov
                limit, limit_why = suite_limit(
                    recipe, timeout, repo_root.name, vsettings,
                    _tier_timeout_default(vsettings, tier), tier=tier)
                # [verify.adaptive]: the watched runner rides the suite seam.
                # A run under the plain default (no measured record) may seed
                # its own ceiling from cold-start progress; a recipe/explicit/
                # measured limit is already sized and never reseeds.
                adaptive_cfg = verify_adaptive.config_for(vsettings)
                if verify_adaptive.enabled(adaptive_cfg):
                    adaptive_cfg = {**adaptive_cfg,
                                    "cold_start_seed": limit_why == "default"}
                else:
                    adaptive_cfg = None
                suite_seams = _basetemp_seams(
                    seams, basetemp, recipe, _run, SETUP_ENV_OVERRIDES,
                    extra_addopts=_suite_timeout_addopts(tree),
                    priority=rep.suite_priority,
                    extra_env=verify_clone_env.env_for_clone(
                        vsettings, tree, repo=repo_root.name,
                        sha=rep.head),
                    governor=verify_gov.resolve(vsettings, recipe),
                    adaptive=adaptive_cfg)
                if isinstance(suite_seams, SimpleNamespace):
                    # a test seam that isn't SimpleNamespace keeps its own run.
                    # The heavy-test slot wraps OUTSIDE the heartbeat: the wait
                    # for the machine's one suite slot is its own log line, and
                    # only this seam is wrapped - it is built after the clone
                    # and after env_prepare, so neither is held.
                    from agentflow_loop import heavy_test_slot, verify_fast_lane
                    # A fast-class suite takes a FAST slot once the fast lane
                    # is enabled - never a heavy one (Verify_Lane_Width P2).
                    suite_seams.run = (verify_fast_lane.guarded if verify_fast_lane
                                       .is_fast_tier(tier, vsettings, repo_root.name)
                                       else heavy_test_slot.guarded)(
                        _heartbeat_run(suite_seams.run),
                        verb=f"verify {repo_root.name} {branch}",
                        settings=vsettings, state_dir=state_dir)
                print(f"verify: suite timeout limit {limit}s ({limit_why})")
                if recipe is not None:
                    rep.suite_exit = _run_recipe(suite_seams, recipe, tree, limit, rep)
                else:
                    suite = verify_runner_probe.adapt(suite, rep, tree, seams, limit)
                    try:
                        code, out = suite_seams.run(suite, tree, limit)
                    except heavy_test_slot.HeavySlotTimeout as exc:
                        # The machine's one suite slot never freed - a queue
                        # wait, not a verdict on the diff (pid 16228's night).
                        rep.queue_timeout = True
                        rep.reasons.append(
                            f"timeout (queue wait): {type(exc).__name__}: {exc}")
                        out = ""
                    except Exception as exc:                            # noqa: BLE001
                        # An exception escaping _run is an outcome too - the
                        # runner died; the reason names the exception's class.
                        rep.reasons.append(
                            f"runner crashed: {type(exc).__name__}: {exc}")
                        out = ""
                    else:
                        staged, steps = stage_counts(out)
                        raw = staged or counts_of(out)
                        rep.counts = honest_counts(out, raw)
                        rep.platform_skips = ((raw or {}).get("skipped") or 0) - (
                            rep.counts.get("skipped") or 0 if rep.counts else 0)
                        suite_out = out
                        rep.failures = failures_of(out)
                        rep.steps += steps
                        rep.verify_error = verify_runner_probe.run_error(suite, code, out)
                        lines = (out or "").splitlines()
                        kill_reason = verify_adaptive.kill_marker_strict(lines)
                        if kill_reason is not None:
                            # A kill is its own outcome, never "no test summary".
                            rep.timed_out, rep.timeout_s = True, limit
                            rep.kill_reason = kill_reason
                            rep.progress_pct = progress_of(lines)
                            rep.projected_total_s = \
                                verify_adaptive.projected_total_of(lines)
                            rep.projection_warn = \
                                verify_adaptive.warn_marker(lines) or ""
                            rep.reasons.append(verify_adaptive.kill_reason_text(
                                lines, limit, kill_reason,
                                adaptive=adaptive_cfg is not None))
                        elif verify_gov.mark_resource_kill(rep, out): pass  # a hold
                        elif rep.verify_error:      # the runner failed: no verdict on the diff
                            rep.reasons.append("verify-error: " + rep.verify_error)
                        elif not suite.startswith(DEFAULT_SUITE):
                            rep.suite_exit = code     # a repo's own check: its exit code decides
                            if code != 0:
                                fail = _FINAL_FAIL_RE.search(out or "")
                                rep.reasons.append(f"{fail.group('stage')} exited {fail.group('code')}"
                                                   if fail else f"{suite!r} exited {code}")
                        elif not rep.counts:
                            rep.reasons.append(
                                f"no summary (exit {code}): "
                                f"no test summary in the output of {suite!r}")
                        elif rep.failures and verify_failure_evidence.is_env_suspect(rep.counts):
                            with _queue_wait_guard(rep):
                                out += verify_failure_evidence.env_suspect_rerun(
                                    suite_seams.run, DEFAULT_SUITE, rep, tree, limit)
                    verify_failure_evidence.keep(rep, state_dir, repo_root.name, out)
                    rerun_kill = verify_adaptive.kill_marker_strict(rep.tail)
                    if not rep.timed_out and rerun_kill is not None:
                        # The env-suspect rerun itself was killed: still a kill.
                        rep.timed_out, rep.timeout_s = True, limit
                        rep.kill_reason = rerun_kill
                        rep.progress_pct = progress_of(rep.tail)
                        rep.reasons.append(verify_adaptive.kill_reason_text(
                            rep.tail, limit, rerun_kill,
                            adaptive=adaptive_cfg is not None))
                    if not rep.resource_kill:
                        verify_gov.mark_resource_kill(
                            rep, "\n".join(rep.tail), loose=True)
                rep.suite_seconds = round(time.monotonic() - suite_t0, 1)
                if recipe is None:      # a recipe's {workers} set it in _run_recipe
                    rep.suite_workers = _suite_workers(suite)
            if baseline and (rep.failures or rep.counts.get("failed") or rep.counts.get("error")):
                seams.git(tree, "checkout", "-q", "--detach", rep.base_sha)
                with _queue_wait_guard(rep):          # a slot that never frees: no verdict
                    if recipe is not None:
                        scratch = Report(branch=branch)   # the base re-run's steps are not
                        _run_recipe(suite_seams, recipe, tree,
                                    limit, scratch)       # the report's
                        if scratch.queue_timeout:     # the base re-run never got the slot
                            rep.queue_timeout = True
                            rep.reasons += scratch.reasons[-1:]
                        else:
                            rep.base_failures = scratch.failures
                    else:
                        _c, _counts, rep.base_failures = _suite(suite_seams, suite, tree, limit)

            rep.integrity = integrity.check(repo_root, base_ref, head_ref, seams)
        finally:
            cleanup = getattr(seams, "cleanup", None)
            if cleanup is not None:
                cleanup(tree)
            seams.git(repo_root, "worktree", "remove", "--force", str(tree))
            seams.git(repo_root, "worktree", "prune")
            if basetemp is not None:
                shutil.rmtree(basetemp, ignore_errors=True)
    finally:
        if marker is not None:
            _remove_marker(marker)
            if owns_tree and tree.exists():
                # worktree-add failure or a partial worktree remove: the mkdtemp dir
                # is verify's own, so the leftover goes with it, never to the janitor.
                shutil.rmtree(tree, ignore_errors=True)

    c = rep.counts
    if c.get("failed") or c.get("error"):
        if rep.base_failures is not None and not rep.new_failures:
            # Every failure is also red on base: pre-existing breakage, not this
            # branch's. render() still tags each "(also fails on base)" and the
            # safe-merge line carries the counts, so the red stays visible.
            pass
        else:
            rep.reasons.append(f"{c.get('failed', 0)} failed, {c.get('error', 0)} errors"
                               + (f"; new vs {base}: {', '.join(rep.new_failures) or 'none'}"
                                  if rep.base_failures is not None else ""))
    if c.get("skipped") and rep.suite_exit is None:
        # The 0-skipped floor is AgentFlow's, for the default pytest suite. A repo with its own
        # check command (agentflow.check / --suite) sets its own floor through its exit code -
        # RFDGameStudio's scripts/check.ps1 allows its pre-existing skips (laptop, PR #46).
        rep.reasons.append(skip_floor_reason(suite_out, c["skipped"]))
    rep.reasons += [f"integrity: {f}" for f in rep.integrity]
    rep.safe = not rep.reasons
    if rep.safe:
        what = ("zero-behavior diff (no suite run)" if tier == "skip"
                else suite if suite is not None else f"recipe:{repo_root.name}")
        if rep.reuse:
            what += f" ({rep.reuse['reason']})"
        rep.line = (f"safe-merge: verified {rep.head[:7]} - {f'tier={tier} ' if tier != 'full' else ''}"
                    f"{'cached ' if rep.cached else ''}{what} -> "
                    + (f"{c.get('passed', 0)} passed, {c.get('failed', 0)} failed, "
                       f"{c.get('skipped', 0)} skipped"
                       if rep.suite_exit is None or c else "exit 0"))
    return rep


from agentflow_loop.verify_render import render  # noqa: E402,F401 - re-exported


def _timing(branch: str):
    """This install's timings recorder when an agentflow.toml loads; else none - verify runs
    from any clone and must not need one."""
    try:
        from agentflow_loop import config, pacing
        return pacing.recorder(config.load().state_dir, "verify", branch)
    except Exception:                                                    # noqa: BLE001
        return None


def main(args) -> int:
    from agentflow_loop import verify_router_ops
    routed = verify_router_ops.direct(args)     # shadow: logs; auto: docs-only diffs
    rep = verify(Path(args.repo), args.branch, base=args.base, remote=args.remote,
                 suite=routed[1] if routed else args.suite,
                 tier=routed[0] if routed else "full",
                 baseline=args.baseline, timing=_timing(args.branch),
                 no_cache=getattr(args, "no_cache", False)
                 or getattr(args, "refresh_cache", False),
                 allow_stale_head=getattr(args, "allow_stale_head", False),
                 force_full=bool(getattr(args, "force_full", False)))
    if args.json:
        print(json.dumps({**asdict(rep), "new_failures": rep.new_failures}, indent=2))
    else:
        print(render(rep))
    if rep.no_declared_suite:
        return 2                        # no test command declared: no evidence
    if rep.head_mismatch and not getattr(args, "allow_stale_head", False):
        return 2                        # refused to verify the wrong head
    return 0 if rep.safe else 1
